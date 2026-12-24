"""Offline pre-model recall audit is evidence, not a policy change."""

import csv
import io
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from ops import audit_pre_model_recall as audit


BLACKLIST = ["股东减持", "减持"]
LOCAL = {
    "enabled": True,
    "protect_keywords": ["订单", "资本开支", "AI", "半导体"],
    "rules": [{
        "pattern": "股东减持|减持计划|减持股份|被动减持",
        "score": 2,
        "tag": "减持噪音",
        "logic": "个股减持公告",
    }],
}


def snapshot(**changes):
    value = {
        "schema": 1,
        "strategy_version": "manual:test",
        "pass_threshold": 5.0,
        "blacklist": BLACKLIST,
        "local_reject_rules": LOCAL,
        "upstream": [
            {
                "sample_id": "regulatory",
                "title": "证监会发布上市公司股东减持管理办法",
                "link": "https://example.com/regulatory",
                "feed_url": "https://feed.example/a",
                "published_at": 1700000000,
                "pair_id": "reduction-pair",
            },
            {
                "sample_id": "routine",
                "title": "某公司股东减持计划实施完毕",
                "link": "https://example.com/routine",
                "feed_url": "https://feed.example/a",
                "published_at": 1700000100,
                "pair_id": "reduction-pair",
            },
            {
                "sample_id": "model",
                "title": "央行宣布降准0.5个百分点",
                "link": "https://example.com/model",
                "feed_url": "https://feed.example/b",
                "published_at": 1700000200,
            },
        ],
        "decisions": [
            {
                "link": "https://example.com/regulatory",
                "selected": False,
                "score_path": "blacklist",
                "score": None,
                "model_attempts": 0,
            },
            {
                "link": "https://example.com/routine",
                "selected": False,
                "score_path": "blacklist",
                "score": None,
                "model_attempts": 0,
            },
            {
                "link": "https://example.com/model",
                "selected": True,
                "score_path": "llm",
                "score": 8.0,
                "model_attempts": 1,
            },
        ],
        "population": {"blacklist": 100, "local_reject": 50, "model_eligible": 200},
    }
    value.update(changes)
    return value


def audit_ids(document):
    rows, _ = audit._rows(audit.load_document(document))
    return {row["sample"]["sample_id"]: row["audit_id"] for row in rows}


def labels(document=None):
    document = document or snapshot()
    ids = audit_ids(document)
    return {
        ids["regulatory"]: {"relevance": 1, "should_be_selected": 1},
        ids["routine"]: {"relevance": 0, "should_be_selected": 0},
        ids["model"]: {"relevance": 1, "should_be_selected": 1},
    }


def test_replay_classifies_blacklist_local_and_model_paths():
    document = audit.load_document(snapshot())
    rows, duplicates = audit._rows(document)
    assert duplicates == 0
    by_id = {row["sample"]["sample_id"]: row for row in rows}

    regulatory = by_id["regulatory"]
    assert regulatory["stage"] == "blacklist"
    assert regulatory["actual"]["matched_text"] == "股东减持"
    assert "减持" in regulatory["actual"]["rules"]
    assert regulatory["selected"] is False

    routine = by_id["routine"]
    assert routine["stage"] == "blacklist"
    assert routine["selected"] is False

    model = by_id["model"]
    assert model["stage"] == "model_eligible"
    assert model["selected"] is True
    assert model["conflicts"] == []
    assert all(row["conflicts"] == [] for row in rows)


def test_local_reject_replay_matches_processor_rule_order():
    document = snapshot(blacklist=[])
    rows, _ = audit._rows(audit.load_document(document))
    by_id = {row["sample"]["sample_id"]: row for row in rows}
    assert by_id["regulatory"]["stage"] == "local_reject"
    assert by_id["regulatory"]["actual"]["rule_score"] == 2
    assert by_id["routine"]["stage"] == "local_reject"

    protected = audit.load_document(snapshot(
        blacklist=[],
        local_reject_rules={**LOCAL, "protect_keywords": ["减持管理办法"]},
    ))
    rows, _ = audit._rows(protected)
    by_id = {row["sample"]["sample_id"]: row for row in rows}
    assert by_id["regulatory"]["stage"] == "model_eligible"
    assert by_id["routine"]["stage"] == "local_reject"


def test_duplicate_links_and_duplicate_title_feed_pairs_are_removed():
    value = snapshot()
    value["upstream"].append({
        "sample_id": "duplicate-link",
        "title": "另一条标题",
        "link": "https://example.com/regulatory",
        "feed_url": "https://feed.example/a",
        "published_at": 1700000300,
    })
    value["upstream"].append({
        "sample_id": "no-link-one",
        "title": "无链接样本",
        "link": "",
        "feed_url": "https://feed.example/b",
        "published_at": 1700000400,
    })
    value["upstream"].append({
        "sample_id": "no-link-duplicate",
        "title": "无链接样本",
        "link": "",
        "feed_url": "https://feed.example/b",
        "published_at": 1700000500,
    })
    rows, duplicates = audit._rows(audit.load_document(value))
    assert len(rows) == 4
    assert duplicates == 2


def test_blind_packet_hides_stage_pair_and_selection(tmp_path):
    document = snapshot()
    out_dir = tmp_path / "packet"
    summary = audit.prepare(document, out_dir)

    assert summary["deduplicated_samples"] == 3
    assert summary["stage_counts"] == {"blacklist": 2, "model_eligible": 1}
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700

    text = (out_dir / "blind.csv").read_text(encoding="utf-8")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == 3
    assert set(rows[0]) == set(audit.BLIND_FIELDS)
    assert all(row["relevance"] == row["should_be_selected"] == row["note"] == "" for row in rows)
    assert "blacklist" not in text and "model_eligible" not in text
    assert "reduction-pair" not in text
    assert stat.S_IMODE((out_dir / "blind.csv").stat().st_mode) == 0o600

    mapping = json.loads((out_dir / "mapping.json").read_text(encoding="utf-8"))
    ids = audit_ids(document)
    assert mapping["rows"][ids["regulatory"]]["stage"] == "blacklist"
    assert mapping["rows"][ids["regulatory"]]["pair_id"] == "reduction-pair"
    assert mapping["rows"][ids["model"]]["stage"] == "model_eligible"

    with pytest.raises(OSError):
        audit.prepare(document, out_dir)


def test_packet_manifest_is_bound_to_the_blind_and_private_files(tmp_path):
    summary = audit.prepare(snapshot(), tmp_path / "packet")
    manifest = json.loads((tmp_path / "packet" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["blind_csv_sha256"] == summary["blind_csv_sha256"]
    assert manifest["mapping_sha256"] == summary["mapping_sha256"]
    assert manifest["mode"] == "blind_prepare"
    assert manifest["not_recall_proof"] is True
    assert manifest["limitations"] == audit.REPORT_LIMITATIONS


def test_report_counts_important_misses_and_routine_admissions():
    result = audit.report(audit.load_document(snapshot()), labels())

    metrics = result["metrics"]
    assert metrics["labeled"] == 3
    assert metrics["important"] == 2 and metrics["routine"] == 1
    assert metrics["selected"] == 1
    assert metrics["important_misses"]["numerator"] == 1
    assert metrics["important_misses"]["denominator"] == 2
    assert metrics["important_misses"]["by_stage"] == {"blacklist": 1}
    assert metrics["important_misses"]["confirmed_over_all_important"]["estimate"] == 0.5
    assert metrics["important_selection_known"]["estimate"] == 1.0
    assert metrics["important_selection_unknown"] == 0
    assert metrics["important_selection_unknown_reasons"] == {}
    assert metrics["routine_false_admissions"]["numerator"] == 0
    assert metrics["routine_false_admissions"]["denominator"] == 1
    assert metrics["routine_selection_known"]["estimate"] == 1.0
    assert metrics["routine_selection_unknown"] == 0
    assert metrics["stage_counts"] == {"blacklist": 2, "model_eligible": 1}
    assert result["consistency"]["conflicts"] == 0
    assert result["not_recall_proof"] is True


def test_unknown_selection_is_excluded_from_the_miss_denominator():
    value = snapshot()
    value["decisions"] = [
        row for row in value["decisions"]
        if row["link"] != "https://example.com/regulatory"
    ]
    result = audit.report(audit.load_document(value), labels(value))

    metrics = result["metrics"]
    assert metrics["important"] == 2
    assert metrics["important_misses"]["numerator"] == 0
    assert metrics["important_misses"]["denominator"] == 1
    assert metrics["important_misses"]["estimate"] == 0.0
    assert metrics["important_misses"]["confirmed_over_all_important"]["estimate"] == 0.0
    assert metrics["important_selection_known"] == {
        "numerator": 1, "denominator": 2, "estimate": 0.5,
    }
    assert metrics["important_selection_unknown"] == 1
    assert metrics["important_selection_unknown_reasons"] == {"decision_missing": 1}


def test_all_unknown_selection_keeps_the_miss_rate_undefined():
    value = snapshot(decisions=[])
    result = audit.report(audit.load_document(value), labels(value))

    metrics = result["metrics"]
    assert metrics["important"] == 2
    assert metrics["important_misses"]["denominator"] == 0
    assert metrics["important_misses"]["estimate"] is None
    assert metrics["important_misses"]["confirmed_over_all_important"]["estimate"] == 0.0
    assert metrics["important_selection_known"]["estimate"] == 0.0
    assert metrics["important_selection_unknown"] == 2
    assert metrics["important_selection_unknown_reasons"] == {"decision_missing": 2}
    assert metrics["routine"] == 1
    assert metrics["routine_selection_unknown"] == 1
    assert metrics["routine_selection_unknown_reasons"] == {"decision_missing": 1}


def test_null_selection_is_unknown_and_not_counted_as_a_miss():
    value = snapshot()
    value["decisions"] = [dict(row) for row in value["decisions"]]
    value["decisions"][0]["selected"] = None
    result = audit.report(audit.load_document(value), labels(value))

    metrics = result["metrics"]
    assert metrics["important_misses"]["numerator"] == 0
    assert metrics["important_misses"]["denominator"] == 1
    assert metrics["important_misses"]["estimate"] == 0.0
    assert metrics["important_selection_unknown_reasons"] == {
        "decision_selected_null": 1,
    }


def test_paired_acceptance_separates_a_regulatory_rule_from_a_routine_notice():
    proposal = {
        "blacklist_protect": ["减持管理办法"],
        "local_reject_protect": ["减持管理办法"],
    }
    result = audit.report(audit.load_document(snapshot()), labels(), proposal)

    proposal_result = result["proposal"]
    assert proposal_result["newly_eligible"] == 1
    assert proposal_result["newly_eligible_important"] == 1
    assert proposal_result["newly_eligible_routine"] == 0
    assert proposal_result["newly_eligible_by_stage"] == {"blacklist": 1}
    assert proposal_result["routine_still_blocked"] == 1
    assert proposal_result["important_still_blocked"] == 0
    assert proposal_result["sample_added_model_calls"] == 1

    pair = result["pairs"][0]
    assert pair["pair_id"] == "reduction-pair"
    by_title = {row["title"]: row for row in pair["rows"]}
    regulatory = by_title["证监会发布上市公司股东减持管理办法"]
    routine = by_title["某公司股东减持计划实施完毕"]
    assert regulatory["stage"] == "blacklist"
    assert regulatory["proposed_stage"] == "model_eligible"
    assert regulatory["labels"]["should_be_selected"] == 1
    assert routine["stage"] == "blacklist"
    assert routine["proposed_stage"] == "blacklist"
    assert routine["labels"]["should_be_selected"] == 0


def test_population_estimate_uses_each_sampled_stage():
    proposal = {
        "blacklist_protect": ["减持管理办法"],
        "local_reject_protect": ["减持管理办法"],
    }
    result = audit.report(audit.load_document(snapshot()), labels(), proposal)
    population = result["population"]
    assert population["available"] is True
    assert population["by_stage"]["blacklist"] == {
        "sampled": 2,
        "population": 100,
        "newly_eligible": 1,
        "estimate": 50.0,
    }
    assert population["added_model_calls"] == 50


def test_population_estimate_refuses_a_missing_stage():
    value = snapshot(population={"blacklist": 100})
    result = audit.report(audit.load_document(value), labels())
    assert result["population"]["available"] is False
    assert "model_eligible" in result["population"]["missing_population_stages"]


def test_replay_conflicts_with_recorded_decisions_are_visible():
    value = snapshot()
    value["decisions"][0]["model_attempts"] = 1
    value["decisions"][0]["score_path"] = "llm"
    result = audit.report(audit.load_document(value), labels(value))
    assert result["consistency"]["conflicts"] == 1
    assert result["consistency"]["by_kind"] == {
        "recorded_model_after_replayed_pre_model_exit": 1,
    }


def test_labels_csv_rejects_invalid_values_and_unknown_ids(tmp_path):
    ids = audit_ids(snapshot())
    path = tmp_path / "labels.csv"
    path.write_text(
        "audit_id,relevance,should_be_selected,note\n"
        f"{ids['regulatory']},1,1,important\n"
        f"{ids['routine']},0,0,\n"
        f"{ids['model']},1,2,\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        audit.read_labels(path)

    path.write_text(
        "audit_id,relevance,should_be_selected,note\n"
        "unknown,1,1,\n",
        encoding="utf-8",
    )
    parsed, counts = audit.read_labels(path)
    assert counts == {"labeled": 1, "blank": 0}
    with pytest.raises(ValueError):
        audit.report(audit.load_document(snapshot()), parsed)


def test_blank_label_rows_stay_unlabeled(tmp_path):
    ids = audit_ids(snapshot())
    path = tmp_path / "labels.csv"
    path.write_text(
        "audit_id,relevance,should_be_selected,note\n"
        f"{ids['regulatory']},1,1,\n"
        f"{ids['routine']},,\n"
        f"{ids['model']},1,1,\n",
        encoding="utf-8",
    )
    parsed, counts = audit.read_labels(path)
    assert set(parsed) == {ids["regulatory"], ids["model"]}
    assert counts == {"labeled": 2, "blank": 1}
    result = audit.report(audit.load_document(snapshot()), parsed)
    assert result["metrics"]["unlabeled"] == 1


@pytest.mark.parametrize("mutate", [
    lambda value: value.update(schema=True),
    lambda value: value.update(upstream=[{"title": 1}]),
    lambda value: value.update(upstream=[]),
    lambda value: value["upstream"][0].update(api_key="not-for-report"),
    lambda value: value.update(blacklist=["secret-sentinel["]),
    lambda value: value.update(decisions=[{}, {}]),
    lambda value: value["decisions"][0].update(model_attempts=-1),
    lambda value: value.update(population={"not-a-stage": 1}),
    lambda value: value.update(unknown_field=1),
])
def test_invalid_or_unbounded_snapshots_are_refused_without_echo(mutate):
    value = snapshot()
    mutate(value)
    with pytest.raises((ValueError, KeyError, TypeError)):
        audit.load_document(value)


def test_cli_refuses_invalid_input_without_echoing_it(tmp_path, capsys):
    path = tmp_path / "sample.json"
    path.write_text('{"api_key":"secret-sentinel"}', encoding="utf-8")
    result = audit.main(["prepare", "--input", str(path), "--out-dir", str(tmp_path / "packet")])
    assert result == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "secret-sentinel" not in captured.err


def test_cli_prepare_and_report_end_to_end(tmp_path, capsys):
    document = snapshot()
    input_path = tmp_path / "snapshot.json"
    input_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    out_dir = tmp_path / "packet"
    assert audit.main(["prepare", "--input", str(input_path), "--out-dir", str(out_dir)]) == 0
    assert (out_dir / "blind.csv").is_file()
    capsys.readouterr()

    ids = audit_ids(document)
    labels_path = tmp_path / "labels.csv"
    labels_path.write_text(
        "audit_id,relevance,should_be_selected,note\n"
        f"{ids['regulatory']},1,1,\n"
        f"{ids['routine']},0,0,\n"
        f"{ids['model']},1,1,\n",
        encoding="utf-8",
    )
    proposal_path = tmp_path / "proposal.json"
    proposal_path.write_text(json.dumps({
        "blacklist_protect": ["减持管理办法"],
        "local_reject_protect": ["减持管理办法"],
    }), encoding="utf-8")
    assert audit.main([
        "report", "--input", str(input_path), "--labels", str(labels_path),
        "--proposal", str(proposal_path),
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["metrics"]["important_misses"]["numerator"] == 1
    assert payload["proposal"]["newly_eligible"] == 1


def test_fresh_import_does_not_load_config_database_scorer_or_app():
    result = subprocess.run(
        [sys.executable, "-c", "import sys; from ops import audit_pre_model_recall; "
         "assert not {'db.database', 'core.config', 'core.scorer', 'app'} & set(sys.modules)"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
        timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_local_reject_proposal_uses_regex_semantics():
    value = snapshot(blacklist=[])
    proposal = {
        "blacklist_protect": [],
        "local_reject_protect": ["减持(?:管理办法|新规)"],
    }
    result = audit.report(audit.load_document(value), labels(value), proposal)
    assert result["proposal"]["newly_eligible"] == 1
    assert result["proposal"]["newly_eligible_important"] == 1
    assert result["proposal"]["newly_eligible_routine"] == 0
    pair = result["pairs"][0]
    by_title = {row["title"]: row for row in pair["rows"]}
    assert by_title["证监会发布上市公司股东减持管理办法"]["proposed_stage"] == "model_eligible"
    assert by_title["某公司股东减持计划实施完毕"]["proposed_stage"] == "local_reject"
