; TokenSafe Windows installer (Inno Setup 6).
;
; The .exe bundles the engine tree for one git tag and hands the runtime work to
; installer\bootstrap.ps1, so a machine with neither CPython nor Node still ends
; up with a working `tokensafe` command (the pinned CPython is downloaded from
; bin\python-runtime.json and verified by SHA-256).
;
; Built and, when signing credentials are configured, signed by
; .github/workflows/installer.yml on windows-latest:
;   ISCC.exe /DAppVersion=<version> /DSourceRoot=<repo> /DOutputDir=<out> installer\tokensafe.iss
;
; Install scope: per-user, no UAC (PrivilegesRequired=lowest), so the PATH entry
; lives in HKCU\Environment and is removed again on uninstall.

#ifndef AppVersion
  #define AppVersion "0.0.0-dev"
#endif
#ifndef SourceRoot
  #define SourceRoot ".."
#endif
#ifndef OutputDir
  #define OutputDir "output"
#endif

[Setup]
AppId={{8E3B1F2C-6A4D-4E59-9C2B-7F1A5D3C9E60}
; Inno does not guard concurrent instances by default: a browser "Open" plus a
; double-click started two Setups that installed over each other. The mutex
; turns the second instance into "Setup is already running" instead.
SetupMutex=TokenSafeSetup
AppName=TokenSafe
AppVersion={#AppVersion}
AppVerName=TokenSafe {#AppVersion}
AppPublisher=TokenSafe
AppPublisherURL=https://tokensafe.dev
AppSupportURL=https://tokensafe.dev/docs
AppUpdatesURL=https://tokensafe.dev/docs
DefaultDirName={autopf}\TokenSafe
DefaultGroupName=TokenSafe
DisableProgramGroupPage=yes
LicenseFile={#SourceRoot}\LICENSE
OutputDir={#OutputDir}
OutputBaseFilename=TokenSafe-Setup-{#AppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
; Per-user install: no elevation prompt, PATH goes to HKCU\Environment.
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
ChangesEnvironment=yes
UninstallDisplayName=TokenSafe
; The tree carries ~40 MB of python sources and docs; the installer itself stays
; around that size, the 47 MB runtime is downloaded on first install.

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[InstallDelete]
; Upgrades copy the new tree over the old one, but [Files] never deletes a
; file that dropped out of the payload. The skill renamed in 5.11
; (skills/token-optimizer -> tokensafe-context) stayed in {app}\skills and
; was copied into the Antigravity plugin, so the model kept loading the
; outdated SKILL.md. Wipe the bundled skills dir before [Files] restores it.
Type: filesandordirs; Name: "{app}\skills"

[Files]
Source: "{#SourceRoot}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; \
    Excludes: ".git\*, .github\*, tests\*, node_modules\*, dist\*, dist-installer\*, installer-output\*, tokensafe-out\*, data\*, __pycache__\*, *.pyc"

[Registry]
; Append-only and idempotent: NeedsAddPath keeps re-installs from duplicating the
; entry, expandsz keeps %USERPROFILE% and friends expandable in the user PATH.
Root: HKCU; Subkey: "Environment"; ValueType: expandsz; ValueName: "Path"; \
    ValueData: "{olddata};{app}\bin"; Check: NeedsAddPath('{app}\bin')

[Run]
; One console at the end of an interactive install: agent wiring, --dedupe and
; login. It used to open two windows (setup+repair, then a separate login),
; which looked like the installer had started twice; closing the one that ran
; --dedupe left the duplicate launchers behind, so the banner says to keep it
; open. A hidden, unattended `setup --all` can block forever on a prompt -
; that is exactly what a silent install must never do.
; --dedupe asks once (visible console) before removing an old npm/pip copy or a
; duplicate .exe tree: those kept winning PATH in new shells and brought the
; old version back.
Filename: "{cmd}"; Parameters: "/c echo. & echo === TokenSafe setup: keep this window open until it finishes === & echo. & ""{app}\bin\tokensafe.cmd"" setup --all & ""{app}\bin\tokensafe.cmd"" repair --restart-mcp --dedupe & echo. & echo === Agent setup finished; login is the last step === & ""{app}\bin\tokensafe.cmd"" login & echo. & pause"; \
    WorkingDir: "{app}"; \
    Description: "Configure the AI agents found on this machine and log in"; \
    Flags: postinstall skipifsilent

[UninstallRun]
; Inno runs [UninstallRun] before it deletes any file, so the engine is still
; on disk: unwire every agent config (hooks, MCP entries, rules, proxy routing)
; that points into {app}. Without this the agents kept launching deleted files
; after an uninstall. `uninstall --all` is non-interactive (force=True), so a
; hidden console cannot block on a prompt; a failure (engine never provisioned)
; just returns an exit code and the file removal proceeds.
Filename: "{cmd}"; Parameters: "/c ""{app}\bin\tokensafe.cmd"" uninstall --all"; \
    WorkingDir: "{app}"; Flags: runhidden waituntilterminated; \
    RunOnceId: "TokenSafeUnwireAgents"

[UninstallDelete]
; tokensafe.py / agy-tokens.py are created by bootstrap.ps1 after Inno has
; installed the tree, so the uninstaller has to name them explicitly or
; {app}\bin survives with two orphan entrypoints.
Type: files; Name: "{app}\bin\tokensafe.py"
Type: files; Name: "{app}\bin\agy-tokens.py"

[Code]
const
  BootstrapRelative = 'installer\bootstrap.ps1';

function NeedsAddPath(Param: string): Boolean;
var
  OrigPath: string;
  Entry: string;
begin
  Entry := ExpandConstant(Param);
  if not RegQueryStringValue(HKCU, 'Environment', 'Path', OrigPath) then
  begin
    Result := True;
    exit;
  end;
  Result := Pos(';' + Uppercase(Entry) + ';', ';' + Uppercase(OrigPath) + ';') = 0;
end;

function RemovePathEntry(OrigPath, Entry: string): string;
var
  Haystack, Needle: string;
  Position: Integer;
begin
  Haystack := ';' + Uppercase(OrigPath) + ';';
  Needle := ';' + Uppercase(Entry) + ';';
  Position := Pos(Needle, Haystack);
  if Position > 0 then
  begin
    Delete(Haystack, Position, Length(Needle) - 1);
    Haystack := Copy(Haystack, 2, Length(Haystack) - 2);
  end
  else
  begin
    Haystack := OrigPath;
  end;
  Result := Haystack;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  PowerShell, Params: string;
  ResultCode: Integer;
begin
  if CurStep <> ssPostInstall then
    exit;

  PowerShell := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
  Params := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' +
    ExpandConstant('{app}\' + BootstrapRelative) + '" -AppDir "' + ExpandConstant('{app}') +
    '" -Mode Provision';

  if (not Exec(PowerShell, Params, ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode))
     or (ResultCode <> 0) then
  begin
    // A scripted MsgBox is NOT suppressed by /SUPPRESSMSGBOXES: a silent install
    // blocked on an invisible dialog for seven minutes before this guard.
    if WizardSilent then
      Log('TokenSafe bootstrap failed (exit ' + IntToStr(ResultCode) + '); see %USERPROFILE%\.tokensafe\install.log')
    else
      MsgBox('TokenSafe was installed, but the runtime setup did not finish.' + #13#10 + #13#10 +
        'The log is at %USERPROFILE%\.tokensafe\install.log' + #13#10 + #13#10 +
        'Retry from a terminal with:' + #13#10 +
        '"' + ExpandConstant('{app}\bin\tokensafe.cmd') + '" setup --all',
        mbError, MB_OK);
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  CurrentPath, Entry: string;
begin
  if CurUninstallStep <> usPostUninstall then
    exit;

  Entry := ExpandConstant('{app}\bin');
  if RegQueryStringValue(HKCU, 'Environment', 'Path', CurrentPath) then
    RegWriteExpandStringValue(HKCU, 'Environment', 'Path', RemovePathEntry(CurrentPath, Entry));
end;
