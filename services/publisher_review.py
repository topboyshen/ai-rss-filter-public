"""Read-only exceptions for the default news shelf. No reranking of model output."""

import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from core.source_contract import valid_article_snapshot
from services.news_reading import preferred_news_title
from services.public_content import public_article_url, public_source_name

logger = logging.getLogger(__name__)
WINDOW = 45 * 60
_DOMAINS = (
    "gov.cn", "sse.com.cn", "szse.cn", "cninfo.com.cn", "cls.cn", "36kr.com",
    "caixin.com", "yicai.com", "10jqka.com.cn", "gelonghui.com", "eastmoney.com",
    "wallstreetcn.com", "jin10.com",
)
_COMMENT = re.compile(
    r"[？?]|会议纪要|概率|或迎|考验|预计未来|未发生|不涉及|辟谣|澄清|销售榜|传闻|"
    r"网传|据传|有望|或将|疑似|消息人士|知情人士|盘前|复盘|快评|点评|解读|研报|"
    r"一图|图解|周报|早报|晨报|晚报|盘点|综述|汇总|早知道|直播|盘中|涨停|跌停|股价大|"
    r"例行|议案|致辞|建议关注|看好|投资者关系|互动平台|法律意见|核查意见|股东会|股东大会"
)
_RISK = re.compile(
    r"终止上市|行政监管措施|督促函|收到.{0,12}(警示函|监管函)|欺诈发行|"
    r"涉嫌诈骗|被诈骗|破产(重整|清算|申请)|预重整|立案调查|复产.{0,16}(?:延后|延期|推迟)|"
    r"停产.{0,12}(?:天|月|延长)|启动.{0,10}调查|被刑拘|被刑事拘留|"
    r"责令(停产|改正)|行政处罚决定|吊销.{0,12}许可证|数据泄露|出口(管制|禁令)|"
    r"债务违约|未能按期兑付|无法按期偿还|不能享受.{0,12}税率|控制权.{0,6}(变更|转让)|"
    r"(亏损|损失|资不抵债).{0,24}亿|亿.{0,8}(净亏损|损失)"
)
_PUBLIC = re.compile(
    r"国务院|国常会|[两三四五六七八九十多]部门|交易所|人民银行|国家.{0,8}(局|委|部|办)|"
    r"商务部|财政部|工信部|信息化部|证监会|"
    r"发改委|市场监管总局|金融监管总局|央行|美联储|欧盟|全国人大|最高法|"
    r"先行赔付|出口限制|出口许可|退税|税收减免|税率|基本医保|医保支付|强制性.{0,4}(国标|标准)|行业标准|国家标准|关税|补贴|法案|新规|禁令"
)
_ACTION = re.compile(
    r"批准|批复|签署|修订|颁布|出台|印发|发布|落地|实施|施行|生效|执行|废止|"
    r"上调|下调|降至|提高至|纳入|进入|调整|延续|取消|征收|扩大|暂停|禁止|重启|恢复|降准|降息|加息"
)
_DEAL = re.compile(
    r"(?:国家|国资).{0,18}基金.{0,6}(?:设立|成立)|(?:成立|设立).{0,18}(?:国家|国资).{0,12}基金|"
    r"重大资产重组|发行股份购买|重组.{0,8}(?:获批|过会|终止)|(?:收购|资产).{0,24}交割完成|"
    r"(?:拟投资|收购|并购|出售|转让|增资|投资建设|购买|签订|签署|中标|采购|投产).{0,22}(?:\d[\d.]*亿|股权|矿权)|"
    r"(?:\d[\d.]*亿|探矿权|采矿权).{0,18}(?:收购|增资|并购|投资建设|采购|合同)|"
    r"中标.{0,24}(?:探矿权|采矿权)|控股股东.{0,14}协议转让"
)
_INDUSTRY = re.compile(
    r"(?:储能|芯片|半导体|光刻|机器人|电池|稀土|算力|核电|新药|大模型).{0,28}"
    r"(?:量产|并网|获批|断供|停产|禁售|投产|首次.{0,8}(?:突破|反超))|"
    r"(?:首次反超|采购|实现量产|停止供应|全面断供).{0,24}(?:芯片|半导体|电池|稀土|机器人)"
)


def materiality(title: str) -> int:
    """Require a concrete action or risk in publisher text alone."""
    if not 8 <= len(title) <= 180 or _COMMENT.search(title):
        return 0
    if _RISK.search(title):
        return 3
    if _PUBLIC.search(title) and _ACTION.search(title):
        return 2
    return int(bool(_DEAL.search(title) or _INDUSTRY.search(title)))


# Start at the indexed ledger clock. Verify the same article, strategy, event
# and decision at all joins. Only publisher text can leave the query boundary.
_QUERY = """
WITH recent AS (
  SELECT id, link, event_id, feed_url, strategy_version, available_at
    FROM backtest_signals
   WHERE available_at BETWEEN :start AND :now
     AND recorded_at <= :now AND scored_at <= :now
     AND revision_key='base' AND score_path='llm_safe_neutral_grounding'
     AND score=4 AND selected=0 AND irrelevance_veto=0 AND is_similarity_copy=0
   ORDER BY available_at DESC, id DESC LIMIT 400
)
SELECT s.link, s.feed_url, s.event_id, s.strategy_version, m.first_seen_at,
       b.claim_key, b.snapshot_hash, e.claim_text, e.snapshot_text, c.tag, c.logic
  FROM recent s
  JOIN article_publication_metadata m ON m.link=s.link AND m.feed_url=s.feed_url
  JOIN news_cache c ON c.link=s.link AND c.feed_url=s.feed_url AND c.event_id=s.event_id
    AND c.strategy_version=s.strategy_version AND c.created_at<=:now
    AND c.score_path='llm_safe_neutral_grounding' AND c.score=4
  JOIN backtest_signal_title_bindings b ON b.ledger_signal_id=s.id AND b.link=s.link
    AND b.event_id=s.event_id AND b.strategy_version=s.strategy_version
    AND b.binding_source='decision' AND b.bound_at<=:now
  JOIN event_evidence e ON e.event_id=b.event_id AND e.source_uri=b.link
    AND e.claim_key=b.claim_key AND e.snapshot_hash=b.snapshot_hash
    AND e.source_type='article' AND e.mapping_id IS NULL AND e.snapshot_text=c.raw_title
    AND e.observed_at<=s.available_at AND e.created_at<=s.available_at
 WHERE m.first_seen_at BETWEEN :start AND s.available_at
   AND m.published_precision='datetime'
   AND m.published_at BETWEEN m.first_seen_at-14400 AND m.first_seen_at
   AND NOT EXISTS (SELECT 1 FROM article_sources x
                    WHERE x.link=s.link AND x.first_seen_at<m.first_seen_at)
   AND NOT EXISTS (SELECT 1 FROM article_terminal_decisions t WHERE t.link=s.link)
   AND EXISTS (SELECT 1 FROM events v WHERE v.event_id=s.event_id
               AND v.merged_into IS NULL AND v.merge_state='active')
   AND NOT EXISTS (SELECT 1 FROM article_content_caps x WHERE x.link=s.link
                    AND x.strategy_version=s.strategy_version AND x.capped=1)
   AND NOT EXISTS (SELECT 1 FROM backtest_signals x WHERE x.link=s.link
                    AND x.strategy_version=s.strategy_version AND x.id!=s.id)
 ORDER BY m.first_seen_at DESC, s.link
"""


def _public_link(link):
    if not isinstance(link, str) or "ai_filter_long_url=" in link.casefold():
        return False
    if public_article_url(link, reject_whitespace=True) != link:
        return False
    parsed = urlsplit(link)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and any(
        host == domain or host.endswith("." + domain) for domain in _DOMAINS
    )


def _read(path, now, cfg, feed, eligible):
    if not cfg.get("scoring_strategy_version"):
        return []
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro",
                                 uri=True, timeout=0.25)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(_QUERY, {"start": now - WINDOW, "now": now}).fetchall()
    blocks = [re.compile(pattern) for pattern in cfg.get("blacklist") or []]
    result = []
    for row in rows:
        title = row["snapshot_text"]
        if not valid_article_snapshot(row["claim_key"], row["claim_text"], title, row["snapshot_hash"]):
            continue
        if (not materiality(title) or preferred_news_title(title) != title or
                re.search(r"[<>\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]|https?://", title, re.I)):
            continue
        if any(pattern.search(title) for pattern in blocks) or not eligible(dict(row), cfg):
            continue
        source = public_source_name(feed(cfg, row["feed_url"]).get("name"))
        if not source or not _public_link(row["link"]):
            continue
        result.append(dict(
            title=title, raw_title=title, source=source, link=row["link"],
            feed_url=row["feed_url"], time=row["first_seen_at"],
            importance_score=4.0, direction="未判断", _realtime_section="fresh_observe",
            _publisher_review=True, _origin_event=row["event_id"],
        ))
    return result


def review_titles(*args, **kwargs):
    """Legacy schemas or unavailable evidence must not interrupt the normal feed."""
    try:
        return _read(*args, **kwargs)
    except (sqlite3.Error, OSError, ValueError, TypeError, re.error) as exc:
        logger.warning("Publisher review unavailable (%s)", type(exc).__name__)
        return []


def _signed_contract(title):
    # Suppress repeat wire reports only for an explicit, signed transaction.
    if "合同" not in title or re.search(r"拟|将|意向|终止|撤销|变更|补充|履行|解除|续签|未签", title):
        return None
    issuer = re.match(r"([\w*]{2,16})[：:]", title)
    amounts = re.findall(r"\d+(?:\.\d+)?(?:万亿|亿|万)(?:美元|欧元|元|港元|日元)", title)
    if issuer and len(amounts) == 1 and re.search(r"签[订署约]", title):
        return issuer[1], amounts[0]
    return None


def _same(item, other):
    event = item.get("_origin_event") or item.get("event_id")
    if item["link"] == other["link"] or (
        event and event in (other.get("_origin_event"), other.get("event_id"))
    ):
        return True
    left, right = (re.sub(r"\s+", "", e.get("raw_title") or e["title"]) for e in (item, other))
    if left and left == right:
        return True
    signature = _signed_contract(item.get("raw_title") or item["title"])
    return signature is not None and signature == _signed_contract(other.get("raw_title") or other["title"])


def extend_view(entries, observations, reviews, now, *, bucket, cap, limit):
    """Keep the lead and every strong signal. Budget one carry per publisher."""
    keep = list(entries)
    added = []
    used = set()
    options = []
    for item in reviews + observations:
        if not isinstance(item.get("time"), (int, float)):
            continue
        age = now - item["time"]
        if age < 0 or age > WINDOW:
            continue
        title = item.get("raw_title") or ""
        strength = materiality(title)
        check = bool(item.get("_publisher_review"))
        if not strength and (check or item.get("importance_score", 0) < 7.5 or _COMMENT.search(title)):
            continue
        options.append((strength, check, item))
    options.sort(key=lambda x: (x[0], x[1], x[2]["importance_score"], x[2]["time"]), reverse=True)
    for _, check, item in options:
        name = bucket(item)
        if name in used or any(_same(item, other) for other in entries + added):
            continue
        if check and sum(bool(e.get("_publisher_review")) for e in added) >= 2:
            continue
        full = sum(bucket(e) == name for e in keep) >= cap
        if full or len(keep) + len(added) >= limit:
            choices = [
                (e["importance_score"], e["time"], i)
                for i, e in enumerate(keep)
                if i and e["_realtime_section"].endswith("_observe")
                and isinstance(e.get("time"), (int, float)) and "importance_score" in e
                and (not full or bucket(e) == name)
                and now - e["time"] > (300 if full else 1800)
                and (now - e["time"] > WINDOW or
                     (e["importance_score"] < 7 and not materiality(e.get("raw_title") or "")))
            ]
            if not choices:
                continue
            keep.pop(min(choices)[2])
        used.add(name)
        added.append({**item, "_realtime_section": "fresh_observe"})
        if len(added) == 4:
            break
    return keep, added
