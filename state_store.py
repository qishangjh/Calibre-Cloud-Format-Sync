# -*- coding: utf-8 -*-
"""SQLite-backed persistent state store for baselines, conflicts, ops queue, and history."""
import hashlib
import json
import os
import sqlite3
import threading
import time
from typing import Dict, List, Optional

from .models import BaselineEntry, OP_PENDING

SCHEMA_VERSION = 1


def _scope_hash(text: str) -> str:
    return hashlib.sha1(str(text or 'default').encode('utf-8')).hexdigest()[:12]


def default_state_db_path(library_id: str) -> str:
    try:
        from calibre.constants import config_dir
        base = os.path.join(config_dir, 'plugins')
    except Exception:
        base = os.path.expanduser('~/.calibre_cfs')
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, 'cloud_format_sync_state_%s.db' % _scope_hash(library_id))


class StateStore:
    """Thread-safe SQLite store scoped by library_id + target_scope."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute('PRAGMA journal_mode=WAL')
            self._conn.execute('PRAGMA synchronous=NORMAL')
            self._init_schema()

    def _init_schema(self):
        self._conn.executescript('''
            CREATE TABLE IF NOT EXISTS meta (
                scope TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT,
                updated_at REAL,
                PRIMARY KEY (scope, key)
            );

            CREATE TABLE IF NOT EXISTS sync_state (
                scope TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                book_id INTEGER,
                fmt TEXT,
                local_hash TEXT,
                local_mtime REAL,
                local_size INTEGER,
                remote_hash TEXT,
                remote_etag TEXT,
                remote_mtime REAL,
                remote_size INTEGER,
                remote_id TEXT,
                prev_sync_time REAL,
                PRIMARY KEY (scope, rel_path)
            );

            CREATE TABLE IF NOT EXISTS conflicts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                reason TEXT,
                book_id INTEGER,
                fmt TEXT,
                local_hash TEXT,
                local_mtime REAL,
                local_size INTEGER,
                remote_hash TEXT,
                remote_mtime REAL,
                remote_size INTEGER,
                remote_etag TEXT,
                remote_id TEXT,
                detected_at REAL,
                status TEXT DEFAULT 'open',
                resolved_at REAL,
                resolution TEXT,
                UNIQUE(scope, rel_path)
            );

            CREATE TABLE IF NOT EXISTS pending_ops (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                decision TEXT NOT NULL,
                book_id INTEGER,
                fmt TEXT,
                reason TEXT,
                status TEXT DEFAULT 'pending',
                retries INTEGER DEFAULT 0,
                last_error TEXT,
                updated_at REAL
            );

            CREATE TABLE IF NOT EXISTS sync_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                target_type TEXT,
                direction TEXT,
                started_at REAL,
                finished_at REAL,
                uploaded INTEGER DEFAULT 0,
                downloaded INTEGER DEFAULT 0,
                archived_remote INTEGER DEFAULT 0,
                removed_local INTEGER DEFAULT 0,
                conflict_copies INTEGER DEFAULT 0,
                conflicts_queued INTEGER DEFAULT 0,
                skipped INTEGER DEFAULT 0,
                failed INTEGER DEFAULT 0,
                cancelled INTEGER DEFAULT 0,
                used_delta INTEGER DEFAULT 0,
                errors_json TEXT
            );
        ''')
        self._conn.commit()

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # --- Meta (e.g. deltaLink, last sync timestamp) ---
    def get_meta(self, scope: str, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                'SELECT value FROM meta WHERE scope=? AND key=?', (scope, key)
            ).fetchone()
            return row['value'] if row else default

    def set_meta(self, scope: str, key: str, value: Optional[str]):
        with self._lock:
            if value is None:
                self._conn.execute('DELETE FROM meta WHERE scope=? AND key=?', (scope, key))
            else:
                self._conn.execute(
                    'INSERT OR REPLACE INTO meta(scope, key, value, updated_at) VALUES (?, ?, ?, ?)',
                    (scope, key, str(value), time.time()),
                )
            self._conn.commit()

    # --- Legacy 0.6.0 migration ---
    def migrate_legacy_state(self, scope: str, legacy_dict: Dict[str, dict]) -> int:
        if not legacy_dict:
            return 0
        with self._lock:
            existing = self._conn.execute(
                'SELECT COUNT(1) AS c FROM sync_state WHERE scope=?', (scope,)
            ).fetchone()['c']
            if existing > 0:
                return 0
            now = time.time()
            count = 0
            for rel, entry in legacy_dict.items():
                if not isinstance(entry, dict):
                    continue
                self._conn.execute(
                    '''INSERT OR REPLACE INTO sync_state(
                        scope, rel_path, book_id, fmt,
                        local_hash, remote_hash, prev_sync_time
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)''',
                    (
                        scope, rel, entry.get('book_id'), entry.get('fmt'),
                        entry.get('local_hash'), entry.get('remote_hash'), now,
                    ),
                )
                count += 1
            self._conn.commit()
            return count

    # --- Baselines ---
    def load_baselines(self, scope: str) -> Dict[str, BaselineEntry]:
        with self._lock:
            rows = self._conn.execute(
                'SELECT * FROM sync_state WHERE scope=?', (scope,)
            ).fetchall()
        out = {}
        for r in rows:
            out[r['rel_path']] = BaselineEntry(
                rel_path=r['rel_path'],
                book_id=r['book_id'],
                fmt=r['fmt'],
                local_hash=r['local_hash'],
                local_mtime=r['local_mtime'],
                local_size=r['local_size'],
                remote_hash=r['remote_hash'],
                remote_etag=r['remote_etag'],
                remote_mtime=r['remote_mtime'],
                remote_size=r['remote_size'],
                remote_id=r['remote_id'],
                prev_sync_time=r['prev_sync_time'] or 0.0,
            )
        return out

    def upsert_baseline(self, scope: str, entry: BaselineEntry):
        with self._lock:
            self._conn.execute(
                '''INSERT OR REPLACE INTO sync_state(
                    scope, rel_path, book_id, fmt,
                    local_hash, local_mtime, local_size,
                    remote_hash, remote_etag, remote_mtime, remote_size,
                    remote_id, prev_sync_time
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    scope, entry.rel_path, entry.book_id, entry.fmt,
                    entry.local_hash, entry.local_mtime, entry.local_size,
                    entry.remote_hash, entry.remote_etag, entry.remote_mtime, entry.remote_size,
                    entry.remote_id, entry.prev_sync_time or time.time(),
                ),
            )
            self._conn.commit()

    def delete_baseline(self, scope: str, rel_path: str):
        with self._lock:
            self._conn.execute(
                'DELETE FROM sync_state WHERE scope=? AND rel_path=?',
                (scope, rel_path),
            )
            self._conn.commit()

    # --- Conflict Queue ---
    def upsert_conflict(self, scope: str, data: dict):
        with self._lock:
            self._conn.execute(
                '''INSERT OR REPLACE INTO conflicts(
                    scope, rel_path, reason, book_id, fmt,
                    local_hash, local_mtime, local_size,
                    remote_hash, remote_mtime, remote_size,
                    remote_etag, remote_id, detected_at, status, resolved_at, resolution
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', NULL, NULL)''',
                (
                    scope,
                    data['rel_path'],
                    data.get('reason', ''),
                    data.get('book_id'),
                    data.get('fmt'),
                    data.get('local_hash'),
                    data.get('local_mtime'),
                    data.get('local_size'),
                    data.get('remote_hash'),
                    data.get('remote_mtime'),
                    data.get('remote_size'),
                    data.get('remote_etag'),
                    data.get('remote_id'),
                    time.time(),
                ),
            )
            self._conn.commit()

    def list_conflicts(self, scope: str, status: str = 'open') -> List[dict]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    'SELECT * FROM conflicts WHERE scope=? AND status=? ORDER BY detected_at DESC',
                    (scope, status),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    'SELECT * FROM conflicts WHERE scope=? ORDER BY detected_at DESC',
                    (scope,),
                ).fetchall()
        return [dict(r) for r in rows]

    def resolve_conflict(self, scope: str, rel_path: str, resolution: str):
        with self._lock:
            self._conn.execute(
                '''UPDATE conflicts SET status='resolved', resolved_at=?, resolution=?
                   WHERE scope=? AND rel_path=?''',
                (time.time(), resolution, scope, rel_path),
            )
            self._conn.commit()

    def delete_conflict(self, scope: str, rel_path: str):
        with self._lock:
            self._conn.execute(
                'DELETE FROM conflicts WHERE scope=? AND rel_path=?',
                (scope, rel_path),
            )
            self._conn.commit()

    # --- Persistent Operation Queue ---
    def enqueue_plan(self, run_id: str, scope: str, items: list):
        now = time.time()
        with self._lock:
            self._conn.executemany(
                '''INSERT INTO pending_ops(
                    run_id, scope, rel_path, decision, book_id, fmt, reason,
                    status, retries, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)''',
                [
                    (
                        run_id, scope, it.rel_path, it.decision,
                        it.book_id, it.fmt, it.reason, OP_PENDING, now,
                    )
                    for it in items
                ],
            )
            self._conn.commit()

    def update_op_status(
        self,
        run_id: str,
        scope: str,
        rel_path: str,
        status: str,
        error: Optional[str] = None,
        increment_retry: bool = False,
    ):
        with self._lock:
            if increment_retry:
                self._conn.execute(
                    '''UPDATE pending_ops
                       SET status=?, last_error=?, retries=retries+1, updated_at=?
                       WHERE run_id=? AND scope=? AND rel_path=?''',
                    (status, error, time.time(), run_id, scope, rel_path),
                )
            else:
                self._conn.execute(
                    '''UPDATE pending_ops
                       SET status=?, last_error=?, updated_at=?
                       WHERE run_id=? AND scope=? AND rel_path=?''',
                    (status, error, time.time(), run_id, scope, rel_path),
                )
            self._conn.commit()

    def list_incomplete_ops(self, scope: str, limit: int = 200) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                '''SELECT * FROM pending_ops
                   WHERE scope=? AND status IN ('pending', 'failed')
                   ORDER BY updated_at DESC LIMIT ?''',
                (scope, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_completed_ops(self, scope: str, keep_recent: int = 200):
        with self._lock:
            self._conn.execute(
                '''DELETE FROM pending_ops
                   WHERE scope=? AND status IN ('done', 'skipped')
                   AND id NOT IN (
                       SELECT id FROM pending_ops
                       WHERE scope=? AND status IN ('done', 'skipped')
                       ORDER BY updated_at DESC LIMIT ?
                   )''',
                (scope, scope, keep_recent),
            )
            self._conn.commit()

    def clear_incomplete_ops(self, scope: str):
        with self._lock:
            self._conn.execute(
                "DELETE FROM pending_ops WHERE scope=? AND status IN ('pending', 'failed')",
                (scope,),
            )
            self._conn.commit()

    # --- History ---
    def record_history(self, summary, scope: str):
        with self._lock:
            self._conn.execute(
                '''INSERT INTO sync_history(
                    run_id, scope, target_type, direction,
                    started_at, finished_at, uploaded, downloaded,
                    archived_remote, removed_local, conflict_copies,
                    conflicts_queued, skipped, failed, cancelled,
                    used_delta, errors_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    summary.run_id, scope, summary.target_type, summary.direction,
                    summary.started_at, summary.finished_at, summary.uploaded,
                    summary.downloaded, summary.archived_remote, summary.removed_local,
                    summary.conflict_copies, summary.conflicts_queued, summary.skipped,
                    summary.failed, 1 if summary.cancelled else 0,
                    1 if summary.used_delta else 0,
                    json.dumps(summary.errors[:50], ensure_ascii=False),
                ),
            )
            self._conn.commit()

    def list_history(self, scope: str, limit: int = 30) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                '''SELECT * FROM sync_history WHERE scope=?
                   ORDER BY started_at DESC LIMIT ?''',
                (scope, limit),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d['errors'] = json.loads(d.get('errors_json') or '[]')
            except Exception:
                d['errors'] = []
            out.append(d)
        return out
