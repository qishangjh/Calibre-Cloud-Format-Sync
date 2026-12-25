# Cloud Format Sync for Calibre

**作者：qishan** · 当前版本：**0.9.8**

一个 Calibre 插件：把书库中的电子书格式在本地与云端之间做三方同步（`本地 / 上次基线 / 云端`）。

- 一个 Calibre 书库可同时绑定并启用多个存储方案（如 OneDrive + WebDAV）。
- 不同书库有各自独立的存储方案与同步策略。
- OneDrive / WebDAV 账号和授权全局只配置一次；书库侧只保存「后端 + 路径 + 启用状态」。
- 单击工具栏按钮立即同步；进度显示在 Calibre 自带 Jobs 任务列表和 Windows 任务栏。

> 本 README 同时面向使用者、开发者和 AI/agent。想快速接手优化，先读「给 Agent 的快速上手」。

---

## 1. 给 Agent 的快速上手

### 1.1 先读哪些文件（按顺序）

| 顺序 | 文件 | 要搞清楚什么 |
|---|---|---|
| 1 | `__init__.py` | Calibre 插件入口 `CloudFormatSyncPlugin`：`name/version/author`、`actual_plugin`；`is_customizable()` 返回 `False`。 |
| 2 | `models.py` | 数据契约：`FileEntry`、`BaselineEntry`、`SyncPlanItem`、`SyncSummary` 与全部 `DEC_* / DIR_* / CONFLICT_*` 常量。 |
| 3 | `config.py` | 全局 prefs；`library_profiles`；`storage_schemes` 的读写与旧版迁移；`get_scheme_scope()`。 |
| 4 | `state_store.py` | 每书库一个 SQLite：`meta / sync_state / conflicts / pending_ops / sync_history`，全部按 `scope` 隔离。 |
| 5 | `storage_base.py` | 错误层次、`retry_call`、`HttpClient` 连接池、`QuickXorHasher`、`stream_to_file`、特性开关、`StorageAdapter` 契约。 |
| 6 | `sync_engine.py` | 核心算法 `SyncEngine`：本地快照 → 远端视图 → `build_plan()` 三方比较 → 执行 → 写基线与历史。 |
| 7 | `onedrive.py` / `webdav.py` / `local_storage.py` / `s3.py` | 四个 `StorageAdapter` 实现（S3 代码保留，UI 暂未展示）。 |
| 8 | `scheduler.py` | 防抖/定时/单飞/排队补跑；优先 Calibre `ThreadedJob`，否则后台线程回退。 |
| 9 | `ui.py` | 工具栏动作 `CloudFormatSyncAction`、五页窗口 `SyncDialog`、方案编辑 `SchemeConfigDialog`、单书规则 `BookRulesDialog`。 |
| 10 | `taskbar_progress.py` | Windows `ITaskbarList3`（纯 ctypes）任务栏进度；非 Windows/失败时静默 no-op。 |
| 11 | `README.txt` | 从 0.7.0 到 0.9.8 的完整功能与版本变更记录（找“为什么这样写”的历史原因）。 |

### 1.2 必须知道的事实

- **没有第三方依赖**：只用 Python 标准库 + Calibre 自带 PyQt/DB API。`onedrive.py` 用 `http.client`，`taskbar_progress.py` 用 ctypes COM。
- **源码是扁平插件包**：仓库根目录的全部 `.py`、`README.txt`、`plugin-import-name-cloud_format_sync.txt` 就是 Calibre 插件 zip 的顶层内容；`dist/Cloud_Format_Sync_0.9.8.zip` 是可直接安装的发布包。
- **模块导入名**是 `calibre_plugins.cloud_format_sync`（不是仓库目录名）。插件内部互相用相对导入 `from .xxx import ...`。
- **不要提交真实凭据**：`%APPDATA%/calibre/plugins/cloud_format_sync.json` 会包含 OneDrive token、WebDAV 密码。仓库和 README 都不应包含真实配置；测试也只用 mock。
- **不要把 Qt/Calibre 依赖带进 `storage_base.py` / `models.py`**：它们被普通 CPython 测试直接 import；`config.py` 才会 import `qt.core`。
- **改动后至少做**：`python -m py_compile *.py`；用 `calibre-debug -e script.py` 在 Calibre 运行时里 import 一次 `ui`；重新打包 `dist`；真实书库做一次工具栏立即同步 + 多方案 + 取消测试。
- **不要只改 README 里的设计而不改实现**：本文件描述的是 0.9.8 的行为，新增/修改逻辑时同步更新对应小节。

---

## 2. 架构与一次同步的数据流

```
工具栏单击 / 下拉菜单 / 定时 / Calibre DB 事件
        │
        ▼
CloudFormatSyncAction (ui.py, GUI 线程)
  sync_now() → start_background_sync(book_ids=None, quiet=True, force_full_scan=False)
        │
        ▼
SyncScheduler.start_sync() (scheduler.py)
  ├─ 优先：gui.job_manager.run_threaded_job(ThreadedJob(...))
  │        ThreadedJob 注入 notifications/abort/log 给 job_func
  └─ 回退：threading.Thread(name='CloudFormatSyncWorker')
        │  运行在后台线程
        ▼
CloudFormatSyncAction._execute_sync_worker()
  ├─ active_schemes() = 当前 library 的 storage_schemes 中 enabled 且书库总开关打开者
  ├─ for each scheme:
  │    build_engine(scheme, cancel_event, scheme_progress)
  │        ├─ _apply_feature_switches()
  │        ├─ build_adapter_and_root(scheme)   # OneDrive/WebDAV/Local/S3
  │        ├─ StateStore (每个 library 一个 SQLite)
  │        ├─ scope = get_scheme_scope(scheme)
  │        └─ SyncEngine(adapter, state, scope, remote_root, 策略...)
  │    SyncEngine.run(db, formats, book_rules, relative_path_fn, ...)
  │        ├─ _snapshot_local()        本地 FileEntry 图（未变项按 size+mtime 复用 hash）
  │        ├─ _scan_remote()           完整列举或 delta + baseline 重建
  │        ├─ build_plan()             三方决策
  │        ├─ _apply_delete_protection()
  │        ├─ for item in plan: 执行并将状态写入 StateStore
  │        └─ finally: record_history()
  └─ 汇总多个 SyncSummary（计数求和、errors/warnings 加 [方案名] 前缀）
        │
        ▼  通过 Qt 信号回到 GUI 线程
SyncScheduler.progress → _on_sync_progress → 对话框进度条 + Windows 任务栏
SyncScheduler.finished → _on_sync_finished → 刷新书库模型/状态列/冲突/历史/任务栏
SyncScheduler.failed   → _on_sync_failed   → 错误提示/任务栏 error
```

**线程规则（很容易踩坑）**

- `_execute_sync_worker`、`build_engine`、`SyncEngine.run` 在后台线程运行，**不能直接碰 Qt 控件/模型**。
- `CloudFormatSyncAction.on_database_event()` 若在非 GUI 线程触发，必须通过 `database_event_received` 信号排队回主线程；同步 worker 自己产生的 DB 事件在 `scheduler.is_running() and scheduler.is_worker_thread()` 时直接忽略，由 `_on_sync_finished` 统一刷新。
- 后台 DB 写入（`db.add_books` / `db.add_format` / `db.remove_formats`）完成后，GUI 线程在 `_refresh_library_after_sync(summary)` 里 `model.refresh(); model.count_changed(); gui.refresh_cover_browser()`；否则新导入书不显示。
- `SyncScheduler.rerun_requested` 是 worker → GUI 线程的补跑信号；**不要**在 worker 里 `QTimer.singleShot`（会被 Qt 丢弃）。
- `SyncScheduler.cancel()` 和 Calibre Jobs 的 Kill 最终都设置同一个 `threading.Event`（`job.abort`）；引擎在循环/流式传输中检查 `cancel_event`。

---

## 3. 目录与模块地图

### 仓库根目录

| 文件 | 责任 | 关键符号 |
|---|---|---|
| `__init__.py` | 插件元数据与配置入口 | `CloudFormatSyncPlugin`，`version=(0,9,7)`，`author='qishan'` |
| `models.py` | 纯 dataclass 与枚举常量 | `FileEntry`、`BaselineEntry`、`SyncSummary`、`SyncPlanItem`、`DEC_*`、`DIR_*`、`CONFLICT_*` |
| `config.py` | JSONConfig prefs、分书库配置、多方案模型 | `prefs`、`get_profile_val`、`save_library_profile`、`get_library_schemes`、`save_library_schemes`、`get_scheme_scope`、`get_scheme_target_label`、`register_known_library` |
| `storage_base.py` | 基础层 | `StorageError` 层次、`retry_call`、`HttpClient`（按 host 连接池）、`PooledResponse`、`QuickXorHasher`、`hasher_factory`、`stream_to_file`、`feature/set_features`、`StorageAdapter` |
| `sync_engine.py` | 三方同步引擎 | `SyncEngine.build_plan` / `.run` / `._snapshot_local` / `._scan_remote` / `._import_new_book` / `.resolve_conflict_item` |
| `onedrive.py` | OneDrive Graph 适配器 | `OneDriveClient`；OAuth device code、token 单飞刷新、Delta、module 级 id 缓存、quickXor、分片上传 |
| `webdav.py` | WebDAV 适配器 | `WebDAVClient`；`Depth: infinity` 优先 + BFS 回退、MKCOL 缓存、PUT 后不 HEAD、Range 续传、ETag 条件写 |
| `local_storage.py` | 本地云盘目录适配器 | `LocalStorageAdapter`、`_copy_and_hash`；流式复制+哈希 |
| `s3.py` | S3 适配器（UI 暂隐藏） | `S3Client`；SigV4、连接池、重试、Range 续传 |
| `scheduler.py` | 同步调度 | `SyncScheduler`、信号 `progress/finished/failed/running_changed/rerun_requested` |
| `ui.py` | 全部 UI 与插件控制器 | `CloudFormatSyncAction`、`SyncDialog`、`SchemeConfigDialog`、`BookRulesDialog` |
| `taskbar_progress.py` | Windows 任务栏按钮 | `TaskbarProgress` 包装 `ITaskbarList3::SetProgressState/SetProgressValue` |
| `README.txt` | 历史版本说明 | 安装、0.7.0→0.9.8 的功能/修复/性能记录 |
| `dist/Cloud_Format_Sync_0.9.8.zip` | 可安装包 | 与根目录源码一一对应（15 个文件） |

### `config.py` 配置模型

插件用 `JSONConfig('plugins/cloud_format_sync')`，文件位于 `%APPDATA%/calibre/plugins/cloud_format_sync.json`（macOS/Linux 为 Calibre 配置目录下同名路径）。

**全局 / 默认 / 账号（只此一处）**

| 类别 | 键 |
|---|---|
| WebDAV 账号 | `webdav_url`、`webdav_username`、`webdav_password` |
| OneDrive 账号 | `onedrive_account_type`（personal/work-school/tenant）、`onedrive_tenant_id`、`onedrive_access_mode`（app-folder/full-access）、`onedrive_use_custom_client_id`、`onedrive_client_id`、`onedrive_token` |
| S3 账号（暂不从 UI 配置） | `s3_endpoint`、`s3_bucket`、`s3_region`、`s3_access_key`、`s3_secret_key` |
| 全局/旧版默认 | `target_type`、`destination`、`onedrive_path`、`webdav_path`、`s3_prefix`、`selected_formats`、`sync_direction`/`sync_mode`、`delete_policy`、`conflict_policy`、`auto_sync`、`auto_import_remote`、`format_folders`、`author_folders`、`trash_days`、`delete_protect_count`、`delete_protect_ratio`、`scan_interval_minutes`、`book_rules`、`sync_status_column`、`sync_state`（0.6 旧基线迁移源） |
| 书库登记 | `known_libraries`：`{library_id: display_name}`；`library_profiles`：`{library_id: {...}}` |
| 性能特性 | `keep_alive`、`webdav_depth_infinity`、`onedrive_delta_listing`、`trust_local_mtime`（`_get_val` 读取，默认 True） |

**书库级 profile（`library_profiles[library_id]`）**

- `enabled`：书库总开关；`storage_schemes`：方案列表（见下）。
- 同步策略：`sync_direction`、`delete_policy`、`conflict_policy`、`selected_formats`、`auto_sync`、`auto_import_remote`、`format_folders`、`author_folders`、`trash_days`、`delete_protect_count`、`delete_protect_ratio`、`scan_interval_minutes`、`book_rules`。
- 旧标量字段（迁移/回退）：`target_type`、`destination`、`onedrive_path`、`webdav_path`、`s3_prefix`。

**多存储方案（0.9.7 引入）**

```python
library_profiles[library_id]['storage_schemes'] = [
    {'id': 'scheme-1a2b3c4d', 'name': 'OneDrive 主库',
     'backend': 'onedrive', 'path': 'books', 'enabled': True},
    {'id': 'scheme-5e6f7a8b', 'name': '坚果云',
     'backend': 'webdav', 'path': 'Apps/Books', 'enabled': True},
]
```

- `backend`：`onedrive` / `webdav` / `local` / `s3`（UI 只提供前三个；S3 预留）。
- `path`：本地目录绝对路径；OneDrive 相对根目录；WebDAV 相对服务器地址；S3 prefix。远程路径保存时去首尾 `/`。
- 同一书库可启用任意多个方案；同步时顺序执行，各方案独立 `scope`、基线、冲突、历史、delta 状态。
- **旧配置迁移**：profile 里没有 `storage_schemes` 字段时，`get_library_schemes()` 从旧标量字段派生唯一一条 `legacy-<backend>` 方案（`id='legacy-onedrive'` 等）。`save_library_schemes()` 保存时把第一条启用方案镜像回旧标量字段。**旧 scope 字符串保持兼容**，不要随意改 `get_scheme_scope()` 的格式，否则已有基线/deltaLink/冲突会“丢失”。
- `storage_schemes == []` 表示该库明确没有方案（不再回退 legacy）；`save_library_schemes` 保留这个区别。
- 账号与端点全局共享（WebDAV URL 参与 scope；OneDrive path 直接进 scope）。

**scope 字符串（数据库隔离键）**

| backend | scope |
|---|---|
| local | `local:<abspath(expandvars(path))>` |
| onedrive | `onedrive:<path>` |
| webdav | `webdav:<url 去掉末尾斜杠>\|<path>` |
| s3 | `s3:<endpoint>/<bucket>/<prefix>` |

> 例：WebDAV 是 `'webdav:%s|%s' % (url.rstrip('/'), path)`。改账号 URL 会得到新 scope（等价于新目标）。

---

## 4. 同步引擎（`sync_engine.py`）核心约定

### 4.1 本地数据与字典

- `FileEntry`：`rel_path, is_dir, size, mtime, etag, file_hash(sha256 hex), remote_id, book_id, fmt, extra={...}`。
- `BaselineEntry`：上次成功的 `local_hash/local_mtime/local_size/remote_hash/remote_etag/remote_mtime/remote_size/remote_id/prev_sync_time`。
- `SyncSummary`：运行统计（`uploaded/downloaded/imported/archived_remote/removed_local/conflict_copies/conflicts_queued/skipped/failed/...`）、`errors`、`warnings`、`imported_ids`（0.9.2 新增）、取消/删除保护标记。多方案汇总时计数求和，错误/警告加 `[方案名] ` 前缀，`imported_ids` 合并。
- 相对路径格式：`[作者/][格式/]书名 [Calibre-<book_id>].<ext>`（由 `_relative_path()` 生成；`format_folders` / `author_folders` 开关）。
- `parse_calibre_rel()` 从 `[Calibre-N]` 解析 book_id/fmt；`safe_name()` 清洗 Windows 非法字符并截断 180。
- 远端文件名没有 `[Calibre-N]` 也支持自动导入（`DEC_PULL_IMPORT`）。

### 4.2 规划与决策（`build_plan`）

输入三张 dict：`local_map`、`remote_map`、`baselines`（全部 `rel_path` 并集）。按双端是否存在 + 基线是否存在判断：

- 双端均在：本地/远端分别与基线比较 `size+mtime±2s`（快速路径）；未变 → `DEC_SKIP`；仅本地变 → push（双向/仅推）；仅远端变 → pull（双向/仅拉）；双变 → `_resolve_conflict_decision`。
- 仅本地在：云端缺失（基线 `remote_hash` 有值）且允许删除 → `DEC_DELETE_LOCAL`；否则 push_new。
- 仅远端在：本地缺失（基线 `local_hash` 有值）且允许删除 → `DEC_ARCHIVE_REMOTE`；否则 `DEC_PULL_NEW`/`DEC_PULL_IMPORT`/`DEC_UNMATCHED_REMOTE`。
- 双端均无但有基线 → `DEC_ACK_DELETE`。
- `build_plan` 是纯函数，**改判定优先改这里**并补测试；决策常量在 `models.py`。
- `_apply_delete_protection`：删除数超过 `max(delete_protect_count, baseline_count * delete_protect_ratio)` 时把删除转成 `DEC_PROTECTED_DELETE`，避免整库误删。

冲突策略常量在 `models.py`：`CONFLICT_MANUAL`（默认，进冲突队列）、`KEEP_BOTH`、`KEEP_NEWER`、`KEEP_LARGER`、`SKIP`。

### 4.3 关键执行分支（`run`）

- 推送：`_local_tmp()` 惰性生成临时副本（只有确实要上传/比较的文件才复制），`upload_file(..., precomputed_hash=local_hash)`。
- 拉取新书：`_download_temp()` → `_import_new_book()` → `db.add_books([(mi, {fmt: path})])`（Calibre Add Books 后端；失败/旧 API 回退 `create_book_entry + add_format`）→ `summary.imported_ids.append(new_bid)` → 基线。**不要退回**只写 DB 不通知 GUI；完成刷新见 `_refresh_library_after_sync`。
- 拉取新格式/覆盖已有书：`db.add_format(book_id, fmt, stream, replace=True)`。
- 删除：`db.remove_formats({book_id: (fmt,)})`。
- 云端回收：`adapter.move(rel, .cfs-trash/<timestamp>/rel, overwrite=False)`；0.9.2 起 `NotFoundError` 视为云端已不存在，清残留基线并记 warning，不再 404 死循环。
- 基线写入/清理：`_save_synced_baseline`、`state.delete_baseline`；操作队列状态 `OP_DONE/FAILED/CONFLICT/SKIPPED`。
- Delta token 持久化：`used_delta && new_delta && 全库 && 未取消 && failed == 0` 才 `set_meta(scope,'delta_link',new_delta)`；`410` → `DeltaResetError` → 自动全量重扫。

### 4.4 快速判定与哈希

- `_known_remote_sha256(entry)`：只信 `extra['sha256'/'sha256Hash'/'SHA-256']` 或 64 位十六进制 ETag；**不**误认 WebDAV size 风格 ETag 或 S3 multipart ETag。
- OneDrive 用 `quickXorHash`（listing 免费带）；`QuickXorHasher` 纯 Python 实现（160 桶 / 循环左移 11）。大文件分片上传读的时候累加 quickXor，完成后与服务端比对，不一致重试。
- `trust_local_mtime`：基线有 `local_hash` 且 `size` 相同、Calibre `format_metadata.mtime` 与基线差 ≤2s → 复用基线 hash，不复制不读盘。外部程序保留 mtime 改内容会漏检；可关。
- `stream_to_file(resp, path, hasher=, resume_from=)`：写盘+哈希一次完成；续传时把已有前缀补进 hasher。
- `retry_call()`：按 `Retry-After`（HTTP date 也支持）和指数退避；`retry_statuses` 白名单；只对 `TransientError` 重试；永久/认证/not found 不重试。

### 4.5 适配器契约（`storage_base.StorageAdapter`）

方法（所有适配器实现）：`ensure_directory`, `list_recursive`, `download_file`, `upload_file`, `delete`, `move`, `test`；扩展能力：`download_file_and_hash`（OneDrive/WebDAV/Local/S3 都实现），`supports_delta/list_changes`（OneDrive）。`kind` 属性标识后端。未支持能力时引擎会回退旧路径。

错误映射（`storage_base`）：`StorageError` → `TransientError`（重试）/ `AuthError` / `NotFoundError` / `ConflictError` / `PermanentError`。适配器必须把网络错误归类到这些类型，否则重试/删除保护/冲突处理会失真。

各适配器要点：

| 适配器 | 关键优化/注意 |
|---|---|
| `HttpClient` (`storage_base`) | 按 `(scheme,host,port)` 复用连接；`PooledResponse.close()` 先回调归还 socket 再清空 `_fp`；异常环境降级 `urllib`。`get_http_client(name)` 注册表，关闭时 `close_http_clients()`。 |
| `OneDriveClient` | 三个池：`onedrive-graph` / `onedrive-identity` / `onedrive-xfer`；module 级 `_account_cache`（按 account_type/tenant/client_id/access_mode）存目录与 item id；OAuth token 轮换由 `_save_tokens`/`_persist_onedrive_token` 写回 prefs；`list_recursive` 默认 delta，失败回退 children BFS；`list_changes` 做增量并对 `410` 全量重置。 |
| `WebDAVClient` | 默认 `Depth: infinity` 递归，失败回退逐层 BFS；`_DIR_CACHE`（按 origin，上限 20000，`clear_dir_cache()`）；PUT 响应 ETag + `precomputed_hash`，不发 HEAD；`overwrite`/`If-Match`/`Overwrite: F` 兼容无 If-Match 的服务器；下载 Range 续传并处理残段截断。 |
| `LocalStorageAdapter` | 路径必须在 `root` 内；`_copy_and_hash` 写临时文件 + `copystat` + `os.replace`；无临时文件残留；`precomputed_hash` 可跳过重新读。 |
| `S3Client` | SigV4 签名的 payload SHA-256 依赖内容；`precomputed_hash` 复用快照 hash；连接池/重试/Range 续传；**UI 尚未提供添加 S3 方案**（`SchemeConfigDialog` 只列 onedrive/webdav/local）。 |

特性开关 `storage_base.FEATURE_DEFAULTS`：`webdav_depth_infinity`、`onedrive_delta_listing`、`trust_local_mtime`、`keep_alive`。由 `ui._apply_feature_switches()` 在每次 `build_engine` 前从当前 profile 推入；测试/回退可 `set_features({...})`。

---

## 5. 状态存储（`state_store.py`）

每个 Calibre 书库一个 SQLite：`default_state_db_path(library_id)`（文件名用 library id hash，位于 Calibre 配置目录的 plugins 下）。**不同书库不共享 DB；同一书库的多方案共享 DB，用 `scope` 列区分**。

表：

- `meta(scope,key,value,updated_at)`：如 `delta_link`。
- `sync_state(scope,rel_path,book_id,fmt,local_hash,local_mtime,local_size,remote_hash,remote_etag,remote_mtime,remote_size,remote_id,prev_sync_time)`：主键 `(scope,rel_path)`；`load_baselines()` 转 `BaselineEntry`。
- `conflicts(...scope,rel_path,...status,resolution)`：待人工/已处理冲突；`upsert_conflict` / `list_conflicts(scope,status='open')` / `resolve_conflict` / `delete_conflict`。
- `pending_ops(id,run_id,scope,rel_path,decision,book_id,fmt,reason,status,retries,last_error,updated_at)`：一次 run 的操作队列；`enqueue_plan`、`update_op_status`、`list_incomplete_ops(scope, limit)`、`clear_completed_ops(scope, keep_recent)`、`clear_incomplete_ops(scope)`。
- `sync_history(id,run_id,scope,target_type,direction,started_at,finished_at,uploaded,downloaded,...failed,cancelled,used_delta,errors_json)`：每次方案运行结束在 `run` 的 `finally` 里 `record_history`；失败/取消也记录。

注意/已知债务：当前每行 `commit()`（未做 run 级批量事务/索引），`pending_ops` 无去重；大库存在写放大，是后续 P1 优化点。修表结构时保留 `scope` 语义与旧库自动建表（`CREATE TABLE IF NOT EXISTS`）。

---

## 6. UI / 调度 / 进度（`ui.py` + `scheduler.py` + `taskbar_progress.py`）

### 6.1 工具栏动作（`CloudFormatSyncAction`）

- `action_spec = ('Cloud Format Sync', None, '<tooltip>', None)`；`popup_type = QToolButton.MenuButtonPopup`；`qaction.setMenu(self.menu)`。
- `qaction.triggered → sync_now()`：校验书库总开关 + 至少一个 active scheme；`start_background_sync(None, quiet=True, force_full_scan=False)`；不弹模态窗；状态栏提示；已有任务时自动排队补跑。
- `self.menu`（`_build_toolbar_menu`）：
  - `立即同步当前书库`
  - `当前方案摘要`（只读，`_menu_scheme_info`，每次 `aboutToShow → _refresh_toolbar_menu`）
  - `同步详情与日志…` → `show_dialog(tab_index=4)`
  - `冲突队列…` → tab 3
  - `当前书库同步方案与设置…` → tab 0
  - `账号设置（OneDrive / WebDAV）…` → tab 1
  - `各书库同步方案`（只读子菜单；`●` 当前书库）
- 右键书籍菜单「立即同步本书」→ `sync_selected_books_now()` → `start_background_sync(ids, quiet=False, force_full_scan=False)`。
- 书库切换 `library_changed(db)`：重新注册数据库监听、切换 StateStore、刷新状态列；**当前书库由 `gui.current_db.new_api.library_id` 动态决定**，没有任何需要手动选择的“全局书库”设置。
- `_get_val` / `_save_profile` 永远作用当前书库 profile；`_get_val` 对缺失键回退全局 prefs。`config.py` 的 `known_libraries` 由 `_register_current_library()` 自动登记。

### 6.2 `SyncDialog`（五页，tab index 固定）

| index | tab | 关键控件 / 方法 |
|---|---|---|
| 0 | 本库同步方案 | `_schemes`（当前库副本）、`schemes_table`、`lib_enabled_cb`、`_render_schemes`、`_add_scheme`、`_edit_scheme`、`_remove_scheme`；方向/删除/冲突策略控件；运行进度条/日志 |
| 1 | 账号设置 | 全局 `webdav_url/user/pass`、OneDrive `od_*` 控件、OAuth 设备码轮询 `poll_onedrive_authorization`、测试/断开 |
| 2 | 格式与规则 | `checks`（可用格式集合勾选）、`auto`、`auto_import_remote`、`format_folders`、`author_folders`、`trash_days`、`scan_interval`、`protect_count`、`protect_ratio`、同步状态列按钮、单书规则 |
| 3 | 冲突队列 | `conflict_table`（6 列，末列 scope）、`refresh_conflicts`、`_resolve_selected_conflict`；冲突按 `scope` 找对应方案 engine |
| 4 | 历史与队列 | `history_table`、`ops_table`、`refresh_history`、`_clear_incomplete_ops`；合并本库所有方案 scope |

`SyncDialog.save_silently()` 的顺序：全局账号/token → 本库策略 `_save_profile` → 本库方案 `save_current_schemes(_collect_schemes_from_table())` → `plugin.apply_settings()`。**任何新设置都必须在这里保存并加载回填**；`SchemeConfigDialog` 只管单个方案的 `backend/path/name/enabled`，切换后端时 `_on_backend_changed` 更新路径提示与浏览按钮可见性。

旧的 `ConfigWidget` 类仍留在 `config.py` 作为历史代码，但 `is_customizable()=False`，Calibre 不再展示它；不要恢复双入口，否则账号/方案会出现两套不同步的 UI。

### 6.3 调度器与进度

- `SyncScheduler(parent, sync_runner, debounce_ms=2000, job_manager=None, job_manager_getter=None)`。
- `start_sync(book_ids, quiet, force_full_scan) -> bool`：running 时把 ids/full 累积并入队列并返回 False；否则设置 `_running`、清空 `_cancel_event`（优先用 Calibre job.abort），`running_changed.emit(True)`，提交 Calibre job 或线程。
- **Calibre JobManager 属性名**：Calibre 9 `Main.initialize` 里是 `self.job_manager = JobManager()`。`ui.genesis` 先取 `gui.job_manager` 再回退 `gui.jobs`，并用 `job_manager_getter` 首次真正同步时延迟解析。Job 的 `job_func(notifications=None, abort=None, **kwargs)` 接收 Calibre 注入的关键字；`self._cancel_event = job.abort`。
- `ThreadedJob('cloud_format_sync', 'Cloud Format Sync · 同步电子书', job_func, (), {}, lambda _job: None, max_concurrent_count=1, killable=True)`。**不要把 `job_func` 定义成无参**。
- 单方案进度：`SyncEngine._emit(msg,current,total)` 原样发；总数只统计可执行项（不含 skipped）。多方案 `_execute_sync_worker` 把进度映射到 0..1000，每个方案占相同比例区间，消息前加 `[方案名] `。`scheduler._run_once` 再映射到 Calibre job 通知分数：`fraction = 0.15 + 0.85*cur/tot`；scan 消息映射 `本地 3% / 云端 8%`；`notifications.put((fraction,msg))`，ThreadedJob 在 `update()` 时变成 `percent=fraction*100`。
- 进度/失败/完成顺序：`finished.emit(summary)` → finally `running_changed.emit(False)`（都在 worker 线程发出，到 GUI 线程队列）。`_on_sync_finished` 先 `_refresh_library_after_sync(summary)`、`refresh_sync_status_column()`，再更新活动对话框/任务栏/状态栏。`_on_sync_failed` 类似。
- `rerun_requested` 在 worker 里发出，GUI 线程 `_start_queued_rerun` 启动 `book_ids` 非空的补跑；`_run_once` 结束时用 `cancel_evt.is_set()` 决定是否补跑（被取消不补）。
- `ui._finish_taskbar(state)`：`ok` → 100% 绿色 1.5s；`error` → 红色 5s；`paused` → 黄色 2.5s；`taskbar_epoch` 防止旧的清除定时器误清新任务。`TaskbarProgress.attach(self.gui)` 每次开始/进度/结束都重新取 HWND。Windows 之外或 COM 失败全部 no-op，不影响功能。
- `SyncScheduler.is_worker_thread()` 用于区分自己的 worker DB 事件（详见线程规则）。`apply_settings()` 只读全局 `debounce_ms` 与**当前库** `scan_interval_minutes` 配置周期定时器；切换书库时 `library_changed` 不会自动重配定时器——这是已知小缺口，可修。

---

## 7. 常见改动怎么做

| 目标 | 需要改/核对的地方 |
|---|---|
| 加一个新的存储后端 | ① 实现 `StorageAdapter` 接口（见 `local_storage.py` 模板）；② `config.BACKEND_LABELS`；③ `ui.build_adapter_and_root`；④ `SchemeConfigDialog` 的 backend 选项与 `_on_backend_changed` 提示/浏览按钮；⑤ `get_scheme_scope`（保持旧 scope 兼容）；⑥ 凭据全局 prefs（`config.py` 默认值、账号 tab）；⑦ `_library_scheme_summary`/`_scheme_label` 自动适配；⑧ mock 测试。 |
| 加一个同步策略/设置项 | ① `config.py` 默认值，若是书库级加进 `PROFILE_KEYS`；② `SyncEngine.__init__` / `_execute_sync_worker` 传入；③ `SyncDialog` 对应 tab 控件、读取保存（`save_silently`）和回填；④ 旧 profile 的兼容默认值；⑤ 文档+测试。 |
| 改导入行为/元数据 | `sync_engine._cloud_title_author`、`_build_import_metadata`、`_import_new_book`。当前：临时下载名是 `cfs-remote-xxxx`，TXT 的 Calibre 元数据读取会把它当标题，所以标题若等于临时 stem 或 `cfs-remote-*` 前缀就用原始云端文件名；`作者：/作者:` 后缀拆作者；`db.add_books` 保存。已有错误标题的旧条目不会自动改名。 |
| 改冲突判定 | `_local_possibly_changed` / `_remote_possibly_changed` / `_resolve_conflict_decision` / `build_plan` 的冲突分支；`CONFLICT_*` 常量；`SyncEngine.resolve_conflict_item`；`ui.SyncDialog` 冲突表列/按钮与 `scope` 关联。 |
| 改进度显示 | 引擎 `_emit(msg,cur,total)` → `_execute_sync_worker` 多方案映射 → `scheduler._run_once` notifications → `SyncDialog.on_progress/finish_progress`；Windows 任务栏 `taskbar_progress.py` + `ui._on_sync_progress/_finish_taskbar`。确保 `total>0` 时 `0<=cur<=total`，完成时最后值为 total。 |
| 改 UI 结构/菜单 | `CloudFormatSyncAction._build_toolbar_menu`、`show_dialog(tab_index=...)`；`SyncDialog.__init__` 的 `self._build_sync_tab()` / `_build_accounts_tab()` / `_build_rules_tab()` / `_build_conflicts_tab()` / `_build_history_tab()` 顺序决定 tab index；`refresh_conflicts` 里 `setTabText(3,...)`。新增 tab 后要同步菜单索引与 `refresh_*`。 |
| 改状态数据库 | `state_store.py` 的 `_init_schema` 用 `CREATE TABLE IF NOT EXISTS`，新增列要兼容旧 DB（`ALTER TABLE` 或容错迁移）；`SyncEngine.run` 内把新字段写入；`default_state_db_path` 不要随意改（旧基线位置）。 |
| 改 OAuth/账号 | `onedrive.py` 的 `begin_device_login/poll_device_login/_access_token/_save_tokens`；`ui` 的 `start_onedrive_authorization/poll_onedrive_authorization/disconnect_onedrive/_persist_onedrive_token`；`config._save_scope`/`SyncDialog.save_silently` 的凭据全局写入。 |
| 改性能 | 优先看 `storage_base.py`（池/重试/哈希/流），再看 `sync_engine._snapshot_local/_scan_remote/_download_temp/_local_tmp` 与各适配器。特性开关必须保留可关（便于服务器兼容回退）；改动时不要破坏“单趟读盘/预先计算哈希复用”。 |

---

## 8. 安装与使用

1. 安装：`dist/Cloud_Format_Sync_0.9.8.zip` → Calibre → 首选项 → 插件 → 从文件加载插件 → 重启。
2. **首次配置**：工具栏 `Cloud Format Sync` 右侧下拉箭头：
   - `账号设置（OneDrive / WebDAV）…`：全局账号、OneDrive 设备码授权（或自定义 Entra 客户端 ID）、WebDAV 服务器/用户名/密码。
   - `当前书库同步方案与设置…` → 第一页「本库同步方案」：可添加 OneDrive / WebDAV / 本地目录方案；一个书库可同时勾选多个；策略（方向/删除/冲突）在下方选择；第三页「格式与规则」勾选格式、自动同步等；点击底部「保存设置」。
3. **日常同步**：单击工具栏 `Cloud Format Sync` 立即同步当前书库（不弹窗）。进度在 Calibre 右下角 Jobs 按钮/任务列表和 Windows 任务栏按钮；取消按钮同步取消。
4. **详细内容**：下拉菜单「同步详情与日志…」「冲突队列…」；各方案状态/历史按 `scope` 合并显示。
5. 旧 0.9.x 配置会自动派生一个 legacy 方案，原有同步基线、deltaLink 和 scope 继续有效。

---

## 9. 已知限制与后续可优化点

- **没有真实账号的自动化测试**：仓库内容不含凭据；OneDrive/WebDAV 的真实行为需要在用户环境验证。`README.txt`/开发环境中的 mock 测试覆盖连接池、WebDAV、OneDrive、本地、同步引擎与方案配置。
- **S3**：适配器代码存在且有 `download_file_and_hash`，但 UI 的「添加方案」暂只列 OneDrive/WebDAV/本地；S3 没有专门 mock 覆盖。
- **性能待办**：`state_store` 逐行 `commit`、无索引、`pending_ops` 无去重；多方案顺序执行未并发；OneDrive 分片大小仍按约 20 片；大数据量首次同步的 CPU/哈希开销可继续优化。
- **UI 待办**：`library_changed` 时若同步窗口正打开（模态一般不会切库），方案页不自动重绘；`scan_interval_minutes` 在切库时未重配 `scheduler.configure`；旧 `ConfigWidget` 代码仍在但已禁用（`is_customizable=False`）。
- **Windows 任务栏**仅 Windows 有效；Calibre Jobs 是主进度显示。
- **`trust_local_mtime`** 的 ±2s 快速路径可能漏检“保留 mtime 的改内容”；可在 profile 里关掉 `trust_local_mtime`（当前 UI 旧开关在 ConfigWidget，已隐藏——若需要恢复该 UI，加到「格式与规则」并写入 `_save_profile`）。
- 旧版已导入的错误标题/文件名不会自动迁移；需删除重新导入。
- 仓库历史上使用过 `cfs-p0` / `cfs-p0-tests` 作为本地工作目录名；GitHub 仓库当前以 `Cloud-Format-Sync` 为根，二者源码等价。

---

## 10. 版本与发布

- 当前 `__init__.py` 的 `version = (0, 9, 8)`，`author = 'qishan'`。
- 发布前检查：语法门（Python 3.10/3.11/3.12 AST 兼容）、mock 测试全绿、`dist/Cloud_Format_Sync_0.9.8.zip` 与根目录源码一致、README/README.txt 更新、版本号与 git tag/commit 对应。
- 完整历次变更见 `README.txt`（0.7.0 基础能力 → 0.9.0 分书库/详细设置 → 0.9.1 性能 → 0.9.2 导入显示/404 修复 → 0.9.3 导入命名/进度/任务栏 → 0.9.4–0.9.5 Calibre Jobs（修正 `job_manager`）→ 0.9.6 工具栏立即同步+下拉菜单 → 0.9.7 账号/书库方案分离+多方案 → 0.9.8 WebDAV 下载流补上 Basic 认证头，修复真实服务器 HTTP 401）。
