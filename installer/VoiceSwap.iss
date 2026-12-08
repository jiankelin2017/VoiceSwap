; VoiceSwap 安装包 —— Inno Setup 6 脚本
; 分工：
;   本安装包（约 15 MB）只做「Windows 标准外壳」：
;     · 把 PyInstaller 打出的「安装核心」解到 {app}\_setup\
;     · 注册开始菜单快捷方式 / 卸载项
;     · 装完自动调起安装核心 —— 它才是真正干活的：
;       铺程序、装 Python 3.12 运行时 + torch、下两个模型（约 3.2 GB）、
;       设开机自启 + 装 Resolve 菜单面板（加 --no-menu 才跳过）
;
;   模型与运行时都不打进安装包，安装时在线下载。
;
; 编译：先跑 build.bat 生成 dist\VoiceSwapSetupCore.exe，再由 ISCC 编译本文件。

#define MyAppName "VoiceSwap"
#define MyAppVersion "1.2.9"
; 产品对外版本用三段（文件名 / 开始菜单），exe 属性里补第四位构建号，遵守四段式 1.0.1.0
#define MyAppBuildVersion "1.2.9.0"
#define MyAppExe "VoiceSwapSetupCore.exe"
#define MyAppPublisher "jiankelin2017"
#define MyAppURL "https://github.com/jiankelin2017/VoiceSwap"

[Setup]
; AppId 定下后不能改：升级覆盖安装和卸载都靠它认产品
AppId={{7C3E2A61-4B7D-4F2E-9C1A-2D5B8E6F0A31}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
VersionInfoVersion={#MyAppBuildVersion}
VersionInfoProductVersion={#MyAppBuildVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={code:GetDefaultDir}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=dist
OutputBaseFilename=VoiceSwap-Setup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\_setup\{#MyAppExe}
; 安装核心要写安装目录和 %ProgramData% 下的 Resolve 脚本目录，需要管理员
PrivilegesRequired=admin
; 模型与运行时在线下载，安装包本身不含大文件
DiskSpanning=no
MinVersion=10.0

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "dist\{#MyAppExe}"; DestDir: "{app}\_setup"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\VoiceSwap 安装与修复"; Filename: "{app}\_setup\{#MyAppExe}"; Parameters: "--base ""{app}"""; WorkingDir: "{app}"
Name: "{group}\VoiceSwap 控制台"; Filename: "{app}\run.cmd"; WorkingDir: "{app}"
Name: "{group}\卸载 VoiceSwap"; Filename: "{uninstallexe}"

[Run]
; 装完自动调起安装核心：铺程序 + 装运行时 + 下模型 + 开机自启 + 装 Resolve 菜单面板。
; nowait：不让向导卡在最后一页等几十分钟；控制台窗口自己显示进度。
; skipifsilent：静默安装（/SILENT）时不自动跑，留给用户从开始菜单手动点。
Filename: "{app}\_setup\{#MyAppExe}"; \
  Parameters: "--base ""{app}"" --yes"; \
  Description: "下载运行环境与模型并完成部署（约 3~5 GB，视网络而定）"; \
  Flags: nowait postinstall skipifsilent

[UninstallRun]
; 卸载前先停守护进程、清 Resolve 菜单与开机自启（这些不在 {app} 里）
Filename: "{app}\_setup\{#MyAppExe}"; \
  Parameters: "--cleanup --yes --base ""{app}"""; \
  RunOnceId: "VoiceSwapCleanup"; \
  Flags: runhidden

[UninstallDelete]
; 清掉安装器运行时创建的目录（Inno 只认识自己 [Files] 铺的文件）
Type: filesandordirs; Name: "{app}\core"
Type: filesandordirs; Name: "{app}\scripts"
Type: filesandordirs; Name: "{app}\state"
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{app}\output"
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\c"
Type: filesandordirs; Name: "{app}\s"
Type: files; Name: "{app}\VoiceSwap.lua"
Type: files; Name: "{app}\run.cmd"
Type: files; Name: "{app}\config.json"
Type: files; Name: "{app}\STOP"
; models 不写在这里：模型默认保留，避免重装时再下 3.2 GB。
; 要连模型一起删，用 VoiceSwapSetupCore.exe --uninstall --remove-models

[Code]
function GetDefaultDir(Param: String): String;
begin
  { D 盘存在就装 D:\VoiceSwap（与项目文档一致），否则落到系统盘 }
  if DirExists('D:\') then
    Result := 'D:\VoiceSwap'
  else
    Result := ExpandConstant('{sd}\VoiceSwap');
end;

function IsPureAscii(S: String): Boolean;
var
  i: Integer;
begin
  Result := True;
  for i := 1 to Length(S) do
    if Ord(S[i]) > 127 then
    begin
      Result := False;
      Exit;
    end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = wpSelectDir then
    if not IsPureAscii(WizardDirValue) then
    begin
      MsgBox('安装路径必须是纯英文、数字与符号，不能含中文。' + #13#10 + #13#10 +
             'Resolve 的 Lua 通过 ANSI 接口读写文件，中文目录会让插件出现'
             + #13#10 + '「界面能打开、一跑就报超时」。请换一个纯 ASCII 路径。',
             mbError, MB_OK);
      Result := False;
    end;
end;
