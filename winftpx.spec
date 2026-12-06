# -*- mode: python -*-
"""WinFTPx v8.1 — PyInstaller 打包方案（备选）。

主方案是 Nuitka（见 README“打包 / 发布”和 build-exe.bat），启动更快、
产物更接近原生编译、反编译难度更高。这个 spec 只在 Nuitka 不可用时
使用：

    python packaging/make_icon.py   # 先生成 assets/winftpx.ico
    pip install pyinstaller
    pyinstaller winftpx.spec        # 产物：dist/winftpx.exe

数据目录说明：打包后的 EXE 不再把 devices.json 写到程序旁边（Nuitka
onefile / PyInstaller onefile 都解压到临时目录，且 Program Files
默认不可写），见 winftpx/__main__.py 的 _data_dir()——冻结后用
%APPDATA%\\WinFTPx，旧版 devices.json 会自动从 EXE 旁边迁移一次。
"""
import os

from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []
for pkg in ("PySide6",):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

# Tk fallback 需要 Tcl/Tk；PyInstaller 自带处理，显式声明以防万一。
hiddenimports += ["tkinter", "tkinter.ttk", "tkinter.filedialog",
                  "tkinter.messagebox", "tkinter.simpledialog"]

block_cipher = None

a = Analysis(
    ["run.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["matplotlib", "numpy", "pandas", "scipy", "PIL"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="winftpx",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,  # windowed：不弹黑框
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="assets/winftpx.ico" if os.path.exists("assets/winftpx.ico") else None,
    version="packaging/file_version_info.txt",
)
