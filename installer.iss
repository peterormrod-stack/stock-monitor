; Inno Setup script for Stock Monitor (per-user install, no admin rights needed)
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{8F3C2A51-6B7D-4E2A-9C1F-5D4B3A2E1F00}
AppName=Stock Monitor
AppVersion={#AppVersion}
AppPublisher=Stock Monitor
DefaultDirName={localappdata}\Programs\Stock Monitor
DefaultGroupName=Stock Monitor
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=installer-output
OutputBaseFilename=Stock Monitor Setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\Stock Monitor.exe
UninstallDisplayName=Stock Monitor
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force

[Tasks]
Name: "desktopicon"; Description: "Put a Stock Monitor icon on my Desktop"; GroupDescription: "Icons:"
Name: "startup"; Description: "Start Stock Monitor when I log in to Windows (keeps watching the news overnight)"; GroupDescription: "Options:"; Flags: unchecked

[Files]
Source: "dist\Stock Monitor\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Stock Monitor"; Filename: "{app}\Stock Monitor.exe"
Name: "{group}\Stock Monitor data folder"; Filename: "{userdocs}\Stock Monitor"
Name: "{group}\Uninstall Stock Monitor"; Filename: "{uninstallexe}"
Name: "{userdesktop}\Stock Monitor"; Filename: "{app}\Stock Monitor.exe"; Tasks: desktopicon
Name: "{userstartup}\Stock Monitor"; Filename: "{app}\Stock Monitor.exe"; Tasks: startup

[Run]
Filename: "{app}\Stock Monitor.exe"; Description: "Open Stock Monitor now"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Messages]
FinishedLabel=Stock Monitor is installed. Your settings, spreadsheets and trades live in Documents\Stock Monitor and are kept if you ever uninstall.
