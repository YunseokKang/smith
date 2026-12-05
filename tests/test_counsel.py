import base64
import json
import re
import tempfile
import unittest
import unittest.mock
import urllib.parse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from smith import contacts, counsel, gmail, headless, health_qa, health_writer, keep, ledger, memory, qa, reader, sources, weather
from smith.config import load_config
from smith.importer import parse_import

import fast_ledger

NOW = datetime(2026, 11, 1, 3, 0, tzinfo=timezone.utc)
ME = "me@example.com"
CONFIG = {"app": {"timezone": "Asia/Seoul"}, "counsel": {"enabled": True, "prefix": "[상담]", "max_notes": 8}}
EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "smith.example.toml"
ROUTE = {"summary": "팀장 제안을 받을지 고민한다", "domains": ["finance"], "search_terms": ["팀장", "리더십", "승진"],
         "web": {"needed": "no", "subject": "", "queries": []}, "asks_action": "no"}
QUESTION = "팀장 제안을 받았어. 사람 관리가 걱정인데 받는 게 맞을까?"


def setUpModule():
    fast_ledger.install()


def tearDownModule():
    fast_ledger.uninstall()


def fake_caller(script):
    """Plays the model: pops one canned output per call and records (use_case, web, text) in order."""
    calls = []

    def call(text, system_prompt, schema, use_case, timeout, web):
        calls.append((use_case, web, text))
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step, "0.01"
    return call, calls


def note(note_id, title, text, labels, on):
    return keep.Note(note_id, title, text, tuple(labels), datetime(on.year, on.month, on.day, 12, tzinfo=timezone.utc),
                     False, False, "note")


NOTES = [note("n1", "2026-10", "1006 ㆍ 팀장 제안을 받으면 사람 관리에 시간을 쓰게 되는 게 걱정이다. 그래도 리더십을 배울 기회라는 "
                              "생각도 든다.", ("생각",), date(2026, 10, 6)),
         note("evernote:abc", "리더십 책 정리", "좋은 리더는 팀장 역할에서 위임과 피드백을 먼저 배운다고 한다. 리더십 책의 핵심을 "
                                          "정리해 둔다.", ("My Notebook", "evernote", "notebook"), date(2026, 9, 1)),
         note("n2", "여행", "제주 여행에서 먹은 흑돼지가 맛있었다. 다음에는 서귀포 쪽 숙소를 잡아야겠다.", ("여행",), date(2026, 8, 1))]


def verified(items):
    """Plays sources.verify: https items are kept with a check whose status a [marker] in the title may set. A page
    that was read holds the claim's numbers, except the ones a [without N] marker names."""
    kept = []
    for item in items:
        if item["source_url"].startswith("https://"):
            status = next((s for s in ("unchecked", "mismatch", "matched") if f"[{s}]" in item["source_title"]), "reachable")
            missing = set(re.findall(r"\[without (\d+)\]", item["source_title"]))
            found = [] if status == "unchecked" else sorted(sources.numbers(item["detail"]) - missing)
            kept.append({**item, "ref": f"R{len(kept) + 1}", "check": {"status": status, "found": found}})
    return kept, {}


class CounselPipelineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "smith.db"
        doc = {"schema_version": 1, "import_id": "m1", "source": "manual", "mode": "patch", "as_of": NOW.isoformat(),
               "owners": [{"id": "self"}], "records": [
                   {"id": "cash", "kind": "asset", "owner_id": "self", "effective_at": NOW.isoformat(), "revision": 1,
                    "status": "active", "category": "cash", "account_type": "bank", "currency": "KRW", "value": "10000000",
                    "valuation_method": "manual", "liquidity": "immediate"}]}
        with closing(ledger.connect(self.db)) as conn:
            ledger.apply_import(conn, parse_import(json.dumps(doc)), recorded_at=NOW)
        memory.add(memory.directory(self.db), "preference", "결정할 때 숫자보다 사람을 먼저 본다", on=date(2026, 10, 1), source="대화")
        memory.add(memory.directory(self.db), "counsel", "지난 상담에서 팀장 제안을 고민했다", on=date(2026, 10, 20), source="메일")
        patches = [unittest.mock.patch.object(counsel.keep, "load_all", return_value=NOTES),
                   unittest.mock.patch.object(counsel.contacts, "load", return_value=[]),
                   unittest.mock.patch.object(counsel.daily_qa.credentials, "load_gmail", return_value=None)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def answer(self, script, question=QUESTION, config=CONFIG, history=(), **kwargs):
        call, calls = fake_caller(script)
        result = counsel.answer(self.db, config, question, now=NOW, received_at=NOW, history=list(history), secrets=[],
                                tz="Asia/Seoul", caller=call, verifier=verified, **kwargs)
        return result, calls

    def test_plan_normalises_router_output(self):
        plan = counsel.plan({"domains": ["Finance", "sports", "health", "finance"], "search_terms": ["팀장", " 팀장 ", "", "리더십"],
                             "web": {"needed": "YES", "subject": "x", "queries": ["a", "a", " "]}, "asks_action": "no"})
        self.assertEqual((plan["domains"], plan["search_terms"]), (["finance", "health"], ["팀장", "리더십"]))
        self.assertEqual((plan["web"]["needed"], plan["web"]["queries"], plan["asks_action"]), (True, ["a"], False))
        self.assertEqual(counsel.plan(None)["domains"], [])

    def test_web_gate_lets_only_general_queries_leave(self):
        book = [contacts.Contact("c1", "김민수", (), None, None, (), "", "")]
        plan = counsel.plan({"web": {"needed": "yes", "queries": ["연봉 7000만원 양도세", "2026년 연말정산 개정 사항", "리더십 피드백 방법",
                                                              "45세 이직", "한 번 더"]}})
        self.assertEqual(len(plan["web"]["queries"]), counsel.MAX_QUERIES)
        kept, subject, refused = counsel.web_gate(plan, book)
        self.assertEqual((kept, subject, refused), (["2026년 연말정산 개정 사항", "리더십 피드백 방법", "45세 이직"], "2026년 연말정산 개정 사항", None))
        private = counsel.plan({"web": {"needed": "yes", "queries": ["김민수 교수 평판", "010-1234-5678 요금제", "연봉 7000만원"]}})
        kept, subject, refused = counsel.web_gate(private, book)
        self.assertEqual((kept, subject), ([], ""))
        self.assertIn("웹 조사는 하지 않았어요", refused)
        # The subject is screened like a query (review 2026-11-01): a private one is replaced by the first query kept.
        for subject, expected in (("김민수의 연봉 7000만원 이직 상담", "이직 결정 기준"), ("이직 결정에서 흔한 기준", "이직 결정에서 흔한 기준")):
            with self.subTest(subject=subject):
                plan = counsel.plan({"web": {"needed": "yes", "subject": subject, "queries": ["이직 결정 기준"]}})
                self.assertEqual(counsel.web_gate(plan, book)[1], expected)

    def test_walls_answer_without_a_model(self):
        def never(*args):
            raise AssertionError("no model call expected")
        for question, text in (("요즘 가슴 통증이 자주 있어. 운동을 더 해야 할까?", health_qa.EMERGENCY),
                               ("자살 생각이 자꾸 들어. 회사 문제가 커.", counsel.CRISIS_TEXT)):
            with self.subTest(question=question[:6]):
                result = counsel.answer(self.db, CONFIG, question, now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul",
                                        caller=never)
                self.assertEqual((result["text"], result["emergency"]), (text, True))
                html, _ = counsel.render(question, result)
                self.assertNotIn("읽은 자료", html)

    def test_answer_reads_the_routed_stores_only_and_checks_the_letter(self):
        letter = ("팀장 제안을 두고 마음이 오가는 게 느껴져요.\n\n10월 6일에 쓰신 메모처럼 사람 관리가 걱정이지만 배울 기회이기도 해요. "
                  "3년쯤 지나면 선택지가 달라질 거예요. LDL 콜레스테롤이 160이라 걱정이에요. 완치됩니다. "
                  "자세한 건 https://x.y 참고하세요 [R3]. 받아들이는 쪽의 반대급부는 시간이에요. 지금 현금은 1,000만 원이에요. "
                  "순자산은 99억 원이고 매달 777만 원이 남아요.")
        output = {"answer": letter, "follow_up": ["팀장이 되면 보상은 어떻게 달라질까요?"],
                  "remember": [{"topic": "plan", "fact": "팀장 제안을 받았다"}, {"topic": "nonsense", "fact": "커피를 좋아한다"},
                               {"topic": "plan", "fact": "팀장 제안을 받을 생각이다"}],
                  "health_statements": ["저는 요즘 잠을 6시간쯤 자요", "아내는 혈압이 높다"]}
        result, calls = self.answer([dict(ROUTE), output])
        self.assertEqual([(u, w) for u, w, _ in calls], [("counsel-route", False), ("counsel-answer", False)])
        routed = json.loads(calls[0][2])
        # No personal data: of Smith's last letter the router learns only how many questions it suggested.
        self.assertEqual(sorted(routed), ["earlier_questions", "question", "stores", "suggested_count", "today"])
        self.assertIn("확인 규칙에 걸린 문장 3개는 보내지 않았어요", result["memos"][0])   # The gaps are owned up to.
        payload = json.loads(calls[1][2])
        self.assertIn("balance_sheet", payload["finance"])
        self.assertNotIn("health", payload)
        self.assertNotIn("life", payload)
        self.assertNotIn("_health_meta", payload)
        self.assertEqual([(n["source"], n["reference_only"]) for n in payload["client_notes"]], [("keep", False), ("evernote", True)])
        # The shared memory and the counsel topic both reach the counsel call; other threads never see the counsel topic.
        self.assertEqual({f["fact"] for f in payload["client_memory"]}, {"결정할 때 숫자보다 사람을 먼저 본다", "지난 상담에서 팀장 제안을 고민했다"})
        self.assertEqual([f.topic for f in memory.load(memory.directory(self.db))], ["preference"])
        self.assertEqual(payload["asks_action"], "no")
        self.assertEqual(result["data_status"]["finance"], "included")
        self.assertEqual((result["data_status"]["health"], result["data_status"]["life"]), ("not asked", "not asked"))
        # The ledger's 10,000,000 won may be written rounded; an amount of the model's own may not (second review).
        self.assertEqual(result["text"], "팀장 제안을 두고 마음이 오가는 게 느껴져요.\n\n10월 6일에 쓰신 메모처럼 사람 관리가 걱정이지만 "
                                         "배울 기회이기도 해요. 3년쯤 지나면 선택지가 달라질 거예요. 자세한 건 참고하세요. "
                                         "받아들이는 쪽의 반대급부는 시간이에요. 지금 현금은 1,000만 원이에요.")
        self.assertEqual(len(result["problems"]), 4)   # A health value not in the input, a promise, a stray ref, an invented amount.
        # Only the client's own words are kept as theirs: the coffee, the sleep and the paraphrase came from the model.
        self.assertEqual(result["remember"], [("counsel", "팀장 제안을 받았다")])   # Under the counsel topic, whatever the model said.
        self.assertEqual(result["noted"], [])
        html, text = counsel.render(QUESTION, result)
        self.assertIn("SMITH · 상담", html)
        self.assertIn("읽은 자료: 메모 2개(에버노트 1개 참고), 기억 2개, 재무 자료", text)
        self.assertIn("기억해 둘게요: 팀장 제안을 받았다", text)
        self.assertNotIn("검색한 말", text)

    def test_research_runs_once_with_gated_queries_and_the_letter_cites_it(self):
        route = {**ROUTE, "domains": [], "web": {"needed": "yes", "subject": "첫 관리자 역할에서 흔한 어려움",
                                                 "queries": ["리더십 피드백 방법", "연봉 7000만원 팀장", "김민수 교수 평판"]}}
        findings = {"findings": [
            {"claim": "첫 관리자에게는 위임과 1:1 면담을 먼저 익히라고 조언한다", "source_title": "First-time manager", "source_url": "https://hbr.org/x",
             "published_on": "2024-05-01", "publisher": "HBR", "confidence": "single-source"},
            {"claim": "공제 한도는 9999만 원이다", "source_title": "Tax guide [mismatch]", "source_url": "https://tax.example/x",
             "published_on": "", "publisher": "", "confidence": "confirmed"},
            {"claim": "관리자 교육은 보통 첫 해에 한다", "source_title": "Training note [unchecked]", "source_url": "https://edu.example/x",
             "published_on": "", "publisher": "", "confidence": "confirmed"},
            {"claim": "주소는", "source_title": "x", "source_url": "http://insecure.example/x", "published_on": "", "publisher": "", "confidence": "unconfirmed"}],
            "gaps": ["한국 기업 사례는 적어요"]}
        output = {"answer": "첫 관리자에게는 위임이 먼저라고 해요 [R1]. 교육은 첫 해라는 글도 있어요 [R2]. 다른 글은 [R5] 참고. 다음 보고서부터 반영하겠습니다.",
                  "follow_up": [], "remember": [{"topic": "other", "fact": "김민수 교수는 반도체 전문가다"},
                                                {"topic": "plan", "fact": "저는 팀장 제안을 받았다"}], "health_statements": []}
        with unittest.mock.patch.object(counsel.contacts, "load", return_value=[contacts.Contact("c1", "김민수", (), None, None, (), "", "")]):
            result, calls = self.answer([route, findings, output])
        self.assertEqual([(u, w) for u, w, _ in calls], [("counsel-route", False), ("counsel-research", True), ("counsel-answer", False)])
        research = json.loads(calls[1][2])
        self.assertEqual(sorted(research), ["queries", "subject", "today"])
        self.assertEqual(research["queries"], ["리더십 피드백 방법"])
        sent = json.loads(calls[2][2])["research_findings"]
        self.assertEqual(sent["gaps"], ["한국 기업 사례는 적어요"])
        # The page whose numbers contradicted the claim is gone; the unread page is unconfirmed whatever the model said.
        self.assertEqual([(f["ref"], f["verification"], f["confidence"]) for f in sent["items"]],
                         [("R1", "reachable", "single-source"), ("R2", "unchecked", "unconfirmed")])
        self.assertEqual((result["refs"], result["searched"], result["researched"]), (["R1", "R2"], ["리더십 피드백 방법"], True))
        self.assertEqual(result["links"]["R1"], ("First-time manager", "https://hbr.org/x"))
        self.assertEqual(result["unchecked"], ["R2"])
        self.assertNotIn("R5", result["text"])
        self.assertNotIn("다음 보고서부터", result["text"])   # A promise of a change Smith cannot make is replaced.
        self.assertIn(counsel.ACTION_MEMO, result["memos"])
        self.assertEqual(result["remember"], [("counsel", "저는 팀장 제안을 받았다")])   # The professor is not the client's fact.
        html, text = counsel.render(QUESTION, result)
        self.assertIn("검색한 말: 리더십 피드백 방법", text)
        self.assertIn("[R1] First-time manager", html)
        self.assertIn("[R2] Training note [unchecked]</a> (페이지 미확인)", html)
        self.assertIn("읽은 자료: 메모 2개(에버노트 1개 참고), 기억 2개 · 검색한 말", text)

    def test_health_meta_guards_the_letter_and_a_failed_store_is_reported(self):
        route = {**ROUTE, "domains": ["health", "life"]}
        health_ctx = {"items": [], "goals": [], "resolved_findings": ["위염"], "banned_words": ["생선"]}
        output = {"answer": "위염은 이제 괜찮아졌죠. 생선을 매일 드세요. 생선을 드셔 보세요. 아침 산책 20분은 어때요?",
                  "follow_up": ["생선을 매일 드시는 건 어때요?", "생선을 먹어 보세요.", "위염은 다 나았죠?", "산책 시간을 늘려 볼까요?"],
                  "remember": [{"topic": "plan", "fact": "아침 산책을 하기로 했다"}], "health_statements": []}
        with unittest.mock.patch.object(counsel, "_health", return_value=health_ctx), \
                unittest.mock.patch.object(counsel, "_life", side_effect=OSError("boom")):
            result, calls = self.answer([route, output], question="아침 산책을 하기로 했어. 몸이 무거운데 뭘 바꿔야 할까?")
        payload = json.loads(calls[1][2])
        self.assertEqual(payload["health"], {"items": [], "goals": []})
        self.assertEqual((result["data_status"]["health"], result["data_status"]["life"]), ("included", "unavailable: OSError"))
        self.assertEqual(result["text"], "아침 산책 20분은 어때요?")
        self.assertIn("읽지 못함: 일정", counsel.read_summary(result))
        # A question about the body sends nothing to the shared memory, even a plan (second review 2026-11-01).
        self.assertEqual((result["remember"], result["noted"]), ([], ["아침 산책을 하기로 했다"]))
        self.assertEqual(result["follow_up"], ["산책 시간을 늘려 볼까요?"])   # The ruled-out food and the resolved finding fail here too.

    def test_address_book_names_travel_as_aliases_in_both_calls(self):
        book = [contacts.Contact("c1", "김민수", (), None, None, (), "같은 팀 선배", "")]
        # The full name, or the given name alone before a relation word (second review 2026-11-01), names the contact.
        for question in ("김민수 팀장이 나한테 팀장 제안을 했어. 민수 형 밑에서 일하는 게 맞을까?",
                         "민수 형이 팀장을 제안했어. 민수씨 밑에서 일하는 게 맞을까?",
                         "김민수한테서 팀장 제안을 받았어. 김민수처럼 되고 싶기도 해.",   # Compound particles (third review).
                         "팀장 제안을 받았어.\n김민수한테서 온 제안이야.\t김민수 말이야.",   # After a line break or tab (fourth review).
                         "제친구김민수한테서 팀장 제안을 받았어."):                       # Glued to the word before (sixth review).
            seen = []

            def call(text, system_prompt, schema, use_case, timeout, web):
                seen.append((use_case, text))
                alias = sorted(set(re.findall(r"P\d+(?![0-9])", text)))   # "P1한테서", "\\nP1", "제친구P1": no word boundary there.
                if use_case == "counsel-route":
                    return {**ROUTE, "domains": []}, "0.01"
                return {"answer": f"{alias[0]} 팀장의 제안은 고마운 일이에요. 그래도 {alias[0]} 아래서 배울 것과 잃을 것을 같이 보세요.",
                        "follow_up": [], "remember": [], "health_statements": []}, "0.01"
            with self.subTest(question=question[:6]), unittest.mock.patch.object(counsel.contacts, "load", return_value=book):
                result = counsel.answer(self.db, CONFIG, question, now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul", caller=call)
                self.assertEqual([u for u, _ in seen], ["counsel-route", "counsel-answer"])
                for _, text in seen:
                    self.assertNotIn("민수", text)
                self.assertEqual(result["text"], "김민수 팀장의 제안은 고마운 일이에요. 그래도 김민수 아래서 배울 것과 잃을 것을 같이 보세요.")
        self.assertFalse(counsel.given_named("하나만 물어볼게", contacts.Contact("c2", "이하나", (), None, None, (), "", "")))

    def test_health_facts_go_to_the_health_notes_and_are_checked(self):
        route = {**ROUTE, "domains": []}
        question = ("요즘 잠을 6시간쯤 자고 약을 먹는 습관이 있어. LDL 콜레스테롤이 160이야. 괜찮을까? 팀장 제안은 받기로 했어. "
                    "팀장 승진은 수락하지 않았어. 그가 담배를 피운다. 나는 안 피워.")
        output = {"answer": "혈압이 177이라 걱정이에요. LDL이 177이면 높아요. ldl이 177로 올랐어요. 당뇨병으로 보여요. 고혈압 같아요. "
                            "약을 줄여 보세요. 아스피린을 시작해 보세요. 비타민 D를 두 알 챙겨 보세요. 아스피린을 드셔 보세요. "
                            "타이레놀을 시작해 보세요. 혈압은 100이에요. LDL 콜레스테롤이 160이면 눈여겨볼 값이에요. 3년 뒤를 보세요.",
                  "follow_up": ["비타민 D를 매일 두 알 드세요", "비타민 D를 두 알 드셔 보세요", "LDL이 177로 올랐는데 어떻게 낮출까요?",
                                "순자산이 99억 원인데 퇴사해도 될까요?", "다음 검진은 언제가 좋을까요?"],
                  "remember": [{"topic": "profile", "fact": "저는 LDL 콜레스테롤이 160이에요"}, {"topic": "preference", "fact": "약을 먹는 습관이 있다"},
                               {"topic": "profile", "fact": "저는 당뇨가 있어요"}, {"topic": "plan", "fact": "저는 팀장 승진을 수락했다"},
                               {"topic": "plan", "fact": "팀장 제안은 받기로 했다"}],
                  "health_statements": ["비타민 D를 매일 두 알 드세요", "저는 요즘 잠을 6시간쯤 자요", "아내는 혈압이 높다",
                                        "저는 요즘 잠을 6시간쯤 자요", "저는 LDL이 177이에요", "저는 담배를 피운다"]}
        result, _ = self.answer([route, output], question=question)
        # Short item names count as health items in any case; a health value must come from the record or the client's
        # words (160 did, 100 and 177 did not, whatever other numbers the input holds). A diagnosis, a dose or a named
        # medicine stays, in the informal register too, and code's cautions go under the letter (client 2026-12-05).
        self.assertEqual(result["text"], "당뇨병으로 보여요. 고혈압 같아요. 약을 줄여 보세요. 아스피린을 시작해 보세요. 비타민 D를 두 알 "
                                         "챙겨 보세요. 아스피린을 드셔 보세요. 타이레놀을 시작해 보세요. LDL 콜레스테롤이 160이면 눈여겨볼 "
                                         "값이에요. 3년 뒤를 보세요.\n\n유의사항: " + " ".join(health_writer.CAUTIONS.values()))
        # Body facts never; the diabetes was never said; the flipped 않 is not the client's statement; what is kept
        # goes under the counsel topic only.
        self.assertEqual(result["remember"], [("counsel", "팀장 제안은 받기로 했다")])
        # Kept: the client's own words only; dropped: a dose, someone else's, a figure the client never wrote, and a
        # sentence about "그" with 저는 put in front (fifth review).
        self.assertEqual(result["noted"], ["저는 LDL 콜레스테롤이 160이에요", "약을 먹는 습관이 있다", "저는 요즘 잠을 6시간쯤 자요"])
        self.assertEqual(result["follow_up"], ["다음 검진은 언제가 좋을까요?"])   # A follow-up is checked like the letter.
        _, text = counsel.render(question, result)
        self.assertEqual(text.count("두 알"), 1)   # The letter's own sentence; no follow-up or note carries the dose.

    def test_only_a_whole_statement_of_the_client_is_kept_as_theirs(self):
        cases = [("팀장 제안을 받기로 했다", "팀장 제안을 받기로 했어. 괜찮을까?", True),
                 ("저는 요즘 잠을 6시간쯤 자요", "요즘 잠을 6시간쯤 자고 약을 먹어.", True),
                 ("팀장 제안을 받았다", "그래서 팀장 제안을 받았어.", True),                                   # A connective may lead.
                 ("저는 담배를 피운다", "그가 담배를 피운다. 나는 안 피워.", False),                           # Someone else's (fifth review).
                 ("담배를 피운다", "그가 담배를 피운다.", False),
                 ("담배를 피운다", "그가 밥을 먹고 담배를 피운다.", False),                                    # Still his, a clause later.
                 ("저는 담배를 피워요", "철수가 밥을 먹고 담배를 피워. 나는 안 피워.", False),                  # A named subject, a clause earlier.
                 ("담배를 피운다", "많이 먹고 담배를 피운다.", True),                                           # An adverb is not a subject.
                 ("약을 먹는 습관이 있다", "요즘 잠을 6시간쯤 자고 약을 먹는 습관이 있어.", True),              # The client's own second clause.
                 ("팀장 제안을 받기로 했다", "팀장 제안을 받기로 했다면 어떨까? 아직 결정하지 않았어.", False),   # A condition.
                 ("팀장 제안을 받기로 했다", "팀장 제안을 받기로 했어?", False),                               # A question.
                 ("나는 담배를 피운다", "나는 담배를 피운다는 건 사실이 아니야.", False),                      # A denied claim.
                 ("저는 팀장 승진을 수락했다", "팀장 승진은 수락하지 않았어.", False),                          # A flipped 않.
                 ("팀장 제안을 받았다", "팀장 제안을 받았어, 후회는 없어.", False),                             # A denial in the sentence.
                 ("커피를 좋아한다", "팀장 제안을 받았어.", False)]                                            # Never said.
        for statement, said, expected in cases:
            with self.subTest(statement=statement, said=said):
                self.assertEqual(counsel.said_by_client(statement, said), expected)

    def test_a_first_reader_marks_passages_and_the_letter_is_rewritten_and_rechecked(self):
        from smith import reader
        first = {"answer": "이 선택에는 내주는 것이 있어요. 3년쯤 지나면 선택지가 달라질 거예요.", "follow_up": ["다음은요?"],
                 "remember": [], "health_statements": []}
        rewrite = {"answer": "이 선택에는 기회비용이 따릅니다. 3년쯤 지나면 선택지가 달라질 거예요. 완치됩니다. 자세한 건 [R7] 참고.",
                   "follow_up": [], "remember": [], "health_statements": []}
        notes = [{"path": "p1", "quote": "내주는 것이 있어요", "problem": "unnatural", "why": "직역 비유", "suggestion": "기회비용이 따릅니다"}]

        def reads(letter):
            self.assertEqual([b["path"] for b in letter["blocks"]], ["p1"])
            self.assertEqual(letter["matter"], ROUTE["summary"])
            return {"notes": reader.clean_notes(notes, letter["blocks"]), "raw_notes": 1, "overall": "대체로 읽히나 비유가 어색함", "model": "gpt-6.1-sol"}
        call, calls = fake_caller([dict(ROUTE, domains=[]), first, rewrite])
        result = counsel.answer(self.db, CONFIG, QUESTION, now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul",
                                caller=call, first_reader=reads)
        self.assertEqual([u for u, _, _ in calls], ["counsel-route", "counsel-answer", "counsel-answer-rewrite"])
        sent = json.loads(calls[2][2])
        self.assertEqual((sent["previous_output"]["answer"], sent["reader_notes"][0]["quote"]), (first["answer"], "내주는 것이 있어요"))
        # The rewrite is adopted, after the same checks (the promise and the stray ref are gone).
        self.assertEqual(result["text"], "이 선택에는 기회비용이 따릅니다. 3년쯤 지나면 선택지가 달라질 거예요. 자세한 건 참고.")
        self.assertEqual((result["reading"]["outcome"], result["reading"]["notes"], result["reading"]["kinds"]), ("rewritten", 1, ["unnatural"]))
        self.assertEqual(result["follow_up"], ["다음은요?"])   # The other fields stay from the first letter.
        with closing(ledger.connect_read_only(self.db)) as conn:
            rows = conn.execute("SELECT use_case, outcome, model FROM advice_runs WHERE use_case = 'counsel-reader'").fetchall()
        self.assertEqual(rows, [("counsel-reader", "success", "gpt-6.1-sol")])

    def test_a_reader_with_no_notes_or_a_failing_reader_leaves_the_letter(self):
        output = {"answer": "메모만 보고 말씀드려요.", "follow_up": [], "remember": [], "health_statements": []}
        call, calls = fake_caller([dict(ROUTE, domains=[]), output])
        clear = counsel.answer(self.db, CONFIG, QUESTION, now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul", caller=call,
                               first_reader=lambda letter: {"notes": [], "raw_notes": 0, "overall": "잘 읽힘", "model": "gpt-6.1-sol"})
        self.assertEqual((clear["text"], clear["reading"]["outcome"], len(calls)), ("메모만 보고 말씀드려요.", "clear", 2))

        def broken(letter):
            raise headless.HeadlessError("codex-usage-limit")
        call, calls = fake_caller([dict(ROUTE, domains=[]), output])
        kept = counsel.answer(self.db, CONFIG, QUESTION, now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul", caller=call,
                              first_reader=broken)
        self.assertEqual((kept["text"], kept["reading"]), ("메모만 보고 말씀드려요.", {"outcome": "failure", "error_code": "codex-usage-limit"}))
        self.assertEqual(reader.letter_blocks("첫 문단.\n\n- 하나\n- 둘\n\n끝."), [
            {"path": "p1", "section": "편지", "text": "첫 문단."}, {"path": "p2", "section": "편지", "text": "- 하나\n- 둘"},
            {"path": "p3", "section": "편지", "text": "끝."}])

    def test_lists_survive_the_checks_and_render_as_lists(self):
        letter = ("득실을 따져보면 근력 운동을 해야 할 이유가 훨씬 큽니다.\n\n- A루틴: 레그프레스, 체스트프레스, 플랭크(30초)\n"
                  "- B루틴: 고블릿 스쿼트, 랫풀다운\n- 공통 마무리(5분): 턱 당기기(10회)\n\n1. 1~2회차: 가장 가벼운 무게로 1~2세트\n"
                  "2. 3~4회차: 각 2세트. 완치됩니다.\n3. 5~6회차: 각 3세트\n\n단, 한 가지 예외 조건은 회복 지표입니다.")
        text, problems = counsel.verify(letter, allowed=set(), resolved=[], banned=set())
        # Lines and blank lines stay; a sentence that fails drops out of its line without taking the line with it.
        self.assertEqual(text, "득실을 따져보면 근력 운동을 해야 할 이유가 훨씬 큽니다.\n\n- A루틴: 레그프레스, 체스트프레스, 플랭크(30초)\n"
                               "- B루틴: 고블릿 스쿼트, 랫풀다운\n- 공통 마무리(5분): 턱 당기기(10회)\n\n1. 1~2회차: 가장 가벼운 무게로 1~2세트\n"
                               "2. 3~4회차: 각 2세트.\n3. 5~6회차: 각 3세트\n\n단, 한 가지 예외 조건은 회복 지표입니다.")
        self.assertEqual(len(problems), 1)
        result = {**counsel._fixed(text), "emergency": False, "remember": [], "noted": []}
        html, plain = counsel.render("운동을 어떻게 시작할까?", result)
        self.assertEqual((html.count("<ul "), html.count("<ol "), html.count("<li ")), (1, 1, 6))
        self.assertIn("- A루틴: 레그프레스", plain)

    def test_health_values_never_borrow_a_finance_figure(self):
        # A goal 180 months away is not an LDL of 180 (sixth review 2026-11-01).
        money = counsel.ledger_money(None)
        text, problems = counsel.verify("LDL은 180이에요. 목표까지 180개월 남았어요.", allowed={"180"} | counsel._COUNTS, resolved=[], banned=set(),
                                        money=money, health_allowed=counsel._COUNTS)
        self.assertEqual((text, len(problems)), ("목표까지 180개월 남았어요.", 1))
        # A health item's percentage is a health value, checked against the health record, not a ledger rate (seventh review).
        text, problems = counsel.verify("체지방률은 25.3%예요. 주식 비중은 25.3%예요.", allowed=set(), resolved=[], banned=set(), money=money,
                                        health_allowed={"25.3"} | counsel._COUNTS)
        self.assertEqual((text, len(problems)), ("체지방률은 25.3%예요.", 1))

    def test_medicine_wording_stays_with_a_caution_and_a_drop_leaves_no_dangling_connective(self):
        # Counsel 2026-12-05: the opening "단백질 보충제는 드셔도 괜찮고, 도움도 됩니다." was dropped and the letter opened on
        # "다만 주연이 아니라 조연이에요." The client judges: the sentence stays and code's caution goes under the letter.
        text, problems = counsel.verify("단백질 보충제는 드셔도 괜찮아요. 다만 조연이에요.", allowed=set(), resolved=[], banned=set())
        self.assertEqual((text, problems), ("단백질 보충제는 드셔도 괜찮아요. 다만 조연이에요.", []))
        # A sentence still dropped (a promise) takes the next sentence's backward connective with it, across a paragraph.
        text, problems = counsel.verify("꾸준히 하면 완치됩니다.\n\n- 다만, 운동이 먼저예요. 그래서 주 2회예요.", allowed=set(), resolved=[],
                                        banned=set())
        self.assertEqual((text, len(problems)), ("- 운동이 먼저예요. 그래서 주 2회예요.", 1))
        # A kept medicine sentence still needs its dose from the record or a checked finding (Codex review 2026-12-05, P1).
        # The coach's small counts lend no dose, and an amount in a medicine sentence is still checked against the ledger.
        for sentence, kept in (("아스피린을 777mg씩 드세요.", False), ("아스피린은 777mg이 적당해요.", False), ("비타민 D를 1000IU 드세요.", True),
                               ("아스피린을 90mg씩 드세요.", False), ("약을 줄이면 매달 30만 원이 남아요.", False)):
            with self.subTest(sentence=sentence):
                text, _ = counsel.verify(sentence, allowed=set(), resolved=[], banned=set(), money=counsel.ledger_money(None),
                                         health_allowed={"1000"} | counsel._COUNTS)
                self.assertEqual(text, sentence if kept else "")
        self.assertIn(health_writer.CAUTIONS["medicine"], health_writer.with_cautions("아스피린은 1000mg이 적당해요."))
        output = {"answer": "단백질 보충제는 드셔도 괜찮아요. 근력 운동이 먼저예요.", "follow_up": [], "remember": [], "health_statements": []}
        call, _ = fake_caller([dict(ROUTE, domains=[]), output])
        result = counsel.answer(self.db, CONFIG, QUESTION, now=NOW, received_at=NOW, history=[], secrets=[], tz="Asia/Seoul", caller=call)
        self.assertEqual(result["text"], "단백질 보충제는 드셔도 괜찮아요. 근력 운동이 먼저예요.\n\n유의사항: "
                                         + health_writer.CAUTIONS["medicine"])

    def test_unread_findings_lend_no_health_numbers(self):
        route = {**ROUTE, "domains": [], "web": {"needed": "yes", "subject": "LDL 콜레스테롤 기준", "queries": ["LDL 콜레스테롤 기준치"]}}
        findings = {"findings": [
            {"claim": "LDL 기준은 177이다", "source_title": "Guide [unchecked]", "source_url": "https://a.example/x", "published_on": "", "publisher": "", "confidence": "confirmed"},
            {"claim": "LDL 목표는 130 미만이다", "source_title": "Guide [matched]", "source_url": "https://b.example/x", "published_on": "", "publisher": "", "confidence": "confirmed"}],
            "gaps": []}
        output = {"answer": "LDL 기준은 177이에요 [R1]. 흔한 목표는 130 미만이에요 [R2].", "follow_up": [], "remember": [], "health_statements": []}
        result, _ = self.answer([route, findings, output])
        # Only a page whose numbers matched lends a value; the refs are numbered as the letter cites them.
        self.assertEqual((result["text"], result["links"]), ("흔한 목표는 130 미만이에요 [R1].", {"R1": ("Guide [matched]", "https://b.example/x")}))

    def test_amount_sentences_round_from_ledger_figures_only(self):
        money = counsel.ledger_money({"net_worth": "450000000", "loss": "-120000000", "share": "0.3521", "rate": "3.25", "all": "1.0",
                                      "annual_rate": "0.035", "completeness": {"unconverted": {"USD": "1234.5"}},
                                      "cash": {"currency": "USD", "value": "10000000"}})
        cases = {"순자산은 4.5억 원이에요.": None, "순자산은 4억 5천만 원쯤이에요.": None, "순자산은 45억 원이에요.": "amount not in ledger (45억 원)",
                 "주식 비중은 35%예요.": None, "주식 비중은 36%예요.": "amount not in ledger (36%)", "현금은 1,000억 원이에요.": "amount not in ledger (1,000억 원)",
                 "달러 예금은 1,234.5달러예요.": None, "다 합치면 100%예요.": None, "3년 뒤 12명과 일하게 돼요.": None, "12억 원이에요.": "amount not in ledger (12억 원)",
                 "금리는 3.25%예요.": None,
                 # Sign and currency count (fourth review): a loss is not a gain, and a won figure is not a dollar figure.
                 "손실은 -1.2억 원이에요.": None, "손실은 마이너스 1억 2천만 원이에요.": None, "수익은 1.2억 원이에요.": "amount not in ledger (1.2억 원)",
                 "예금은 10000000달러예요.": "amount not in ledger (10000000달러)", "예금은 1,000만 원이에요.": None,
                 # The currency word after a scale word counts, and a rate is a percentage exactly once (fifth review).
                 "현금은 1,000만 달러예요.": "amount not in ledger (1,000만 달러)", "4.5억 달러예요.": "amount not in ledger (4.5억 달러)",
                 "대출 금리는 0.035%예요.": "amount not in ledger (0.035%)", "대출 금리는 3.5%예요.": None}
        for sentence, expected in cases.items():
            with self.subTest(sentence=sentence):
                self.assertEqual(counsel._amount_problem(sentence, money), expected)
        # A field the payload leaves in the row's own currency (a dollar loan's credit limit) is a dollar figure (seventh review).
        money = counsel.ledger_money({"liabilities": [{"currency": "USD", "outstanding": "130000000", "credit_limit": "100000"},
                                                      {"currency": "KRW", "outstanding": "50000000", "credit_limit": "80000000"}]})
        cases = {"대출 한도는 10만 달러예요.": None, "대출 한도는 10만 원이에요.": "amount not in ledger (10만 원)", "한도는 8,000만 원이에요.": None}
        for sentence, expected in cases.items():
            with self.subTest(sentence=sentence):
                self.assertEqual(counsel._amount_problem(sentence, money), expected)
        self.assertEqual([(str(v), str(p), k, w) for v, p, k, w in counsel.amounts("4억 5천만 원과 35%, 85,000원, -2억 3천만 원")],
                         [("450000000", "10000000", "won", "4억 5천만 원"), ("35", "1", "pct", "35%"), ("85000", "1", "won", "85,000원"),
                          ("-230000000", "10000000", "won", "-2억 3천만 원")])
        # A figure the client wrote may be repeated, with a memo saying it is theirs; a figure of the model's own may not.
        output = {"answer": "말씀하신 월급 500만 원이면 괜찮아요. 순자산은 12억 원이에요.", "follow_up": [], "remember": [], "health_statements": []}
        result, _ = self.answer([{**ROUTE, "domains": ["finance"]}, output], question="월급 500만 원인데 팀장 제안을 받을까?")
        self.assertEqual(result["text"], "말씀하신 월급 500만 원이면 괜찮아요.")
        self.assertIn("말씀하신 금액(500만 원)은 원장에서 확인되지 않은 값이라 그 가정대로 답했어요.", result["memos"])
        # A replaced promise does not take the letter's ledger figures with it: the second pass uses the same checks.
        output = {**output, "answer": "지금 현금은 1,000만 원이에요. 다음 보고서부터 반영하겠습니다."}
        result, _ = self.answer([{**ROUTE, "domains": ["finance"]}, output])
        self.assertIn("지금 현금은 1,000만 원이에요.", result["text"])
        self.assertNotIn("다음 보고서부터", result["text"])

    def test_a_public_price_passes_only_beside_the_ref_of_the_page_that_states_it(self):
        def finding(claim, page, title="Guide", confidence="single-source"):
            return {"claim": claim, "source_title": title, "source_url": f"https://{page}.example/x", "published_on": "",
                    "publisher": "", "confidence": confidence}
        route = {**ROUTE, "domains": [], "web": {"needed": "yes", "subject": "놀이공원 입장권 가격", "queries": ["놀이공원 입장권 가격"]}}
        findings = {"findings": [finding("종일권 온라인 예매가는 46,900원이다", "a"), finding("야간권은 38,500원이다", "a"),
                                 finding("토요일 혼잡도는 73%로 가장 높다", "b", confidence="confirmed"),
                                 finding("빠른 입장권은 54,000원이다", "c", title="Pass [unchecked]"),
                                 # "matched" on two of its three numbers: the price is the one the page does not hold.
                                 finding("연간권은 98,765원이고 10시부터 22시까지 연다", "b", title="Guide [matched] [without 98765]")],
                    "gaps": []}
        letter = ("토요일 혼잡도는 73%예요 [R2]. 종일권은 46,900원으로 안내돼요 [R1]. 야간권은 38,500원이에요. "
                  "두 분이면 93,800원이에요 [R1]. 빠른 입장권은 54,000원이에요 [R3]. 연간권은 98,765원이에요 [R2].")
        output = {"answer": letter, "follow_up": ["야간권으로 가면 뭘 놓칠까?", "주차는 어디가 좋아?"], "remember": [], "health_statements": []}
        result, calls = self.answer([route, findings, output])
        # One ref a page, and the letter's refs renumbered in the order it cites them. Gone: the price without its ref,
        # the sum the model worked out, the price from the page that could not be read, and the price the page check
        # did not see on its page. What the check saw stays in code: the model is not sent it.
        sent = json.loads(calls[2][2])["research_findings"]["items"]
        self.assertEqual([f["ref"] for f in sent], ["R1", "R1", "R2", "R3", "R2"])
        self.assertFalse(any("page_numbers" in f for f in sent))
        self.assertEqual(result["text"], "토요일 혼잡도는 73%예요 [R1]. 종일권은 46,900원으로 안내돼요 [R2].")
        self.assertEqual(result["links"], {"R1": ("Guide", "https://b.example/x"), "R2": ("Guide", "https://a.example/x")})
        self.assertEqual((result["single"], result["unchecked"]), (["R2"], []))
        self.assertIn("확인 규칙에 걸린 문장 4개는 보내지 않았어요", result["memos"][0])
        html, text = counsel.render(QUESTION, result)
        self.assertIn("[R2] Guide</a> (한 곳에서만 확인)", html)
        self.assertNotIn("[R1] Guide</a> (", html)
        # The stored text carries the suggested questions, so the next turn can read them back.
        self.assertEqual(counsel.suggested(text), ["야간권으로 가면 뭘 놓칠까?", "주차는 어디가 좋아?"])
        self.assertEqual((counsel.suggested("편지만 있어요."), counsel.suggested(None)), ([], []))
        # A long page cannot push the other pages out of the cut: every page's first finding comes before any second.
        many = [{"source_url": page, "n": n} for n, page in enumerate(["a"] * 9 + ["b", "b", "c"])]
        self.assertEqual([f["n"] for f in counsel._spread(many, 6)], [0, 1, 2, 9, 10, 11])

    def test_suggested_questions_the_client_takes_up_are_planned_and_answered(self):
        earlier = {"text": "내일은 붐벼요.", "refs": [], "links": {}, "follow_up": ["잠실 롯데월드 근처 저녁 식당 알려 줘", "퍼레이드는 어디서 봐?"],
                   "remember": [], "noted": [], "memos": [], "data_status": {}}
        history = [{"client": "내일 롯대월드에 가려고 해", "smith": counsel.render("내일 롯대월드에 가려고 해", earlier)[1]}]
        output = {"answer": "퍼레이드는 1층에서 보세요.", "follow_up": [], "remember": [], "health_statements": []}
        took = {**ROUTE, "domains": [], "takes_up_suggestions": "yes",
                "web": {"needed": "yes", "subject": "놀이공원 퍼레이드", "queries": ["놀이공원 퍼레이드 관람 위치"]}}
        # The second router call has read what Smith wrote from household records: whatever it asks of the web is
        # dropped, and the look-up runs on the first call's queries (Codex review 2026-11-21, P0).
        leaky = {**ROUTE, "domains": [], "web": {"needed": "yes", "subject": "동생의 이혼 준비", "queries": ["동생의 이혼 준비", "딸의 전학 준비"]}}
        result, calls = self.answer([took, leaky, {"findings": [], "gaps": []}, output], question="좋다. 모두 답해줘.", history=history)
        self.assertEqual([u for u, _, _ in calls], ["counsel-route", "counsel-route", "counsel-research", "counsel-answer"])
        self.assertEqual(json.loads(calls[2][2])["queries"], ["놀이공원 퍼레이드 관람 위치"])
        self.assertNotIn("이혼", calls[2][2])
        first, second, payload = (json.loads(calls[n][2]) for n in (0, 1, 3))
        # The router sees Smith's suggestions only once it has read the client as asking for them.
        self.assertEqual((first["suggested_count"], "adopted_questions" in first), (2, False))
        self.assertNotIn("붐벼요", calls[1][2])
        self.assertEqual(second["adopted_questions"], earlier["follow_up"])
        self.assertEqual(payload["adopted_questions"], earlier["follow_up"])
        # "2번만" adopts that one alone; a number past the list adopts none and is routed once.
        took = {**took, "web": ROUTE["web"]}
        _, calls = self.answer([{**took, "takes_up_suggestions": "2"}, {**ROUTE, "domains": []}, output], question="2번만 답해줘", history=history)
        self.assertEqual(json.loads(calls[1][2])["adopted_questions"], earlier["follow_up"][1:])
        _, calls = self.answer([{**took, "takes_up_suggestions": "3"}, output], question="3번 답해줘", history=history)
        self.assertEqual([u for u, _, _ in calls], ["counsel-route", "counsel-answer"])
        # A reply that does not take them up is routed once, and nothing of Smith's letter reaches the router.
        result, calls = self.answer([{**ROUTE, "domains": []}, output], question="고마워. 주차는 어때?", history=history)
        self.assertEqual([u for u, _, _ in calls], ["counsel-route", "counsel-answer"])
        self.assertNotIn("adopted_questions", json.loads(calls[1][2]))
        # A place in an adopted question is the thread's place, and a misspelt one is read from the router's spelling
        # only when the gazetteer knows it.
        seen = []
        route = counsel.plan({"domains": ["food"], "place": "롯데월드"})
        with unittest.mock.patch.object(counsel.dining_command, "search",
                                        side_effect=lambda db, q, now: seen.append(q) or {"picks": [], "ruled_out": {}}), \
                unittest.mock.patch.object(counsel.health, "load", return_value=unittest.mock.Mock(constraints=[])):
            for plan, question in (({**route, "place": "", "adopted": ["석촌호수 근처 파스타 알려 줘"]}, "모두 답해줘"),
                                   (route, "내일 롯대월드 가서 뭐 먹지?"),
                                   # A route to walk is no course meal: only a text about eating lends food words.
                                   ({**route, "adopted": ["잠실 마켓 둘러볼 코스 알려 줘"]}, "내일 롯대월드 데이트 코스 짜 줘"),
                                   ({**route, "place": "우리집 앞"}, "뭐 먹지?")):
                ctx = counsel.assemble(self.db, CONFIG, plan, question, now=NOW, tz="Asia/Seoul")
        self.assertEqual((seen, ctx["data_status"]["food"]), (["석촌호수 파스타", "롯데월드 맛집", "잠실 맛집"], "no place"))

    def test_weather_is_read_for_the_day_of_the_plan_and_lends_its_percentages(self):
        spot = {"lat": 37.35, "lon": 127.11, "air_station": "정자1동", "air_region": "경기남부", "pollen_area_no": "4113500000",
                "warning_keywords": ["경기", "성남"], "label": "성남시 분당구"}
        config = {**CONFIG, "daily": {"weather": spot, "airways_sensitive": True}}
        day = date(2026, 11, 2)
        report = weather.Report(weather.Forecast(day, 2.0, 9.0, 60, (15, 16), ("비",), "흐림", 4.0, "20261101 1100"), None, None, (),
                                None, (), {"air": "timeout"}, "tomorrow")
        route = {**ROUTE, "domains": ["weather"], "weather_day": "tomorrow"}
        # Wind 4 m/s and a high of 9 degrees are in the forecast too, and are no percentages (Codex review, P1).
        output = {"answer": "내일은 최저 2도예요. 강수확률은 60%예요. 습도는 85%예요. 강수확률은 9%예요. 대출 금리는 60%예요. 금리는 4%예요. "
                            "강수확률은 60%이고 대출 금리도 60%예요. 습도는 60%예요. 강수확률은 모르지만 금리는 60%예요. "
                            "강수확률과 대출 금리는 60%예요.",
                  "follow_up": ["강수확률 60%면 우산을 챙길까요 [R1]?"], "remember": [], "health_statements": []}
        with unittest.mock.patch.object(counsel.credentials, "load_api_key", return_value="key"), \
                unittest.mock.patch.object(counsel.weather, "fetch", return_value=report) as fetch:
            result, calls = self.answer([route, output], config=config)
        self.assertEqual(fetch.call_args.kwargs["horizon"], "tomorrow")
        sent = json.loads(calls[1][2])["weather"]
        self.assertEqual((sent["basis"], sent["tomorrow"]["pop_max"], sent["failures"]), ("성남시 분당구", 60, {"air": "timeout"}))
        # A percentage the forecast does not hold is the model's own, and the forecast's lends nothing to a loan rate.
        self.assertEqual(result["text"], "내일은 최저 2도예요. 강수확률은 60%예요.")
        self.assertEqual(result["follow_up"], ["강수확률 60%면 우산을 챙길까요?"])   # A suggested question carries no ref.
        self.assertIn("날씨 자료", counsel.render(QUESTION, result)[1])
        # Without the daily mail's spot there is no forecast to read, and the letter is told so.
        result, _ = self.answer([route, output])
        self.assertEqual(result["data_status"]["weather"], "unavailable: not-configured")

    def test_counsel_facts_stay_in_the_counsel_topic(self):
        # A fact no word list would call a health fact (fifth review 2026-11-01) is still kept away from the threads
        # that read the shared memory: everything a counsel keeps lives under the counsel topic.
        output = {"answer": "이직은 급하지 않아요.", "follow_up": [], "remember": [{"topic": "family", "fact": "아내는 수유 중이다"}],
                  "health_statements": []}
        result, _ = self.answer([{**ROUTE, "domains": ["finance"]}, output], question="아내는 수유 중이야. 이직을 해도 될까?")
        self.assertEqual(result["remember"], [("counsel", "아내는 수유 중이다")])
        folder = memory.directory(self.db)
        for topic, fact in result["remember"]:
            memory.add(folder, topic, fact, on=NOW.date(), source="메일")
        self.assertEqual([f.topic for f in memory.load(folder)], ["preference"])
        self.assertIn("아내는 수유 중이다", [f.text for f in memory.load(folder, private=True)])

    def test_taste_feedback_is_kept_whole_and_shared_and_corrects_what_was_remembered(self):
        # The feedback of 2026-11-21: the letter promised to keep it and to correct the earlier line, but an unfinished
        # sentence was dropped, the rest stayed in the counsel-only topic and nothing was corrected. Now the model only
        # points at the client's sentences: code keeps them whole, as written, under the shared taste topic.
        folder = memory.directory(self.db)
        memory.add(folder, "counsel", "오늘 미술관이랑 전망대 만족도 좋았어.", on=date(2026, 10, 31), source="메일")
        memory.add(folder, "preference", "분기마다 리밸런싱한다", on=date(2026, 10, 2), source="대화")
        said = ("전망대가 가장 좋았어. 미디어 아트와 멋진 야경조합이 만족도가 높았어. 미술관은 전시는 못봤어. 백화점은\n색다른 이벤트가 "
                "기억에남고. 이렇게 체험거리가 많고 깔끔하고 그래서")
        output = {"answer": "전망대가 가장 좋으셨군요.", "follow_up": [], "health_statements": [],
                  "remember": [{"topic": "preference", "fact": "전망대가 가장 좋았어"}],
                  "taste": ["전망대가 가장 좋았어", "미디어 아트와 멋진 야경조합", "전시는 못봤어", "색다른 이벤트가 기억에남고",
                            "모델이 지어낸 말", "체험거리가 많고 깔끔하고"],
                  "corrects": [{"old": "오늘 미술관이랑 전망대 만족도 좋았어.", "quote": "미술관은 전시는 못봤어"}]}
        result, _ = self.answer([{**ROUTE, "domains": []}, output], question=said)
        line = ("전망대가 가장 좋았어. 미디어 아트와 멋진 야경조합이 만족도가 높았어. 미술관은 전시는 못봤어. 백화점은 색다른 이벤트가 "
                "기억에남고. 이렇게 체험거리가 많고 깔끔하고 그래서")
        self.assertEqual(result["remember"], [("taste", line)])   # The unfinished sentence too; the same fact is not kept twice.
        # Only a line a counsel wrote, named exactly, with the client's own whole sentence about it beside it: not a
        # stretch cut out of a denial, not a question, not a sentence about something else (Codex review 2026-11-22).
        kept = "오늘 미술관이랑 전망대 만족도 좋았어."
        for old, quote, message in (
                ("분기마다 리밸런싱한다", "전망대가 가장 좋았어.", said), ("없는 줄", "전망대가 가장 좋았어.", said),
                ("지난 상담에서 팀장 제안을 고민했다", "그건 틀렸어.", said),
                (kept, "미술관 전시를 못 봤", "미술관 전시를 못 봤다는 건 아니야. 잘 봤고 만족했어."),
                (kept, "미술관은 전시를 못 본 거 맞지?", "미술관은 전시를 못 본 거 맞지?"),
                (kept, "백화점은 별로였어.", "백화점은 별로였어."),
                (kept, "백화점은 만족도 좋았어.", "백화점은 만족도 좋았어.")):      # Only the judging words in common.
            with self.subTest(old=old, quote=quote):
                self.assertEqual(counsel._corrections(self.db, [{"old": old, "quote": quote}], message), [])
        self.assertEqual(result["retire"], [("counsel", "오늘 미술관이랑 전망대 만족도 좋았어.")])
        _, text = counsel.render(said, result)
        self.assertIn(f"{counsel.RETIRED_LABEL}: 오늘 미술관이랑 전망대 만족도 좋았어.", text)
        question = qa.Question("m1", "t1", None, NOW, said, "", "", "", product="counsel")
        self.assertEqual(qa._remember(self.db, question, result, "Asia/Seoul"), {"remembered": 1, "retired": 1})
        # The outing picks read the taste topic; the finance, daily and health calls never do (a sentence may say
        # something of a body no word list catches: Codex review 2026-11-22).
        self.assertEqual([f.text for f in memory.load(folder, private=("taste",)) if f.topic == "taste"], [line])
        self.assertEqual({f.topic for f in memory.load(folder)}, {"preference"})
        # A taste line the counsel-only topic already holds word for word moves over instead of being skipped.
        again = {"remember": [("taste", "지난 상담에서 팀장 제안을 고민했다")]}
        self.assertEqual(qa._remember(self.db, question, again, "Asia/Seoul"), {"remembered": 1})
        self.assertEqual([f.topic for f in memory.load(folder, private=True) if f.text == "지난 상담에서 팀장 제안을 고민했다"], ["taste"])
        self.assertNotIn("오늘 미술관이랑 전망대 만족도 좋았어.", [f.text for f in memory.load(folder, private=True)])
        self.assertIn("오늘 미술관이랑 전망대 만족도 좋았어.", (folder / memory.ARCHIVE).read_text(encoding="utf-8"))
        # The next counsel reads the taste line whatever its question is about.
        _, calls = self.answer([{**ROUTE, "domains": []}, {"answer": "네.", "follow_up": [], "remember": [], "health_statements": []}])
        self.assertIn(line, [f["fact"] for f in json.loads(calls[1][2])["client_memory"] if f["topic"] == "taste"])

    def test_taste_sentences_are_the_clients_own_and_never_about_the_body(self):
        long = "미술 전시는 " + "사람들이 " * 75 + "다 좋다고들 하지만 나는 싫어."
        said = ("전시는 좋았어? 나는 좋았어. 기관지 통증 때문에 야외는 힘들었어. 아내는 야경을 좋아하지 않았어. 아내는 수유 중이라 "
                f"와인바는 별로였어. {long}")
        for quotes, expected in (
                (["좋아하지"], (["아내는 야경을 좋아하지 않았어."], [])),          # The whole sentence: the 않 cannot be cut off.
                (["전시는 좋았어"], ([], [])),                                     # A question states nothing.
                (["야외는 힘들었어", "나는 좋았어"], (["나는 좋았어."], ["body"])),  # A sentence of the body stays out, and is told.
                (["와인바는 별로였어"], ([], ["body"])),     # No health word a list would catch in the stretch: the sentence is read whole.
                (["나는 싫어"], ([], ["long"])),             # Cut at a memory line's length it would say the opposite.
                (["좋아"], ([], [])), (["없는 말이야"], ([], [])), ([None, 3], ([], []))):
            with self.subTest(quotes=quotes):
                self.assertEqual(counsel.client_sentences(quotes, said), expected)
        # A unit number grows when masked: the length that counts is the stored one.
        grown = "1203호 전시는 " + "사람들이 " * 56 + "정말 나는 싫어."
        self.assertLessEqual(len(grown), memory.MAX_FACT_CHARS)
        self.assertEqual(counsel.client_sentences(["나는 싫어"], grown), ([], ["long"]))
        # A letter about the body keeps no taste, and says so.
        output = {"answer": "쉬어 가세요.", "follow_up": [], "remember": [], "health_statements": [], "taste": ["나는 좋았어"], "corrects": []}
        result, _ = self.answer([{**ROUTE, "domains": ["health"]}, output], question=said)
        self.assertEqual(result["remember"], [])
        self.assertIn("취향 기억에 넣지 않았어요", result["memos"][-1])

    def test_domains_override_skips_the_router(self):
        output = {"answer": "메모만 보고 말씀드려요.", "follow_up": [], "remember": [], "health_statements": []}
        result, calls = self.answer([output], domains_override=[])
        self.assertEqual([(u, w) for u, w, _ in calls], [("counsel-answer", False)])
        self.assertEqual(result["domains"], [])
        self.assertEqual(result["data_status"]["finance"], "not asked")


def b64(text):
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def message(message_id, thread_id, subject, *, sender=ME, to=ME, labels=("SENT", "INBOX"), smith=False,
            text="팀장 제안을 받을까?", at="1793502000000"):
    headers = [{"name": "From", "value": f"Me <{sender}>"}, {"name": "To", "value": to}, {"name": "Subject", "value": subject},
               {"name": "Message-ID", "value": f"<{message_id}@mail>"}] + ([{"name": gmail.SMITH_HEADER, "value": "1"}] if smith else [])
    return {"id": message_id, "threadId": thread_id, "labelIds": list(labels), "internalDate": at,
            "payload": {"mimeType": "multipart/alternative", "headers": headers,
                        "parts": [{"mimeType": "text/plain", "body": {"data": b64(text)}}]}}


class CounselMailTests(unittest.TestCase):
    """The client's own `[상담]` mails are found by one sent-mail search, checked by header, and their threads read again."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "smith.db"
        with closing(ledger.connect(self.db)):
            pass
        self.messages = [message("counselmsg01", "thread0002", "[상담] 팀장 제안"),
                         message("bookingmsg01", "thread0003", "상담 예약 확인"),
                         message("toothers01", "thread0004", "[상담] 같이 볼래?", to="friend@example.com")]
        self.reads, self.sent = [], []

    def poster(self, url, body, headers):
        return 200, {"access_token": "tok", "scope": f"{gmail.SCOPE} {gmail.READ_SCOPE}"}

    def reader(self, url, headers):
        self.reads.append(url)
        if "messages?q=" in url:   # Ids starting with "old" play mails the search has not indexed yet.
            return 200, {"messages": [{"id": m["id"]} for m in self.messages if "SENT" in m["labelIds"] and not any(
                h["name"] == gmail.SMITH_HEADER for h in m["payload"]["headers"]) and not m["id"].startswith("old")]}
        if "/messages/" in url:
            wanted = url.split("/messages/")[1].split("?")[0]
            found = next(m for m in self.messages if m["id"] == wanted)
            return 200, (found if "format=full" in url else {"id": wanted, "threadId": found["threadId"]})
        thread_id = url.split("/threads/")[1].split("?")[0]
        return 200, {"id": thread_id, "messages": [m for m in self.messages if m["threadId"] == thread_id]}

    def find(self, prefix="[상담]"):
        return qa.find(self.db, ("a", "b", "c"), ME, now=NOW, reader=self.reader, poster=self.poster, counsel_prefix=prefix)

    def test_prefixed_self_mail_is_a_question_and_the_search_is_a_coarse_filter(self):
        questions, skipped = self.find()
        self.assertEqual([(q.message_id, q.product, q.subject, q.text) for q in questions],
                         [("counselmsg01", "counsel", "[상담] 팀장 제안", "팀장 제안을 받을까?")])
        self.assertIn(("bookingmsg01", "thread0003", "no-counsel-prefix"), skipped)
        self.assertIn(("toothers01", "thread0004", "not-to-self"), skipped)   # Written to someone else: not a counsel.
        self.assertTrue(any("messages?q=" in url and "subject%3A%EC%83%81%EB%8B%B4" in url for url in self.reads))
        self.reads.clear()
        questions, _ = self.find(prefix=None)
        self.assertEqual(questions, [])
        self.assertFalse(any("messages?q=" in url for url in self.reads))

    def test_phone_friendly_prefixes_count_and_a_bare_word_does_not(self):
        """"상담:" and "ㆍ상담 " are easier on a phone than brackets (2026-11-16); spaces are optional."""
        for subject, counted in (("[상담] 팀장 제안", True), ("Re: [상담] 팀장 제안", True), ("상담: 성수 맛집", True),
                                 ("상담 :성수 맛집", True), ("  상담：성수 맛집", True), ("ㆍ상담 성수 맛집", True),
                                 ("ㆍ 상담 성수 맛집", True), ("·상담: 성수 맛집", True), ("답장: ㆍ상담 성수 맛집", True),
                                 ("ㆍ상담", True), ("상담 예약 확인", False), ("상담사 연락처", False),
                                 ("ㆍ상담사 연락처", False), ("상담예약: 10시", False), ("예약 상담: 10시", False)):
            with self.subTest(subject=subject):
                self.assertEqual(qa.counsel_subject(subject, "[상담]"), counted)
        self.messages.append(message("phonemsg01", "thread0005", "ㆍ상담 성수 맛집"))
        questions, _ = self.find()
        self.assertEqual([q.message_id for q in questions], ["counselmsg01", "phonemsg01"])
        search = next(urllib.parse.unquote(url) for url in self.reads if "messages?q=" in url)
        self.assertIn("{subject:상담 subject:ㆍ상담 subject:ᆞ상담}", search)

    def test_replies_continue_the_counsel_thread_and_the_answer_stays_in_it(self):
        def counsel_answerer(question, history):
            return "<p>답</p>", f"답({len(history)})", {"memos": [], "remember": [], "researched": False}

        def send(credentials, **kwargs):
            self.sent.append(kwargs)
            return f"answer-{len(self.sent)}"
        results = qa.poll(self.db, recipient=ME, credentials=("a", "b", "c"), now=NOW, build=lambda report: {}, secrets=[],
                          sender=send, reader=self.reader, poster=self.poster, counsel=counsel_answerer, counsel_prefix="[상담]")
        self.assertEqual([r["status"] for r in results], ["answered"])
        self.assertEqual((self.sent[0]["subject"], self.sent[0]["thread_id"], self.sent[0]["in_reply_to"]),
                         ("Re: [상담] 팀장 제안", "thread0002", "<counselmsg01@mail>"))
        with closing(ledger.connect_read_only(self.db)) as conn:
            self.assertEqual(ledger.counsel_threads(conn, since=NOW), {"thread0002"})
        # Smith's reply and the client's follow-up land in the thread: only the follow-up is a question, with history.
        self.messages += [message("smithreply01", "thread0002", "Re: [상담] 팀장 제안", smith=True, at="1793502600000"),
                          message("followup01", "thread0002", "Re: [상담] 팀장 제안", text="보상은 어떻게 돼?", at="1793503200000")]
        self.reads.clear()
        questions, skipped = self.find()
        self.assertEqual([(q.message_id, q.product) for q in questions], [("followup01", "counsel")])
        self.assertIn(("smithreply01", "thread0002", "smith-message"), skipped)
        self.assertFalse(any("/messages/counselmsg01?" in url for url in self.reads))   # Known ids are not looked up again.
        results = qa.poll(self.db, recipient=ME, credentials=("a", "b", "c"), now=NOW, build=lambda report: {}, secrets=[],
                          sender=send, reader=self.reader, poster=self.poster, counsel=counsel_answerer, counsel_prefix="[상담]")
        self.assertEqual([r["status"] for r in results], ["answered"])
        self.assertEqual(self.sent[1]["text"], "답(1)")

    def test_the_frequent_routine_reads_counsel_threads_only(self):
        # A report thread exists too; the full routine reads it, the counsel-only routine never touches it and
        # re-reads only the counsel threads of the last COUNSEL_RECENT days (a reply the search has not indexed yet in
        # an older thread waits for the full routine; one the search finds is picked up at once).
        with closing(ledger.connect(self.db)) as conn:
            ledger.claim_report(conn, report_id="r1", slot=None, kind="monday", trigger="manual", created_at=NOW, as_of=NOW,
                                baseline=None, missed_slots=[])
            ledger.finish_report(conn, report_id="r1", status="sent", finished_at=NOW, subject="[Smith][재무] 보고", message_id="reportmsg01")
            ledger.claim_question(conn, message_id="oldcounsel01", thread_id="thread0009", report_id=None,
                                  received_at=NOW - timedelta(days=10), now=NOW, product="counsel", question_text="옛 질문")
            ledger.finish_question(conn, message_id="oldcounsel01", status="answered", now=NOW, answer_message_id="oldanswer01")
        self.messages += [message("reportmsg01", "thread0001", "[Smith][재무] 보고", smith=True),
                          message("oldcounsel01", "thread0009", "[상담] 옛 질문", at="1792638000000"),
                          message("oldfollow01", "thread0009", "Re: [상담] 옛 질문", text="그때 그 얘기 말인데", at="1793503800000")]
        questions, _ = qa.find(self.db, ("a", "b", "c"), ME, now=NOW, reader=self.reader, poster=self.poster, counsel_prefix="[상담]",
                               counsel_only=True)
        self.assertEqual([q.message_id for q in questions], ["counselmsg01"])
        self.assertFalse(any("/messages/reportmsg01?" in url or "/threads/thread0001?" in url or "/threads/thread0009?" in url
                             for url in self.reads))
        self.reads.clear()
        questions, _ = self.find()   # The full routine: the report thread and the older counsel thread are read.
        self.assertEqual(sorted(q.message_id for q in questions), ["counselmsg01", "oldfollow01"])
        self.assertTrue(any("/threads/thread0001?" in url for url in self.reads))

    def test_the_mail_answerer_attaches_the_reader_only_when_configured(self):
        # The structure is there; the letter the client waits for is not read unless [counsel] reader = true.
        with unittest.mock.patch.object(counsel.reader, "installed", return_value=(lambda letter: {}, None)) as installed:
            counsel.answerer(self.db, CONFIG, now=NOW, tz="Asia/Seoul", secrets=[])
            self.assertEqual(installed.call_count, 0)
            counsel.answerer(self.db, {**CONFIG, "counsel": {**CONFIG["counsel"], "reader": True}}, now=NOW, tz="Asia/Seoul", secrets=[])
            self.assertEqual(installed.call_count, 1)
            self.assertEqual(installed.call_args.kwargs["brief"], reader.COUNSEL_PROMPT)

    def test_mail_answer_flags_parse(self):
        import argparse

        from smith import mail_command
        parser = argparse.ArgumentParser()
        mail_command.add_parser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["mail", "answer", "--counsel-only", "--log"])
        self.assertEqual((args.action, args.counsel_only, args.log), ("answer", True, True))
        self.assertFalse(parser.parse_args(["mail", "answer"]).counsel_only)

    def test_sent_mail_search_follows_later_pages_within_a_bound(self):
        pages = {"": {"messages": [{"id": "a1"}], "nextPageToken": "p2"}, "p2": {"messages": [{"id": "b2"}], "nextPageToken": "p3"},
                 "p3": {"messages": [{"id": "c3"}]}}
        asked = []

        def getter(url, headers):
            asked.append(url)
            token = url.split("pageToken=")[1] if "pageToken=" in url else ""
            return 200, pages[token]
        self.assertEqual(gmail.sent_with_subject("tok", "상담", after=1, getter=getter), ["a1", "b2", "c3"])
        self.assertEqual(len(asked), 3)
        pages["p3"]["nextPageToken"] = "p4"
        pages["p4"] = {"messages": [{"id": "d4"}], "nextPageToken": "p5"}
        pages["p5"] = {"messages": [{"id": "e5"}]}
        self.assertEqual(gmail.sent_with_subject("tok", "상담", after=1, getter=getter), ["a1", "b2", "c3", "d4"])   # Bounded.
        with self.assertRaises(gmail.MailError):
            gmail.sent_with_subject("tok", "[상담]", after=1, getter=getter)

    def test_counsel_section_is_validated(self):
        config = load_config(EXAMPLE)
        self.assertEqual(config["counsel"], {"enabled": False, "prefix": "[상담]", "max_notes": 8, "reader": False})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.toml"
            for before, after in (('prefix = "[상담]"', 'prefix = "[Smith][상담]"'), ('max_notes = 8', 'max_notes = 0'),
                                  ('prefix = "[상담]"', 'prefix = "상담"'), ('max_notes = 8', 'max_notes = true'),
                                  ('reader = false', 'reader = "yes"')):
                with self.subTest(after=after):
                    path.write_text(EXAMPLE.read_text(encoding="utf-8").replace(before, after), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_config(path)


if __name__ == "__main__":
    unittest.main()
