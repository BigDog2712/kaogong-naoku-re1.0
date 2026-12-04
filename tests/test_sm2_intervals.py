"""记忆曲线四档的顺序约束。

线上反馈「复习里点『困难』，下次复习天数却比『一般』更远」：早期 GROW_FACTOR 里
困难(3)=1.2 > 一般(4)=1.0，乘上 ease 之后困难档反而拉得更长，难题被越推越远。
这里把「困难 < 一般 < 熟悉」锁成回归测试，避免以后调曲线又调反。
"""

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import sm2  # noqa: E402


GRADES = (1, 3, 4, 5)
CUSTOM = {"again": 2, "hard": 1, "good": 3, "easy": 5}


def intervals(state, pacing="std", cfg=CUSTOM):
    return {g: sm2.grade_state(state, g, pacing, cfg)["interval"] for g in GRADES}


class GradeOrderTest(unittest.TestCase):
    def test_hard_never_longer_than_good(self):
        """困难档在任何 ease / 间隔 / 次数 / 节奏下都不能长过一般档。"""
        for pacing in ("tight", "std", "loose"):
            for step in range(0, 20):
                ease = round(1.3 + step * 0.1, 2)
                for interval in range(0, 61):
                    for reps in (0, 1, 2, 3, 5, 9):
                        state = {"ease": ease, "interval": interval,
                                 "repetitions": reps, "lapses": 0, "status": "review"}
                        got = intervals(state, pacing)
                        with self.subTest(pacing=pacing, ease=ease, interval=interval, reps=reps):
                            self.assertLessEqual(got[3], got[4])
                            self.assertLessEqual(got[4], got[5])

    def test_hard_is_meaningfully_shorter_after_mature_review(self):
        """间隔已经拉长的题，改评困难必须明显提前，而不是继续往后推。"""
        state = {"ease": 2.5, "interval": 12, "repetitions": 3, "lapses": 0, "status": "review"}
        got = intervals(state)
        self.assertLess(got[3], got[4])
        self.assertGreaterEqual(got[3], 1)

    def test_forgot_stays_shortest(self):
        state = {"ease": 2.5, "interval": 20, "repetitions": 4, "lapses": 1, "status": "review"}
        got = intervals(state)
        self.assertEqual(got[1], CUSTOM["again"])
        self.assertLessEqual(got[1], got[3])

    def test_first_rating_uses_configured_days(self):
        fresh = {"ease": 2.5, "interval": 0, "repetitions": 0, "lapses": 0, "status": "new"}
        self.assertEqual(intervals(fresh)[3], CUSTOM["hard"])
        self.assertEqual(intervals(fresh)[4], CUSTOM["good"])
        self.assertEqual(intervals(fresh)[5], CUSTOM["easy"])

    def test_due_is_never_today(self):
        """今日题目今日不复习：任何档位的到期日都至少是明天。"""
        for grade in GRADES:
            got = sm2.grade_state({"ease": 2.5, "interval": 3, "repetitions": 2}, grade)
            self.assertGreater(got["interval"], 0)
            self.assertTrue(got["due"] > sm2.add_days(0))

    def test_inverted_custom_days_are_normalized(self):
        """用户在设置里把四档填反（困难 9 / 一般 3 / 熟悉 4）也要按顺序生效。"""
        broken = {"again": 1, "hard": 9, "good": 3, "easy": 4}
        for reps in (0, 1, 2, 4):
            for interval in (0, 2, 9):
                state = {"ease": 2.5, "interval": interval, "repetitions": reps,
                         "lapses": 0, "status": "review"}
                got = intervals(state, "std", broken)
                with self.subTest(reps=reps, interval=interval):
                    self.assertLessEqual(got[3], got[4])
                    self.assertLessEqual(got[4], got[5])


if __name__ == "__main__":
    unittest.main()
