# -*- coding: utf-8 -*-
"""Microsoft Graph / OneDrive adapter aligned with Obsidian OneDrive Sync:
- Account types: personal (consumers), work-school (organizations), tenant (<tenantId>)
- Access modes: app-folder (/me/drive/special/approot) and full-access (/me/drive/root)
- Default Client ID for personal accounts + optional custom Client ID (required for work/school)
- Device Code Flow with AADSTS Entra error mapping & slow_down / cancel handling
- Single-flight token refresh & rotation persistence
- Graph Delta API with deltaLink persistence & 410 full-rescan fallback
- Dynamic 320 KiB-aligned Upload Session with nextExpectedRanges resume
"""
import http.client
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

from .models import FileEntry
from .storage_base import (
    feature,
    AuthError,
    NotFoundError,
    PermanentError,
    StorageAdapter,
    StorageError,
    TransientError,
    get_http_client,
    hasher_factory,
    normalize_rel,
    parse_http_date,
    retry_call,
    sha256_file,
    stream_to_file,
    QuickXorHasher,
    quickxor_bytes,
)

IDENTITY_HOST = 'https://login.microsoftonline.com'
GRAPH = 'https://graph.microsoft.com/v1.0'
TENANT_ID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9.-]*$')

# Account types & access modes
ACCOUNT_PERSONAL = 'personal'
ACCOUNT_WORK_SCHOOL = 'work-school'
ACCOUNT_TENANT = 'tenant'
ACCESS_APP_FOLDER = 'app-folder'
ACCESS_FULL = 'full-access'

# Built-in public client ID referenced from the user-provided Obsidian OneDrive Sync plugin
# (personal accounts can connect out of the box; users can override with their own Entra app ID).
DEFAULT_ONEDRIVE_CLIENT_ID = '49ec1ec3-7237-4b7b-89e0-aeb6565fc70b'

OAUTH_SCOPES_APP_FOLDER = ['User.Read', 'Files.ReadWrite.AppFolder', 'offline_access']
OAUTH_SCOPES_FULL_ACCESS = ['User.Read', 'Files.ReadWrite.All', 'offline_access']
OAUTH_SCOPES_WORK_SCHOOL = ['User.Read', 'Files.ReadWrite.All', 'offline_access']

# Upload chunking constants aligned to OneDrive API requirements
SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024   # 4 MiB
MIN_CHUNK_SIZE = 327680                 # 320 KiB
MAX_CHUNK_SIZE = 62914560               # 60 MiB
TARGET_CHUNKS_PER_FILE = 20
MAX_SESSION_RESUMES = 3
TOKEN_REFRESH_BUFFER_SEC = 120          # 2 minutes

CONDITIONAL_ACCESS_CODES = ('AADSTS53003',)
APP_NOT_AUTHORIZED_CODES = ('AADSTS700016', 'AADSTS65001', 'AADSTS90094')
ACCOUNT_TYPE_MISMATCH_CODES = ('AADSTS50020', 'AADSTS90072')

# Only the facets the sync engine actually reads. Graph returns thumbnails,
# versions, web URLs and permission blobs otherwise, which is several times the
# bytes over a large library.
_SELECT = ('$select=id,name,size,lastModifiedDateTime,file,folder,'
           'parentReference,eTag')
DELTA_PAGE_QUERY = '%s&$top=200' % _SELECT

# --- caches that outlive a client object -----------------------------------
# A sync run builds a fresh OneDriveClient for every connect/save, so 0.9.0's
# per-instance ``_folder_id_cache`` / ``_item_id_cache`` died with each client:
# every single upload re-resolved its parent folders from the drive root with
# one GET per path segment. These dicts live at module level, keyed by account,
# and are filled from the ``parentReference`` data that delta and children
# responses already carry -- so resolving a parent is normally a dict lookup
# instead of a round trip. Cleared on move/delete and on a stale-id miss.
_ACCOUNT_CACHE: Dict[str, dict] = {}
_ACCOUNT_CACHE_LOCK = threading.Lock()
_ACCOUNT_CACHE_MAX = 20000


def _account_cache(key: str) -> dict:
    with _ACCOUNT_CACHE_LOCK:
        entry = _ACCOUNT_CACHE.get(key)
        if entry is None:
            if len(_ACCOUNT_CACHE) >= 16:      # disconnected accounts
                _ACCOUNT_CACHE.clear()
            entry = {'folders': {}, 'items': {}, 'approot': None}
            _ACCOUNT_CACHE[key] = entry
        return entry


def clear_id_cache(account_key: Optional[str] = None) -> None:
    """Drop remembered item ids (used after a drive is changed elsewhere)."""
    with _ACCOUNT_CACHE_LOCK:
        if account_key is None:
            _ACCOUNT_CACHE.clear()
        else:
            _ACCOUNT_CACHE.pop(account_key, None)


class OneDriveError(StorageError):
    pass


class DeltaResetError(OneDriveError):
    """Raised when stored deltaLink is expired/invalid (HTTP 410)."""


def resolve_oauth_endpoints(account_type: str = ACCOUNT_PERSONAL, tenant_id: str = '') -> Dict[str, str]:
    acct = (account_type or ACCOUNT_PERSONAL).strip()
    if acct == ACCOUNT_PERSONAL:
        segment = 'consumers'
    elif acct == ACCOUNT_WORK_SCHOOL:
        segment = 'organizations'
    elif acct == ACCOUNT_TENANT:
        tid = str(tenant_id or '').strip()
        if not tid:
            raise PermanentError('租户账户类型需要填写租户 ID（Directory/Tenant ID）。')
        if not TENANT_ID_PATTERN.match(tid):
            raise PermanentError('租户 ID 格式无效：%s。' % tid)
        segment = tid
    else:
        segment = 'consumers'
    base = '%s/%s/oauth2/v2.0' % (IDENTITY_HOST, segment)
    return {
        'DEVICE_CODE': base + '/devicecode',
        'TOKEN': base + '/token',
        'AUTHORIZE': base + '/authorize',
    }


def resolve_oauth_scopes(account_type: str = ACCOUNT_PERSONAL, access_mode: str = ACCESS_APP_FOLDER) -> List[str]:
    if account_type != ACCOUNT_PERSONAL:
        return list(OAUTH_SCOPES_WORK_SCHOOL)
    if access_mode == ACCESS_FULL:
        return list(OAUTH_SCOPES_FULL_ACCESS)
    return list(OAUTH_SCOPES_APP_FOLDER)


def resolve_client_id(
    account_type: str = ACCOUNT_PERSONAL,
    use_custom_client_id: bool = False,
    custom_client_id: str = '',
) -> str:
    custom = str(custom_client_id or '').strip()
    if account_type != ACCOUNT_PERSONAL:
        if not custom:
            raise PermanentError('工作或学校账户必须填写您自己的自定义客户端 ID（Entra 应用注册）。')
        return custom
    if use_custom_client_id:
        if not custom:
            raise PermanentError('已开启「使用自定义客户端 ID」，请填写您的应用程序（客户端）ID。')
        return custom
    return DEFAULT_ONEDRIVE_CLIENT_ID


def map_entra_auth_error(error_code: str = '', error_description: str = '') -> Optional[str]:
    text = '%s %s' % (error_code or '', error_description or '')
    for code in CONDITIONAL_ACCESS_CODES:
        if re.search(r'\b' + re.escape(code) + r'\b', text):
            return '您所在组织的策略阻止了此登录方式（%s），请联系管理员或尝试其他设备。' % code
    for code in APP_NOT_AUTHORIZED_CODES:
        if re.search(r'\b' + re.escape(code) + r'\b', text):
            return '此应用程序尚未在您的组织中获得批准（%s），请让管理员批准应用注册。' % code
    for code in ACCOUNT_TYPE_MISMATCH_CODES:
        if re.search(r'\b' + re.escape(code) + r'\b', text):
            return '登录的账号与配置的账户类型不匹配（%s），请检查账户类型设置。' % code
    return None


def calculate_chunk_size(file_size: int) -> int:
    target = max(int(file_size // TARGET_CHUNKS_PER_FILE), MIN_CHUNK_SIZE)
    aligned = math.ceil(target / MIN_CHUNK_SIZE) * MIN_CHUNK_SIZE
    return min(aligned, MAX_CHUNK_SIZE)


def _parse_json_response(raw: bytes) -> dict:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode('utf-8'))
    except Exception:
        return {}


def _path_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _classify_http_error(code: int, detail: str, headers=None, context: str = 'OneDrive'):
    msg = '%s HTTP %s: %s' % (context, code, detail[:1000])
    if code == 410:
        raise DeltaResetError(msg)
    if code == 404 or 'itemNotFound' in detail:
        raise NotFoundError(msg)
    if code == 401 or code == 403:
        raise AuthError(msg)
    if code == 429 or code >= 500:
        err = TransientError(msg)
        ra = headers.get('Retry-After') if headers else None
        if ra:
            try:
                err.retry_after = float(ra)
            except ValueError:
                pass
        raise err
    raise OneDriveError(msg)


def _http_detail(resp) -> str:
    try:
        return (resp.read() or b'').decode('utf-8', 'replace')
    except Exception:
        return ''


def _oauth_error_from_body(detail: str) -> None:
    """Raise the Entra-mapped error for an OAuth failure body, if any."""
    try:
        parsed = json.loads(detail)
    except Exception:
        parsed = {}
    err_code = parsed.get('error', '')
    err_desc = parsed.get('error_description', '')
    mapped = map_entra_auth_error(str(err_code), str(err_desc))
    if mapped:
        raise AuthError(mapped)


def _json_request(url, data=None, headers=None, method=None, timeout=45, client=None):
    """Same contract as 0.9.0 (status, dict) over the keep-alive pool.

    ``urllib.request.urlopen`` handshakes a new TLS connection per call, which
    made device-code polling (~every 5 s for minutes) and token refresh needlessly
    slow; the pooled client keeps the identity connection warm.
    """
    body = data
    hdrs = dict(headers or {})
    if isinstance(data, dict):
        body = json.dumps(data).encode('utf-8')
        hdrs.setdefault('Content-Type', 'application/json')
    http = client if client is not None else get_http_client('onedrive-identity', timeout=timeout)
    try:
        resp = http.request(method or ('POST' if body is not None else 'GET'),
                            url, headers=hdrs, body=body, timeout=timeout)
    except (OSError, http.client.HTTPException) as e:
        raise TransientError('OneDrive 网络错误：%s' % e)
    except StorageError:
        raise
    except Exception as e:
        raise TransientError(str(e))
    try:
        if resp.status >= 400:
            # An OAuth/Graph error body we refused to send: the server may not
            # have drained our request body, so don't reuse that socket.
            if body is not None:
                resp.allow_reuse = False
            detail = _http_detail(resp) or str(resp.status)
            _oauth_error_from_body(detail)
            _classify_http_error(resp.status, detail, headers=resp.headers,
                                 context='Microsoft API')
        return resp.status, _parse_json_response(resp.read())
    finally:
        resp.close()


class OneDriveClient(StorageAdapter):
    kind = 'onedrive'
    supports_delta = True

    def __init__(
        self,
        client_id: str = '',
        token_data: Optional[dict] = None,
        timeout: int = 45,
        max_retries: int = 4,
        on_token_updated: Optional[Callable[[dict], None]] = None,
        account_type: str = ACCOUNT_PERSONAL,
        tenant_id: str = '',
        access_mode: str = ACCESS_APP_FOLDER,
    ):
        self.account_type = (account_type or ACCOUNT_PERSONAL).strip()
        self.tenant_id = str(tenant_id or '').strip()
        self.access_mode = ACCESS_FULL if self.account_type != ACCOUNT_PERSONAL else (access_mode or ACCESS_APP_FOLDER)
        self.client_id = str(client_id or '').strip() or (
            DEFAULT_ONEDRIVE_CLIENT_ID if self.account_type == ACCOUNT_PERSONAL else ''
        )
        if not self.client_id:
            raise PermanentError('请先填写 Microsoft 应用程序（客户端）ID。')
        self.endpoints = resolve_oauth_endpoints(self.account_type, self.tenant_id)
        self.scopes = resolve_oauth_scopes(self.account_type, self.access_mode)
        self.token_data = dict(token_data or {})
        self.timeout = timeout
        self.max_retries = max_retries
        self.on_token_updated = on_token_updated
        self._token_lock = threading.Lock()
        self.cache_key = '%s|%s|%s|%s' % (
            self.account_type, self.tenant_id, self.client_id, self.access_mode)
        cache = _account_cache(self.cache_key)
        self._cache = cache
        self._approot_id: Optional[str] = cache['approot']
        # Shared across client instances for this account (see _account_cache).
        self._folder_id_cache: Dict[str, str] = cache['folders']
        self._item_id_cache: Dict[str, str] = cache['items']
        # Off => use the folder-by-folder walk even though $delta exists.
        self.use_delta = bool(feature('onedrive_delta_listing'))
        self._graph = get_http_client('onedrive-graph', timeout=timeout)
        self._identity = get_http_client('onedrive-identity', timeout=timeout)
        self._xfer = get_http_client('onedrive-xfer', timeout=max(timeout, 120),
                                     max_idle_per_host=6)

    def _base_prefix(self) -> str:
        return '/me/drive/special/approot' if self.access_mode == ACCESS_APP_FOLDER else '/me/drive/root'

    def _encode_segment(self, name: str) -> str:
        # Strict single-segment encoding matching Graph OData requirements (avoid raw [], %, ', spaces, Unicode)
        return urllib.parse.quote(str(name), safe='-_.~')

    def _root_path(self, path: str, suffix: str = '') -> str:
        parts = [
            self._encode_segment(x)
            for x in str(path or '').replace('\\', '/').strip('/').split('/')
            if x
        ]
        base = self._base_prefix()
        if not parts:
            return '%s/%s' % (base, suffix) if suffix else base
        joined = '/'.join(parts)
        return '%s:/%s:/%s' % (base, joined, suffix) if suffix else '%s:/%s' % (base, joined)

    def _get_root_item_id(self) -> str:
        cached = self._folder_id_cache.get('')
        if cached and (self.access_mode != ACCESS_APP_FOLDER or self._approot_id == cached):
            return cached
        root_item = self._get_item('')
        rid = str(root_item['id'])
        self._folder_id_cache[''] = rid
        if self.access_mode == ACCESS_APP_FOLDER:
            self._approot_id = rid
            self._cache['approot'] = rid
        return rid

    # -- id/path bookkeeping -------------------------------------------------
    @staticmethod
    def _item_path(item: dict) -> str:
        """Path of a Graph item relative to the account root, e.g. 'Books/A.pdf'.

        ``parentReference.path`` looks like ``/me/drive/root:/Books``; the drive
        root item itself carries a ``root`` facet and no meaningful path.
        """
        if item.get('root') is not None:
            return ''
        ref = str((item.get('parentReference') or {}).get('path') or '')
        if ':/' in ref:
            base = ref.split(':/', 1)[1].strip('/')
        else:
            base = ''
        name = str(item.get('name') or '')
        return normalize_rel('/'.join(x for x in (base, name) if x))

    def _remember(self, item: dict, rel_path: str = '') -> None:
        """Index an item id by path so later calls skip the lookup GET.

        Listing and upload responses already contain ``id`` plus
        ``parentReference``, so this costs nothing extra -- 0.9.0 threw that
        information away and re-resolved every parent folder per upload.
        """
        iid = item.get('id')
        if not iid:
            return
        key = normalize_rel(rel_path) if rel_path else self._item_path(item)
        if not key:
            return
        target = self._folder_id_cache if 'folder' in item else self._item_id_cache
        if len(target) < _ACCOUNT_CACHE_MAX:
            target[key] = str(iid)
        else:
            target.clear()
            target[key] = str(iid)

    def _child_item_path(self, parent_id: str, name: str, suffix: str = '') -> str:
        enc = self._encode_segment(name)
        base = '/me/drive/items/%s:/%s' % (parent_id, enc)
        return '%s:/%s' % (base, suffix) if suffix else base

    def _ensure_directory_id(self, path: str) -> str:
        clean = str(path or '').replace('\\', '/').strip('/')
        if clean in self._folder_id_cache:
            return self._folder_id_cache[clean]
        parent_id = self._get_root_item_id()
        current = ''
        for part in [x for x in clean.split('/') if x]:
            current = current + '/' + part if current else part
            if current in self._folder_id_cache:
                parent_id = self._folder_id_cache[current]
                continue
            try:
                _, item = self._request('GET', self._child_item_path(parent_id, part))
                fid = str(item['id'])
            except NotFoundError:
                self._folder_id_cache.pop(current, None)
                try:
                    _, created = self._request('POST', '/me/drive/items/%s/children' % parent_id, {
                        'name': part,
                        'folder': {},
                        '@microsoft.graph.conflictBehavior': 'fail',
                    })
                    fid = str(created['id'])
                except OneDriveError as e:
                    if 'nameAlreadyExists' not in str(e):
                        raise
                    _, existing = self._request('GET', self._child_item_path(parent_id, part))
                    fid = str(existing['id'])
                self._remember(created, current)
            self._folder_id_cache[current] = fid
            parent_id = fid
        return parent_id

    # --- OAuth 2.0 Device Code Flow ---
    @staticmethod
    def begin_device_login(
        client_id: str = '',
        account_type: str = ACCOUNT_PERSONAL,
        tenant_id: str = '',
        access_mode: str = ACCESS_APP_FOLDER,
    ) -> dict:
        cid = str(client_id or '').strip()
        if not cid:
            if account_type == ACCOUNT_PERSONAL:
                cid = DEFAULT_ONEDRIVE_CLIENT_ID
            else:
                raise PermanentError('工作或学校账户必须填写自定义客户端 ID。')
        endpoints = resolve_oauth_endpoints(account_type, tenant_id)
        scopes = resolve_oauth_scopes(account_type, access_mode)
        _, data = _json_request(
            endpoints['DEVICE_CODE'],
            urllib.parse.urlencode({'client_id': cid, 'scope': ' '.join(scopes)}).encode('utf-8'),
            {'Content-Type': 'application/x-www-form-urlencoded'},
            timeout=30,
        )
        return data

    @staticmethod
    def poll_device_login(
        client_id: str,
        device_code: str,
        account_type: str = ACCOUNT_PERSONAL,
        tenant_id: str = '',
    ) -> Tuple[str, Optional[dict]]:
        cid = str(client_id or '').strip() or (
            DEFAULT_ONEDRIVE_CLIENT_ID if account_type == ACCOUNT_PERSONAL else ''
        )
        endpoints = resolve_oauth_endpoints(account_type, tenant_id)
        try:
            _, data = _json_request(
                endpoints['TOKEN'],
                urllib.parse.urlencode({
                    'grant_type': 'urn:ietf:params:oauth:grant-type:device_code',
                    'client_id': cid,
                    'device_code': device_code,
                }).encode('utf-8'),
                {'Content-Type': 'application/x-www-form-urlencoded'},
                timeout=25,
            )
            data['expires_at'] = int(time.time()) + int(data.get('expires_in', 3600)) - TOKEN_REFRESH_BUFFER_SEC
            return 'success', data
        except TransientError as e:
            return 'network_error', str(e)
        except StorageError as e:
            msg = str(e)
            if 'authorization_pending' in msg:
                return 'pending', None
            if 'slow_down' in msg:
                return 'slow_down', None
            if 'authorization_declined' in msg or 'access_denied' in msg:
                return 'declined', '用户已拒绝授权。'
            if 'expired_token' in msg:
                return 'expired', '设备代码已过期，请重试。'
            return 'error', msg

    def _save_tokens(self, data: dict):
        merged = dict(self.token_data)
        for k, v in data.items():
            if v is not None and v != '':
                merged[k] = v
        merged['expires_at'] = int(time.time()) + int(data.get('expires_in', 3600)) - TOKEN_REFRESH_BUFFER_SEC
        self.token_data = merged
        if self.on_token_updated is not None:
            try:
                self.on_token_updated(dict(self.token_data))
            except Exception:
                pass

    def _access_token(self, force_refresh: bool = False) -> str:
        """Single-flight token refresh protected by threading.Lock."""
        with self._token_lock:
            token = self.token_data.get('access_token')
            expires_at = int(self.token_data.get('expires_at', 0) or 0)
            if not force_refresh and token and int(time.time()) < expires_at:
                return token
            refresh = self.token_data.get('refresh_token')
            if not refresh:
                raise AuthError('OneDrive 尚未授权，请先连接账号。')
            _, data = _json_request(
                self.endpoints['TOKEN'],
                urllib.parse.urlencode({
                    'client_id': self.client_id,
                    'grant_type': 'refresh_token',
                    'refresh_token': refresh,
                    'scope': ' '.join(self.scopes),
                }).encode('utf-8'),
                {'Content-Type': 'application/x-www-form-urlencoded'},
                timeout=30,
            )
            self._save_tokens(data)
            return self.token_data['access_token']

    def _request(self, method, path, data=None, headers=None, raw=False, cancel_event=None):
        """One Graph call over the pooled connection, with single-flight refresh.

        0.9.0 handshook a fresh TLS connection for every call: listing 200
        folders or pushing 1000 books paid the handshake each time (~3-5 RTT).
        """
        body = data
        hdrs = dict(headers or {})
        if isinstance(data, dict):
            body = json.dumps(data).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
        # nextLink/deltaLink come back as absolute URLs (and a self-hosted or
        # test Graph may speak plain http), so any absolute URL is used as-is.
        url = path if '://' in str(path) else GRAPH + path

        def once(force_refresh: bool):
            h = dict(hdrs)
            h['Authorization'] = 'Bearer ' + self._access_token(force_refresh=force_refresh)
            resp = self._graph.request(method, url, headers=h, body=body,
                                       timeout=self.timeout, cancel_event=cancel_event)
            try:
                if resp.status >= 400:
                    if body is not None:
                        resp.allow_reuse = False
                    _classify_http_error(resp.status, _http_detail(resp),
                                         headers=resp.headers, context='OneDrive')
                return resp.status, (resp.read() if raw else _parse_json_response(resp.read()))
            finally:
                resp.close()

        def call():
            try:
                return once(False)
            except AuthError:
                # Token rejected (revoked/expired early): refresh once and replay.
                return once(True)

        return retry_call(call, max_attempts=self.max_retries, cancel_event=cancel_event)

    def _get_item(self, path: str) -> dict:
        _, data = self._request('GET', self._root_path(path))
        return data

    def _folder_children_endpoint(self, parent_path: str) -> str:
        clean = normalize_rel(parent_path)
        if self.access_mode != ACCESS_APP_FOLDER:
            return self._root_path(clean, 'children')
        # Graph rejects POST to /me/drive/special/approot/children with 400;
        # address the folder by item ID instead -- from cache when we can, since
        # 0.9.0 paid an extra GET for the parent on every call.
        if not clean:
            return '/me/drive/items/%s/children' % self._get_root_item_id()
        fid = self._folder_id_cache.get(clean)
        if not fid:
            item = self._get_item(clean)
            self._remember(item, clean)
            fid = str(item['id'])
        return '/me/drive/items/%s/children' % fid

    def _item_to_entry(self, item: dict, rel_path: str) -> FileEntry:
        is_dir = 'folder' in item
        file_obj = item.get('file') or {}
        hashes = file_obj.get('hashes') or {}
        mtime = parse_http_date(item.get('lastModifiedDateTime'))
        return FileEntry(
            rel_path=normalize_rel(rel_path),
            is_dir=is_dir,
            size=item.get('size', 0) if not is_dir else 0,
            mtime=mtime,
            etag=item.get('eTag'),
            remote_id=item.get('id'),
            extra={
                'quickXorHash': hashes.get('quickXorHash'),
                'sha1Hash': hashes.get('sha1Hash'),
                'sha256Hash': hashes.get('sha256Hash'),
            },
            file_hash=(hashes.get('sha256Hash') or '').lower() or None,
        )

    def ensure_directory(self, path: str) -> bool:
        self._ensure_directory_id(path)
        return True

    def list_recursive(self, path: str) -> Dict[str, FileEntry]:
        """Full listing of ``path`` and everything below it.

        0.9.0 walked the tree folder by folder -- one request per folder, so ~62
        for a 600-file library. The Graph delta endpoint over the same root
        returns every descendant 200 rows at a time whatever the depth (~4
        requests), and each row carries ``parentReference``, which populates the
        folder/item id caches for free. If a tenant rejects the delta query we
        fall back to the old traversal.
        """
        norm = normalize_rel(path)
        try:
            root_item = self._get_item(norm)      # NotFoundError => empty listing
        except NotFoundError:
            return {}
        self._remember(root_item, norm)
        try:
            return self._list_via_delta(norm, root_item)
        except OneDriveError:
            # Only a delta-query problem lands here; a missing root was already
            # handled above, so a 404 mid-pages cannot silently return nothing.
            return self._list_via_children(norm, root_item)

    def _rel_under(self, item: dict, prefix: str) -> Optional[str]:
        """Path of ``item`` relative to the listing root, or None if outside it."""
        full = self._item_path(item)
        if not full or full == prefix:
            return None
        if prefix and not (full + '/').startswith(prefix + '/'):
            return None
        return full[len(prefix) + 1:] if prefix else full

    def _list_via_delta(self, norm: str, root_item: dict) -> Dict[str, FileEntry]:
        if not self.use_delta:
            # Feature switch off: raise into list_recursive's fallback so the old
            # folder-by-folder walk is used instead of the delta query.
            raise OneDriveError('OneDrive delta listing is disabled by feature switch.')
        # parentReference paths come back drive-relative ("/me/drive/root:/Books"),
        # which for the app-folder already includes the app name, so _item_path of
        # the listing root is the exact prefix to strip -- no extra stitching.
        prefix = self._item_path(root_item)
        root_id = str(root_item.get('id') or '')
        found: Dict[str, FileEntry] = {}
        url = self._root_path(norm, 'delta') + '?' + DELTA_PAGE_QUERY
        while url:
            _, page = self._request('GET', url)
            for item in page.get('value', []):
                if str(item.get('id') or '') == root_id:
                    continue
                rel = self._rel_under(item, prefix)
                if rel is None:
                    continue
                key = normalize_rel((norm + '/' + rel) if norm else rel)
                if 'deleted' in item:
                    self._item_id_cache.pop(key, None)
                    self._folder_id_cache.pop(key, None)
                    continue
                self._remember(item, key)
                found[rel] = self._item_to_entry(item, rel)
            url = page.get('@odata.nextLink')
        return found

    def _list_via_children(self, path: str, root_item: Optional[dict] = None) -> Dict[str, FileEntry]:
        if root_item is None:
            try:
                root_item = self._get_item(path)
            except NotFoundError:
                return {}
        self._remember(root_item, normalize_rel(path))
        found: Dict[str, FileEntry] = {}
        queue = [(root_item['id'], '')]
        while queue:
            parent_id, prefix = queue.pop(0)
            url = '/me/drive/items/%s/children?$top=200' % parent_id
            while url:
                _, page = self._request('GET', url)
                for item in page.get('value', []):
                    name = item.get('name', '')
                    if not name:
                        continue
                    rel = prefix + name
                    entry = self._item_to_entry(item, rel)
                    if entry.remote_id:
                        full_key = normalize_rel((path.strip('/') + '/' + rel) if path.strip('/') else rel)
                        self._remember(item, full_key)
                    found[rel] = entry
                    if entry.is_dir:
                        queue.append((item['id'], rel + '/'))
                url = page.get('@odata.nextLink')
        return found

    def list_changes(
        self,
        remote_path: str,
        delta_token: Optional[str] = None,
    ) -> Tuple[Dict[str, FileEntry], List[str], Optional[str], bool]:
        """Incremental listing using Microsoft Graph Delta API."""
        norm_root = normalize_rel(remote_path)
        try:
            root_item = self._get_item(norm_root)
        except NotFoundError:
            return {}, [], None, True

        is_full_reset = not bool(delta_token)
        url = (delta_token if delta_token
               else '%s?%s' % (self._root_path(norm_root, 'delta'), DELTA_PAGE_QUERY))
        root_name_path = norm_root.strip('/')
        if self.access_mode == ACCESS_APP_FOLDER:
            parent_ref_root = str((root_item.get('parentReference') or {}).get('path') or '')
            if ':/' in parent_ref_root:
                base_app = parent_ref_root.split(':/', 1)[1].strip('/')
                app_name = str(root_item.get('name') or '').strip('/')
                root_name_path = '/'.join(x for x in (base_app, app_name) if x)

        changed: Dict[str, FileEntry] = {}
        deleted: List[str] = []
        new_delta: Optional[str] = None

        try:
            while url:
                _, page = self._request('GET', url)
                for item in page.get('value', []):
                    if item.get('id') == root_item.get('id'):
                        continue
                    parent_ref = (item.get('parentReference')
                                  or (item.get('remoteItem') or {}).get('parentReference') or {})
                    parent_path = str(parent_ref.get('path') or '')
                    if ':/' in parent_path:
                        sub_parent = parent_path.split(':/', 1)[1].strip('/')
                    else:
                        sub_parent = ''
                    name = item.get('name') or (item.get('remoteItem') or {}).get('name') or ''
                    if not name:
                        continue
                    full_rel = '/'.join(x for x in (sub_parent, name) if x)
                    if root_name_path:
                        if full_rel == root_name_path:
                            continue
                        if not full_rel.startswith(root_name_path + '/'):
                            continue
                        rel = full_rel[len(root_name_path) + 1:]
                    else:
                        rel = full_rel
                    rel = normalize_rel(rel)
                    if not rel:
                        continue
                    full_key = normalize_rel((norm_root + '/' + rel) if norm_root else rel)
                    if 'deleted' in item:
                        deleted.append(rel)
                        changed.pop(rel, None)
                        self._item_id_cache.pop(full_key, None)
                        self._folder_id_cache.pop(full_key, None)
                    else:
                        entry = self._item_to_entry(item, rel)
                        if entry.remote_id:
                            self._remember(item, full_key)
                        changed[rel] = entry
                if '@odata.nextLink' in page:
                    url = page['@odata.nextLink']
                else:
                    new_delta = page.get('@odata.deltaLink')
                    url = None
        except DeltaResetError:
            return self.list_changes(remote_path, delta_token=None)

        return changed, deleted, new_delta, is_full_reset

    def download_file(self, remote_path: str, local_path: str, cancel_event=None) -> str:
        return self._download(remote_path, local_path, cancel_event, None)[0]

    def download_file_and_hash(self, remote_path: str, local_path: str,
                               algorithm: str = 'quickxor', cancel_event=None):
        """Fetch and hash in one pass -> ``(local_path, digest)``.

        ``algorithm`` follows :func:`storage_base.hasher_factory`; ``'quickxor'``
        is what OneDrive reports per file, so comparing it costs no second read
        of the downloaded book. Pass ``''`` to skip hashing.
        """
        return self._download(remote_path, local_path, cancel_event,
                              hasher_factory(algorithm))

    def _resolve_item_for_download(self, norm_key: str) -> dict:
        item = None
        cached_id = self._item_id_cache.get(norm_key)
        if cached_id:
            try:
                _, item = self._request('GET', '/me/drive/items/%s' % cached_id)
            except NotFoundError:
                self._item_id_cache.pop(norm_key, None)
                item = None
        if item is None:
            item = self._get_item(norm_key)
            self._remember(item, norm_key)
        if not item.get('@microsoft.graph.downloadUrl') and item.get('id'):
            _, again = self._request('GET', '/me/drive/items/%s' % item['id'])
            item = again or item
        return item

    def _download(self, remote_path, local_path, cancel_event, hf):
        norm_key = normalize_rel(remote_path)
        item = self._resolve_item_for_download(norm_key)
        url = item.get('@microsoft.graph.downloadUrl')
        if not url:
            raise OneDriveError('无法取得 OneDrive 下载地址。')
        expected_size = item.get('size')
        directory = os.path.dirname(os.path.abspath(local_path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        # Resume is only allowed across attempts of THIS call -- a leftover file
        # in state/temp can be another revision of the same path.
        with open(local_path, 'wb'):
            pass
        state = {'start': 0, 'digest': ''}

        def call():
            hasher = hf() if hf else None
            resume = state['start']
            headers = {'Range': 'bytes=%d-' % resume} if resume else {}
            try:
                resp = self._xfer.request('GET', url, headers=headers,
                                          timeout=max(self.timeout, 120),
                                          cancel_event=cancel_event)
            except StorageError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                raise TransientError('OneDrive 连接失败：%s' % exc)
            try:
                try:
                    if resp.status not in (200, 206):
                        if resp.status < 400:
                            raise TransientError('OneDrive 下载异常响应：HTTP %s' % resp.status)
                        _classify_http_error(resp.status, _http_detail(resp),
                                             headers=resp.headers, context='OneDrive 下载')
                    if resp.status == 200 and resume:
                        resume = 0          # CDN ignored Range: start over
                    written, digest = stream_to_file(
                        resp, local_path, cancel_event=cancel_event,
                        hasher=hasher, resume_from=resume)
                except StorageError:
                    raise
                except (OSError, http.client.HTTPException) as exc:
                    # Keep the bytes already on disk and resume instead of
                    # restarting the download, which is what 0.9.0 could not do.
                    state['start'] = _path_size(local_path)
                    raise TransientError('OneDrive 下载中断：%s' % exc)
                state['start'] = resume + written
                state['digest'] = digest
                total = None
                crange = resp.getheader('Content-Range')
                if crange:
                    try:
                        total = int(str(crange).split('/')[-1])
                    except ValueError:
                        total = None
                want = total if total is not None else expected_size
                if want is not None and state['start'] != int(want):
                    # Short body (CDN closed early): the bytes already on disk
                    # stay, the next attempt resumes with Range from here.
                    got = state['start']
                    raise TransientError('OneDrive 下载不完整（%s/%s），继续续传。'
                                         % (got, want))
                return local_path, digest
            finally:
                resp.close()

        return retry_call(call, max_attempts=self.max_retries, cancel_event=cancel_event)

    def _get_resume_position(self, upload_url: str) -> Optional[int]:
        try:
            resp = self._xfer.request('GET', upload_url, timeout=20)
            try:
                if resp.status >= 400:
                    return None
                data = _parse_json_response(resp.read())
            finally:
                resp.close()
            ranges = data.get('nextExpectedRanges') or []
            if ranges:
                start = str(ranges[0]).split('-')[0]
                return int(start)
        except Exception:
            pass
        return None

    def _upload_large_file(
        self,
        local_path: str,
        remote_path: str,
        parent_id: Optional[str] = None,
        cancel_event=None,
    ) -> Tuple[dict, str]:
        """Chunked Upload Session: 320 KiB-aligned chunks, resume, pooled sockets.

        Returns ``(item, quickXorHash)``. The hash is accumulated from bytes we
        are already reading in order to send them, so verifying what OneDrive
        stored costs no extra pass over the file -- 0.9.0 read the whole file a
        second time with SHA-256 after every upload. Chunk PUTs also ride the
        kept-alive connection instead of handshaking once per chunk.
        """
        total_size = os.path.getsize(local_path)
        chunk_size = calculate_chunk_size(total_size)
        norm = str(remote_path or '').replace('\\', '/').strip('/')
        parent = norm.rsplit('/', 1)[0] if '/' in norm else ''
        filename = norm.rsplit('/', 1)[-1]
        pid = parent_id or self._ensure_directory_id(parent)
        _, session = self._request(
            'POST',
            self._child_item_path(pid, filename, 'createUploadSession'),
            {'item': {'@microsoft.graph.conflictBehavior': 'replace', 'name': filename}},
            cancel_event=cancel_event,
        )
        upload_url = session.get('uploadUrl')
        if not upload_url:
            raise OneDriveError('无法创建 OneDrive 分片上传会话。')

        offset = 0
        hashed_upto = 0
        hasher = QuickXorHasher()
        resumes_left = MAX_SESSION_RESUMES
        final_item = None
        try:
            with open(local_path, 'rb') as f:
                while offset < total_size:
                    if cancel_event is not None and cancel_event.is_set():
                        raise StorageError('同步已取消。')
                    if hashed_upto != offset:
                        # A session resume rewound us: re-fold the already sent
                        # prefix so the digest still describes the whole file.
                        hasher = QuickXorHasher()
                        hashed_upto = 0
                        f.seek(0)
                        while hashed_upto < offset:
                            block = f.read(min(1 << 20, offset - hashed_upto))
                            if not block:
                                break
                            hasher.update(block)
                            hashed_upto += len(block)
                    f.seek(offset)
                    chunk = f.read(chunk_size)
                    hasher.update(chunk)
                    hashed_upto += len(chunk)
                    end = offset + len(chunk) - 1
                    hdrs = {
                        'Content-Length': str(len(chunk)),
                        'Content-Range': 'bytes %d-%d/%d' % (offset, end, total_size),
                        'Content-Type': 'application/octet-stream',
                    }

                    def send_chunk(_chunk=chunk, _hdrs=hdrs):
                        try:
                            resp = self._xfer.request('PUT', upload_url, headers=_hdrs,
                                                      body=_chunk,
                                                      timeout=max(60, self.timeout),
                                                      cancel_event=cancel_event)
                        except StorageError:
                            raise
                        except (OSError, http.client.HTTPException) as exc:
                            raise TransientError('OneDrive 分片上传网络错误：%s' % exc)
                        try:
                            if resp.status >= 400:
                                resp.allow_reuse = False
                                _classify_http_error(resp.status, _http_detail(resp),
                                                     headers=resp.headers,
                                                     context='OneDrive 分片上传')
                            return resp.status, _parse_json_response(resp.read())
                        finally:
                            resp.close()

                    try:
                        status, resp = retry_call(send_chunk, max_attempts=self.max_retries, cancel_event=cancel_event)
                    except Exception as exc:
                        if not isinstance(exc, TransientError):
                            raise          # cancellation / auth / permanent: stop now
                        if resumes_left <= 0:
                            raise
                        resume_pos = self._get_resume_position(upload_url)
                        if resume_pos is None or resume_pos >= total_size:
                            raise
                        resumes_left -= 1
                        offset = resume_pos
                        continue

                    if status in (200, 201):
                        final_item = resp
                    offset += len(chunk)
        except Exception:
            try:
                dropped = self._xfer.request('DELETE', upload_url, timeout=15)
                dropped.close()
            except Exception:
                pass
            raise
        item = final_item or self._get_item(remote_path)
        return item, (hasher.hexdigest() if hashed_upto >= total_size else '')

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        expected_etag: Optional[str] = None,
        cancel_event=None,
        precomputed_hash: Optional[str] = None,
    ) -> FileEntry:
        norm = str(remote_path or '').replace('\\', '/').strip('/')
        parent = norm.rsplit('/', 1)[0] if '/' in norm else ''
        filename = norm.rsplit('/', 1)[-1]
        parent_id = self._ensure_directory_id(parent)
        size = os.path.getsize(local_path)
        local_qx = ''

        if size >= SIMPLE_UPLOAD_LIMIT:
            item, local_qx = self._upload_large_file(
                local_path, norm, parent_id=parent_id, cancel_event=cancel_event)
        else:
            with open(local_path, 'rb') as f:
                data = f.read()
            local_qx = quickxor_bytes(data)
            hdrs = {'Content-Type': 'application/octet-stream'}
            if expected_etag:
                hdrs['If-Match'] = expected_etag
            _, raw_item = self._request(
                'PUT',
                self._child_item_path(parent_id, filename, 'content'),
                data,
                hdrs,
                cancel_event=cancel_event,
            )
            item = raw_item or self._get_item(norm)

        if item and item.get('size') is not None and int(item['size']) != size:
            raise TransientError('OneDrive 上传文件大小校验不匹配。')
        remote_qx = str(((item.get('file') or {}).get('hashes') or {}).get('quickXorHash') or '')
        if remote_qx and local_qx and remote_qx != local_qx:
            # 0.9.0 checked the size alone, so a truncated body could "succeed".
            raise TransientError('OneDrive 上传内容校验失败（quickXorHash 不匹配），将重试。')
        entry = self._item_to_entry(item or {}, remote_path)
        self._remember(item or {}, normalize_rel(norm))
        if not entry.remote_id and item:
            entry.remote_id = item.get('id')
        if remote_qx or local_qx:
            entry.extra['quickXorHash'] = remote_qx or local_qx
        if entry.remote_id:
            self._item_id_cache[normalize_rel(norm)] = str(entry.remote_id)
        if not entry.file_hash:
            entry.file_hash = precomputed_hash or ''
        return entry

    def delete(self, remote_path: str) -> bool:
        key = normalize_rel(remote_path)
        item_id = self._item_id_cache.get(key)
        if not item_id:
            try:
                item = self._get_item(remote_path)
            except NotFoundError:
                self._item_id_cache.pop(key, None)
                return True
            item_id = str(item['id'])
        try:
            self._request('DELETE', '/me/drive/items/%s' % item_id)
        except NotFoundError:
            pass
        # 1 request when the id is known (0.9.0 always did GET + DELETE).
        self._item_id_cache.pop(key, None)
        self._folder_id_cache.pop(key, None)
        return True

    def move(self, source_path: str, destination_path: str, overwrite: bool = False) -> bool:
        src = normalize_rel(source_path)
        dst = normalize_rel(destination_path)
        parent = dst.rsplit('/', 1)[0] if '/' in dst else ''
        name = dst.rsplit('/', 1)[-1]
        # 0.9.0 burned three GETs (source, parent, root) plus the PATCH on every
        # rename; ids come from the shared cache now, so it is one request.
        item_id = self._item_id_cache.get(src) or self._folder_id_cache.get(src)
        if not item_id:
            item = self._get_item(source_path)
            item_id = str(item['id'])
        if parent:
            self.ensure_directory(parent)
        parent_id = self._folder_id_cache.get(parent) or self._get_root_item_id()
        payload = {
            'parentReference': {'id': parent_id},
            'name': name,
        }
        if overwrite:
            payload['@microsoft.graph.conflictBehavior'] = 'replace'
        _, moved = self._request('PATCH', '/me/drive/items/%s' % item_id, payload)
        self._item_id_cache.pop(src, None)
        self._folder_id_cache.pop(src, None)
        if moved:
            self._remember(moved, '/'.join(x for x in (parent, name) if x))
        return True

    def get_profile(self) -> dict:
        _, data = self._request('GET', '/me')
        return data

    def test(self, remote_path: str = '') -> int:
        # One item fetch proves auth + path; 0.9.0 did the same but handshook a
        # new TLS connection for it every single time.
        self._get_item(remote_path if remote_path else '')
        return 200

    def close(self) -> None:
        # Connections are pooled per service at module level and shared between
        # client objects; shutdown calls storage_base.close_http_clients().
        return None
