"""The host checks /metrics through the gateway in the default deployment."""

from pathlib import Path

import yaml


def test_default_metrics_access_uses_the_local_gateway():
    path = Path(__file__).resolve().parents[1] / "docker-compose.yml"
    services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]

    assert "127.0.0.1:5000:5000" in services["ai-filter-web"]["ports"]
    assert not services["ai-filter-api"].get("ports")
    assert {"prometheus", "grafana"}.isdisjoint(services)
