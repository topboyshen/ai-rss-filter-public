import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import simulate_archive_separation as archive_sim
from scripts import simulate_handoff_capacity as capacity_sim

ROOT = Path(__file__).resolve().parents[1]


def test_archive_separation_main_and_cli(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["simulate_archive_separation.py", "--daily-rows", "4000"])
    assert archive_sim.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scope"] == "synthetic_archive_separation_projection_only"
    with pytest.raises(ValueError):
        archive_sim.simulate(daily_rows=0)
    done = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "scripts" / "simulate_archive_separation.py"),
         "--daily-rows", "4000"],
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert json.loads(done.stdout)["inputs"]["daily_rows"] == 4000


def test_handoff_capacity_main_and_cli(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["simulate_handoff_capacity.py", "--daily-rows", "1000", "--held", "0"])
    assert capacity_sim.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scope"] == "synthetic_capacity_projection_only"
    monkeypatch.setattr(sys, "argv", ["simulate_handoff_capacity.py", "--daily-rows", "0"])
    with pytest.raises(SystemExit):
        capacity_sim.main()
    with pytest.raises(ValueError):
        capacity_sim.simulate(daily_rows=0)
    done = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "scripts" / "simulate_handoff_capacity.py"),
         "--daily-rows", "1000", "--held", "0"],
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert json.loads(done.stdout)["inputs"]["daily_rows"] == 1000
