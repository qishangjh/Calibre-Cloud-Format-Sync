# -*- coding: utf-8 -*-
"""Calibre InterfaceAction & 5-tab management dialog for Cloud Format Sync 0.9.7."""
import datetime
import os
import time
import traceback
import uuid
from typing import Optional

from qt.core import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDesktopServices,
    QDialog,
    QAction,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    Qt,
    QThread,
    QTimer,
    QToolButton,
    QUrl,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)
from calibre.gui2.actions import InterfaceAction
from calibre.db.cache import EventType

from calibre_plugins.cloud_format_sync.config import (
    BACKEND_LABELS,
    get_library_schemes,
    get_profile_val,
    get_scheme_scope,
    get_scheme_target_label,
    get_sync_direction,
    prefs,
    register_known_library,
    save_library_schemes,
    save_library_profile,
)
from calibre_plugins.cloud_format_sync.local_storage import LocalStorageAdapter
from calibre_plugins.cloud_format_sync.models import (
    CONFLICT_KEEP_BOTH,
    CONFLICT_KEEP_LARGER,
    CONFLICT_KEEP_NEWER,
    CONFLICT_MANUAL,
    CONFLICT_SKIP,
    DEL_NONE,
    DEL_PROPAGATE_ALL,
    DEL_TRASH,
    DIR_BIDIRECTIONAL,
    DIR_PULL,
    DIR_PUSH,
    SyncSummary,
)
from calibre_plugins.cloud_format_sync.onedrive import (
    ACCESS_APP_FOLDER,
    ACCESS_FULL,
    ACCOUNT_PERSONAL,
    ACCOUNT_TENANT,
    ACCOUNT_WORK_SCHOOL,
    DEFAULT_ONEDRIVE_CLIENT_ID,
    OneDriveClient,
    resolve_client_id,
)
from calibre_plugins.cloud_format_sync.s3 import S3Client
from calibre_plugins.cloud_format_sync.scheduler import SyncScheduler
from calibre_plugins.cloud_format_sync.state_store import StateStore, default_state_db_path
from calibre_plugins.cloud_format_sync.sync_engine import SyncEngine, safe_name
from calibre_plugins.cloud_format_sync.taskbar_progress import TaskbarProgress
from calibre_plugins.cloud_format_sync.webdav import WebDAVClient


def _fmt_time(ts) -> str:
    if not ts:
        return '-'
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return '-'


def _fmt_size(size) -> str:
    if size is None:
        return '-'
    val = float(size)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if val < 1024 or unit == 'GB':
            return '%.1f %s' % (val, unit) if unit != 'B' else '%d B' % int(val)
        val /= 1024.0
    return str(size)


DIALOG_QSS = """
QDialog {
    font-size: 13px;
}
QTabWidget::pane {
    border: 1px solid #d5dbe3;
    border-radius: 6px;
    padding: 4px;
}
QGroupBox {
    font-weight: 600;
    border: 1px solid #dde2e8;
    border-radius: 8px;
    margin-top: 10px;
    padding: 12px 12px 10px 12px;
    background-color: palette(base);
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 5px;
    color: palette(windowText);
}
QFrame#cfsHeaderBanner {
    border: 1px solid #d5e3f6;
    border-radius: 8px;
    background-color: #f3f7fd;
    padding: 8px 12px;
}
QPushButton {
    padding: 5px 12px;
    border-radius: 5px;
    border: 1px solid #c5cdd8;
}
QPushButton:hover {
    border-color: #4f86c6;
}
QPushButton#cfsPrimaryBtn {
    background-color: #2f6fde;
    color: white;
    border: none;
    font-weight: 600;
    padding: 6px 14px;
}
QPushButton#cfsPrimaryBtn:hover {
    background-color: #255ec0;
}
QPushButton#cfsPrimaryBtn:disabled {
    background-color: #9bb8e8;
}
QLineEdit, QComboBox, QSpinBox {
    padding: 4px 6px;
    border-radius: 4px;
    border: 1px solid #c9d1dc;
}
QPlainTextEdit {
    border: 1px solid #d8dee6;
    border-radius: 6px;
    font-family: monospace;
    font-size: 12px;
}
QProgressBar {
    border: 1px solid #d0d7e2;
    border-radius: 5px;
    text-align: center;
    height: 16px;
}
QProgressBar::chunk {
    background-color: #2f6fde;
    border-radius: 4px;
}
"""


class CloudFormatSyncAction(InterfaceAction):
    name = 'Cloud Format Sync'
    action_spec = ('Cloud Format Sync', None,
                   '单击立即同步当前书库；右侧下拉打开同步详情、设置与分书库方案 (0.9.7)', None)
    # Left click runs the sync immediately; the arrow opens our menu.
    popup_type = QToolButton.MenuButtonPopup
    # DB events raised by Calibre's background workers (including our own sync
    # worker adding imported books/formats) must be handled on the GUI thread:
    # the handler starts QTimers and touches the Qt library model.
    database_event_received = pyqtSignal(object, object)

    def genesis(self):
        self.qaction.triggered.connect(self.sync_now)
        self._listened_db = None
        self._state_store: Optional[StateStore] = None
        self._active_dialog: Optional[SyncDialog] = None
        self._taskbar = TaskbarProgress(self.gui)
        self._taskbar_epoch = 0
        self.scheduler = SyncScheduler(
            self.gui,
            sync_runner=self._execute_sync_worker,
            debounce_ms=int(prefs.get('debounce_ms', 2000)),
            job_manager=(getattr(self.gui, 'job_manager', None)
                         or getattr(self.gui, 'jobs', None)),
            job_manager_getter=lambda: (getattr(self.gui, 'job_manager', None)
                                        or getattr(self.gui, 'jobs', None)),
        )
        self.scheduler.progress.connect(self._on_sync_progress)
        self.scheduler.finished.connect(self._on_sync_finished)
        self.scheduler.failed.connect(self._on_sync_failed)
        self.scheduler.running_changed.connect(self._on_running_changed)
        self.database_event_received.connect(self._handle_database_event)
        self._ensure_state_store()
        self._sync_book_action = QAction('立即同步本书 (Cloud Format Sync)', self.gui)
        self._sync_book_action.triggered.connect(self.sync_selected_books_now)
        self._build_toolbar_menu()
        self._register_listener()
        self.scheduler.configure(
            debounce_ms=int(prefs.get('debounce_ms', 2000)),
            scan_interval_minutes=int(self._get_val('scan_interval_minutes', 0)) if self._get_val('enabled', True) else 0,
        )

    # ------------------------------------------------------------------ toolbar
    def _build_toolbar_menu(self):
        """Dropdown menu for details/settings; the button itself syncs now."""
        self.menu = QMenu(self.gui)
        act_sync = QAction('立即同步当前书库', self.menu)
        act_sync.triggered.connect(self.sync_now)
        self.menu.addAction(act_sync)
        self._menu_scheme_info = QAction('', self.menu)
        self._menu_scheme_info.setEnabled(False)
        self.menu.addAction(self._menu_scheme_info)
        self.menu.addSeparator()

        act_details = QAction('同步详情与日志…', self.menu)
        act_details.triggered.connect(lambda checked=False: self.show_dialog(tab_index=4))
        self.menu.addAction(act_details)
        act_conflicts = QAction('冲突队列…', self.menu)
        act_conflicts.triggered.connect(lambda checked=False: self.show_dialog(tab_index=3))
        self.menu.addAction(act_conflicts)
        act_scheme = QAction('当前书库同步方案与设置…', self.menu)
        act_scheme.triggered.connect(lambda checked=False: self.show_dialog(tab_index=0))
        self.menu.addAction(act_scheme)
        act_accounts = QAction('账号设置（OneDrive / WebDAV）…', self.menu)
        act_accounts.triggered.connect(lambda checked=False: self.show_dialog(tab_index=1))
        self.menu.addAction(act_accounts)

        self._library_menu = QMenu('各书库同步方案（切换书库后编辑）', self.menu)
        self.menu.addMenu(self._library_menu)
        self.menu.aboutToShow.connect(self._refresh_toolbar_menu)
        self.qaction.setMenu(self.menu)
        self._refresh_toolbar_menu()

    def _library_scheme_summary(self, library_id: str) -> str:
        """One-line description of the sync scheme stored for one library."""
        try:
            library_enabled = bool(get_profile_val(library_id, 'enabled', True))
            schemes = get_library_schemes(library_id)
            parts = []
            for s in schemes:
                tick = '✓' if s.get('enabled', True) else '✗'
                parts.append('%s %s' % (tick, self._scheme_label(s)))
            if not parts:
                parts = ['（未添加存储方案）']
            prefix = ''
            if not library_enabled:
                prefix = '【书库同步已禁用】'
            elif not any(s.get('enabled', True) for s in schemes):
                prefix = '【未启用任何方案】'
            direction = get_sync_direction(library_id)
            dir_name = {DIR_BIDIRECTIONAL: '双向', DIR_PULL: '仅拉取', DIR_PUSH: '仅推送'}.get(direction, direction)
            fmts = [str(x).upper() for x in (get_profile_val(library_id, 'selected_formats', []) or [])]
            return '%s%s · %s · %s' % (
                prefix, '；'.join(parts), dir_name, '/'.join(fmts) or '无格式')
        except Exception:
            return '方案信息不可用'

    def _refresh_toolbar_menu(self):
        try:
            current_id = self._current_library_id()
            current_name = self._current_library_name()
            self._menu_scheme_info.setText(
                '当前方案（%s）：%s' % (current_name, self._library_scheme_summary(current_id)))
            self._library_menu.clear()
            known = dict(prefs.get('known_libraries') or {})
            if current_id not in known:
                known[current_id] = current_name
            if len(known) <= 1:
                act = self._library_menu.addAction('（尚未记录其他书库）')
                act.setEnabled(False)
                return
            # Read-only overview: each library's scheme is independent. To edit
            # one, switch Calibre to that library and use its toolbar menu.
            for lid, name in sorted(known.items(), key=lambda kv: str(kv[1]).lower()):
                mark = '● ' if str(lid) == str(current_id) else ''
                act = self._library_menu.addAction(
                    '%s%s — %s' % (mark, name or lid, self._library_scheme_summary(str(lid))))
                act.setEnabled(False)
        except Exception:
            traceback.print_exc()

    # ------------------------------------------------------------------ sync
    def _status_message(self, text: str, timeout_ms: int = 4000):
        try:
            self.gui.statusBar().showMessage(text, timeout_ms)
        except Exception:
            pass

    def sync_now(self, checked: bool = False):
        """Toolbar click: immediately sync the current library with its own profile."""
        try:
            self._register_current_library()
            if not bool(self._get_val('enabled', True)):
                self._status_message('Cloud Format Sync：当前书库未启用同步，请用按钮右侧下拉菜单打开“当前书库同步方案与设置”。', 6000)
                return
            if not self.active_schemes():
                self._status_message('Cloud Format Sync：当前书库没有启用的存储方案，请从下拉菜单打开“当前书库同步方案与设置”添加或勾选。', 6000)
                return
            started = self.start_background_sync(None, quiet=True, force_full_scan=False)
            if not started:
                self._status_message('Cloud Format Sync：已有任务在运行，完成后将自动补跑当前书库。', 5000)
            else:
                self._status_message('Cloud Format Sync：已开始同步「%s」，进度见任务列表/任务栏。' % self._current_library_name(), 3000)
        except Exception:
            traceback.print_exc()

    def _current_library_id(self) -> str:
        try:
            db = self.gui.current_db.new_api
            return str(getattr(db, 'library_id', None) or getattr(db, 'backend_id', None) or 'default')
        except Exception:
            return 'default'

    def _current_library_name(self) -> str:
        try:
            db = self.gui.current_db.new_api
            name = getattr(db, 'server_library_name', None)
            if name:
                return str(name)
            path = getattr(getattr(db, 'backend', None), 'library_path', None)
            if path:
                return os.path.basename(os.path.normpath(str(path)))
        except Exception:
            pass
        return self._current_library_id()[:8]

    def _register_current_library(self):
        try:
            register_known_library(self._current_library_id(), self._current_library_name())
        except Exception:
            pass

    def _get_val(self, key: str, default=None):
        return get_profile_val(self._current_library_id(), key, default)

    def _save_profile(self, updates: dict, mirror_to_global: bool = False):
        save_library_profile(self._current_library_id(), updates, mirror_to_global=mirror_to_global)

    # ---------------------------------------------------------- storage schemes
    def library_schemes(self):
        """All storage schemes bound to the currently opened Calibre library."""
        return get_library_schemes(self._current_library_id())

    def active_schemes(self):
        """Schemes to sync right now (library master switch + per-scheme checkbox)."""
        if not bool(self._get_val('enabled', True)):
            return []
        return [s for s in self.library_schemes() if s.get('enabled', True)]

    def save_current_schemes(self, schemes):
        return save_library_schemes(self._current_library_id(), schemes)

    def scheme_for_scope(self, scope: str):
        for s in self.library_schemes():
            try:
                if get_scheme_scope(s) == scope:
                    return s
            except Exception:
                continue
        return None

    def library_scopes(self):
        out = []
        for s in self.library_schemes():
            try:
                sc = get_scheme_scope(s)
            except Exception:
                continue
            if sc not in out:
                out.append(sc)
        return out

    def _ensure_state_store(self) -> StateStore:
        lib_id = self._current_library_id()
        self._register_current_library()
        db_path = default_state_db_path(lib_id)
        if self._state_store is None or self._state_store.db_path != db_path:
            if self._state_store is not None:
                self._state_store.close()
            self._state_store = StateStore(db_path)
        return self._state_store

    def current_scope(self) -> str:
        """Primary scope (first active scheme) kept for older callers."""
        schemes = self.active_schemes() or self.library_schemes()
        return get_scheme_scope(schemes[0]) if schemes else 'disabled'

    def _scheme_label(self, scheme: dict) -> str:
        return '%s → %s' % (scheme.get('name') or BACKEND_LABELS.get(scheme.get('backend'), ''),
                            get_scheme_target_label(scheme))

    def _target_label(self) -> str:
        schemes = self.active_schemes() or self.library_schemes()
        if not schemes:
            return '未配置存储方案'
        return ' + '.join(self._scheme_label(s) for s in schemes)

    def _unregister_listener(self):
        if self._listened_db is not None:
            try:
                self._listened_db.remove_listener(self.on_database_event)
            except Exception:
                pass
            self._listened_db = None

    def _register_listener(self):
        try:
            db = self.gui.current_db.new_api
            if self._listened_db is not db:
                self._unregister_listener()
                db.add_listener(self.on_database_event, check_already_added=True)
                self._listened_db = db
        except Exception:
            traceback.print_exc()

    def initialization_complete(self):
        self._attach_context_menu()
        self.refresh_sync_status_column()

    def _attach_context_menu(self):
        try:
            lv = getattr(self.gui, 'library_view', None)
            if lv is None:
                return
            ctx = getattr(lv, 'context_menu', None)
            if ctx is not None and self._sync_book_action not in ctx.actions():
                ctx.addSeparator()
                ctx.addAction(self._sync_book_action)
        except Exception:
            traceback.print_exc()

    def sync_selected_books_now(self):
        try:
            ids = list(self.gui.library_view.get_selected_ids())
        except Exception:
            ids = []
        if not ids:
            QMessageBox.information(self.gui, 'Cloud Format Sync', '请先在书库中选择要同步的书籍。')
            return
        self.update_books_sync_status(ids, '待同步')
        started = self.start_background_sync(ids, quiet=False, force_full_scan=False)
        if not started:
            QMessageBox.information(self.gui, 'Cloud Format Sync', '已有同步任务正在运行，完成后将自动执行补充同步。')

    def sync_status_col_key(self) -> str:
        col = str(prefs.get('sync_status_column', '#cfs_sync_status') or '#cfs_sync_status').strip()
        return col if col.startswith('#') else ('#' + col)

    def has_sync_status_column(self) -> bool:
        try:
            db = self.gui.current_db.new_api
            return self.sync_status_col_key() in db.field_metadata.custom_field_keys()
        except Exception:
            return False

    def ensure_sync_status_column(self) -> tuple:
        """Return (created: bool, message: str)."""
        col_key = self.sync_status_col_key()
        label = col_key.lstrip('#')
        try:
            db = self.gui.current_db.new_api
            if col_key in db.field_metadata.custom_field_keys():
                self.refresh_sync_status_column()
                return False, '同步状态列（%s）已存在，已刷新状态。' % col_key
            db.create_custom_column(
                label=label,
                name='同步状态',
                datatype='text',
                is_multiple=False,
                display={'description': 'Cloud Format Sync 同步状态'},
            )
            return True, '已创建自定义列「同步状态」（%s）。请重启 Calibre 后在书库列表中显示该列。' % col_key
        except Exception as e:
            return False, '创建同步状态列失败：%s' % e

    def update_books_sync_status(self, book_ids, status_text: str):
        if not book_ids or not self.has_sync_status_column():
            return
        try:
            db = self.gui.current_db.new_api
            col_key = self.sync_status_col_key()
            updates = {int(bid): status_text for bid in book_ids}
            db.set_field(col_key, updates)
            if hasattr(self.gui, 'library_view') and hasattr(self.gui.library_view, 'model'):
                try:
                    self.gui.library_view.model().refresh_ids(list(updates.keys()))
                except Exception:
                    pass
        except Exception:
            pass

    def refresh_sync_status_column(self, book_ids=None):
        if not self.has_sync_status_column():
            return
        try:
            db = self.gui.current_db.new_api
            store = self._ensure_state_store()
            book_rules = dict(self._get_val('book_rules', {}))
            synced_ids = set()
            conflict_ids = set()
            failed_ids = set()
            # A book counts as synced/conflicted/failed if ANY of this
            # library's storage schemes says so.
            for scope in self.library_scopes():
                baselines = store.load_baselines(scope)
                synced_ids.update(
                    int(b.book_id) for b in baselines.values() if b.book_id is not None)
                for c in store.list_conflicts(scope, status='open'):
                    if c.get('book_id') is not None:
                        conflict_ids.add(int(c['book_id']))
                for op in store.list_incomplete_ops(scope, limit=500):
                    rel = str(op.get('rel_path', ''))
                    b = baselines.get(rel)
                    if b and b.book_id is not None:
                        failed_ids.add(int(b.book_id))

            target_ids = list(book_ids) if book_ids is not None else list(db.all_book_ids())
            updates = {}
            for bid in target_ids:
                bid_i = int(bid)
                rule = book_rules.get(str(bid_i), {})
                if rule.get('mode') == 'exclude':
                    updates[bid_i] = '已排除'
                elif bid_i in conflict_ids:
                    updates[bid_i] = '有冲突'
                elif bid_i in failed_ids:
                    updates[bid_i] = '同步失败'
                elif bid_i in synced_ids:
                    updates[bid_i] = '已同步'
                else:
                    updates[bid_i] = '未同步'
            if updates:
                db.set_field(self.sync_status_col_key(), updates)
                if hasattr(self.gui, 'library_view') and hasattr(self.gui.library_view, 'model'):
                    try:
                        self.gui.library_view.model().refresh_ids(list(updates.keys()))
                    except Exception:
                        pass
        except Exception:
            pass

    def library_changed(self, db):
        self._register_listener()
        self._ensure_state_store()
        self._attach_context_menu()
        self.refresh_sync_status_column()

    def shutting_down(self):
        self._unregister_listener()
        self.scheduler.stop()
        try:
            self._taskbar.clear()
            self._taskbar.close()
        except Exception:
            pass
        if self._state_store is not None:
            self._state_store.close()
            self._state_store = None

    def apply_settings(self):
        self._register_listener()
        self.scheduler.configure(
            debounce_ms=int(prefs.get('debounce_ms', 2000)),
            scan_interval_minutes=int(prefs.get('scan_interval_minutes', 0)),
        )

    def on_database_event(self, event_type, library_id, event_data):
        if self.scheduler.is_running() and self.scheduler.is_worker_thread():
            # These events are our own worker's import/format writes. The UI is
            # refreshed explicitly on the GUI thread in _on_sync_finished once
            # the run has finished; scheduling another sync from here would
            # also start a QTimer from the worker thread (not allowed by Qt).
            return
        if QThread.currentThread() != self.thread():
            self.database_event_received.emit(event_type, event_data)
            return
        self._handle_database_event(event_type, event_data)

    def _handle_database_event(self, event_type, event_data):
        if not self._get_val('enabled', True) or not self._get_val('auto_sync', True):
            return
        ids = []
        full_scan = False
        try:
            if event_type == EventType.book_created:
                ids.append(int(event_data))
            elif event_type in (EventType.format_added, EventType.book_edited):
                ids.append(int(event_data[0]))
            elif event_type == getattr(EventType, 'books_removed', object()):
                full_scan = True
            elif event_type == EventType.formats_removed:
                full_scan = True
                ids.extend(int(x) for x in event_data.keys())
        except Exception:
            return
        if not ids and not full_scan:
            return
        direction = get_sync_direction(self._current_library_id())
        del_policy = str(self._get_val('delete_policy', DEL_TRASH))
        if direction == DIR_BIDIRECTIONAL and del_policy != DEL_NONE:
            full_scan = True
        if ids:
            self.update_books_sync_status(ids, '待同步')
        self.scheduler.schedule_ids(ids, full_scan=full_scan)

    def _relative_path(self, mi, book_id, fmt):
        relative_parts = []
        if self._get_val('format_folders', True):
            relative_parts.append(safe_name(fmt.upper()))
        if self._get_val('author_folders', True):
            authors = getattr(mi, 'authors', None) or ['Unknown']
            relative_parts.append(safe_name(' & '.join(str(x) for x in authors)))
        title = getattr(mi, 'title', None) or 'Untitled'
        filename = '%s [Calibre-%s].%s' % (safe_name(title), book_id, fmt.lower())
        return '/'.join(relative_parts + [filename])

    def _persist_onedrive_token(self, token_data: dict):
        prefs['onedrive_token'] = dict(token_data)
        prefs.commit()

    def _default_scheme(self):
        schemes = self.active_schemes() or self.library_schemes()
        return schemes[0] if schemes else None

    def build_adapter_and_root(self, scheme=None):
        """Build one adapter for a storage scheme (backend + path).

        Accounts (WebDAV endpoint/credentials, OneDrive OAuth identity/token,
        S3 keys) are global; the backend type and remote/local path come from
        the per-library scheme.
        """
        if scheme is None:
            scheme = self._default_scheme()
        if scheme is None:
            raise RuntimeError('当前书库未配置存储方案。')
        backend = str(scheme.get('backend') or 'local')
        path = str(scheme.get('path') or '').strip()
        if backend == 'onedrive':
            acct_type = str(prefs.get('onedrive_account_type', ACCOUNT_PERSONAL))
            tenant_id = str(prefs.get('onedrive_tenant_id', ''))
            access_mode = str(prefs.get('onedrive_access_mode', ACCESS_APP_FOLDER))
            use_custom = bool(prefs.get('onedrive_use_custom_client_id', False))
            custom_cid = str(prefs.get('onedrive_client_id', ''))
            client_id = resolve_client_id(acct_type, use_custom, custom_cid)
            adapter = OneDriveClient(
                client_id,
                prefs.get('onedrive_token', {}),
                on_token_updated=self._persist_onedrive_token,
                account_type=acct_type,
                tenant_id=tenant_id,
                access_mode=access_mode,
            )
            return adapter, path.strip('/') or 'Apps/books'
        if backend == 'webdav':
            adapter = WebDAVClient(
                prefs.get('webdav_url', 'https://dav.jianguoyun.com/dav/'),
                prefs.get('webdav_username', ''),
                prefs.get('webdav_password', ''),
            )
            return adapter, path.strip('/') or 'Apps/books'
        if backend == 's3':
            adapter = S3Client(
                prefs.get('s3_endpoint', ''),
                prefs.get('s3_bucket', ''),
                prefs.get('s3_access_key', ''),
                prefs.get('s3_secret_key', ''),
                prefs.get('s3_region', 'auto'),
            )
            return adapter, path.strip('/') or 'Apps/books'
        adapter = LocalStorageAdapter(path)
        return adapter, ''

    def build_engine(self, scheme=None, cancel_event=None, progress_cb=None) -> SyncEngine:
        # Adapters read the feature switches at construction time, so apply them
        # from this library's profile before building anything.
        self._apply_feature_switches()
        if scheme is None:
            scheme = self._default_scheme()
        if scheme is None:
            raise RuntimeError('当前书库未配置存储方案。')
        adapter, remote_root = self.build_adapter_and_root(scheme)
        store = self._ensure_state_store()
        scope = get_scheme_scope(scheme)
        # One-time automatic migration of v0.6.0 sync_state into the first
        # scheme only (the legacy scalar target maps to that scheme).
        schemes = self.library_schemes()
        first_scope = get_scheme_scope(schemes[0]) if schemes else scope
        legacy = dict(prefs.get('sync_state') or {})
        if legacy and scope == first_scope:
            store.migrate_legacy_state(scope, legacy)
        return SyncEngine(
            adapter=adapter,
            state_store=store,
            scope=scope,
            remote_root=remote_root,
            direction=get_sync_direction(self._current_library_id()),
            delete_policy=str(self._get_val('delete_policy', DEL_TRASH)),
            conflict_policy=str(self._get_val('conflict_policy', CONFLICT_MANUAL)),
            trash_days=int(self._get_val('trash_days', 30)),
            delete_protect_count=int(self._get_val('delete_protect_count', 20)),
            delete_protect_ratio=float(self._get_val('delete_protect_ratio', 0.30)),
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            auto_import_remote=bool(self._get_val('auto_import_remote', True)),
        )

    def _apply_feature_switches(self):
        """Push the per-library performance switches into storage_base.

        Every switch defaults to on; turning one off is the supported escape
        hatch when a server dislikes the faster code path (see config.py).
        """
        from calibre_plugins.cloud_format_sync.storage_base import set_features
        set_features({
            'webdav_depth_infinity': bool(self._get_val('webdav_depth_infinity', True)),
            'onedrive_delta_listing': bool(self._get_val('onedrive_delta_listing', True)),
            'trust_local_mtime': bool(self._get_val('trust_local_mtime', True)),
            'keep_alive': bool(self._get_val('keep_alive', True)),
        })

    def _execute_sync_worker(self, book_ids=None, force_full_scan=False, cancel_event=None, progress_cb=None) -> SyncSummary:
        formats = {str(x).upper() for x in self._get_val('selected_formats', [])}
        if not formats:
            raise RuntimeError('请至少选择一种同步格式。')
        schemes = self.active_schemes()
        if not schemes:
            raise RuntimeError('当前书库未启用同步或没有启用的存储方案。')
        db = self.gui.current_db.new_api
        n = len(schemes)
        results = []
        for i, scheme in enumerate(schemes):
            if cancel_event is not None and cancel_event.is_set():
                break
            scheme_name = str(scheme.get('name') or BACKEND_LABELS.get(scheme.get('backend'), '方案'))

            def scheme_progress(msg, cur, tot, _i=i, _name=scheme_name):
                if progress_cb is None:
                    return
                if n == 1:
                    progress_cb(msg, cur, tot)
                    return
                # Give every scheme an equal slice of one overall 0..1000 bar.
                if tot > 0:
                    frac = max(0.0, min(1.0, float(cur) / float(tot)))
                else:
                    frac = 0.02
                overall = ((_i + frac) / float(n)) * 1000.0
                if _i == n - 1 and tot > 0 and cur >= tot:
                    overall = 999.0
                progress_cb('[%s] %s' % (_name, msg), int(overall), 1000)

            try:
                engine = self.build_engine(scheme, cancel_event=cancel_event, progress_cb=scheme_progress)
                s = engine.run(
                    db=db,
                    selected_formats=formats,
                    book_rules=dict(self._get_val('book_rules', {})),
                    relative_path_fn=self._relative_path,
                    book_ids=book_ids,
                    force_full_scan=force_full_scan,
                    target_type=str(scheme.get('backend') or 'local'),
                )
            except Exception as exc:
                # One broken scheme must not stop the other enabled schemes
                # of this library. Record it as a failed per-scheme summary.
                traceback.print_exc()
                s = SyncSummary(
                    run_id='error', target_type=str(scheme.get('backend') or 'local'),
                    target_scope=get_scheme_scope(scheme),
                    direction=get_sync_direction(self._current_library_id()),
                    failed=1, errors=[str(exc)], finished_at=time.time(),
                )
            results.append((scheme_name, s))
            if s.cancelled:
                break
        if not results:
            # Cancelled before the first scheme started.
            agg = SyncSummary(
                run_id='cancelled', target_type='multi',
                target_scope='+'.join(get_scheme_scope(x) for x in schemes),
                direction=get_sync_direction(self._current_library_id()),
                delete_policy=str(self._get_val('delete_policy', DEL_TRASH)),
                conflict_policy=str(self._get_val('conflict_policy', CONFLICT_MANUAL)),
                cancelled=True,
            )
            return agg
        if len(results) == 1:
            return results[0][1]
        agg = SyncSummary(
            run_id='+'.join(s.run_id for _n, s in results),
            target_type='multi',
            target_scope='+'.join(s.target_scope for _n, s in results),
            direction=results[0][1].direction,
            delete_policy=results[0][1].delete_policy,
            conflict_policy=results[0][1].conflict_policy,
            used_delta=any(s.used_delta for _n, s in results),
            started_at=min(s.started_at for _n, s in results),
            finished_at=max(s.finished_at for _n, s in results),
        )
        numeric = ('uploaded', 'downloaded', 'imported', 'archived_remote', 'removed_local',
                   'conflict_copies', 'conflicts_queued', 'skipped', 'failed',
                   'protected_deletes', 'purged_trash')
        for name, s in results:
            for field in numeric:
                setattr(agg, field, getattr(agg, field) + int(getattr(s, field, 0) or 0))
            agg.imported_ids.extend(list(getattr(s, 'imported_ids', []) or []))
            for err in s.errors:
                agg.errors.append('[%s] %s' % (name, err))
            for warn in s.warnings:
                agg.warnings.append('[%s] %s' % (name, warn))
            agg.cancelled = agg.cancelled or bool(s.cancelled)
            agg.delete_protection_triggered = agg.delete_protection_triggered or bool(s.delete_protection_triggered)
        return agg

    def _on_sync_progress(self, message: str, current: int, total: int):
        try:
            self._taskbar.attach(self.gui)
            if total > 0:
                self._taskbar.set_progress(current, total)
            else:
                self._taskbar.set_indeterminate()
        except Exception:
            pass
        if self._active_dialog is not None:
            self._active_dialog.on_progress(message, current, total)

    def _on_running_changed(self, running: bool):
        if running:
            # Invalidate any pending "clear after completion" timer from a
            # previous run, then show busy until the first real progress event.
            self._taskbar_epoch += 1
            try:
                self._taskbar.attach(self.gui)
                self._taskbar.set_indeterminate()
            except Exception:
                pass
        if self._active_dialog is not None:
            self._active_dialog.set_running_state(running)

    def _on_sync_finished(self, summary: SyncSummary, quiet: bool):
        self._refresh_library_after_sync(summary)
        text = summary.format_text(self._target_label())
        self.refresh_sync_status_column()
        # Finalize both the in-dialog progress bar and the Windows taskbar.
        # The scheduler emits `finished` before `running_changed(False)`, so
        # set_running_state(False) must not wipe this terminal state.
        if summary.cancelled:
            taskbar_state, dialog_text, dialog_value = 'paused', '同步已取消', 0
        elif summary.failed:
            taskbar_state = 'error'
            dialog_text = '同步完成，但 %d 项失败（详见日志）' % summary.failed
            dialog_value = 100
        else:
            taskbar_state, dialog_text, dialog_value = 'ok', '同步完成', 100
        self._finish_taskbar(taskbar_state)
        if self._active_dialog is not None:
            self._active_dialog.append_log(text)
            self._active_dialog.refresh_conflicts()
            self._active_dialog.refresh_history()
            self._active_dialog.finish_progress(dialog_text, dialog_value)
        if not quiet:
            QMessageBox.information(self.gui, 'Cloud Format Sync 0.9.7', text)
        self._status_message('Cloud Format Sync：' + dialog_text, 5000)

    def _finish_taskbar(self, state: str):
        """Show success/error/cancel briefly on the taskbar, then clear it."""
        self._taskbar_epoch += 1
        epoch = self._taskbar_epoch
        try:
            self._taskbar.attach(self.gui)
            if state == 'error':
                self._taskbar.set_error()
                delay = 5000
            elif state == 'paused':
                self._taskbar.set_paused()
                delay = 2500
            else:
                self._taskbar.set_progress(100, 100)
                delay = 1500

            def _clear_if_same_epoch():
                if epoch == self._taskbar_epoch:
                    try:
                        self._taskbar.clear()
                    except Exception:
                        pass

            QTimer.singleShot(delay, _clear_if_same_epoch)
        except Exception:
            pass

    def _refresh_library_after_sync(self, summary: SyncSummary):
        """Reload Calibre's library view after the worker changed book rows.

        Auto-import runs on the background sync thread and calls Calibre's DB
        API directly. That writes metadata.db and the cache, but the GUI model
        only learns about new rows through a model signal; without this refresh
        imported books stay invisible until the next library switch/restart.
        """
        imported = int(getattr(summary, 'imported', 0) or 0)
        if not (imported or getattr(summary, 'downloaded', 0)
                or getattr(summary, 'removed_local', 0)
                or getattr(summary, 'conflict_copies', 0)):
            return
        try:
            lv = getattr(self.gui, 'library_view', None)
            if lv is None:
                return
            model = lv.model()
            # Reload the DB cache and reset the table model from the GUI
            # thread. This covers both appended books and changed formats on
            # existing books.
            model.refresh()
            try:
                model.count_changed()
            except Exception:
                pass
            try:
                self.gui.refresh_cover_browser()
            except Exception:
                pass
        except Exception:
            traceback.print_exc()

    def _on_sync_failed(self, error_message: str, quiet: bool):
        self.refresh_sync_status_column()
        self._finish_taskbar('error')
        if self._active_dialog is not None:
            self._active_dialog.append_log('同步失败：' + error_message)
            self._active_dialog.refresh_history()
            self._active_dialog.finish_progress('同步失败', 0)
        if not quiet:
            QMessageBox.warning(self.gui, 'Cloud Format Sync 同步失败', error_message)
        self._status_message('Cloud Format Sync 同步失败：' + str(error_message)[:160], 10000)

    def start_background_sync(self, book_ids=None, quiet=False, force_full_scan=False) -> bool:
        return self.scheduler.start_sync(book_ids=book_ids, quiet=quiet, force_full_scan=force_full_scan)

    def show_dialog(self, tab_index=None):
        dlg = SyncDialog(self.gui, self)
        self._active_dialog = dlg
        if tab_index is not None:
            try:
                dlg.tabs.setCurrentIndex(int(tab_index))
            except Exception:
                pass
        try:
            dlg.exec()
        finally:
            self._active_dialog = None

    def show_settings(self):
        # Accounts are global and live in the dialog's "账号设置" tab now;
        # per-library schemes live in "本库同步方案".
        self.show_dialog(tab_index=1)


class SyncDialog(QDialog):
    def __init__(self, gui, plugin: CloudFormatSyncAction):
        QDialog.__init__(self, gui)
        self.gui = gui
        self.plugin = plugin
        self.setWindowTitle('Cloud Format Sync 0.9.7 · 云端同步引擎')
        self.resize(880, 760)
        self.setStyleSheet(DIALOG_QSS)

        self.oauth_timer = QTimer(self)
        self.oauth_timer.timeout.connect(self.poll_onedrive_authorization)
        self.device_code = None
        self.device_interval = 5
        self.device_deadline = 0
        self.device_user_code = ''
        self.device_verify_url = ''
        self.oauth_net_errors = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        banner = QFrame()
        banner.setObjectName('cfsHeaderBanner')
        banner_layout = QHBoxLayout(banner)
        banner_layout.setContentsMargins(8, 4, 8, 4)
        self.header_summary = QLabel('')
        self.header_summary.setStyleSheet('font-weight: 600; color: #1f4e8c;')
        self.header_col_badge = QLabel('')
        self.header_col_badge.setStyleSheet('color: #54657e; font-size: 12px;')
        banner_layout.addWidget(self.header_summary, 1)
        banner_layout.addWidget(self.header_col_badge)
        root.addWidget(banner)

        self.tabs = QTabWidget(self)
        root.addWidget(self.tabs, 1)

        self._build_sync_tab()
        self._build_accounts_tab()
        self._build_rules_tab()
        self._build_conflicts_tab()
        self._build_history_tab()

        # Bottom global controls
        bottom = QHBoxLayout()
        save_btn = QPushButton('保存设置')
        self.sync_selected_btn = QPushButton('同步选中书籍')
        self.sync_all_btn = QPushButton('同步整个书库')
        self.sync_all_btn.setObjectName('cfsPrimaryBtn')
        self.cancel_btn = QPushButton('取消同步')
        self.cancel_btn.setEnabled(False)
        close_btn = QPushButton('关闭')
        bottom.addWidget(save_btn)
        bottom.addStretch(1)
        bottom.addWidget(self.sync_selected_btn)
        bottom.addWidget(self.sync_all_btn)
        bottom.addWidget(self.cancel_btn)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

        save_btn.clicked.connect(self.save)
        self.sync_selected_btn.clicked.connect(self.sync_selected)
        self.sync_all_btn.clicked.connect(lambda: self.start_sync(None))
        self.cancel_btn.clicked.connect(self.plugin.scheduler.cancel)
        close_btn.clicked.connect(self.accept)

        self.update_target_hint()
        self.set_running_state(self.plugin.scheduler.is_running())
        self.refresh_conflicts()
        self.refresh_history()

    def _build_sync_tab(self):
        """Tab 0: schemes bound to the CURRENT Calibre library (auto-switches)."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self._schemes = [dict(s) for s in self.plugin.library_schemes()]
        self.lib_enabled_cb = QCheckBox('为此书库启用同步（%s）' % self.plugin._current_library_name())
        self.lib_enabled_cb.setChecked(bool(self.plugin._get_val('enabled', True)))
        self.lib_enabled_cb.setToolTip('书库总开关。下面的存储方案可以同时勾选多个，同步时逐个执行。')
        layout.addWidget(self.lib_enabled_cb)
        hint = QLabel('本页只显示当前打开的 Calibre 书库的方案，切换书库会自动切换。'
                      '账号、令牌与服务器地址在「账号设置」页全局共享，不按书库重复保存。')
        hint.setWordWrap(True)
        layout.addWidget(hint)

        schemes_group = QGroupBox('存储方案（一个书库可同时启用多个）')
        sl = QVBoxLayout(schemes_group)
        self.schemes_table = QTableWidget(0, 4)
        self.schemes_table.setHorizontalHeaderLabels(['启用', '方案名称', '后端', '路径 / 远程目录'])
        self.schemes_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.schemes_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.schemes_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.schemes_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.schemes_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.schemes_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.schemes_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.schemes_table.itemChanged.connect(self._on_scheme_item_changed)
        sl.addWidget(self.schemes_table)
        scheme_btns = QHBoxLayout()
        add_btn = QPushButton('添加方案…')
        edit_btn = QPushButton('编辑…')
        remove_btn = QPushButton('删除')
        add_btn.clicked.connect(self._add_scheme)
        edit_btn.clicked.connect(self._edit_scheme)
        remove_btn.clicked.connect(self._remove_scheme)
        scheme_btns.addWidget(add_btn)
        scheme_btns.addWidget(edit_btn)
        scheme_btns.addWidget(remove_btn)
        scheme_btns.addStretch(1)
        sl.addLayout(scheme_btns)
        self.scheme_hint = QLabel('')
        self.scheme_hint.setWordWrap(True)
        sl.addWidget(self.scheme_hint)
        layout.addWidget(schemes_group)

        policy_group = QGroupBox('同步策略（对当前书库的所有启用方案生效）')
        pg = QGridLayout(policy_group)
        self.direction_combo = QComboBox()
        self.direction_combo.addItem('双向同步（本地 ⇄ 云端）', DIR_BIDIRECTIONAL)
        self.direction_combo.addItem('仅从云端拉取（云端 → 本地）', DIR_PULL)
        self.direction_combo.addItem('仅向云端推送（本地 → 云端）', DIR_PUSH)
        self.direction_combo.setCurrentIndex(max(0, self.direction_combo.findData(get_sync_direction(self.plugin._current_library_id()))))
        self.direction_combo.currentIndexChanged.connect(self.update_target_hint)

        self.delete_policy_combo = QComboBox()
        self.delete_policy_combo.addItem('不传播删除（仅增量）', DEL_NONE)
        self.delete_policy_combo.addItem('安全同步删除（云端移入回收站）', DEL_TRASH)
        self.delete_policy_combo.addItem('同步两端删除（保留云端回收站）', DEL_PROPAGATE_ALL)
        self.delete_policy_combo.setCurrentIndex(
            max(0, self.delete_policy_combo.findData(str(self.plugin._get_val('delete_policy', DEL_TRASH))))
        )

        self.conflict_policy_combo = QComboBox()
        self.conflict_policy_combo.addItem('暂停并加入冲突队列（人工处理）', CONFLICT_MANUAL)
        self.conflict_policy_combo.addItem('保留双方版本（生成冲突副本）', CONFLICT_KEEP_BOTH)
        self.conflict_policy_combo.addItem('保留较新版本（按修改时间）', CONFLICT_KEEP_NEWER)
        self.conflict_policy_combo.addItem('保留较大版本（按文件大小）', CONFLICT_KEEP_LARGER)
        self.conflict_policy_combo.addItem('跳过不覆盖（记录冲突）', CONFLICT_SKIP)
        self.conflict_policy_combo.setCurrentIndex(
            max(0, self.conflict_policy_combo.findData(str(self.plugin._get_val('conflict_policy', CONFLICT_MANUAL))))
        )

        pg.addWidget(QLabel('同步方向'), 0, 0)
        pg.addWidget(self.direction_combo, 0, 1)
        pg.addWidget(QLabel('删除策略'), 1, 0)
        pg.addWidget(self.delete_policy_combo, 1, 1)
        pg.addWidget(QLabel('冲突策略'), 2, 0)
        pg.addWidget(self.conflict_policy_combo, 2, 1)
        layout.addWidget(policy_group)

        prog_group = QGroupBox('运行状态与日志（后台线程执行，不阻塞界面）')
        prog_layout = QVBoxLayout(prog_group)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_label = QLabel('就绪')
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(400)
        prog_layout.addWidget(self.progress_label)
        prog_layout.addWidget(self.progress_bar)
        prog_layout.addWidget(self.log_view, 1)
        layout.addWidget(prog_group, 1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(tab)
        self.tabs.addTab(scroll, '本库同步方案')
        self._render_schemes()

    # ---- per-library schemes table helpers ----
    def _collect_schemes_from_table(self):
        if not hasattr(self, 'schemes_table'):
            return self._schemes
        for row in range(min(self.schemes_table.rowCount(), len(self._schemes))):
            item = self.schemes_table.item(row, 0)
            if item is not None:
                self._schemes[row]['enabled'] = (item.checkState() == Qt.CheckState.Checked)
        return self._schemes

    def _on_scheme_item_changed(self, item):
        if item is not None and item.column() == 0:
            row = item.row()
            if 0 <= row < len(self._schemes):
                self._schemes[row]['enabled'] = (item.checkState() == Qt.CheckState.Checked)
            self._update_scheme_hint()
            self.update_target_hint()

    def _update_scheme_hint(self):
        if not hasattr(self, 'scheme_hint'):
            return
        active = [s for s in self._schemes if s.get('enabled', True)]
        if not self._schemes:
            self.scheme_hint.setText('当前书库还没有存储方案。点击「添加方案…」添加 OneDrive / WebDAV / 本地目录；可添加多个并同时勾选。')
        elif not active:
            self.scheme_hint.setText('当前书库有 %d 个方案，但没有勾选任何「启用」；同步不会执行。' % len(self._schemes))
        else:
            self.scheme_hint.setText('将同时同步 %d 个方案：%s' % (len(active), '；'.join(self.plugin._scheme_label(s) for s in active)))

    def _render_schemes(self):
        self.schemes_table.blockSignals(True)
        self.schemes_table.setRowCount(len(self._schemes))
        for row, s in enumerate(self._schemes):
            chk = QTableWidgetItem('')
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            chk.setCheckState(Qt.CheckState.Checked if s.get('enabled', True) else Qt.CheckState.Unchecked)
            self.schemes_table.setItem(row, 0, chk)
            for col, text in ((1, s.get('name', '')), (2, BACKEND_LABELS.get(s.get('backend'), s.get('backend', ''))), (3, s.get('path', '') or '（未设置）')):
                it = QTableWidgetItem(str(text))
                it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                self.schemes_table.setItem(row, col, it)
        self.schemes_table.blockSignals(False)
        self._update_scheme_hint()
        self.update_target_hint()

    def _selected_scheme_row(self):
        rows = self.schemes_table.selectionModel().selectedRows() if self.schemes_table.selectionModel() else []
        if rows:
            return rows[0].row()
        r = self.schemes_table.currentRow()
        return r if 0 <= r < len(self._schemes) else -1

    def _add_scheme(self):
        self._collect_schemes_from_table()
        dlg = SchemeConfigDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            scheme = dlg.result_scheme()
            scheme['id'] = 'scheme-' + uuid.uuid4().hex[:8]
            self._schemes.append(scheme)
            self._render_schemes()
            self.schemes_table.selectRow(len(self._schemes) - 1)

    def _edit_scheme(self):
        self._collect_schemes_from_table()
        row = self._selected_scheme_row()
        if row < 0:
            QMessageBox.information(self, '存储方案', '请先在表格中选择一个存储方案。')
            return
        dlg = SchemeConfigDialog(self, self._schemes[row])
        if dlg.exec() == QDialog.DialogCode.Accepted:
            scheme = dlg.result_scheme()
            scheme['id'] = self._schemes[row].get('id') or ('scheme-' + uuid.uuid4().hex[:8])
            self._schemes[row] = scheme
            self._render_schemes()
            self.schemes_table.selectRow(row)

    def _remove_scheme(self):
        self._collect_schemes_from_table()
        row = self._selected_scheme_row()
        if row < 0:
            QMessageBox.information(self, '存储方案', '请先在表格中选择要删除的存储方案。')
            return
        name = self._schemes[row].get('name') or '该方案'
        if QMessageBox.question(self, '删除存储方案', '删除「%s」？\n仅删除该方案配置，不会删除云端/本地已同步的文件；保存设置后生效。' % name) != QMessageBox.StandardButton.Yes:
            return
        del self._schemes[row]
        self._render_schemes()

    def _build_accounts_tab(self):
        """Tab 1: GLOBAL accounts (shared by every library's schemes)."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        note = QLabel('账号设置是全局的：所有书库的 OneDrive / WebDAV 方案共用这里的授权与服务器凭证。'
                      '每个书库只保存「用哪种后端 + 哪个目录」，请到「本库同步方案」页配置。')
        note.setWordWrap(True)
        layout.addWidget(note)

        self.webdav_group = QGroupBox('WebDAV 账号设置（全局）')
        webdav_layout = QVBoxLayout(self.webdav_group)
        self.webdav_url = QLineEdit(str(prefs['webdav_url'] or 'https://dav.jianguoyun.com/dav/'))
        self.webdav_user = QLineEdit(str(prefs['webdav_username']))
        self.webdav_pass = QLineEdit(str(prefs['webdav_password']))
        self.webdav_pass.setEchoMode(QLineEdit.EchoMode.Password)
        for label, widget in [
            ('服务器地址', self.webdav_url),
            ('用户名 / 邮箱', self.webdav_user),
            ('密码 / 应用密码', self.webdav_pass),
        ]:
            line = QHBoxLayout()
            line.addWidget(QLabel(label))
            line.addWidget(widget, 1)
            webdav_layout.addLayout(line)
        webdav_test = QPushButton('测试 WebDAV 连接（使用本库第一个 WebDAV 方案的目录）')
        webdav_test.clicked.connect(self.test_webdav)
        webdav_layout.addWidget(webdav_test)
        layout.addWidget(self.webdav_group)

        self.onedrive_group = QGroupBox('Microsoft OneDrive 账号设置（全局 OAuth 设备代码登录）')
        od_layout = QVBoxLayout(self.onedrive_group)
        self.od_account_type = QComboBox()
        self.od_account_type.addItem('个人 Microsoft 账号 (consumers)', ACCOUNT_PERSONAL)
        self.od_account_type.addItem('工作或学校账号 (organizations)', ACCOUNT_WORK_SCHOOL)
        self.od_account_type.addItem('指定租户 (Tenant ID)', ACCOUNT_TENANT)
        self.od_account_type.setCurrentIndex(
            max(0, self.od_account_type.findData(str(prefs.get('onedrive_account_type', ACCOUNT_PERSONAL))))
        )
        acct_line = QHBoxLayout()
        acct_line.addWidget(QLabel('账户类型'))
        acct_line.addWidget(self.od_account_type, 1)
        od_layout.addLayout(acct_line)

        self.od_tenant_row = QWidget()
        tenant_line = QHBoxLayout(self.od_tenant_row)
        tenant_line.setContentsMargins(0, 0, 0, 0)
        self.od_tenant_id = QLineEdit(str(prefs.get('onedrive_tenant_id', '')))
        self.od_tenant_id.setPlaceholderText('例如：contoso.onmicrosoft.com 或 Directory (tenant) ID')
        tenant_line.addWidget(QLabel('租户 ID'))
        tenant_line.addWidget(self.od_tenant_id, 1)
        od_layout.addWidget(self.od_tenant_row)

        self.od_access_mode = QComboBox()
        self.od_access_mode.addItem('应用专属目录 (推荐，仅个人账号)', ACCESS_APP_FOLDER)
        self.od_access_mode.addItem('完整网盘访问 (Full Access)', ACCESS_FULL)
        self.od_access_mode.setCurrentIndex(
            max(0, self.od_access_mode.findData(str(prefs.get('onedrive_access_mode', ACCESS_APP_FOLDER))))
        )
        mode_line = QHBoxLayout()
        mode_line.addWidget(QLabel('访问模式'))
        mode_line.addWidget(self.od_access_mode, 1)
        od_layout.addLayout(mode_line)

        self.od_use_custom_client_id = QCheckBox('使用自定义客户端 ID（工作/学校账号必填；个人账号不勾选则使用内置 ID）')
        self.od_use_custom_client_id.setChecked(bool(prefs.get('onedrive_use_custom_client_id', False)))
        od_layout.addWidget(self.od_use_custom_client_id)

        self.od_client_id = QLineEdit(str(prefs.get('onedrive_client_id', '')))
        self.od_client_id.setPlaceholderText('默认内置: ' + DEFAULT_ONEDRIVE_CLIENT_ID)
        cid_line = QHBoxLayout()
        cid_line.addWidget(QLabel('应用程序（客户端）ID'))
        cid_line.addWidget(self.od_client_id, 1)
        od_layout.addLayout(cid_line)

        od_buttons = QHBoxLayout()
        self.od_login_btn = QPushButton('连接账号')
        self.od_copy_url_btn = QPushButton('复制验证链接')
        self.od_copy_url_btn.setEnabled(False)
        self.od_copy_code_btn = QPushButton('复制设备码')
        self.od_copy_code_btn.setEnabled(False)
        self.od_open_url_btn = QPushButton('打开浏览器')
        self.od_open_url_btn.setEnabled(False)
        self.od_cancel_auth_btn = QPushButton('取消授权')
        self.od_cancel_auth_btn.setEnabled(False)
        od_buttons.addWidget(self.od_login_btn)
        od_buttons.addWidget(self.od_copy_url_btn)
        od_buttons.addWidget(self.od_copy_code_btn)
        od_buttons.addWidget(self.od_open_url_btn)
        od_buttons.addWidget(self.od_cancel_auth_btn)
        od_layout.addLayout(od_buttons)

        od_buttons2 = QHBoxLayout()
        self.od_test_btn = QPushButton('测试连接')
        self.od_disconnect_btn = QPushButton('断开账号')
        od_buttons2.addWidget(self.od_test_btn)
        od_buttons2.addWidget(self.od_disconnect_btn)
        od_buttons2.addStretch(1)
        od_layout.addLayout(od_buttons2)

        self.od_status = QLabel(self._onedrive_status_text())
        self.od_status.setWordWrap(True)
        od_layout.addWidget(self.od_status)
        layout.addWidget(self.onedrive_group)
        layout.addStretch(1)

        self.od_account_type.currentIndexChanged.connect(self._update_onedrive_controls)
        self.od_use_custom_client_id.toggled.connect(self._update_onedrive_controls)
        self.od_login_btn.clicked.connect(self.start_onedrive_authorization)
        self.od_copy_url_btn.clicked.connect(self.copy_verify_url)
        self.od_copy_code_btn.clicked.connect(self.copy_device_code)
        self.od_open_url_btn.clicked.connect(self.open_verify_url)
        self.od_cancel_auth_btn.clicked.connect(self.cancel_onedrive_authorization)
        self.od_test_btn.clicked.connect(self.test_onedrive)
        self.od_disconnect_btn.clicked.connect(self.disconnect_onedrive)
        self._update_onedrive_controls()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(tab)
        self.tabs.addTab(scroll, '账号设置')

    def _build_rules_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)

        db = self.gui.current_db.new_api
        available = set()
        for book_id in db.all_book_ids():
            available.update(str(x).upper() for x in db.formats(book_id))
        self.checks = {}
        group = QGroupBox('全局格式规则（自动发现当前书库格式）')
        grid = QGridLayout(group)
        selected = {str(x).upper() for x in self.plugin._get_val('selected_formats', [])}
        for i, fmt in enumerate(sorted(available)):
            cb = QCheckBox(fmt)
            cb.setChecked(fmt in selected)
            self.checks[fmt] = cb
            grid.addWidget(cb, i // 6, i % 6)
        if not available:
            grid.addWidget(QLabel('当前书库尚无可同步格式。'), 0, 0)
        layout.addWidget(group)

        fmt_btns = QHBoxLayout()
        all_btn = QPushButton('全选')
        none_btn = QPushButton('清空')
        rules_btn = QPushButton('设置选中书籍规则…')
        all_btn.clicked.connect(lambda: [cb.setChecked(True) for cb in self.checks.values()])
        none_btn.clicked.connect(lambda: [cb.setChecked(False) for cb in self.checks.values()])
        rules_btn.clicked.connect(self.edit_selected_rules)
        fmt_btns.addWidget(all_btn)
        fmt_btns.addWidget(none_btn)
        fmt_btns.addStretch(1)
        fmt_btns.addWidget(rules_btn)
        layout.addLayout(fmt_btns)

        opts_group = QGroupBox('目录、调度与删除保护')
        og = QGridLayout(opts_group)
        self.auto = QCheckBox('新增书籍、添加格式或编辑格式后自动同步（防抖后台执行）')
        self.auto.setChecked(bool(self.plugin._get_val('auto_sync', True)))
        self.auto_import_remote = QCheckBox('自动导入云端新书籍（支持任意文件名，不限 [Calibre-ID]）')
        self.auto_import_remote.setChecked(bool(self.plugin._get_val('auto_import_remote', True)))
        self.format_folders = QCheckBox('按格式建立子目录（EPUB/、PDF/）')
        self.format_folders.setChecked(bool(self.plugin._get_val('format_folders', True)))
        self.author_folders = QCheckBox('按作者建立子目录')
        self.author_folders.setChecked(bool(self.plugin._get_val('author_folders', True)))

        self.trash_days = QSpinBox()
        self.trash_days.setRange(1, 365)
        self.trash_days.setValue(int(self.plugin._get_val('trash_days', 30)))

        self.scan_interval = QSpinBox()
        self.scan_interval.setRange(0, 1440)
        self.scan_interval.setValue(int(self.plugin._get_val('scan_interval_minutes', 0)))
        self.scan_interval.setSpecialValueText('关闭定时扫描')

        self.protect_count = QSpinBox()
        self.protect_count.setRange(1, 10000)
        self.protect_count.setValue(int(self.plugin._get_val('delete_protect_count', 20)))

        self.protect_ratio = QSpinBox()
        self.protect_ratio.setRange(5, 100)
        self.protect_ratio.setValue(int(round(float(self.plugin._get_val('delete_protect_ratio', 0.30)) * 100)))
        self.protect_ratio.setSuffix('%')

        og.addWidget(self.auto, 0, 0, 1, 2)
        og.addWidget(self.auto_import_remote, 1, 0, 1, 2)
        og.addWidget(self.format_folders, 2, 0, 1, 2)
        og.addWidget(self.author_folders, 3, 0, 1, 2)
        og.addWidget(QLabel('云端回收站保留天数'), 4, 0)
        og.addWidget(self.trash_days, 4, 1)
        og.addWidget(QLabel('定时后台扫描间隔（分钟）'), 5, 0)
        og.addWidget(self.scan_interval, 5, 1)
        og.addWidget(QLabel('删除保护数量阈值'), 6, 0)
        og.addWidget(self.protect_count, 6, 1)
        og.addWidget(QLabel('删除保护比例阈值'), 7, 0)
        og.addWidget(self.protect_ratio, 7, 1)
        layout.addWidget(opts_group)

        col_group = QGroupBox('书库列表「同步状态」列与右键菜单')
        col_layout = QHBoxLayout(col_group)
        self.col_status_label = QLabel('')
        self.col_status_label.setWordWrap(True)
        self.col_setup_btn = QPushButton('创建 / 刷新同步状态列')
        self.col_setup_btn.clicked.connect(self._setup_sync_status_column)
        col_layout.addWidget(self.col_status_label, 1)
        col_layout.addWidget(self.col_setup_btn)
        layout.addWidget(col_group)
        self._update_col_status_label()
        layout.addStretch(1)

        r_scroll = QScrollArea()
        r_scroll.setWidgetResizable(True)
        r_scroll.setFrameShape(QFrame.Shape.NoFrame)
        r_scroll.setWidget(tab)
        self.tabs.addTab(r_scroll, '格式与规则')

    def _build_conflicts_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.addWidget(QLabel('待人工处理的冲突队列（二进制电子书不会进行文本合并）：'))
        self.conflict_table = QTableWidget(0, 6)
        self.conflict_table.setHorizontalHeaderLabels(['相对路径', '原因', '本地大小/时间', '云端大小/时间', '检测时间', '存储方案'])
        self.conflict_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.conflict_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.conflict_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.conflict_table, 1)

        btns = QHBoxLayout()
        ref_btn = QPushButton('刷新')
        keep_local = QPushButton('保留本地并上传')
        keep_remote = QPushButton('保留云端并导入')
        keep_both = QPushButton('保留双方副本')
        ignore_btn = QPushButton('忽略此冲突')
        btns.addWidget(ref_btn)
        btns.addStretch(1)
        btns.addWidget(keep_local)
        btns.addWidget(keep_remote)
        btns.addWidget(keep_both)
        btns.addWidget(ignore_btn)
        layout.addLayout(btns)

        ref_btn.clicked.connect(self.refresh_conflicts)
        keep_local.clicked.connect(lambda: self._resolve_selected_conflict('keep_local'))
        keep_remote.clicked.connect(lambda: self._resolve_selected_conflict('keep_remote'))
        keep_both.clicked.connect(lambda: self._resolve_selected_conflict('keep_both'))
        ignore_btn.clicked.connect(lambda: self._resolve_selected_conflict('ignore'))

        self.tabs.addTab(tab, '冲突队列')

    def _build_history_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)

        layout.addWidget(QLabel('最近同步历史：'))
        self.history_table = QTableWidget(0, 6)
        self.history_table.setHorizontalHeaderLabels(['开始时间', '后端/方向', '上传/下载', '回收站/删除', '冲突/失败', '状态'])
        self.history_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.history_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.history_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.history_table, 1)

        layout.addWidget(QLabel('未完成 / 可重试操作队列：'))
        self.ops_table = QTableWidget(0, 5)
        self.ops_table.setHorizontalHeaderLabels(['相对路径', '动作', '状态', '重试次数', '最近错误'])
        self.ops_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.ops_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.ops_table, 1)

        btns = QHBoxLayout()
        ref_btn = QPushButton('刷新')
        force_full_btn = QPushButton('强制全量重扫')
        clear_ops_btn = QPushButton('清空待重试记录')
        btns.addWidget(ref_btn)
        btns.addStretch(1)
        btns.addWidget(force_full_btn)
        btns.addWidget(clear_ops_btn)
        layout.addLayout(btns)

        ref_btn.clicked.connect(self.refresh_history)
        force_full_btn.clicked.connect(lambda: self.start_sync(None, force_full_scan=True))
        clear_ops_btn.clicked.connect(self._clear_incomplete_ops)

        self.tabs.addTab(tab, '历史与队列')

    def _update_col_status_label(self):
        has_col = self.plugin.has_sync_status_column()
        col_key = self.plugin.sync_status_col_key()
        if has_col:
            self.col_status_label.setText('已启用自定义列「同步状态」（%s）。右键书籍菜单可直接选择「立即同步本书」。' % col_key)
            self.header_col_badge.setText('状态列：已启用')
        else:
            self.col_status_label.setText('尚未创建「同步状态」列（%s）。点击右侧按钮一键创建；右键书籍菜单已内置「立即同步本书」。' % col_key)
            self.header_col_badge.setText('状态列：未创建')

    def _setup_sync_status_column(self):
        created, msg = self.plugin.ensure_sync_status_column()
        self._update_col_status_label()
        QMessageBox.information(self, '同步状态列', msg)

    def update_target_hint(self):
        try:
            active = [s for s in getattr(self, '_schemes', []) if s.get('enabled', True)]
            if active:
                scheme_text = ' + '.join(
                    str(s.get('name') or BACKEND_LABELS.get(s.get('backend'), '')) for s in active)
            else:
                scheme_text = '未启用存储方案'
            dir_names = {DIR_BIDIRECTIONAL: '双向同步', DIR_PULL: '仅拉取', DIR_PUSH: '仅推送'}
            direction = self.direction_combo.currentData() if hasattr(self, 'direction_combo') else get_sync_direction(self.plugin._current_library_id())
            self.header_summary.setText(
                '书库：%s  ·  方案：%s  ·  方向：%s'
                % (self.plugin._current_library_name(), scheme_text,
                   dir_names.get(direction, '双向同步')))
        except Exception:
            pass

    def set_running_state(self, running: bool):
        self.sync_all_btn.setEnabled(not running)
        self.sync_selected_btn.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        if running:
            self.progress_bar.setRange(0, 0)
            self.progress_label.setText('正在准备同步…')
        elif self.progress_bar.maximum() == 0:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.progress_label.setText('就绪')

    def on_progress(self, message: str, current: int, total: int):
        self.progress_label.setText(message)
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(current, total))
        else:
            self.progress_bar.setRange(0, 0)

    def finish_progress(self, text: str, value: int = 100):
        """Terminal state for the progress bar (called on the GUI thread)."""
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(max(0, min(100, int(value))))
        self.progress_label.setText(text)

    def append_log(self, text: str):
        stamp = datetime.datetime.now().strftime('%H:%M:%S')
        self.log_view.appendPlainText('[%s] %s\n' % (stamp, text))

    # --- OneDrive OAuth ---
    def _update_onedrive_controls(self):
        acct_type = str(self.od_account_type.currentData() or ACCOUNT_PERSONAL)
        is_personal = (acct_type == ACCOUNT_PERSONAL)
        self.od_tenant_row.setVisible(acct_type == ACCOUNT_TENANT)
        if not is_personal:
            self.od_access_mode.setCurrentIndex(max(0, self.od_access_mode.findData(ACCESS_FULL)))
            self.od_access_mode.setEnabled(False)
            self.od_use_custom_client_id.setChecked(True)
            self.od_use_custom_client_id.setEnabled(False)
            self.od_client_id.setEnabled(True)
            self.od_client_id.setPlaceholderText('工作/学校账号必填：您的 Microsoft Entra 应用 ID')
        else:
            self.od_access_mode.setEnabled(True)
            self.od_use_custom_client_id.setEnabled(True)
            use_custom = self.od_use_custom_client_id.isChecked()
            self.od_client_id.setEnabled(use_custom)
            self.od_client_id.setPlaceholderText(
                '请输入您的 Entra 公共客户端应用 ID' if use_custom else '使用内置 ID: ' + DEFAULT_ONEDRIVE_CLIENT_ID
            )

    def _current_od_identity(self):
        acct_type = str(self.od_account_type.currentData() or ACCOUNT_PERSONAL)
        tenant_id = self.od_tenant_id.text().strip() if acct_type == ACCOUNT_TENANT else ''
        access_mode = ACCESS_FULL if acct_type != ACCOUNT_PERSONAL else str(self.od_access_mode.currentData() or ACCESS_APP_FOLDER)
        use_custom = True if acct_type != ACCOUNT_PERSONAL else self.od_use_custom_client_id.isChecked()
        custom_cid = self.od_client_id.text().strip()
        return acct_type, tenant_id, access_mode, use_custom, custom_cid

    def _onedrive_status_text(self):
        token = prefs.get('onedrive_token', {}) or {}
        user = token.get('username') or token.get('user_email') or ''
        if token.get('refresh_token'):
            mode = '应用目录' if prefs.get('onedrive_access_mode', ACCESS_APP_FOLDER) == ACCESS_APP_FOLDER else '完整网盘'
            return '账号已授权（%s）%s' % (mode, ('：' + user) if user else '')
        return '尚未连接 OneDrive 账号'

    def start_onedrive_authorization(self):
        try:
            self.save_silently()
            acct_type, tenant_id, access_mode, use_custom, custom_cid = self._current_od_identity()
            client_id = resolve_client_id(acct_type, use_custom, custom_cid)
            data = OneDriveClient.begin_device_login(
                client_id,
                account_type=acct_type,
                tenant_id=tenant_id,
                access_mode=access_mode,
            )
            self.device_code = data['device_code']
            self.device_user_code = data.get('user_code', '')
            self.device_verify_url = data.get('verification_uri', 'https://microsoft.com/devicelogin')
            self.device_interval = max(5, int(data.get('interval', 5)))
            self.device_deadline = datetime.datetime.now().timestamp() + int(data.get('expires_in', 900))
            self.oauth_net_errors = 0
            self.od_status.setText('请在浏览器打开 %s 并输入代码：%s' % (self.device_verify_url, self.device_user_code))
            self.od_cancel_auth_btn.setEnabled(True)
            self.od_copy_url_btn.setEnabled(bool(self.device_verify_url))
            self.od_copy_code_btn.setEnabled(bool(self.device_user_code))
            self.od_open_url_btn.setEnabled(bool(self.device_verify_url))
            QDesktopServices.openUrl(QUrl(self.device_verify_url))
            self.oauth_timer.start(self.device_interval * 1000)
        except Exception as e:
            QMessageBox.warning(self, 'OneDrive 授权失败', str(e))

    def copy_verify_url(self):
        if self.device_verify_url:
            QApplication.clipboard().setText(self.device_verify_url)

    def copy_device_code(self):
        if self.device_user_code:
            QApplication.clipboard().setText(self.device_user_code)

    def open_verify_url(self):
        if self.device_verify_url:
            QDesktopServices.openUrl(QUrl(self.device_verify_url))

    def cancel_onedrive_authorization(self):
        self.oauth_timer.stop()
        self.device_code = None
        self.device_user_code = ''
        self.device_verify_url = ''
        self.od_cancel_auth_btn.setEnabled(False)
        self.od_copy_url_btn.setEnabled(False)
        self.od_copy_code_btn.setEnabled(False)
        self.od_open_url_btn.setEnabled(False)
        self.od_status.setText('已取消授权流程。')

    def poll_onedrive_authorization(self):
        if not self.device_code:
            self.oauth_timer.stop()
            return
        if datetime.datetime.now().timestamp() >= self.device_deadline:
            self.cancel_onedrive_authorization()
            self.od_status.setText('设备代码已过期，请重新连接。')
            return
        acct_type, tenant_id, access_mode, use_custom, custom_cid = self._current_od_identity()
        try:
            client_id = resolve_client_id(acct_type, use_custom, custom_cid)
        except Exception as e:
            self.cancel_onedrive_authorization()
            self.od_status.setText('授权失败：' + str(e))
            return
        status, data = OneDriveClient.poll_device_login(
            client_id,
            self.device_code,
            account_type=acct_type,
            tenant_id=tenant_id,
        )
        if status == 'success':
            self.oauth_timer.stop()
            self.device_code = None
            self.device_verify_url = ''
            self.od_cancel_auth_btn.setEnabled(False)
            self.od_copy_url_btn.setEnabled(False)
            self.od_copy_code_btn.setEnabled(False)
            self.od_open_url_btn.setEnabled(False)
            try:
                profile = OneDriveClient(
                    client_id,
                    data,
                    account_type=acct_type,
                    tenant_id=tenant_id,
                    access_mode=access_mode,
                ).get_profile()
                data['username'] = profile.get('mail') or profile.get('userPrincipalName') or profile.get('displayName', '')
            except Exception:
                pass
            prefs['onedrive_token'] = data
            prefs.commit()
            self.od_status.setText(self._onedrive_status_text())
            QMessageBox.information(self, 'OneDrive', '账号授权成功。')
        elif status == 'slow_down':
            self.device_interval += 5
            self.oauth_timer.start(self.device_interval * 1000)
        elif status == 'network_error':
            self.oauth_net_errors += 1
            if self.oauth_net_errors >= 5:
                self.cancel_onedrive_authorization()
                self.od_status.setText('网络连续失败，已停止轮询：' + str(data))
        elif status in ('declined', 'expired', 'error'):
            self.cancel_onedrive_authorization()
            self.od_status.setText('授权失败：' + str(data))
            QMessageBox.warning(self, 'OneDrive 授权失败', str(data))

    def test_onedrive(self):
        try:
            self.save_silently()
            acct_type, tenant_id, access_mode, use_custom, custom_cid = self._current_od_identity()
            client_id = resolve_client_id(acct_type, use_custom, custom_cid)
            client = OneDriveClient(
                client_id,
                prefs.get('onedrive_token', {}),
                on_token_updated=self.plugin._persist_onedrive_token,
                account_type=acct_type,
                tenant_id=tenant_id,
                access_mode=access_mode,
            )
            client.test('')
            self.od_status.setText(self._onedrive_status_text())
            QMessageBox.information(self, 'OneDrive', '账号连接成功，OneDrive 目标根目录可访问。')
        except Exception as e:
            QMessageBox.warning(self, 'OneDrive 测试失败', str(e))

    def disconnect_onedrive(self):
        self.cancel_onedrive_authorization()
        prefs['onedrive_token'] = {}
        prefs.commit()
        self.od_status.setText('尚未连接 OneDrive 账号')
        QMessageBox.information(self, 'OneDrive', '本地保存的 OneDrive 授权令牌已清除。')

    def test_webdav(self):
        try:
            path = ''
            for s in self._collect_schemes_from_table():
                if str(s.get('backend')) == 'webdav' and s.get('enabled', True):
                    path = str(s.get('path') or '').strip().strip('/')
                    break
            client = WebDAVClient(self.webdav_url.text(), self.webdav_user.text(), self.webdav_pass.text())
            status = client.test('')
            target_status = status
            if path:
                client.ensure_directory(path)
                target_status = client.test(path)
            QMessageBox.information(
                self,
                'WebDAV 连接测试',
                '连接成功。\n服务器根目录：HTTP %s\n同步目录：HTTP %s\n远程目录：%s'
                % (status, target_status, path or '（未添加已启用的 WebDAV 方案，仅测试根目录）'),
            )
        except Exception as e:
            QMessageBox.warning(self, 'WebDAV 连接测试失败', str(e))

    def choose_folder(self):
        return QFileDialog.getExistingDirectory(self, '选择云盘同步目录', '')

    def refresh_conflicts(self):
        store = self.plugin._ensure_state_store()
        rows = []
        for scope in self.plugin.library_scopes():
            for c in store.list_conflicts(scope, status='open'):
                c = dict(c)
                c.setdefault('scope', scope)
                rows.append(c)
        rows.sort(key=lambda c: c.get('detected_at') or 0, reverse=True)
        self._conflicts_cache = rows
        self.conflict_table.setRowCount(len(rows))
        for row, c in enumerate(rows):
            self.conflict_table.setItem(row, 0, QTableWidgetItem(str(c.get('rel_path', ''))))
            self.conflict_table.setItem(row, 1, QTableWidgetItem(str(c.get('reason', ''))))
            self.conflict_table.setItem(row, 2, QTableWidgetItem('%s / %s' % (_fmt_size(c.get('local_size')), _fmt_time(c.get('local_mtime')))))
            self.conflict_table.setItem(row, 3, QTableWidgetItem('%s / %s' % (_fmt_size(c.get('remote_size')), _fmt_time(c.get('remote_mtime')))))
            self.conflict_table.setItem(row, 4, QTableWidgetItem(_fmt_time(c.get('detected_at'))))
            self.conflict_table.setItem(row, 5, QTableWidgetItem(str(c.get('scope', ''))))
        self.tabs.setTabText(3, '冲突队列 (%d)' % len(rows))

    def _resolve_selected_conflict(self, action: str):
        row = self.conflict_table.currentRow()
        if row < 0 or row >= len(getattr(self, '_conflicts_cache', [])):
            QMessageBox.information(self, '冲突队列', '请先选择一条冲突记录。')
            return
        conflict = self._conflicts_cache[row]
        try:
            self.save_silently()
            scheme = self.plugin.scheme_for_scope(str(conflict.get('scope') or self.plugin.current_scope()))
            engine = self.plugin.build_engine(scheme)
            msg = engine.resolve_conflict_item(self.gui.current_db.new_api, conflict, action)
            self.append_log(msg)
            self.refresh_conflicts()
            self.plugin.refresh_sync_status_column()
            QMessageBox.information(self, '冲突队列', msg)
        except Exception as e:
            QMessageBox.warning(self, '冲突处理失败', str(e))

    def refresh_history(self):
        store = self.plugin._ensure_state_store()
        scopes = self.plugin.library_scopes()
        hist = []
        for scope in scopes:
            hist.extend(store.list_history(scope, limit=30))
        hist.sort(key=lambda h: h.get('started_at') or 0, reverse=True)
        hist = hist[:30]
        self.history_table.setRowCount(len(hist))
        for row, h in enumerate(hist):
            status = '已取消' if h.get('cancelled') else ('有失败' if h.get('failed') else '成功')
            if h.get('used_delta'):
                status += ' (Delta)'
            self.history_table.setItem(row, 0, QTableWidgetItem(_fmt_time(h.get('started_at'))))
            self.history_table.setItem(row, 1, QTableWidgetItem('%s / %s' % (h.get('target_type', ''), h.get('direction', ''))))
            self.history_table.setItem(row, 2, QTableWidgetItem('%d / %d' % (h.get('uploaded', 0), h.get('downloaded', 0))))
            self.history_table.setItem(row, 3, QTableWidgetItem('%d / %d' % (h.get('archived_remote', 0), h.get('removed_local', 0))))
            self.history_table.setItem(row, 4, QTableWidgetItem('%d / %d' % (h.get('conflicts_queued', 0) + h.get('conflict_copies', 0), h.get('failed', 0))))
            self.history_table.setItem(row, 5, QTableWidgetItem(status))

        ops = []
        for scope in scopes:
            ops.extend(store.list_incomplete_ops(scope, limit=100))
        ops.sort(key=lambda o: o.get('updated_at') or 0, reverse=True)
        ops = ops[:100]
        self.ops_table.setRowCount(len(ops))
        for row, op in enumerate(ops):
            self.ops_table.setItem(row, 0, QTableWidgetItem(str(op.get('rel_path', ''))))
            self.ops_table.setItem(row, 1, QTableWidgetItem(str(op.get('decision', ''))))
            self.ops_table.setItem(row, 2, QTableWidgetItem(str(op.get('status', ''))))
            self.ops_table.setItem(row, 3, QTableWidgetItem(str(op.get('retries', 0))))
            self.ops_table.setItem(row, 4, QTableWidgetItem(str(op.get('last_error') or '')))

    def _clear_incomplete_ops(self):
        store = self.plugin._ensure_state_store()
        for scope in self.plugin.library_scopes():
            store.clear_incomplete_ops(scope)
        self.refresh_history()

    def edit_selected_rules(self):
        ids = list(self.gui.library_view.get_selected_ids())
        if not ids:
            QMessageBox.information(self, 'Cloud Format Sync', '请先在书库中选择书籍。')
            return
        available = sorted({str(fmt).upper() for bid in ids for fmt in self.gui.current_db.new_api.formats(bid)})
        dialog = BookRulesDialog(self, ids, available)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            rules = dict(self.plugin._get_val('book_rules', {}))
            for book_id in ids:
                mode = dialog.mode.currentData()
                if mode == 'inherit':
                    rules.pop(str(book_id), None)
                elif mode == 'exclude':
                    rules[str(book_id)] = {'mode': 'exclude', 'formats': []}
                else:
                    rules[str(book_id)] = {
                        'mode': 'include',
                        'formats': [f for f, cb in dialog.checks.items() if cb.isChecked()],
                    }
            self.plugin._save_profile({'book_rules': rules})
            QMessageBox.information(self, 'Cloud Format Sync', '已为 %d 本书保存独立规则。' % len(ids))

    def sync_selected(self):
        ids = list(self.gui.library_view.get_selected_ids())
        if not ids:
            QMessageBox.information(self, 'Cloud Format Sync', '请先在书库中选择书籍。')
            return
        self.start_sync(ids)

    def start_sync(self, ids, force_full_scan: bool = False):
        self.save_silently()
        started = self.plugin.start_background_sync(ids, quiet=False, force_full_scan=force_full_scan)
        if not started:
            QMessageBox.information(self, 'Cloud Format Sync', '已有同步任务正在运行，完成后将自动执行一次补充同步。')

    def save(self):
        self.save_silently()
        QMessageBox.information(self, 'Cloud Format Sync', '设置已保存。')

    def save_silently(self):
        # Global shared credentials (WebDAV / OneDrive OAuth)
        old_acct = str(prefs.get('onedrive_account_type', ACCOUNT_PERSONAL))
        old_tenant = str(prefs.get('onedrive_tenant_id', ''))
        old_mode = str(prefs.get('onedrive_access_mode', ACCESS_APP_FOLDER))
        old_use_custom = bool(prefs.get('onedrive_use_custom_client_id', False))
        old_cid = str(prefs.get('onedrive_client_id', ''))

        acct_type, tenant_id, access_mode, use_custom, custom_cid = self._current_od_identity()
        identity_changed = (
            old_acct != acct_type
            or old_tenant != tenant_id
            or old_mode != access_mode
            or old_use_custom != use_custom
            or (use_custom and old_cid != custom_cid)
        )
        prefs['onedrive_account_type'] = acct_type
        prefs['onedrive_tenant_id'] = tenant_id
        prefs['onedrive_access_mode'] = access_mode
        prefs['onedrive_use_custom_client_id'] = use_custom
        prefs['onedrive_client_id'] = custom_cid
        if identity_changed and (prefs.get('onedrive_token') or {}):
            prefs['onedrive_token'] = {}
            self.od_status.setText('OneDrive 账户配置已变更，旧令牌已清除，请重新连接账号。')
        prefs['webdav_url'] = self.webdav_url.text().strip()
        prefs['webdav_username'] = self.webdav_user.text().strip()
        prefs['webdav_password'] = self.webdav_pass.text()

        # Per-library profile settings
        self.plugin._save_profile({
            'enabled': self.lib_enabled_cb.isChecked(),
            'sync_direction': self.direction_combo.currentData(),
            'sync_mode': self.direction_combo.currentData(),
            'delete_policy': self.delete_policy_combo.currentData(),
            'conflict_policy': self.conflict_policy_combo.currentData(),
            'selected_formats': [fmt for fmt, cb in self.checks.items() if cb.isChecked()],
            'auto_sync': self.auto.isChecked(),
            'auto_import_remote': self.auto_import_remote.isChecked(),
            'format_folders': self.format_folders.isChecked(),
            'author_folders': self.author_folders.isChecked(),
            'trash_days': self.trash_days.value(),
            'scan_interval_minutes': self.scan_interval.value(),
            'delete_protect_count': self.protect_count.value(),
            'delete_protect_ratio': self.protect_ratio.value() / 100.0,
        })
        # Per-library storage bindings (multiple schemes allowed per library).
        self.plugin.save_current_schemes(self._collect_schemes_from_table())
        self.plugin.apply_settings()


class SchemeConfigDialog(QDialog):
    """Add/edit ONE storage binding for the current library.

    Accounts are NOT edited here: this dialog only chooses the global backend
    account type (local/OneDrive/WebDAV) and that library's path for it, so a
    library can hold several enabled schemes side by side.
    """

    def __init__(self, parent, scheme=None):
        QDialog.__init__(self, parent)
        self._scheme = dict(scheme or {})
        self.setWindowTitle('编辑存储方案' if scheme else '添加存储方案')
        self.resize(580, 250)
        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.enabled_cb = QCheckBox('启用此方案（可与其它方案同时启用）')
        self.enabled_cb.setChecked(bool(self._scheme.get('enabled', True)))
        form.addRow('', self.enabled_cb)

        self.backend = QComboBox()
        for key in ('onedrive', 'webdav', 'local'):
            self.backend.addItem(BACKEND_LABELS.get(key, key), key)
        cur_backend = str(self._scheme.get('backend') or 'onedrive')
        self.backend.setCurrentIndex(max(0, self.backend.findData(cur_backend)))
        form.addRow('存储后端', self.backend)

        self.name = QLineEdit(str(self._scheme.get('name', '')))
        self.name.setPlaceholderText('例如：我的 OneDrive / 坚果云备份')
        form.addRow('方案名称', self.name)

        self.path = QLineEdit(str(self._scheme.get('path', '')))
        self.path_row = QWidget()
        prow = QHBoxLayout(self.path_row)
        prow.setContentsMargins(0, 0, 0, 0)
        self.browse_btn = QPushButton('浏览…')
        self.browse_btn.clicked.connect(self._browse)
        prow.addWidget(self.path, 1)
        prow.addWidget(self.browse_btn)
        form.addRow('路径 / 远程目录', self.path_row)
        layout.addLayout(form)
        self.path_hint = QLabel('')
        self.path_hint.setWordWrap(True)
        layout.addWidget(self.path_hint)
        layout.addStretch(1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        ok_btn = QPushButton('确定')
        cancel_btn = QPushButton('取消')
        ok_btn.setObjectName('cfsPrimaryBtn')
        ok_btn.clicked.connect(self.accept)
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(ok_btn)
        btns.addWidget(cancel_btn)
        layout.addLayout(btns)

        self.backend.currentIndexChanged.connect(self._on_backend_changed)
        self._on_backend_changed()

    def _on_backend_changed(self):
        backend = str(self.backend.currentData() or 'onedrive')
        if backend == 'local':
            self.path.setPlaceholderText('例如：D:\\OneDrive\\Calibre-Cloud')
            self.path_hint.setText('本地同步目录：填写绝对路径（建议使用 OneDrive/Dropbox 等桌面客户端的本地文件夹）。')
            self.browse_btn.setVisible(True)
        elif backend == 'onedrive':
            self.path.setPlaceholderText('例如：books')
            self.path_hint.setText('OneDrive 远程目录：相对于账号存储根目录。账号授权在「账号设置」页全局配置。')
            self.browse_btn.setVisible(False)
        else:
            self.path.setPlaceholderText('例如：Apps/books')
            self.path_hint.setText('WebDAV 远程目录：相对于「账号设置」里服务器地址的路径。')
            self.browse_btn.setVisible(False)

    def _browse(self):
        path = QFileDialog.getExistingDirectory(self, '选择本地云盘同步目录', self.path.text() or '')
        if path:
            self.path.setText(path)
            if not self.name.text().strip():
                self.name.setText('本地云盘: ' + os.path.basename(os.path.normpath(path)))

    def accept(self):
        backend = str(self.backend.currentData() or 'onedrive')
        path = self.path.text().strip()
        if backend != 'local':
            path = path.strip('/')
        if backend == 'local' and not path:
            QMessageBox.warning(self, '存储方案', '请填写本地同步目录的绝对路径。')
            return
        self._result_path = path
        QDialog.accept(self)

    def result_scheme(self):
        backend = str(self.backend.currentData() or 'onedrive')
        path = getattr(self, '_result_path', None)
        if path is None:
            path = self.path.text().strip()
            if backend != 'local':
                path = path.strip('/')
        if not path:
            path = 'books' if backend == 'onedrive' else 'Apps/books'
        name = self.name.text().strip() or BACKEND_LABELS.get(backend, backend)
        return {
            'id': self._scheme.get('id', ''),
            'name': name,
            'backend': backend,
            'path': path,
            'enabled': self.enabled_cb.isChecked(),
        }


class BookRulesDialog(QDialog):
    def __init__(self, parent, book_ids, available_formats):
        QDialog.__init__(self, parent)
        self.setWindowTitle('设置选中书籍的同步规则')
        self.resize(460, 340)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('将同一规则应用于选中的 %d 本书：' % len(book_ids)))
        self.mode = QComboBox()
        self.mode.addItem('继承全局格式规则', 'inherit')
        self.mode.addItem('仅同步下列格式', 'include')
        self.mode.addItem('完全排除这些书籍', 'exclude')
        layout.addWidget(self.mode)
        group = QGroupBox('仅同步格式（选择“仅同步下列格式”时生效）')
        grid = QGridLayout(group)
        self.checks = {}
        selected = {str(x).upper() for x in prefs.get('selected_formats', [])}
        for i, fmt in enumerate(available_formats):
            cb = QCheckBox(fmt)
            cb.setChecked(fmt in selected)
            self.checks[fmt] = cb
            grid.addWidget(cb, i // 5, i % 5)
        layout.addWidget(group)
        buttons = QHBoxLayout()
        ok = QPushButton('应用')
        cancel = QPushButton('取消')
        buttons.addStretch(1)
        buttons.addWidget(ok)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        ok.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)
