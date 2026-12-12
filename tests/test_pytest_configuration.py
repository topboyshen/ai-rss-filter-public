"""Exercise the real config in a tiny project, without the application fixtures."""

import os
import shutil
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _run_probe(root, *arguments, gate=False):
    return subprocess.run(
        [sys.executable, "-I", "-m", "pytest", "-p", "timeout", *arguments],
        cwd=root,
        env={"PATH": os.defpath, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
             "AI_FILTER_RELEASE_GATE_ACTIVE": "1" if gate else "0", "TMPDIR": str(root)},
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_default_config_discovers_tests_imports_root_and_shows_deprecations(tmp_path):
    shutil.copy2(PROJECT_ROOT / "pytest.ini", tmp_path / "pytest.ini")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tmp_path / "project_probe.py").write_text(
        "import warnings\n"
        "def emit():\n"
        "    warnings.warn('project deprecation remains visible', DeprecationWarning)\n",
        encoding="utf-8",
    )
    (tmp_path / "vendor_probe.py").write_text(
        "import warnings\n"
        "def emit():\n"
        "    warnings.warn('vendor deprecation remains visible', DeprecationWarning)\n",
        encoding="utf-8",
    )
    (tests / "test_warning_visibility.py").write_text(
        "import project_probe\nimport vendor_probe\n"
        "def test_deprecations_do_not_fail():\n"
        "    project_probe.emit()\n    vendor_probe.emit()\n",
        encoding="utf-8",
    )
    (tmp_path / "test_outside_configured_path.py").write_text(
        "def test_not_collected():\n    raise AssertionError('outside tests directory')\n",
        encoding="utf-8",
    )

    result = _run_probe(tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "project deprecation remains visible" in output
    assert "vendor deprecation remains visible" in output
    assert "1 passed" in output
    assert "test session starts" not in output
    assert "outside tests directory" not in output

    # The same inputs demonstrate why the former global ignore was too broad.
    hidden = _run_probe(tmp_path, "-o", "filterwarnings=ignore::DeprecationWarning")
    hidden_output = hidden.stdout + hidden.stderr
    assert hidden.returncode == 0, hidden_output
    assert "project deprecation remains visible" not in hidden_output
    assert "vendor deprecation remains visible" not in hidden_output


def test_gate_releases_passed_scratch_and_logs_failure_without_parameters(tmp_path):
    shutil.copy2(PROJECT_ROOT / "pytest.ini", tmp_path / "pytest.ini")
    tests = tmp_path / "tests"
    tests.mkdir()
    shutil.copy2(PROJECT_ROOT / "tests/conftest.py", tests / "conftest.py")
    # Only the attributes used by the autouse isolation fixtures are necessary.
    for module, contents in [
        ("db/database.py", "DB_PATH = None"),
        ("services/score_evidence_capture.py", "private_directory = None"),
        ("utils/score_artifacts.py", "private_directory = None"),
    ]:
        target = tmp_path / module
        target.parent.mkdir()
        target.write_text(contents, encoding="utf-8")
    (tests / "test_scratch.py").write_text(
        """from pathlib import Path
import pytest

def test_first(tmp_path):
    (tmp_path / 'scratch.db').touch()
    Path('previous').write_text(str(tmp_path))

@pytest.mark.parametrize('data', ['synthetic-parameter'])
def test_second(tmp_path, data):
    assert not Path(Path('previous').read_text()).exists()
    (tmp_path / 'diagnostic').write_text('retained')
    Path('failed_case').write_text(str(tmp_path))
    pytest.fail('synthetic failure')

def test_last():
    print('later test')
""", encoding="utf-8")
    result = _run_probe(tmp_path, "-s", gate=True)
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "1 failed, 2 passed" in output, output
    failure = "Release gate failure (call) tests/test_scratch.py::test_second"
    assert failure in output.splitlines()
    assert output.index(failure) < output.index("later test")
    failed = Path((tmp_path / "failed_case").read_text())
    assert (failed / "diagnostic").read_text() == "retained"
    assert (tmp_path / "previous").exists()
