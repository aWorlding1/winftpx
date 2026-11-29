# 参与贡献

欢迎提 Issue 和 Pull Request。

## 开发

```bat
pip install PySide6
python run.py
```

测试（都在 `tests/`，不需要真手机和真 Windows）：

```bat
python tests/test_core.py
python tests/test_upload_regression.py
python tests/test_download.py
```

Qt 界面冒烟（Linux 需要 Qt 系统库；Windows 上直接跑）：

```bat
python -m winftpx
```

## 约定

- 核心（`winftpx/` 除 `qt_app/`、`tk_app/` 外）不依赖任何界面库，
  两个界面共用同一套传输逻辑；修一次、两边都修好。
- 改核心行为先补测试（`tests/` 里有假 FTP 服务器 `fake_ftp.py` 可用）。
- 界面改动同时兼顾 Qt 版和 Tk 降级版；Tk 没有的功能要明说，不要假装支持。
- 不要把 `devices.json`、`transfer_history.json`、`logs/` 提交进仓库，
  它们是用户本地的运行数据（已在 `.gitignore` 里）。
- 没有真机测试条件时，在 PR 里写清楚“未在真机测试”，不要声称测过。

## 提 Issue

请写清：Windows 版本、有没有装 PySide6（Qt 版还是 Tk 版）、
手机 FTP 服务端（MT 管理器或其它）、复现步骤，
以及双击错误格能看到的完整错误文本（或 `logs/winftpx.log`）。
