# WinFTPx v4 — Windows ↔ Android FTP 传输工具

开源协议：MIT（见 `LICENSE`）。欢迎提 Issue 和 PR，见 `CONTRIBUTING.md`。

从原来的单文件 `winftpx_8_kc4g.py`（3256 行）拆分成的正式项目。
功能不变：局域网多设备 FTP 上传 / 下载、队列、历史、深浅主题。

## v4 新增（这一版：局域网扫描 + 暂停续传 + 重命名 + 图标 + 粘贴）

- **局域网 FTP 扫描**：设备面板点“扫描局域网 FTP”，默认扫本机所在网段
  （取不到回落 `192.168.101.0/24`），1–255 并发扫，先扫 2121 再扫 21；
  光端口通不算，必须读到 FTP 的 220 问候才算一台；扫到一台立刻进列表，
  不用等扫完，扫完自动保存；可取消。
- **单任务暂停 / 继续**：队列右键可暂停正在传的任务，回来从断点接着传，
  上传和下载都支持；队列头还有“全部暂停”“全部继续”；暂停不消耗重试次数，
  不记历史；进度列保留已传字节。
- **远程重命名**：远程列表右键，文件和文件夹都能改名（RNFR/RNTO），
  失败显示服务器原文。
- **文件类型图标**（Qt 版）：队列和远程列表按扩展名显示图标。
- **Ctrl+V 粘贴添加**（Qt 版）：资源管理器里复制好文件/文件夹，回来按
  Ctrl+V 就进队列，文件夹保留目录结构；焦点在搜索框里时不劫持。
- **记住每台设备的上次远程目录**：切到哪台设备，远程列表就回到上次看的
  那个文件夹；目录被删了自动回根目录。

测试：`tests/test_v4_core.py` 15/15（假 FTP + 本地 220 服务器：扫描、
重命名、暂停/继续含断点续传偏移）；Qt 冒烟 32 项、Tk 冒烟 37 项通过。

## v3 改了什么（这一版：点选重做 + 文件夹传输 + 全项目审计重搞）

### 1. 点选重做：不用再点那个小勾
- **点整行就能选**：队列、远程列表、设备行，点行上任何位置都切换勾选，
  勾选框只是其中一个入口；勾选框本身也做大了（Qt 22px、行高 36px）。
- **选中 ≠ 已勾选**：以前点亮的行看起来像选了，实际不传；现在已勾选的行
  整行有底色，顶部状态栏还显示“已勾选 N 个文件”。
- **键盘**：空格切换当前行、Ctrl+A 勾选所有看得见的行、Delete 移除已勾选的
  队列项；表头点第 0 列可全选/全不选（三态）。
- **刷新不再丢勾选**：远程刷新、编辑设备后重建设备列表，之前勾好的都保留；
  搜索后点“全选”只选看得见的行。
- **设备行**：Qt 用自定义行组件（复选框 + 名称/地址/状态），行点击只切换
  该复选框；取消勾选一台设备不再把它反向设为当前设备；右键可“设为当前设备”。
- **Tk**：行点击先选中行再切换勾选，Shift/Ctrl 多选保留；双击不再切换两次；
  设备行也能整行点；跨线程通知的唤醒 bug 已修（之前工作线程的通知可能
  永久丢在队列里）。

### 2. 文件夹传输：保留目录结构
- **上传文件夹**：新增“添加文件夹”按钮，拖文件夹也一样；
  `照片/2026/IMG_001.jpg` 传过去还是 `照片/2026/IMG_001.jpg`，
  远程自动建目录，不再全部扁平化堆在根目录。
- **远程文件夹导航**：双击文件夹是进入（面包屑 + 返回上级），
  不再一双击就下载；右键可下载整个文件夹，本地按同样结构落盘。
- **远程文件操作**：右键删除（确认；非空文件夹拒绝并显示服务器原文）、
  新建文件夹、复制远程路径。
- **重名冲突策略**：设置里可改 重命名 / 覆盖 / 跳过（默认重命名）；
  跳过时队列里标“已跳过”，不当失败。

### 3. 核心：审计出的 P0/P1 全部修了
- 上传改名不再竞态：rename 前再查一次，撞名换新名重试，不静默覆盖；
- 取消不再卡死：传输不再全程占连接锁，取消可立即打断阻塞的传输，
  取消后先重连再清理，不留失同步的控制连接；
- 下载续传回退删对临时文件；并发下载同名文件不再互相写坏；
  工作线程回调抛错不再让整条设备队列停摆；`shutdown()` 会等 worker 收尾；
- 列表失败不再导致上传失败（改走 SIZE 逐个探测）；MLSD 中途失败不再
  产生重复条目；LIST 解析支持 Windows 格式、符号链接、修改时间；
  数据连接失败自动换被动/主动模式重试一次；
- 配置保存不再丢 `last_dir`、窗口几何等未知键；配置 JSON 类型错误
  不再抛错（逐项回退并提示）；历史记录坏一条只跳过那一条，不再清空全部；
  错误全文保留异常链；`Device` 前缀缺 `.` 自动补，不再拼出 `192.168.10110`。

### 4. 其它体验收敛
- 空状态有人话提示（队列空、文件夹空、无设备）；
- 提示排队显示（最多 3 条，不再只留最新一条）；
- 状态栏总进度：已传/总数、速度、剩余时间；
- 已完成文件可重新发送；失败可重试；队列可搜索；窗口大小位置记住；
- 启动入口分两段：PySide6 导入失败才算“未安装”；Qt 构造失败
  （无显示、缺库）也会自动降级到 Tk；Tk 本身起不来时只打印错误，不弹窗崩溃。

### 下一步（这版故意没做）
文件类型图标/缩略图、单项暂停、限速、mDNS 自动发现手机、
手机剩余空间显示、撤销删除、从远程直接拖到资源管理器、批量改名。

## 运行

```bat
pip install PySide6
python run.py
```

也可以：`python -m winftpx`

**没有 PySide6 也能跑**：启动时自动检测，缺失则降级到 Tk 兼容模式，
不需要任何额外安装，也不再需要 `pywin32`。

| 模式 | 界面 | 拖拽 | 文件选择 |
|---|---|---|---|
| PySide6（推荐） | Qt，原生 DPI、高清 | 支持，Qt 原生拖放 | `QFileDialog` 原生多选 |
| Tk（自动降级） | Tk/ttk | 不支持（界面会明说，避免闪退） | `filedialog.askopenfilenames` |

配置文件（`devices.json`、`transfer_history.json`、`logs/`）放在项目根目录，
与 v1 同位置，旧 `devices.json` 会自动迁移（`prefix_index` → `prefix`）。

## 目录结构

```
run.py                      启动入口（PySide6 → Tk 自动降级）
requirements.txt
winftpx/
  __init__.py  __main__.py
  logging_setup.py          控制台 + 滚动日志
  utils.py                  格式化、错误文本、路径工具
  models.py                 Device / RemoteFile / TransferTask / LocalFileItem
  config.py                 devices.json、运行/互动设置（原子保存、损坏恢复）
  history.py                传输历史（异步加载、延迟批量落盘）
  ftp_client.py             FTPConnection / FTPConnectionManager
  transfer.py               传输引擎（线程、每设备串行、全局限流、进度节流）
  theme.py                  深浅配色（Qt / Tk 共用）
  qt_app/
    main_window.py          PySide6 主界面
    dialogs.py              设备/前缀/运行设置/历史/错误详情对话框
  tk_app/
    main_window.py          Tk 兼容主界面（同款引擎）
tests/
  test_core.py              格式化、配置迁移/损坏恢复、错误全文
  test_upload_regression.py 假 FTP 回归：上传返回 str、引擎走通、子目录上传
  test_download.py          假 FTP：下载、续传、取消、并发同名、冲突策略、文件夹展开
  test_v4_core.py           假 FTP + 本地 220 服务器：局域网扫描、重命名、暂停/继续、记住目录
  fake_ftp.py               测试用假 FTP 服务器（目录/MLSD/LIST/NLST/REST/故障注入）
```

核心（`winftpx/` 除 `qt_app/`、`tk_app/` 外）不依赖任何界面库，
两个界面共用同一套传输逻辑，修一次、两边都修好。

## 这次修了什么（按你报的问题）

### 1. 传什么都 `can only concatenate…` —— 已修，根因找到
v1 `FTPConnection.upload()` 返回的是元组 `(True, final_name)`，
调用处却写成：

```python
final_name = conn.upload(...)          # 实际拿到的是 (True, "xxx.jpg")
task.remote_path = REMOTE_ROOT + final_name   # str + tuple → TypeError
```

所以**每次上传都在最后一步抛错**，什么都传不出去。
v2 里 `upload()` 只返回最终文件名（`str`），引擎里还加了断言
`assert isinstance(final_name, str)`，并有假 FTP 回归测试覆盖
（`tests/test_upload_regression.py`，直接跑就能看到上传走通）。

### 2. 错误只显示一半、后面裁剪看不到 —— 已修
v1 把错误存进模型之前就用 `compact_error()` 截到 220 字，
队列表格那一列又只有 105px 宽，没有任何地方能看到全文。
v2 里：
- 模型里永远存**完整**错误文本；
- 表格单元格只显示简短版，鼠标悬停 tooltip 显示全文；
- 双击错误单元格弹出详情窗，完整错误可复制；
- 完整错误同时写进 `logs/winftpx.log`。

### 3. 选择文件非常不灵敏 —— 已修
v1 手写 ctypes `OPENFILENAMEW`，`hwndOwner=None`，
对话框经常弹到主窗口后面，看起来像点不动、没反应。
v2：
- Qt：`QFileDialog.getOpenFileNames`（原生、有父窗口、多选、记住上次目录）；
- Tk：标准库 `filedialog.askopenfilenames`。
ctypes 文件对话框已彻底删除。

### 4. 拖拽文件直接闪退 —— 已修
v1 用 ctypes 替换整个窗口过程（`SetWindowLongPtrW` + 自定义 `WNDPROC`），
在 Tk 的消息循环里跑 Python 回调，任何一次异常 / 窗口重建都会崩进程。
v2：
- Qt：原生 `dragEnterEvent / dropEvent`，不碰窗口过程；
- 文件夹展开在后台线程做，跳过符号链接目录、最多 5000 个文件，
  坏路径只跳过不崩；
- Tk 模式：标准库 Tk 没有可靠的 Windows 拖放，就**不支持拖拽**，
  界面明说“请用添加按钮”，不再假装支持然后闪退。

### 5. 深浅切换太慢 —— 已修
v1 点一次切换要做：同步写配置（fsync）→ 重配 ~30 个 ttk 样式 →
重建远程表 → 重建队列表 → toast 动画。
v2：
- Qt：一次 `setStyleSheet()`，模型和表格完全不动，只重绘；
  配置保存延后 500ms；
- Tk：只重配样式和表格 tag，不重建表格。
切换现在就是一次重绘。

### 6. 其它顺手修的 bug（每部分都过了一遍）
- 传输中 `ftp.timeout` 还留在 3 秒，大文件 / 慢网中途超时 → 传输时改 60 秒，完事恢复；
- `remote_exists` 用 `cwd(name)` 探测，会改服务器当前目录 → 改 `SIZE` 探测；
  同名改名原来每个候选名发一次 `SIZE` → 一次 `MLSD` 列出全部再本地算；
- `NLST` 回退时每个文件发一次 `SIZE`，目录会被误判 → 改解析 `LIST`；
- `ensure_remote_root` 里 `mkd` 失败后 `cwd` 不加保护 → 已处理；
- 配置 JSON 损坏原来直接抛错、设备列表变空 → 损坏文件隔离为
  `devices.corrupt.<时间>.json`，恢复默认设备并弹窗说明；
- 历史记录 `add_record` 在 UI 线程最多等 5 秒加载 → 未加载完先排队，
  加载完再合并；
- 设备勾选：v1 禁用 Checkbutton、靠行点击切换，会双重切换 → Qt/Tk 都用
  正常可点的复选框，一次点击只切换一次；
- `selected_devices()` 每次调用新建 `BooleanVar` → 改为查已有的变量；
- 进度原来每 120ms 重建整张队列表 → 只更新进度那一个单元格；
  搜索原来每次按键重建远程表 → 只隐藏行；上传完成原来每个任务
  刷新一次远程列表 → 结束后 debounce 800ms 只刷一次；
- 传输 worker 原来的 `_needed_workers_locked` 有竞态，worker 会提前退出 →
  改为每设备一个常驻 worker + 全局信号量限流（默认 3 并行）；
- 队列去重原来区分大小写，Windows 上 `Photo.JPG` 和 `photo.jpg`
  会重复入队 → 按 Windows 规则不区分大小写去重；
- `TransferTask` 缺 `attempt` 字段、靠动态属性 → 补上字段；
- `format_size(None)` 等脏输入会抛错 → 全部返回 `--`；
- 不再依赖 `pywin32`，缺依赖不再一启动就弹窗退出。

## 测试

```bat
python tests/test_core.py
python tests/test_upload_regression.py
python tests/test_download.py
python tests/test_v4_core.py
```

Qt 界面冒烟（Linux 需装 Qt 系统库；Windows 上直接跑）：

```bat
python -m winftpx
```

## 旧文件

原单文件 `winftpx_8_kc4g.py` 不再需要，保留作对照即可。
新项目不需要把它放在同一目录。
