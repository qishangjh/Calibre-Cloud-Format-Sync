# -*- coding: utf-8 -*-
"""Unified storage adapter interface and shared helpers (no external deps).

P0 performance additions (see CFS_0.9.0_优化方案.md):
  * HttpClient: stdlib-only keep-alive connection pool (urllib has none).
  * quickxor_file(): OneDrive's cheap content hash, free in every listing.
  * stream_to_file()/hash_file(): single-pass read with optional cancel.
  * retry_call(): honours Retry-After fully (seconds or HTTP-date) and stops
    truncating throttling delays at the generic backoff cap.
"""
import base64
import hashlib
import os
import random
import threading
import time
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from .models import FileEntry

# --------------------------------------------------------------------------
# feature switches
#
# The plugin applies these once from calibre's preferences (see config.py /
# ui.py) so that every aggressive optimisation in 0.9.1 can be turned off
# again without a code change -- useful when a server behaves unexpectedly.
# Kept in this Qt-free module so adapters and the engine can read them without
# importing config.py (which pulls in calibre.gui).
# --------------------------------------------------------------------------

FEATURE_DEFAULTS = {
    'webdav_depth_infinity': True,   # one PROPFIND Depth:infinity vs a folder walk
    'onedrive_delta_listing': True,  # Graph $delta vs BFS over /children
    'trust_local_mtime': True,       # reuse the baseline hash for unchanged formats
    'keep_alive': True,              # reuse TLS connections per host
}

_FEATURES = dict(FEATURE_DEFAULTS)


def set_features(updates) -> dict:
    """Apply feature switches from a mapping; unknown keys are ignored."""
    if updates:
        for key, value in dict(updates).items():
            if key in FEATURE_DEFAULTS and value is not None:
                _FEATURES[key] = bool(value) if not isinstance(
                    FEATURE_DEFAULTS[key], int) else int(value)
    return dict(_FEATURES)


def features() -> dict:
    return dict(_FEATURES)


def feature(name, default=None):
    if name in _FEATURES:
        return _FEATURES[name]
    return FEATURE_DEFAULTS.get(name, default)

# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class StorageError(Exception):
    """Base error for storage adapters."""


class TransientError(StorageError):
    """Retryable network, timeout, throttling, or 5xx error."""


class AuthError(StorageError):
    """Authentication or authorization error (expired/invalid token or creds)."""


class NotFoundError(StorageError):
    """Requested file or directory does not exist."""


class ConflictError(StorageError):
    """Remote conditional write failed due to concurrent modification."""


class PermanentError(StorageError):
    """Non-retryable client or configuration error."""


# --------------------------------------------------------------------------
# hashing
# --------------------------------------------------------------------------

DEFAULT_CHUNK = 1024 * 1024


def hash_file(
    path: str,
    algorithm: str = 'sha256',
    chunk_size: int = DEFAULT_CHUNK,
    cancel_event=None,
) -> str:
    """Hash a file in one streaming pass. ``algorithm`` is ``'sha256'`` or
    ``'quickxor'`` (the latter returns base64, not hex)."""
    if algorithm in ('quickxor', 'quickXorHash'):
        return quickxor_file(path, cancel_event=cancel_event)
    h = hashlib.new(algorithm)
    with open(path, 'rb') as f:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise StorageError('同步已取消。')
            block = f.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def sha256_file(path: str, chunk_size: int = DEFAULT_CHUNK, cancel_event=None) -> str:
    return hash_file(path, 'sha256', chunk_size, cancel_event)


def hasher_factory(algorithm: Optional[str]):
    """Callable producing a *fresh* hasher object for ``algorithm`` (or None).

    Adapters need a factory rather than an instance because a resumed download
    re-reads from an offset and must start from a clean hasher each attempt.
    Accepts ``sha256``/``md5``/``sha1`` (hashlib) and ``quickxor``.
    """
    alg = str(algorithm or '').strip().lower()
    if not alg or alg == 'none':
        return None
    if alg in ('quickxor', 'quickxorhash'):
        return QuickXorHasher
    try:
        hashlib.new(alg)
    except Exception:
        raise PermanentError('不支持的哈希算法：%s' % algorithm)
    return lambda: hashlib.new(alg)


# quickXorHash (Microsoft Graph). 160-bit ring, byte i XORed into the value
# rotated left by (11 * i) mod 160, then the size is XORed into bits 96..159
# and the result is emitted little-endian / base64.
QX_WIDTH_BYTES = 20
QX_WIDTH_BITS = 160
QX_SHIFT = 11
QX_MASK = (1 << QX_WIDTH_BITS) - 1
# (11 * p) % 160 has period 160 in p (gcd(11, 160) == 1), so byte p and byte
# p + 160 share a rotation amount: fold the input into 160 XOR lanes and
# rotate each lane exactly once.  Lanes are kept as one little-endian int.
QX_LANES = QX_WIDTH_BITS
QX_FOLD_HALVINGS = 8
QX_LANE_BLOCK = QX_LANES * (1 << QX_FOLD_HALVINGS)  # 40960 bytes
QX_BLOCK_MASK = (1 << (QX_LANES * 8)) - 1


def _rotl160(value: int, shift: int) -> int:
    """Place an 8-bit value at ``shift`` inside the ring, wrapping the overflow."""
    shift %= QX_WIDTH_BITS
    if not shift:
        return value & QX_MASK
    return ((value << shift) | (value >> (QX_WIDTH_BITS - shift))) & QX_MASK


def _qx_group_count(length: int) -> int:
    need = max(1, (length + QX_LANES - 1) // QX_LANES)
    groups = 1
    while groups < need:
        groups <<= 1
    return groups


def _qx_fold_blob(blob: bytes) -> int:
    """XOR-fold a byte blob down to 160 lane bytes (zero padded as needed)."""
    groups = _qx_group_count(len(blob))
    pad = groups * QX_LANES - len(blob)
    x = int.from_bytes(blob + b'\x00' * pad, 'little')
    parts = groups
    while parts > 1:
        halves = parts >> 1
        bits = halves * QX_LANES * 8
        x = (x & ((1 << bits) - 1)) ^ (x >> bits)
        parts = halves
    return x & QX_BLOCK_MASK


class QuickXorHasher:
    """Streaming quickXorHash with a hashlib-like surface.

    ``hexdigest()`` returns the base64 form Graph uses (28 chars, not hex).
    """

    name = 'quickxor'
    block_size = QX_LANE_BLOCK

    def __init__(self) -> None:
        self._lanes = 0
        self._pending = b''
        self._size = 0

    def update(self, data: bytes) -> None:
        self._size += len(data)
        if self._pending:
            data = self._pending + data
            self._pending = b''
        off = 0
        total = len(data)
        while total - off >= QX_LANE_BLOCK:
            self._lanes ^= _qx_fold_blob(data[off:off + QX_LANE_BLOCK])
            off += QX_LANE_BLOCK
        if off < total:
            self._pending = data[off:]

    def digest(self) -> bytes:
        lanes = self._lanes ^ (_qx_fold_blob(self._pending) if self._pending else 0)
        ring = 0
        for r, b in enumerate(lanes.to_bytes(QX_LANES, 'little')):
            if b:
                ring ^= _rotl160(b, QX_SHIFT * r)
        ring ^= (self._size & ((1 << 64) - 1)) << 96
        return (ring & QX_MASK).to_bytes(QX_WIDTH_BYTES, 'little')

    def hexdigest(self) -> str:
        return base64.b64encode(self.digest()).decode('ascii')


def quickxor_bytes(data: bytes) -> str:
    """quickXorHash of an in-memory blob, base64 (Graph format)."""
    h = QuickXorHasher()
    h.update(data)
    return h.hexdigest()


def quickxor_file(path: str, cancel_event=None, chunk_size: int = DEFAULT_CHUNK) -> str:
    """quickXorHash of a file, read once (no temp copy, no SHA-256)."""
    h = QuickXorHasher()
    with open(path, 'rb') as f:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise StorageError('同步已取消。')
            block = f.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def parse_http_date(value: Optional[str]) -> Optional[float]:
    """Parse RFC 7231 / ISO 8601 timestamps into UTC epoch seconds."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    import email.utils
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt is not None:
            return dt.timestamp()
    except Exception:
        pass
    import datetime
    for fmt in ('%Y-%m-%dT%H:%M:%S.%fZ', '%Y-%m-%dT%H:%M:%SZ', '%Y-%m-%d %H:%M:%S'):
        try:
            dt = datetime.datetime.strptime(s, fmt).replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Retry-After as delta-seconds or HTTP-date -> seconds to wait."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return max(0.0, float(s))
    except ValueError:
        pass
    when = parse_http_date(s)
    if when is None:
        return None
    return max(0.0, when - time.time())


def retry_call(
    fn: Callable,
    max_attempts: int = 4,
    base_delay: float = 0.8,
    max_delay: float = 16.0,
    retry_on: Tuple[type, ...] = (TransientError,),
    cancel_event=None,
    max_throttle_delay: float = 90.0,
):
    """Execute fn with exponential backoff and jitter on retryable errors.

    Server-requested delays (Retry-After) are respected up to
    ``max_throttle_delay`` instead of being truncated by the generic cap: a
    OneDrive 429 that asks for 60s and is retried after 16s just burns a
    retry attempt.
    """
    last_exc = None
    for attempt in range(1, max(1, max_attempts) + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise StorageError('同步已取消。')
        try:
            return fn()
        except retry_on as exc:
            last_exc = exc
            if attempt >= max_attempts:
                raise
            retry_after = getattr(exc, 'retry_after', None)
            if retry_after is not None and retry_after > 0:
                delay = min(max_throttle_delay, float(retry_after))
            else:
                delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
                delay += random.uniform(0, 0.35 * delay)
            end = time.time() + delay
            while time.time() < end:
                if cancel_event is not None and cancel_event.is_set():
                    raise StorageError('同步已取消。')
                time.sleep(min(0.2, max(0.01, end - time.time())))
    raise last_exc  # pragma: no cover


# --------------------------------------------------------------------------
# streaming helpers
# --------------------------------------------------------------------------


def iter_response(resp, chunk_size: int = DEFAULT_CHUNK, cancel_event=None) -> Iterator[bytes]:
    """Yield response bytes, checking cancel between blocks."""
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise StorageError('同步已取消。')
        block = resp.read(chunk_size)
        if not block:
            return
        yield block


def stream_to_file(
    resp,
    local_path: str,
    cancel_event=None,
    hasher=None,
    chunk_size: int = DEFAULT_CHUNK,
    resume_from: int = 0,
) -> str:
    """Write a response body to disk in one pass, optionally hashing while reading.

    Returns ``(bytes_written, digest)``; ``digest`` is '' without a hasher.
    When ``resume_from`` is non-zero the file is opened append-only and the
    first ``resume_from`` bytes are folded into the hasher so a partial
    download keeps validating.
    """
    if hasher is not None and resume_from:
        with open(local_path, 'rb') as done:
            for block in iter(lambda: done.read(chunk_size), b''):
                hasher.update(block)
    written = 0
    with open(local_path, 'ab' if resume_from else 'wb') as out:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise StorageError('同步已取消。')
            block = resp.read(chunk_size)
            if not block:
                break
            out.write(block)
            written += len(block)
            if hasher is not None:
                hasher.update(block)
    return written, (hasher.hexdigest() if hasher is not None else '')


# --------------------------------------------------------------------------
# keep-alive HTTP client
# --------------------------------------------------------------------------

_AUTH_HEADERS = ('authorization', 'cookie', 'x-api-key')


class PooledResponse(object):
    """Minimal, uniform response for pooled and legacy transports."""

    def __init__(self, status, headers, body_fp=None, on_close=None, url='', reason=''):
        self.status = int(status or 0)
        self.headers = headers if headers is not None else {}
        self.url = url
        self.reason = reason
        self._fp = body_fp
        self._on_close = on_close
        self.closed = False
        # Callers may set this False (e.g. we sent a request body and the server
        # rejected it: RFC 9110 lets a server leave that body unread, which would
        # desynchronise the next request on a reused socket).
        self.allow_reuse = True

    def read(self, amt: int = -1) -> bytes:
        if self._fp is None:
            return b''
        if amt is None or amt < 0:
            data = self._fp.read()
            self.close()
            return data or b''
        data = self._fp.read(amt) or b''
        if not data:
            self.close()
        return data

    def getheader(self, name: str, default=None):
        getter = getattr(self.headers, 'get', None)
        if getter is None:
            return default
        value = getter(name, default)
        return default if value is None else value

    def get_all(self, name: str) -> List[str]:
        getter = getattr(self.headers, 'get_all', None)
        if getter is None:
            value = self.getheader(name)
            return [value] if value else []
        return list(getter(name) or [])

    def body(self) -> bytes:
        data = self.read()
        self.close()
        return data

    def close(self):
        if self.closed:
            return
        self.closed = True
        cb, self._on_close = self._on_close, None
        fp, self._fp = self._fp, None
        # The release callback drains the rest of the body and decides whether
        # the socket is worth keeping, so it has to run before teardown.
        if cb is not None:
            try:
                # ``self`` is passed as an argument, never captured in the
                # callback closure: a captured reference would create a
                # resp -> cb -> resp cycle and defer cleanup to the cyclic GC,
                # which silently costs keep-alive reuse for status-only callers
                # (test connection, MKCOL, DELETE) that never call close().
                cb(self)
            except Exception:
                pass
        try:
            if fp is not None:
                fp.close()
        except Exception:
            pass

    def __del__(self):
        # Status-only callers (test connection, MKCOL, DELETE) never read the
        # body; returning the socket on collection keeps pooling useful.
        try:
            self.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class HttpClient(object):
    """Thread-safe keep-alive pool over http.client, with urlopen fallback.

    ``urllib.request`` opens a fresh TCP+TLS connection for *every* request, so
    a listing of 200 folders pays ~3-5 round trips of handshake per folder.
    The pool keeps connections per (scheme, host, port) and reuses them, which
    also removes most of the cost of chunked uploads.

    Any pooled-path failure that looks like an environment problem (proxy we
    cannot tunnel, TLS store issue) permanently degrades this client to
    ``urllib.request.urlopen`` so behaviour never gets worse than 0.9.0.
    """

    def __init__(
        self,
        name: str = 'default',
        timeout: float = 45.0,
        keep_alive: bool = True,
        user_agent: str = 'CloudFormatSync/0.9',
        max_idle_per_host: int = 4,
    ):
        self.name = name
        self.timeout = float(timeout)
        self.keep_alive = bool(keep_alive) and bool(feature('keep_alive'))
        self.user_agent = user_agent
        self.max_idle_per_host = max(1, int(max_idle_per_host))
        self._lock = threading.RLock()
        self._idle: Dict[Tuple[str, str, int], List] = {}
        self._degraded = not keep_alive
        self._ssl_context = None
        self.stats = {'pooled': 0, 'new': 0, 'legacy': 0, 'redirects': 0}

    # -- connection handling ------------------------------------------------
    def _context(self):
        if self._ssl_context is None:
            import ssl
            ctx = ssl.create_default_context()
            try:  # calibre ships its own CA bundle; prefer it when present
                from calibre.utils.certifi import where
                capath = where()
                if capath and os.path.exists(capath):
                    ctx.load_verify_locations(cafile=capath)
            except Exception:
                pass
            self._ssl_context = ctx
        return self._ssl_context

    @staticmethod
    def _proxy_for(scheme: str, host: str) -> Optional[Tuple[str, int]]:
        try:
            from urllib.request import getproxies, proxy_bypass_environment
        except Exception:  # pragma: no cover
            return None
        try:
            if proxy_bypass_environment(host):
                return None
        except Exception:
            pass
        proxies = getproxies() or {}
        url = proxies.get(scheme) or proxies.get('all')
        if not url:
            return None
        parts = urlsplit(url if '://' in url else 'http://' + url)
        if (parts.scheme or 'http') != 'http':
            return None  # socks/https proxies: let urllib deal with it
        try:
            port = parts.port or (443 if parts.scheme == 'https' else 80)
        except ValueError:
            return None
        if not parts.hostname:
            return None
        return (parts.hostname, port)

    def _connect(self, scheme: str, host: str, port: int, timeout: float):
        import http.client
        proxy = self._proxy_for(scheme, host)
        ctx = self._context() if scheme == 'https' else None
        if scheme == 'https':
            if proxy:
                # CONNECT tunnel to the target, TLS on the inner stream.
                conn = http.client.HTTPSConnection(proxy[0], proxy[1], timeout=timeout, context=ctx)
                conn.set_tunnel(host, port)
            else:
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
        elif proxy:
            conn = http.client.HTTPConnection(proxy[0], proxy[1], timeout=timeout)
            conn.set_tunnel(host, port)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return conn

    def _checkout(self, key, timeout):
        with self._lock:
            bucket = self._idle.get(key) or []
            conn = bucket.pop() if bucket else None
            if conn is not None:
                self.stats['pooled'] += 1
                return conn, False
        scheme, host, port = key
        conn = self._connect(scheme, host, port, timeout)
        self.stats['new'] += 1
        return conn, True

    def _checkin(self, key, conn, reusable: bool):
        if not self.keep_alive or not reusable:
            try:
                conn.close()
            except Exception:
                pass
            return
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self.max_idle_per_host:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            bucket.append(conn)

    def close(self):
        with self._lock:
            for bucket in self._idle.values():
                for conn in bucket:
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._idle.clear()

    # -- request ------------------------------------------------------------
    def request(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        body=None,
        timeout: Optional[float] = None,
        follow_redirects: bool = True,
        max_redirects: int = 5,
        cancel_event=None,
    ) -> PooledResponse:
        to = float(timeout or self.timeout)
        if cancel_event is not None and cancel_event.is_set():
            raise StorageError('同步已取消。')
        if body is not None and not isinstance(body, (bytes, bytearray)):
            # file-like / iterable: caller must supply Content-Length
            headers = dict(headers or {})
            if not any(k.lower() == 'content-length' for k in headers):
                raise PermanentError('流式请求体需要显式 Content-Length。')
        return self._request(
            method, url, dict(headers or {}), body, to,
            follow_redirects, max_redirects, _attempt=0, cancel_event=cancel_event)

    def _request(self, method, url, headers, body, to, follow, redirects_left, _attempt,
                 cancel_event=None):
        parts = urlsplit(url)
        scheme = parts.scheme or 'https'
        if cancel_event is not None and cancel_event.is_set():
            raise StorageError('同步已取消。')
        host = parts.hostname or ''
        if not host:
            raise PermanentError('无效的 URL: %s' % url)
        port = parts.port or (443 if scheme == 'https' else 80)
        path = urlunsplit(('', '', parts.path or '/', parts.query, ''))
        key = (scheme, host, port)
        send_headers = dict(headers)
        if self.user_agent and not any(k.lower() == 'user-agent' for k in send_headers):
            send_headers['User-Agent'] = self.user_agent
        send_headers['Connection'] = 'keep-alive' if self.keep_alive else 'close'

        if not self._degraded:
            conn = None
            try:
                conn, _fresh = self._checkout(key, to)
                if body is not None:
                    try:
                        body.seek(0)
                    except Exception:
                        pass
                conn.request(method, path, body=body, headers=send_headers)
                raw = conn.getresponse()

                def _release(_resp, _raw=raw, _conn=conn, _key=key):
                    reusable = (self.keep_alive and not _raw.will_close
                                and getattr(_resp, 'allow_reuse', True))
                    try:
                        if not _raw.isclosed():
                            _raw.read()
                    except Exception:
                        reusable = False
                    self._checkin(_key, _conn, reusable and _raw.isclosed())

                resp = PooledResponse(raw.status, raw.headers, raw, on_close=_release, url=url)
                if follow and raw.status in (301, 302, 303, 307, 308) and redirects_left > 0:
                    location = raw.getheader('Location')
                    resp.close()
                    if location:
                        self.stats['redirects'] += 1
                        next_url = _absolutize(url, location)
                        nh = (urlsplit(next_url).hostname or '').lower()
                        self._forward_headers(send_headers, host, nh)
                        if raw.status in (301, 302, 303):
                            method = 'GET' if method.upper() != 'HEAD' else 'HEAD'
                            body = None
                        return self._request(method, next_url, send_headers, body, to,
                                             follow, redirects_left - 1, _attempt)
                return resp

            except Exception as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if _is_environment_problem(exc):
                    # proxy/TLS environment we cannot reproduce: degrade this
                    # client to urllib permanently (0.9.0 behaviour).
                    self._degraded = True
                    self.stats['legacy'] += 1
                    return self._legacy_request(method, url, headers, body, to, follow)
                if _attempt < 1:
                    # stale keep-alive connection (or first try on a fresh one):
                    # one clean retry, then surface as a transient error.
                    return self._request(method, url, headers, body, to, follow,
                                         redirects_left, _attempt + 1)
                raise TransientError(_describe(exc)) from exc
        # legacy path (urllib): honours whatever calibre installed globally
        self.stats['legacy'] += 1
        return self._legacy_request(method, url, headers, body, to, follow)

    @staticmethod
    def _forward_headers(send_headers, from_host, to_host):
        """Mutate redirect headers: never leak credentials to another host."""
        if (to_host or '').lower() == (from_host or '').lower():
            return send_headers
        for name in list(send_headers):
            if name.lower() in _AUTH_HEADERS:
                send_headers.pop(name, None)
        return send_headers

    def _legacy_request(self, method, url, headers, body, to, follow):
        import urllib.error
        import urllib.request
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            if follow:
                raw = urllib.request.urlopen(req, timeout=to)  # calibre's installed opener
            else:
                class _NoRedirect(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, *a, **k):
                        return None
                raw = urllib.request.build_opener(_NoRedirect()).open(req, timeout=to)
        except urllib.error.HTTPError as exc:  # 4xx/5xx: surface like urllib users expect
            return PooledResponse(exc.code, exc.headers, exc, url=url)
        except Exception as exc:
            raise TransientError(_describe(exc)) from exc
        return PooledResponse(getattr(raw, 'status', 0) or 200, raw.headers, raw, url=url)


def _absolutize(base: str, location: str) -> str:
    if '://' in location:
        return location
    parts = urlsplit(base)
    if location.startswith('/'):
        path = location
        query = ''
        if '?' in location:
            path, query = location.split('?', 1)
        return urlunsplit((parts.scheme, parts.netloc, path, query, ''))
    prefix = parts.path.rsplit('/', 1)[0]
    return urlunsplit((parts.scheme, parts.netloc, prefix + '/' + location, '', ''))


def _describe(exc: Exception) -> str:
    text = str(exc).strip()
    return '%s: %s' % (type(exc).__name__, text) if text else type(exc).__name__


def _is_environment_problem(exc: Exception) -> bool:
    import socket
    import ssl as _ssl
    names = (getattr(socket, 'SSLerror', None), _ssl.SSLError, _ssl.SSLCertVerificationError)
    if isinstance(exc, tuple(n for n in names if n is not None)):
        return True
    return isinstance(exc, OSError) and 'tunnel' in str(exc).lower()


_CLIENTS: Dict[str, HttpClient] = {}
_CLIENTS_LOCK = threading.Lock()


def get_http_client(name: str, keep_alive: bool = True, timeout: float = 45.0,
                    **kwargs) -> HttpClient:
    """Module-level pool per backend (adapters are rebuilt every run)."""
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(name)
        if client is None:
            client = HttpClient(name=name, keep_alive=keep_alive, timeout=timeout, **kwargs)
            _CLIENTS[name] = client
        else:
            client.keep_alive = bool(keep_alive) and not client._degraded
            client._degraded = not bool(keep_alive)
            client.timeout = float(timeout)
        return client


def close_http_clients():
    with _CLIENTS_LOCK:
        for client in _CLIENTS.values():
            try:
                client.close()
            except Exception:
                pass
        _CLIENTS.clear()


def http_stats() -> Dict[str, Dict[str, int]]:
    with _CLIENTS_LOCK:
        return {name: dict(client.stats) for name, client in _CLIENTS.items()}


# --------------------------------------------------------------------------
# path helpers
# --------------------------------------------------------------------------


def normalize_rel(path: str) -> str:
    return '/'.join(p for p in str(path or '').replace('\\', '/').split('/') if p and p != '.')


def join_remote(root: str, rel: str) -> str:
    r = normalize_rel(root)
    p = normalize_rel(rel)
    if r and p:
        return r + '/' + p
    return r or p


def split_rel(path: str) -> List[str]:
    return [p for p in normalize_rel(path).split('/') if p]


# --------------------------------------------------------------------------
# adapter interface
# --------------------------------------------------------------------------


class StorageAdapter:
    """Common interface implemented by Local, WebDAV, OneDrive, and S3 adapters."""
    kind: str = 'base'
    supports_delta: bool = False
    # adapters that expose Microsoft's cheap content hash can answer this
    # without downloading anything (see quickxor_file).
    supports_quickxor: bool = False

    def ensure_directory(self, remote_path: str) -> bool:
        raise NotImplementedError

    def list_recursive(self, remote_path: str) -> Dict[str, FileEntry]:
        raise NotImplementedError

    def list_changes(
        self,
        remote_path: str,
        delta_token: Optional[str] = None,
    ) -> Tuple[Dict[str, FileEntry], List[str], Optional[str], bool]:
        """Optional incremental listing.

        Returns (changed_entries, deleted_rel_paths, new_delta_token, is_full_reset).
        """
        entries = self.list_recursive(remote_path)
        return entries, [], None, True

    def download_file(self, remote_path: str, local_path: str, cancel_event=None) -> str:
        raise NotImplementedError

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        expected_etag: Optional[str] = None,
        cancel_event=None,
        precomputed_hash: Optional[str] = None,
        precomputed_quickxor: Optional[str] = None,
    ) -> Optional[FileEntry]:
        raise NotImplementedError

    def delete(self, remote_path: str) -> bool:
        raise NotImplementedError

    def move(self, source_path: str, destination_path: str, overwrite: bool = False) -> bool:
        raise NotImplementedError

    def test(self, remote_path: str = '') -> int:
        raise NotImplementedError
