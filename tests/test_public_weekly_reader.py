"""Equivalence checks for the weekly reader, using no database or network."""
import unittest

from services import event_weekly_report as stock
from ops.public_events.weekly_reader import weekly_reader


def evidence(text, stance="supports", number=1):
    return dict(evidence_id=str(number), claim_text=text, observed_at=number, stance=stance)


class PublicWeeklyReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reader = weekly_reader(stock)

    def test_markup_entities_and_numeric_identities(self):
        for text in (None, "", "一\xa0\n二\u3000三", "研发投入<5% &amp; A股",
                     "1 < 2", "<em>A</em>股", "&amp;lt;b&amp;gt;标题",
                     "收益 −１.５％", "收益 +15%", "甲\t乙\u2028丙", "封面 <div>图</div>"):
            with self.subTest(text=text):
                self.assertEqual(self.reader.daily.plain_text_from_markup(text),
                                 stock.daily.plain_text_from_markup(text))
                self.assertEqual(self.reader.daily._normalized_key(text),
                                 stock.daily._normalized_key(text))

    def test_classifier_matches_stock(self):
        for text in ("公布业绩", "拟发布新产品", "传闻有望落地", "澄清此前传闻不实",
                     "交易所要求公司澄清", "数字 1.5%", ""):
            for stance in ("supports", "contradicts", "neutral"):
                row = evidence(text, stance, 2)
                earlier = evidence(text, "supports", 1)
                for prior, today, match in (([], [row], False), ([], [row], True),
                                             ([earlier], [row], False), ([], [earlier, row], False)):
                    group = dict(today=today, prior=prior, title=text)
                    keys = stock.daily._matching_headline_keys(group)
                    lookback = {stock.daily._normalized_key(text): (earlier,)} if match else {}
                    with self.subTest(text=text, stance=stance, prior=len(prior),
                                      count=len(today), match=match):
                        expect = stock._classify_week(group, lookback, headline_keys=keys)
                        self.assertEqual(self.reader._classify_week(group, lookback, headline_keys=keys), expect)
                        self.assertEqual(self.reader._classify_week(group, lookback), expect)

    def test_request_cache_cleanup_and_daily_isolation(self):
        daily = self.reader.daily
        self.assertIsNot(daily, stock.daily)
        self.assertIsNot(daily._REPORT_TEXT_CACHE, stock.daily._REPORT_TEXT_CACHE)
        daily_size = stock.daily._TEXT_CACHE_SIZE
        with self.assertRaisesRegex(RuntimeError, "stop"):
            with daily._report_text_cache():
                self.assertIsNone(stock.daily._REPORT_TEXT_CACHE.get())
                normalize, classify = daily._REPORT_TEXT_CACHE.get()
                self.assertGreater(normalize.cache_info().maxsize, daily_size)
                for _ in range(2):
                    daily._normalized_key("同一条标题")
                    daily._correction_kind(evidence("同一条标题"))
                self.assertEqual(normalize.cache_info().hits, 1)
                self.assertEqual(classify.cache_info().hits, 1)
                raise RuntimeError("stop")
        self.assertIsNone(daily._REPORT_TEXT_CACHE.get())
        self.assertEqual((normalize.cache_info().currsize, classify.cache_info().currsize), (0, 0))
        self.assertEqual(stock.daily._TEXT_CACHE_SIZE, daily_size)


if __name__ == "__main__":
    unittest.main()
