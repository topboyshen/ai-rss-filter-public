"""Offline pre-model recall audit for blacklist, local reject and model paths.

The existing Gold sampler starts from validated model responses.  It cannot
measure articles that stopped before a model call.  This tool reads one bounded
operator snapshot, deduplicates upstream samples, replays the explicit
blacklist and local reject rules, joins recorded decisions, and writes a blind
annotation CSV.  A later report joins human labels back to the private mapping.

It reads explicit files only.  It never loads application configuration, a
database, a model or the network, and it never changes policy.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from utils.helpers import plain_text_from_markup
from utils.score_artifacts import (
    content_hash,
    private_directory,
    write_private_bytes,
    write_private_json,
)

SCHEMA = "ai-filter-pre-model-recall-v1"
MAX_INPUT_BYTES = 512 * 1024
MAX_SAMPLES = 500
MAX_DECISIONS = 500
MAX_RULES = 200
MAX_TEXT_CHARS = 8192
MAX_PROPOSAL_RULES = 50

SAMPLE_FIELDS = frozenset({
    "sample_id", "title", "summary", "link", "feed_url", "published_at", "pair_id",
})
DECISION_FIELDS = frozenset({
    "link", "selected", "score_path", "score", "model_attempts",
})
LOCAL_RULE_FIELDS = frozenset({
    "pattern", "score", "tag", "logic", "protect_keywords",
})
TOP_FIELDS = frozenset({
    "schema", "strategy_version", "pass_threshold", "blacklist",
    "local_reject_rules", "upstream", "decisions", "population",
})
REQUIRED_TOP = frozenset({"schema", "blacklist", "local_reject_rules", "upstream"})
PROPOSAL_FIELDS = frozenset({"blacklist_protect", "local_reject_protect"})
PRE_MODEL_STAGES = frozenset({
    "invalid_empty_title", "invalid_already_scored", "invalid_source_text",
    "blacklist", "local_reject", "fast_pass_no_model",
})
STAGE_ORDER = (
    "invalid_empty_title", "invalid_already_scored", "invalid_source_text",
    "blacklist", "local_reject", "fast_pass_no_model", "model_eligible",
)
BLIND_FIELDS = (
    "audit_id", "title", "summary", "link", "feed_url", "published_at",
    "relevance", "should_be_selected", "note",
)
LABEL_FIELDS = ("relevance", "should_be_selected")
REPORT_LIMITATIONS = [
    "Offline replay is not proof that a historical refresh processed the item.",
    "The per-feed processing limit can drop entries before the blacklist check.",
    "Missing decisions remain unknown; they are not counted as rejected.",
    "Miss and false-admission rates use rows with a known selection status; coverage is reported separately.",
    "Human labels are sample judgments; rates describe this sample.",
    "A proposal is a simulation and does not change runtime policy.",
    "Selection metrics are not investment accuracy or return evidence.",
]


def _text(value, name: str, *, required: bool = False) -> str:
    if not isinstance(value, str) or len(value) > MAX_TEXT_CHARS:
        raise ValueError(f"{name} must be a bounded string")
    if required and not value.strip():
        raise ValueError(f"{name} must not be empty")
    return value


def _number(value, name: str, *, low: float = 0.0, high: float = 10.0):
    if type(value) not in (int, float) or not low <= float(value) <= high:
        raise ValueError(f"{name} must be a number in {low}..{high}")
    return float(value)


def _compile(pattern: str, name: str):
    try:
        return re.compile(pattern)
    except re.error:
        raise ValueError(f"{name} contains an invalid regular expression") from None


def _validated_blacklist(value) -> tuple[list[str], re.Pattern]:
    if not isinstance(value, list) or len(value) > MAX_RULES:
        raise ValueError("blacklist must contain at most 200 patterns")
    rules = [_text(rule, "blacklist pattern") for rule in value]
    combined = _compile("|".join(rules), "blacklist") if rules else re.compile("$^")
    return rules, combined


def _validated_local_rules(value) -> tuple[dict, list[re.Pattern]]:
    if not isinstance(value, dict) or set(value) - {"enabled", "protect_keywords", "rules"}:
        raise ValueError("local_reject_rules has an unsupported shape")
    protect = value.get("protect_keywords", [])
    rules = value.get("rules", [])
    if not isinstance(protect, list) or len(protect) > MAX_RULES:
        raise ValueError("local protect keywords are not bounded")
    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise ValueError("local rules are not bounded")
    normalized, compiled = [], []
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) - LOCAL_RULE_FIELDS:
            raise ValueError("local rule has an unsupported shape")
        pattern = _text(rule.get("pattern"), "local pattern", required=True)
        compiled.append(_compile(pattern, "local rule"))
        rule_protect = rule.get("protect_keywords", [])
        if not isinstance(rule_protect, list) or len(rule_protect) > MAX_RULES:
            raise ValueError("local rule protect keywords are not bounded")
        normalized.append({
            "pattern": pattern,
            "score": _number(rule.get("score", 2.0), "local score"),
            "tag": _text(rule.get("tag", ""), "local tag"),
            "logic": _text(rule.get("logic", ""), "local logic"),
            "protect_keywords": [
                _text(word, "local protect keyword") for word in rule_protect
            ],
        })
    return {
        "enabled": value.get("enabled") is True,
        "protect_keywords": [
            _text(word, "local protect keyword") for word in protect
        ],
        "rules": normalized,
    }, compiled


def _validated_upstream(value) -> list[dict]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_SAMPLES:
        raise ValueError("upstream must contain 1..500 samples")
    samples = []
    for sample in value:
        if not isinstance(sample, dict) or set(sample) - SAMPLE_FIELDS:
            raise ValueError("upstream sample has an unsupported shape")
        _text(sample.get("title"), "title", required=True)
        for field in ("sample_id", "summary", "link", "feed_url", "pair_id"):
            _text(sample.get(field, ""), field)
        published = sample.get("published_at")
        if published is not None and (type(published) is not int or published < 0):
            raise ValueError("published_at must be a non-negative integer or null")
        samples.append({field: sample.get(field, "") for field in SAMPLE_FIELDS})
        samples[-1]["published_at"] = published
        samples[-1]["title"] = sample["title"]
    return samples


def _validated_decisions(value) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_DECISIONS:
        raise ValueError("decisions must contain at most 500 rows")
    decisions, seen = [], set()
    for row in value:
        if not isinstance(row, dict) or set(row) - DECISION_FIELDS:
            raise ValueError("decision has an unsupported shape")
        link = _text(row.get("link"), "decision link", required=True)
        if link in seen:
            raise ValueError("duplicate decision link")
        seen.add(link)
        selected = row.get("selected")
        if selected is not None and type(selected) is not bool:
            raise ValueError("selected must be boolean or null")
        attempts = row.get("model_attempts", 0)
        if type(attempts) is not int or not 0 <= attempts <= 1000:
            raise ValueError("model_attempts must be a bounded integer")
        score = row.get("score")
        if score is not None:
            score = _number(score, "decision score", low=-10.0)
        decisions.append({
            "link": link,
            "selected": selected,
            "score_path": _text(row.get("score_path", ""), "score_path"),
            "score": score,
            "model_attempts": attempts,
        })
    return decisions


def _validated_population(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - set(STAGE_ORDER):
        raise ValueError("population has an unsupported stage")
    population = {}
    for stage, count in value.items():
        if type(count) is not int or count < 0:
            raise ValueError("population counts must be non-negative integers")
        population[stage] = count
    return population


def load_document(value) -> dict:
    if not isinstance(value, dict) or not REQUIRED_TOP <= set(value) <= TOP_FIELDS:
        raise ValueError("snapshot has an unsupported shape")
    if type(value["schema"]) is not int or value["schema"] != 1:
        raise ValueError("unsupported snapshot schema")
    blacklist, combined = _validated_blacklist(value["blacklist"])
    local_rules, compiled_rules = _validated_local_rules(value["local_reject_rules"])
    return {
        "schema": 1,
        "strategy_version": _text(value.get("strategy_version", ""), "strategy_version"),
        "pass_threshold": _number(value.get("pass_threshold", 5.0), "pass_threshold"),
        "blacklist": blacklist,
        "local_reject_rules": local_rules,
        "upstream": _validated_upstream(value["upstream"]),
        "decisions": _validated_decisions(value.get("decisions")),
        "population": _validated_population(value.get("population")),
        "_blacklist_re": combined,
        "_local_res": compiled_rules,
    }


def load_proposal(value) -> dict:
    if value is None:
        return {"blacklist_protect": [], "local_reject_protect": []}
    if not isinstance(value, dict) or set(value) - PROPOSAL_FIELDS:
        raise ValueError("proposal has an unsupported shape")
    proposal = {}
    for field in ("blacklist_protect", "local_reject_protect"):
        patterns = value.get(field, [])
        if not isinstance(patterns, list) or len(patterns) > MAX_PROPOSAL_RULES:
            raise ValueError("proposal rules are not bounded")
        proposal[field] = [
            _text(pattern, field, required=True) for pattern in patterns
        ]
        for pattern in proposal[field]:
            _compile(pattern, field)
    return proposal


def _sample_key(sample: dict, title: str) -> tuple:
    link = sample.get("link", "").strip()
    if link:
        return "link", link
    return "title", title, sample.get("feed_url", "").strip()


def _dedupe(samples: list[dict]) -> tuple[list[dict], int]:
    seen, kept = set(), []
    for sample in samples:
        title = plain_text_from_markup(sample["title"])
        key = _sample_key(sample, title)
        if key in seen:
            continue
        seen.add(key)
        kept.append(sample)
    return kept, len(samples) - len(kept)


def _blacklist_hit(title: str, document: dict):
    match = document["_blacklist_re"].search(title)
    if match is None:
        return None
    rules = [
        pattern for pattern in document["blacklist"]
        if _compile(pattern, "blacklist").search(title)
    ]
    return {"matched_text": match.group(), "rules": rules}


def _local_hit(title: str, document: dict, extra_protect):
    rules = document["local_reject_rules"]
    if not rules["enabled"]:
        return None
    protect = list(rules["protect_keywords"])
    extra_patterns = [
        _compile(pattern, "local_reject_protect")
        for pattern in extra_protect if pattern
    ]
    for index, rule in enumerate(rules["rules"]):
        keywords = [*protect, *rule["protect_keywords"]]
        if any(word and word in title for word in keywords):
            continue
        # Proposal protections are regexes (normalized title), matching the
        # documented blacklist_protect semantics; runtime protect_keywords
        # remain literal substrings, matching processor._match_local_reject.
        if any(pattern.search(title) for pattern in extra_patterns):
            continue
        if document["_local_res"][index].search(title):
            return {
                "rule_index": index,
                "rule_pattern": rule["pattern"],
                "rule_score": rule["score"],
                "rule_tag": rule["tag"],
            }
    return None


def _classify(title: str, summary: str, document: dict, proposal: dict, decision):
    if not title:
        return {"stage": "invalid_empty_title"}
    if title.startswith(("[⭐", "[★")):
        return {"stage": "invalid_already_scored"}
    if "�" in title or "�" in summary:
        return {"stage": "invalid_source_text"}
    protected = any(
        _compile(pattern, "proposal").search(title)
        for pattern in proposal["blacklist_protect"]
    )
    hit = None if protected else _blacklist_hit(title, document)
    if hit is not None:
        return {"stage": "blacklist", **hit}
    local = _local_hit(title, document, proposal["local_reject_protect"])
    if local is not None:
        return {"stage": "local_reject", **local}
    if (
        decision is not None
        and decision["model_attempts"] == 0
        and decision["score_path"] == "fast_pass"
    ):
        return {"stage": "fast_pass_no_model"}
    return {"stage": "model_eligible"}


def _conflicts(stage: str, decision) -> list[str]:
    if decision is None:
        return []
    observed = decision["score_path"] or "unknown"
    model = decision["model_attempts"] > 0
    if stage in {"blacklist", "local_reject"} and model:
        return ["recorded_model_after_replayed_pre_model_exit"]
    if stage == "model_eligible" and observed in {"blacklist", "local_reject"}:
        return ["recorded_pre_model_exit_not_replayed"]
    if stage == "blacklist" and observed == "local_reject":
        return ["recorded_local_reject_for_replayed_blacklist"]
    if stage == "local_reject" and observed == "blacklist":
        return ["recorded_blacklist_for_replayed_local_reject"]
    return []


def _audit_id(sample: dict, title: str) -> str:
    return content_hash({
        "link": sample.get("link", "").strip(),
        "title": title,
        "feed_url": sample.get("feed_url", "").strip(),
    })[:20]


def _rows(document: dict, proposal: dict | None = None) -> list[dict]:
    proposal = load_proposal(proposal)
    decisions = {row["link"]: row for row in document["decisions"]}
    samples, duplicate_count = _dedupe(document["upstream"])
    rows, seen_ids = [], set()
    empty_proposal = load_proposal(None)
    for sample in samples:
        title = plain_text_from_markup(sample["title"])
        summary = plain_text_from_markup(sample.get("summary", ""))
        decision = decisions.get(sample.get("link", "").strip())
        actual = _classify(title, summary, document, empty_proposal, decision)
        proposed = _classify(title, summary, document, proposal, decision)
        audit_id = _audit_id(sample, title)
        if audit_id in seen_ids:
            raise ValueError("duplicate audit identity")
        seen_ids.add(audit_id)
        rows.append({
            "audit_id": audit_id,
            "sample": sample,
            "title": title,
            "summary": summary,
            "stage": actual["stage"],
            "actual": actual,
            "proposed_stage": proposed["stage"],
            "proposed": proposed,
            "decision": decision,
            "selected": decision["selected"] if decision else None,
            "conflicts": _conflicts(actual["stage"], decision),
            "decision_missing": decision is None,
        })
    return rows, duplicate_count


def blind_csv(rows: list[dict]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=BLIND_FIELDS)
    writer.writeheader()
    for row in rows:
        sample = row["sample"]
        writer.writerow({
            "audit_id": row["audit_id"],
            "title": row["title"],
            "summary": row["summary"],
            "link": sample.get("link", ""),
            "feed_url": sample.get("feed_url", ""),
            "published_at": sample.get("published_at", ""),
            "relevance": "",
            "should_be_selected": "",
            "note": "",
        })
    return stream.getvalue().encode("utf-8")


def mapping_payload(rows: list[dict], document: dict) -> dict:
    return {
        "schema": SCHEMA,
        "strategy_version": document["strategy_version"],
        "rows": {
            row["audit_id"]: {
                "sample_id": row["sample"].get("sample_id", ""),
                "pair_id": row["sample"].get("pair_id", ""),
                "stage": row["stage"],
                "actual": row["actual"],
                "proposed_stage": row["proposed_stage"],
                "proposed": row["proposed"],
                "selected": row["selected"],
                "decision": row["decision"],
                "decision_missing": row["decision_missing"],
                "conflicts": row["conflicts"],
            }
            for row in rows
        },
    }


def _loaded(document: dict) -> dict:
    if isinstance(document, dict) and "_blacklist_re" in document and "_local_res" in document:
        return document
    return load_document(document)


def prepare(document: dict, out_dir: Path, proposal: dict | None = None) -> dict:
    document = _loaded(document)
    rows, duplicates = _rows(document, proposal)
    if not rows:
        raise ValueError("no upstream samples remain after deduplication")
    directory = private_directory(Path(out_dir))
    blind, mapping = blind_csv(rows), mapping_payload(rows, document)
    manifest = {
        "schema": SCHEMA,
        "mode": "blind_prepare",
        "strategy_version": document["strategy_version"],
        "pass_threshold": document["pass_threshold"],
        "blacklist_count": len(document["blacklist"]),
        "local_rule_count": len(document["local_reject_rules"]["rules"]),
        "population": document["population"],
        "input_samples": len(document["upstream"]),
        "deduplicated_samples": len(rows),
        "duplicate_samples": duplicates,
        "stage_counts": _stage_counts(rows),
        "blind_csv_sha256": content_hash(blind.decode("utf-8")),
        "mapping_sha256": content_hash(mapping),
        "unlabeled": True,
        "not_recall_proof": True,
        "limitations": REPORT_LIMITATIONS,
    }
    write_private_bytes(directory / "blind.csv", blind)
    write_private_json(directory / "mapping.json", mapping)
    write_private_json(directory / "manifest.json", manifest)
    return {
        **manifest,
        "blind_csv": str(directory / "blind.csv"),
        "mapping": str(directory / "mapping.json"),
    }


def _stage_counts(rows: list[dict]) -> dict:
    counts = Counter(row["stage"] for row in rows)
    return {stage: counts[stage] for stage in STAGE_ORDER if counts[stage]}


def _rate(numerator: int, denominator: int) -> dict:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "estimate": numerator / denominator if denominator else None,
    }


def read_labels(path: Path) -> tuple[dict, dict]:
    text = Path(path).read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    required = {"audit_id", *LABEL_FIELDS}
    if reader.fieldnames is None or not required <= set(reader.fieldnames):
        raise ValueError("label CSV is missing required columns")
    labels, seen, blank = {}, set(), 0
    for row in reader:
        audit_id = str(row.get("audit_id") or "").strip()
        if not audit_id:
            raise ValueError("label row has no audit_id")
        if audit_id in seen:
            raise ValueError("duplicate label audit_id")
        seen.add(audit_id)
        values = {field: str(row.get(field) or "").strip() for field in LABEL_FIELDS}
        if not any(values.values()):
            blank += 1
            continue
        labels[audit_id] = {
            field: _label_value(values[field], field) for field in LABEL_FIELDS
        }
        labels[audit_id]["note"] = str(row.get("note") or "")[:MAX_TEXT_CHARS]
    return labels, {"labeled": len(labels), "blank": blank}


def _label_value(value: str, field: str) -> int:
    if value not in {"0", "1"}:
        raise ValueError(f"{field} must be 0 or 1")
    return int(value)


def _validate_label_ids(labels: dict, rows: list[dict]) -> None:
    known = {row["audit_id"] for row in rows}
    if set(labels) - known:
        raise ValueError("labels reference an unknown audit_id")
    for audit_id, values in labels.items():
        if set(values) - {*LABEL_FIELDS, "note"}:
            raise ValueError("label has an unsupported field")
        for field in LABEL_FIELDS:
            if values.get(field) not in {0, 1}:
                raise ValueError(f"{field} must be 0 or 1")


def _by_stage(rows: list[dict], field: str) -> dict:
    counts = Counter(row[field] for row in rows)
    return {stage: counts[stage] for stage in STAGE_ORDER if counts[stage]}


def _unknown_reasons(rows: list[dict]) -> dict:
    reasons = Counter()
    for row in rows:
        if row["decision_missing"]:
            reasons["decision_missing"] += 1
        elif row["decision"]["selected"] is None:
            reasons["decision_selected_null"] += 1
    return dict(reasons)


def _label_metrics(rows: list[dict], labels: dict) -> dict:
    labeled = [row for row in rows if row["audit_id"] in labels]
    important = [
        row for row in labeled
        if labels[row["audit_id"]]["should_be_selected"] == 1
    ]
    routine = [
        row for row in labeled
        if labels[row["audit_id"]]["should_be_selected"] == 0
    ]
    important_known = [row for row in important if row["selected"] is not None]
    routine_known = [row for row in routine if row["selected"] is not None]
    misses = [row for row in important_known if row["selected"] is False]
    unknown = [row for row in important if row["selected"] is None]
    false_admissions = [row for row in routine_known if row["selected"] is True]
    unselected = [row for row in routine if row["selected"] is None]
    return {
        "labeled": len(labeled),
        "unlabeled": len(rows) - len(labeled),
        "important": len(important),
        "routine": len(routine),
        "selected": sum(row["selected"] is True for row in labeled),
        "important_misses": {
            **_rate(len(misses), len(important_known)),
            "by_stage": _by_stage(misses, "stage"),
            "confirmed_over_all_important": _rate(len(misses), len(important)),
        },
        "important_selection_known": _rate(len(important_known), len(important)),
        "important_selection_unknown": len(unknown),
        "important_selection_unknown_reasons": _unknown_reasons(unknown),
        "routine_false_admissions": {
            **_rate(len(false_admissions), len(routine_known)),
            "by_stage": _by_stage(false_admissions, "stage"),
            "confirmed_over_all_routine": _rate(len(false_admissions), len(routine)),
        },
        "routine_selection_known": _rate(len(routine_known), len(routine)),
        "routine_selection_unknown": len(unselected),
        "routine_selection_unknown_reasons": _unknown_reasons(unselected),
        "stage_counts": _by_stage(labeled, "stage"),
    }


def _proposal_metrics(rows: list[dict], labels: dict) -> dict:
    labeled = [row for row in rows if row["audit_id"] in labels]
    newly = [
        row for row in labeled
        if row["stage"] in PRE_MODEL_STAGES
        and row["proposed_stage"] == "model_eligible"
    ]
    important = [
        row for row in newly
        if labels[row["audit_id"]]["should_be_selected"] == 1
    ]
    routine = [
        row for row in newly
        if labels[row["audit_id"]]["should_be_selected"] == 0
    ]
    still_blocked_routine = [
        row for row in labeled
        if labels[row["audit_id"]]["should_be_selected"] == 0
        and row["proposed_stage"] in PRE_MODEL_STAGES
    ]
    still_blocked_important = [
        row for row in labeled
        if labels[row["audit_id"]]["should_be_selected"] == 1
        and row["proposed_stage"] in PRE_MODEL_STAGES
    ]
    return {
        "newly_eligible": len(newly),
        "newly_eligible_important": len(important),
        "newly_eligible_routine": len(routine),
        "newly_eligible_by_stage": _by_stage(newly, "stage"),
        "routine_still_blocked": len(still_blocked_routine),
        "important_still_blocked": len(still_blocked_important),
        "sample_added_model_calls": len(newly),
    }


def _population_metrics(rows: list[dict], labels: dict, population: dict | None) -> dict | None:
    if not population:
        return None
    labeled = [row for row in rows if row["audit_id"] in labels]
    stages = sorted({row["stage"] for row in labeled})
    missing = [stage for stage in stages if stage not in population]
    if missing:
        return {
            "available": False,
            "missing_population_stages": missing,
            "reason": "population counts must cover every sampled stage",
        }
    added = {
        stage: sum(
            row["stage"] in PRE_MODEL_STAGES
            and row["proposed_stage"] == "model_eligible"
            for row in labeled
            if row["stage"] == stage
        )
        for stage in stages
    }
    sampled = Counter(row["stage"] for row in labeled)
    estimates = {
        stage: (
            added[stage] / sampled[stage] * population[stage]
            if sampled[stage] else 0.0
        )
        for stage in stages
    }
    return {
        "available": True,
        "added_model_calls": round(sum(estimates.values())),
        "by_stage": {
            stage: {
                "sampled": sampled[stage],
                "population": population[stage],
                "newly_eligible": added[stage],
                "estimate": estimates[stage],
            }
            for stage in stages
        },
        "assumption": "Uniform within each replayed stage; not a confidence interval.",
    }


def _pairs(rows: list[dict], labels: dict) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        pair_id = row["sample"].get("pair_id", "").strip()
        if pair_id:
            groups[pair_id].append(row)
    result = []
    for pair_id, group in sorted(groups.items()):
        result.append({
            "pair_id": pair_id,
            "rows": [
                {
                    "audit_id": row["audit_id"],
                    "title": row["title"],
                    "labels": labels.get(row["audit_id"], {}),
                    "stage": row["stage"],
                    "proposed_stage": row["proposed_stage"],
                    "selected": row["selected"],
                }
                for row in group
            ],
        })
    return result


def report(document: dict, labels: dict, proposal: dict | None = None) -> dict:
    document = _loaded(document)
    rows, duplicates = _rows(document, proposal)
    _validate_label_ids(labels, rows)
    metrics = _label_metrics(rows, labels)
    conflicts = [row for row in rows if row["conflicts"]]
    return {
        "schema": SCHEMA,
        "mode": "labeled_report",
        "strategy_version": document["strategy_version"],
        "sample": {
            "input": len(document["upstream"]),
            "deduplicated": len(rows),
            "duplicates": duplicates,
            "decision_missing": sum(row["decision_missing"] for row in rows),
            "stage_counts": _stage_counts(rows),
        },
        "metrics": metrics,
        "proposal": _proposal_metrics(rows, labels),
        "population": _population_metrics(rows, labels, document["population"]),
        "consistency": {
            "conflicts": len(conflicts),
            "by_kind": dict(Counter(
                kind for row in conflicts for kind in row["conflicts"]
            )),
            "audit_ids": [row["audit_id"] for row in conflicts[:50]],
        },
        "pairs": _pairs(rows, labels),
        "not_recall_proof": True,
        "limitations": REPORT_LIMITATIONS,
    }


def _read_json(path: Path):
    raw = Path(path).read_bytes()
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("input exceeds the offline audit bound")
    return json.loads(raw)


def _write_report(path: Path, payload: dict) -> None:
    directory = private_directory(Path(path).parent)
    write_private_json(directory / Path(path).name, payload)


def _prepare_cli(args) -> int:
    document = load_document(_read_json(args.input))
    proposal = load_proposal(_read_json(args.proposal)) if args.proposal else None
    summary = prepare(document, args.out_dir, proposal)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _report_cli(args) -> int:
    document = load_document(_read_json(args.input))
    labels, counts = read_labels(args.labels)
    proposal = load_proposal(_read_json(args.proposal)) if args.proposal else None
    payload = report(document, labels, proposal)
    payload["label_rows"] = counts
    if args.out:
        _write_report(args.out, payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--input", type=Path, required=True)
    prepare_parser.add_argument("--out-dir", type=Path, required=True)
    prepare_parser.add_argument("--proposal", type=Path)
    prepare_parser.set_defaults(handler=_prepare_cli)
    report_parser = commands.add_parser("report")
    report_parser.add_argument("--input", type=Path, required=True)
    report_parser.add_argument("--labels", type=Path, required=True)
    report_parser.add_argument("--proposal", type=Path)
    report_parser.add_argument("--out", type=Path)
    report_parser.set_defaults(handler=_report_cli)
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (ValueError, KeyError, TypeError, json.JSONDecodeError, OSError, re.error):
        # Never echo input text; it may contain private source material.
        print(json.dumps({
            "error": "pre-model recall audit refused: invalid or unavailable input",
        }), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
