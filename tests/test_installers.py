from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_package_keeps_python_floor_at_311() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.11"' in pyproject
    assert '{ name = "agent0ai" }' in pyproject


@pytest.mark.parametrize("first_owner", ["cli", "lite-in-bin", "lite-on-path"])
def test_install_claims_only_available_shorthand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_owner: str,
) -> None:
    from agent_zero_cli.install_alias import register_alias

    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts == {"a0cli": "agent_zero_cli.__main__:main"}
    bin_dir = tmp_path / "uv bin"
    lite_bin = tmp_path / "lite bin"
    bin_dir.mkdir()
    lite_bin.mkdir()
    monkeypatch.setenv("PATH", str(lite_bin))
    ext = ".exe" if os.name == "nt" else ""
    canonical = bin_dir / f"a0cli{ext}"
    canonical.write_bytes(b"cli")
    canonical.chmod(0o755)
    alias = bin_dir / f"a0{ext}"
    existing = (lite_bin if first_owner == "lite-on-path" else bin_dir) / f"a0{ext}"
    if first_owner != "cli":
        existing.write_bytes(b"lite")
        existing.chmod(0o755)

    register_alias(bin_dir)
    register_alias(bin_dir)

    if first_owner == "cli":
        assert alias.samefile(canonical)
    else:
        assert existing.read_bytes() == b"lite"
        assert alias.exists() == (first_owner == "lite-in-bin")


def test_unix_installer_pins_managed_python() -> None:
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "--no-python-downloads" not in installer
    assert "LATEST_RELEASE_API_URL=" in installer
    assert "releases/latest" in installer
    assert "A0_PACKAGE_SPEC" in installer
    assert "A0_RUNTIME_CONSTRAINTS" in installer
    assert "A0_BUILD_CONSTRAINTS" in installer
    assert "A0_ALLOW_UNPINNED_UPDATE" in installer
    assert "fetch_latest_release_tag" in installer
    assert "constraints/a0-runtime.txt" in installer
    assert "constraints/a0-build.txt" in installer
    assert 'archive/refs/tags/$RELEASE_TAG.zip' in installer
    assert 'PYTHON_SPEC="${A0_PYTHON_SPEC:-3.12}"' in installer
    assert "--reinstall" in installer
    assert '--upgrade-package a0' in installer
    assert "wl-clipboard" in installer
    assert "xclip" in installer
    assert '--constraints "$RUNTIME_CONSTRAINTS"' in installer
    assert '--build-constraints "$BUILD_CONSTRAINTS"' in installer
    assert '--upgrade "$PACKAGE_SPEC"' not in installer


def test_unix_installer_is_sh_compatible() -> None:
    result = subprocess.run(
        ["sh", "-n", str(ROOT / "install.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer")
def test_unix_installer_preserves_replaced_legacy_entry_point(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    legacy = tmp_path / "tools/a0/bin/a0"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("old CLI")
    bin_dir.mkdir()
    existing = bin_dir / "a0"
    existing.write_text("owned by Lite")
    uv = bin_dir / "uv"
    uv.write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  "tool dir --bin") echo "$UV_TOOL_BIN_DIR";;\n'
        '  "tool dir") echo "$UV_TOOL_DIR";;\n'
        '  *) exit 99;;\nesac\n'
    )
    uv.chmod(0o755)
    result = subprocess.run(
        ["sh", str(ROOT / "install.sh")], capture_output=True, text=True,
        env=dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", UV_TOOL_BIN_DIR=str(bin_dir),
                 UV_TOOL_DIR=str(tmp_path / "tools"), A0_PACKAGE_SPEC=str(ROOT),
                 A0_RUNTIME_CONSTRAINTS=str(ROOT / "constraints/a0-runtime.txt"),
                 A0_BUILD_CONSTRAINTS=str(ROOT / "constraints/a0-build.txt")),
    )
    assert result.returncode == 1
    assert "still claims that path" in result.stderr
    assert existing.read_text() == "owned by Lite"


def test_windows_installer_pins_managed_python() -> None:
    installer = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "--no-python-downloads" not in installer
    assert "$LatestReleaseApiUrl" in installer
    assert "releases/latest" in installer
    assert "A0_PACKAGE_SPEC" in installer
    assert "A0_RUNTIME_CONSTRAINTS" in installer
    assert "A0_BUILD_CONSTRAINTS" in installer
    assert "A0_ALLOW_UNPINNED_UPDATE" in installer
    assert "Resolve-PackageSpec" in installer
    assert "EscapeDataString" in installer
    assert "constraints/a0-runtime.txt" in installer
    assert "constraints/a0-build.txt" in installer
    assert '$PythonSpec = if ($env:A0_PYTHON_SPEC) { $env:A0_PYTHON_SPEC } else { "3.12" }' in installer
    assert '$installArgs = @("tool", "install", "--reinstall", "--python", $PythonSpec, "--managed-python", "--upgrade-package", "a0")' in installer
    assert '"--constraints", $runtimeConstraints' in installer
    assert '"--build-constraints", $buildConstraints' in installer
    assert "Ensure-UvToolInstallBuildConstraints" in installer
    assert "Test-UvToolInstallOption" in installer
    assert "Assert-NoRunningA0ToolProcesses" in installer
    assert "Close all A0 CLI terminal windows" in installer
    assert "does not support --build-constraints" in installer
    assert 'if ($LASTEXITCODE -ne 0)' in installer
    assert "| iex" not in installer
    assert "-ExecutionPolicy RemoteSigned -File $installerPath" in installer
    assert "Invoke-WebRequest -UseBasicParsing -Uri $UvInstallUrl -OutFile $installerPath" in installer


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell installer")
@pytest.mark.parametrize("exit_code", [0, 7])
def test_windows_uv_bootstrap_runs_file_and_cleans_up(tmp_path: Path, exit_code: int) -> None:
    harness = tmp_path / "bootstrap-test.ps1"
    download_path = tmp_path / "download-path.txt"
    harness.write_text(
        r"""param($Installer, $ExitCode, $DownloadPath)
$ErrorActionPreference = 'Stop'
$UvInstallUrl = 'https://astral.sh/uv/install.ps1'
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Installer, [ref]$null, [ref]$null)
$definition = $ast.Find({ param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Install-Uv'
}, $true)
. ([scriptblock]::Create($definition.Extent.Text))
function Invoke-WebRequest {
    param([switch]$UseBasicParsing, $Uri, $OutFile)
    if ($Uri -ne $UvInstallUrl) { throw 'Unexpected download URL' }
    $script:Downloaded = $OutFile
    Set-Content -LiteralPath $OutFile -Value "Write-Output 'bootstrap executed'; exit $ExitCode"
}
function Add-LocalUvToPath {}
function Get-Command { return @{ Name = 'uv' } }
try { Install-Uv } finally { Set-Content -LiteralPath $DownloadPath -Value $script:Downloaded }
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
            "-File", str(harness), str(ROOT / "install.ps1"), str(exit_code), str(download_path),
        ],
        capture_output=True, text=True, check=False,
    )
    assert "bootstrap executed" in result.stdout
    assert (result.returncode == 0) == (exit_code == 0), result.stderr
    if exit_code:
        assert "uv installer exited with code 7" in result.stderr
    assert not Path(download_path.read_text().strip()).parent.exists()


def test_release_dependency_locks_are_checked_in() -> None:
    runtime_lock = (ROOT / "constraints" / "a0-runtime.txt").read_text(encoding="utf-8")
    build_lock = (ROOT / "constraints" / "a0-build.txt").read_text(encoding="utf-8")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert "python devtools/lock_dependencies.py" in runtime_lock
    assert "python devtools/lock_dependencies.py" in build_lock
    assert "--hash=sha256" in runtime_lock
    assert "--hash=sha256" in build_lock
    assert "textual==" in runtime_lock
    assert "playwright==" not in runtime_lock
    assert "hatchling==" in build_lock

    assert all("==" in requirement for requirement in pyproject["build-system"]["requires"])
    assert all("==" in requirement for requirement in pyproject["project"]["dependencies"])
    assert not any(
        ">=" in requirement.partition(";")[0]
        for requirement in pyproject["project"]["dependencies"]
    )


def test_root_package_embeds_platform_backends() -> None:
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    pyproject = tomllib.loads(pyproject_text)

    dependencies = pyproject["project"]["dependencies"]
    dependency_text = "\n".join(dependencies)
    assert "a0-computer-use-wayland" not in dependency_text
    assert "a0-computer-use-x11" not in dependency_text
    assert "a0-computer-use-macos" not in dependency_text
    assert "a0-computer-use-windows" not in dependency_text

    assert "mss==10.2.0 ; sys_platform == 'linux'" not in dependencies
    assert "python-xlib==0.33 ; sys_platform == 'linux'" not in dependencies
    assert "pyobjc-framework-applicationservices==12.2.2 ; sys_platform == 'darwin'" in dependencies
    assert "pyobjc-framework-quartz==12.2.2 ; sys_platform == 'darwin'" in dependencies
    assert "dxcam==0.3.0 ; sys_platform == 'win32'" in dependencies
    assert "pillow==13.0.0" in dependencies
    assert "pywinauto==0.6.9 ; sys_platform == 'win32'" in dependencies
    assert "textual-serve==1.1.3" in dependencies
    assert not any(requirement.startswith("playwright==") for requirement in dependencies)

    entry_points = pyproject["project"]["entry-points"]["a0.computer_use_backends"]
    assert entry_points == {
        "wayland": "a0_computer_use_wayland.backend:WAYLAND_BACKEND_SPEC",
        "macos": "a0_computer_use_macos.backend:MACOS_BACKEND_SPEC",
        "windows": "a0_computer_use_windows.backend:WINDOWS_BACKEND_SPEC",
    }

    wheel_packages = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    assert "src/agent_zero_cli" in wheel_packages
    assert "packages/a0-computer-use-wayland/src/a0_computer_use_wayland" in wheel_packages
    assert "packages/a0-computer-use-x11/src/a0_computer_use_x11" not in wheel_packages
    assert "packages/a0-computer-use-macos/src/a0_computer_use_macos" in wheel_packages
    assert "packages/a0-computer-use-windows/src/a0_computer_use_windows" in wheel_packages


def test_development_docs_show_workspace_backend_editable_installs() -> None:
    development = (ROOT / "docs" / "development.md").read_text(encoding="utf-8")
    compact = " ".join(development.split())
    assert "pip install -e ." in development
    assert "The root editable install includes the embedded computer-use backends" in compact
    assert "isolated backend package development" in compact


def test_backend_packages_keep_release_names_and_modules() -> None:
    package_names = {
        "a0-computer-use-wayland": "a0_computer_use_wayland",
        "a0-computer-use-windows": "a0_computer_use_windows",
        "a0-computer-use-x11": "a0_computer_use_x11",
        "a0-computer-use-macos": "a0_computer_use_macos",
    }

    for dist_name, module_name in package_names.items():
        pyproject = (ROOT / "packages" / dist_name / "pyproject.toml").read_text(encoding="utf-8")
        assert f'name = "{dist_name}"' in pyproject
        assert f'packages = ["src/{module_name}"]' in pyproject
        assert (ROOT / "packages" / dist_name / "src" / module_name / "__init__.py").exists()


def test_readme_documents_uv_managed_python_and_git_install() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    compact = " ".join(readme.split())
    assert "raw.githubusercontent.com/agent0ai/a0-connector/main/install.sh" in compact
    assert "raw.githubusercontent.com/agent0ai/a0-connector/main/install.ps1" in compact
    assert "resolve the latest published GitHub release at runtime" in compact
    assert "refs/tags/v1.6.zip" not in compact
    assert "Computer-use backends are embedded in the `a0` wheel" in compact
    assert "managed CPython 3.12 tool environment" in compact
    assert "download the managed Python automatically" in compact
    assert "without requiring `git` to be installed" in readme
    assert "`a0cli update`" in readme
    assert "resolves the latest published GitHub release at runtime" in compact
    assert "`A0_PACKAGE_SPEC`" in readme
    assert "`A0_PYTHON_SPEC`" in readme
    assert "`A0_RUNTIME_CONSTRAINTS`" in readme
    assert "`A0_BUILD_CONSTRAINTS`" in readme
    assert "`A0_ALLOW_UNPINNED_UPDATE=1`" in readme
    assert "dependencies pinned to the tested release set" in compact
    assert "Install `uv` or rerun the existing installer." in readme
    assert "Close any still-open A0 CLI terminal windows" in readme
