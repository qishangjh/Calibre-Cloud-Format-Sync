# -*- coding: utf-8 -*-
import os
import uuid
from qt.core import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from calibre.utils.config import JSONConfig

prefs = JSONConfig('plugins/cloud_format_sync')
prefs.defaults['destination'] = os.path.join(
    os.environ.get('OneDrive', os.path.expanduser('~/OneDrive')), 'Calibre-Cloud'
)
prefs.defaults['selected_formats'] = ['EPUB', 'PDF']
prefs.defaults['auto_sync'] = True
prefs.defaults['format_folders'] = True
prefs.defaults['author_folders'] = True
prefs.defaults['book_rules'] = {}

# Storage backend ('local' | 'webdav' | 'onedrive' | 's3' (hidden in UI Phase 1))
prefs.defaults['target_type'] = 'local'

# WebDAV (default: Jianguoyun)
prefs.defaults['webdav_url'] = 'https://dav.jianguoyun.com/dav/'
prefs.defaults['webdav_username'] = ''
prefs.defaults['webdav_password'] = ''
prefs.defaults['webdav_path'] = 'Apps/books'

# Legacy v0.6.0 baseline dict (migrated automatically to SQLite StateStore)
prefs.defaults['sync_state'] = {}

# Sync engine policies (direction & delete policy separated)
prefs.defaults['sync_mode'] = 'bidirectional'        # legacy alias
prefs.defaults['sync_direction'] = 'bidirectional'   # 'bidirectional' | 'pull' | 'push'
prefs.defaults['delete_policy'] = 'trash'            # 'none' | 'trash' | 'all'
prefs.defaults['conflict_policy'] = 'manual'         # 'keep_newer' | 'keep_larger' | 'keep_both' | 'manual' | 'skip'
prefs.defaults['trash_days'] = 30
prefs.defaults['delete_protect_count'] = 20
prefs.defaults['delete_protect_ratio'] = 0.30
prefs.defaults['scan_interval_minutes'] = 0          # 0 = disabled, >0 = periodic background scan
prefs.defaults['debounce_ms'] = 2000
prefs.defaults['auto_import_remote'] = True
prefs.defaults['sync_status_column'] = '#cfs_sync_status'

# Per-library sync profiles keyed by library_id (overrides global defaults per library)
prefs.defaults['library_profiles'] = {}
prefs.defaults['known_libraries'] = {}               # library_id -> display name

# S3 (preserved in codebase, hidden in UI Phase 1)
prefs.defaults['s3_endpoint'] = 'https://<accountid>.r2.cloudflarestorage.com'
prefs.defaults['s3_bucket'] = ''
prefs.defaults['s3_region'] = 'auto'
prefs.defaults['s3_access_key'] = ''
prefs.defaults['s3_secret_key'] = ''
prefs.defaults['s3_prefix'] = 'Apps/books'

# OneDrive OAuth (matching Obsidian OneDrive Sync model; shared globally across libraries)
prefs.defaults['onedrive_account_type'] = 'personal'         # 'personal' | 'work-school' | 'tenant'
prefs.defaults['onedrive_tenant_id'] = ''                    # required when account_type == 'tenant'
prefs.defaults['onedrive_access_mode'] = 'app-folder'        # 'app-folder' | 'full-access'
prefs.defaults['onedrive_use_custom_client_id'] = False      # personal defaults to built-in Client ID
prefs.defaults['onedrive_client_id'] = ''                    # custom Microsoft Entra Client ID
prefs.defaults['onedrive_token'] = {}
prefs.defaults['onedrive_path'] = 'Apps/books'


PROFILE_KEYS = (
    'enabled',
    'target_type',
    'destination',
    'webdav_path',
    'onedrive_path',
    's3_prefix',
    'selected_formats',
    'auto_sync',
    'auto_import_remote',
    'format_folders',
    'author_folders',
    'sync_direction',
    'sync_mode',
    'delete_policy',
    'conflict_policy',
    'trash_days',
    'delete_protect_count',
    'delete_protect_ratio',
    'scan_interval_minutes',
    'book_rules',
    'storage_schemes',
)

BACKEND_LABELS = {
    'local': '本地云盘',
    'webdav': 'WebDAV',
    'onedrive': 'OneDrive',
    's3': 'S3',
}


def register_known_library(library_id: str, name: str):
    if not library_id:
        return
    known = dict(prefs.get('known_libraries') or {})
    clean_name = str(name or library_id).strip() or str(library_id)
    if known.get(str(library_id)) != clean_name:
        known[str(library_id)] = clean_name
        prefs['known_libraries'] = known
        prefs.commit()


def get_profile_val(library_id: str, key: str, default=None):
    profiles = prefs.get('library_profiles') or {}
    lib_prof = profiles.get(str(library_id)) or {}
    if key in lib_prof:
        return lib_prof[key]
    if key == 'enabled':
        return True if default is None else default
    return prefs.get(key, default)


def save_library_profile(library_id: str, updates: dict, mirror_to_global: bool = False):
    profiles = dict(prefs.get('library_profiles') or {})
    lid = str(library_id or 'default')
    if lid == '__global__':
        for k, v in updates.items():
            if k != 'enabled':
                prefs[k] = v
        prefs.commit()
        return
    cur = dict(profiles.get(lid) or {})
    for k, v in updates.items():
        if k in PROFILE_KEYS:
            cur[k] = v
            if mirror_to_global and k != 'enabled':
                prefs[k] = v
        else:
            prefs[k] = v
    profiles[lid] = cur
    prefs['library_profiles'] = profiles
    prefs.commit()


def get_sync_direction(library_id: str = None) -> str:
    if library_id:
        d = str(get_profile_val(library_id, 'sync_direction') or get_profile_val(library_id, 'sync_mode') or 'bidirectional')
    else:
        d = str(prefs.get('sync_direction') or prefs.get('sync_mode') or 'bidirectional')
    if d in ('bidirectional', 'pull', 'push'):
        return d
    if d in ('incremental_pull_only', 'incremental_pull_and_delete_only'):
        return 'pull'
    if d in ('incremental_push_only', 'incremental_push_and_delete_only'):
        return 'push'
    return 'bidirectional'


def _normalize_scheme(raw, index=0):
    """Normalize one per-library storage binding (backend + path + enabled)."""
    raw = dict(raw or {})
    backend = str(raw.get('backend') or raw.get('target_type') or 'local').strip().lower()
    if backend not in BACKEND_LABELS:
        backend = 'local'
    path = str(raw.get('path') if raw.get('path') is not None else raw.get('destination') or '').strip()
    if backend != 'local':
        path = path.strip('/')
    sid = str(raw.get('id') or ('scheme-%s' % uuid.uuid4().hex[:8]))
    name = str(raw.get('name') or '').strip()
    if not name:
        name = BACKEND_LABELS.get(backend, backend)
        if path:
            name += ': ' + (os.path.basename(path) if backend == 'local' else path)
    return {
        'id': sid,
        'name': name,
        'backend': backend,
        'path': path,
        'enabled': bool(raw.get('enabled', True)),
    }


def _legacy_scheme(library_id: str) -> dict:
    """One scheme built from the 0.9.x scalar profile fields (backward compat)."""
    profiles = prefs.get('library_profiles') or {}
    prof = profiles.get(str(library_id)) or {}
    backend = str(prof.get('target_type') or prefs.get('target_type', 'local')).strip().lower()
    if backend not in BACKEND_LABELS:
        backend = 'local'
    if backend == 'onedrive':
        path = str(prof.get('onedrive_path') or prefs.get('onedrive_path', 'Apps/books')).strip('/')
    elif backend == 'webdav':
        path = str(prof.get('webdav_path') or prefs.get('webdav_path', 'Apps/books')).strip('/')
    elif backend == 's3':
        path = str(prof.get('s3_prefix') or prefs.get('s3_prefix', 'Apps/books')).strip('/')
    else:
        path = str(prof.get('destination') or prefs.get('destination', '')).strip()
    return _normalize_scheme({
        'id': 'legacy-' + backend,
        'backend': backend,
        'path': path,
        # The library-level `enabled` master switch still applies separately.
        'enabled': True,
    })


def get_library_schemes(library_id: str):
    """Return the ordered storage schemes bound to one Calibre library.

    A library may enable several schemes at once (e.g. OneDrive + WebDAV).
    Profiles written by 0.9.x have no ``storage_schemes`` list yet; in that
    case derive exactly one scheme from the old scalar target fields so the
    existing state scope / baselines keep working unchanged.
    """
    lid = str(library_id or 'default')
    profiles = prefs.get('library_profiles') or {}
    prof = profiles.get(lid) or {}
    raw = prof.get('storage_schemes')
    if isinstance(raw, list):
        return [_normalize_scheme(x, i) for i, x in enumerate(raw) if isinstance(x, dict)]
    return [_legacy_scheme(lid)]


def save_library_schemes(library_id: str, schemes):
    """Persist a library's scheme list and mirror its first scheme to legacy keys."""
    lid = str(library_id or 'default')
    norm = [_normalize_scheme(x, i) for i, x in enumerate(schemes or []) if isinstance(x, dict)]
    seen = set()
    for i, s in enumerate(norm):
        if s['id'] in seen:
            s['id'] = 'scheme-%s-%d' % (uuid.uuid4().hex[:6], i)
        seen.add(s['id'])
    profiles = dict(prefs.get('library_profiles') or {})
    prof = dict(profiles.get(lid) or {})
    prof['storage_schemes'] = norm
    primary = next((s for s in norm if s.get('enabled')), norm[0] if norm else None)
    if primary is not None:
        backend = primary['backend']
        path = str(primary.get('path') or '')
        prof['target_type'] = backend
        if backend == 'onedrive':
            prof['onedrive_path'] = path.strip('/') or 'Apps/books'
        elif backend == 'webdav':
            prof['webdav_path'] = path.strip('/') or 'Apps/books'
        elif backend == 's3':
            prof['s3_prefix'] = path.strip('/') or 'Apps/books'
        else:
            prof['destination'] = path
    profiles[lid] = prof
    prefs['library_profiles'] = profiles
    prefs.commit()
    return norm


def get_scheme_scope(scheme: dict) -> str:
    """Stable state scope for one scheme; matches the 0.9.0 scope strings."""
    backend = str(scheme.get('backend') or 'local')
    path = str(scheme.get('path') or '').strip()
    if backend == 'onedrive':
        return 'onedrive:' + path.strip('/')
    if backend == 'webdav':
        return 'webdav:%s|%s' % (
            str(prefs.get('webdav_url', '')).rstrip('/'), path.strip('/'))
    if backend == 's3':
        return 's3:%s/%s/%s' % (
            str(prefs.get('s3_endpoint', '')).rstrip('/'),
            str(prefs.get('s3_bucket', '')), path.strip('/'))
    return 'local:' + os.path.abspath(
        os.path.expanduser(os.path.expandvars(str(path))))


def get_scheme_target_label(scheme: dict) -> str:
    backend = str(scheme.get('backend') or 'local')
    path = str(scheme.get('path') or '').strip()
    if backend == 'onedrive':
        return 'OneDrive: /' + path.strip('/')
    if backend == 'webdav':
        return str(prefs.get('webdav_url', '')).rstrip('/') + '/' + path.strip('/')
    if backend == 's3':
        return '%s/%s/%s' % (
            str(prefs.get('s3_endpoint', '')).rstrip('/'),
            str(prefs.get('s3_bucket', '')), path.strip('/'))
    return path


class ConfigWidget(QWidget):
    """Full plugin preferences editor supporting global defaults & per-library sync profiles."""

    def __init__(self):
        QWidget.__init__(self)
        self._active_scope_id = '__global__'

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll, 1)

        container = QWidget()
        scroll.setWidget(container)
        root = QVBoxLayout(container)
        root.setContentsMargins(10, 8, 10, 12)
        root.setSpacing(10)

        # Library selector card
        lib_group = QGroupBox('分书库同步配置')
        lib_form = QFormLayout(lib_group)
        self.lib_combo = QComboBox()
        self.lib_combo.addItem('全局默认配置（未单独配置的书库使用）', '__global__')
        known = dict(prefs.get('known_libraries') or {})
        for lid, name in sorted(known.items(), key=lambda kv: kv[1]):
            self.lib_combo.addItem('%s (%s)' % (name, lid[:8]), lid)
        self.lib_enabled = QCheckBox('为此书库启用云端同步')
        self.lib_enabled.setChecked(True)
        lib_form.addRow('当前编辑书库', self.lib_combo)
        lib_form.addRow('', self.lib_enabled)
        root.addWidget(lib_group)

        # Backend card
        backend_group = QGroupBox('存储后端与远程目录')
        bf = QFormLayout(backend_group)
        self.target_type = QComboBox()
        self.target_type.addItem('本地云盘（纳入三方同步引擎）', 'local')
        self.target_type.addItem('WebDAV（默认坚果云）', 'webdav')
        self.target_type.addItem('Microsoft OneDrive', 'onedrive')

        local_row = QHBoxLayout()
        self.path = QLineEdit()
        browse = QPushButton('浏览…')
        browse.clicked.connect(self.choose_folder)
        local_row.addWidget(self.path, 1)
        local_row.addWidget(browse)
        self.local_wrap = QWidget()
        self.local_wrap.setLayout(local_row)
        local_row.setContentsMargins(0, 0, 0, 0)

        self.webdav_url = QLineEdit(str(prefs.get('webdav_url', 'https://dav.jianguoyun.com/dav/')))
        self.webdav_user = QLineEdit(str(prefs.get('webdav_username', '')))
        self.webdav_pass = QLineEdit(str(prefs.get('webdav_password', '')))
        self.webdav_pass.setEchoMode(QLineEdit.EchoMode.Password)
        self.webdav_path = QLineEdit()

        self.od_account_type = QComboBox()
        self.od_account_type.addItem('个人 Microsoft 账号 (consumers)', 'personal')
        self.od_account_type.addItem('工作或学校账号 (organizations)', 'work-school')
        self.od_account_type.addItem('指定租户 (Tenant ID)', 'tenant')
        self.od_account_type.setCurrentIndex(
            max(0, self.od_account_type.findData(str(prefs.get('onedrive_account_type', 'personal'))))
        )
        self.od_tenant_id = QLineEdit(str(prefs.get('onedrive_tenant_id', '')))
        self.od_access_mode = QComboBox()
        self.od_access_mode.addItem('应用专属目录 (推荐，仅个人账号)', 'app-folder')
        self.od_access_mode.addItem('完整网盘访问 (Full Access)', 'full-access')
        self.od_access_mode.setCurrentIndex(
            max(0, self.od_access_mode.findData(str(prefs.get('onedrive_access_mode', 'app-folder'))))
        )
        self.od_use_custom = QCheckBox('使用自定义客户端 ID（工作/学校账号必填）')
        self.od_use_custom.setChecked(bool(prefs.get('onedrive_use_custom_client_id', False)))
        self.od_client_id = QLineEdit(str(prefs.get('onedrive_client_id', '')))
        self.od_path = QLineEdit()

        bf.addRow('存储后端', self.target_type)
        bf.addRow('本地云盘目录', self.local_wrap)
        bf.addRow('WebDAV 服务器', self.webdav_url)
        bf.addRow('WebDAV 用户名', self.webdav_user)
        bf.addRow('WebDAV 密码', self.webdav_pass)
        bf.addRow('WebDAV 远程目录', self.webdav_path)
        bf.addRow('OneDrive 账户类型', self.od_account_type)
        bf.addRow('OneDrive 租户 ID', self.od_tenant_id)
        bf.addRow('OneDrive 访问模式', self.od_access_mode)
        bf.addRow('', self.od_use_custom)
        bf.addRow('OneDrive 客户端 ID', self.od_client_id)
        bf.addRow('OneDrive 远程目录', self.od_path)
        root.addWidget(backend_group)

        perf_group = QGroupBox('同步性能（0.9.1）')
        pf = QFormLayout(perf_group)
        self.f_keep_alive = QCheckBox('复用云端连接（keep-alive）')
        self.f_keep_alive.setToolTip(
            '同一台服务器只建立一次 TLS 连接。关闭后每个请求重新握手，'
            '大书库同步会慢一个数量级，仅用于排查代理或服务器兼容问题。')
        self.f_depth_inf = QCheckBox('WebDAV 一次性递归列目录（Depth: infinity）')
        self.f_depth_inf.setToolTip(
            '用一条 PROPFIND 取回整棵目录树。部分服务器（旧版 Nextcloud、某些群晖）'
            '不支持或限制递归深度，关闭后退回逐层遍历。')
        self.f_delta = QCheckBox('OneDrive 增量列表（Delta API）')
        self.f_delta.setToolTip(
            '用 $delta 一次取回全部文件与变更。若租户策略禁用 delta，关闭即可。')
        self.f_mtime = QCheckBox('跳过未改动的本地格式（按大小+修改时间）')
        self.f_mtime.setToolTip(
            '与上次同步记录的大小和修改时间一致时，直接沿用已存的哈希，'
            '不再复制、不再读盘。手动改过文件属性后可关闭一次强制重算。')
        pf.addRow('', self.f_keep_alive)
        pf.addRow('', self.f_depth_inf)
        pf.addRow('', self.f_delta)
        pf.addRow('', self.f_mtime)
        root.addWidget(perf_group)

        # Policy card
        policy_group = QGroupBox('同步策略与自动化')
        pf = QFormLayout(policy_group)
        self.direction_combo = QComboBox()
        self.direction_combo.addItem('双向同步（本地 ⇄ 云端）', 'bidirectional')
        self.direction_combo.addItem('仅从云端拉取（云端 → 本地）', 'pull')
        self.direction_combo.addItem('仅向云端推送（本地 → 云端）', 'push')

        self.delete_policy = QComboBox()
        self.delete_policy.addItem('不传播删除（仅增量）', 'none')
        self.delete_policy.addItem('安全同步删除（云端移入回收站）', 'trash')
        self.delete_policy.addItem('同步两端删除（保留云端回收站）', 'all')

        self.conflict_policy = QComboBox()
        self.conflict_policy.addItem('暂停并加入冲突队列（人工处理）', 'manual')
        self.conflict_policy.addItem('保留双方版本（生成冲突副本）', 'keep_both')
        self.conflict_policy.addItem('保留较新版本（按修改时间）', 'keep_newer')
        self.conflict_policy.addItem('保留较大版本（按文件大小）', 'keep_larger')
        self.conflict_policy.addItem('跳过不覆盖（记录冲突）', 'skip')

        self.formats_edit = QLineEdit()
        self.formats_edit.setPlaceholderText('例如：EPUB, PDF, MOBI, AZW3（逗号分隔）')

        self.auto = QCheckBox('新增书籍、添加格式或编辑格式后自动同步（后台线程执行）')
        self.auto_import = QCheckBox('自动导入云端新书籍（支持任意文件名，不限 [Calibre-ID]）')
        self.format_folders = QCheckBox('按格式分别建立子目录（EPUB/、PDF/ 等）')
        self.author_folders = QCheckBox('按作者建立子目录')

        self.trash_days = QSpinBox()
        self.trash_days.setRange(1, 365)
        self.scan_interval = QSpinBox()
        self.scan_interval.setRange(0, 1440)
        self.scan_interval.setSpecialValueText('关闭定时扫描')
        self.protect_count = QSpinBox()
        self.protect_count.setRange(1, 10000)
        self.protect_ratio = QSpinBox()
        self.protect_ratio.setRange(5, 100)
        self.protect_ratio.setSuffix('%')

        pf.addRow('同步方向', self.direction_combo)
        pf.addRow('删除策略', self.delete_policy)
        pf.addRow('冲突策略', self.conflict_policy)
        pf.addRow('同步格式', self.formats_edit)
        pf.addRow('', self.auto)
        pf.addRow('', self.auto_import)
        pf.addRow('', self.format_folders)
        pf.addRow('', self.author_folders)
        pf.addRow('云端回收站保留天数', self.trash_days)
        pf.addRow('定时扫描间隔（分钟）', self.scan_interval)
        pf.addRow('删除保护数量阈值', self.protect_count)
        pf.addRow('删除保护比例阈值', self.protect_ratio)
        root.addWidget(policy_group)

        root.addWidget(QLabel('提示：OneDrive 设备码扫码授权、冲突队列、同步历史与立即同步按钮位于工具栏「Cloud Format Sync」窗口中。'))
        root.addStretch(1)

        self.lib_combo.currentIndexChanged.connect(self._on_library_switched)
        self._load_scope('__global__')

    def _on_library_switched(self):
        self._save_scope(self._active_scope_id, commit=False)
        new_id = str(self.lib_combo.currentData() or '__global__')
        self._load_scope(new_id)

    def _load_scope(self, scope_id: str):
        self._active_scope_id = scope_id
        is_global = (scope_id == '__global__')
        self.lib_enabled.setEnabled(not is_global)
        self.lib_enabled.setChecked(True if is_global else bool(get_profile_val(scope_id, 'enabled', True)))

        def g(key, default=None):
            return prefs.get(key, default) if is_global else get_profile_val(scope_id, key, default)

        self.target_type.setCurrentIndex(max(0, self.target_type.findData(str(g('target_type', 'local')))))
        self.path.setText(str(g('destination', '')))
        self.webdav_path.setText(str(g('webdav_path', 'Apps/books')))
        self.od_path.setText(str(g('onedrive_path', 'Apps/books')))
        self.direction_combo.setCurrentIndex(
            max(0, self.direction_combo.findData(get_sync_direction(None if is_global else scope_id)))
        )
        self.delete_policy.setCurrentIndex(max(0, self.delete_policy.findData(str(g('delete_policy', 'trash')))))
        self.conflict_policy.setCurrentIndex(max(0, self.conflict_policy.findData(str(g('conflict_policy', 'manual')))))
        fmts = g('selected_formats', ['EPUB', 'PDF']) or []
        self.formats_edit.setText(', '.join(str(x).upper() for x in fmts))
        self.auto.setChecked(bool(g('auto_sync', True)))
        self.auto_import.setChecked(bool(g('auto_import_remote', True)))
        self.format_folders.setChecked(bool(g('format_folders', True)))
        self.author_folders.setChecked(bool(g('author_folders', True)))
        self.trash_days.setValue(int(g('trash_days', 30)))
        self.scan_interval.setValue(int(g('scan_interval_minutes', 0)))
        self.protect_count.setValue(int(g('delete_protect_count', 20)))
        self.protect_ratio.setValue(int(round(float(g('delete_protect_ratio', 0.30)) * 100)))
        self.f_keep_alive.setChecked(bool(g('keep_alive', True)))
        self.f_depth_inf.setChecked(bool(g('webdav_depth_infinity', True)))
        self.f_delta.setChecked(bool(g('onedrive_delta_listing', True)))
        self.f_mtime.setChecked(bool(g('trust_local_mtime', True)))

    def _save_scope(self, scope_id: str, commit: bool = True):
        fmts = [x.strip().upper() for x in self.formats_edit.text().replace('，', ',').split(',') if x.strip()]
        updates = {
            'target_type': self.target_type.currentData(),
            'destination': self.path.text().strip(),
            'webdav_path': self.webdav_path.text().strip().strip('/') or 'Apps/books',
            'onedrive_path': self.od_path.text().strip().strip('/') or 'Apps/books',
            'sync_direction': self.direction_combo.currentData(),
            'sync_mode': self.direction_combo.currentData(),
            'delete_policy': self.delete_policy.currentData(),
            'conflict_policy': self.conflict_policy.currentData(),
            'selected_formats': fmts or ['EPUB', 'PDF'],
            'auto_sync': self.auto.isChecked(),
            'auto_import_remote': self.auto_import.isChecked(),
            'format_folders': self.format_folders.isChecked(),
            'author_folders': self.author_folders.isChecked(),
            'trash_days': self.trash_days.value(),
            'scan_interval_minutes': self.scan_interval.value(),
            'delete_protect_count': self.protect_count.value(),
            'delete_protect_ratio': self.protect_ratio.value() / 100.0,
            'keep_alive': self.f_keep_alive.isChecked(),
            'webdav_depth_infinity': self.f_depth_inf.isChecked(),
            'onedrive_delta_listing': self.f_delta.isChecked(),
            'trust_local_mtime': self.f_mtime.isChecked(),
        }
        if scope_id != '__global__':
            updates['enabled'] = self.lib_enabled.isChecked()
            profiles = dict(prefs.get('library_profiles') or {})
            cur = dict(profiles.get(scope_id) or {})
            cur.update(updates)
            profiles[scope_id] = cur
            prefs['library_profiles'] = profiles
        else:
            for k, v in updates.items():
                prefs[k] = v

        # Global shared credentials
        prefs['webdav_url'] = self.webdav_url.text().strip()
        prefs['webdav_username'] = self.webdav_user.text().strip()
        prefs['webdav_password'] = self.webdav_pass.text()
        acct = str(self.od_account_type.currentData() or 'personal')
        tid = self.od_tenant_id.text().strip() if acct == 'tenant' else ''
        mode = 'full-access' if acct != 'personal' else str(self.od_access_mode.currentData() or 'app-folder')
        use_custom = True if acct != 'personal' else self.od_use_custom.isChecked()
        cid = self.od_client_id.text().strip()
        if (
            str(prefs.get('onedrive_account_type', 'personal')) != acct
            or str(prefs.get('onedrive_tenant_id', '')) != tid
            or str(prefs.get('onedrive_access_mode', 'app-folder')) != mode
            or bool(prefs.get('onedrive_use_custom_client_id', False)) != use_custom
            or (use_custom and str(prefs.get('onedrive_client_id', '')) != cid)
        ):
            prefs['onedrive_token'] = {}
        prefs['onedrive_account_type'] = acct
        prefs['onedrive_tenant_id'] = tid
        prefs['onedrive_access_mode'] = mode
        prefs['onedrive_use_custom_client_id'] = use_custom
        prefs['onedrive_client_id'] = cid

        if commit:
            prefs.commit()

    def choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, '选择云盘同步目录', self.path.text())
        if path:
            self.path.setText(path)

    def save_settings(self):
        self._save_scope(self._active_scope_id, commit=True)
