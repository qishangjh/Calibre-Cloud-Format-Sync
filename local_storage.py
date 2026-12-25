# -*- coding: utf-8 -*-
"""Local cloud-synced folder adapter implementing the unified StorageAdapter interface.

Speed notes vs 0.9.0: the local folder usually sits inside a Dropbox/OneDrive/Synology
client, so copying bytes is the expensive part and the old code paid for it twice -- once
with ``shutil.copy2`` and again with ``sha256_file`` over the finished file.  Both copy
paths now hash while streaming, which reads and writes every book exactly once and keeps
mtime semantics via ``shutil.copystat``.
"""
import hashlib
import os
import shutil
from typing import Dict, Optional, Tuple

from .models import FileEntry
from .storage_base import (
    StorageError,
    NotFoundError,
    PermanentError,
    StorageAdapter,
    normalize_rel,
    sha256_file,
)

COPY_CHUNK = 1024 * 1024


def _copy_and_hash(src: str, dst: str, cancel_event=None,
                   algorithm: str = 'sha256') -> Tuple[int, str]:
    """Copy src -> dst through a temp file, hashing on the way. Returns (size, hex).

    ``dst`` is replaced atomically so a desktop sync client never uploads a half file.
    """
    hasher = (hashlib.new(algorithm) if algorithm else None)
    tmp = dst + '.cfs-tmp'
    size = 0
    try:
        with open(src, 'rb') as fin, open(tmp, 'wb') as fout:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise StorageError('同步已取消。')
                chunk = fin.read(COPY_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                fout.write(chunk)
                if hasher is not None:
                    hasher.update(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        shutil.copystat(src, tmp)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return size, (hasher.hexdigest() if hasher else '')


class LocalStorageAdapter(StorageAdapter):
    kind = 'local'
    supports_delta = False

    def __init__(self, base_dir: str):
        raw = str(base_dir or '').strip()
        if not raw:
            raise PermanentError('请先设置本地云盘同步目录。')
        self.base_dir = os.path.abspath(os.path.expanduser(os.path.expandvars(raw)))

    def _abs(self, remote_path: str) -> str:
        rel = normalize_rel(remote_path)
        if not rel:
            return self.base_dir
        target = os.path.abspath(os.path.join(self.base_dir, *rel.split('/')))
        # Guard against path traversal
        if target != self.base_dir and not target.startswith(self.base_dir + os.sep):
            raise PermanentError('非法的本地同步路径：%s' % remote_path)
        return target

    def ensure_directory(self, remote_path: str) -> bool:
        path = self._abs(remote_path)
        os.makedirs(path, exist_ok=True)
        return True

    def list_recursive(self, remote_path: str) -> Dict[str, FileEntry]:
        root = self._abs(remote_path)
        if not os.path.exists(root):
            return {}
        found: Dict[str, FileEntry] = {}
        # os.scandir instead of os.walk + os.stat per path: DirEntry caches the stat it
        # already got from the directory listing, which halves syscalls on Windows and
        # avoids re-resolving every path through the network redirector.
        stack = [(root, '')]
        while stack:
            dirpath, rel_dir = stack.pop()
            try:
                entries = list(os.scandir(dirpath))
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if name.endswith('.cfs-tmp'):
                    continue
                rel = (rel_dir + '/' + name).strip('/')
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    found[rel] = FileEntry(rel_path=rel, is_dir=True, size=0,
                                           mtime=st.st_mtime)
                    stack.append((entry.path, rel))
                else:
                    found[rel] = FileEntry(rel_path=rel, is_dir=False, size=st.st_size,
                                           mtime=st.st_mtime)
        return found

    def download_file(self, remote_path: str, local_path: str, cancel_event=None) -> str:
        src = self._abs(remote_path)
        if not os.path.isfile(src):
            raise NotFoundError('本地云盘文件不存在：%s' % remote_path)
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        self._copy_and_hash_to(src, local_path, cancel_event, None)
        return local_path

    def download_file_and_hash(self, remote_path: str, local_path: str,
                               algorithm: str = 'sha256',
                               cancel_event=None) -> Tuple[str, str]:
        """Copy and hash in a single pass (0.9.0 copied, then re-read for the hash)."""
        src = self._abs(remote_path)
        if not os.path.isfile(src):
            raise NotFoundError('本地云盘文件不存在：%s' % remote_path)
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        digest = self._copy_and_hash_to(src, local_path, cancel_event, algorithm)
        return local_path, digest

    @staticmethod
    def _copy_and_hash_to(src: str, dst: str, cancel_event,
                          algorithm: str = '') -> str:
        size, digest = _copy_and_hash(src, dst, cancel_event, algorithm or '')
        return digest

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        expected_etag: Optional[str] = None,
        cancel_event=None,
        precomputed_hash: Optional[str] = None,
    ) -> FileEntry:
        dst = self._abs(remote_path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # One pass: copy while hashing. The bytes written are identical to the source, so
        # a hash the caller already computed (from the Calibre temp file) can be reused.
        if precomputed_hash:
            _copy_and_hash(local_path, dst, cancel_event, '')
            digest = precomputed_hash
        else:
            _size, digest = _copy_and_hash(local_path, dst, cancel_event, 'sha256')
        st = os.stat(dst)
        return FileEntry(
            rel_path=normalize_rel(remote_path),
            is_dir=False,
            size=st.st_size,
            mtime=st.st_mtime,
            file_hash=digest,
        )

    def delete(self, remote_path: str) -> bool:
        target = self._abs(remote_path)
        if not os.path.exists(target):
            return True
        if os.path.isdir(target):
            shutil.rmtree(target)
        else:
            os.remove(target)
        return True

    def move(self, source_path: str, destination_path: str, overwrite: bool = False) -> bool:
        src = self._abs(source_path)
        dst = self._abs(destination_path)
        if not os.path.exists(src):
            raise NotFoundError('源路径不存在：%s' % source_path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):
            if overwrite:
                os.remove(dst)
            else:
                # Add unique suffix to avoid silently losing trash entries
                base, ext = os.path.splitext(dst)
                i = 1
                while os.path.exists('%s_%d%s' % (base, i, ext)):
                    i += 1
                dst = '%s_%d%s' % (base, i, ext)
        shutil.move(src, dst)
        return True

    def test(self, remote_path: str = '') -> int:
        target = self._abs(remote_path)
        os.makedirs(target, exist_ok=True)
        probe = os.path.join(target, '.cfs-write-probe.cfs-tmp')
        with open(probe, 'wb') as f:
            f.write(b'ok')
        os.remove(probe)
        return 200
