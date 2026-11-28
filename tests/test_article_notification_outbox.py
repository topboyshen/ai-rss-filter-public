import io
import json
from urllib.error import HTTPError

import pytest

from core import notifier
from db import database, telegram_outbox

CFG = {"telegram": {"enabled": True, "chat_id": "first", "bot_token": "fake"}, "scoring_strategy_version": "v1"}
LINK = "https://example.test/notice"
KEY = telegram_outbox.article_key(LINK, "v1")


def persist():
    notice = notifier.prepare_telegram_notice("article", LINK, 9, "tag", "logic", CFG, 8)
    database.set_cached_entry(LINK, "article", "article", 9, "tag", "logic",
                              strategy_version="v1", telegram_notice=notice)


def state():
    with database.get_read_only_connection() as conn:
        row = conn.execute("SELECT state, attempts, message_id, ready_at FROM telegram_article_outbox").fetchone()
    return tuple(row) if row else None


def test_cache_rollback_includes_notification(monkeypatch):
    database.init_db()
    def reject(_conn):
        raise RuntimeError("commit failed")
    monkeypatch.setattr(database, "_commit_dashboard_inputs", reject)
    with pytest.raises(RuntimeError, match="commit failed"):
        persist()
    assert state() is None


class Receipt(io.BytesIO):
    status = 200


def test_claim_and_receipt_survive_replay_and_config_changes(monkeypatch):
    database.init_db()
    persist()
    persist()
    changed = {"telegram": dict(CFG["telegram"], chat_id="different")}
    notifier.drain_due_notices(changed)
    assert state()[:2] == ("pending", 0)
    def accept(token, destination, message):
        assert token == "fake" and destination == "first" and "article" in message
        # Simulate a second process competing during the HTTP request.
        assert not notifier.deliver_queued_notice(CFG, KEY)
        return Receipt(b'{"ok":true,"result":{"message_id":42}}')
    monkeypatch.setattr(notifier, "_request", accept)
    notifier.drain_due_notices(CFG)
    persist()
    notifier.drain_due_notices(CFG)
    assert state()[:3] == ("confirmed", 1, 42)


def test_ambiguous_delivery_and_throttle(monkeypatch):
    database.init_db()
    persist()
    now = [1000]
    monkeypatch.setattr(notifier.time, "time", lambda: now[0])
    calls = []
    def respond(*_args):
        calls.append(1)
        if len(calls) == 1:
            body = io.BytesIO(json.dumps({"parameters": {"retry_after": 30}}).encode())
            raise HTTPError("https://example.invalid", 429, "throttle", {}, body)
        raise TimeoutError("lost ACK")
    monkeypatch.setattr(notifier, "_request", respond)
    notifier.drain_due_notices(CFG)
    assert state() == ("throttled", 1, None, 1030)
    notifier.drain_due_notices(CFG)
    now[0] += 30
    notifier.drain_due_notices(CFG)
    persist()
    notifier.drain_due_notices(CFG)
    assert state()[:2] == ("delivery_unknown", 2)
    assert len(calls) == 2
