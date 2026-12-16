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
DisableDirPage=no
DisableReadyPage=no
; Never append the legacy recursive deletion rules to the new uninstall log.
UninstallLogMode=overwrite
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

[Messages]
ReadyLabel1=请仅将溯光用于您有合法访问权限的内容。%nUse Aletheia Nexus only for content you have permission to access.

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Dirs]
; The build supplies only packaged directories. Nonempty ones remain in place.
#include OwnedDirs

[Files]
Source: "{#StagingDir}\an-owned-files.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StagingDir}\*"; DestDir: "{app}"; Excludes: "\an-owned-files.txt"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppShortcutName}"; Filename: "{app}\launch_workbench.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\python\python.exe"; Comment: "启动溯光本地科研工作台"
Name: "{autoprograms}\Aletheia Nexus CLI"; Filename: "{app}\aletheia-nexus.cmd"; Parameters: "--help"; WorkingDir: "{app}"; IconFilename: "{app}\python\python.exe"; Comment: "Aletheia Nexus Command-Line Interface"
Name: "{autodesktop}\{#MyAppShortcutName}"; Filename: "{app}\launch_workbench.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\python\python.exe"; Tasks: desktopicon; Comment: "启动溯光本地科研工作台"

[InstallDelete]
; Never recursively delete runtime directories at a user-selected destination.
Type: dirifempty; Name: "{app}\python\__pycache__"
Type: dirifempty; Name: "{app}\python\Lib\site-packages"
Type: dirifempty; Name: "{app}\poppler"
Type: dirifempty; Name: "{app}\tesseract"

[UninstallDelete]
; Inno removes individual installed files recorded in the current uninstall log.
Type: dirifempty; Name: "{app}\python\__pycache__"
Type: dirifempty; Name: "{app}\python\Lib\site-packages"
Type: dirifempty; Name: "{app}\poppler"
Type: dirifempty; Name: "{app}\tesseract"

[Code]
const
  OwnerIndex = 'an-owned-files.txt';
  AppKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{7D5D2E38-9E8A-4B46-A8B3-7A7C5E8F0900}_is1';

function RegisteredHere(const Root: String): Boolean;
var
  Location: String;
begin
  Result := RegQueryStringValue(HKA, AppKey, 'InstallLocation', Location) and
    (CompareText(RemoveBackslashUnlessRoot(Location), Root) = 0) and
    FileExists(Root + '\launch_workbench.cmd') and
    FileExists(Root + '\aletheia-nexus.cmd') and
    FileExists(Root + '\python\Lib\site-packages\aletheia_nexus\__init__.py');
end;

function ManagedTree(const Name: String): Boolean;
begin
  Result := (CompareText(Name, 'python') = 0) or (CompareText(Name, 'poppler') = 0) or
    (CompareText(Name, 'tesseract') = 0) or (CompareText(Name, 'third-party') = 0);
end;

function IsLegacyBuildFile(const Root, Rel: String): Boolean;
var
  ExpectedR3, ExpectedR4, Actual: String;
begin
  { Only unchanged R3/R4 Build A artifacts may remain outside the new
    index. Neither is installed or launched by this version. }
  Result := False;
  if CompareText(Rel, 'python\Lib\site-packages\aletheia_nexus-0.9.0.dist-info\direct_url.json') = 0 then begin
    ExpectedR3 := '1bffd38bdfb417a16c0d3d7cb74db89cd20fff8944502ed9804461c6b085572f';
    ExpectedR4 := 'c8f36aacef3354f8ae4dfba1d1d020879f85a4875ce66fbb06a989aae27ae3bd';
  end else if CompareText(Rel, 'python\Lib\site-packages\bin\aletheia-nexus.exe') = 0 then begin
    ExpectedR3 := '1831fd01a9ea2e7be343f75b4b859e8e6ce54a17ae2935faae5f0eb8f3c8c35d';
    ExpectedR4 := '1b96869fbeab8c03c5828e20787f06e3231acf36ec6ee46287ef7aac951bcb3d';
  end else
    Exit;
  try
    Actual := GetSHA256OfFile(Root + '\' + Rel);
    Result := (CompareText(Actual, ExpectedR3) = 0) or (CompareText(Actual, ExpectedR4) = 0);
  except
    Result := False;
  end;
end;

{ Never follow a junction. The previous installer did not have an index.
  For that transition, reserve newly introduced component paths explicitly. }
function CheckTree(const Root, Prefix: String; Incoming, Previous: TStringList;
                   HasPrevious: Boolean): Boolean;
var
  Entry: TFindRec;
  Rel: String;
  IsFolder, Relevant, Replaced: Boolean;
begin
  Result := True;
  if not FindFirst(Root + '\' + Prefix + '*', Entry) then Exit;
  try
    repeat
      if (Entry.Name <> '.') and (Entry.Name <> '..') then begin
        Rel := Prefix + Entry.Name;
        IsFolder := (Entry.Attributes and $10) <> 0;
        Replaced := Incoming.IndexOf(Rel) >= 0;
        Relevant := (Prefix <> '') or ManagedTree(Rel) or Replaced;
        if Relevant then begin
          if ((Entry.Attributes and $400) <> 0) or
             ((Prefix = '') and (ManagedTree(Rel) <> IsFolder)) or
             (IsFolder and Replaced) then begin
            Result := False;
            Exit;
          end;
          if IsFolder then begin
            if (not HasPrevious) and
               ((CompareText(Rel, 'third-party') = 0) or
                (CompareText(Rel, 'poppler\share') = 0)) then begin
              Result := False;
              Exit;
            end;
            Result := CheckTree(Root, Rel + '\', Incoming, Previous, HasPrevious);
          end else if Replaced then begin
            if HasPrevious then Result := Previous.IndexOf(Rel) >= 0;
          end else begin
            { Old bytecode is not an installed source file. Leave it alone. }
            Result := (Pos('\__pycache__\', Lowercase(Rel)) > 0) and
                      (CompareText(ExtractFileExt(Rel), '.pyc') = 0);
            if not Result then Result := IsLegacyBuildFile(Root, Rel);
          end;
          if not Result then Exit;
        end;
      end;
    until not FindNext(Entry);
  finally
    FindClose(Entry);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Root: String;
  Entry: TFindRec;
  Incoming, Previous: TStringList;
  HasPrevious: Boolean;
begin
  Root := RemoveBackslashUnlessRoot(ExpandConstant('{app}'));
  Result := '';
  if not DirExists(Root) then Exit;
  Result := 'Choose an empty installation folder. Existing files will not be replaced in an unrecognized or shared installation.';
  if FindFirst(Root, Entry) then begin
    FindClose(Entry);
    if (Entry.Attributes and $400) <> 0 then Exit;
  end;
  if not RegisteredHere(Root) then begin
    if FindFirst(Root + '\*', Entry) then begin
      try
        repeat
          if (Entry.Name <> '.') and (Entry.Name <> '..') then Exit;
        until not FindNext(Entry);
      finally
        FindClose(Entry);
      end;
    end;
    Result := '';
    Exit;
  end;
  Incoming := TStringList.Create;
  Previous := TStringList.Create;
  try
    ExtractTemporaryFile(OwnerIndex);
    Incoming.LoadFromFile(ExpandConstant('{tmp}\') + OwnerIndex);
    Incoming.Sorted := True;
    HasPrevious := FileExists(Root + '\' + OwnerIndex);
    if HasPrevious then begin
      Previous.LoadFromFile(Root + '\' + OwnerIndex);
      Previous.Sorted := True;
    end;
    if CheckTree(Root, '', Incoming, Previous, HasPrevious) then Result := '';
  finally
    Previous.Free;
    Incoming.Free;
  end;
end;
