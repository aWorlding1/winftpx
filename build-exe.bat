@echo off
REM ============================================================
REM WinFTPx v8.1 一键打包（Windows）
REM   Nuitka 编译 EXE -> Inno Setup 生成安装器
REM 用法：双击本文件，或在仓库根目录运行 build-exe.bat
REM 产物：
REM   build\winftpx.exe            单文件 EXE（可直接双击用）
REM   dist\winftpx-setup-8.1.0.exe 安装器（推荐给别人装）
REM 要求：Python 3.11+（勾选 Add to PATH）；
REM       Nuitka 编译需要 MSVC（Visual Studio Build Tools，
REM       选“使用 C++ 的桌面开发”）；安装器需要 Inno Setup 6。
REM 什么都没有也不用慌：把仓库推上去跑 GitHub Actions
REM （.github/workflows/build-exe.yml）一样能出产物。
REM ============================================================
setlocal
cd /d %~dp0

where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 未找到 python。请先安装 Python 3.11+，安装时勾选 Add to PATH。
    pause
    exit /b 1
)

where cl >nul 2>&1
if errorlevel 1 (
    echo [提示] 未检测到 MSVC 编译器（cl.exe）。
    echo        Nuitka 需要它。请安装 Visual Studio Build Tools，
    echo        工作负载选“使用 C++ 的桌面开发”，装完重开终端再跑本脚本。
    echo        不想装也可以走 GitHub Actions，见 README“打包 / 发布”。
)

echo [1/4] 安装依赖（PySide6 + Nuitka）...
python -m pip install --upgrade pip
python -m pip install -r requirements.txt nuitka
if errorlevel 1 (
    echo [错误] 依赖安装失败。
    pause
    exit /b 1
)

echo [2/4] 生成程序图标...
python packaging\make_icon.py
if errorlevel 1 (
    echo [错误] 图标生成失败。
    pause
    exit /b 1
)

echo [3/4] Nuitka 编译 EXE（第一次要几分钟，请耐心等）...
python -m nuitka --standalone --onefile --windows-console-mode=disable --windows-icon-from-ico=assets\winftpx.ico --enable-plugin=pyside6 --enable-plugin=tk-inter --include-qt-plugins=sensible --output-dir=build --output-filename=winftpx.exe --windows-company-name=aWorlding1 --windows-product-name=WinFTPx --windows-file-version=8.1.0.0 --windows-product-version=8.1.0.0 --assume-yes-for-downloads run.py
if errorlevel 1 (
    echo [错误] Nuitka 编译失败。上面日志里会有具体原因。
    pause
    exit /b 1
)
if not exist build\winftpx.exe (
    echo [错误] 没找到 build\winftpx.exe，编译可能失败了。
    pause
    exit /b 1
)
echo [完成] EXE：build\winftpx.exe

echo [4/4] 生成安装器（需要 Inno Setup）...
where iscc >nul 2>&1
if errorlevel 1 (
    echo [跳过] 未找到 Inno Setup（iscc）。
    echo        EXE 已经编好可以直接用；要安装器请从 https://jrsoftware.org/isdl.php
    echo        安装 Inno Setup 6 后重新运行本脚本。
    pause
    exit /b 0
)
iscc setup.iss
if errorlevel 1 (
    echo [错误] 安装器编译失败。
    pause
    exit /b 1
)
echo [完成] 安装器：dist\winftpx-setup-8.1.0.exe
echo 全部完成。EXE 和安装器都可以直接发给别人用。
pause
