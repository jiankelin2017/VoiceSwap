; VoiceSwap 安装包 —— Inno Setup 6 脚本
; 安装包本体很小（只带脚本），模型在安装时下载。
; 编译：先跑 build.bat 生成 dist\VoiceSwap安装核心.exe，再用 iscc 编译本文件。

#define MyAppName "VoiceSwap"
#define MyAppVersion "1.0.0"
#define MyAppExe "VoiceSwapSetupCore.exe"

[Setup]
AppId={{7C3E2A61-4B7D-4F2E-9C1A-2D5B8E6F0A31}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher=VoiceSwap
DefaultDirName=D:\VoiceSwap
DefaultGroupName=VoiceSwap
DisableProgramGroupPage=yes
OutputDir=dist
OutputBaseFilename=VoiceSwap安装器
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName={#MyAppName}
; 模型不打包，安装时下载（3~4 GB）
DiskSpanning=no

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "dist\{#MyAppExe}"; DestDir: "{app}\_setup"; Flags: ignoreversion
Source: "install.py"; DestDir: "{app}\_setup"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\VoiceSwap 安装器"; Filename: "{app}\_setup\{#MyAppExe}"

[Run]
; 装完自动调起安装核心：铺程序 + 下模型 + 装菜单 + 开机自启
Filename: "{app}\_setup\{#MyAppExe}"; \
  Parameters: "--base ""{app}"" --yes"; \
  Description: "下载模型并完成部署（3~4 GB，视网络而定）"; \
  Flags: postinstall nowait runasoriginaluser

[UninstallRun]
; 卸载前先停守护、清菜单与开机自启（文件交给卸载程序删）
Filename: "{app}\_setup\{#MyAppExe}"; \
  Parameters: "--cleanup --yes --base ""{app}"""; \
  RunOnceId: "VoiceSwapCleanup"

[UninstallDelete]
; 只清本工具创建的目录
Type: filesandordirs; Name: "{app}\core"
Type: filesandordirs; Name: "{app}\scripts"
Type: filesandordirs; Name: "{app}\state"
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{app}\output"
Type: files; Name: "{app}\VoiceSwap.lua"
Type: files; Name: "{app}\run.cmd"
Type: files; Name: "{app}\config.json"

[Code]
function InitializeSetup(): Boolean;
begin
  Result := True;
end;
