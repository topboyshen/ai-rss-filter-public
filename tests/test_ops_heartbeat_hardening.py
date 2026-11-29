import contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import yaml

from ops import ai_filter_ops_check as ops


def test_heartbeat_optional_and_secret_safe(monkeypatch, capsys):
    opener = Mock()
    monkeypatch.setattr(ops.urllib.request, "build_opener", lambda *_args: opener)
    monkeypatch.delenv("OPS_WATCHDOG_HEARTBEAT_URL", raising=False)
    ops._watchdog_heartbeat()
    opener.open.assert_not_called()
    endpoint = "https://heartbeat.example/secret-check-token"
    monkeypatch.setenv("OPS_WATCHDOG_HEARTBEAT_URL", endpoint)
    opener.open.return_value = contextlib.nullcontext(SimpleNamespace(status=204))
    ops._watchdog_heartbeat()
    request = opener.open.call_args.args[0]
    assert request.full_url == endpoint and request.data == b""
    opener.open.side_effect = OSError(endpoint)
    ops._watchdog_heartbeat()
    error = capsys.readouterr().err
    assert "OSError" in error and "secret-check-token" not in error


def test_log_rotation_and_opt_in_restricted_roles():
    root = Path(__file__).resolve().parents[1]
    base = yaml.safe_load((root / "docker-compose.yml").read_text())
    for service in base["services"].values():
        assert service["logging"]["options"] == {"max-size": "10m", "max-file": "3"}
    overlay = yaml.safe_load((root / "docker-compose.hardened.yml").read_text())
    for role in ("ai-filter-api", "ai-filter-worker"):
        service = overlay["services"][role]
        assert service["user"] == "65532:65532"
        assert service["read_only"] and service["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in base["services"][role]["security_opt"]
