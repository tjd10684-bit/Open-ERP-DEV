; Inno Setup script for Open ERP. Built by packaging\build.ps1, which passes /DAppVersion
; from master_front_end.__version__ and points SourceDir at the PyInstaller output.

#ifndef AppVersion
  #error Run packaging\build.ps1 so AppVersion comes from master_front_end.__version__.
#endif

#define AppName "Open ERP"
#define AppPublisher "Open ERP"
#define AppExeName "OpenERP.exe"

[Setup]
; Keep this AppId forever: it is how a newer Setup recognizes and upgrades an existing install.
AppId={{6F0B5C6E-3D2A-4E7B-9A51-0E5C2B8D4A17}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
; Per-user install: no administrator rights needed, lands in %LOCALAPPDATA%\Programs.
PrivilegesRequired=lowest
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=auto
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}
SetupIconFile=..\packages\master-front-end\src\master_front_end\assets\open_erp.ico
OutputDir=installer
OutputBaseFilename=OpenERP-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Close a running copy before replacing its files during an upgrade.
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; Drop the previous build's program files so removed libraries don't linger after an upgrade.
; User settings live in %APPDATA%\Open ERP and the database on the shared drive.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\OpenERP\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
