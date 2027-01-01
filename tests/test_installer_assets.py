"""Windows .exe installer assets (installer/tokensafe.iss + bootstrap.ps1).

The .exe is the only install path that needs neither Python, Node nor Git Bash,
and it cannot be exercised on macOS or in the Linux test job. What CI can do is
pin the invariants that keep it honest: the bootstrapper must verify the same
SHA-256 pin the npm launcher uses, the installer must stay per-user so it needs
no admin rights, and the workflow must run the bootstrapper before packaging.
"""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import json
import re
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INSTALLER_DIR = PROJECT_ROOT / "installer"
ISS_PATH = INSTALLER_DIR / "tokensafe.iss"
BOOTSTRAP_PATH = INSTALLER_DIR / "bootstrap.ps1"
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "installer.yml"
MANIFEST_PATH = PROJECT_ROOT / "bin" / "python-runtime.json"


class WindowsInstallerAssetsTest(unittest.TestCase):
    def test_assets_exist(self):
        for path in (ISS_PATH, BOOTSTRAP_PATH, WORKFLOW_PATH):
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), f"missing {path}")

    def test_installer_is_per_user_and_on_the_path(self):
        source = ISS_PATH.read_text(encoding="utf-8")
        # Elevation would make the PATH edit machine-wide and the login prompt
        # impossible to skip in managed environments.
        self.assertIn("PrivilegesRequired=lowest", source)
        # Append-only HKCU PATH entry, preserved as expandsz so %USERPROFILE%
        # keeps expanding, and removed again on uninstall.
        self.assertIn("ChangesEnvironment=yes", source)
        self.assertIn('Root: HKCU; Subkey: "Environment"; ValueType: expandsz', source)
        self.assertIn("NeedsAddPath", source)
        self.assertIn("CurUninstallStepChanged", source)

    def test_installer_blocks_a_second_instance(self):
        source = ISS_PATH.read_text(encoding="utf-8")
        # Inno does not guard concurrent instances on its own; two launches of
        # the same Setup installed over the same tree. The mutex turns the
        # second one into "Setup is already running".
        self.assertIn("SetupMutex=TokenSafeSetup", source)

    def test_finish_page_runs_one_console(self):
        source = ISS_PATH.read_text(encoding="utf-8")
        run_block = source.split("[Run]", 1)[1].split("[UninstallRun]", 1)[0]
        # Two Finish-page windows looked like a second installation, and
        # closing the one that ran --dedupe left the duplicate launchers
        # behind. Agent wiring, dedupe and login share one visible console.
        self.assertEqual(run_block.count("Filename:"), 1)
        self.assertIn("setup --all", run_block)
        self.assertIn("repair --restart-mcp --dedupe", run_block)
        self.assertIn("login", run_block)
        self.assertIn("keep this window open", run_block)

    def test_uninstaller_removes_bootstrap_generated_entrypoints(self):
        source = ISS_PATH.read_text(encoding="utf-8")
        # tokensafe.py / agy-tokens.py are created by bootstrap.ps1 after Inno
        # installs the tree; without an explicit entry the uninstaller leaves
        # them behind and {app}\bin is never empty.
        self.assertIn("[UninstallDelete]", source)
        self.assertIn(r'{app}\bin\tokensafe.py', source)
        self.assertIn(r'{app}\bin\agy-tokens.py', source)

    def test_upgrade_wipes_the_bundled_skills_directory_first(self):
        source = ISS_PATH.read_text(encoding="utf-8")
        # [Files] never deletes a file that dropped out of the payload, so the
        # pre-5.11 skill dir survived an upgrade in {app}\skills and was copied
        # into the Antigravity plugin. Wipe it before [Files] restores it.
        self.assertIn("\n[InstallDelete]", source)
        install_delete = source.split("\n[InstallDelete]", 1)[1].split("\n[Files]", 1)[0]
        self.assertIn(r'Type: filesandordirs; Name: "{app}\skills"', install_delete)

    def test_installer_runs_the_bootstrapper(self):
        source = ISS_PATH.read_text(encoding="utf-8")
        self.assertIn("bootstrap.ps1", source)
        # Provisioning is unattended and must stay that way: the interactive
        # agent wiring runs from the Finish page, never inside a hidden process
        # that can block on a prompt (a silent install hung exactly like that).
        self.assertIn("-Mode Provision", source)
        self.assertNotIn("-Mode Setup", source)
        self.assertIn("setup --all", source)
        # A failed bootstrap must surface the log path, not a silent no-op.
        self.assertIn("install.log", source)
        # And it must never open a dialog in a silent install: a scripted MsgBox
        # is not covered by /SUPPRESSMSGBOXES and blocks the process forever.
        self.assertIn("if WizardSilent then", source)

    def test_bootstrap_installs_the_optional_grammars(self):
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertIn("optional_deps", manifest)
        self.assertIn("tree-sitter-python", manifest["optional_deps"])
        self.assertIn("tree-sitter-typescript", manifest["optional_deps"])
        source = BOOTSTRAP_PATH.read_text(encoding="utf-8")
        self.assertIn("Install-Accelerators", source)
        self.assertIn("optional_deps", source)
        self.assertIn("TOKENSAFE_SKIP_ACCELERATORS", source)
        # The smoke test exercises the same path, so CI proves the wheels land.
        self.assertIn("Install-Accelerators -Python $Script:Python", source)
        launcher = (PROJECT_ROOT / "bin" / "tokensafe.js").read_text(encoding="utf-8")
        self.assertIn("manifest.optional_deps", launcher)

    def test_bootstrap_verifies_the_same_pin_as_the_launcher(self):
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        target = manifest["targets"]["win32-x64"]
        source = BOOTSTRAP_PATH.read_text(encoding="utf-8")

        # The digest comes from the manifest at runtime - no second copy to rot.
        self.assertIn("bin\\python-runtime.json", source)
        self.assertIn("Get-FileHash", source)
        self.assertIn("SHA256", source)
        # The download must be verified before it is extracted.
        self.assertLess(source.index("Get-FileHash"), source.index("'-xzf'"))
        # And it must land in the layout the npm launcher recognises.
        self.assertIn("'python\\python.exe'", source)
        self.assertIn(".complete", source)
        self.assertTrue(target["asset"].endswith("-install_only.tar.gz"))

    def test_bootstrap_never_trusts_the_store_alias(self):
        source = BOOTSTRAP_PATH.read_text(encoding="utf-8")
        self.assertIn("WindowsApps", source)
        self.assertIn("TOKENSAFE_FORCE_MANAGED_RUNTIME", source)
        self.assertIn("tokensafe.cmd", source)

    def test_workflow_smoke_tests_before_packaging_and_signs_when_configured(self):
        source = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn("bootstrap.ps1", source)
        self.assertIn("ISCC.exe", source)
        self.assertLess(
            source.index("Smoke-test the bootstrapper"), source.index("Build the installer")
        )
        # The service and its action were renamed (Trusted Signing -> Artifact
        # Signing); the workflow must track the current name, not the legacy one.
        self.assertRegex(source, r"Azure/artifact-signing-action@[0-9a-f]{40}\b.*v2")
        self.assertIn("signing-account-name", source)
        # Signing must be conditional: the repository has to build without the
        # Azure secrets, otherwise nobody can fork or reproduce a build.
        self.assertIn("env.HAS_SIGNING", source)
        # The artifact must reach the tag's release.
        self.assertIn("gh release upload", source)
        self.assertRegex(source, r"tags:\s*\n\s*- 'v\*'")

    def test_runtime_manifest_is_what_the_bootstrapper_reads(self):
        source = BOOTSTRAP_PATH.read_text(encoding="utf-8")
        # The bootstrapper maps PROCESSOR_ARCHITECTURE to a manifest key.
        self.assertRegex(source, r"targets\.\$arch")
        self.assertIn("'win32-x64'", source)
        self.assertIn("'win32-arm64'", source)
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertIn("win32-x64", manifest["targets"])
        self.assertIn("win32-arm64", manifest["targets"])

    def test_bootstrap_creates_git_bash_shim_for_installed_trees(self):
        source = BOOTSTRAP_PATH.read_text(encoding="utf-8")
        self.assertIn("Write-PosixShim", source)
        self.assertIn("tokensafe-gitbash-shim", source)
        self.assertIn("tokensafe.py", source)
        self.assertIn("agy-tokens.py", source)
        # UTF-8 without BOM + LF-only so Git Bash #!/bin/sh never sees a BOM.
        self.assertIn("UTF8Encoding $false", source)
        # Must not rewrite bin/tokensafe in a .git checkout during CI builds.
        self.assertIn("Join-Path $AppDir '.git'", source)
        # Provision/Setup must invoke tokensafe.py once New-CliShims replaces bin/tokensafe.
        self.assertIn("$cliEntry", source)
        # A corrupted tree (shim present, entry deleted) must fail loudly instead
        # of producing a .cmd that feeds a shell script to python.
        self.assertIn("tokensafe.py is missing", source)

    def test_bootstrap_writes_cmd_shims_only_when_changed(self):
        source = BOOTSTRAP_PATH.read_text(encoding="utf-8")
        self.assertIn("function Write-CmdShimIfChanged", source)
        self.assertIn("$existing -ceq $Content", source)
        self.assertIn("[System.IO.File]::WriteAllText($Path, $Content, [System.Text.Encoding]::ASCII)", source)
        self.assertIn("Write-CmdShimIfChanged -Path (Join-Path $bin 'tokensafe.cmd') -Content $content", source)
        self.assertIn("Write-CmdShimIfChanged -Path (Join-Path $bin 'agy-tokens.cmd') -Content $agyContent", source)
        self.assertNotIn("Set-Content -Path (Join-Path $bin 'tokensafe.cmd')", source)
        self.assertNotIn("Set-Content -Path (Join-Path $bin 'agy-tokens.cmd')", source)

if __name__ == "__main__":
    unittest.main()
