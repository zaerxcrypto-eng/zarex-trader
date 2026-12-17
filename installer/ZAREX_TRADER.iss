#define MyAppName "ZAREX TRADER"
#define MyAppVersion "0.1.0"
#define MyAppPublisher "ZAREX"
#define MyAppExeName "ZAREX_TRADER.exe"

[Setup]
AppId={{8A0B7B62-9D52-4E63-9A2D-5B0A3A7C9F21}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\ZAREX TRADER
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=..\release
OutputBaseFilename=ZAREX_TRADER_Setup_x64
ArchitecturesInstallIn64BitMode=x64
PrivilegesRequired=admin
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
SetupLogging=yes
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: checkedonce

[Files]
Source: "..\dist\ZAREX_TRADER.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\ZAREX TRADER"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\ZAREX TRADER"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch ZAREX TRADER"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
; User trading database in %LOCALAPPDATA% is intentionally preserved.
