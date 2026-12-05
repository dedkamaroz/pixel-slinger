; Pixel Slinger installer - build with:
;   "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" installer\pixel-slinger.iss
; Output: installer\Output\PixelSlinger-Setup.exe
;
; Installs per user (no admin) into %LOCALAPPDATA%\PixelSlinger:
;   - the app itself, checked out from GitHub, so start.bat's auto-update keeps working
;   - a private Python (official embeddable build) in .python\ - nothing system-wide
;   - a private MinGit in .mingit\, only when Git is not already installed
;   - cloudflared.exe for the public tunnel
;   - .env holding the API keys typed on the keys page
; Every download is pinned to a version and checked against its SHA-256. To move to a
; newer version, change the URL and the hash together (both are published by the vendor).

#define AppName "Pixel Slinger"
#define AppVersion "1.0.0"
#define RepoUrl "https://github.com/dedkamaroz/pixel-slinger.git"

#define PyUrl "https://www.python.org/ftp/python/3.15.2/python-3.15.2-embed-amd64.zip"
#define PySha "d012f3aa29cf07436dae8aea1fec0fd195c2612a0b059b1f915ae0afb9ad1f62"
#define GitUrl "https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/MinGit-2.56.1.2-64-bit.zip"
#define GitSha "e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28"
#define CfUrl "https://github.com/cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-windows-amd64.exe"
#define CfSha "d0e5ea55d46d0d28e5b55029f5a960b08751594634eb75e43652aeeb0082bcba"

[Setup]
AppId={{C25C1F5D-E097-4421-8093-74BC723EAB13}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=dedkamaroz
AppPublisherURL=https://github.com/dedkamaroz/pixel-slinger
DefaultDirName={localappdata}\PixelSlinger
DefaultGroupName={#AppName}
PrivilegesRequired=lowest
DisableWelcomePage=no
; One known folder, owned by the app: the uninstaller only ever deletes what it put there.
DisableDirPage=yes
DisableProgramGroupPage=yes
; Dark, on the app's own background colour, with its name in its own font and colours.
WizardStyle=modern dark includetitlebar
WizardBackColor=#101315
WizardImageFile=images\wizard-100.png,images\wizard-200.png
WizardImageBackColor=#101315
WizardSmallImageFile=images\small-100.png,images\small-200.png
WizardSmallImageBackColor=#101315
WizardSizePercent=120
ArchiveExtraction=full
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=Output
OutputBaseFilename=PixelSlinger-Setup
Compression=lzma2
SolidCompression=yes
UninstallDisplayName={#AppName}
SetupLogging=yes

[Messages]
WelcomeLabel2=This will install [name] on your computer.%n%nBEFORE YOU CONTINUE: you need at least one API key from one of the 7 supported providers to finish this install - Kling AI, BytePlus ModelArk, fal.ai, QwenCloud, Google Gemini, Bria or bfl.ai. Setup will not continue without one.%n%nOne key that covers images and one that covers videos is strongly recommended. You can add or change keys any time later from the Start Menu: "Pixel Slinger - API keys".%n%nNothing is installed until you click Install.

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
; Downloaded into {tmp} on the Ready page (NextButtonClick below), then laid out here so
; the uninstaller tracks them.
Source: "{tmp}\python.zip"; DestDir: "{app}\.python"; Flags: external extractarchive recursesubdirs createallsubdirs ignoreversion
Source: "{tmp}\cloudflared.exe"; DestDir: "{app}"; Flags: external ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\start.bat"; WorkingDir: "{app}"
Name: "{group}\{#AppName} - API keys"; Filename: "{win}\notepad.exe"; Parameters: """{app}\.env"""; Comment: "Add or change your provider API keys, then restart Pixel Slinger"
Name: "{group}\Stop {#AppName}"; Filename: "{app}\stop.bat"; WorkingDir: "{app}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\start.bat"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\start.bat"; WorkingDir: "{app}"; Description: "Start {#AppName} now"; Flags: postinstall nowait shellexec skipifsilent

[Code]
const
  KEY_COUNT = 7;

var
  KeyPage: TWizardPage;
  KeyEdits: array[0..6] of TNewEdit;
  ShowKeys: TNewCheckBox;
  DownloadPage: TDownloadWizardPage;
  KeyNames, KeyLabels: array[0..6] of String;
  KeyImage, KeyVideo: array[0..6] of Boolean;
  HaveSystemGit: Boolean;
  PrefilledDir: String;

{ --- the keys --------------------------------------------------------------- }

procedure DefineKeys;
begin
  KeyNames[0] := 'KLINGAI_API_KEY';   KeyLabels[0] := 'Kling AI  (video)';                    KeyImage[0] := False; KeyVideo[0] := True;
  KeyNames[1] := 'BYTEPLUS_API_KEY';  KeyLabels[1] := 'BytePlus ModelArk  (image + video)';   KeyImage[1] := True;  KeyVideo[1] := True;
  KeyNames[2] := 'FAL_KEY';           KeyLabels[2] := 'fal.ai  (image + video)';              KeyImage[2] := True;  KeyVideo[2] := True;
  KeyNames[3] := 'QWENCLOUD_API_KEY'; KeyLabels[3] := 'QwenCloud  (image + video)';           KeyImage[3] := True;  KeyVideo[3] := True;
  KeyNames[4] := 'GEMINI_API_KEY';    KeyLabels[4] := 'Google Gemini  (image + video)';       KeyImage[4] := True;  KeyVideo[4] := True;
  KeyNames[5] := 'BRIA_API_KEY';      KeyLabels[5] := 'Bria  (image)';                        KeyImage[5] := True;  KeyVideo[5] := False;
  KeyNames[6] := 'BFL_API_KEY';       KeyLabels[6] := 'bfl.ai  (image)';                      KeyImage[6] := True;  KeyVideo[6] := False;
end;

function EnvPath: String;
begin
  Result := ExpandConstant('{app}\.env');
end;

{ The name in a NAME=value line, matched the way server.py reads .env: split at the first
  "=", trim both sides. '' for a line with no "=". }
function EnvName(const Line: String): String;
var
  P: Integer;
begin
  P := Pos('=', Line);
  if P = 0 then Result := '' else Result := Trim(Copy(Line, 1, P - 1));
end;

{ The value of Name in .env lines; the last one wins, as in server.py. }
function ExistingKey(const Lines: TArrayOfString; const Name: String): String;
var
  I: Integer;
begin
  Result := '';
  for I := 0 to GetArrayLength(Lines) - 1 do
    if CompareText(EnvName(Lines[I]), Name) = 0 then
      Result := Trim(Copy(Lines[I], Pos('=', Lines[I]) + 1, MaxInt));
end;

procedure ShowKeysClick(Sender: TObject);
var
  I: Integer;
begin
  for I := 0 to KEY_COUNT - 1 do
    if ShowKeys.Checked then KeyEdits[I].PasswordChar := #0 else KeyEdits[I].PasswordChar := '*';
end;

procedure CreateKeyPage;
var
  I, Top: Integer;
  Lbl: TNewStaticText;
  Note: TNewStaticText;
begin
  KeyPage := CreateCustomPage(wpSelectDir, 'API keys',
    'Enter at least one. Leave the providers you do not use blank.');
  Note := TNewStaticText.Create(KeyPage);
  Note.Parent := KeyPage.Surface;
  Note.WordWrap := True;
  Note.Width := KeyPage.SurfaceWidth;
  Note.Caption := 'Keys stay on this computer, in the .env file of the install folder. ' +
    'One key that covers images and one that covers videos is recommended. ' +
    'Change them later from the Start Menu: "Pixel Slinger - API keys".';
  Top := Note.Top + Note.Height + ScaleY(10);
  for I := 0 to KEY_COUNT - 1 do begin
    Lbl := TNewStaticText.Create(KeyPage);
    Lbl.Parent := KeyPage.Surface;
    Lbl.Caption := KeyLabels[I];
    Lbl.Top := Top + ScaleY(3);
    KeyEdits[I] := TNewEdit.Create(KeyPage);
    KeyEdits[I].Parent := KeyPage.Surface;
    KeyEdits[I].Left := ScaleX(210);
    KeyEdits[I].Top := Top;
    KeyEdits[I].Width := KeyPage.SurfaceWidth - ScaleX(210);
    KeyEdits[I].PasswordChar := '*';
    Top := Top + KeyEdits[I].Height + ScaleY(6);
  end;
  ShowKeys := TNewCheckBox.Create(KeyPage);
  ShowKeys.Parent := KeyPage.Surface;
  ShowKeys.Caption := 'Show keys';
  ShowKeys.Top := Top + ScaleY(2);
  ShowKeys.Width := ScaleX(200);
  ShowKeys.Height := ScaleY(22);
  ShowKeys.OnClick := @ShowKeysClick;
end;

{ Fill the boxes from the destination's .env (reinstall / repair), or clear them. }
procedure PrefillKeys;
var
  Lines: TArrayOfString;
  I: Integer;
begin
  if not LoadStringsFromFile(EnvPath, Lines) then SetArrayLength(Lines, 0);
  for I := 0 to KEY_COUNT - 1 do
    KeyEdits[I].Text := ExistingKey(Lines, KeyNames[I]);
end;

function CheckKeys: Boolean;
var
  I, Count: Integer;
  Img, Vid: Boolean;
  Missing: String;
begin
  Count := 0; Img := False; Vid := False;
  for I := 0 to KEY_COUNT - 1 do begin
    KeyEdits[I].Text := Trim(KeyEdits[I].Text);
    if KeyEdits[I].Text <> '' then begin
      Count := Count + 1;
      Img := Img or KeyImage[I];
      Vid := Vid or KeyVideo[I];
    end;
  end;
  if Count = 0 then begin
    SuppressibleMsgBox('Enter at least one API key to continue.' + #13#13 +
      'Pixel Slinger cannot generate anything without one. Get a key from any of the ' +
      'listed providers, then run this installer again.', mbError, MB_OK, IDOK);
    Result := False;
    Exit;
  end;
  Missing := '';
  if not Img then Missing := 'images';
  if not Vid then Missing := 'videos';
  if Missing <> '' then
    Result := SuppressibleMsgBox('None of these keys covers ' + Missing + ', so those tabs will not run ' +
      'until you add one (Start Menu: "Pixel Slinger - API keys").' + #13#13 +
      'Continue anyway?', mbConfirmation, MB_YESNO, IDYES) = IDYES
  else
    Result := True;
end;

{ Write the keys into .env, keeping every other line (tunnel settings, comments) as it was.
  Runs before any file is installed, so a failure stops Setup instead of finishing without
  keys. An existing .env that cannot be read is never treated as missing; the new file is
  written beside it first, and the old one is kept as .env.bak. }
function WriteKeys: String;
var
  Lines: TArrayOfString;
  I, J, N: Integer;
  Found: Boolean;
  Env, Tmp: String;
begin
  Result := '';
  Env := EnvPath;
  Tmp := Env + '.new';
  if FileExists(Env) then begin
    if not LoadStringsFromFile(Env, Lines) then begin
      Result := 'Could not read the existing ' + Env + ' - close any program that has it open and try again.';
      Exit;
    end;
  end else
    SetArrayLength(Lines, 0);
  for I := 0 to KEY_COUNT - 1 do begin
    Found := False;
    N := GetArrayLength(Lines);
    for J := 0 to N - 1 do
      if CompareText(EnvName(Lines[J]), KeyNames[I]) = 0 then begin
        Lines[J] := KeyNames[I] + '=' + KeyEdits[I].Text;
        Found := True;
      end;
    if not Found then begin
      SetArrayLength(Lines, N + 1);
      Lines[N] := KeyNames[I] + '=' + KeyEdits[I].Text;
    end;
  end;
  if not SaveStringsToUTF8FileWithoutBOM(Tmp, Lines, False) then begin
    Result := 'Could not write ' + Tmp + '.';
    Exit;
  end;
  if FileExists(Env) then begin
    if not CopyFile(Env, Env + '.bak', False) then begin
      Result := 'Could not back up ' + Env + ' before updating it.';
      Exit;
    end;
    DeleteFile(Env);
  end;
  if not RenameFile(Tmp, Env) then
    Result := 'Could not save ' + Env + '. Your previous keys are in ' + Env + '.bak.';
end;

{ --- git ---------------------------------------------------------------------- }

// /privategit=1 forces the private MinGit even when Git is installed (tests that path).
function SystemGitPresent: Boolean;
var
  Code: Integer;
begin
  if ExpandConstant('{param:privategit|0}') = '1' then begin
    Result := False;
    Exit;
  end;
  Result := Exec(ExpandConstant('{cmd}'), '/c git --version', '', SW_HIDE, ewWaitUntilTerminated, Code)
            and (Code = 0);
end;

{ Run one git command in the install folder; the private MinGit when there is no system Git. }
function Git(const Params: String): Boolean;
var
  Code: Integer;
  Exe: String;
begin
  if HaveSystemGit then
    Result := Exec(ExpandConstant('{cmd}'), '/c git ' + Params, ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code)
  else begin
    Exe := ExpandConstant('{app}\.mingit\cmd\git.exe');
    Result := Exec(Exe, Params, ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
  end;
  Result := Result and (Code = 0);
  Log(Format('git %s -> %d', [Params, Code]));
end;

function AppFilesPresent: Boolean;
begin
  Result := FileExists(ExpandConstant('{app}\start.bat')) and FileExists(ExpandConstant('{app}\server.py'))
            and FileExists(ExpandConstant('{app}\index.html'));
end;

{ Get the app into the install folder.
  - A working checkout (it has a commit): fast-forward it, then restore any app file that
    was deleted. checkout-index without -f never overwrites a file that exists, so local
    edits survive. A failed pull is not fatal; start.bat pulls again on every launch.
  - Anything else (first install, or an earlier attempt that stopped half way): init,
    fetch and check out main. "git clone" refuses a folder that already holds files, hence
    init + fetch. The checkout is not forced: if a file is in the way, it stops and says so
    rather than overwriting it. }
function SyncRepo: String;
begin
  Result := '';
  if DirExists(ExpandConstant('{app}\.git')) and Git('rev-parse -q --verify HEAD') then begin
    if not Git('pull --ff-only origin main') then
      Log('Existing checkout could not be fast-forwarded; keeping it as it is.');
    Git('checkout-index -a -q');
  end else if not (Git('init -q')
                   and (Git('remote remove origin') or True)
                   and Git('remote add origin {#RepoUrl}')
                   and Git('fetch -q origin main')
                   and Git('checkout -q -B main origin/main')) then begin
    Result := 'Could not download Pixel Slinger from GitHub ({#RepoUrl}).' + #13#13 +
      'Check the internet connection and click Back, then Install, to try again. If it keeps ' +
      'failing, files already in ' + ExpandConstant('{app}') + ' may be in the way - move them out.';
    Exit;
  end;
  if not AppFilesPresent then
    Result := 'The Pixel Slinger files in ' + ExpandConstant('{app}') + ' are incomplete. ' +
      'Click Back, then Install, to try again.';
end;

{ Stop a running copy so its Python and cloudflared are not locked. stop.bat /q does not
  pause; the piped newline covers an older stop.bat that still does. If something is still
  locked, Inno's own file copy reports it with Retry / Abort. }
procedure StopRunningApp;
var
  Code: Integer;
begin
  if FileExists(ExpandConstant('{app}\stop.bat')) then
    Exec(ExpandConstant('{cmd}'), '/c echo.| "' + ExpandConstant('{app}\stop.bat') + '" /q',
         ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
end;

{ --- wizard flow -------------------------------------------------------------- }

procedure InitializeWizard;
begin
  DefineKeys;
  CreateKeyPage;
  DownloadPage := CreateDownloadPage(SetupMessage(msgWizardPreparing), SetupMessage(msgPreparingDesc), nil);
  DownloadPage.ShowBaseNameInsteadOfUrl := True;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  // Reload the boxes only when the destination changed, so going Back and Next again keeps
  // what was typed, and keys from one folder never land in another.
  if (CurPageID = KeyPage.ID) and (CompareText(WizardDirValue, PrefilledDir) <> 0) then begin
    PrefillKeys;
    PrefilledDir := WizardDirValue;
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = KeyPage.ID then
    Result := CheckKeys
  else if CurPageID = wpReady then begin
    HaveSystemGit := SystemGitPresent;
    DownloadPage.Clear;
    DownloadPage.Add('{#PyUrl}', 'python.zip', '{#PySha}');
    DownloadPage.Add('{#CfUrl}', 'cloudflared.exe', '{#CfSha}');
    if not HaveSystemGit then
      DownloadPage.Add('{#GitUrl}', 'mingit.zip', '{#GitSha}');
    DownloadPage.Show;
    try
      try
        DownloadPage.Download;
      except
        if not DownloadPage.AbortedByUser then
          SuppressibleMsgBox(AddPeriod(Format('%s: %s', [DownloadPage.LastBaseNameOrUrl, GetExceptionMessage])) + #13#13 +
            'Check the internet connection and try again.', mbCriticalError, MB_OK, IDOK);
        Result := False;
      end;
    finally
      DownloadPage.Hide;
    end;
  end;
end;

{ Runs before any file is installed: a failure here stops Setup cleanly with the message,
  and running Setup again picks up where it stopped. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  ForceDirectories(ExpandConstant('{app}'));
  StopRunningApp;
  if not HaveSystemGit then
    try
      ExtractArchive(ExpandConstant('{tmp}\mingit.zip'), ExpandConstant('{app}\.mingit'), '', True, nil);
    except
      Result := 'Could not unpack Git: ' + GetExceptionMessage;
      Exit;
    end;
  Result := SyncRepo;
  if Result = '' then Result := WriteKeys;
end;

{ --- uninstall ------------------------------------------------------------------ }
{ Deletes only what Setup and the app put in the folder: the files git tracks, the private
  runtimes and the app's generated files. The user's data goes only if they say so, and
  anything else found there is left alone. }

var
  DeleteUserData: Boolean;
  Tracked: TArrayOfString;

function AppPath(const Rel: String): String;
begin
  Result := ExpandConstant('{app}') + '\' + Rel;
end;

{ The files git tracks, read before anything is removed. Empty if no git can be run, in
  which case the app's own files are left in place. }
procedure ReadTrackedFiles;
var
  Code: Integer;
  Captured: TExecOutput;
  Ok: Boolean;
begin
  SetArrayLength(Tracked, 0);
  if not DirExists(AppPath('.git')) then Exit;
  if FileExists(AppPath('.mingit\cmd\git.exe')) then
    Ok := ExecAndCaptureOutput(AppPath('.mingit\cmd\git.exe'), 'ls-files', ExpandConstant('{app}'),
                               SW_SHOWNORMAL, ewWaitUntilTerminated, Code, Captured)
  else
    Ok := ExecAndCaptureOutput(ExpandConstant('{cmd}'), '/c git ls-files', ExpandConstant('{app}'),
                               SW_SHOWNORMAL, ewWaitUntilTerminated, Code, Captured);
  if Ok and (Code = 0) then Tracked := Captured.StdOut;
  Log(Format('git ls-files: %d tracked files', [GetArrayLength(Tracked)]));
end;

procedure DeletePattern(const Pattern: String);
begin
  DelTree(AppPath(Pattern), False, True, False);
end;

procedure DeleteDir(const Rel: String);
begin
  if DirExists(AppPath(Rel)) then DelTree(AppPath(Rel), True, True, True);
end;

{ Remove directories left empty, deepest first. RemoveDir refuses a non-empty one. }
procedure RemoveEmptyDirs(const Dir: String);
var
  F: TFindRec;
begin
  if FindFirst(Dir + '\*', F) then
    try
      repeat
        if (F.Name <> '.') and (F.Name <> '..') and (F.Attributes and FILE_ATTRIBUTE_DIRECTORY <> 0) then
          RemoveEmptyDirs(Dir + '\' + F.Name);
      until not FindNext(F);
    finally
      FindClose(F);
    end;
  RemoveDir(Dir);
end;

procedure CleanInstallFolder;
var
  I: Integer;
  Rel: String;
begin
  for I := 0 to GetArrayLength(Tracked) - 1 do begin
    Rel := Trim(Tracked[I]);
    StringChangeEx(Rel, '/', '\', True);
    if (Rel <> '') and (Pos('..', Rel) = 0) then DeleteFile(AppPath(Rel));
  end;
  if GetArrayLength(Tracked) > 0 then DeleteDir('.git');
  DeleteDir('.mingit'); DeleteDir('.python'); DeleteDir('__pycache__'); DeleteDir('tunnel');
  DeletePattern('cloudflared.exe'); DeletePattern('.server.pid'); DeletePattern('server.log');
  DeletePattern('.ssh_known_hosts'); DeletePattern('.env.new');
  if DeleteUserData then begin
    DeleteDir('outputs'); DeleteDir('uploads'); DeleteDir('video_reference'); DeleteDir('config_backups');
    DeletePattern('.env'); DeletePattern('.env.bak');
    DeletePattern('user_config.json'); DeletePattern('user_config.json.*');
    DeletePattern('config.json'); DeletePattern('config.json.*');
  end;
  RemoveEmptyDirs(ExpandConstant('{app}'));
end;

// Silent uninstalls answer No to deleting data; /deletedata=1 answers Yes instead.
function DeleteDataDefault: Integer;
begin
  if ExpandConstant('{param:deletedata|0}') = '1' then Result := IDYES else Result := IDNO;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Code: Integer;
begin
  if CurUninstallStep = usUninstall then begin
    if FileExists(AppPath('stop.bat')) then
      Exec(ExpandConstant('{cmd}'), '/c echo.| "' + AppPath('stop.bat') + '" /q',
           ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
    ReadTrackedFiles;
    DeleteUserData := SuppressibleMsgBox(
      'Also delete your saved results (outputs), uploads, saved prompts, settings and API keys?' + #13#13 +
      'Choose No to keep them in ' + ExpandConstant('{app}') + ' for a later reinstall.',
      mbConfirmation, MB_YESNO or MB_DEFBUTTON2, DeleteDataDefault) = IDYES;
  end;
  if CurUninstallStep = usPostUninstall then CleanInstallFolder;
end;
