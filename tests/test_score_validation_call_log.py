"""Link one score validation row to one physical llm_call_logs row.

Same-round fallback and format retry share request_id. These tests use local
completion stubs only. Nothing is sent to a scoring service.
"""

import json
from types import SimpleNamespace

from core.scorer import LLMBackend, Scorer
from db import database
from db.score_quality import init_score_quality_storage, record_score_validation


TITLE = "中报窗口期机构密集调研，创新药步入业绩与国际化兑现期"
SUMMARY = "机构关注创新药中报业绩与国际化兑现。"
VALID = json.dumps(
    {"score": 8.5, "tag": "创新药", "logic": "业绩与国际化进入兑现期", "sentiment": "看多"},
    ensure_ascii=False,
)
UNGROUNDED = json.dumps(
    {"score": 8.5, "tag": "AI算力", "logic": "算力需求扩张利好产业链", "sentiment": "看多"},
    ensure_ascii=False,
)


def _backend(name, responses):
    state = {"n": 0}

    def create(**kwargs):
        index = min(state["n"], len(responses) - 1)
        state["n"] += 1
        item = responses[index]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(kwargs)
            if isinstance(item, Exception):
                raise item
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=item),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
            model=f"{name}-model",
        )

    backend = LLMBackend(
        name=name,
        api_key="",
        base_url=f"https://{name}.invalid/v1",
        model=f"{name}-model",
        rate_limit=0,
        max_wait_seconds=0,
    )
    backend.api_key = "test-only"
    backend.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    backend.calls = state
    return backend


def _scorer(backends):
    scorer = object.__new__(Scorer)
    scorer.backends = backends
    scorer.last_backend_name = ""
    scorer._structured_output_modes = {}
    return scorer


def _rows():
    with database.get_connection() as conn:
        calls = [
            dict(row)
            for row in conn.execute("SELECT * FROM llm_call_logs ORDER BY id")
        ]
        validation = [
            dict(row)
            for row in conn.execute("SELECT * FROM score_validation_logs ORDER BY id")
        ]
    return calls, validation


def test_format_retry_and_fallback_keep_separate_call_log_ids():
    def primary(kwargs):
        response_format = kwargs.get("response_format") or {}
        if response_format.get("type") == "json_schema":
            raise RuntimeError("response_format json_schema is not supported")
        return UNGROUNDED

    database.init_db()
    first = _backend("primary", [primary])
    second = _backend("fallback", [VALID])
    scorer = _scorer([first, second])
    result = scorer.score_stage1_with_identity(
        TITLE,
        SUMMARY,
        "跨行业 A 股产业提示词",
        {
            "scoring_strategy_version": "call-log-link",
            "llm_semantic_repair": {"enabled": True},
            "llm_score_cache": {"enabled": False},
            "llm_routing": {"stage1": ["primary", "fallback"]},
            "local_scoring": {"enabled": True, "default_score": 4.0},
        },
    )

    calls, validation = _rows()
    assert result.model_name == "fallback-model"
    assert result.values == (8.5, "创新药", "业绩与国际化进入兑现期", "📈")
    assert result.semantic_resolution == result.neutral_reason == ""
    assert first.fail_count == second.fail_count == 0
    assert first.calls["n"] == 2 and second.calls["n"] == 1
    assert [row["attempt_kind"] for row in calls] == ["initial", "initial", "fallback"]
    assert [row["format_retry"] for row in calls] == [0, 1, 0]
    assert [row["success"] for row in calls] == [0, 1, 1]
    assert len({row["request_id"] for row in calls}) == 1
    assert [row["accepted"] for row in validation] == [0, 1]
    assert [row["attempt"] for row in validation] == ["initial", "initial"]
    assert validation[0]["reason"] == "ungrounded_score_theme"
    assert [row["call_log_id"] for row in validation] == [calls[1]["id"], calls[2]["id"]]
    assert calls[0]["id"] not in {row["call_log_id"] for row in validation}


def test_unknown_call_log_id_stays_null_and_old_rows_remain():
    database.init_db()
    with database.get_connection() as conn:
        conn.execute("DROP TABLE score_validation_logs")
        conn.execute(
            """CREATE TABLE score_validation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp INTEGER NOT NULL,
                strategy_version TEXT NOT NULL,
                backend_name TEXT NOT NULL,
                model_name TEXT NOT NULL,
                stage TEXT NOT NULL CHECK(stage IN ('score','stage1','stage2')),
                attempt TEXT NOT NULL CHECK(attempt IN ('initial','repair')),
                contract_valid INTEGER NOT NULL CHECK(contract_valid IN (0,1)),
                source_grounded INTEGER CHECK(source_grounded IN (0,1)),
                accepted INTEGER NOT NULL CHECK(accepted IN (0,1)),
                reason TEXT NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO score_validation_logs (timestamp,strategy_version,backend_name,"
            "model_name,stage,attempt,contract_valid,source_grounded,accepted,reason) "
            "VALUES (1,'legacy','backend','model','stage1','repair',1,1,1,'')"
        )
        init_score_quality_storage(conn.cursor())
        conn.commit()
        legacy = conn.execute(
            "SELECT accepted, attempt, call_log_id FROM score_validation_logs"
        ).fetchone()
    assert tuple(legacy) == (1, "repair", None)

    record_score_validation(
        strategy_version="legacy", backend_name="backend", model_name="model",
        stage="stage1", attempt="initial", contract_valid=True,
        source_grounded=False, accepted=False, reason="ungrounded_score_theme",
        call_log_id=True,
    )
    record_score_validation(
        strategy_version="legacy", backend_name="backend", model_name="model",
        stage="stage1", attempt="initial", contract_valid=True,
        source_grounded=True, accepted=True, reason="",
        call_log_id=9,
    )
    _, validation = _rows()
    assert [(row["accepted"], row["call_log_id"]) for row in validation] == [
        (1, None),
        (0, None),
        (1, 9),
    ]
