"""Upgrade-path cleanup in debian/preinst.

An upgrade that drops a package leaves site-packages/<package>/__pycache__
behind, and Python imports that directory as an empty namespace package.
These tests run the script's cleanup function against a fake virtualenv.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEBIAN = Path(__file__).resolve().parent.parent / "debian"
REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"


def _function(script: str, name: str) -> str:
    text = (DEBIAN / script).read_text()
    match = re.search(rf"# BEGIN {name}\n(.*)# END {name}\n", text, re.S)
    assert match, f"{name} not found in debian/{script}"
    return match.group(1)


def _run(script: str, name: str, venv: Path) -> None:
    body = _function(script, name)
    subprocess.run(
        ["bash", "-c", f'{body}\n{name} "$1"', "bash", str(venv)],
        check=True,
        capture_output=True,
    )


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    return path


@pytest.fixture
def venv(tmp_path):
    site = tmp_path / "opt/wlanpi-core/lib/python3.13/site-packages"
    # What dpkg leaves of a dropped dependency: only the runtime bytecode.
    _touch(site / "sniffio/__pycache__/__init__.cpython-313.pyc")
    _touch(site / "sniffio/_impl/__pycache__/_impl.cpython-313.pyc")
    # Installed packages: source, data, a compiled module and metadata.
    _touch(site / "anyio/__init__.py")
    _touch(site / "anyio/__pycache__/__init__.cpython-313.pyc")
    _touch(site / "pydantic_core/_pydantic_core.cpython-313-aarch64.so")
    _touch(site / "anyio-4.14.2.dist-info/METADATA")
    (site / "emptyns/sub").mkdir(parents=True)
    _touch(site / "emptyns/sub/data.json")
    return tmp_path / "opt/wlanpi-core"


def test_preinst_clears_bytecode_but_keeps_installed_files(venv):
    _run("preinst", "clear_venv_bytecode", venv)

    site = venv / "lib/python3.13/site-packages"
    assert not list(site.rglob("__pycache__"))
    assert (site / "anyio/__init__.py").exists()
    assert (site / "pydantic_core/_pydantic_core.cpython-313-aarch64.so").exists()
    assert (site / "anyio-4.14.2.dist-info/METADATA").exists()


def test_cleanup_tolerates_a_missing_virtualenv(tmp_path):
    _run("preinst", "clear_venv_bytecode", tmp_path / "absent")


def test_preinst_runs_the_cleanup_only_on_upgrade():
    text = (DEBIAN / "preinst").read_text()
    assert 'if [ "$1" = "upgrade" ]; then\n    clear_venv_bytecode\nfi' in text


def test_sniffio_is_still_shipped():
    assert re.search(r"^sniffio==", REQUIREMENTS.read_text(), re.M)


def _downgrade_hook(tmp_path, installed: str, incoming: str, python_exit: int = 0):
    """Run prerm's downgrade function with a fake dpkg-query and a fake python."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    query = bin_dir / "dpkg-query"
    query.write_text(f"#!/bin/sh\nprintf '%s' '{installed}'\n")
    query.chmod(0o755)
    marker = tmp_path / "python-ran"
    python = bin_dir / "python"
    python.write_text(f'#!/bin/sh\necho "$@" > {marker}\nexit {python_exit}\n')
    python.chmod(0o755)
    body = _function("prerm", "downgrade_token_database")
    result = subprocess.run(
        [
            "bash",
            "-c",
            f'set -e\nPATH="{bin_dir}:$PATH"\n{body}\ndowngrade_token_database "$1" "$2"',
            "bash",
            incoming,
            str(python),
        ],
        capture_output=True,
        text=True,
    )
    return result, marker


@pytest.mark.skipif(
    shutil.which("dpkg") is None, reason="needs dpkg --compare-versions"
)
def test_prerm_reverts_the_schema_when_the_incoming_version_is_older(tmp_path):
    result, marker = _downgrade_hook(tmp_path, installed="2.5.0", incoming="2.4.13")

    assert result.returncode == 0
    assert marker.read_text().strip() == "-m wlanpi_core.core.migrations"


@pytest.mark.skipif(
    shutil.which("dpkg") is None, reason="needs dpkg --compare-versions"
)
@pytest.mark.parametrize("incoming", ["2.5.0", "2.5.1", "2.5.0-1"])
def test_prerm_leaves_the_schema_on_a_reinstall_or_upgrade(tmp_path, incoming):
    result, marker = _downgrade_hook(tmp_path, installed="2.5.0", incoming=incoming)

    assert result.returncode == 0
    assert not marker.exists()


@pytest.mark.skipif(
    shutil.which("dpkg") is None, reason="needs dpkg --compare-versions"
)
def test_prerm_does_not_block_the_downgrade_when_the_revert_fails(tmp_path):
    result, marker = _downgrade_hook(
        tmp_path, installed="2.5.0", incoming="2.4.13", python_exit=1
    )

    assert result.returncode == 0
    assert marker.exists()
    assert "could not revert" in result.stderr
