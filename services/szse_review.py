"""A private reading queue. Never changes the application's paid scoring rules."""
from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

from services.szse_disclosures import DETAIL


# Frozen review vocabulary. A match invites inspection, never automatic scoring.
REVIEW_TERMS = (
    "立案调查", "留置", "终止上市", "退市", "风险警示", "破产", "重整", "违约",
    "重大事故", "重大处罚", "刑事判决", "问询函", "紧急风险提示", "紧急发出风险提示",
    "紧急预警", "网络攻击", "黑客攻击", "AI攻击", "数据泄露", "信息泄露", "安全漏洞",
    "盗划", "盗刷", "要约收购",
) + tuple(
    owner + verb + "变更"
    for owner in ("控制权", "实控人", "实际控制人")
    for verb in ("", "拟", "拟发生", "可能发生", "将", "将发生", "发生")
) + ("重大事项停牌",)


def digest(uid):
    return hashlib.sha256(uid.encode()).hexdigest()


def _attachment_key(title):
    # Collapse only known document bundles, same issuer, stage and date.
    # Unknown subjects and later stages retain an individual link and group.
    if "要约收购报告书摘要" in title and not re.search("更正|修订|补充|取消|终止|变更", title):
        return "要约收购摘要"
    if "问询函" in title and "回复" in title and "延期" not in title:
        issue = "可转债" if "可转换公司债券" in title else "定向发行" if "向特定对象发行股票" in title else ""
        if issue:
            round_no = re.search(r"第[一二三四五六七八九十0-9]+轮", title)
            return issue + (round_no.group() if round_no else "") + "问询回复"
    if "重整计划" in title and ("执行完毕" in title or ("执行情况" in title and "监督报告" in title)):
        return "重整计划执行"
    return ""


def route(item, handled):
    key = digest(item["id"])
    match = next((term for term in REVIEW_TERMS if term in item["title"]), "")
    if handled is None:
        status = "unknown"
    elif key in handled:
        status = "handled"
    else:
        status = "review" if match else "catalogued"
    bundle = _attachment_key(item["title"]) if match and len(item["codes"]) == 1 else ""
    group = "|".join((item["source_time"][:10], ",".join(item["codes"]), bundle or key))
    return dict(item, link=DETAIL + item["id"], id_sha256=key, matched=match,
                disposition=status, group=group, submitted=False)


def known_links(database: Path, items):
    """Read exact links via existing indexes, in short batches. Missing evidence is unknown."""
    seen = set()
    links = [DETAIL + row["id"] for row in items]
    db = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0, isolation_level=None)
    try:
        db.execute("PRAGMA query_only=ON")
        for start in range(0, len(links), 150):
            chunk = links[start:start + 150]
            placeholders = ",".join("?" for _ in chunk)
            for table in ("article_publication_metadata", "article_sources", "article_terminal_decisions", "news_cache"):
                query = f"SELECT DISTINCT link FROM {table} WHERE link IN ({placeholders})"
                seen.update(digest(row[0][len(DETAIL):]) for row in db.execute(query, chunk))
        return seen
    finally:
        db.close()


# Additional, exploratory title checks operate on the unmarked backlog only.
# Keep their counts apart from the frozen vocabulary and the paid pipeline.
_SECONDARY_CHECKS = (
    ("立案文书", re.compile(r"立案(?:告知|通知|决定)书")),
    ("行政处罚文书", re.compile(r"行政处罚(?:事先告知|决定)书")),
    ("逾期", re.compile(r"(?:债务|贷款|债券)逾期")),
    ("账户冻结", re.compile(r"账户.{0,12}被冻结")),
    ("司法拍卖或强制执行", re.compile(r"司法拍卖|被重新拍卖|被司法强制执行")),
    ("诉讼或仲裁", re.compile(r"重大(?:诉讼|仲裁)")),
)


def secondary_reasons(title, decision):
    """Describe possible review topics without claiming that an event took place."""
    if decision != "catalogued":
        return []
    return [topic for topic, pattern in _SECONDARY_CHECKS if pattern.search(title)]
