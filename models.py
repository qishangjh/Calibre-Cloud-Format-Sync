# -*- coding: utf-8 -*-
"""Shared data models for the Cloud Format Sync three-way sync engine."""
from dataclasses import dataclass, field
from typing import Dict, List, Optional
import time


# Sync directions (UI separates direction from delete policy)
DIR_BIDIRECTIONAL = 'bidirectional'
DIR_PULL = 'pull'
DIR_PUSH = 'push'
VALID_DIRECTIONS = (DIR_BIDIRECTIONAL, DIR_PULL, DIR_PUSH)

# Delete propagation policies
DEL_NONE = 'none'
DEL_TRASH = 'trash'           # Archive remote deletions to .cfs-trash; remove local
DEL_PROPAGATE_ALL = 'all'     # Same safe trash on remote; remove local on remote deletion
VALID_DELETE_POLICIES = (DEL_NONE, DEL_TRASH, DEL_PROPAGATE_ALL)

# Conflict resolution policies (binary ebook files: never text-merge)
CONFLICT_KEEP_NEWER = 'keep_newer'
CONFLICT_KEEP_LARGER = 'keep_larger'
CONFLICT_KEEP_BOTH = 'keep_both'
CONFLICT_MANUAL = 'manual'
CONFLICT_SKIP = 'skip'
VALID_CONFLICT_POLICIES = (
    CONFLICT_KEEP_NEWER,
    CONFLICT_KEEP_LARGER,
    CONFLICT_KEEP_BOTH,
    CONFLICT_MANUAL,
    CONFLICT_SKIP,
)

# Decision types emitted by the three-way planner
DEC_SKIP = 'skip'
DEC_PUSH_NEW = 'push_new'
DEC_PUSH_MOD = 'push_modified'
DEC_PULL_NEW = 'pull_new'
DEC_PULL_MOD = 'pull_modified'
DEC_PULL_IMPORT = 'pull_import'
DEC_DELETE_LOCAL = 'delete_local'
DEC_ARCHIVE_REMOTE = 'archive_remote'
DEC_CONFLICT_KEEP_LOCAL = 'conflict_keep_local'
DEC_CONFLICT_KEEP_REMOTE = 'conflict_keep_remote'
DEC_CONFLICT_KEEP_BOTH = 'conflict_keep_both'
DEC_CONFLICT_MANUAL = 'conflict_manual'
DEC_CONFLICT_SKIP = 'conflict_skip'
DEC_ACK_DELETE = 'ack_delete'
DEC_PROTECTED_DELETE = 'protected_delete'
DEC_UNMATCHED_REMOTE = 'unmatched_remote'

# Operation queue statuses
OP_PENDING = 'pending'
OP_DONE = 'done'
OP_FAILED = 'failed'
OP_CONFLICT = 'conflict'
OP_SKIPPED = 'skipped'


@dataclass
class FileEntry:
    """Normalized metadata for a local or remote ebook format file."""
    rel_path: str
    is_dir: bool = False
    size: Optional[int] = None
    mtime: Optional[float] = None     # Unix timestamp in seconds (UTC)
    etag: Optional[str] = None
    file_hash: Optional[str] = None   # SHA-256 hex digest (lowercase)
    remote_id: Optional[str] = None
    book_id: Optional[int] = None
    fmt: Optional[str] = None
    extra: Dict[str, object] = field(default_factory=dict)


@dataclass
class BaselineEntry:
    """Last successfully synchronized state for a relative path."""
    rel_path: str
    book_id: Optional[int] = None
    fmt: Optional[str] = None
    local_hash: Optional[str] = None
    local_mtime: Optional[float] = None
    local_size: Optional[int] = None
    remote_hash: Optional[str] = None
    remote_etag: Optional[str] = None
    remote_mtime: Optional[float] = None
    remote_size: Optional[int] = None
    remote_id: Optional[str] = None
    prev_sync_time: float = field(default_factory=time.time)


@dataclass
class SyncPlanItem:
    """A single planned action produced by three-way comparison."""
    rel_path: str
    decision: str
    reason: str = ''
    local: Optional[FileEntry] = None
    remote: Optional[FileEntry] = None
    baseline: Optional[BaselineEntry] = None
    book_id: Optional[int] = None
    fmt: Optional[str] = None
    is_delete: bool = False
    retries: int = 0


@dataclass
class SyncSummary:
    """Result metrics returned by a sync run."""
    run_id: str = ''
    target_type: str = ''
    target_scope: str = ''
    direction: str = DIR_BIDIRECTIONAL
    delete_policy: str = DEL_TRASH
    conflict_policy: str = CONFLICT_MANUAL
    uploaded: int = 0
    downloaded: int = 0
    imported: int = 0
    # IDs of books created by auto-import during this run. The UI uses the
    # count to tell Calibre's library model that rows were appended while the
    # sync worker was running (the DB write alone does not refresh the view).
    imported_ids: List[int] = field(default_factory=list)
    archived_remote: int = 0
    removed_local: int = 0
    conflict_copies: int = 0
    conflicts_queued: int = 0
    skipped: int = 0
    failed: int = 0
    protected_deletes: int = 0
    purged_trash: int = 0
    cancelled: bool = False
    delete_protection_triggered: bool = False
    used_delta: bool = False
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def format_text(self, target_label: str = '') -> str:
        status = '已取消' if self.cancelled else '同步完成'
        lines = [
            '%s：上传 %d、下载/导入 %d、云端回收站 %d、本地删除 %d、冲突副本 %d、待处理冲突 %d、未变化 %d、失败 %d。'
            % (
                status, self.uploaded, self.downloaded, self.archived_remote,
                self.removed_local, self.conflict_copies, self.conflicts_queued,
                self.skipped, self.failed,
            )
        ]
        if self.protected_deletes:
            lines.append('删除保护已拦截 %d 项删除操作（请检查书库或调整阈值）。' % self.protected_deletes)
        if self.imported:
            lines.append('其中自动导入新书 %d 本。' % self.imported)
        if self.purged_trash:
            lines.append('已清理过期云端回收站文件 %d 个。' % self.purged_trash)
        if self.used_delta:
            lines.append('增量检测：OneDrive Delta API。')
        if target_label:
            lines.append('目标：%s' % target_label)
        if self.warnings:
            lines.append('\n提示：\n' + '\n'.join(self.warnings[:15]))
        if self.errors:
            lines.append('\n详情：\n' + '\n'.join(self.errors[:25]))
        return '\n'.join(lines)
