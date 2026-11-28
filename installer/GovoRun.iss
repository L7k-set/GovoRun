; GovoRun 0.1.0 — per-user offline installer.
; Build: py scripts\build_installer.py
; Do not use {userstartup}: installed autostart is owned by the application
; and stored in HKCU\...\Run.

#define AppVersion "0.1.0"
#define AppId "{{8F3C2E7A-4B1D-4E6A-9C2F-7A5B1D3E8F42}"

[Setup]
AppId={#AppId}
AppName=GovoRun
AppVersion={#AppVersion}
AppVerName=GovoRun {#AppVersion}
AppPublisher=L7k
DefaultDirName={localappdata}\Programs\GovoRun
DefaultGroupName=GovoRun
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist
OutputBaseFilename=GovoRun-Setup-x64-{#AppVersion}
SetupIconFile=..\assets\app.ico
UninstallDisplayIcon={app}\GovoRun.exe
Compression=lzma2/normal
SolidCompression=no
WizardStyle=modern
LicenseFile=..\build\installer-license.txt
CloseApplications=no
RestartApplications=no
UsePreviousAppDir=yes
UsePreviousTasks=no
SetupLogging=yes
VersionInfoVersion=0.1.0.0
VersionInfoProductVersion=0.1.0
VersionInfoCompany=L7k
VersionInfoDescription=GovoRun installer
VersionInfoProductName=GovoRun
VersionInfoCopyright=© 2026 L7k

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\GovoRun\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "portable.flag,config.json,history.jsonl,logs\*"

[Icons]
Name: "{autoprograms}\GovoRun"; Filename: "{app}\GovoRun.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\GovoRun"; Filename: "{app}\GovoRun.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{localappdata}\GovoRun\logs"
Type: files; Name: "{autodesktop}\GovoRun.lnk"
Type: files; Name: "{userstartup}\GovoRun.lnk"
Type: dirifempty; Name: "{app}"

[Run]
Filename: "{app}\GovoRun.exe"; Description: "{cm:LaunchProgram,GovoRun}"; Flags: nowait postinstall skipifsilent

[Code]
const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
  RunValue = 'GovoRun';
  MutexName = 'Local\GovoRun';

var
  DataDir: String;

function InitializeSetup(): Boolean;
var
  Version: TWindowsVersion;
begin
  Result := True;
  GetWindowsVersionEx(Version);
  if (Version.Major < 10) or ((Version.Major = 10) and (Version.Build < 22000)) then
  begin
    if not WizardSilent then
    begin
      if MsgBox('Windows 10 не проверялась для GovoRun. Продолжить установку?',
        mbConfirmation, MB_YESNO) = IDNO then
        Result := False;
    end;
  end;
end;

function WaitForAppExit(): Boolean;
var
  I: Integer;
begin
  for I := 1 to 40 do
  begin
    if not CheckForMutexes(MutexName) then
    begin
      Result := True;
      Exit;
    end;
    Sleep(250);
  end;
  Result := not CheckForMutexes(MutexName);
end;

function QuitRunningApp(): Boolean;
var
  ResultCode: Integer;
begin
  if FileExists(ExpandConstant('{app}\GovoRun.exe')) then
    Exec(ExpandConstant('{app}\GovoRun.exe'), '--quit',
      ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Result := WaitForAppExit();
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if not QuitRunningApp() then
    Result := 'GovoRun не завершился. Закройте программу и повторите установку.';
end;

function RemoveOwnRunValue(): Boolean;
var
  Value: String;
begin
  Result := True;
  if RegQueryStringValue(HKCU, RunKey, RunValue, Value) then
  begin
    if (Pos('GovoRun.exe', Value) > 0) and (Pos('--autostart', Value) > 0) then
    begin
      if not RegDeleteValue(HKCU, RunKey, RunValue) then
        Result := False;
    end;
  end;
end;

function InitializeUninstall(): Boolean;
begin
  Result := True;
  if not QuitRunningApp() then
  begin
    if UninstallSilent then
    begin
      Result := False;
      Exit;
    end;
    MsgBox('GovoRun не завершился. Закройте программу и повторите удаление.',
      mbError, MB_OK);
    Result := False;
    Exit;
  end;
  if not RemoveOwnRunValue() then
    Log('Could not remove the GovoRun autostart value.');
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    DataDir := ExpandConstant('{userappdata}\GovoRun');
    if not UninstallSilent then
    begin
      if MsgBox('Удалить настройки и историю GovoRun?' + #13#10 +
        DataDir, mbConfirmation, MB_YESNO) = IDYES then
        DelTree(DataDir, True, True, True);
    end;
  end;
end;
