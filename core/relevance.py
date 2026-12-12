"""Shared exclusion for explicit model verdicts of irrelevance."""
import re


_IRRELEVANT_TAGS = frozenset({
    "无关", "不相关", "无相关", "无相关标签", "无相关性标签", "无A股相关", "非A股相关", "无市场相关性",
})
# Match a complete verdict. A missing detail ("暂无相关金额披露") or the
# absence of an explicit A-share mention says nothing about relevance.
_IRRELEVANT_VERDICT = re.compile(
    r"(?:^|[，,。；;：:！!])"
    r"(?:(?:该|本|此)(?:条|则|篇)?(?:消息|新闻|内容|事件|报道|信息|事项|文)?)?"
    r"(?:明确|明显|完全)?"
    r"(?:无关|不相关|无相关(?:性|内容|标签|性标签)?|不具备A股相关性|"
    r"(?:与|和)(?:A股(?:市场)?|市场)(?:无关|不相关|无相关性))"
    r"(?=$|[，,。；;：:！!])"
)


def is_explicitly_irrelevant(tag: str, logic: str) -> bool:
    """Use the same normalized verdict for scoring, reuse and presentation."""
    if re.sub(r"\s+", "", str(tag or "")) in _IRRELEVANT_TAGS:
        return True
    text = str(logic or "")
    if "无" not in text and "不" not in text:
        return False
    return bool(_IRRELEVANT_VERDICT.search(re.sub(r"\s+", "", text)))
