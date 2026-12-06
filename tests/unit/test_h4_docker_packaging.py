"""Regression tests for H4: Dockerfiles include README.md and package metadata builds."""

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_dockerfiles_copy_readme_before_pip_install() -> None:
    pyproject_data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    readme_rel = pyproject_data["project"]["readme"]
    assert readme_rel == "README.md"
    assert (ROOT / readme_rel).is_file()

    for rel in ("deploy/docker/Dockerfile.bot", "deploy/docker/Dockerfile.browser"):
        df_text = (ROOT / rel).read_text(encoding="utf-8")
        copy_idx = df_text.find("COPY pyproject.toml README.md")
        pip_idx = df_text.find("pip install")
        assert copy_idx != -1, f"{rel} must copy README.md alongside pyproject.toml"
        assert pip_idx != -1 and copy_idx < pip_idx, (
            f"{rel} must copy README.md before pip install"
        )


def test_minimal_docker_context_builds_package_metadata(tmp_path: Path) -> None:
    """Simulate Dockerfile.bot COPY context and verify setuptools metadata generation."""
    pytest.importorskip("setuptools.build_meta")
    ctx = tmp_path / "docker_ctx"
    ctx.mkdir()
    shutil.copy2(ROOT / "pyproject.toml", ctx / "pyproject.toml")
    shutil.copy2(ROOT / "README.md", ctx / "README.md")
    for pkg in ("bot", "core", "workers", "database"):
        shutil.copytree(
            ROOT / pkg,
            ctx / pkg,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

    out_dir = tmp_path / "meta_out"
    out_dir.mkdir()
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import setuptools.build_meta as bm, sys; "
                "dist = bm.prepare_metadata_for_build_wheel(sys.argv[1]); "
                "print(dist)"
            ),
            str(out_dir),
        ],
        cwd=ctx,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Metadata build failed: {res.stderr}\n{res.stdout}"
    assert "mediasaveo" in res.stdout.lower()
