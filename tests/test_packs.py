"""The checked-in packs are exactly what the definitions produce, and the
files load in the tools' own checkers where one is installed."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from evalharness.packs import build

PACKS = Path(__file__).resolve().parent.parent / "packs"


@pytest.mark.parametrize("rel", sorted(build()))
def test_the_checked_in_file_is_current(rel: str) -> None:
    path = PACKS / rel
    assert path.exists() and path.read_text() == build()[rel], (
        f"packs/{rel} is stale: run scripts/build_packs.py"
    )


@pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool not installed")
def test_the_rule_file_passes_promtool() -> None:
    run = subprocess.run(
        ["promtool", "check", "rules", str(PACKS / "prometheus/evalharness.rules.yml")],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.skipif(shutil.which("amtool") is None, reason="amtool not installed")
def test_the_alertmanager_example_passes_amtool(tmp_path: Path) -> None:
    text = (PACKS / "prometheus/alertmanager.example.yml").read_text()
    for f in ("teams_url", "relay_token"):
        (tmp_path / f).write_text("https://example.invalid/x\n")
        text = text.replace(f"/etc/alertmanager/{f}", str(tmp_path / f))
    cfg = tmp_path / "alertmanager.yml"
    cfg.write_text(text)
    run = subprocess.run(["amtool", "check-config", str(cfg)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
