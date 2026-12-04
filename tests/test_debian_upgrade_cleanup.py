"""Upgrade-path cleanup in debian/preinst and debian/postinst.

Upgrading a 2.4.13 device, which shipped sniffio, to a build without it left
site-packages/sniffio/__pycache__ behind. Python imported the leftover as an
empty namespace package and every authenticated call failed with
"module 'sniffio' has no attribute 'AsyncLibraryNotFoundError'". These tests
run the scripts' cleanup functions against a fake virtualenv.
"""

import re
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


def test_postinst_removes_a_bytecode_only_leftover(venv):
    _run("postinst", "remove_orphan_packages", venv)

    site = venv / "lib/python3.13/site-packages"
    assert not (site / "sniffio").exists()
    assert (site / "anyio/__init__.py").exists()
    assert (site / "anyio/__pycache__/__init__.cpython-313.pyc").exists()
    assert (site / "pydantic_core/_pydantic_core.cpython-313-aarch64.so").exists()
    assert (site / "anyio-4.14.2.dist-info/METADATA").exists()
    assert (site / "emptyns/sub/data.json").exists()


def test_cleanups_tolerate_a_missing_virtualenv(tmp_path):
    _run("preinst", "clear_venv_bytecode", tmp_path / "absent")
    _run("postinst", "remove_orphan_packages", tmp_path / "absent")


def test_preinst_runs_the_cleanup_only_on_upgrade():
    text = (DEBIAN / "preinst").read_text()
    assert 'if [ "$1" = "upgrade" ]; then\n    clear_venv_bytecode\nfi' in text


def test_postinst_runs_the_cleanup_on_configure():
    text = (DEBIAN / "postinst").read_text()
    assert 'if [ "$1" = "configure" ]; then\n    remove_orphan_packages\nfi' in text


def test_sniffio_is_still_shipped():
    assert re.search(r"^sniffio==", REQUIREMENTS.read_text(), re.M)
