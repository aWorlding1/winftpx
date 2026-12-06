; WinFTPx v8.1 — Inno Setup 安装脚本
; 用法（Windows）：
;   1. 先用 build-exe.bat 或 GitHub Actions 编出 build\winftpx.exe
;   2. 安装 Inno Setup 6 后运行：iscc setup.iss
;   3. 产物：dist\winftpx-setup-8.1.0.exe
; 注意：Source 里的 build\winftpx.exe 是 Nuitka 的产物；若用 PyInstaller
; 备选方案，把那一行改成 dist\winftpx.exe 即可。

#define MyAppName "WinFTPx"
#define MyAppVersion "8.1.0"
#define MyAppPublisher "aWorlding1"
#define MyAppURL "https://github.com/aWorlding1/winftpx"
#define MyAppExeName "winftpx.exe"

[Setup]
AppId={{FD983771-8315-4EC5-AA88-59434642C193}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={autopf}\WinFTPx
DefaultGroupName=WinFTPx
DisableProgramGroupPage=yes
LicenseFile=LICENSE
OutputDir=dist
OutputBaseFilename=winftpx-setup-8.1.0
SetupIconFile=assets\winftpx.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64
MinVersion=10.0.17763

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "build\winftpx.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\WinFTPx"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 WinFTPx"; Filename: "{uninstallexe}"
Name: "{autodesktop}\WinFTPx"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,WinFTPx}"; Flags: nowait postinstall skipifsilent
