; Inno Setup 6 script for 溯光 (Aletheia Nexus) lightweight Windows installer.
; Bundles embedded Python 3.12 + locked site-packages + Poppler + Tesseract (eng + chi_sim).
; Does NOT bundle Chromium (~700 MB saved); reuses system Edge/Chrome or optional browser-install.
; User data (library, library_state_dir, workspace) is NEVER modified or deleted on upgrade/uninstall.

#ifndef MyAppVersion
  #define MyAppVersion "0.9.0"
#endif
#ifndef StagingDir
  #define StagingDir "staging"
#endif
#ifndef OutputDir
  #define OutputDir "output"
#endif

#define MyAppName "溯光 (Aletheia Nexus)"
#define MyAppShortcutName "溯光（Aletheia Nexus）"
#define MyAppPublisher "Aletheia Nexus Contributors"
#define MyAppURL "https://github.com/shenxuekairui/aletheia-nexus"

[Setup]
AppId={{7D5D2E38-9E8A-4B46-A8B3-7A7C5E8F0900}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\Programs\Aletheia Nexus
DefaultGroupName={#MyAppShortcutName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
UsePreviousAppDir=yes
CloseApplications=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=AletheiaNexus-Setup-{#MyAppVersion}-win64
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\python\python.exe
UninstallDisplayName={#MyAppName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#StagingDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppShortcutName}"; Filename: "{app}\launch_workbench.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\python\python.exe"; Comment: "启动溯光本地科研工作台"
Name: "{autoprograms}\Aletheia Nexus CLI"; Filename: "{app}\aletheia-nexus.cmd"; Parameters: "--help"; WorkingDir: "{app}"; IconFilename: "{app}\python\python.exe"; Comment: "Aletheia Nexus Command-Line Interface"
Name: "{autodesktop}\{#MyAppShortcutName}"; Filename: "{app}\launch_workbench.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\python\python.exe"; Tasks: desktopicon; Comment: "启动溯光本地科研工作台"

[InstallDelete]
; Clean app-owned Python site-packages/bytecode and bundled runtime trees before
; extracting an overwrite/upgrade build so stale wheels or DLLs cannot survive.
; NEVER delete user library, library_state_dir, workspace, or %USERPROFILE%\.aletheia-nexus.
Type: filesandordirs; Name: "{app}\python\__pycache__"
Type: filesandordirs; Name: "{app}\python\Lib\site-packages"
Type: filesandordirs; Name: "{app}\poppler"
Type: filesandordirs; Name: "{app}\tesseract"

[UninstallDelete]
; Clean only app-owned Python bytecode/site-packages caches inside {app}.
; NEVER delete user library, library_state_dir, workspace, or %USERPROFILE%\.aletheia-nexus.
Type: filesandordirs; Name: "{app}\python\__pycache__"
Type: filesandordirs; Name: "{app}\python\Lib\site-packages"
Type: filesandordirs; Name: "{app}\poppler"
Type: filesandordirs; Name: "{app}\tesseract"
