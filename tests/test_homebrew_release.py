"""Tests for the scripts that build the Homebrew bundle and write the formula."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
TAG = "v9.8.7"
NAME = "cboard2-homebrew-9.8.7"
WHEEL = "cboard2-9.8.7-py3-none-any.whl"


@pytest.fixture
def formula(tmp_path: Path) -> Path:
    """Create a tap checkout with an old formula and return the formula's path."""
    path = tmp_path / "tap" / "Formula" / "cboard2.rb"
    path.parent.mkdir(parents=True)
    path.write_text("old\n")
    return path


def _publish(tmp_path: Path, members: tuple[str, ...]) -> Path:
    """Write a release bundle with these members and return its path."""
    release = tmp_path / "releases" / TAG
    release.mkdir(parents=True)
    source = tmp_path / "source"
    source.write_text("content\n")
    bundle = release / f"{NAME}.tar.gz"
    with tarfile.open(bundle, "w:gz") as tar:
        for member in members:
            tar.add(source, f"{NAME}/{member}")
    return bundle


def _run(
    script: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["bash", str(SCRIPTS / script), *args],  # noqa: S607
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _update(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return _run(
        "update-homebrew",
        TAG,
        str(tmp_path / "tap"),
        env={
            "RELEASE_BASE_URL": (tmp_path / "releases").as_uri(),
            "RETRY_DELAY": "0",
        },
    )


def test_writes_the_formula(tmp_path: Path, formula: Path) -> None:
    """The formula gets the bundle's URL and hash, and no placeholder is left."""
    bundle = _publish(tmp_path, (WHEEL, "requirements.txt"))
    result = _update(tmp_path)
    assert result.returncode == 0, result.stderr

    text = formula.read_text()
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    assert text.startswith("class Cboard2 < Formula\n")
    assert f'  url "{bundle.as_uri()}"\n' in text
    assert f'  sha256 "{digest}"\n' in text
    assert "@URL@" not in text
    assert "@SHA256@" not in text


@pytest.mark.parametrize(
    "members",
    [
        None,
        ("requirements.txt",),
        (WHEEL,),
        ("cboard2-9.8.6-py3-none-any.whl", "requirements.txt"),
    ],
)
def test_bad_bundle_leaves_the_formula_unchanged(
    tmp_path: Path, formula: Path, members: tuple[str, ...] | None
) -> None:
    """A missing or incomplete bundle fails before the formula is written."""
    if members is not None:
        _publish(tmp_path, members)
    assert _update(tmp_path).returncode != 0
    assert formula.read_text() == "old\n"


def test_error_page_leaves_the_formula_unchanged(tmp_path: Path, formula: Path) -> None:
    """A download that is not a tarball fails before the formula is written."""
    _publish(tmp_path, ()).write_text("Not Found")
    result = _update(tmp_path)
    assert result.returncode == 1
    assert "is not a gzipped tarball" in result.stderr
    assert formula.read_text() == "old\n"


def test_bundle_needs_the_wheel_of_that_version() -> None:
    """The bundle script fails when no wheel was built for the version."""
    result = _run("homebrew-bundle", TAG)
    assert result.returncode == 1
    assert WHEEL in result.stderr
