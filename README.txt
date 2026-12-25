Cloud Format Sync 0.9.8 · 完整三方云端同步引擎升级说明
==================================================

零、0.9.8 修复：WebDAV 下载 HTTP 401
1. 根因：0.9.1 把 WebDAV 下载改成流式读取后，WebDAVClient._open_stream 直接走
   HttpClient.request('GET', ...)（为了拿到流做 Range 续传与边下边哈希），这条路径
   绕过了 _request()，只带了 Range，没有带 Authorization。于是 PROPFIND/PUT 认证正常，
   但真实 WebDAV 服务器（坚果云等）对匿名 GET 返回 HTTP 401。所有 remote-only/远端已修改
   需要下载的项都会失败，出现“WebDAV 下载认证失败：HTTP 401”。
2. 修复：_open_stream 自己调用 _auth_header() 并在有用户名/密码时加 Basic Authorization
   头；首次 GET 与断点续传的 Range GET 都走这一路径。下载认证失败的错误提示保留。
3. 回归：tests/test_webdav.py 的 mock 增加 EXPECT_USER 场景——正确密码带认证头下载成功，
   错误密码 GET 抛 AuthError（覆盖 PROPFIND/PUT/GET 三类请求的认证一致性）。

零、0.9.7 更新：账号设置 / 书库方案分离，一个书库可同时启用多个存储方案
1. 修复「储存后端选择后下面选项不自动变」：
   - 旧的「全局与分书库默认设置」页已从 Calibre 插件齿轮入口移除（is_customizable=False），
     避免两套设置互相覆盖；所有设置在工具栏下拉菜单打开的窗口里。
   - 添加/编辑存储方案时，后端下拉（OneDrive / WebDAV / 本地云盘）一变化就更新路径标签、
     placeholder、提示文字与「浏览…」按钮可见性（本地才显示浏览）。
2. 设置窗口重排为 5 页：本库同步方案（第1页，自动对应当前打开的书库）、账号设置（第2页，
   全局）、格式与规则、冲突队列、历史与队列。
   - 账号设置：WebDAV 服务器/用户名/密码、OneDrive 账号类型/租户/访问模式/客户端 ID/
     OAuth 连接与令牌 —— 全部全局，只此一处；远程目录不再放在账号里。
   - 本库同步方案：当前书库的「启用同步」总开关 + 存储方案表格（启用勾选/名称/后端/路径），
     可 添加… / 编辑… / 删除。一个书库可以添加多个方案并同时勾选启用。
     切换 Calibre 书库后重新打开本窗口，方案页自动显示新书库的配置；对任意书库方案互不影响。
     同步策略（方向/删除/冲突/格式/自动同步等）仍在书库级，对该库所有启用方案生效。
3. 数据模型：library_profiles[library_id]['storage_schemes'] = [
      {'id','name','backend':'onedrive'|'webdav'|'local'|'s3','path','enabled'}, ...
    ]。旧 0.9.x 配置没有该字段时自动从 target_type/destination/onedrive_path/webdav_path
   派生出一个 legacy 方案，旧 scope 字符串与同步基线保持不变，无需迁移。
4. 多方案同步：工具栏立即同步 / 同步整个书库 / 自动同步 都遍历当前书库所有已启用方案
   （书库总开关打开且方案 enabled=True），每个方案用自己的 state scope 独立算基线、冲突、
   历史与 delta；一个方案抛错只记该方案失败，其他方案继续。汇总计数/错误/警告到一次任务，
   进度条按方案均分（0..1000），每段消息前加方案名。
5. 冲突队列、历史与队列、书库「同步状态」列都会合并当前书库所有方案的 scope；冲突处理按
   该冲突记录自己的 scope 找到对应方案引擎。
6. 工具栏下拉菜单：「当前书库同步方案与设置…」→本库方案页；「账号设置（OneDrive / WebDAV）…」
   →账号页；「同步详情与日志…」「冲突队列…」分别定位到历史/冲突页；各书库方案摘要也显示
   每个方案启用勾选状态，能看出同一书库同时启用了哪些方案。

零、0.9.6 更新：工具栏点击立即同步 + 下拉详情/设置 + 分书库同步方案
1. 工具栏按钮改为「单击立即同步当前书库」：
   - 不再弹同步窗口；按当前书库自己的 profile 直接提交后台同步，不弹模态结果框，
     仅在 Calibre 状态栏显示开始/完成/失败提示，进度显示在 Calibre Jobs 任务列表和
     Windows 任务栏。已有任务在跑时会自动排队补跑一次当前书库。
2. 工具栏按钮右侧下拉菜单（InterfaceAction popup_type = MenuButtonPopup + qaction.setMenu）：
   - 立即同步当前书库
   - 当前方案摘要（只读：启用状态、目标、方向、格式）
   - 同步详情与日志…（打开同步窗口的历史页）
   - 冲突队列…（打开冲突页）
   - 当前书库同步方案与设置…（打开同步设置页）
   - 全局 / 分书库默认设置…（打开 Calibre 插件配置页）
   - 各书库同步方案子菜单：只读列出 known_libraries 里每个书库各自的方案摘要，● 标记当前
     书库；要编辑某书库，切换到该书库后用它的工具栏按钮即可。
3. 分书库配置：沿用 library_profiles（按 library_id 持久化的 target/path/selected_formats/
   sync_direction/delete_policy/conflict_policy/auto 等）。每次单击立即同步都重新读取当前
   书库自己的 profile，不同书库互不覆盖；凭证/端点仍全局共享。

零、0.9.5 修复：0.9.4 的 Calibre 任务没出现
1. 根因：Calibre 9 主窗口的 JobManager 属性名是 `gui.job_manager`，旧示例/部分插件里
   才叫 `gui.jobs`。0.9.4 只读 `gui.jobs` 得到 None，于是每次都静默回退到自建线程，
   Calibre 右下角 Jobs 按钮/任务列表自然没有任务，也没有百分比。
2. 修复：`SyncScheduler` 兼容两者（先 `job_manager` 再 `jobs`），并新增延迟解析 getter，
   在真正开始同步时再取一次，避免 genesis 时机过早也取不到。现在同步会出现在
   Calibre 的 Jobs 列表（描述 `Cloud Format Sync · 同步电子书`，带百分比/状态文本，
   Kill 会中止同步）。
3. 同时加固 Windows 任务栏进度：每次开始/进度/结束都重新 attach 当前主窗口 HWND，
   避免插件初始化时窗口句柄未就绪或之后变化导致 ITaskbarList3 画到了旧句柄上。
   （Calibre 任务列表是主要修复；任务栏进度仍作为附加显示。）

零、0.9.4 更新：同步任务接入 Calibre 自带 Jobs（任务）系统
1. 每次同步现在作为一个真正的 Calibre ThreadedJob 提交到 gui.jobs：
   - Calibre 右下角 Jobs 按钮/任务列表会出现「Cloud Format Sync · 同步电子书」，
     显示进度百分比和当前状态文本，和其他 Calibre 任务（转换、抓取等）一起管理。
   - 进度映射：扫描本地约 3%、扫描云端约 8%、处理阶段 15%→99%（按实际可执行项
     比例），任务返回后由 Calibre 自身置 100%。
   - Calibre 任务列表里的 Kill/停止会设置同一个 job.abort（同步引擎的 cancel_event），
     等价于点插件里的「取消同步」；停止后不会触发排队补跑。
   - 若运行环境没有 gui.jobs 或 API 不兼容，自动回退到原来的后台线程，不影响同步。
2. 0.9.3 的 Windows 任务栏进度（ITaskbarList3）保留并继续生效；现在 Calibre 任务列表
   与 Windows 任务栏按钮两处都有进度。

零、0.9.3 修复（导入命名、进度、Windows 任务栏）
1. 自动导入改走 Calibre 自己的「添加书籍」后端 Cache.add_books(mi, {fmt: path})：
   - 书籍条目、格式复制、库内文件夹/文件名（按 title + authors）全部由 Calibre 的
     add_books/add_format 生成，并沿用添加书籍的 hooks 与 post-add 插件；旧版 API 或
     测试替身会自动回退到 create_book_entry + add_format。
2. 修复导入书名变成 cfs-remote-xxxx / 未知：
   - 根因：下载先落到随机临时文件 cfs-remote-xxxx.txt，Calibre 的 TXT 元数据读取把
     临时文件名当成了标题，旧逻辑只在标题为空时才回退到云端文件名。
   - 修复：标题若等于临时文件名或以 cfs-remote- 开头，一律改用原始云端文件名
     （去掉 [Calibre-N] 后缀）；另从「书名 作者：某人」/「《书名》作者：某人」中
     拆出真实书名和作者，未知作者也用该回退值。嵌入元数据正常的 EPUB 保持原样。
   - 旧版本已导入的错误标题不会自动改名，请删除测试书后重新同步验证。
3. 修复进度条：
   - 总数只统计真正要传输/处理的项（跳过未变化项），编号不再因 skipped 跳号；
     取消/失败/完成后进度条和文案都会进入明确的终态，不再卡在“正在处理 …”。
4. Windows 任务栏进度：
   - 新增 taskbar_progress.py（纯 ctypes 调 ITaskbarList3，不使用 QtWinExtras）：
     扫描/比对阶段为不确定滚动条，处理阶段显示真实百分比，完成、失败、取消分别
     短暂显示绿色/红色/黄色后自动清除；后台静默同步同样生效。
   - 仅 Windows 生效，非 Windows 或 shell 不可用时自动静默降级，不影响同步。

零、0.9.2 修复（真实账号测试反馈）
1. 自动导入的云端新书立即显示：
   - 根因：同步工作在后台线程调用 Calibre DB API 写入 metadata.db 成功，但 Qt 书库模型
     没有收到「新增了 N 行」的模型信号，必须切换书库或重启 Calibre 才刷新出来。
   - 修复：SyncSummary 记录新书 ID（imported_ids）；同步结束信号回到 GUI 线程后，
     在 _on_sync_finished 中调用书库 model.refresh() + count_changed() 并刷新封面浏览器，
     自动导入、下载新格式、删除本地格式后都立即刷新列表。__init__.py 升至 0.9.2。
2. 后台同步触发的数据库事件不再从工作线程操作 Qt：
   - worker 导入书籍会触发 book_created；原监听器在 worker 线程直接调 QTimer.start /
     Qt 模型 refresh_ids（Qt 会警告并丢弃 Timer）。现在非 GUI 线程的事件通过
     database_event_received 信号排队回主线程；同步运行期间由本次同步自己产生的
     DB 事件由 _on_sync_finished 统一收尾，避免自己触发自己。
3. 排队补跑不再丢失 book_ids：SyncScheduler 用 rerun_requested 信号从工作线程通知
   GUI 线程发起补跑，并保留运行期间累积的 book_ids（原来会在 worker 线程
   QTimer.singleShot 且传空列表，补跑无效）。
4. 清理残留 delta 基线，消除每次同步都报 OneDrive 404 的问题：
   - 日志症状：局外人 L’étranger [Calibre-1].mobi 连续每轮 failed=1，
     errors 为 OneDrive HTTP 404 itemNotFound（archive_remote）。
   - 根因：0.6→0.9 迁移的基线没有 remote_id；delta 视图从基线重建时把已不存在的
     旧文件当成仍在云端，每轮尝试 MOVE 到 .cfs-trash 都 404，失败又阻止 deltaLink 前进。
   - 修复：archive_remote 遇到 NotFoundError 视为云端已不存在，记录 warning、
     删除残留基线并把操作标为 done；运行不再失败，delta token 可以正常推进。

一、0.9.1 性能与可靠性优化（P0，全部为向后兼容改动，无需迁移配置）
1. 持久连接池（storage_base.HttpClient）：
   - WebDAV / OneDrive / S3 / 本地云盘的请求复用同一 TCP+TLS 连接，按主机分组、空闲自动回收，
     线程安全（每个后台线程各自持有连接），失败自动降级为一次性连接。
   - 实测：20 个小文件上传从 41 次请求 / 41 条新建连接降到 20 次请求 / 0 条新建连接。
2. 目录一次列全（WebDAV）：
   - 默认使用 `PROPFIND Depth: infinity` 一次取回整棵树（坚果云等不支持的服务器自动回退逐层 Depth:1）。
   - 实测：220 个节点的库，列表从 62 次 PROPFIND 降到 1 次；连接数从 22 降到 1。
3. 目录/文件 ID 缓存跨调用存活（WebDAV 目录缓存、OneDrive item 缓存改为按账号键控的模块级缓存）：
   - 修复每次新建适配器实例都丢失缓存、导致每个上传重新按段解析父目录的问题。
   - OneDrive `delete` 由 2 次请求降为 1 次，`move` 由 4 次降为 1 次。
4. OneDrive 列目录改用 Delta API（`list_recursive` 走一次 delta 查询 + 分页），失败自动回退原子目录遍历。
5. 每个文件字节只读一遍、只哈希一遍：
   - 上传：本地快照与上传共用同一次哈希（`precomputed_hash`），不再出现「快照一次 + 上传再读一次」。
   - OneDrive 大文件分片上传在同一次顺序读取里顺带算出 quickXorHash，并用服务端返回的
     quickXorHash 做内容校验（不再整文件二次读盘算 SHA-256）。
   - 下载：`download_file_and_hash` 边写边算摘要，替代「下载完再整文件哈希」。
   - 本地云盘：上传由「先 copy2 再整文件 sha256」改为「复制的同一趟流式读取算哈希」。
6. 本地未变文件短路（借鉴 rsync 的 size + mtime 规则）：
   - 基线里已有哈希，且 calibre 报告的 size/mtime 未变（±2 秒）时，跳过临时文件复制与哈希。
   - 实测（40 本书 × 2 格式）：第二次无变化同步 0 次磁盘复制、0 次哈希、0 次上传。
   - 注意：若外部程序改内容但保留 mtime，仍会漏检；可在设置里关掉该开关。
7. 冲突快速判定：远端列表已带 sha256（S3 单部 ETag / WebDAV 自报哈希）时直接判定为伪冲突，
   不再为了验证而整本下载。
8. 断点续传与取消真正生效：
   - WebDAV / OneDrive / S3 下载中途断开会在同一次调用内带 `Range` 续传，不再从头重来；
     重试前会先把上次的残段截断，避免追加写把文件拼坏。
   - WebDAV `_request` 之前没有把 `cancel_event` 传进 `retry_call`，取消只在两次请求之间生效，已修复；
     上传/下载/删除/移动现在都能秒级响应「取消同步」。
9. 条件写与真 ETag：不支持 `If-Match` 的服务器（坚果云）不再无条件覆盖，改为
   PROPFIND 取 ETag + 一次性 `Overwrite: F` 回退路径；解析出的真 ETag 会存进基线用于下次比对。
10. 重试更省：`retry_call` 现在按 `Retry-After` 与指数退避等待，并支持 `retry_statuses` 白名单，
    429/5xx 之外不再无谓等待。
11. 新增 4 个可按书库开关的性能特性（首选项 → 插件 → Cloud Format Sync → 「同步性能（0.9.1）」）：
    - 复用网络连接（keep_alive）、WebDAV 一次性递归列举（Depth: infinity）、
      OneDrive Delta 列目录、本地未变文件跳过哈希（trust_local_mtime）。
    - 全部默认开启；关掉即回到 0.9.0 的行为，便于排查奇怪服务器。
12. 兼容性：仍然只用 Python 标准库 + calibre 原生 API，无第三方依赖；已通过 Python 3.10 / 3.11 / 3.12
    语法门（ast feature_version）检查；已用 5 组本地 mock 服务器测试（连接池 / WebDAV / OneDrive /
    本地云盘 / 同步引擎），全部通过。

一、0.9.0 新功能（详细设置入插件页 + 分书库同步）
1. 详细设置已完整放入 Calibre 插件配置界面（首选项 → 插件 → Cloud Format Sync → 自定义插件）：
   - 可直接编辑全局默认配置或任意已打开过的书库配置。
   - 包含存储后端（本地云盘 / WebDAV / OneDrive）、目录、同步方向、删除与冲突策略、格式列表、自动同步、自动导入、回收站天数、定时扫描和删除保护阈值。
2. 支持分书库独立同步配置（library_profiles）：
   - 每个 Calibre 书库（按 library_id）拥有独立配置：启用/禁用、后端、远程目录、格式、策略和单书规则。
   - OneDrive / WebDAV 账号凭证全局共享，只需登录一次即可给不同书库指定不同云端目录。
   - 工具栏同步窗口顶部横幅显示当前书库名，并提供「为此书库启用同步」开关。

二、0.8.0 新功能与 UI 优化
1. 云盘任意文件名自动导入本地书库（默认开启，可在「格式与规则」中开关）：
   - 不再要求文件名包含 [Calibre-ID]；只要格式扩展名符合所选同步格式，云端任意命名的电子书（如 三体.epub、dune.pdf）都会自动提取元数据（或回退使用文件名与上级目录名）导入本地书库。
   - 同步基线会自动绑定 (book_id, fmt) 与原始云端路径，后续双向同步不会重复上传副本。
2. 书库列表「同步状态」自定义列（#cfs_sync_status）：
   - 在「格式与规则 → 书库列表「同步状态」列与右键菜单」点击「创建 / 刷新同步状态列」即可一键创建（首次创建后重启 Calibre 显示）。
   - 自动更新书籍状态：已同步 / 待同步 / 有冲突 / 同步失败 / 已排除 / 未同步。
3. 右键书籍菜单「立即同步本书」：
   - 在书库列表中右键选中任意书籍，可直接点击「立即同步本书 (Cloud Format Sync)」触发后台单书同步。
4. 设置界面 UI 优化：
   - 新增顶部状态摘要横幅、卡片化分组边框、主操作按钮高亮，并将「同步与状态」「格式与规则」改为可滚动视图，小屏笔记本更清晰易用。
5. OneDrive remote_id 缓存：
   - Delta API / 目录扫描缓存文件 remote_id，下载时优先按 item ID 拉取，避免特殊字符路径导致的 404。

二、0.7.2 修复与更新
- 修复 OneDrive 上传（尤其是 >= 4 MiB 分片上传 createUploadSession 与含中文/重音/弯引号/方括号文件名）在 App Folder 模式下可能返回 HTTP 404 itemNotFound 的问题：改为先按段解析并缓存父目录 item ID，再通过 /me/drive/items/{parent_id}:/{filename}:/content 或 :/createUploadSession 上传。
- 收紧路径段 URL 编码（safe='-_.~'），避免特殊字符导致 Microsoft Graph OData 路由解析失败。

二、0.7.1 更新内容（对齐 Obsidian OneDrive Sync 授权与上传模型）
1. OneDrive OAuth 2.0 Device Code Flow 完整升级（onedrive.py / ui.py）：
   - 支持账户类型：个人账号（consumers）、工作/学校账号（organizations）、指定租户（<tenantId>）。
   - 支持访问模式：应用专属目录（app-folder，推荐，仅个人账号可用）与完整网盘访问（full-access，工作/学校账号自动使用）。
   - 内置公共客户端 ID（参考您提供的 Obsidian OneDrive Sync 插件）供个人账号开箱即用；同时提供「使用自定义客户端 ID」开关（工作/学校及租户账号必须填写自己的 Entra 应用注册 ID）。
   - 授权面板新增「复制验证链接」「复制设备码」「打开浏览器」「取消授权」按钮。
   - 新增 Entra 常见错误码中文映射（AADSTS53003、AADSTS700016、AADSTS65001、AADSTS90094、AADSTS50020、AADSTS90072）。
   - 身份配置变更保护：修改账户类型、租户 ID、访问模式或生效客户端 ID 时自动清除旧令牌并提示重新连接。
   - 修复 Microsoft Graph App Folder 创建子目录兼容性（通过 approot item ID 而非 /special/approot/children）。
   - 动态 320 KiB 对齐分片上传（目标 20 片，范围 320 KiB–60 MiB），支持 nextExpectedRanges 断点续传。

二、0.7.0 基础能力（全部保留）
1. 统一三方同步引擎（sync_engine.py）：
   - 基于 local / prevSync / remote 三方状态比较，准确区分新增、修改、删除与冲突。
   - 本地云盘、WebDAV、OneDrive 全部接入同一套存储适配器接口（StorageAdapter），不再将本地云盘当作简单复制。
   - 保留现有 s3.py 适配器代码并完成接口封装，第一阶段 UI 默认隐藏。
2. 同步方向与删除策略解耦：
   - 同步方向：双向同步 / 仅从云端拉取 / 仅向云端推送。
   - 删除策略：不传播删除 / 安全同步删除（云端移入 .cfs-trash 回收站）/ 同步两端删除（保留云端回收站）。
3. 冲突策略与人工冲突队列（面向 EPUB/PDF 等二进制文件，不做文本合并）：
   - 暂停并加入冲突队列（人工处理）
   - 保留双方版本（生成带时间戳的冲突副本）
   - 保留较新版本（mtime）
   - 保留较大版本（size）
   - 跳过不覆盖（记录冲突）
4. SQLite 状态持久化（state_store.py）：
   - 按书库保存基线记录（sync_state）、未解决冲突队列（conflicts）、持久化操作队列（pending_ops）、同步历史（sync_history）与 OneDrive deltaLink（meta）。
   - 自动迁移 0.6.0 版 prefs['sync_state'] 旧基线数据。
5. OneDrive Token 与 Delta 机制：
   - Refresh Token 自动刷新（提前 120 秒缓冲）、轮换后立即持久化、threading.Lock 单飞防并发刷新。
   - Microsoft Graph Delta API 与 deltaLink 持久化/恢复（410 过期自动回退全量重扫）。
6. WebDAV 增强（webdav.py）：
   - 默认坚果云地址 https://dav.jianguoyun.com/dav/，目录 Apps/books。
   - 递归 PROPFIND 遍历获取 ETag、mtime、size，失败指数退避重试，支持临时文件上传 + MOVE 原子替换（不支持 MOVE 覆盖的服务器自动回退直传 PUT）。
7. 后台线程调度与删除保护（scheduler.py）：
   - Calibre 书库事件监听防抖合并 + 定时后台扫描 + 单飞防重入锁。
   - 所有网络与文件哈希操作均在后台线程执行，不阻塞 Calibre UI 线程，支持实时进度条与取消同步。
   - 书库切换时自动解绑旧监听器并绑定新书库。
   - 删除保护熔断：当单次计划删除超过阈值（默认 20 个或 30%）时自动拦截并转入冲突队列。

三、安装与升级步骤
1. 在 Calibre 中打开「首选项 → 插件 → 从文件加载插件」。
2. 选择 Cloud_Format_Sync_0.9.8.zip 并重启 Calibre（覆盖安装 0.9.7 即可）。
3. 打开工具栏「Cloud Format Sync」，在「同步与状态」与「格式与规则」中确认配置并点击「保存设置」。
4. 若使用个人 OneDrive 账号，可直接点击「连接账号」使用默认配置；若使用工作/学校账号或准备公开发布，请勾选自定义并填写您在 Microsoft Entra 注册的公共客户端应用 ID。

四、注意
- 插件基于 Python 标准库与 Calibre 原生 Qt/DB API 实现，无第三方依赖。
- 内置 OneDrive 客户端 ID 来自参考开源插件，仅适合个人测试使用；如需长期稳定或公开发行，请注册并使用您自己的 Microsoft Entra 应用 ID。
- 真实环境（如个人 OneDrive 账号与坚果云账号）请在安装后先用小书库执行「测试连接」与首次同步验证。
