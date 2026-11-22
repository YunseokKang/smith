"""The client's weekly figures (FR-38, user decision 2026-11-22): weight, waist and drinking days read from their own
words by rules, kept one record per day, and the recent mail statements the letter's writer reads. Synthetic values."""
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from smith import health, health_log


class ParseTests(unittest.TestCase):
    def test_figures_are_read_only_when_stated_plausibly(self):
        cases = [
            ("체중 63.5, 허리 84, 술 2일", {"weight_kg": Decimal("63.5"), "waist_cm": Decimal("84"), "drink_days": 2}),
            ("나 63.7kg로 인생 최고몸무게 갱신한듯", {"weight_kg": Decimal("63.7")}),
            ("허리 32인치, 술은 안 마셨어", {"waist_cm": Decimal("81.3"), "drink_days": 0}),     # Inches become centimetres.
            ("허리 33", {"waist_cm": Decimal("83.8")}),                                      # No unit under 50: a trouser size.
            ("이번 주 술 두 번 마셨어", {"drink_days": 2}),
            ("체중을 60kg까지 빼고 싶어", {}),                                                 # A goal is not a measurement.
            ("목표 체중 60", {}),
            ("예전에는 체중이 80kg였던 적도 있어", {}),                                         # Another time is not this week.
            ("목표 허리 80cm", {}),
            ("다음 주는 금주할 계획이야", {}),                                                 # A plan is not a week that happened.
            ("아내 체중 55kg, 저는 80kg", {"weight_kg": Decimal("80")}),                      # Another person's figure is skipped.
            ("체중 63.5. 허리는 84", {"weight_kg": Decimal("63.5"), "waist_cm": Decimal("84")}),   # A decimal point is not a clause end.
            ("5kg 빼고 싶고 허리 통증이 3일째", {}),
            ("술 3잔 마셨어", {}),                                                            # Glasses are not days.
            ("몸무게는 250", {}),                                                             # Outside a human range.
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(health_log.parse(text), expected)


class RecordTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_one_record_a_day_and_the_view_the_letter_shows(self):
        health_log.record(self.folder, "체중 63.7", on=date(2026, 11, 16), source="메일 답장")
        health_log.record(self.folder, "허리 84", on=date(2026, 11, 16), source="메일 답장")       # The same day adds a field.
        self.assertEqual(health_log.record(self.folder, "잘 지냅니다", on=date(2026, 11, 17), source="메일 답장"), {})
        health_log.record(self.folder, "체중 63.2, 술 1번", on=date(2026, 11, 23), source="메일 답장")
        reports = health_log.load(self.folder)
        self.assertEqual([(r["on"], r["weight_kg"], r["waist_cm"], r["drink_days"]) for r in reports],
                         [(date(2026, 11, 16), Decimal("63.7"), Decimal("84"), None), (date(2026, 11, 23), Decimal("63.2"), None, 1)])
        view = health_log.view(reports, date(2026, 11, 29))
        self.assertEqual(view["latest"]["weight_kg"]["value"], Decimal("63.2"))
        self.assertEqual(view["latest"]["weight_kg"]["previous"]["value"], Decimal("63.7"))
        self.assertEqual(view["latest"]["waist_cm"]["on"], date(2026, 11, 16))                    # A field keeps its own last day.
        self.assertEqual((view["reported_this_week"], view["fields_this_week"], view["weeks_silent"]), (True, ["weight_kg", "drink_days"], 0))
        later = health_log.view(reports, date(2026, 12, 13))
        self.assertEqual((later["reported_this_week"], later["weeks_silent"]), (False, 2))
        self.assertEqual(health_log.view([], date(2026, 11, 29)), {"latest": {}, "reported_this_week": False, "fields_this_week": [],
                                                                    "weeks_silent": None})   # Never reported is not "0 weeks".

    def test_a_locked_folder_is_an_error_the_caller_can_retry(self):
        (self.folder / ".write.lock").write_text("", encoding="utf-8")                         # Another write is in progress.
        with self.assertRaises(health.HealthError):                                           # Not stored is not "nothing stated".
            health_log.record(self.folder, "체중 63.7", on=date(2026, 11, 16), source="메일 답장")
        self.assertEqual(health_log.record(self.folder, "잘 지냅니다", on=date(2026, 11, 16), source="메일 답장"), {})
        self.assertEqual(health_log.load(self.folder), [])

    def test_only_recent_mail_statements_reach_the_writer(self):
        (self.folder / "client-notes.md").write_text(
            "# notes\n- 2026-10-01 (메일 답장): 오래된 말\n- 2026-11-10 (대화): 개발 세션에서 적은 메모\n"
            "- 2026-11-16 (메일 답장): 나 63.7kg로 인생 최고몸무게 갱신한듯\n", encoding="utf-8")
        self.assertEqual(health_log.statements(self.folder, date(2026, 11, 22)),
                         [{"on": "2026-11-16", "text": "나 63.7kg로 인생 최고몸무게 갱신한듯"}])
        self.assertEqual(health_log.inputs(self.folder, date(2026, 11, 22))["reports"], [])


if __name__ == "__main__":
    unittest.main()
