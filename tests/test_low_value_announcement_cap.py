import pytest

from core.processor import _apply_score_adjustments, _cap_low_value_announcement


def test_caps_conference_speech_auction_and_principle_research():
    cases = [
        ("佳士得上海拍卖落槌，总成交额1.18亿元人民币", "艺术"),
        ("高质量数据集和数据标注先行先试现场会在厦门市召开", "数据政策"),
        ("AI进化速递 | 吴清：深化人工智能与资本市场双向赋能研究", "AI政策"),
        ("2026年中国资本市场学术年会在沪开幕，周小川作开幕演讲，吴清朱忠明致辞", "资本市场政策"),
    ]
    for title, tag in cases:
        score, _, _ = _cap_low_value_announcement(6.0, tag, "低价值会议或表态", title)
        assert score == 5.0, title


def test_keeps_concrete_company_or_action():
    cases = [
        ("3个新进医保药就有1个江苏造，制药大省如何让国谈药加速进医院", "医药政策"),
        ("整机22万个零部件全部国产化 大型无人货运飞机W5000试飞成功", "科技"),
        ("高盛：将中国H股评级上调至“超配”", "其他"),
        ("伊朗称霍尔木兹海峡以东一艘违规油轮触雷起火", "地缘能源"),
        ("马斯克：未来的星舰飞行任务将把超过50太比特/秒的星链带宽送入轨道。", "其他"),
        ("XX公司董事会会议审议通过回购议案", "公司治理"),
    ]
    for title, tag in cases:
        score, _, _ = _cap_low_value_announcement(6.0, tag, "具体事实", title)
        assert score == 6.0, title


def test_does_not_raise_low_scores():
    score, _, _ = _cap_low_value_announcement(4.0, "艺术", "低价值", "佳士得上海拍卖落槌")
    assert score == 4.0


def test_apply_score_adjustments_caps_after_time_weight():
    score, _, _, capped = _apply_score_adjustments(
        6.0, "艺术", "低价值", {}, "", "佳士得上海拍卖落槌", False
    )
    assert score == 5.0
    assert capped is True


def test_apply_score_adjustments_does_not_report_an_untouched_score_as_capped():
    score, _, _, capped = _apply_score_adjustments(
        5.0, "公司公告", "具体事实", {}, "", "某公司公告获得2.3亿元订单", False
    )
    assert score == 5.0
    assert capped is False


@pytest.mark.parametrize(
    "summary",
    [
        "中国人民银行宣布全面降准0.5个百分点，释放长期资金约1万亿元。",
        "会议签约3个项目，总投资50亿元。",
        "会议出台10项措施支持科创。",
    ],
)
def test_summary_with_a_quantified_action_lifts_the_cap(summary):
    score, _, _ = _cap_low_value_announcement(
        7.0,
        "资本市场政策",
        "会议开幕",
        "2026年中国资本市场学术年会在沪开幕",
        summary,
    )
    assert score == 7.0


@pytest.mark.parametrize(
    "summary",
    [
        "会议讨论投资环境，共设置10项议程。",
        "会议讨论投资环境共设置10项议程。",
    ],
)
def test_meeting_counts_near_an_action_word_do_not_lift_the_cap(summary):
    """A count of agenda items is not a quantified action by the investment word."""
    score, _, _ = _cap_low_value_announcement(
        7.0,
        "资本市场政策",
        "会议开幕",
        "2026年中国资本市场学术年会在沪开幕",
        summary,
    )
    assert score == 5.0


@pytest.mark.parametrize(
    "summary",
    [
        "",
        "会议围绕资本市场改革展开讨论。",
        "会议强调要扩大有效投资。",
        "会议于2026年11月17日召开。",
        "本场拍卖共上拍200件拍品。",
        "与会嘉宾表示看好行业发展前景。",
    ],
)
def test_summary_without_a_quantified_action_keeps_the_cap(summary):
    score, _, _ = _cap_low_value_announcement(
        7.0,
        "资本市场政策",
        "会议开幕",
        "2026年中国资本市场学术年会在沪开幕",
        summary,
    )
    assert score == 5.0


def test_apply_score_adjustments_passes_the_summary_to_the_cap():
    score, _, _, capped = _apply_score_adjustments(
        7.0,
        "资本市场政策",
        "会议开幕",
        {},
        "",
        "2026年中国资本市场学术年会在沪开幕",
        False,
        "中国人民银行宣布全面降准0.5个百分点，释放长期资金约1万亿元。",
    )
    assert score == 7.0
    assert capped is False


POLICY_MEETING = "央行召开货币政策会议"
POLICY_ACTION = "决定全面降准0.5个百分点"


@pytest.mark.parametrize("position,title,summary,expected", [
    ("none", POLICY_MEETING, "会议召开，暂无具体动作", 5.0),
    ("summary_only", POLICY_MEETING, POLICY_ACTION, 7.0),
    ("title_only", POLICY_MEETING + POLICY_ACTION, "", 7.0),
    ("both", POLICY_MEETING + POLICY_ACTION, POLICY_ACTION, 7.0),
    ("spaced_action", POLICY_MEETING + "决定 全面降准 0.5 个百分点", "决定 全面降准 0.5 个百分点", 7.0),
    ("conjunction_summary_transfer", "某论坛开幕", "会议决定降准0.5个百分点", 7.0),
])
def test_confirmed_quantified_policy_action_is_symmetric_in_title_and_summary(
    position, title, summary, expected,
):
    score, _, _ = _cap_low_value_announcement(
        7.0, "货币政策", "会议召开", title, summary,
    )
    assert score == expected, position


@pytest.mark.parametrize("unconfirmed", [
    "市场预期降准0.5个百分点",
    "央行否认全面降准0.5个百分点",
    "央行辟谣全面降准0.5个百分点",
    "会议讨论降准0.5个百分点",
    "会议强调可能降准0.5个百分点",
    "会议研究降准0.5个百分点",
    "央行否认，全面降准0.5个百分点",
    "央行否认，投资50亿元",
    "网传降准0.5个百分点不实",
    "降准0.5个百分点的消息不属实",
    "降准0.5个百分点，央行否认",
    "决定降准0.5个百分点，央行回应称消息不实",
    "决定降准0.5个百分点，官方回应：“该消息不属实”。",
    "降准0.5个百分点，央行否认了这一消息",
    "降准0.5个百分点，央行对该传闻予以否认",
    "降准0.5个百分点，官方回应称并无此事",
    "降准0.5个百分点, 有关方面对此予以否认",
    "降准0.5个百分点，央行表示，上述说法与事实不符，请以公告为准。",
    "降准0.5个百分点、降息0.25个百分点，相关消息已被官方辟谣",
    "签约投资50亿元，主办方回应称此消息失实",
    "签约投资50亿元，主办方澄清投资消息不实",
    "降准0.5个百分点、降息0.25个百分点的消息不实",
    "市场预期降准0.5个百分点、降息0.25个百分点、投放100亿元",
    "会议讨论投资50亿元",
    "会议强调要扩大有效投资50亿元",
])
def test_denial_expectation_discussion_never_lift_the_cap_in_either_field(unconfirmed):
    summary_score, _, _ = _cap_low_value_announcement(
        7.0, "货币政策", "会议召开", POLICY_MEETING, unconfirmed,
    )
    title_score, _, _ = _cap_low_value_announcement(
        7.0, "货币政策", "会议召开", POLICY_MEETING + unconfirmed, "",
    )
    assert summary_score == 5.0, unconfirmed
    assert title_score == 5.0, unconfirmed


@pytest.mark.parametrize("agenda", [
    "会议讨论投资环境，共设置10项议程。",
    "会议讨论投资环境共设置10项议程。",
    POLICY_MEETING + "讨论投资环境，共设置10项议程",
    POLICY_MEETING + "讨论投资环境共设置10项议程",
])
def test_agenda_counts_never_lift_the_cap(agenda):
    summary_score, _, _ = _cap_low_value_announcement(
        7.0, "货币政策", "会议召开", POLICY_MEETING, agenda,
    )
    title_score, _, _ = _cap_low_value_announcement(
        7.0, "货币政策", "会议召开", "某论坛开幕" + agenda, "",
    )
    assert summary_score == 5.0
    assert title_score == 5.0


@pytest.mark.parametrize("text", [
    "研究决定全面降准0.5个百分点",
    "不断加大投资50亿元",
    "市场预期降准0.5个百分点。央行决定降息0.25个百分点。",
    "央行否认降息传闻\n会议决定投资50亿元",
    "决定降准0.5个百分点，央行回应称消息不实。会议决定投放100亿元。",
    "决定降准0.5个百分点，同时否认降息传闻",
    "决定降准0.5个百分点，央行称降息消息不实",
    "决定降准0.5个百分点，央行未否认",
    "决定降准0.5个百分点，市场预计下月生效",
])
def test_confirmed_decision_phrases_and_ongoing_actions_are_not_misblocked(text):
    score, _, _ = _cap_low_value_announcement(
        7.0, "货币政策", "会议召开", POLICY_MEETING, text,
    )
    assert score == 7.0


@pytest.mark.parametrize("title,summary", [
    (POLICY_MEETING + "决定实施降准。", "幅度为0.5个百分点。"),
    (POLICY_MEETING + "决定全面降准。", "0.5个百分点。"),
    (POLICY_MEETING + "决定全面降准", "0.5个百分点"),
    ("", POLICY_MEETING + "决定全面降准。幅度为0.5个百分点。"),
])
def test_cross_sentence_or_cross_field_splicing_never_lifts_the_cap(title, summary):
    score, _, _ = _cap_low_value_announcement(
        7.0, "货币政策", "会议召开", title or POLICY_MEETING, summary,
    )
    assert score == 5.0


@pytest.mark.parametrize("low_score", [4.0, 3.0, 5.0])
def test_confirmed_action_never_raises_a_low_score(low_score):
    score, _, _ = _cap_low_value_announcement(
        low_score, "货币政策", "会议召开",
        POLICY_MEETING + POLICY_ACTION, POLICY_ACTION,
    )
    assert score == low_score
    adjusted, _, _, capped = _apply_score_adjustments(
        low_score, "货币政策", "会议召开", {}, "",
        POLICY_MEETING + POLICY_ACTION, False, POLICY_ACTION,
    )
    assert adjusted == low_score and capped is False


@pytest.mark.parametrize("reply,expected", [
    ("央行回应称降准消息不实", 5.0),
    ("央行明确否认降准", 5.0),
    ("官方否认了有关降准的传闻", 5.0),
    ("针对降准传闻，央行回应：该消息不实", 5.0),
    ("央行回应称降息消息不实", 7.0),
    ("同时否认降息传闻", 7.0),
    ("对于降息传闻，央行回应称消息不实", 7.0),
    ("对降息传闻央行回应称消息不实", 7.0),
    ("针对降息传闻，官方回应：该消息不实", 7.0),
    ("央行未否认降准", 7.0),
    ("关于降息的说法不实，但上述降准消息也不实", 5.0),
])
def test_denial_targets_the_action_in_title_and_summary(reply, expected):
    text = POLICY_ACTION + "，" + reply
    for title, summary in ((POLICY_MEETING + text, ""), (POLICY_MEETING, text)):
        score, _, _ = _cap_low_value_announcement(7.0, "货币政策", "会议召开", title, summary)
        assert score == expected


@pytest.mark.parametrize("reply,expected", [
    ("官方称上述消息不实", 5.0),
    ("央行否认降息传闻", 7.0),
    ("央行否认降准", 7.0),
    ("先后否认降准、降息传闻", 5.0),
])
def test_denial_can_leave_an_independent_quantified_action(reply, expected):
    text = POLICY_ACTION + "、降息0.25个百分点，" + reply
    score, _, _ = _cap_low_value_announcement(7.0, "货币政策", "", POLICY_MEETING, text)
    assert score == expected
