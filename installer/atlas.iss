; Inno Setup script for Atlas (Windows).
;
; Build with:  "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer\atlas.iss
; Produces:    installer\output\Atlas-Setup.exe
;
; Installs per-user into %LOCALAPPDATA%\Atlas rather than Program Files, deliberately:
; Atlas writes to data\ while it runs, and a Program Files install would need
; administrator rights for that. Per-user means no UAC prompt at all.

#define AppName      "Atlas"
#define AppVersion   "1.0.0"
#define AppPublisher "Karan Chugani"
#define AppURL       "https://github.com/k4ranC/atlas"

[Setup]
AppId={{8E2A6F41-5C3D-4B7A-9E11-ATLAS000001}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}
DefaultDirName={localappdata}\Atlas
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=no
PrivilegesRequired=lowest
OutputDir=output
OutputBaseFilename=Atlas-Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile=..\LICENSE
UninstallDisplayIcon={app}\ui\icon.ico
SetupIconFile=..\ui\icon.ico

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a Desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "startup";     Description: "Start Atlas automatically when I log in"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
; Everything except the developer's own data, virtualenv and git history.
Source: "..\atlas\*";      DestDir: "{app}\atlas";   Flags: recursesubdirs ignoreversion; Excludes: "__pycache__\*,*.pyc"
Source: "..\ui\*";          DestDir: "{app}\ui";       Flags: recursesubdirs ignoreversion
Source: "..\scripts\*";     DestDir: "{app}\scripts";  Flags: recursesubdirs ignoreversion; Excludes: "__pycache__\*,*.pyc"
Source: "..\config.yaml";   DestDir: "{app}";          Flags: ignoreversion
Source: "..\pyproject.toml";DestDir: "{app}";          Flags: ignoreversion
Source: "..\uv.lock";       DestDir: "{app}";          Flags: ignoreversion
Source: "..\PERSONA.md";    DestDir: "{app}";          Flags: ignoreversion
Source: "..\README.md";     DestDir: "{app}";          Flags: ignoreversion
Source: "..\LICENSE";       DestDir: "{app}";          Flags: ignoreversion
; The speaker-recognition model. Not downloadable at runtime, so it ships with the installer.
Source: "..\data\models\speaker_embedding.onnx"; DestDir: "{app}\data\models"; Flags: ignoreversion

[Icons]
Name: "{group}\Atlas";                     Filename: "{app}\scripts\Atlas.vbs"; IconFilename: "{app}\ui\icon.ico"
Name: "{group}\Atlas (show the console)";  Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\scripts\run.ps1"" -OpenHud"; IconFilename: "{app}\ui\icon.ico"
Name: "{group}\Uninstall Atlas";           Filename: "{uninstallexe}"
Name: "{autodesktop}\Atlas";               Filename: "{app}\scripts\Atlas.vbs"; IconFilename: "{app}\ui\icon.ico"; Tasks: desktopicon
Name: "{userstartup}\Atlas";               Filename: "{app}\scripts\Atlas.vbs"; IconFilename: "{app}\ui\icon.ico"; Tasks: startup

[Run]
; First-run setup, in a visible console: it asks questions and downloads dependencies,
; so it must not be hidden. nowait lets the installer finish and close first.
Filename: "powershell.exe"; \
  Parameters: "-NoProfile -ExecutionPolicy Bypass -NoExit -File ""{app}\scripts\setup.ps1"""; \
  WorkingDir: "{app}"; \
  Description: "Set up Atlas now (asks a few questions, then downloads what it needs)"; \
  Flags: postinstall nowait

[UninstallDelete]
; uv sync builds this after install, so the uninstaller has to be told about it.
Type: filesandordirs; Name: "{app}\.venv"
Type: filesandordirs; Name: "{app}\__pycache__"
Type: filesandordirs; Name: "{app}\atlas\__pycache__"
Type: files;          Name: "{app}\mcp.json"
Type: files;          Name: "{app}\atlas_settings.json"

[Code]
// Atlas needs uv (Python), node and the Claude CLI. Rather than fail halfway through
// setup, check up front and tell the user exactly what is missing and how to get it.
function OnPath(Exe: String): Boolean;
var
  Res: Integer;
begin
  Result := ShellExec('open', 'cmd.exe', '/c where ' + Exe + ' >nul 2>&1', '', SW_HIDE,
                      ewWaitUntilTerminated, Res) and (Res = 0);
end;

function InitializeSetup(): Boolean;
var
  Missing: String;
begin
  Missing := '';
  if not OnPath('uv') then     Missing := Missing + #13#10 + '  - uv       (winget install astral-sh.uv)';
  if not OnPath('node') then   Missing := Missing + #13#10 + '  - Node.js  (winget install OpenJS.NodeJS.LTS)';
  if not OnPath('claude') then Missing := Missing + #13#10 + '  - Claude   (npm install -g @anthropic-ai/claude-code)';

  if Missing <> '' then
  begin
    Result := MsgBox('Atlas needs these first:' + #13#10 + Missing + #13#10#13#10 +
                     'You can install them after this and run setup again from the Start Menu.' + #13#10#13#10 +
                     'Carry on installing anyway?', mbConfirmation, MB_YESNO) = IDYES;
  end
  else
    Result := True;
end;
