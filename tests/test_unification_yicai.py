"""Exercise the compiled Yicai handler with a simulated success-only route cache."""

from test_rsshub_compat_build import YICAI, _handler


def _read_three_times(*, unpatched):
    """Keep one cache key across an empty feed, its recovery and a repeat read."""
    article = {"title": "Recovered", "link": "https://example.invalid/news/1"}
    calls = []
    cached = None
    reads = []
    for items in ([], [article], []):
        if cached is None:
            response = _handler(YICAI, unpatched=unpatched, items=items)
            calls.extend(response["calls"])
            if not response["ok"]:
                assert response["error_message"].startswith("this route is empty")
                reads.append(None)
                continue
            # Admit every successful handler return, including feeds with zero items.
            cached = response["result"]
        reads.append([item["title"] for item in cached["item"]])
    return reads, calls


def test_yicai_latest_retries_after_empty_then_reuses_the_recovered_feed():
    control, control_calls = _read_three_times(unpatched=True)
    patched, patched_calls = _read_three_times(unpatched=False)

    assert control == [[], [], []]
    assert len(control_calls) == 1
    assert patched == [None, ["Recovered"], ["Recovered"]]
    assert patched_calls == control_calls * 2
