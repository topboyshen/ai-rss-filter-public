import json
import logging
import os
import socket
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from utils.helpers import escape_html, safe_http_url

# Telegram rejects messages above 4096 characters, so keep headroom for entity
# parsing instead of losing an oversized alert inside the failure branch.
_MAX_MESSAGE_CHARS = 3900
_FALLBACK_TITLE_CHARS = 300
_FALLBACK_TAG_CHARS = 120
_FALLBACK_LOGIC_CHARS = 300
_LAST_RESORT_TITLE_CHARS = 120
_LAST_RESORT_TAG_CHARS = 60
_LAST_RESORT_LOGIC_CHARS = 200
_LINK_OMITTED = "\n\U0001f517 原文链接超过单条消息上限，已省略"


def _telegram_message(title, link, score, tag, logic):
    msg = (
        "\U0001f6a8 <b>超重磅 A 股情报</b>\n\n"
        f"\U0001f4ca 评分：<b>{escape_html(score)}分</b>\n"
        f"\U0001f3f7 标签：{escape_html(tag)}\n"
        f"\U0001f4a1 逻辑：{escape_html(logic)}\n\n"
        f"\U0001f4c4 标题：{escape_html(title)}"
    )
    if link:
        msg += f'\n\U0001f517 链接：<a href="{escape_html(link)}">打开原文</a>'
    return msg


def _clip(value, limit):
    return str(value or "")[:limit]


def _bounded_telegram_message(title, link, score, tag, logic):
    """Degrade an oversized alert instead of letting the provider reject it whole.

    The source link is the only way back to the article, so it survives the
    first two degradations: title, tag and explanation are shortened before the
    link is considered.  A link that still cannot fit the smallest message is
    omitted explicitly; it is never truncated, which would forge a different
    address.  tag/logic are contract-bounded upstream; shortening them only
    protects callers outside that contract.
    """
    msg = _telegram_message(title, link, score, tag, logic)
    if len(msg) <= _MAX_MESSAGE_CHARS:
        return msg
    msg = _telegram_message(
        _clip(title, _FALLBACK_TITLE_CHARS),
        link,
        score,
        _clip(tag, _FALLBACK_TAG_CHARS),
        _clip(logic, _FALLBACK_LOGIC_CHARS),
    )
    if len(msg) <= _MAX_MESSAGE_CHARS:
        return msg
    msg = _telegram_message(
        _clip(title, _LAST_RESORT_TITLE_CHARS),
        link,
        score,
        _clip(tag, _LAST_RESORT_TAG_CHARS),
        _clip(logic, _LAST_RESORT_LOGIC_CHARS),
    )
    if len(msg) <= _MAX_MESSAGE_CHARS:
        return msg
    return _telegram_message(
        _clip(title, _LAST_RESORT_TITLE_CHARS),
        "",
        score,
        _clip(tag, _LAST_RESORT_TAG_CHARS),
        _clip(logic, _LAST_RESORT_LOGIC_CHARS),
    ) + _LINK_OMITTED


def _destination(cfg):
    return str(cfg.get("telegram", {}).get("chat_id") or os.environ.get("TELEGRAM_CHAT_ID", ""))


def prepare_telegram_notice(title, link, score, tag, logic, cfg, threshold):
    if not cfg.get("telegram", {}).get("enabled") or score < threshold:
        return None
    return _destination(cfg), _bounded_telegram_message(
        title, safe_http_url(link, fallback=""), score, tag, logic
    )


def _token(cfg):
    return cfg.get("telegram", {}).get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")


def _request(token, destination, message):
    body = json.dumps({
        "chat_id": destination, "text": message, "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }, ensure_ascii=False).encode("utf-8")
    request = Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body,
                      headers={"Content-Type": "application/json"}, method="POST")
    return urlopen(request, timeout=10)


def _provider_result(token, destination, message):
    try:
        with _request(token, destination, message) as response:
            raw = response.read(65537)
            receipt = json.loads(raw) if len(raw) <= 65536 else {}
            message_id = receipt["result"]["message_id"]
            if response.status == 200 and receipt["ok"] is True and type(message_id) is int and message_id > 0:
                return "confirmed", message_id, 0
    except HTTPError as exc:
        with exc:
            if exc.code == 429:
                try:
                    delay = int(json.loads(exc.read(65536))["parameters"]["retry_after"])
                except (KeyError, TypeError, ValueError, OverflowError, OSError, HTTPException):
                    delay = 60
                return "throttled", None, min(2**62, max(1, delay))
            if exc.code in (400, 401, 403, 404):
                return "rejected", None, 0
    except URLError as exc:
        if isinstance(exc.reason, (ConnectionRefusedError, socket.gaierror)):
            return "pending", None, 60
    except Exception as exc:
        logging.warning("Telegram receipt unavailable: %s", type(exc).__name__)
    return "delivery_unknown", None, 0


def deliver_queued_notice(cfg, key):
    from db import database, telegram_outbox

    destination, token = _destination(cfg), _token(cfg)
    if not cfg.get("telegram", {}).get("enabled") or not token or not destination:
        return False
    with database.get_connection() as conn:
        message = telegram_outbox.claim(conn, key, destination, int(time.time()))
    if message is None:
        return False
    state, message_id, delay = _provider_result(token, destination, message)
    now = int(time.time())
    with database.get_connection() as conn:
        telegram_outbox.finish(conn, key, state, message_id, now + delay, now)
    if state != "confirmed":
        logging.warning("Telegram article delivery state=%s key=%s", state, key)
    return state == "confirmed"


def drain_due_notices(cfg):
    from db import database, telegram_outbox

    destination = _destination(cfg)
    if not cfg.get("telegram", {}).get("enabled") or not destination or not _token(cfg):
        return
    with database.get_read_only_connection() as conn:
        keys = telegram_outbox.due_keys(conn, destination, int(time.time()))
    for key in keys:
        deliver_queued_notice(cfg, key)


def send_telegram_notification(title, link, score, tag, logic, cfg, notify_threshold=None, queued=False):
    if not cfg.get("telegram", {}).get("enabled"):
        return False
    if notify_threshold is None:
        from db.database import get_feed_thresholds
        notify_threshold = get_feed_thresholds(cfg, "")["notify"]
    if queued:
        from db.telegram_outbox import article_key
        try:
            return deliver_queued_notice(cfg, article_key(link, str(cfg.get("scoring_strategy_version", ""))))
        except Exception as exc:
            logging.warning("Telegram outbox delivery interrupted: %s", type(exc).__name__)
            return False
    notice = prepare_telegram_notice(title, link, score, tag, logic, cfg, notify_threshold)
    if not notice or not notice[0] or not _token(cfg):
        return False
    try:
        with _request(_token(cfg), *notice) as response:
            return response.status == 200
    except Exception as exc:
        logging.warning("Telegram notification failed: %s", type(exc).__name__)
        return False
