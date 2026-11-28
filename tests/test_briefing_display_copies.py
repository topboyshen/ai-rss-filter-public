from core.briefing_assembly import assemble_briefing_candidates
from routes.dashboard_routes import _prepare_briefing_candidates


POLICY = {"briefing_assembly": {"enabled": True, "max_share_ratio": 1, "max_articles_per_theme": 10}}
TITLE = "甲公司公告新项目首期投资额为12.5亿元，董事会已批准该项投资计划"


def article(key, title, **fields):
    return {"link": f"https://example.com/{key}", "raw_title": title, "title": title,
            "created_at": 1795849200, "score": 8, "tag": "公司公告", **fields}


def test_assembly_collapses_wire_copies_before_quota_and_keeps_the_best_owner():
    high = article("best", "财联社11月28日电，" + TITLE, score=9)
    copy = article("copy", "格隆汇11月28日电，" + TITLE)
    change = article("change", "格隆汇11月28日电，" + TITLE.replace("12.5", "125"))
    ranked, audit = assemble_briefing_candidates([copy, change, high], POLICY, limit=2)
    assert ranked == [high, change]
    assert audit["display_copy_count"] == 1
    assert "duplicate_count" not in high


def test_legacy_briefing_keeps_different_wire_dates_and_long_title_updates():
    rows = [article("1", "财联社11月27日电，" + TITLE),
            article("2", "财联社11月28日电，" + TITLE),
            article("3", "财联社11月28日电，" + TITLE + "，须经股东大会批准")]
    items, audit = _prepare_briefing_candidates(rows, cfg=POLICY, limit=3)
    assert {item["link"] for item in items} == {item["link"] for item in rows}
    assert audit["display_copy_count"] == 0


def test_collapse_requires_a_full_title_shared_day_and_consistent_source_facts():
    rows = [article("1", TITLE, raw_content="现已生效"),
            article("2", TITLE, raw_content="尚未生效"),
            article("3", TITLE, raw_content="现已生效", created_at=1795762800),
            article("4", TITLE + "…"), article("5", TITLE + "…"),
            article("6", TITLE, created_at=0), article("7", TITLE, created_at=0)]
    items, audit = assemble_briefing_candidates(rows, POLICY, limit=7)
    assert len(items) == 7
    assert audit["display_copy_count"] == 0


def test_dashboard_summary_folds_matching_wire_copies_before_limit(monkeypatch):
    from routes import dashboard_routes as dashboard

    def row(link, title, summary="该公司披露新项目进展和董事会审批事项的详细情况"):
        return (link, title, title, 8, "公司", "logic", summary, 1795849200)

    first = row("one", "财联社11月28日电，" + TITLE)
    copy = row("two", "格隆汇11月28日电，" + TITLE)
    changed = row("three", "格隆汇11月28日电，" + TITLE.replace("12.5", "125"))
    monkeypatch.setattr(dashboard.DB, "get_high_score_articles_with_summary", lambda **kw: [first, copy, changed])
    assert dashboard._get_dashboard_summary_articles(limit=2) == [first, changed]
