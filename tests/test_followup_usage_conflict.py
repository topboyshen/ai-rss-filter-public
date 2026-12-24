"""Synthetic provider usage conflict and budget settlement regression."""
from types import SimpleNamespace
import pytest
from db import database
from tests.test_llm_daily_budget import dispatch  # noqa: F401,F811
from core.scorer import RateLimitTimeoutException

@pytest.mark.parametrize("total",[0,None,300,42])
def test_component_counts(dispatch,total):  # noqa: F811
    call,hits,_,resp=dispatch
    cfg={"cost_control":{"daily_token_limit":320,"daily_call_limit":10}}
    resp.usage=SimpleNamespace(prompt_tokens=100,completion_tokens=200,total_tokens=total)
    call(cfg)
    with database.get_connection() as conn:
        row=tuple(conn.execute("SELECT prompt_tokens,completion_tokens,total_tokens,usage_status FROM llm_call_logs").fetchone())
        charge=conn.execute("SELECT tokens FROM llm_daily_budget").fetchone()[0]
    try:
        call(cfg)
    except RateLimitTimeoutException:
        pass
    print("usage",total,"first log",row,"first budget",charge,"calls",len(hits))
    assert charge>=300 and len(hits)==1


@pytest.mark.parametrize(("prompt_tokens", "completion_tokens", "total"), [
    (300, None, 0),
    (None, 300, 42),
    (300, None, None),
])
def test_single_known_component_is_a_lower_bound(dispatch, prompt_tokens, completion_tokens, total):  # noqa: F811
    call, hits, _, resp = dispatch
    cfg = {"cost_control": {"daily_token_limit": 320, "daily_call_limit": 10}}
    resp.usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total,
    )
    call(cfg)
    with database.get_connection() as conn:
        row = tuple(conn.execute(
            "SELECT prompt_tokens,completion_tokens,reported_total_tokens,"
            "total_tokens,usage_status FROM llm_call_logs"
        ).fetchone())
        charge = conn.execute("SELECT tokens FROM llm_daily_budget").fetchone()[0]
    try:
        call(cfg)
    except RateLimitTimeoutException:
        pass
    assert row[2] == total and row[3] >= 300 and charge >= 300
    assert row[4] == "partial" and len(hits) == 1
