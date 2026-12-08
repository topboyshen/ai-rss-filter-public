"""Select the event workbench rollout mode."""

import os


def workbench_mode() -> str:
    mode = os.environ.get("AI_FILTER_EVENT_WORKBENCH", "preview").strip().lower()
    return mode if mode in {"preview", "on", "off"} else "off"
