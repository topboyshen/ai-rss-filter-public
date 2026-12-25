"""Exercise the same validated news payload used by the worker."""

from services.home_projection import project_home_module


def project_news(source):
    return project_home_module(
        "realtime", source, generated_at="2026-12-19T00:00:00Z", ingestion_state="complete",
    )["data"]


def project_item(entry):
    """Project a single prepared item from the fresh news section."""
    [item] = project_news({"entries": [entry], "fresh_count": 1, "fallback_count": 0})["items"]
    return item
