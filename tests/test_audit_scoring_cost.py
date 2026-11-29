import time
from collections import Counter

from db import database
from scripts.audit_scoring_cost import audit, _summarize


def test_only_unique_prior_validations_are_inferred_and_physical_counts_close():
    calls, validations = [], []
    for index, (reason, error) in enumerate([
        ("ungrounded_score_facts", ""), ("invalid_score_contract:invalid_json", ""),
        ("invalid_score_contract:wrong_keys", ""), ("", "APITimeoutError"),
        ("", "RuntimeError"), ("", "finish_length"), ("", ""),
    ]):
        initial = dict(timestamp=index * 2, backend_name="first", model_name="x", purpose="stage1",
                       strategy_version="v1", request_id=str(index), attempt_kind="initial",
                       format_retry=0, error_type=error, success=int(not error or error == "finish_length"),
                       article_key="article_" + str(index))
        second = dict(initial, backend_name="backup", model_name="y", attempt_kind="fallback",
                      timestamp=index * 2 + 1, error_type="", success=1)
        calls.extend((initial, second))
        validations.append(dict(initial, reason=reason))
    validations.append(dict(validations[-1], reason="invalid_score_contract:wrong_keys"))
    calls.append(dict(calls[-1], format_retry=1))
    attempts, fallback, articles = _summarize(calls, validations)
    assert sum(r["count"] for r in attempts) == 15
    total = Counter()
    for r in fallback:
        total[r["cause"]] += r["count"]
    assert total == {"grounding": 1, "format": 2, "contract": 1, "transport": 1,
                     "incomplete": 1, "unattributed": 2}
    assert len(articles) == 7


def test_audit_reads_existing_database_without_fabricating_missing_samples(isolate_ai_filter_db):
    database.init_db()
    database.log_llm_call("stage1", "x", "y", total_tokens=7, request_id="one", attempt_kind="initial")
    report = audit(isolate_ai_filter_db, int(time.time()))
    assert report["physical_calls"] == 1 and report["recorded_tokens"] == 7
    assert report["sample"]["actual"] == 0 and report["sample"]["blind"] == []


def test_legacy_nullable_telemetry_remains_visible_in_cost_audit(isolate_ai_filter_db):
    database.init_db()
    end = int(time.time())
    database.log_llm_call("stage1", "primary", "model", total_tokens=7, estimated_cost=0.5)
    with database.get_connection() as conn:
        conn.execute("INSERT INTO llm_call_logs(timestamp,purpose,backend_name,total_tokens,estimated_cost) "
                     "VALUES(?,NULL,NULL,NULL,NULL)", (end,))
        conn.commit()
    report = audit(isolate_ai_filter_db, end + 1)
    assert report["physical_calls"] == 2
    assert report["recorded_tokens"] == 7 and report["missing_token_totals"] == 1
    assert report["estimated_cost"] == 0.5 and report["missing_cost_estimates"] == 1
    assert any(row["purpose"] == row["backend"] == "unknown" for row in report["attempts"])


def test_sampling_preserves_blind_labels_caps_quota_and_separates_stage2():
    import sqlite3
    from scripts.audit_scoring_cost import _sample

    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
          CREATE TABLE backtest_signals(signal_key,link,score,selected,score_path,aggregation_threshold,
            strategy_version,scored_at,signal_stage,is_similarity_copy);
          CREATE TABLE news_cache(link,strategy_version,raw_title,stage1_score,stage2_score,
            review_reason,source_tier);
          CREATE TABLE event_evidence(source_uri,observed_at,evidence_id,excerpt);
        """)
        keys = set()
        for index in range(60):
            key = str(index)
            keys.add(key)
            path = "llm_safe_neutral_grounding" if index % 3 == 0 else "llm"
            conn.execute("INSERT INTO backtest_signals VALUES (?,?,?,?,?,6,'v',100,'base',0)",
                         (key, key, 4, int(index % 3 == 1), path))
            conn.execute("INSERT INTO news_cache VALUES (?,'v',?,9,4,?,'primary')",
                         (key, "news https://private.invalid/token", "high_value_source" if not index else ""))
        output = _sample(conn, (0, 100), keys)
        assert output == _sample(conn, (0, 100), keys)
    assert output["inventory"] == {"safe_neutral": 20, "selected": 20, "rejected": 20}
    assert output["actual"] == 50
    assert len({row["id"] for row in output["blind"]}) == 50
    assert all(row["title"] == "news [redacted]" and row["human_score"] is None
               and "stratum" not in row and "stage2" not in row for row in output["blind"])
    assert output["high_value_stage2"]["crossed_aggregation_threshold"] == 1
    assert output["high_value_inputs"][0]["id"] == output["high_value_scores"][0]["id"]


def test_summary_fallback_counts_costs_without_admitting_a_score_review_sample():
    template = dict(timestamp=10, backend_name="backup", model_name="m", strategy_version="v1",
                    attempt_kind="fallback", format_retry=0, success=1, error_type="")
    calls = [dict(template, request_id=purpose, purpose=purpose, article_key=purpose)
             for purpose in ("summary", "stage1", "stage2", "score")]
    counts, reasons, articles = _summarize(calls, [])
    assert sum(row["count"] for row in counts) == sum(row["count"] for row in reasons) == 4
    assert articles == {"stage1", "stage2", "score"}
