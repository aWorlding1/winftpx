<p align="center">
  <img src="assets/banner.png" alt="WinFTPx — Windows 与 Android 之间的局域网 FTP 传输" width="100%">
</p>

<h1 align="center">WinFTPx</h1>

<p align="center">Windows ↔ Android 局域网 FTP 传输工具</p>
<p align="center">多设备、队列、断点续传、深浅主题 —— 双击 EXE 就能用，不用装 Python。</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-8.1.0-blue" alt="version 8.1.0">
  <img src="https://img.shields.io/github/license/aWorlding1/winftpx" alt="license MIT">
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/platform-Windows-0078D6" alt="platform Windows">
  <img src="https://img.shields.io/badge/UI-PySide6%20%2F%20Tk-green" alt="PySide6 / Tk">
</p>

---

## ✨ 功能

**传文件**

- 局域网自动扫描 Android 设备上的 FTP 服务，一键添加
- 上传 / 下载、文件夹传输（保留目录结构）、拖拽入队（Qt 界面）
- 断点续传、失败重试、停滞看门狗与可中断传输
- 冲突策略：仅更新较新 / 改名 / 覆盖 / 跳过，可按任务单独指定
- 限速、完成提示音、传输历史

**管设备和队列**

- 多设备管理：分组、备注、搜索、记住上次在线 IP（IP 变了会提示）
- 失败任务换一台设备重试；设备重新上线自动刷新远程列表
- 队列拖拽排序、导出 / 导入待传清单（不含密码，可跨电脑用）
- 远程空文件夹一键清理、回收站（可还原、可设上限与自动过期）

**界面**

- PySide6 界面（推荐）：原生 DPI、拖拽、文件缩略图
- 没有 PySide6 时自动降级到 Tk 兼容模式，标准库即可运行
- 深色 / 浅色主题一键切换；配置损坏自动用备份恢复

## 📸 界面截图

> 待补充：在 Windows 实机上截取主界面后放到 `assets/screenshots/`，这里会展示实际界面。

## 🚀 安装

### 方式一：安装器 / 单文件 EXE（推荐，不用装 Python）

1. 在仓库的 **Actions** 页面跑一次 `build-exe` 工作流（首次需手动把 `build-exe.yml` 加到 `.github/workflows/`，见[打包](#%EF%B8%8F%EF%B8%8F-打包)），在 Artifacts 里下载：
   - `winftpx-8.1.0-setup` —— 安装器，装到 Program Files，开始菜单有快捷方式
   - `winftpx-8.1.0-exe` —— 单文件 EXE，双击就能跑
2. 设备、历史和日志存在 `%APPDATA%\WinFTPx`；第一次启动会自动把 EXE 旁边的旧 `devices.json` 迁过去。

> 首次运行若被 Windows Defender / SmartScreen 拦截（无代码签名），点“仍要运行”即可。

### 方式二：源码运行

要求：Python 3.11+。

```bat
pip install PySide6
python run.py
```

也可以：`python -m winftpx`

没有 PySide6 也能跑：启动时自动检测，缺失则降级到 Tk 兼容模式，不需要任何额外安装，也不再需要 `pywin32`。

| 模式 | 界面 | 拖拽 | 文件选择 |
|---|---|---|---|
| PySide6（推荐） | Qt，原生 DPI、高清 | 支持，Qt 原生拖放 | `QFileDialog` 原生多选 |
| Tk（自动降级） | Tk/ttk | 不支持（界面会明说，避免闪退） | `filedialog.askopenfilenames` |

## 🖥️ 快速上手

1. 手机上开一个 FTP 服务（任意支持 FTP 的 Android 应用），保证手机和电脑在同一局域网。
2. 打开 WinFTPx，点“扫描”，找到设备后勾选。
3. 左边选本地文件（或直接拖进来），右边进手机目录，点“发送”；反向一样。
4. 大文件传一半断了也不怕：点“继续”断点续传；失败的任务可以右键换一台设备重试。

## 📁 目录结构

```
run.py                      启动入口（PySide6 → Tk 自动降级）
requirements.txt
winftpx/
  __init__.py  __main__.py
  config.py                 devices.json、运行/互动设置（原子保存、损坏恢复）
  history.py                传输历史（异步加载、延迟批量落盘）
  ftp_client.py             FTPConnection / FTPConnectionManager
  transfer.py               传输引擎（线程、每设备串行、全局限流、进度节流）
  lan_scan.py               局域网 FTP 扫描（220 问候才算、真实进度回调）
  theme.py                  深浅配色（Qt / Tk 共用）
  qt_app/                   PySide6 主界面与对话框
  tk_app/                   Tk 兼容主界面（同款引擎）
tests/                      假 FTP 回归与界面冒烟测试
packaging/                  图标生成脚本、版本信息
build-exe.bat               Windows 一键打包
setup.iss                   Inno Setup 安装器脚本
winftpx.spec                PyInstaller 备选方案
```

核心（`winftpx/` 除 `qt_app/`、`tk_app/` 外）不依赖任何界面库，两个界面共用同一套传输逻辑，修一次、两边都修好。

## 🛠️ 打包

**自己编（Windows）**：Python 3.11+、Visual Studio Build Tools、Inno Setup 6，

```bat
build-exe.bat
```

产物：`build\winftpx.exe`、`dist\winftpx-setup-8.1.0.exe`。

**GitHub Actions 编（不用装任何东西）**：`.github/workflows/build-exe.yml` 不能随代码一起推（GitHub App 没有 workflows 权限，带它推会 403），要手动加一次：仓库页面 Add file → Create new file → 路径填 `.github/workflows/build-exe.yml` → 粘贴内容提交。之后在 Actions 页点 Run workflow，跑完在 Artifacts 里下载；打 `v8.1.0` 这样的 tag 推送后也会自动跑一次。

打包主路线是 Nuitka（单文件、启动快、更难反编译），PyInstaller（`winftpx.spec`）作备选，两者界面行为一致。

## ✅ 测试

```bat
python tests/test_core.py
python tests/test_v8_core.py
python tests/test_packaging.py
```

Qt 界面冒烟（Linux 需装 Qt 系统库；Windows 上直接跑）：`python -m winftpx`

## 📋 更新日志

见 [CHANGELOG.md](CHANGELOG.md)。当前版本 **8.1.0**：Nuitka 单文件 EXE + Inno Setup 安装器打包收尾，不加新功能。

## 🤝 参与贡献

欢迎提 Issue 和 PR，见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 📄 License

MIT，见 [LICENSE](LICENSE)。
