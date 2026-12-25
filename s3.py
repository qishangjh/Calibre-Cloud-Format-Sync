# -*- coding: utf-8 -*-
"""Dependency-free S3-compatible storage adapter (AWS Signature V4).

Preserved from v0.6.0; wrapped with StorageAdapter interface for future UI exposure.

P0 changes: requests now run on the shared keep-alive pool in ``storage_base`` (v0.6/0.9
opened a brand new TCP+TLS connection for every single PUT, so a 600-book library paid
600 handshakes), HTTP statuses are classified so transient failures actually retry,
``cancel_event`` is honoured, downloads resume with ``Range``, and ``upload_file`` can
reuse a hash the sync engine already computed instead of reading the book twice -- S3
needs the payload SHA-256 *inside* the signature, so without that hint the extra read is
unavoidable.
"""
import datetime
import hashlib
import hmac
import os
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, Optional, Tuple

from .models import FileEntry
from .storage_base import (
    AuthError,
    NotFoundError,
    PermanentError,
    StorageAdapter,
    StorageError,
    TransientError,
    get_http_client,
    normalize_rel,
    parse_http_date,
    retry_call,
    sha256_file,
    stream_to_file,
)


class S3Error(StorageError):
    pass


class S3Client(StorageAdapter):
    kind = 's3'
    supports_delta = False

    def __init__(self, endpoint, bucket, access_key, secret_key, region='auto',
                 timeout=60, max_retries=3):
        self.endpoint = (endpoint or '').strip().rstrip('/')
        self.bucket = (bucket or '').strip()
        self.access_key = (access_key or '').strip()
        self.secret_key = secret_key or ''
        self.region = (region or 'auto').strip() or 'auto'
        self.timeout = timeout
        self.max_retries = max(1, int(max_retries))
        if not self.endpoint.startswith(('https://', 'http://')):
            raise S3Error('S3 Endpoint 必须以 https:// 或 http:// 开头。')
        if not all((self.bucket, self.access_key, self.secret_key)):
            raise S3Error('请填写 Bucket、Access Key 和 Secret Key。')
        self.base = self.endpoint + '/' + urllib.parse.quote(self.bucket, safe='-_.~')

    # ------------------------------------------------------------------ signing
    @staticmethod
    def _hmac(key, msg):
        return hmac.new(key, msg.encode('utf-8'), hashlib.sha256).digest()

    def _signing_key(self, date):
        k_date = self._hmac(('AWS4' + self.secret_key).encode('utf-8'), date)
        k_region = self._hmac(k_date, self.region)
        k_service = self._hmac(k_region, 's3')
        return self._hmac(k_service, 'aws4_request')

    def _presign(self, method, key, query, headers, payload_hash):
        """Return (url, signed_headers). Byte-for-byte the v0.6.0 canonicalisation."""
        query = query or {}
        headers = dict(headers or {})
        endpoint_parts = urllib.parse.urlsplit(self.endpoint)
        key_path = '/'.join(urllib.parse.quote(x, safe='-_.~') for x in str(key or '').split('/') if x)
        base_path = endpoint_parts.path.rstrip('/')
        canonical_uri = base_path + '/' + urllib.parse.quote(self.bucket, safe='-_.~') + (('/' + key_path) if key_path else '')
        query_pairs = []
        for k, v in query.items():
            vals = v if isinstance(v, (list, tuple)) else [v]
            for value in vals:
                query_pairs.append((urllib.parse.quote(str(k), safe='-_.~'), urllib.parse.quote(str(value), safe='-_.~')))
        canonical_query = '&'.join('%s=%s' % p for p in sorted(query_pairs))
        host = endpoint_parts.netloc
        now = datetime.datetime.utcnow()
        amz_date = now.strftime('%Y%m%dT%H%M%SZ')
        date_stamp = now.strftime('%Y%m%d')
        if payload_hash is None:
            payload_hash = hashlib.sha256(b'').hexdigest()
        headers.update({'Host': host, 'x-amz-content-sha256': payload_hash, 'x-amz-date': amz_date})
        normalized = {k.lower().strip(): ' '.join(str(v).strip().split()) for k, v in headers.items()}
        signed_names = ';'.join(sorted(normalized))
        canonical_headers = ''.join('%s:%s\n' % (k, normalized[k]) for k in sorted(normalized))
        canonical_request = '\n'.join([method, canonical_uri, canonical_query, canonical_headers, signed_names, payload_hash])
        scope = '%s/%s/s3/aws4_request' % (date_stamp, self.region)
        string_to_sign = '\n'.join(['AWS4-HMAC-SHA256', amz_date, scope,
                                    hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()])
        signature = hmac.new(self._signing_key(date_stamp), string_to_sign.encode('utf-8'),
                             hashlib.sha256).hexdigest()
        headers['Authorization'] = 'AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s' % (
            self.access_key, scope, signed_names, signature
        )
        url = urllib.parse.urlunsplit((endpoint_parts.scheme, endpoint_parts.netloc,
                                       canonical_uri, canonical_query, ''))
        return url, headers

    # ------------------------------------------------------------------- errors
    @staticmethod
    def _classify(status, method, detail, headers=None):
        try:
            retry_after = parse_retry_after(dict(headers or {}).get('retry-after'))
        except (TypeError, ValueError):
            retry_after = None
        if status in (401, 403):
            return AuthError('S3 %s 鉴权失败：HTTP %s %s' % (method, status, detail[:400]))
        if status == 404:
            return NotFoundError('S3 %s 失败：对象不存在（HTTP 404）' % method)
        if status == 412:
            return ConflictError('S3 %s 条件写入冲突（HTTP 412）：对象已被修改。' % method)
        if status == 429 or status >= 500:
            err = TransientError('S3 %s 失败：HTTP %s %s' % (method, status, detail[:400]))
            err.retry_after = retry_after
            return err
        return PermanentError('S3 %s 失败：HTTP %s %s' % (method, status, detail[:400]))

    # ----------------------------------------------------------------- transport
    def _request(self, method, key='', query=None, body=None, headers=None,
                 payload_hash=None, stream_to=None, cancel_event=None,
                 expected_size=None, hasher=None, resume_from=0):
        url, signed = self._presign(method, key, query, headers, payload_hash)
        client = get_http_client('s3', timeout=self.timeout)

        def once():
            if hasattr(body, 'seek'):
                try:
                    body.seek(0)
                except OSError:
                    pass
            resp = client.request(method, url, headers=signed, body=body,
                                  cancel_event=cancel_event)
            try:
                if resp.status >= 400:
                    detail = ''
                    try:
                        detail = (resp.read(2048) or b'').decode('utf-8', 'replace')
                    except Exception:
                        pass
                    if resp.status == 301:
                        # Wrong region/bucket endpoint: retrying is pointless.
                        raise PermanentError('S3 %s 失败：HTTP 301，Endpoint 或区域不正确 %s'
                                             % (method, detail[:200]))
                    raise self._classify(resp.status, method, detail, resp.headers)
                if stream_to:
                    stream_to_file(resp, stream_to, cancel_event=cancel_event,
                                   hasher=hasher, resume_from=resume_from)
                    return resp.status, b''
                return resp.status, resp.read()
            finally:
                resp.close()

        try:
            return retry_call(once, max_attempts=self.max_retries, cancel_event=cancel_event)
        except StorageError:
            raise
        except Exception as e:                      # keep 0.9's error surface
            raise S3Error('S3 %s 网络错误：%s' % (method, e))

    # ------------------------------------------------------------------- adapter
    def ensure_directory(self, remote_path: str) -> bool:
        return True

    def test(self, remote_path: str = '') -> int:
        status, _ = self._request('GET', query={'list-type': '2', 'max-keys': '1',
                                               'prefix': str(remote_path or '').strip('/')})
        return status

    def list_recursive(self, remote_path: str) -> Dict[str, FileEntry]:
        prefix = str(remote_path or '').strip('/')
        if prefix:
            prefix += '/'
        found: Dict[str, FileEntry] = {}
        token = None
        while True:
            query = {'list-type': '2', 'prefix': prefix, 'max-keys': '1000'}
            if token:
                query['continuation-token'] = token
            _, data = self._request('GET', query=query)
            try:
                root = ET.fromstring(data)
            except Exception as e:
                raise S3Error('解析 S3 列表响应失败：%s' % e)
            ns = {'s3': 'http://s3.amazonaws.com/doc/2006-03-01/'}
            for obj in root.findall('.//s3:Contents', ns):
                key = obj.findtext('s3:Key', default='', namespaces=ns)
                if not key or key.endswith('/') or not key.startswith(prefix):
                    continue
                rel = key[len(prefix):]
                raw_size = obj.findtext('s3:Size', default='', namespaces=ns)
                try:
                    size = int(raw_size) if raw_size else None
                except ValueError:
                    size = None
                found[rel] = FileEntry(
                    rel_path=rel,
                    is_dir=False,
                    etag=(obj.findtext('s3:ETag', default='', namespaces=ns) or '').strip('"'),
                    size=size,
                    mtime=parse_http_date(obj.findtext('s3:LastModified', default='', namespaces=ns)),
                )
            truncated = root.findtext('s3:IsTruncated', default='false', namespaces=ns).lower() == 'true'
            token = root.findtext('s3:NextContinuationToken', default='', namespaces=ns)
            if not truncated or not token:
                break
        return found

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        expected_etag: Optional[str] = None,
        cancel_event=None,
        precomputed_hash: Optional[str] = None,
    ) -> FileEntry:
        size = os.path.getsize(local_path)
        key = str(remote_path).strip('/')
        # SigV4 puts the payload SHA-256 into the signature, so it must be known before
        # the bytes go out. When sync_engine already hashed this file (it always does for
        # outgoing books) reuse it: that removes a full read per book.
        digest = (precomputed_hash or '') if precomputed_hash and len(precomputed_hash) == 64 \
            else sha256_file(local_path)
        headers = {'Content-Type': 'application/octet-stream', 'Content-Length': str(size)}
        if expected_etag:
            headers['x-amz-if-match'] = expected_etag
        with open(local_path, 'rb') as f:
            status, _ = self._request('PUT', key=key, body=f, headers=headers,
                                      payload_hash=digest, cancel_event=cancel_event)
        # The PUT response already carries the stored ETag, so no follow-up HEAD is
        # needed (0.9 paid an extra round trip for it in the other adapters).
        return FileEntry(rel_path=normalize_rel(remote_path), is_dir=False, size=size,
                         file_hash=digest)

    def download_file(self, remote_path: str, local_path: str, cancel_event=None) -> str:
        key = str(remote_path).strip('/')
        with open(local_path, 'wb'):
            pass
        self._request('GET', key=key, stream_to=local_path, cancel_event=cancel_event)
        return local_path

    def download_file_and_hash(self, remote_path: str, local_path: str,
                              algorithm: str = 'sha256',
                              cancel_event=None) -> Tuple[str, str]:
        """GET with in-flight hashing + Range resume. Returns (local_path, hexdigest).

        Range is signed, so every attempt re-presigns with the current byte offset; a
        fresh hasher is rebuilt from the already-downloaded prefix on resume.
        """
        key = str(remote_path).strip('/')
        with open(local_path, 'wb'):
            pass
        client = get_http_client('s3', timeout=self.timeout)
        empty = hashlib.sha256(b'').hexdigest()
        state = {'start': 0, 'digest': ''}

        def once():
            headers = {'Range': 'bytes=%d-' % state['start']} if state['start'] else None
            url, signed = self._presign('GET', key, None, headers, empty)
            hasher = hasher_factory(algorithm)() if algorithm else None
            resp = client.request('GET', url, headers=signed, cancel_event=cancel_event)
            try:
                if resp.status >= 400:
                    detail = ''
                    try:
                        detail = (resp.read(2048) or b'').decode('utf-8', 'replace')
                    except Exception:
                        pass
                    raise self._classify(resp.status, 'GET', detail, resp.headers)
                if resp.status == 200 and state['start']:
                    state['start'] = 0     # server ignored Range: restart cleanly
                    hasher = hasher_factory(algorithm)() if algorithm else None
                written, state['digest'] = stream_to_file(
                    resp, local_path, cancel_event=cancel_event, hasher=hasher,
                    resume_from=state['start'])
                state['start'] += written
                return True
            finally:
                resp.close()

        retry_call(once, max_attempts=self.max_retries, cancel_event=cancel_event)
        return local_path, state['digest']

    def delete(self, remote_path: str) -> bool:
        self._request('DELETE', key=str(remote_path).strip('/'))
        return True

    def move(self, source_path: str, destination_path: str, overwrite: bool = False) -> bool:
        src = '/' + self.bucket + '/' + urllib.parse.quote(str(source_path).strip('/'), safe='/')
        _, response = self._request(
            'PUT',
            key=str(destination_path).strip('/'),
            headers={'x-amz-copy-source': urllib.parse.quote(src, safe='/')},
            payload_hash=hashlib.sha256(b'').hexdigest(),
        )
        if response and b'<Error>' in response:
            raise S3Error('S3 CopyObject 返回错误：%s' % response[:400].decode('utf-8', 'replace'))
        self.delete(source_path)
        return True
