"""Static and release-control checks for the isolated frontend gray sample."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy" / "frontend"


def test_nginx_sample_has_exact_routes_csp_credential_stripping_and_dynamic_resolver():
    conf = (DEPLOY / "nginx.server.conf").read_text(encoding="utf-8")
    assert "location = /api/v1/home {" in conf
    assert "location ~ ^/api/v1/(?:quality|radar|reports/daily|reports/weekly)$" in conf
    # A ^~ prefix would skip the regex and return 404 for all four reading APIs.
    assert "location /api/ { return 404; }" in conf
    assert "location ^~ /api" not in conf
    assert "location ^~ /dashboard { return 404; }" in conf
    assert "location = / { try_files /index.html =404; expires -1; }" in conf
    assert "location ~ ^/(?:news|events|research|quality)/?$ { try_files /index.html =404; expires -1; }" in conf
    assert "$uri $uri/ /index.html" not in conf
    assert "location /assets/ { try_files $uri =404; expires 365d; access_log off; }" in conf
    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in conf
    assert "set $api_upstream http://ai-filter-api:5000;" in conf
    assert "proxy_pass $api_upstream$request_uri;" in conf
    assert "proxy_pass http://ai-filter-api:5000;" not in conf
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


def test_gray_compose_shares_network_maps_projection_and_has_env_placeholders():
    compose = yaml.safe_load((DEPLOY / "docker-compose.gray.example.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    worker_env = services["ai-filter-worker"]["environment"]
    assert worker_env["AI_FILTER_HOME_PROJECTION"] == "${AI_FILTER_HOME_PROJECTION:-0}"
    frontend = services["ai-filter-frontend"]
    assert frontend["read_only"] is True
    assert frontend["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in frontend["security_opt"]
    assert all(str(port).startswith("127.0.0.1:") for port in frontend["ports"])
    assert "ai-net" in frontend["networks"]
    assert frontend["depends_on"]["ai-filter-api"]["condition"] == "service_healthy"
    env_text = (DEPLOY / ".env.gray.example").read_text(encoding="utf-8")
    assert "AI_FILTER_HOME_PROJECTION=0" in env_text
    assert "IMAGE_REF=registry.example.invalid/ai-rss-filter:gray-example" in env_text
    assert "FRONTEND_IMAGE_REF=registry.example.invalid/ai-filter-frontend:gray-example" in env_text
    assert "example.invalid" in env_text


def test_dockerfile_and_context_use_api_output_and_pinned_build_metadata():
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    assert "npm run build:api" in dockerfile
    assert "npm run verify:release-build" in dockerfile
    assert "npm run check:bundle" in dockerfile
    assert "COPY --from=build /app/dist-api/ /usr/share/nginx/html/current/" in dockerfile
    assert "ARG GIT_COMMIT=unknown" in dockerfile
    assert 'org.opencontainers.image.revision="${GIT_COMMIT}"' in dockerfile
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for entry in ("frontend/node_modules", "frontend/dist", "frontend/dist-api", "frontend/dist-mock"):
        assert entry in ignore


def test_runtime_config_example_only_uses_public_external_urls():
    text = (DEPLOY / "config.example.js").read_text(encoding="utf-8")
    assert "footerLinks" in text
    assert "eventsExternalUrl" not in text and "researchUrl" not in text
    assert "example.invalid" in text
    assert "secret" not in text.lower() and "token" not in text.lower()


def _synthetic_dist(
    path: Path,
    version: str,
    *,
    data_source: str = "api",
    asset_marker: str | None = None,
    include_config: bool = True,
) -> str:
    assets = path / "assets"
    assets.mkdir(parents=True)
    files = {
        "index.html": f"<!doctype html><div id='app'></div><script src='/assets/app-{version}.js'></script>",
        f"assets/app-{version}.js": f"console.log('{asset_marker or version}')",
        "theme-init.js": "// theme",
    }
    if include_config:
        files["config.js"] = "window.__AI_FILTER_CONFIG__ = window.__AI_FILTER_CONFIG__ || {}"
    manifest = []
    for rel, content in sorted(files.items()):
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        target.write_bytes(data)
        if rel == "config.js":
            continue
        manifest.append({
            "path": rel, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    digest = hashlib.sha256(
        "".join(f"{item['sha256']}  {item['path']}\n" for item in manifest).encode("utf-8")
    ).hexdigest()
    info = {
        "schema_version": 1,
        "mode": data_source,
        "data_source": data_source,
        "runtime_config": "config.js",
        "artifact_digest": digest,
        "files": manifest,
    }
    (path / "build-info.json").write_text(json.dumps(info), encoding="utf-8")
    return digest


def _run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", *map(str, args)], check=False, capture_output=True, text=True,
    )


def test_publish_and_rollback_retain_assets_in_both_directions(tmp_path):
    root = tmp_path / "site"
    first = tmp_path / "dist-one"
    second = tmp_path / "dist-two"
    digest_one = _synthetic_dist(first, "one")
    digest_two = _synthetic_dist(second, "two")
    result = _run(DEPLOY / "publish-static.sh", first, root)
    assert result.returncode == 0, result.stderr
    assert (root / "current").resolve() == (root / "releases" / digest_one).resolve()
    result = _run(DEPLOY / "publish-static.sh", second, root)
    assert result.returncode == 0, result.stderr
    assert (root / "current").resolve() == (root / "releases" / digest_two).resolve()
    assert (root / "previous").resolve() == (root / "releases" / digest_one).resolve()
    assert (root / "current" / "assets" / "app-one.js").is_file()
    assert not (root / "releases" / digest_one / "assets" / "app-two.js").exists()

    # Roll back to A; B-only lazy assets are retained in A before switching.
    result = _run(DEPLOY / "rollback-static.sh", root)
    assert result.returncode == 0, result.stderr
    assert (root / "current").resolve() == (root / "releases" / digest_one).resolve()
    assert (root / "previous").resolve() == (root / "releases" / digest_two).resolve()
    # Fresh tab gets A's asset; an unrefreshed B tab lazily requests B's asset.
    assert (root / "current" / "assets" / "app-one.js").read_text() == "console.log('one')"
    assert (root / "current" / "assets" / "app-two.js").read_text() == "console.log('two')"

    # Rolling forward again also keeps both generations available.
    result = _run(DEPLOY / "rollback-static.sh", root)
    assert result.returncode == 0, result.stderr
    assert (root / "current").resolve() == (root / "releases" / digest_two).resolve()
    assert (root / "current" / "assets" / "app-one.js").is_file()
    assert (root / "current" / "assets" / "app-two.js").is_file()

    # Runtime config.js is deployment-owned and may be replaced after publish.
    (root / "releases" / digest_two / "config.js").write_text("window.__AI_FILTER_CONFIG__ = {}\n")
    result = _run(DEPLOY / "rollback-static.sh", root)
    assert result.returncode == 0, result.stderr
    assert (root / "current").resolve() == (root / "releases" / digest_one).resolve()

    # A tampered source artifact is rejected before switching current.
    (first / "assets" / "app-one.js").write_text("tampered", encoding="utf-8")
    failed = _run(DEPLOY / "publish-static.sh", first, root)
    assert failed.returncode != 0
    assert (root / "current").resolve() == (root / "releases" / digest_one).resolve()


def test_publish_rejects_mock_or_marker_artifacts_and_keeps_current(tmp_path):
    root = tmp_path / "site"
    good = tmp_path / "dist-good"
    _synthetic_dist(good, "good")
    assert _run(DEPLOY / "publish-static.sh", good, root).returncode == 0
    current_before = (root / "current").resolve()

    mock = tmp_path / "dist-mock"
    _synthetic_dist(mock, "mock", data_source="mock")
    rejected = _run(DEPLOY / "publish-static.sh", mock, root)
    assert rejected.returncode != 0
    assert "api build" in rejected.stderr
    assert (root / "current").resolve() == current_before

    marked = tmp_path / "dist-marked"
    _synthetic_dist(marked, "marked", asset_marker="交互样稿")
    rejected_marker = _run(DEPLOY / "publish-static.sh", marked, root)
    assert rejected_marker.returncode != 0
    assert "mock marker" in rejected_marker.stderr
    assert (root / "current").resolve() == current_before


def test_rollback_and_reuse_reject_corrupted_targets_without_switching(tmp_path):
    root = tmp_path / "site"
    first = tmp_path / "dist-one"
    second = tmp_path / "dist-two"
    digest_one = _synthetic_dist(first, "one")
    _synthetic_dist(second, "two")
    assert _run(DEPLOY / "publish-static.sh", first, root).returncode == 0
    assert _run(DEPLOY / "publish-static.sh", second, root).returncode == 0
    current_before = (root / "current").resolve()

    target_one = root / "releases" / digest_one
    (target_one / "assets" / "app-one.js").write_text("corrupted", encoding="utf-8")
    rollback = _run(DEPLOY / "rollback-static.sh", root)
    assert rollback.returncode != 0
    assert "artifact mismatch" in rollback.stderr
    assert (root / "current").resolve() == current_before

    reuse = _run(DEPLOY / "publish-static.sh", first, root)
    assert reuse.returncode != 0
    assert "artifact mismatch" in reuse.stderr
    assert (root / "current").resolve() == current_before


def test_publish_rejects_source_without_runtime_config(tmp_path):
    root = tmp_path / "site"
    source = tmp_path / "dist-no-config"
    _synthetic_dist(source, "noconfig", include_config=False)
    result = _run(DEPLOY / "publish-static.sh", source, root)
    assert result.returncode != 0
    assert "config.js" in result.stderr
    assert not (root / "current").exists()


def test_rollback_reports_asset_conflict_without_switching(tmp_path):
    root = tmp_path / "site"
    first = tmp_path / "dist-one"
    second = tmp_path / "dist-two"
    digest_one = _synthetic_dist(first, "one")
    digest_two = _synthetic_dist(second, "two")
    assert _run(DEPLOY / "publish-static.sh", first, root).returncode == 0
    assert _run(DEPLOY / "publish-static.sh", second, root).returncode == 0
    current_before = (root / "current").resolve()
    # B retained a copy of A's hashed asset; tampering with that retained copy
    # must make backward retention fail explicitly instead of overwriting A.
    (root / "releases" / digest_two / "assets" / "app-one.js").write_text("conflict", encoding="utf-8")
    rollback = _run(DEPLOY / "rollback-static.sh", root)
    assert rollback.returncode != 0
    assert "retained asset conflict" in rollback.stderr
    assert (root / "current").resolve() == current_before
    assert (root / "releases" / digest_one / "assets" / "app-one.js").read_text() == "console.log('one')"
