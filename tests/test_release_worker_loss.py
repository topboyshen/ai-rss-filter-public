"""Exercise worker loss through the full runner with real xdist and coverage."""

import re
import subprocess
import sys
from pathlib import Path
from runpy import run_path
from textwrap import dedent
from types import SimpleNamespace

import pytest

from test_release_tests_runner import RUNNER, _make_runner_repo, _run, _runner_env


def _prepare_case(repo: Path, phase: str):
    (repo / ".coveragerc").write_text("[run]\nsource = sample\n")
    (repo / "sample.py").write_text("VALUE = 42\n")
    (repo / "conftest.py").write_text(
        dedent(
            f"""\
            import os
            import time
            from pathlib import Path

            phase = {phase!r}
            collected = Path(__file__).with_name("gw1-collected")

            def pytest_xdist_auto_num_workers(config):
                return 2

            def pytest_xdist_node_collection_finished(node, ids):
                if node.gateway.id == "gw1":
                    collected.touch()

            def pytest_collection_modifyitems(config):
                if phase == "collection" and config.workerinput["workerid"] == "gw0":
                    deadline = time.monotonic() + 15
                    while not collected.is_file():
                        assert time.monotonic() < deadline, "gw1 never collected"
                        time.sleep(0.01)
                    os._exit(17)

            def pytest_sessionfinish(session):
                worker = getattr(session.config, "workerinput", {{}}).get("workerid")
                if phase == "finish" and worker == "gw0":
                    os._exit(19)
            """
        )
    )
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_first.py").write_text(
        "import os\nfrom sample import VALUE\n\ndef test_first():\n"
        "    assert VALUE == 42\n"
        + ("    os._exit(18)\n" if phase == "execution" else "")
    )
    (tests / "test_second.py").write_text(
        "from sample import VALUE\n\ndef test_second():\n    assert VALUE == 42\n"
    )
    assert _run(["git", "add", "."], cwd=repo).returncode == 0
    committed = _run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "Add synthetic release suite",
        ],
        cwd=repo,
    )
    assert committed.returncode == 0, committed.stderr


@pytest.mark.parametrize("phase", ["collection", "execution", "finish", "healthy"])
def test_full_gate_fails_on_worker_loss_at_any_phase(tmp_path, phase):
    repo = _make_runner_repo(tmp_path)
    _prepare_case(repo, phase)
    coverage = tmp_path / "export.xml"
    env = _runner_env(Path(sys.executable), tmp_path, coverage_output=coverage)
    result = subprocess.run(
        [str(repo / "scripts" / RUNNER.name), "full"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    output = result.stdout + result.stderr
    if phase == "healthy":
        assert result.returncode == 0, output
        assert "2 passed" in output
        assert coverage.is_file()
        return

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert re.search(r"\[gw\d+\] node down", output), output
    assert not coverage.exists()
    if phase == "execution":
        assert "crashed while running 'tests/test_first.py::test_first'" in output
    else:
        assert "Release gate failed after losing xdist workers: gw0" in output
    if phase == "collection":
        assert "no tests ran" in output


@pytest.mark.parametrize("status", list(pytest.ExitCode))
def test_worker_loss_preserves_existing_exit_status(status, capsys):
    # Keep the simulated controller independent of the plugin in the enclosing gate.
    hooks = SimpleNamespace(
        **run_path(str(RUNNER.with_name("pytest_release_workers.py")))
    )
    config = SimpleNamespace(stash=pytest.Stash())
    node = SimpleNamespace(config=config, gateway=SimpleNamespace(id="gw2"))
    session = SimpleNamespace(config=config, exitstatus=status)
    hooks.pytest_testnodedown(node, error=None)
    hooks.pytest_sessionfinish(session)
    assert session.exitstatus == status
    hooks.pytest_testnodedown(node, error="disconnected")
    hooks.pytest_sessionfinish(session)
    if status == pytest.ExitCode.OK:
        assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
        assert "gw2" in capsys.readouterr().err
    else:
        assert session.exitstatus == status
