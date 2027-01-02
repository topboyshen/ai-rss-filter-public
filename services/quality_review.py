"""Build aggregate-only, separately scoped evidence for both quality views."""

import json
import logging
import os
import stat
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)
FILENAME = "quality-review.v1.json"
MAX_SIZE = 4096
_BLIND = ("events", "important", "missed_before", "missed_after")
_AUDIT = ("cases", "titles_accepted", "false_claims_accepted", "originals_missing")
_HUMAN = ("reviewed", "supported")


def _counts(group, fields):
    if not isinstance(group, dict) or set(group) != set(fields):
        raise ValueError("unexpected review fields")
    values = [group[field] for field in fields]
    if not all(type(v) is int and 0 <= v <= 100000 for v in values):
        raise ValueError("invalid count")
    total = values[0]
    if not total or max(values) > total:
        raise ValueError("counts outside sample")
    return dict(zip(fields, values))


def _sample(group, fields, reviewed):
    if not isinstance(group, dict) or set(group) != {*fields, "start", "end"}:
        raise ValueError("invalid dated sample")
    start, end = [date.fromisoformat(group[k]).isoformat() for k in ("start", "end")]
    if not start <= end <= reviewed:
        raise ValueError("invalid sample dates")
    counts = _counts({k: group[k] for k in fields}, fields)
    return dict(counts, start=start, end=end)


def _historical(data):
    day = date.fromisoformat(data["reviewed_on"]).isoformat()
    if day != data["reviewed_on"]:
        raise ValueError("invalid review day")
    out = {"reviewed_on": day}
    if data.get("blind") is not None:
        b = _sample(data["blind"], _BLIND, day)
        if max(b["missed_before"], b["missed_after"]) > b["important"]:
            raise ValueError("misses exceed important events")
        out["blind"] = b
    if data.get("audit") is not None:
        out["audit"] = _sample(data["audit"], _AUDIT, day)
    return out


def _human(group):
    counts = _counts(group, _HUMAN)
    if not 200 <= counts["reviewed"] <= 500:
        raise ValueError("unfinalized human sample")
    return counts


def _evidence(data, strategy):
    if not isinstance(data, dict) or set(data) != {"schema", "reviewed_on", "blind", "audit", "human"}:
        raise ValueError("unexpected review format")
    if type(data["schema"]) is not int or data["schema"] != 1:
        raise ValueError("unknown review schema")
    out = _historical(data)
    gold = data["human"]
    if gold is not None:
        if not isinstance(gold, dict) or set(gold) != {*_HUMAN, "strategy_version"}:
            raise ValueError("invalid human review")
        version = gold["strategy_version"]
        if not isinstance(version, str) or not version.strip():
            raise ValueError("missing human review contract")
        counts = _human({k: gold[k] for k in _HUMAN})
        if version == strategy:
            out["human"] = counts
        else:
            out["other_contract"] = True
    if len(out) == 1:
        raise ValueError("empty review")
    return out


def project(data, strategy):
    """The version check applies to human explanations, never to historical replay."""
    if data is None:
        return {"status": "not_evaluated", "label": "待核对",
                "note": "还没有可展示的复核批次。"}
    try:
        result = _evidence(data, strategy)
    except (ValueError, TypeError, KeyError, OverflowError):
        return {"status": "unavailable", "label": "复核数据暂不可用",
                "note": "本次未能核实复核批次，请稍后再看。"}
    return _report(result)


def _report(result):
    if "human" in result:
        return dict(result, status="human_reviewed", label="已完成人工复核",
                    note="仅统计当前评分版本已完成双人标注和分歧裁决的模型答复，含被拒答复。")
    note = ("已有其他评分版本的人工复核结果，本版单独统计。"
            if result.get("other_contract") else "当前评分版本尚无双人复核定稿。")
    return dict(result, status="partial", label="待人工复核", note=note)


def valid_projection(report):
    """Re-derive public text and allow only the fields for the advertised state."""
    if not isinstance(report, dict):
        return False
    if report.get("status") == "not_evaluated":
        # Readers can still encounter an older worker's v1 snapshot.
        return set(report) == {"status", "label", "note"} and all(
            isinstance(value, str) for value in report.values()
        )
    if report.get("status") == "unavailable":
        return report == project({}, None)
    try:
        result = _historical(report)
        if report.get("other_contract") is True:
            result["other_contract"] = True
        elif "human" in report:
            result["human"] = _human(report["human"])
        return len(result) > 1 and report == _report(result)
    except (ValueError, TypeError, KeyError, OverflowError):
        return False


def load_review(directory: Path):
    """Only the worker reads the optional, bounded aggregate next to its database."""
    path = directory / FILENAME
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with open(path, "rb", opener=lambda path, _: os.open(path, flags)) as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > MAX_SIZE or meta.st_mode & 0o022:
                raise ValueError("unsafe aggregate")
            raw = stream.read(MAX_SIZE + 1)
        if len(raw) > MAX_SIZE:
            raise ValueError("oversized aggregate")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("unexpected review type")
        return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        logger.warning("Could not load aggregate quality review")
        return {}


def _period(group):
    return group["start"] if group["start"] == group["end"] else f'{group["start"]} 至 {group["end"]}'


def review_lines(report):
    """Text shared by the two HTML layouts. Counts refer to independent samples."""
    yield f'复核日期 {report["reviewed_on"]}。{report["note"]}'
    if h := report.get("human"):
        yield f'有原文支持的解释 {h["supported"]}/{h["reviewed"]}，占 {h["supported"]/h["reviewed"]:.1%}。'
    if a := report.get("audit"):
        n = a["cases"]
        yield (f'评分依据核查。{_period(a)} 收录的 {n} 件中，照抄原题时 {a["titles_accepted"]} 件通过，'
               f'故意写错断言时仍有 {a["false_claims_accepted"]} 件通过。'
               f'其中 {a["originals_missing"]} 件未留存原始答复，无法追判当时拒绝是否正确。')
    if b := report.get("blind"):
        n = b["important"]
        yield f'历史快讯回放。{_period(b)} 收录，由参与开发的同一模型单轮盲评 {b["events"]} 件，标为重要的有 {n} 件。'
        if n:
            yield (f'收录后 30 分钟内，8 次检查默认前 15 条均未出现的事件'
                   f'在原版有 {b["missed_before"]} 件，回放候选有 {b["missed_after"]} 件。'
                   '分层样本未加权，不能推算全站漏项率。这项回放仅衡量可见性，无法评定解释是否准确。')
