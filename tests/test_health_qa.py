"""Replies in a health-letter thread (health design §8): the danger gate answers without a model, the answer is
verified sentence by sentence, the client's own statements go to the health notes and never to the shared memory,
and the rendering carries the boundary."""
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from smith import health, health_qa, health_writer, headless

try:
    from test_health_letter import CONFIG, RAW
except ImportError:
    from tests.test_health_letter import CONFIG, RAW

NOW = datetime(2026, 10, 26, 3, 0, tzinfo=timezone.utc)
SNAPSHOT = {"week_key": "2026-W43", "day": "2026-10-25", "topic": "vascular", "prose": {"headline": "LDL이 오르고 있습니다", "verdict": "식단부터."},
            "actions": [{"what": "귀리 아침", "amount": "주 5일", "why": "식이섬유", "check": "다음 검진 LDL", "category": "food"}]}


class QATests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "smith.db"
        health.import_batch(health.path(self.db), RAW)
        self.ctx = health_qa.context(self.db, CONFIG, SNAPSHOT, now=NOW, tz="Asia/Seoul")

    def test_context_is_the_letter_plus_the_ledger_and_masked(self):
        self.assertEqual(self.ctx["letter"]["headline"], "LDL이 오르고 있습니다")
        self.assertEqual(self.ctx["letter"]["actions"][0]["what"], "귀리 아침")
        self.assertTrue(any(i["code"] == "ldl" for i in self.ctx["items"]))
        self.assertIsNone(self.ctx["wearable"]["last_7_days"])             # No Fitbit days stored.
        self.assertNotIn("s p.1", str(self.ctx))

    def test_a_question_without_a_letter_gets_the_ledger_of_what_it_asks_about(self):
        # A muscle question on a vitamin week was answered "근육량 수치는 받은 기록에 없어서" (counsel 2026-12-05): with no
        # letter, the question's words pick the topic, and an item it names outside that topic joins the items.
        ctx = health_qa.context(self.db, CONFIG, None, now=NOW, tz="Asia/Seoul", query="요산이 높고 체중도 늘었는데 LDL은 괜찮아?")
        self.assertEqual(ctx["letter"]["topic"], "요산·체중")
        self.assertTrue({"uric_acid", "weight", "ldl"} <= {i["code"] for i in ctx["items"]})
        self.assertEqual([i["code"] for i in ctx["items"]].count("ldl"), 1)
        lower = health_qa.context(self.db, CONFIG, None, now=NOW, tz="Asia/Seoul", query="요산이랑 체중, ldl은?")   # Any case.
        self.assertIn("ldl", {i["code"] for i in lower["items"]})
        # A letter's own topic stays the letter's, whatever the reply asks.
        self.assertEqual(health_qa.context(self.db, CONFIG, SNAPSHOT, now=NOW, tz="Asia/Seoul", query="요산은?")["letter"]["topic"], "혈관·콜레스테롤")

    def test_danger_symptom_is_answered_by_code_without_a_model(self):
        calls = []
        result = health_qa.answer(self.db, self.ctx, "어제부터 가슴 통증이 있고 숨이 차요. 운동해도 되나요?", now=NOW, received_at=NOW,
                                  history=[], secrets=[], tz="Asia/Seoul", caller=lambda text: calls.append(text) or {})
        self.assertTrue(result["emergency"])
        self.assertIn("119", result["text"])
        self.assertEqual(calls, [])
        html, text = health_qa.render("가슴 통증", result)
        self.assertIn("119", html)
        self.assertIn("생활 코치", text)

    def test_answer_is_verified_sentence_by_sentence_and_statements_are_noted(self):
        def caller(text):
            return {"answer": "나쁜 콜레스테롤은 2021년 118에서 152로 올라 범위 밖입니다. 고지혈증 질환입니다. 오메가3를 1000mg씩 드세요.\n\n"
                              "이번 주는 귀리 아침을 주 5일 이어 가십시오. 자세한 설명은 https://example.com 을 보십시오.",
                    "follow_up": ["귀리 대신 현미도 되나요?"],
                    "remember": ["나는 10월에 안과에서 안압을 재측정해 16으로 정상이었다", "아내는 혈압약을 먹는다"]}
        result = health_qa.answer(self.db, self.ctx, "LDL이 왜 올랐나요?", now=NOW, received_at=NOW, history=[], secrets=[],
                                  tz="Asia/Seoul", caller=caller)
        # The diagnosis stays with code's caution under the answer (client decision 2026-12-05); the dose with a figure
        # not in the input and the link are dropped.
        self.assertEqual(result["text"], "나쁜 콜레스테롤은 2021년 118에서 152로 올라 범위 밖입니다. 고지혈증 질환입니다.\n\n"
                                         "이번 주는 귀리 아침을 주 5일 이어 가십시오.\n\n유의사항: " + health_writer.CAUTIONS["diagnosis"])
        self.assertEqual(len(result["problems"]), 2)
        self.assertEqual(result["remember"], [])                             # Never the shared memory...
        self.assertEqual(result["noted"], ["나는 10월에 안과에서 안압을 재측정해 16으로 정상이었다"])   # ...the health notes, first person only.
        notes = (health.path(self.db) / "client-notes.md").read_text(encoding="utf-8")
        self.assertIn("2026-10-26 (메일 답장): 나는 10월에 안과에서", notes)
        self.assertNotIn("아내", notes)
        html, text = health_qa.render("LDL이 왜 올랐나요?", result)
        self.assertIn("귀리 대신 현미", html)
        self.assertIn("건강 기록에 적어 두겠습니다", html)
        with self.assertRaises(headless.HeadlessError):
            health_qa.answer(self.db, self.ctx, "질문", now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul",
                             caller=lambda text: {"answer": "오메가3를 1000mg씩 드세요.", "follow_up": [], "remember": []})

    def test_weekly_figures_in_a_reply_are_recorded_by_rules_and_confirmed(self):
        from smith import health_log

        seen = {}

        def caller(text):
            seen["payload"] = text
            return {"answer": "이번 주 기록을 잘 받았습니다.", "follow_up": [], "remember": []}
        result = health_qa.answer(self.db, self.ctx, "체중 63.5, 허리 84, 술 2일", now=NOW, received_at=NOW, history=[], secrets=[],
                                  tz="Asia/Seoul", caller=caller)
        self.assertEqual(result["logged"], {"weight_kg": Decimal("63.5"), "waist_cm": Decimal("84"), "drink_days": 2})
        self.assertIn("weekly_figures_recorded_from_this_message", seen["payload"])       # The answer can acknowledge them.
        stored = health_log.load(health.path(self.db))
        self.assertEqual([(str(r["on"]), r["weight_kg"], r["drink_days"]) for r in stored], [("2026-10-26", Decimal("63.5"), 2)])
        html, text = health_qa.render("체중 63.5, 허리 84, 술 2일", result)
        self.assertIn("주간 기록에 넣었습니다", html)
        self.assertIn("체중 63.5kg · 허리둘레 84cm · 술 마신 날 2일", text)
        health.load(health.path(self.db))                                                # The ledger files still load beside it.
        # The model's restatement never reaches the weekly record: only the client's own message is parsed.
        health_qa.answer(self.db, self.ctx, "체중 63.5", now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul",
                         caller=lambda text: {"answer": "기록을 잘 받았습니다.", "follow_up": [], "remember": ["나는 체중이 73.5kg이다"]})
        self.assertEqual(health_log.load(health.path(self.db))[0]["weight_kg"], Decimal("63.5"))
        # A ledger busy with another write fails the reply cleanly (the poll retries it): nothing is answered as if kept.
        (health.path(self.db) / ".write.lock").write_text("", encoding="utf-8")
        with self.assertRaises(headless.HeadlessError):
            health_qa.answer(self.db, self.ctx, "체중 64.0", now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul",
                             caller=lambda text: {"answer": "기록을 잘 받았습니다.", "follow_up": [], "remember": []})

    def test_a_stated_allergy_becomes_a_constraint_the_next_answer_obeys(self):
        def caller(text):
            return {"answer": "알려 주셔서 감사합니다. 앞으로 식단에서 생선을 빼겠습니다.", "follow_up": [],
                    "remember": ["나는 생선 알레르기가 있어서 생선을 못 먹는다"]}
        result = health_qa.answer(self.db, self.ctx, "생선 알레르기가 있어요", now=NOW, received_at=NOW, history=[], secrets=[],
                                  tz="Asia/Seoul", caller=caller)
        self.assertEqual(result["noted"], ["나는 생선 알레르기가 있어서 생선을 못 먹는다"])
        self.assertEqual([c.text for c in health.load(health.path(self.db)).constraints], ["나는 생선 알레르기가 있어서 생선을 못 먹는다"])
        ctx = health_qa.context(self.db, CONFIG, SNAPSHOT, now=NOW, tz="Asia/Seoul")
        self.assertIn("고등어", ctx["banned_words"])
        later = health_qa.answer(self.db, ctx, "저녁에 뭘 먹을까요?", now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul",
                                 caller=lambda text: {"answer": "고등어 구이를 주 2회 드십시오. 두부와 채소 반찬을 매일 올리십시오.",
                                                      "follow_up": [], "remember": []})
        self.assertEqual(later["text"], "두부와 채소 반찬을 매일 올리십시오.")
        self.assertTrue(any("ruled out" in p for p in later["problems"]))


if __name__ == "__main__":
    unittest.main()
