"""Name boundaries are local to an occurrence, including an attached code."""

from contextlib import closing
import sqlite3

import pytest

from core.asset_mapping import (
    conflicting_issuer_phrase,
    is_direct_security_mention,
    is_direct_security_ticker_mention,
)
from db import database
from db.title_mentions import resolve_title_mentions
from services.event_daily_report import _is_named

VEHICLE = "九州通投（珠海横琴）企业管理有限公司"
MINER = "山西华阳集团新能股份有限公司"


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("九州通", VEHICLE + "首次增持"),
        ("九州通", "九州通投"),
        ("九州通", "九州通投计划继续增持"),
        ("九州通", "股东九 州 通 投 (珠海横琴) 企业管理有限公司"),
        ("九州通", "控股股东的一致行动人九州通投后续增持"),
        ("示例股份", "示例股份投（杭州）股权投资合伙企业（有限合伙）认购"),
        ("示例股份", "示例股份链长基金参与融资"),
        ("中国移动", "中国移动链长基金参与融资"),
        ("中国移动", "中国移动通信集团董事长"),
        ("中国船舶", "中国船舶集团投了"),
        ("中国铝业", "控股股东中国铝业集团有限公司"),
        ("创新医疗", "创新医疗器械特别审查程序"),
        ("中国核电", "与中国核电工程有限公司签约"),
        ("华阳集团", MINER),
        ("新能股份", MINER),
        ("生物股份", "青岛蔚蓝生物股份有限公司"),
        ("光电股份", "三安光电股份有限公司"),
        ("中国铁建", "中国铁建重工集团股份有限公司"),
        ("海通证券", "国泰海通证券股份有限公司"),
        ("合金投资", "电工合金投资者交流会"),
        ("现代投资", "金现代投资项目开工"),
        ("新产业", "国新产业资本增持"),
        ("新世界", "刷新世界纪录"),
        ("黑芝麻", "黑芝麻智能：芯片已获定点"),
        ("太平洋", "东亚和太平洋地区的增长预期"),
        ("大西洋", "大西洋航线需求"),
        ("新产业", "中钨高新产业投资基金成立"),
        ("贵州茅台", "贵州茅台集团成立子公司"),
        ("羲禾科技", "羲禾科技集团宣布出资"),
        ("示例证券", "示例证券集团公告"),
    ],
)
def test_contained_names_are_not_the_issuer(name, title):
    assert not is_direct_security_mention(title, name, allow_qualified_ticker=True)
    assert name in conflicting_issuer_phrase(title, name)
    assert not _is_named(name, [title], frozenset({name}))


@pytest.mark.parametrize(
    "ending",
    [
        "拟回购",
        "投资者交流会",
        "投资项目",
        "投标成功",
        "投建新园区",
        "投入使用",
        "投产",
        "投放设备",
        "投运",
        "投票表决",
        "投向医疗",
        "投了新项目",
        "投超10亿元",
        "医药集团股份有限公司",
        "（600998.SH）发布年报",
    ],
)
def test_real_company_actions_remain_visible(ending):
    assert is_direct_security_mention("九州通" + ending, "九州通")


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("中国移动链长基金与中国移动共同参与", "中国移动"),
        ("中国移动有限公司召开会议", "中国移动"),
        ("中国船舶工业股份有限公司与中国船舶集团签约", "中国船舶"),
        ("安徽江淮汽车集团股份有限公司发布公告", "江淮汽车"),
        ("中国黄金集团黄金珠宝股份有限公司公告", "中国黄金"),
        ("中国稀土集团资源科技股份有限公司公告", "中国稀土"),
        ("鄂尔多斯市值上涨", "鄂尔多斯"),
        ("招商证券：证监会复函同意公司向招商证券国际有限公司增资", "招商证券"),
        ("北方光电股份有限公司发布公告", "光电股份"),
        (MINER + "和华阳集团签约", "华阳集团"),
        ("创新医疗：旗下产品进入创新医疗器械审查", "创新医疗"),
    ],
)
def test_real_occurrences_survive(title, name):
    assert is_direct_security_mention(title, name)
    assert _is_named(name, [title], frozenset({name}))


@pytest.mark.parametrize(
    ("title", "valid"),
    [
        ("九州通投（600998.SH）出资", False),
        (VEHICLE + "（股票代码：600998.SH）增持", False),
        ("九州通投(珠海横琴)企业管理有限公司(SH600998)拟增持", False),
        ("九州通投（600998.SH）出资。九州通（600998.SH）签约", True),
        (VEHICLE + "拟增持，另有证券代码600998拟回购", True),
    ],
)
def test_code_must_have_independent_evidence(title, valid):
    assert (
        is_direct_security_ticker_mention(title, "九州通", "600998", exchange="SSE")
        is valid
    )


@pytest.fixture
def master(monkeypatch):
    monkeypatch.setattr(database, "_EQUITY_NAME_CACHE", ("", (0, 0, 0), 0.0, []))
    monkeypatch.setattr(database, "_EQUITY_MENTION_INDEX_CACHE", (None, None))
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("""CREATE TABLE securities (
            security_id TEXT, name TEXT, ticker TEXT, exchange TEXT,
            is_active INTEGER DEFAULT 1, asset_type TEXT DEFAULT 'equity',
            updated_at INTEGER DEFAULT 1, version INTEGER DEFAULT 1)""")
        for name, ticker in [
            ("九州通", "600998"),
            ("*ST美谷", "000615"),
            ("中国移动", "600941"),
            ("中国船舶", "600150"),
            ("华阳集团", "002906"),
            ("新能股份", "000595"),
            ("华阳股份", "600348"),
            ("生物股份", "600201"),
            ("蔚蓝生物", "603739"),
            ("新产业", "300832"),
            ("黔源电力", "002039"),
            ("顺博合金", "002996"),
            ("合金投资", "000633"),
            ("中钨高新", "000657"),
            ("太阳能", "000591"),
            ("大西洋", "600558"),
            ("陆家嘴", "600663"),
            ("金融街", "000402"),
            ("机器人", "300024"),
            ("比亚迪", "002594"),
            ("中国建筑", "601668"),
            ("贝斯特", "300580"),
            ("中芯国际", "688981"),
            ("剑桥科技", "603083"),
            ("青岛港", "601298"),
            ("贵州茅台", "600519"),
            ("山东钢铁", "600022"),
            ("江淮汽车", "600418"),
        ]:
            exchange = "SSE" if ticker[0] == "6" else "SZSE"
            conn.execute(
                "INSERT INTO securities(security_id,name,ticker,exchange) VALUES(?,?,?,?)",
                (exchange + ":" + ticker, name, ticker, exchange),
            )
        yield conn


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("*ST美谷：一致行动人" + VEHICLE + "拟增持", {"*ST美谷"}),
        ("*ST美谷：股东九州通投增持。九州通拟回购", {"*ST美谷", "九州通"}),
        ("九州通投（600998.SH）", set()),
        ("九州通投。证券代码600998拟回购", {"九州通"}),
        ("中国移动链长基金、中国船舶集团投了", set()),
        ("中国船舶集团（股票代码：600150）", set()),
        ("中国移动链长基金，中国移动（600941.SH）公告", {"中国移动"}),
        ("恒指收跌0.98%。汽车股走低，比亚迪股份调整。", set()),
        ("恒指收涨1%。通信股领涨，剑桥科技涨23%；中国移动跌2%。", set()),
        ("资金动向｜北水净买入港股，加仓中芯国际、比亚迪股份", set()),
        ("港股收盘：中芯国际跌2%；比亚迪发布业绩", {"比亚迪"}),
        ("南向资金净卖出中国移动。中国移动称订单饱满", {"中国移动"}),
        ("港股半导体板块走低，中芯国际跌5%", set()),
        ("机构上调中芯国际目标价至157港元", set()),
        ("中芯国际：收到3亿港元分红款", {"中芯国际"}),
        ("比亚迪A股涨停，港股涨超12%", {"比亚迪"}),
        ("中国建筑国际(3311.HK)披露业绩", set()),
        ("贝斯特材（03707.HK）登陆港交所", set()),
        ("贝斯特材（03707.HK）登陆港交所，贝斯特拟回购", {"贝斯特"}),
        ("中芯国际（688981.SH/00981.HK）发布业绩", {"中芯国际"}),
        ("恒指收跌，另据中芯国际(688981.SH)公告", {"中芯国际"}),
        (MINER + "关于生产的公告", {"华阳股份"}),
        (MINER + "（600348.SH）拟增持", {"华阳股份"}),
        (MINER + "（002906.SZ）拟增持", set()),
        ("青岛蔚蓝生物股份有限公司发布公告", {"蔚蓝生物"}),
        ("黔源电力：国新产业资本增持", {"黔源电力"}),
        ("黔源电力：国新产业资本增持，新产业：公告拟回购", {"黔源电力", "新产业"}),
        ("长春高新产业投资基金成立", set()),
        ("中钨高新产业投资基金参与", set()),
        ("顺博合金投资建设工厂", {"顺博合金"}),
        ("顺博合金投资，合金投资（000633.SZ）涨停", {"顺博合金", "合金投资"}),
        ("太阳能电池和太空太阳能业务增长", set()),
        ("我国风电和太阳能发电累计装机增长", set()),
        ("太阳能：TOPCon电池项目目前产能利用率上升", {"太阳能"}),
        ("太阳能（000591.SZ）发布半年报", {"太阳能"}),
        ("新产业拟现金收购子公司股权", {"新产业"}),
        ("太阳能拟投资建设光伏项目", {"太阳能"}),
        ("太阳能、大西洋等多股涨停", {"太阳能", "大西洋"}),
        ("大西洋关于为控股子公司提供担保的公告", {"大西洋"}),
        ("大西洋航线运力紧张", set()),
        ("金融街论坛今日开幕，从华尔街到陆家嘴", set()),
        ("陆家嘴金融沙龙。陆家嘴涨超7%，金融街也涨停", {"陆家嘴", "金融街"}),
        ("A股机器人板块反复活跃，机器人概念股走强", set()),
        ("机器人：公司发布业绩公告", {"机器人"}),
        ("比亚迪电池装载于青岛港AGV并投运", {"比亚迪"}),
        ("贵州茅台集团成立公司", set()),
        ("贵州茅台集团（600519.SH）成立公司", set()),
        ("贵州茅台集团有限公司（600519.SH）成立公司", set()),
        ("山东钢铁集团财务有限公司（股票代码：600022.SH）", set()),
        ("贵州茅台集团公告。另据证券代码600519公告", {"贵州茅台"}),
        ("贵州茅台集团参股，贵州茅台拟回购", {"贵州茅台"}),
        ("江淮汽车集团签署协议", {"江淮汽车"}),
        ("山东钢铁集团财务有限公司审计报告", set()),
        ("比亚迪ADR涨超3%", set()),
        ("比亚迪（ADR）走高，青岛港涨超3%", {"青岛港"}),
    ],
)
def test_writer_and_read_only_cards_agree(master, title, expected):
    index = database._equity_mention_index(master)
    before = master.total_changes
    resolved = resolve_title_mentions(title, index)
    assert resolved["raw_title"] == title
    assert {r["name"] for r in resolved["mentions"]} == expected
    assert {
        r["name"] for r in database._direct_equity_mentions(master, title)
    } == expected
    assert master.total_changes == before


def test_legal_alias_requires_valid_master_and_preserves_raw_name(master):
    assert _is_named("华阳股份", [MINER], frozenset({"华阳股份"}))
    master.execute(
        "UPDATE securities SET ticker='600999',version=2 WHERE name='华阳股份'"
    )
    assert not database._direct_equity_mentions(master, MINER)
    index = database._equity_mention_index(master)
    assert not resolve_title_mentions(MINER, index)["mentions"]


def test_theme_cannot_revive_collision_but_separate_reference_can(master):
    def resolve(title):
        rows = database._resolved_real_event_mapping_candidates(
            master,
            article_text="九州通发布年报",
            source_text=title,
            candidates=[dict(name="九州通", relation_type="direct", relevance=10)],
        )
        return {row[1] for _, row in rows}

    assert resolve("*ST美谷：" + VEHICLE + "增持") == {"*ST美谷"}
    assert resolve(VEHICLE + "增持。九州通（600998.SH）拟回购") == {"九州通"}


@pytest.mark.parametrize(
    ("name", "other", "full", "ticker", "unrelated"),
    [
        ("粤万年青", "万年青", "广东万年青制药股份有限公司", "301111", "000789"),
        ("ST金鸿顺", "ST金鸿", "苏州金鸿顺汽车部件股份有限公司", "603922", "000669"),
    ],
)
def test_nested_short_names_are_local_and_do_not_block_the_true_code(
    master, name, other, full, ticker, unrelated
):
    def exchange(code):
        return "SSE" if code.startswith("6") else "SZSE"

    master.executemany(
        "INSERT INTO securities(security_id,name,ticker,exchange) VALUES(?,?,?,?)",
        [
            (code, n, code, exchange(code))
            for n, code in [(name, ticker), (other, unrelated)]
        ],
    )
    index = database._equity_mention_index(master)
    for title in (full, name, f"{name}（股票代码：{ticker}）"):
        assert [
            r["name"] for r in resolve_title_mentions(title, index)["mentions"]
        ] == [name]
        assert [r["name"] for r in database._direct_equity_mentions(master, title)] == [
            name
        ]
        assert not is_direct_security_mention(title, other)
    assert is_direct_security_mention(name + "与" + other + "签约", other)


@pytest.mark.parametrize(
    ("name", "ticker", "title"),
    [
        ("冠农股份", "600251", "新疆冠农股份有限公司"),
        ("广汇能源", "600256", "广汇能源股份有限公司"),
        ("农产品", "000061", "深圳市农产品集团股份有限公司"),
        ("机器人", "300024", "沈阳新松机器人自动化股份有限公司"),
        ("动力源", "600405", "北京动力源科技股份有限公司"),
    ],
)
def test_legal_form_preserves_own_short_name_with_same_code(name, ticker, title):
    assert is_direct_security_mention(title, name, ticker=ticker)
    assert not is_direct_security_mention(title, name, ticker="000077")


def test_directory_integrity_and_no_substitution_inside_other_legal_names():
    from core.issuer_names import _load, canonical_issuer_text, legal_spans

    duplicate = "600348\t华阳股份\t" + MINER + "\n"
    with pytest.raises(ValueError):
        _load((duplicate * 2).encode())
    with pytest.raises(ValueError):
        _load(b"")
    assert canonical_issuer_text("关于" + MINER, lambda *_: False) == "关于" + MINER
    assert canonical_issuer_text("关于" + MINER, lambda *_: True) == "关于华阳股份"
    assert canonical_issuer_text("其他" + MINER, lambda *_: True) == "其他" + MINER
    assert [r.ticker for r in legal_spans(MINER + "与九州通医药集团股份有限公司")] == [
        "600348",
        "600998",
    ]


def test_counsel_and_underwriters_are_not_issuers(master):
    master.execute(
        "INSERT INTO securities(security_id,name,ticker,exchange) VALUES ('SSE:601995','中金公司','601995','SSE')"
    )
    title = (
        "中国国际金融股份有限公司关于"
        + MINER
        + "发行股票发行过程和认购对象合规性的报告"
    )
    assert [r["name"] for r in database._direct_equity_mentions(master, title)] == [
        "华阳股份"
    ]
