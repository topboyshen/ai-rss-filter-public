"""Static checks for the isolated frontend gray deployment sample."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy" / "frontend"


def test_nginx_sample_has_exact_routes_csp_and_credential_stripping():
    conf = (DEPLOY / "nginx.server.conf").read_text(encoding="utf-8")
    assert "location = /api/v1/home {" in conf
    assert "location ^~ /api/ { return 404; }" in conf
    assert "location ^~ /dashboard { return 404; }" in conf
    assert "location = / { try_files /index.html =404; expires -1; }" in conf
    assert "location ~ ^/(?:news|events|research)/?$ { try_files /index.html =404; expires -1; }" in conf
    assert "$uri $uri/ /index.html" not in conf
    assert "location /assets/ { try_files $uri =404; expires 365d; access_log off; }" in conf
    for header in (
        "proxy_set_header Cookie \"\";",
        "proxy_set_header Authorization \"\";",
        "proxy_set_header X-API-Key \"\";",
        "proxy_hide_header Set-Cookie;",
        "proxy_pass_request_body off;",
        "if ($request_method !~ ^(GET|HEAD)$) { return 405; }",
    ):
        assert header in conf
    csp_line = next(line for line in conf.splitlines() if "Content-Security-Policy" in line)
    assert "default-src 'self'" in csp_line and "script-src 'self'" in csp_line
    assert "style-src 'self'" in csp_line and "connect-src 'self'" in csp_line
    assert "unsafe-inline" not in csp_line and "unsafe-eval" not in csp_line
    assert "https://" not in csp_line and "http://" not in csp_line


def test_gray_compose_maps_projection_switch_off_by_default():
    compose = yaml.safe_load((DEPLOY / "docker-compose.gray.example.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    worker_env = services["ai-filter-worker"]["environment"]
    assert worker_env["AI_FILTER_HOME_PROJECTION"] == "${AI_FILTER_HOME_PROJECTION:-0}"
    frontend = services["ai-filter-frontend"]
    assert frontend["read_only"] is True
    assert frontend["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in frontend["security_opt"]
    assert all(str(port).startswith("127.0.0.1:") for port in frontend["ports"])
    env_text = (DEPLOY / ".env.gray.example").read_text(encoding="utf-8")
    assert "AI_FILTER_HOME_PROJECTION=0" in env_text
    assert "example.invalid" in env_text


def test_runtime_config_example_only_uses_public_external_urls():
    text = (DEPLOY / "config.example.js").read_text(encoding="utf-8")
    assert "eventsExternalUrl" in text and "researchUrl" in text
    assert "example.invalid" in text
    assert "secret" not in text.lower() and "token" not in text.lower()


def _synthetic_dist(path: Path, version: str) -> str:
    assets = path / "assets"
    assets.mkdir(parents=True)
    files = {
        "index.html": f"<!doctype html><div id='app'></div><script src='/assets/app-{version}.js'></script>",
        f"assets/app-{version}.js": f"console.log('{version}')",
        "config.js": "window.__AI_FILTER_CONFIG__ = window.__AI_FILTER_CONFIG__ || {}",
        "theme-init.js": "// theme",
    }
    manifest = []
    for rel, content in sorted(files.items()):
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        target.write_bytes(data)
        manifest.append({
            "path": rel, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    digest = hashlib.sha256(
        "".join(f"{item['sha256']}  {item['path']}\n" for item in manifest).encode("utf-8")
    ).hexdigest()
    info = {"schema_version": 1, "artifact_digest": digest, "files": manifest}
    (path / "build-info.json").write_text(json.dumps(info), encoding="utf-8")
    return digest


def test_publish_and_rollback_verify_digest_and_retain_previous_assets(tmp_path):
    root = tmp_path / "site"
    first = tmp_path / "dist-one"
    second = tmp_path / "dist-two"
    digest_one = _synthetic_dist(first, "one")
    digest_two = _synthetic_dist(second, "two")
    run = lambda *args: subprocess.run(
        ["sh", *map(str, args)], check=True, capture_output=True, text=True,
    )
    run(DEPLOY / "publish-static.sh", first, root)
    assert (root / "current").resolve() == (root / "releases" / digest_one).resolve()
    run(DEPLOY / "publish-static.sh", second, root)
    assert (root / "current").resolve() == (root / "releases" / digest_two).resolve()
    assert (root / "previous").resolve() == (root / "releases" / digest_one).resolve()
    assert (root / "current" / "assets" / "app-one.js").is_file()
    run(DEPLOY / "rollback-static.sh", root)
    assert (root / "current").resolve() == (root / "releases" / digest_one).resolve()
    assert (root / "previous").resolve() == (root / "releases" / digest_two).resolve()
    (first / "assets" / "app-one.js").write_text("tampered", encoding="utf-8")
    failed = subprocess.run(
        ["sh", str(DEPLOY / "publish-static.sh"), str(first), str(root)],
        capture_output=True, text=True,
    )
    assert failed.returncode != 0
