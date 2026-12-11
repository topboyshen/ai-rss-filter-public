"""Fail-closed policy for host-published dashboard / web ingress.

Default deployments bind loopback only. Publishing beyond loopback (including
bare ``5000:5000`` / ``0.0.0.0`` and docker-bridge ``172.17.0.1``) is treated as
public web ingress: it requires an explicit merged-config opt-in **and**
dashboard authentication. Container-local ``0.0.0.0:5000`` (Gunicorn) is not
host ingress and is out of scope here.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any, Iterable

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def _env_tri_state(name: str) -> bool | None:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return None


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return default


def public_web_ingress_allowed(cfg: dict | None = None) -> bool:
    """Return whether the *final merged* config opted into public web exposure.

    Environment ``AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS`` overrides YAML when set,
    matching other security toggles applied in ``load_config()``.
    """
    env = _env_tri_state("AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS")
    if env is not None:
        return env
    if not isinstance(cfg, dict):
        return False
    security = cfg.get("security")
    if not isinstance(security, dict):
        return False
    return _as_bool(security.get("allow_public_web_ingress"), False)


def dashboard_auth_configured(*, api_key: str, session_secret: str) -> bool:
    """Mirror browser login readiness without importing Flask routes."""
    key = (api_key or "").strip()
    secret = (session_secret or "").strip()
    if not key or not secret:
        return False
    secret_bytes = secret.encode("utf-8")
    if not (32 <= len(secret_bytes) <= 4096):
        return False
    # Same credential must never sign sessions and authorize API headers.
    if secret == key:
        return False
    return True


def is_loopback_bind(host: str | None) -> bool:
    """Return True only for explicit loopback hosts.

    An empty host means Compose published on all interfaces (``0.0.0.0`` /
    ``::``) and is **not** loopback.
    """
    if host is None:
        return False
    text = str(host).strip()
    if not text:
        return False
    lowered = text.lower()
    if lowered in {"localhost", "ip6-localhost", "ip6-loopback"}:
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def publish_host_from_compose_port(entry: Any) -> str:
    """Return the host IP for one Compose ``ports`` entry.

    Empty string means "all interfaces" (the fail-open Compose short form
    ``5000:5000`` / ``0.0.0.0``).
    """
    if isinstance(entry, dict):
        host = entry.get("host_ip")
        if host is None or str(host).strip() == "":
            return ""
        return str(host).strip()
    text = str(entry).strip().split("/", 1)[0]
    parts = text.split(":")
    if len(parts) >= 3:
        return parts[0].strip()
    # "5000:5000", "5000", or "127.0.0.1:5000" (unusual) — without an IP prefix
    # Compose publishes on all interfaces.
    if len(parts) == 2:
        # Distinguish IP:container from hostPort:container.
        try:
            ipaddress.ip_address(parts[0])
            return parts[0].strip()
        except ValueError:
            return ""
    return ""


def published_hosts_from_compose_ports(ports: Iterable[Any] | None) -> list[str]:
    return [publish_host_from_compose_port(entry) for entry in (ports or [])]


def non_loopback_publish_hosts(hosts: Iterable[str]) -> list[str]:
    """Normalize non-loopback publishes; empty host becomes ``0.0.0.0``."""
    out: list[str] = []
    for host in hosts:
        if is_loopback_bind(host):
            continue
        out.append(host if host else "0.0.0.0")
    return out


def evaluate_host_publish_policy(
    *,
    published_hosts: Iterable[str],
    allow_public: bool,
    auth_ready: bool,
) -> tuple[bool, str]:
    """Return ``(ok, detail)`` without embedding secrets.

    Loopback-only publishes are always OK. Any non-loopback publish requires
    both explicit public opt-in and dashboard authentication.
    """
    exposed = non_loopback_publish_hosts(published_hosts)
    if not exposed:
        return True, "web publish is loopback-only"
    if not allow_public:
        return (
            False,
            "non-loopback web publish requires security.allow_public_web_ingress "
            f"(hosts={','.join(sorted(set(exposed)))})",
        )
    if not auth_ready:
        return (
            False,
            "public web ingress opt-in requires dashboard authentication "
            "(api_key + session secret on the merged config)",
        )
    return (
        True,
        "public web ingress allowed with dashboard authentication "
        f"(hosts={','.join(sorted(set(exposed)))})",
    )


def enforce_merged_public_web_ingress(cfg: dict) -> None:
    """Startup gate: public opt-in on the merged config requires dashboard auth."""
    if not public_web_ingress_allowed(cfg):
        if os.environ.get("AI_FILTER_PUBLIC_BIND_REQUIRED"):
            raise RuntimeError("external host binding requires security.allow_public_web_ingress")
        return
    from routes.browser_auth import browser_login_ready

    if not browser_login_ready():
        raise RuntimeError(
            "security.allow_public_web_ingress is enabled on the merged config, "
            "but dashboard authentication is not ready "
            "(security.api_key + AI_FILTER_SESSION_SECRET or "
            "AI_FILTER_SESSION_SECRET_FILE)"
        )
