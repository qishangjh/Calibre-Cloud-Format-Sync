# -*- coding: utf-8 -*-
"""Unified three-way synchronization engine for Calibre ebook formats.

Inspired by Remotely Save v3 sync algorithm (local / prevSync / remote),
adapted for binary ebook formats (EPUB, PDF, etc.) managed by Calibre.
"""
import datetime
import os
import re
import tempfile
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional, Set, Tuple

from .models import (
    BaselineEntry,
    CONFLICT_KEEP_BOTH,
    CONFLICT_KEEP_LARGER,
    CONFLICT_KEEP_NEWER,
    CONFLICT_MANUAL,
    CONFLICT_SKIP,
    DEC_ACK_DELETE,
    DEC_ARCHIVE_REMOTE,
    DEC_CONFLICT_KEEP_BOTH,
    DEC_CONFLICT_KEEP_LOCAL,
    DEC_CONFLICT_KEEP_REMOTE,
    DEC_CONFLICT_MANUAL,
    DEC_CONFLICT_SKIP,
    DEC_DELETE_LOCAL,
    DEC_PROTECTED_DELETE,
    DEC_PULL_IMPORT,
    DEC_PULL_MOD,
    DEC_PULL_NEW,
    DEC_PUSH_MOD,
    DEC_PUSH_NEW,
    DEC_SKIP,
    DEC_UNMATCHED_REMOTE,
    DEL_NONE,
    DIR_BIDIRECTIONAL,
    DIR_PULL,
    DIR_PUSH,
    FileEntry,
    OP_CONFLICT,
    OP_DONE,
    OP_FAILED,
    OP_SKIPPED,
    SyncPlanItem,
    SyncSummary,
)
from .state_store import StateStore
from .storage_base import (NotFoundError, StorageAdapter, feature, hasher_factory,
                           join_remote, normalize_rel, sha256_file)

CALIBRE_FILE_RE = re.compile(r'\[Calibre-(\d+)\]\.([^./\\]+)$', re.I)


def safe_name(value: str, fallback: str = 'Unknown') -> str:
    value = str(value or fallback).strip()
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', value)
    value = value.rstrip('. ')
    return (value or fallback)[:180]


def make_conflict_copy_path(rel_path: str, origin: str = 'cloud') -> str:
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    base, ext = os.path.splitext(rel_path)
    return '%s.conflict-%s-%s%s' % (base, origin, stamp, ext)


def parse_calibre_rel(rel_path: str) -> Tuple[Optional[int], Optional[str]]:
    m = CALIBRE_FILE_RE.search(rel_path)
    if not m:
        return None, None
    return int(m.group(1)), m.group(2).upper()


class SyncEngine:
    """Three-way sync planner & executor working on any StorageAdapter."""

    def __init__(
        self,
        adapter: StorageAdapter,
        state_store: StateStore,
        scope: str,
        remote_root: str,
        direction: str = DIR_BIDIRECTIONAL,
        delete_policy: str = 'trash',
        conflict_policy: str = CONFLICT_MANUAL,
        trash_days: int = 30,
        delete_protect_count: int = 20,
        delete_protect_ratio: float = 0.30,
        progress_cb: Optional[Callable[[str, int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        auto_import_remote: bool = True,
    ):
        self.adapter = adapter
        self.state = state_store
        self.scope = scope
        self.remote_root = normalize_rel(remote_root)
        self.direction = direction
        self.delete_policy = delete_policy
        self.conflict_policy = conflict_policy
        self.trash_days = max(1, int(trash_days))
        self.delete_protect_count = max(1, int(delete_protect_count))
        self.delete_protect_ratio = max(0.05, min(1.0, float(delete_protect_ratio)))
        self.progress_cb = progress_cb
        self.cancel_event = cancel_event or threading.Event()
        self.auto_import_remote = bool(auto_import_remote)

    def _emit(self, message: str, current: int = 0, total: int = 0):
        if self.progress_cb:
            try:
                self.progress_cb(message, current, total)
            except Exception:
                pass

    def _is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    # --- Three-way change detection helpers ---
    @staticmethod
    def _local_possibly_changed(local: FileEntry, base: Optional[BaselineEntry]) -> bool:
        if base is None:
            return True
        if base.local_hash is None:
            return True
        if local.file_hash and local.file_hash == base.local_hash:
            return False
        if (
            base.local_size is not None
            and local.size is not None
            and int(base.local_size) == int(local.size)
            and base.local_mtime is not None
            and local.mtime is not None
            and abs(float(base.local_mtime) - float(local.mtime)) < 2.0
        ):
            return False
        return True

    @staticmethod
    def _remote_possibly_changed(remote: FileEntry, base: Optional[BaselineEntry]) -> bool:
        if base is None:
            return True
        if base.remote_hash is None and base.remote_etag is None:
            return True
        if remote.etag and base.remote_etag and remote.etag == base.remote_etag:
            if remote.size is None or base.remote_size is None or int(remote.size) == int(base.remote_size):
                return False
        if remote.file_hash and base.remote_hash and remote.file_hash == base.remote_hash:
            return False
        if (
            base.remote_size is not None
            and remote.size is not None
            and int(base.remote_size) == int(remote.size)
            and base.remote_mtime is not None
            and remote.mtime is not None
            and abs(float(base.remote_mtime) - float(remote.mtime)) < 2.0
        ):
            return False
        return True

    def _resolve_conflict_decision(self, local: FileEntry, remote: FileEntry, reason: str) -> str:
        policy = self.conflict_policy
        if self.direction == DIR_PUSH:
            return DEC_CONFLICT_KEEP_LOCAL
        if self.direction == DIR_PULL:
            return DEC_CONFLICT_KEEP_REMOTE
        if policy == CONFLICT_KEEP_NEWER:
            lt = float(local.mtime or 0.0)
            rt = float(remote.mtime or 0.0)
            return DEC_CONFLICT_KEEP_LOCAL if lt >= rt else DEC_CONFLICT_KEEP_REMOTE
        if policy == CONFLICT_KEEP_LARGER:
            ls = int(local.size or 0)
            rs = int(remote.size or 0)
            return DEC_CONFLICT_KEEP_LOCAL if ls >= rs else DEC_CONFLICT_KEEP_REMOTE
        if policy == CONFLICT_KEEP_BOTH:
            return DEC_CONFLICT_KEEP_BOTH
        if policy == CONFLICT_SKIP:
            return DEC_CONFLICT_SKIP
        return DEC_CONFLICT_MANUAL

    def build_plan(
        self,
        local_map: Dict[str, FileEntry],
        remote_map: Dict[str, FileEntry],
        baselines: Dict[str, BaselineEntry],
        all_book_ids: Set[int],
        allow_deletes: bool = True,
        restrict_paths: Optional[Set[str]] = None,
    ) -> List[SyncPlanItem]:
        """Pure three-way planner comparing local, remote, and baseline."""
        paths = sorted(set(local_map) | set(remote_map) | set(baselines))
        if restrict_paths is not None:
            paths = [p for p in paths if p in restrict_paths]

        plan: List[SyncPlanItem] = []
        allow_del = allow_deletes and (self.delete_policy != DEL_NONE)

        for rel in paths:
            l = local_map.get(rel)
            r = remote_map.get(rel)
            b = baselines.get(rel)
            bid = (l.book_id if l else None) or (b.book_id if b else None)
            fmt = (l.fmt if l else None) or (b.fmt if b else None)
            if bid is None:
                bid, fmt = parse_calibre_rel(rel)
            if not fmt:
                ext = os.path.splitext(rel)[1].lstrip('.').upper()
                if ext:
                    fmt = ext

            # Case 1: Both sides absent
            if not l and not r:
                if b:
                    plan.append(SyncPlanItem(rel, DEC_ACK_DELETE, '两端均已删除，清理基线', baseline=b, book_id=bid, fmt=fmt))
                continue

            # Case 2: Both sides present
            if l and r:
                l_maybe = self._local_possibly_changed(l, b)
                r_maybe = self._remote_possibly_changed(r, b)
                if not b:
                    # First sync with both sides present: compare fast or mark for hash check
                    if l.file_hash and r.file_hash and l.file_hash == r.file_hash:
                        plan.append(SyncPlanItem(rel, DEC_SKIP, '首次同步内容一致', l, r, b, bid, fmt))
                    else:
                        dec = self._resolve_conflict_decision(l, r, '首次同步双端存在差异')
                        plan.append(SyncPlanItem(rel, dec, '首次同步双端内容可能不同', l, r, b, bid, fmt))
                elif not l_maybe and not r_maybe:
                    plan.append(SyncPlanItem(rel, DEC_SKIP, '双端未变化', l, r, b, bid, fmt))
                elif l_maybe and not r_maybe:
                    if self.direction in (DIR_BIDIRECTIONAL, DIR_PUSH):
                        plan.append(SyncPlanItem(rel, DEC_PUSH_MOD, '本地已修改', l, r, b, bid, fmt))
                    else:
                        plan.append(SyncPlanItem(rel, DEC_SKIP, '单向拉取模式跳过本地修改', l, r, b, bid, fmt))
                elif r_maybe and not l_maybe:
                    if self.direction in (DIR_BIDIRECTIONAL, DIR_PULL):
                        plan.append(SyncPlanItem(rel, DEC_PULL_MOD, '云端已修改', l, r, b, bid, fmt))
                    else:
                        plan.append(SyncPlanItem(rel, DEC_SKIP, '单向推送模式跳过云端修改', l, r, b, bid, fmt))
                else:
                    dec = self._resolve_conflict_decision(l, r, '双端同时修改')
                    plan.append(SyncPlanItem(rel, dec, '双端均有修改', l, r, b, bid, fmt))
                continue

            # Case 3: Local only
            if l and not r:
                if b and b.remote_hash is not None:
                    # Existed remotely at last sync -> deleted on cloud
                    if self.direction == DIR_PUSH:
                        plan.append(SyncPlanItem(rel, DEC_PUSH_NEW, '单向推送补传云端缺失文件', l, None, b, bid, fmt))
                    elif allow_del:
                        plan.append(SyncPlanItem(rel, DEC_DELETE_LOCAL, '云端已删除，同步删除本地格式', l, None, b, bid, fmt, is_delete=True))
                    else:
                        plan.append(SyncPlanItem(rel, DEC_SKIP, '删除策略为不传播删除，保留本地文件', l, None, b, bid, fmt))
                else:
                    if self.direction in (DIR_BIDIRECTIONAL, DIR_PUSH):
                        plan.append(SyncPlanItem(rel, DEC_PUSH_NEW, '本地新增', l, None, b, bid, fmt))
                    else:
                        plan.append(SyncPlanItem(rel, DEC_SKIP, '单向拉取模式跳过本地新增', l, None, b, bid, fmt))
                continue

            # Case 4: Remote only
            if r and not l:
                if b and b.local_hash is not None:
                    # Existed locally at last sync -> deleted locally
                    if self.direction == DIR_PULL:
                        if bid is not None and bid in all_book_ids:
                            plan.append(SyncPlanItem(rel, DEC_PULL_NEW, '单向拉取恢复本地缺失格式', None, r, b, bid, fmt))
                        elif self.auto_import_remote and fmt:
                            plan.append(SyncPlanItem(rel, DEC_PULL_IMPORT, '单向拉取自动导入云端书籍', None, r, b, None, fmt))
                        else:
                            plan.append(SyncPlanItem(rel, DEC_UNMATCHED_REMOTE, '本地书库缺少对应书籍 ID', None, r, b, bid, fmt))
                    elif allow_del:
                        plan.append(SyncPlanItem(rel, DEC_ARCHIVE_REMOTE, '本地已删除，移入云端回收站', None, r, b, bid, fmt, is_delete=True))
                    else:
                        plan.append(SyncPlanItem(rel, DEC_SKIP, '删除策略为不传播删除，保留云端文件', None, r, b, bid, fmt))
                else:
                    if self.direction in (DIR_BIDIRECTIONAL, DIR_PULL):
                        if bid is not None and bid in all_book_ids:
                            plan.append(SyncPlanItem(rel, DEC_PULL_NEW, '云端新增', None, r, b, bid, fmt))
                        elif self.auto_import_remote and fmt:
                            plan.append(SyncPlanItem(rel, DEC_PULL_IMPORT, '云端新书，自动导入本地书库', None, r, b, None, fmt))
                        else:
                            plan.append(SyncPlanItem(rel, DEC_UNMATCHED_REMOTE, '无法匹配本地书库书籍 ID', None, r, b, bid, fmt))
                    else:
                        plan.append(SyncPlanItem(rel, DEC_SKIP, '单向推送模式跳过云端新增', None, r, b, bid, fmt))

        return plan

    def _apply_delete_protection(self, plan: List[SyncPlanItem], baseline_count: int) -> Tuple[List[SyncPlanItem], bool]:
        deletes = [p for p in plan if p.is_delete]
        if not deletes:
            return plan, False
        threshold_ratio = max(1, int(baseline_count * self.delete_protect_ratio)) if baseline_count > 0 else self.delete_protect_count
        limit = max(self.delete_protect_count, threshold_ratio)
        if baseline_count >= 5 and len(deletes) > limit:
            out = []
            for p in plan:
                if p.is_delete:
                    out.append(SyncPlanItem(
                        rel_path=p.rel_path,
                        decision=DEC_PROTECTED_DELETE,
                        reason='触发删除保护：计划删除 %d 项，超过阈值 %d' % (len(deletes), limit),
                        local=p.local, remote=p.remote, baseline=p.baseline,
                        book_id=p.book_id, fmt=p.fmt, is_delete=False,
                    ))
                else:
                    out.append(p)
            return out, True
        return plan, False

    def _snapshot_local(
        self,
        db,
        selected_formats: Set[str],
        book_rules: dict,
        relative_path_fn: Callable,
        book_ids: Optional[List[int]] = None,
        baselines: Optional[Dict[str, BaselineEntry]] = None,
    ) -> Tuple[Dict[str, FileEntry], Dict[str, str]]:
        """Snapshot local Calibre ebook formats into temp files safely (read via Calibre API)."""
        entries: Dict[str, FileEntry] = {}
        temp_paths: Dict[str, str] = {}
        book_fmt_to_rel: Dict[Tuple[int, str], str] = {}
        if baselines:
            for b_rel, b_entry in baselines.items():
                if b_entry.book_id is not None and b_entry.fmt:
                    book_fmt_to_rel[(int(b_entry.book_id), str(b_entry.fmt).upper())] = b_rel
        target_ids = list(book_ids) if book_ids is not None else list(db.all_book_ids())
        for bid in target_ids:
            if self._is_cancelled():
                break
            rule = dict(book_rules).get(str(bid), {})
            mode = rule.get('mode', 'inherit')
            if mode == 'exclude':
                continue
            try:
                mi = db.get_metadata(bid)
                book_formats = {str(x).upper() for x in db.formats(bid)}
            except Exception:
                continue
            chosen = book_formats & selected_formats
            if mode == 'include':
                chosen = book_formats & {str(x).upper() for x in rule.get('formats', [])}
            for fmt in sorted(chosen):
                rel = book_fmt_to_rel.get((int(bid), fmt)) or normalize_rel(relative_path_fn(mi, bid, fmt))
                meta_mtime = None
                size_hint = None
                try:
                    fmt_meta = db.format_metadata(bid, fmt) or {}
                    mt = fmt_meta.get('mtime')
                    if hasattr(mt, 'timestamp'):
                        meta_mtime = mt.timestamp()
                    elif isinstance(mt, (int, float)):
                        meta_mtime = float(mt)
                    sh = fmt_meta.get('size')
                    size_hint = int(sh) if isinstance(sh, (int, float)) else None
                except Exception:
                    meta_mtime = None
                # A format whose size and Calibre mtime still match the last
                # successful sync is the same bytes, so reuse that hash and do
                # not copy the file to a temp at all -- the temp is materialised
                # lazily by _local_tmp() only if this item really must be pushed.
                # This is the same size+mtime rule rsync uses to skip reading.
                base = (baselines or {}).get(rel)
                if (feature('trust_local_mtime') and base and base.local_hash
                        and size_hint is not None
                        and base.local_size == size_hint and meta_mtime is not None
                        and base.local_mtime is not None
                        and abs(float(base.local_mtime) - float(meta_mtime)) <= 2.0):
                    entries[rel] = FileEntry(
                        rel_path=rel,
                        is_dir=False,
                        size=size_hint,
                        mtime=meta_mtime,
                        file_hash=base.local_hash,
                        book_id=int(bid),
                        fmt=fmt,
                    )
                    continue
                fd, tmp = tempfile.mkstemp(prefix='cfs-local-', suffix='.' + fmt.lower())
                os.close(fd)
                try:
                    db.copy_format_to(bid, fmt, tmp)
                    st = os.stat(tmp)
                    entries[rel] = FileEntry(
                        rel_path=rel,
                        is_dir=False,
                        size=st.st_size,
                        mtime=meta_mtime or st.st_mtime,
                        file_hash=sha256_file(tmp),
                        book_id=int(bid),
                        fmt=fmt,
                    )
                    temp_paths[rel] = tmp
                except Exception:
                    if os.path.exists(tmp):
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
                    raise
        return entries, temp_paths

    def _scan_remote(
        self,
        selected_formats: Set[str],
        book_rules: dict,
        all_book_ids: Set[int],
        baselines: Dict[str, BaselineEntry],
        force_full: bool = False,
    ) -> Tuple[Dict[str, FileEntry], bool, Optional[str]]:
        """List remote files using Delta API when available, else recursive scan."""
        used_delta = False
        new_delta: Optional[str] = None
        raw_entries: Dict[str, FileEntry] = {}

        if getattr(self.adapter, 'supports_delta', False) and not force_full:
            saved_delta = self.state.get_meta(self.scope, 'delta_link')
            changed, deleted, new_delta, is_full_reset = self.adapter.list_changes(self.remote_root, saved_delta)
            used_delta = True
            if is_full_reset:
                raw_entries = changed
            else:
                # Reconstruct remote view from last baseline + delta changes - delta deletions
                for rel, b in baselines.items():
                    if b.remote_hash is not None or b.remote_etag is not None or b.remote_id is not None:
                        raw_entries[rel] = FileEntry(
                            rel_path=rel,
                            is_dir=False,
                            size=b.remote_size,
                            mtime=b.remote_mtime,
                            etag=b.remote_etag,
                            file_hash=b.remote_hash,
                            remote_id=b.remote_id,
                        )
                for del_rel in deleted:
                    raw_entries.pop(normalize_rel(del_rel), None)
                for rel, entry in changed.items():
                    if entry.is_dir:
                        continue
                    raw_entries[normalize_rel(rel)] = entry
        else:
            raw_entries = self.adapter.list_recursive(self.remote_root)

        filtered: Dict[str, FileEntry] = {}
        for rel, entry in raw_entries.items():
            if entry.is_dir or rel.startswith('.cfs-trash/'):
                continue
            ext = os.path.splitext(rel)[1].lstrip('.').upper()
            if ext not in selected_formats:
                continue
            bid, _ = parse_calibre_rel(rel)
            if bid is not None and bid in all_book_ids:
                rule = dict(book_rules).get(str(bid), {})
                mode = rule.get('mode', 'inherit')
                if mode == 'exclude':
                    continue
                if mode == 'include' and ext not in {str(x).upper() for x in rule.get('formats', [])}:
                    continue
            filtered[rel] = entry
        return filtered, used_delta, new_delta

    @staticmethod
    def _cloud_title_author(rel_path: str) -> Tuple[str, str]:
        """Derive a readable title/author from the ORIGINAL cloud file name.

        Auto-import first downloads to a random ``cfs-remote-xxxx`` temp file.
        Calibre's TXT metadata reader (and some other formats without embedded
        metadata) then uses that temp stem as the title, which is what users
        saw as a garbled name.  The cloud name is the reliable fallback.
        """
        base_name = os.path.splitext(os.path.basename(rel_path))[0]
        clean_title = re.sub(r'\s*\[Calibre-\d+\]\s*$', '', base_name, flags=re.I).strip() or base_name
        author = ''
        # Cloud libraries often name files "书名 作者：某人.txt" or "《书名》作者：某人.txt".
        m = re.search(r'\s*作者\s*[：:]\s*([^/\\]+?)\s*$', clean_title)
        if m:
            author = m.group(1).strip()
            title_part = clean_title[:m.start()].strip()
            if title_part:
                clean_title = title_part
        return clean_title, author

    def _build_import_metadata(self, local_path: str, rel_path: str, fmt: str):
        clean_title, filename_author = self._cloud_title_author(rel_path)
        parent_dir = os.path.basename(os.path.dirname(rel_path)).strip()
        if filename_author:
            fallback_authors = [filename_author]
        elif parent_dir and parent_dir.upper() != fmt.upper():
            fallback_authors = [parent_dir]
        else:
            fallback_authors = ['Unknown']
        local_stem = os.path.splitext(os.path.basename(local_path))[0]

        mi = None
        try:
            from calibre.ebooks.metadata.meta import get_metadata
            with open(local_path, 'rb') as stream:
                mi = get_metadata(stream, stream_type=fmt.lower(), use_libprs_metadata=True)
        except Exception:
            mi = None

        if mi is None:
            try:
                from calibre.ebooks.metadata.book.base import Metadata
                mi = Metadata(clean_title, fallback_authors)
            except Exception:
                class _SimpleMeta:
                    def __init__(self, title, authors):
                        self.title = title
                        self.authors = authors
                mi = _SimpleMeta(clean_title, fallback_authors)
        else:
            title = str(getattr(mi, 'title', '') or '').strip()
            # The temp download is called cfs-remote-xxxx.<ext>; TXT get_metadata
            # returns that stem as the title. Never let a temp name leak into
            # the library: fall back to the original cloud file name instead.
            title_is_temp = (title == local_stem or title.lower().startswith('cfs-remote-'))
            if not title or title.lower() in ('unknown', 'untitled', 'unknown title', '未知') or title_is_temp:
                mi.title = clean_title
                try:
                    mi.title_sort = clean_title
                except Exception:
                    pass
            authors = getattr(mi, 'authors', None) or []
            bad_authors = (not authors or all(
                str(a).strip().lower() in ('', 'unknown', '未知', 'none', 'n/a') for a in authors))
            # TXT metadata readers also infer authors from the directory name;
            # when the title came from the temp file, any inferred author is
            # equally untrustworthy. The explicit 作者：xxx suffix in the cloud
            # name is the best source then. For normal embedded metadata keep
            # the authors that came with the book.
            if filename_author and (title_is_temp or bad_authors):
                mi.authors = [filename_author]
                try:
                    mi.author_sort = filename_author
                except Exception:
                    pass
            elif bad_authors:
                mi.authors = fallback_authors
                try:
                    mi.author_sort = ' & '.join(fallback_authors)
                except Exception:
                    pass
        return mi

    def _import_new_book(self, db, local_path: str, rel_path: str, fmt: str) -> int:
        mi = self._build_import_metadata(local_path, rel_path, fmt)
        # Use Calibre's own "Add books" backend (Cache.add_books) so the book
        # entry, format copy and library file names are produced exactly as
        # Calibre's Add Books action does (title/author based naming, hooks,
        # post-add plugins) instead of hand-writing the DB and a temp-named
        # format file. Fall back to the old primitives on older APIs/fakes.
        add_books = getattr(db, 'add_books', None)
        if callable(add_books):
            try:
                ids, _duplicates = add_books(
                    [(mi, {fmt: local_path})],
                    add_duplicates=True,
                    apply_import_tags=True,
                    preserve_uuid=False,
                    run_hooks=True,
                )
                if ids:
                    return int(ids[0])
            except TypeError:
                # Older Calibre signature: let the create_book_entry path run.
                pass
        try:
            new_book_id = db.create_book_entry(mi, apply_import_tags=False)
        except TypeError:
            new_book_id = db.create_book_entry(mi)
        with open(local_path, 'rb') as stream:
            db.add_format(new_book_id, fmt, stream, replace=True)
        return int(new_book_id)

    def _download_temp(self, rel_path: str) -> Tuple[str, str]:
        ext = os.path.splitext(rel_path)[1] or '.bin'
        fd, tmp = tempfile.mkstemp(prefix='cfs-remote-', suffix=ext)
        os.close(fd)
        try:
            remote_path = join_remote(self.remote_root, rel_path)
            # One pass: the adapter digests the bytes as it writes them, instead of
            # downloading and then re-reading the whole book to hash it.
            fn = getattr(self.adapter, 'download_file_and_hash', None)
            if fn is not None:
                return fn(remote_path, tmp, algorithm='sha256', cancel_event=self.cancel_event)
            self.adapter.download_file(remote_path, tmp, cancel_event=self.cancel_event)
            return tmp, sha256_file(tmp)
        except Exception:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise

    def _local_tmp(self, db, rel_path: str, book_id, fmt, temp_locals: dict) -> str:
        """Materialise the temp copy of a local format, reusing an existing one."""
        tmp = temp_locals.get(rel_path)
        if tmp and os.path.exists(tmp):
            return tmp
        fd, tmp = tempfile.mkstemp(prefix='cfs-local-', suffix='.' + str(fmt or os.path.splitext(rel_path)[1]).lstrip('.').lower())
        os.close(fd)
        try:
            db.copy_format_to(int(book_id), fmt, tmp)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        temp_locals[rel_path] = tmp
        return tmp

    @staticmethod
    def _known_remote_sha256(entry) -> str:
        """Server-reported SHA-256 of a remote entry, or '' when the cloud only
        exposes a foreign algorithm (OneDrive quickXor, S3 multipart ETag, a plain
        WebDAV ETag) -- those are never compared against a local SHA-256."""
        if entry is None:
            return ''
        extra = getattr(entry, 'extra', None) or {}
        for key in ('sha256', 'sha256Hash', 'SHA-256', 'sha_256'):
            val = extra.get(key)
            if val and len(str(val)) == 64:
                return str(val).lower()
        etag = str(getattr(entry, 'etag', '') or '').strip('"')
        if len(etag) == 64 and all(c in '0123456789abcdefABCDEF' for c in etag):
            return etag.lower()
        return ''

    def _archive_remote(self, rel_path: str) -> str:
        stamp = datetime.datetime.now().strftime('%Y-%m-%d_%H%M%S')
        trash_rel = '.cfs-trash/%s/%s' % (stamp, rel_path)
        self.adapter.move(
            join_remote(self.remote_root, rel_path),
            join_remote(self.remote_root, trash_rel),
            overwrite=False,
        )
        return trash_rel

    def _purge_trash(self) -> int:
        cutoff = datetime.datetime.now() - datetime.timedelta(days=self.trash_days)
        trash_root = join_remote(self.remote_root, '.cfs-trash')
        try:
            entries = self.adapter.list_recursive(trash_root)
        except Exception:
            return 0
        removed = 0
        for rel, item in entries.items():
            if item.is_dir:
                continue
            first = rel.split('/', 1)[0]
            try:
                stamp = datetime.datetime.strptime(first, '%Y-%m-%d_%H%M%S')
            except ValueError:
                continue
            if stamp < cutoff:
                try:
                    self.adapter.delete(join_remote(trash_root, rel))
                    removed += 1
                except Exception:
                    pass
        return removed

    def _record_conflict(self, item: SyncPlanItem, remote_hash: Optional[str] = None, reason: Optional[str] = None):
        self.state.upsert_conflict(self.scope, {
            'rel_path': item.rel_path,
            'reason': reason or item.reason,
            'book_id': item.book_id,
            'fmt': item.fmt,
            'local_hash': item.local.file_hash if item.local else None,
            'local_mtime': item.local.mtime if item.local else None,
            'local_size': item.local.size if item.local else None,
            'remote_hash': remote_hash or (item.remote.file_hash if item.remote else None),
            'remote_mtime': item.remote.mtime if item.remote else None,
            'remote_size': item.remote.size if item.remote else None,
            'remote_etag': item.remote.etag if item.remote else None,
            'remote_id': item.remote.remote_id if item.remote else None,
        })

    def _save_synced_baseline(
        self,
        rel: str,
        book_id: Optional[int],
        fmt: Optional[str],
        local_entry: Optional[FileEntry],
        remote_entry: Optional[FileEntry],
        local_hash: Optional[str],
        remote_hash: Optional[str],
    ):
        self.state.upsert_baseline(self.scope, BaselineEntry(
            rel_path=rel,
            book_id=book_id,
            fmt=fmt,
            local_hash=local_hash,
            local_mtime=local_entry.mtime if local_entry else None,
            local_size=local_entry.size if local_entry else None,
            remote_hash=remote_hash,
            remote_etag=remote_entry.etag if remote_entry else None,
            remote_mtime=remote_entry.mtime if remote_entry else None,
            remote_size=remote_entry.size if remote_entry else None,
            remote_id=remote_entry.remote_id if remote_entry else None,
            prev_sync_time=time.time(),
        ))

    def run(
        self,
        db,
        selected_formats: Set[str],
        book_rules: dict,
        relative_path_fn: Callable,
        book_ids: Optional[List[int]] = None,
        force_full_scan: bool = False,
        target_type: str = '',
    ) -> SyncSummary:
        """Execute a full or scoped three-way sync run."""
        run_id = uuid.uuid4().hex[:12]
        summary = SyncSummary(
            run_id=run_id,
            target_type=target_type or self.adapter.kind,
            target_scope=self.scope,
            direction=self.direction,
            delete_policy=self.delete_policy,
            conflict_policy=self.conflict_policy,
        )
        is_full_library = book_ids is None
        all_book_ids = set(db.all_book_ids())
        baselines = self.state.load_baselines(self.scope)
        temp_locals: Dict[str, str] = {}

        try:
            self._emit('正在扫描本地 Calibre 书库…', 0, 0)
            local_map, temp_locals = self._snapshot_local(
                db, selected_formats, book_rules, relative_path_fn, book_ids=book_ids, baselines=baselines
            )
            if self._is_cancelled():
                summary.cancelled = True
                return summary

            self._emit('正在扫描云端目录…', 0, 0)
            self.adapter.ensure_directory(self.remote_root)
            remote_map, used_delta, new_delta = self._scan_remote(
                selected_formats, book_rules, all_book_ids, baselines, force_full=force_full_scan
            )
            summary.used_delta = used_delta
            if self._is_cancelled():
                summary.cancelled = True
                return summary

            restrict_paths = set(local_map.keys()) if not is_full_library else None
            plan = self.build_plan(
                local_map,
                remote_map,
                baselines,
                all_book_ids,
                allow_deletes=is_full_library,
                restrict_paths=restrict_paths,
            )

            plan, protected = self._apply_delete_protection(plan, len(baselines))
            if protected:
                summary.delete_protection_triggered = True
                summary.warnings.append('检测到大量删除操作，已自动启用删除保护拦截。')

            actionable = [p for p in plan if p.decision != DEC_SKIP]
            if actionable:
                self.state.enqueue_plan(run_id, self.scope, actionable)

            # Progress must reflect real work: skipped (unchanged) entries are
            # not "processed" and must not inflate the total, otherwise the bar
            # stalls at e.g. 3/200 even though every actionable item finished.
            total = len(actionable)
            processed = 0
            for item in plan:
                if self._is_cancelled():
                    summary.cancelled = True
                    break
                dec = item.decision
                if dec == DEC_SKIP:
                    summary.skipped += 1
                    continue

                processed += 1
                self._emit('正在处理 (%d/%d)：%s' % (processed, total, item.rel_path), processed, total)
                remote_tmp = None
                try:
                    if dec == DEC_ACK_DELETE:
                        self.state.delete_baseline(self.scope, item.rel_path)
                        self.state.update_op_status(run_id, self.scope, item.rel_path, OP_DONE)

                    elif dec == DEC_PROTECTED_DELETE:
                        summary.protected_deletes += 1
                        self._record_conflict(item, reason=item.reason)
                        self.state.update_op_status(run_id, self.scope, item.rel_path, OP_CONFLICT, item.reason)

                    elif dec == DEC_UNMATCHED_REMOTE:
                        summary.conflicts_queued += 1
                        self._record_conflict(item, reason=item.reason)
                        self.state.update_op_status(run_id, self.scope, item.rel_path, OP_CONFLICT, item.reason)

                    elif dec in (DEC_PUSH_NEW, DEC_PUSH_MOD):
                        local_tmp = self._local_tmp(db, item.rel_path, item.book_id, item.fmt, temp_locals)
                        local_hash = (item.local.file_hash if item.local else '') or ''
                        uploaded = self.adapter.upload_file(
                            local_tmp,
                            join_remote(self.remote_root, item.rel_path),
                            expected_etag=item.remote.etag if (item.remote and dec == DEC_PUSH_MOD) else None,
                            cancel_event=self.cancel_event,
                            precomputed_hash=local_hash or None,
                        )
                        summary.uploaded += 1
                        self._save_synced_baseline(
                            item.rel_path, item.book_id, item.fmt,
                            item.local, uploaded or item.remote,
                            item.local.file_hash, (uploaded.file_hash if uploaded else item.local.file_hash),
                        )
                        self.state.delete_conflict(self.scope, item.rel_path)
                        self.state.update_op_status(run_id, self.scope, item.rel_path, OP_DONE)

                    elif dec == DEC_PULL_IMPORT:
                        remote_tmp, rhash = self._download_temp(item.rel_path)
                        new_bid = self._import_new_book(db, remote_tmp, item.rel_path, item.fmt)
                        item.book_id = new_bid
                        summary.downloaded += 1
                        summary.imported += 1
                        summary.imported_ids.append(int(new_bid))
                        self._save_synced_baseline(
                            item.rel_path, new_bid, item.fmt,
                            item.local, item.remote,
                            rhash, rhash,
                        )
                        self.state.delete_conflict(self.scope, item.rel_path)
                        self.state.update_op_status(run_id, self.scope, item.rel_path, OP_DONE)

                    elif dec in (DEC_PULL_NEW, DEC_PULL_MOD):
                        remote_tmp, rhash = self._download_temp(item.rel_path)
                        with open(remote_tmp, 'rb') as stream:
                            db.add_format(item.book_id, item.fmt, stream, replace=True)
                        summary.downloaded += 1
                        self._save_synced_baseline(
                            item.rel_path, item.book_id, item.fmt,
                            item.local, item.remote,
                            rhash, rhash,
                        )
                        self.state.delete_conflict(self.scope, item.rel_path)
                        self.state.update_op_status(run_id, self.scope, item.rel_path, OP_DONE)

                    elif dec == DEC_DELETE_LOCAL:
                        db.remove_formats({item.book_id: (item.fmt,)})
                        summary.removed_local += 1
                        self.state.delete_baseline(self.scope, item.rel_path)
                        self.state.update_op_status(run_id, self.scope, item.rel_path, OP_DONE)

                    elif dec == DEC_ARCHIVE_REMOTE:
                        try:
                            self._archive_remote(item.rel_path)
                            summary.archived_remote += 1
                        except NotFoundError:
                            # In delta mode the remote view is rebuilt from the
                            # baseline. If the file vanished without a tombstone
                            # reaching us, retrying the move 404s forever and
                            # keeps the failed item (and stale delta token) alive.
                            # The desired end state is already reached: drop the
                            # stale baseline and let the run succeed.
                            summary.warnings.append(
                                '%s：云端文件已不存在，已清理残留基线。' % item.rel_path)
                        self.state.delete_baseline(self.scope, item.rel_path)
                        self.state.delete_conflict(self.scope, item.rel_path)
                        self.state.update_op_status(run_id, self.scope, item.rel_path, OP_DONE)

                    elif dec in (
                        DEC_CONFLICT_KEEP_LOCAL,
                        DEC_CONFLICT_KEEP_REMOTE,
                        DEC_CONFLICT_KEEP_BOTH,
                        DEC_CONFLICT_MANUAL,
                        DEC_CONFLICT_SKIP,
                    ):
                        lhash = item.local.file_hash if item.local else None
                        # A "conflict" whose remote side already carries a matching SHA-256
                        # reported by the server is a false alarm: settle it from the listing
                        # instead of downloading the whole book to discover that.
                        rhash = self._known_remote_sha256(item.remote)
                        if lhash and rhash and lhash == rhash:
                            summary.skipped += 1
                            self._save_synced_baseline(
                                item.rel_path, item.book_id, item.fmt,
                                item.local, item.remote, lhash, rhash,
                            )
                            self.state.delete_conflict(self.scope, item.rel_path)
                            self.state.update_op_status(run_id, self.scope, item.rel_path, OP_SKIPPED)
                            continue
                        # Otherwise verify actual content before declaring a true conflict
                        remote_tmp, rhash = self._download_temp(item.rel_path)
                        if lhash and rhash and lhash == rhash:
                            summary.skipped += 1
                            self._save_synced_baseline(
                                item.rel_path, item.book_id, item.fmt,
                                item.local, item.remote, lhash, rhash,
                            )
                            self.state.delete_conflict(self.scope, item.rel_path)
                            self.state.update_op_status(run_id, self.scope, item.rel_path, OP_SKIPPED)
                            continue

                        if dec == DEC_CONFLICT_KEEP_LOCAL:
                            local_tmp = self._local_tmp(db, item.rel_path, item.book_id, item.fmt, temp_locals)
                            uploaded = self.adapter.upload_file(
                                local_tmp,
                                join_remote(self.remote_root, item.rel_path),
                                cancel_event=self.cancel_event,
                                precomputed_hash=lhash or None,
                            )
                            summary.uploaded += 1
                            self._save_synced_baseline(
                                item.rel_path, item.book_id, item.fmt,
                                item.local, uploaded or item.remote, lhash, lhash,
                            )
                            self.state.update_op_status(run_id, self.scope, item.rel_path, OP_DONE)

                        elif dec == DEC_CONFLICT_KEEP_REMOTE:
                            with open(remote_tmp, 'rb') as stream:
                                db.add_format(item.book_id, item.fmt, stream, replace=True)
                            summary.downloaded += 1
                            self._save_synced_baseline(
                                item.rel_path, item.book_id, item.fmt,
                                item.local, item.remote, rhash, rhash,
                            )
                            self.state.update_op_status(run_id, self.scope, item.rel_path, OP_DONE)

                        elif dec == DEC_CONFLICT_KEEP_BOTH:
                            # Upload local version as a timestamped conflict copy, keep cloud copy intact
                            copy_rel = make_conflict_copy_path(item.rel_path, 'local')
                            local_tmp = self._local_tmp(db, item.rel_path, item.book_id, item.fmt, temp_locals)
                            self.adapter.upload_file(
                                local_tmp,
                                join_remote(self.remote_root, copy_rel),
                                cancel_event=self.cancel_event,
                                precomputed_hash=lhash or None,
                            )
                            summary.conflict_copies += 1
                            summary.warnings.append('%s：已保存本地冲突副本 %s（未覆盖原文件）。' % (item.rel_path, copy_rel))
                            self._record_conflict(item, remote_hash=rhash, reason='已生成本地冲突副本，可人工核对后关闭')
                            self.state.update_op_status(run_id, self.scope, item.rel_path, OP_CONFLICT, '已生成冲突副本')

                        else:
                            # manual or skip: never overwrite either side
                            summary.conflicts_queued += 1
                            summary.errors.append('%s：%s，已保留两端原文件等待处理。' % (item.rel_path, item.reason))
                            self._record_conflict(item, remote_hash=rhash)
                            self.state.update_op_status(run_id, self.scope, item.rel_path, OP_CONFLICT, item.reason)

                except Exception as exc:
                    summary.failed += 1
                    msg = '%s：%s' % (item.rel_path, exc)
                    summary.errors.append(msg)
                    self.state.update_op_status(run_id, self.scope, item.rel_path, OP_FAILED, str(exc), increment_retry=True)
                finally:
                    if remote_tmp and os.path.exists(remote_tmp):
                        try:
                            os.remove(remote_tmp)
                        except OSError:
                            pass

            # Persist OneDrive deltaLink only when a full library scan completed cleanly without cancellation
            if used_delta and new_delta and is_full_library and not summary.cancelled and summary.failed == 0:
                self.state.set_meta(self.scope, 'delta_link', new_delta)

            if is_full_library and not summary.cancelled and summary.failed == 0:
                summary.purged_trash = self._purge_trash()
            self.state.clear_completed_ops(self.scope)
        finally:
            for tmp in temp_locals.values():
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            summary.finished_at = time.time()
            try:
                self.state.record_history(summary, self.scope)
            except Exception:
                pass
        return summary

    def resolve_conflict_item(self, db, conflict: dict, action: str) -> str:
        """Resolve one queued conflict manually: keep_local | keep_remote | keep_both | ignore."""
        rel = conflict['rel_path']
        bid = conflict.get('book_id')
        fmt = conflict.get('fmt')

        if action == 'ignore':
            self.state.resolve_conflict(self.scope, rel, 'ignored')
            return '已忽略冲突：%s' % rel

        if action == 'keep_local':
            if not bid or not fmt:
                raise ValueError('无法确定本地书籍 ID 或格式：%s' % rel)
            fd, tmp = tempfile.mkstemp(prefix='cfs-res-', suffix='.' + fmt.lower())
            os.close(fd)
            try:
                db.copy_format_to(int(bid), fmt, tmp)
                lhash = sha256_file(tmp)
                uploaded = self.adapter.upload_file(
                    tmp,
                    join_remote(self.remote_root, rel),
                    cancel_event=self.cancel_event,
                    precomputed_hash=lhash,
                )
                local_entry = FileEntry(rel_path=rel, size=os.path.getsize(tmp), mtime=time.time(), file_hash=lhash, book_id=int(bid), fmt=fmt)
                self._save_synced_baseline(rel, int(bid), fmt, local_entry, uploaded, lhash, lhash)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            self.state.resolve_conflict(self.scope, rel, 'keep_local')
            return '已保留本地版本并上传：%s' % rel

        if action == 'keep_remote':
            if not bid or not fmt:
                raise ValueError('无法确定本地书籍 ID 或格式：%s' % rel)
            tmp, rhash = self._download_temp(rel)
            try:
                with open(tmp, 'rb') as stream:
                    db.add_format(int(bid), fmt, stream, replace=True)
                local_entry = FileEntry(rel_path=rel, size=os.path.getsize(tmp), mtime=time.time(), file_hash=rhash, book_id=int(bid), fmt=fmt)
                self._save_synced_baseline(rel, int(bid), fmt, local_entry, None, rhash, rhash)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            self.state.resolve_conflict(self.scope, rel, 'keep_remote')
            return '已保留云端版本并导入：%s' % rel

        if action == 'keep_both':
            if not bid or not fmt:
                raise ValueError('无法确定本地书籍 ID 或格式：%s' % rel)
            copy_rel = make_conflict_copy_path(rel, 'local')
            fd, tmp = tempfile.mkstemp(prefix='cfs-res-', suffix='.' + fmt.lower())
            os.close(fd)
            try:
                db.copy_format_to(int(bid), fmt, tmp)
                keep_hash = str(conflict.get('local_hash') or '') or None
                self.adapter.upload_file(
                    tmp,
                    join_remote(self.remote_root, copy_rel),
                    cancel_event=self.cancel_event,
                    precomputed_hash=keep_hash,
                )
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            self.state.resolve_conflict(self.scope, rel, 'keep_both:' + copy_rel)
            return '已将本地版本另存为云端副本：%s' % copy_rel

        raise ValueError('未知冲突处理动作：%s' % action)
