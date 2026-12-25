# -*- coding: utf-8 -*-
"""Dependency-free WebDAV client & StorageAdapter (Jianguoyun friendly).

P0 performance pass over 0.9.0:

* every request goes through one shared, keep-alive :class:`HttpClient`
  (0.9.0 opened a fresh TCP+TLS connection per request);
* ``Depth: infinity`` PROPFIND with automatic fallback to the old BFS walk;
* ancestor MKCOLs are remembered per server, so repeat uploads into the same
  folder cost zero directory requests;
* upload no longer issues a post-PUT ``HEAD`` nor re-reads the file for
  SHA-256 (the caller can hand the digest over with ``precomputed_hash``);
* downloads resume with ``Range`` and can hash while streaming.
"""
import base64
import os
import http.client
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Dict, Optional

from .models import FileEntry
from .storage_base import (
    feature,
    AuthError,
    ConflictError,
    HttpClient,
    NotFoundError,
    PermanentError,
    StorageAdapter,
    StorageError,
    TransientError,
    hasher_factory,
    get_http_client,
    normalize_rel,
    parse_http_date,
    parse_retry_after,
    retry_call,
    sha256_file,
    stream_to_file,
)

_DAV = '{DAV:}'
_TMP_SUFFIX = '.cfs-tmp'

# MKCOL results that mean "the collection is there" (405 = already exists,
# 201 = created, 200/204 = server-specific variants, 3xx = redirect handled).
_DIR_OK = (200, 201, 204, 405)

# Parent directories we already created/probed, keyed by server origin so the
# cache survives the per-run adapter rebuilds (that is the whole point).
_DIR_CACHE: Dict[str, set] = {}
_DIR_CACHE_MAX = 20000


class WebDAVError(StorageError):
    pass


class WebDAVClient(StorageAdapter):
    """WebDAV client using HTTP Basic auth, retry/backoff, and atomic temp-upload."""
    kind = 'webdav'
    supports_delta = False
    supports_quickxor = False

    def __init__(self, server_url, username='', password='', timeout=45,
                 max_retries=4, list_depth=None):
        self.server_url = (server_url or '').strip().rstrip('/')
        self.username = username or ''
        self.password = password or ''
        self.timeout = timeout
        self.max_retries = max_retries
        self.list_depth = (list_depth or (
            'infinity' if feature('webdav_depth_infinity') else '1')).strip().lower()
        if not self.server_url.lower().startswith(('http://', 'https://')):
            raise PermanentError('WebDAV 地址必须以 http:// 或 https:// 开头。')
        parts = urllib.parse.urlsplit(self.server_url)
        self.origin = '%s://%s' % (parts.scheme, parts.netloc)
        self._http = get_http_client('webdav:' + self.origin, timeout=timeout)

    # ------------------------------------------------------------------ auth --
    def _auth_header(self) -> Optional[str]:
        if not (self.username or self.password):
            return None
        token = ('%s:%s' % (self.username, self.password)).encode('utf-8')
        return 'Basic ' + base64.b64encode(token).decode('ascii')

    # --------------------------------------------------------------- request --
    def _error_for(self, method, url, resp):
        """Map an error response onto the shared exception vocabulary."""
        try:
            detail = (resp.read(2048) or b'').decode('utf-8', 'replace')
        except Exception:
            detail = ''
        code = resp.status
        if code in (401, 403):
            return AuthError('WebDAV 认证或权限失败（HTTP %s）：%s' % (code, detail[:300]))
        if code == 404:
            return NotFoundError('WebDAV 路径不存在（HTTP 404）：%s' % url)
        if code == 409:
            return ConflictError('WebDAV 父级不存在或存在锁（HTTP 409）：%s' % detail[:200])
        if code == 412:
            return ConflictError('WebDAV 条件写入冲突（HTTP 412）：远端文件已被修改。')
        if code == 423 or code == 429:
            err = TransientError('WebDAV %s 临时错误：HTTP %s %s' % (method, code, detail[:300]))
            err.retry_after = parse_retry_after(resp.getheader('Retry-After')) or (30.0 if code == 423 else None)
            return err
        if code >= 500:
            err = TransientError('WebDAV %s 临时错误：HTTP %s %s' % (method, code, detail[:300]))
            err.retry_after = parse_retry_after(resp.getheader('Retry-After'))
            return err
        return WebDAVError('WebDAV %s 失败：HTTP %s %s' % (method, code, detail[:300]))

    def _request(self, method, url, data=None, headers=None, allow_status=(), cancel_event=None):
        """Return ``(status, body, headers)``; the pooled transport keeps the socket."""
        hdrs = dict(headers or {})
        auth = self._auth_header()
        if auth:
            hdrs.setdefault('Authorization', auth)
        allow = set(allow_status or ())

        def call():
            if hasattr(data, 'seek'):
                try:
                    data.seek(0)
                except Exception:
                    pass
            resp = self._http.request(method, url, headers=hdrs, body=data,
                                      timeout=self.timeout, cancel_event=cancel_event)
            try:
                if resp.status in allow:
                    return resp.status, b'', {}
                if resp.status >= 400:
                    if data is not None:
                        # We sent a body; a server that rejects early may not have
                        # read it, so don't hand this socket the next request.
                        resp.allow_reuse = False
                    raise self._error_for(method, url, resp)
                wants_body = method in ('GET', 'PROPFIND', 'REPORT')
                body = resp.read() if wants_body else resp.read(65536)
                return resp.status, (body or b''), {
                    k.lower(): v for k, v in (resp.headers or {}).items()}
            finally:
                resp.close()

        return retry_call(call, max_attempts=self.max_retries, cancel_event=cancel_event)

    # --------------------------------------------------------------- helpers --
    @staticmethod
    def _segments(path):
        return [
            urllib.parse.quote(x, safe='')
            for x in str(path or '').replace('\\', '/').split('/')
            if x and x != '.'
        ]

    def _url(self, segments):
        return self.server_url + '/' + '/'.join(segments)

    def _dir_cache(self):
        return _DIR_CACHE.setdefault(self.origin, set())

    def _cache_dir(self, key):
        cache = self._dir_cache()
        if len(cache) >= _DIR_CACHE_MAX:
            cache.clear()
        cache.add(key)

    # ------------------------------------------------------------ collections --
    def ensure_directory(self, remote_path):
        parts = self._segments(remote_path)
        if not parts:
            return True
        cache = self._dir_cache()
        # longest known prefix: a created leaf implies every ancestor exists
        known = 0
        for i in range(len(parts), 0, -1):
            if '/'.join(parts[:i]) in cache:
                known = i
                break
        current = list(parts[:known])
        for segment in parts[known:]:
            current.append(segment)
            key = '/'.join(current)
            if key in cache:
                continue
            status, _, _ = self._request('MKCOL', self._url(current),
                                         allow_status=(301, 302, 405, 409))
            if status in (200, 201, 204, 405, 301, 302):
                self._cache_dir(key)
                continue
            if status == 409:
                # an ancestor vanished (or the server hides it): walk from root
                for seg in parts:
                    current = list(parts[:parts.index(seg) + 1])
                    st, _, _ = self._request('MKCOL', self._url(current),
                                             allow_status=(301, 302))
                    if st not in (200, 201, 204, 405, 301, 302):
                        raise WebDAVError('创建远程目录失败：HTTP %s' % st)
                    self._cache_dir('/'.join(current))
                return True
            raise WebDAVError('创建远程目录失败：HTTP %s' % status)
        return True

    def head_metadata(self, remote_path: str) -> Optional[FileEntry]:
        parts = self._segments(remote_path)
        if not parts:
            return None
        try:
            status, _, hdrs = self._request('HEAD', self._url(parts))
        except NotFoundError:
            return None
        if status != 200:
            return None
        etag = size = mtime = None
        for k, v in hdrs.items():
            if k == 'etag':
                etag = v.strip().strip('"')
            elif k == 'content-length':
                try:
                    size = int(v)
                except ValueError:
                    pass
            elif k == 'last-modified':
                mtime = parse_http_date(v)
        return FileEntry(rel_path=normalize_rel(remote_path), is_dir=False,
                         size=size, mtime=mtime, etag=etag)

    # ---------------------------------------------------------------- upload --
    def _put_file(self, local_path: str, url: str, extra_headers=None, cancel_event=None):
        size = os.path.getsize(local_path)
        hdrs = {
            'Content-Type': 'application/octet-stream',
            'Content-Length': str(size),
        }
        if extra_headers:
            hdrs.update(extra_headers)
        with open(local_path, 'rb') as f:
            status, _, resp_hdrs = self._request('PUT', url, data=f, headers=hdrs,
                                                 cancel_event=cancel_event)
        if status not in (200, 201, 204):
            raise WebDAVError('上传文件失败：HTTP %s' % status)
        etag = None
        for k, v in resp_hdrs.items():
            if k == 'etag':
                etag = v.strip().strip('"')
                break
        return status, etag

    def _entry_after_upload(self, remote_path, local_path, etag, precomputed_hash=None):
        """Build the post-upload entry from data we already have.

        0.9.0 did a HEAD request *and* a second full read of the file for
        SHA-256 after every PUT. The PUT response already carries the ETag on
        the servers we target, and size/mtime are local facts, so both extras
        are gone; callers that already hashed (the snapshot does it while
        copying) pass ``precomputed_hash``.
        """
        try:
            st = os.stat(local_path)
            size, mtime = st.st_size, st.st_mtime
        except OSError:
            size = mtime = None
        return FileEntry(
            rel_path=normalize_rel(remote_path),
            is_dir=False,
            size=size,
            mtime=mtime,
            etag=etag,
            file_hash=precomputed_hash or '',
        )

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        expected_etag: Optional[str] = None,
        cancel_event=None,
        precomputed_hash: Optional[str] = None,
    ) -> FileEntry:
        parts = self._segments(remote_path)
        if not parts:
            raise PermanentError('远程文件路径为空。')
        parent = '/'.join(urllib.parse.unquote(x) for x in parts[:-1])
        if parent:
            self.ensure_directory(parent)
        final_url = self._url(parts)
        cond_headers = {}
        if expected_etag:
            tag = expected_etag if expected_etag.startswith('"') else '"%s"' % expected_etag
            cond_headers['If-Match'] = tag

        digest = precomputed_hash or ''
        # Atomic upload via temporary file + MOVE when no strict If-Match is required
        if not cond_headers:
            tmp_parts = parts[:-1] + [urllib.parse.quote(
                urllib.parse.unquote(parts[-1]) + _TMP_SUFFIX, safe='')]
            tmp_url = self._url(tmp_parts)
            try:
                _, tmp_etag = self._put_file(local_path, tmp_url, cancel_event=cancel_event)
                status, _, _ = self._request(
                    'MOVE', tmp_url,
                    headers={'Destination': final_url, 'Overwrite': 'T'},
                    cancel_event=cancel_event)
                if status in (200, 201, 204):
                    if not digest:
                        digest = sha256_file(local_path, cancel_event=cancel_event)
                    return self._entry_after_upload(remote_path, local_path, tmp_etag, digest)
            except (ConflictError, AuthError):
                raise
            except Exception:
                # Some servers disallow MOVE overwrite: clean up temp, fall back to PUT
                try:
                    self._request('DELETE', tmp_url, allow_status=(404,))
                except Exception:
                    pass

        _, etag = self._put_file(local_path, final_url, extra_headers=cond_headers,
                                cancel_event=cancel_event)
        if not digest:
            digest = sha256_file(local_path, cancel_event=cancel_event)
        return self._entry_after_upload(remote_path, local_path, etag, digest)

    # -------------------------------------------------------------- listing --
    def propfind(self, url, depth='1'):
        body = (
            b"<?xml version='1.0' encoding='utf-8'?>"
            b"<d:propfind xmlns:d='DAV:'>"
            b"<d:prop><d:resourcetype/><d:getcontentlength/><d:getetag/>"
            b"<d:getlastmodified/><d:creationdate/></d:prop>"
            b"</d:propfind>"
        )
        status, data, _ = self._request(
            'PROPFIND', url, data=body,
            headers={'Depth': depth, 'Content-Type': 'application/xml; charset=utf-8'})
        if status not in (200, 207):
            raise WebDAVError('读取远程目录失败：HTTP %s' % status)
        return data

    def _parse_multistatus(self, data, base_abs_path):
        """Parse a Multi-Status body into ``{rel: FileEntry}``.

        ``base_abs_path`` is the decoded, un-trailing-slashed server path of
        the collection being listed; entries outside it (and the collection
        itself) are dropped.  Returns ``None`` when the body carries no
        ``<response>`` elements at all, so the caller can fall back.
        """
        try:
            root = ET.fromstring(data)
        except Exception as e:
            raise WebDAVError('解析 WebDAV 目录响应失败：%s' % e)
        found = {}
        prefix = base_abs_path.rstrip('/') + '/'
        seen = 0
        for response in root.iter(_DAV + 'response'):
            seen += 1
            href = response.findtext(_DAV + 'href')
            if not href:
                continue
            raw = urllib.parse.urlsplit(href).path  # drop any mount prefix in query
            path = urllib.parse.unquote(raw).rstrip('/')
            if not path or path == base_abs_path.rstrip('/'):
                continue
            if not path.startswith(prefix):
                continue
            rel = path[len(prefix):]
            if not rel or rel.endswith(_TMP_SUFFIX):
                continue
            # <prop> lives under <propstat> in the general case and, for some
            # servers, directly under <response>.
            prop = response.find(_DAV + 'prop')
            if prop is None:
                props = response.findall('.//' + _DAV + 'prop')
                prop = props[0] if props else None
            if prop is None:
                continue
            rt = prop.find(_DAV + 'resourcetype')
            is_dir = rt is not None and rt.find(_DAV + 'collection') is not None
            if not is_dir:
                # some servers omit resourcetype entirely for collections
                is_dir = prop.find(_DAV + 'collection') is not None
            size = None
            raw_size = prop.findtext(_DAV + 'getcontentlength')
            if raw_size is not None and str(raw_size).strip():
                try:
                    size = int(str(raw_size).strip())
                except ValueError:
                    size = None
            if size is None and not is_dir:
                raw_type = prop.findtext(_DAV + 'getcontenttype') or ''
                if 'x-collection' in raw_type:
                    is_dir = True
            raw_etag = prop.findtext(_DAV + 'getetag')
            found[rel] = FileEntry(
                rel_path=rel,
                is_dir=is_dir,
                size=size,
                mtime=parse_http_date(prop.findtext(_DAV + 'getlastmodified')),
                etag=raw_etag.strip().strip('W/"') if raw_etag else None,
                extra={'href': href},
            )
        if not seen:
            return None
        return found

    def list_recursive(self, remote_path: str) -> Dict[str, FileEntry]:
        base_parts = self._segments(remote_path)
        base_url = self._url(base_parts)
        base_abs = urllib.parse.unquote(urllib.parse.urlsplit(base_url).path).rstrip('/')

        # one round trip for the whole tree when the server allows it
        if self.list_depth == 'infinity':
            try:
                data = self.propfind(base_url, 'infinity')
                found = self._parse_multistatus(data, base_abs)
                if found is not None:
                    return found
            except Exception:
                # Refused (Jianguoyun sends 403, some NAS 400) or truncated:
                # fall back to the per-directory walk. A real credential or
                # missing-root problem still surfaces from the walk below.
                pass

        queue = [base_url]
        found = {}
        visited = set()
        while queue:
            folder_url = queue.pop(0)
            norm_folder = folder_url.rstrip('/')
            if norm_folder in visited:
                continue
            visited.add(norm_folder)
            try:
                data = self.propfind(folder_url, '1')
            except NotFoundError:
                if norm_folder == base_abs:
                    return {}
                continue
            part = self._parse_multistatus(data, base_abs)
            if not part:
                continue
            for rel, entry in part.items():
                found[rel] = entry
                if entry.is_dir:
                    queue.append(norm_folder + '/' + '/'.join(
                        urllib.parse.quote(seg, safe='') for seg in rel.split('/')))
        return found

    # ------------------------------------------------------------- download --
    def _open_stream(self, remote_path, range_start, cancel_event=None):
        url = self._url(self._segments(remote_path))
        headers = {}
        auth = self._auth_header()
        if auth:
            # This streaming path bypasses _request(), so it must attach Basic
            # auth itself. Real servers (Jianguoyun etc.) reject an anonymous
            # GET with HTTP 401 even though PROPFIND/PUT authenticated fine.
            headers['Authorization'] = auth
        if range_start:
            headers['Range'] = 'bytes=%d-' % range_start
        return self._http.request('GET', url, headers=headers, timeout=self.timeout,
                                  cancel_event=cancel_event), url

    def _download_error(self, resp, url):
        code = resp.status
        if code == 404:
            return NotFoundError('远端文件不存在：HTTP 404')
        if code in (401, 403):
            return AuthError('WebDAV 下载认证失败：HTTP %s' % code)
        if code == 416:
            return TransientError('WebDAV 断点范围无效（HTTP 416），将重新下载')
        if code in (423, 429) or code >= 500:
            err = TransientError('WebDAV 下载临时错误：HTTP %s' % code)
            err.retry_after = parse_retry_after(resp.getheader('Retry-After'))
            return err
        return WebDAVError('下载文件失败：HTTP %s' % code)

    def download_file(self, remote_path: str, local_path: str, cancel_event=None) -> str:
        return self._download(remote_path, local_path, cancel_event, hasher_factory=None)[0]

    def download_file_and_hash(self, remote_path: str, local_path: str,
                               algorithm: str = 'sha256', cancel_event=None):
        """Stream to disk and hash in the same pass (no second file read).

        ``algorithm`` is ``sha256``/``md5``/``quickxor`` (see
        :func:`storage_base.hasher_factory`); pass ``''`` to skip hashing.
        Returns ``(local_path, digest)``.
        """
        return self._download(remote_path, local_path, cancel_event,
                              hasher_factory=hasher_factory(algorithm))

    def _download(self, remote_path, local_path, cancel_event, hasher_factory):
        directory = os.path.dirname(os.path.abspath(local_path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        # A leftover file from an earlier run must never be resumed into: it can
        # be a different revision of the same path (state/temp is reused).
        # Truncate first, then resume only across attempts inside THIS call.
        with open(local_path, 'wb'):
            pass
        state = {'start': 0, 'digest': ''}

        def call():
            hasher = hasher_factory() if hasher_factory else None
            resume = state['start']
            try:
                resp, url = self._open_stream(remote_path, resume, cancel_event)
            except StorageError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                raise TransientError('WebDAV 连接失败：%s' % exc)
            try:
                try:
                    if resp.status not in (200, 206):
                        raise self._download_error(resp, url)
                    if resp.status == 200 and resume:
                        resume = 0     # server ignored Range: start over
                    written, digest = stream_to_file(
                        resp, local_path, cancel_event=cancel_event,
                        hasher=hasher, resume_from=resume)
                except StorageError:
                    raise
                except (OSError, http.client.HTTPException) as exc:
                    # Dropped/stalled body: keep the bytes already on disk and let
                    # the next attempt resume with Range instead of restarting,
                    # which is what 0.9.0 could not do at all.
                    state['start'] = _file_size(local_path)
                    raise TransientError('WebDAV 下载中断：%s' % exc)
                state['start'] = resume + written
                state['digest'] = digest
                expected = resp.getheader('Content-Range')
                size_hdr = resp.getheader('Content-Length')
                if resp.status == 206 and expected:
                    try:
                        total = int(expected.split('/')[-1])
                        if resume + written != total:
                            raise TransientError('WebDAV 下载不完整：%d/%d' % (resume + written, total))
                    except ValueError:
                        pass
                elif size_hdr:
                    try:
                        if written < int(size_hdr):
                            raise TransientError('WebDAV 下载中断：%s' % remote_path)
                    except ValueError:
                        pass
            finally:
                resp.close()
            return local_path

        path = retry_call(call, max_attempts=self.max_retries, cancel_event=cancel_event)
        return path, state['digest']

    # ------------------------------------------------------- delete / move ----
    def delete(self, remote_path: str) -> bool:
        status, _, _ = self._request('DELETE', self._url(self._segments(remote_path)),
                                     allow_status=(404,))
        if status not in (200, 202, 204, 404):
            raise WebDAVError('删除远程文件失败：HTTP %s' % status)
        return True

    def move(self, source_path: str, destination_path: str, overwrite: bool = False) -> bool:
        src_parts = self._segments(source_path)
        dst_parts = self._segments(destination_path)
        parent = '/'.join(urllib.parse.unquote(x) for x in dst_parts[:-1])
        if parent:
            self.ensure_directory(parent)
        status, _, _ = self._request(
            'MOVE', self._url(src_parts),
            headers={'Destination': self._url(dst_parts),
                     'Overwrite': 'T' if overwrite else 'F'})
        if status not in (200, 201, 204):
            raise WebDAVError('移动远程文件失败：HTTP %s' % status)
        self._cache_dir('/'.join(dst_parts))
        return True

    def test(self, remote_path: str = '') -> int:
        url = self.server_url
        path_parts = self._segments(remote_path)
        if path_parts:
            url += '/' + '/'.join(path_parts)
        status, _, _ = self._request('PROPFIND', url,
                                     headers={'Depth': '0', 'Content-Length': '0'})
        return status

    def close(self):
        self._http = None


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def clear_dir_cache(origin: Optional[str] = None):
    """Forget remembered collections (used after a rename/reset or in tests)."""
    if origin:
        _DIR_CACHE.pop(origin, None)
    else:
        _DIR_CACHE.clear()
