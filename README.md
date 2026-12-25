# Cloud Format Sync for Calibre

**作者：qishan**

一个 Calibre 插件：把书库中的电子书格式在本地与云端之间做三方同步（`本地 / 上次基线 / 云端`），支持同时绑定多个存储方案。

## 功能

- **三种存储后端**：OneDrive（OAuth Device Code + Delta API）、WebDAV（坚果云/Nextcloud 等）、本地云盘目录（OneDrive / Dropbox 等桌面客户端目录）；S3 适配器代码保留。
- **分书库、多存储方案**：不同 Calibre 书库有各自的同步方案；同一个书库可同时启用多个方案（例如 OneDrive + WebDAV），依次执行并汇总进度。
- **账号与方案分离**：OneDrive/WebDAV 账号与授权全局配置一次；每个书库只保存后端 + 路径 + 启用状态。
- **工具栏交互**：单击工具栏按钮立即同步当前书库；右侧下拉菜单打开同步详情/日志、冲突队列、本库同步方案、全局账号设置，并预览各书库方案。
- **进度显示**：同步作为 Calibre 自带 `ThreadedJob` 运行在 Jobs 任务列表（含百分比与状态）；Windows 任务栏按钮同步显示进度；可取消/停止。
- **三方同步能力**：同步方向（双向/仅拉取/仅推送）、删除策略、冲突策略、删除保护、自动同步、定时扫描、自动导入云端新书、按格式/作者分目录、单书规则、同步状态列与右键「立即同步本书」。
- **性能**：HTTP keep-alive 连接池、OneDrive Delta 列举、WebDAV 递归列目录、quickXor 校验、本地未变文件按大小+mtime 跳过、边传边算哈希、断点续传、本地/云端内容单趟读写。详细说明见 `README.txt`。

## 安装

1. 从 `dist/Cloud_Format_Sync_0.9.7.zip` 下载插件包。
2. Calibre → 首选项 → 插件 → 从文件加载插件，选择该 zip，重启 Calibre。
3. 工具栏出现 `Cloud Format Sync` 动作。

## 使用

- **单击工具栏 Cloud Format Sync**：立即用当前书库自己的存储方案同步，不弹模态窗口；进度在 Calibre 右下角 Jobs 任务列表和 Windows 任务栏。
- **点击右侧下拉箭头**：
  - `同步详情与日志…`
  - `冲突队列…`
  - `当前书库同步方案与设置…`：当前书库的方案列表（可添加 OneDrive / WebDAV / 本地目录，多个方案同时勾选启用）、同步策略、格式与规则。
  - `账号设置（OneDrive / WebDAV）…`：全局账号、令牌与服务器设置。
  - `各书库同步方案`：只读概览每个书库启用了哪些方案。
- 切换 Calibre 书库后，打开「本库同步方案」会自动显示新书库的配置。

首次使用建议：先在「账号设置」完成 OneDrive 授权或填写 WebDAV 凭据，再到「本库同步方案」添加方案（会自动带出旧版配置迁移的方案）→ 保存 → 小书库测试连接与首次同步。

## 仓库结构

- 根目录：Calibre 插件源码（`__init__.py`、`ui.py`、`sync_engine.py`、`onedrive.py`、`webdav.py`、`local_storage.py`、`s3.py`、`storage_base.py`、`state_store.py`、`scheduler.py`、`taskbar_progress.py`、`config.py`、`models.py`）。
- `dist/Cloud_Format_Sync_0.9.7.zip`：可直接安装的插件发布包。
- `README.txt`：完整版本历史与功能/性能说明。

## 安全提示

- 仓库不包含任何真实账号令牌、密码或同步数据。
- OneDrive OAuth 令牌 / WebDAV 凭据保存在本机 Calibre 配置目录，请勿提交自己的 `cloud_format_sync.json`。
- 内置 OneDrive 客户端 ID 仅适合个人测试；公开发行或长期使用请注册并使用自己的 Microsoft Entra 应用 ID。
