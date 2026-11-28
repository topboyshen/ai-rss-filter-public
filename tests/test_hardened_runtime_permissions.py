"""Regression checks for the staged container permission probe."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import check_hardened_runtime as runtime


@pytest.fixture
def staged(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    database = data / "cache.db"
    database.touch()
    (data / "webhook_spool").mkdir()
    status = tmp_path / "status"
    status.write_text("CapEff:\t0000\nNoNewPrivs:\t1\n")
    config = tmp_path / "settings.yaml"
    config.touch()
    mounts = {"/": os.ST_RDONLY, "/app/data/releases": os.ST_RDONLY}
    platform = SimpleNamespace(
        geteuid=lambda: 65532, getegid=lambda: 65532,
        statvfs=lambda path: SimpleNamespace(f_flag=mounts[path]),
        ST_RDONLY=os.ST_RDONLY, R_OK=os.R_OK, W_OK=os.W_OK, X_OK=os.X_OK, access=os.access,
        environ={"AI_FILTER_DB_PATH": str(database), "AI_FILTER_CONFIG_PATH": str(config)},
    )
    monkeypatch.setattr(runtime, "os", platform)
    monkeypatch.setattr(runtime, "Path", lambda path: status if path == "/proc/self/status" else Path(path))
    return SimpleNamespace(data=data, status=status, mounts=mounts, platform=platform)


def test_staged_volume_supports_real_wal_transactions_and_locks(staged, capsys):
    runtime.check()
    assert "isolated WAL/flock probe" in capsys.readouterr().out
    assert {path.name for path in staged.data.iterdir()} == {"cache.db", "webhook_spool"}


@pytest.mark.parametrize(("uid", "caps", "nnp"), [(0, "0", 1), (65532, "40", 1), (65532, "0", 0)])
def test_process_restrictions_are_required(staged, uid, caps, nnp):
    staged.platform.geteuid = lambda: uid
    staged.status.write_text(f"CapEff:\t{caps}\nNoNewPrivs:\t{nnp}\n")
    with pytest.raises(RuntimeError, match="expected uid/gid"):
        runtime.check()


@pytest.mark.parametrize("mount", ["/", "/app/data/releases"])
def test_writable_root_or_registry_prevents_readiness(staged, mount):
    staged.mounts[mount] = 0
    with pytest.raises(RuntimeError, match="expected read-only mount") as error:
        runtime.check()
    assert str(error.value).endswith(mount)


@pytest.mark.parametrize(("name", "required"), [
    ("cache.db", os.W_OK), ("cache.db-wal", os.W_OK), ("webhook_spool", os.X_OK),
])
def test_existing_db_and_spool_need_effective_access(staged, name, required):
    target = staged.data / name
    if not target.exists():
        target.touch()

    def access(path, mode):
        if Path(path) == target and mode & required:
            return False
        return os.access(path, mode)

    staged.platform.access = access
    with pytest.raises(RuntimeError, match="legacy runtime path") as error:
        runtime.check()
    assert str(error.value).endswith(name)


def test_unreadable_configured_secret_prevents_readiness(staged):
    staged.platform.environ["AI_FILTER_QUANT_TOKEN_FILE"] = str(staged.data / "missing-token")
    with pytest.raises(RuntimeError, match="unreadable runtime file for AI_FILTER_QUANT_TOKEN_FILE"):
        runtime.check()
