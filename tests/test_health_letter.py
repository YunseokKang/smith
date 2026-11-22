"""The weekly health letter's assembly and rendering (FR-38, user review 2026-10-25): the topic rotation, the trend and
level words code computes, the goal dashboard with do/avoid lines, the activity estimate against the guideline, the
model payload's privacy, line charts, and a letter that stands without prose. Synthetic ledger."""
import unittest
from datetime import date
from decimal import Decimal

from smith import health, health_chart, health_html, health_letter

CONFIG = {"app": {"timezone": "Asia/Seoul"},
          "health": {"topics": ["vascular", "uric-weight", "nutrition-gut", "balance", "stomach-habits"], "goals": ["posture", "body_fat", "ldl"]}}
RAW = {
    "observations": [
        {"code": "ldl", "value": "118", "ref": "0~129", "on": "2021-09-06", "flag": "normal", "method": "direct", "source": "s p.1"},
        {"code": "ldl", "value": "152", "ref": "0~129", "on": "2026-07-07", "flag": "high", "method": "direct", "source": "s p.2"},
        {"code": "ldl", "value": "146", "ref": "0~129", "on": "2026-07-07", "flag": "high", "method": "calculated", "source": "s p.2"},
        {"code": "hdl", "value": "58", "ref": "60~", "on": "2026-07-07", "flag": "low", "source": "s p.2", "uncertain": True},
        {"code": "tg", "value": "140", "ref": "0~149", "on": "2025-06-27", "flag": "normal", "source": "s p.2"},
        {"code": "tg", "value": "120", "ref": "0~149", "on": "2026-07-07", "flag": "normal", "source": "s p.2"},
        {"code": "body_fat_pct", "value": "27.5", "ref": "10~20", "on": "2025-06-27", "flag": "high", "source": "s p.3"},
        {"code": "body_fat_pct", "value": "29.2", "ref": "10~20", "on": "2026-07-07", "flag": "high", "source": "s p.18"},
        {"code": "uric_acid", "value": "8.0", "ref": "3.0~8.2", "on": "2025-06-27", "flag": "attention", "source": "s p.2"},
        {"code": "uric_acid", "value": "7.9", "ref": "3.0~8.2", "on": "2026-07-07", "flag": "attention", "source": "s p.2"},
        {"code": "weight", "value": "59.3", "ref": "52.5~71.1", "on": "2025-06-27", "flag": "normal", "source": "s p.3"},
        {"code": "weight", "value": "61.6", "ref": "52.5~71.1", "on": "2026-07-07", "flag": "normal", "source": "s p.18"},
        {"code": "hbs_ab", "value": "음성", "on": "2026-07-07", "source": "s p.2"},
    ],
    "findings": [
        {"id": "carotid-2025", "area": "혈관", "summary": "우경동맥 두께 증가", "on": "2025-06-27", "track": "carotid-us",
         "follow_up_months": 30, "severity": "follow_up", "source": "s p.9", "recommendation": "2~3년 뒤 추적"},
        {"id": "lipids-2026", "area": "지질", "summary": "이상지질혈증 관리", "on": "2026-07-07", "track": "lipids", "severity": "follow_up",
         "source": "s p.4"},
        {"id": "egd-2025", "area": "위", "summary": "만성표재성위염", "on": "2025-06-27", "track": "egd", "severity": "note", "source": "s p.8"},
        {"id": "ecg-2026", "area": "심장", "summary": "심전도 정상", "on": "2026-07-07", "track": "ecg", "severity": "normal", "source": "s p.4"},
    ],
    "posture": [
        {"code": "forward_head_deg", "value": "30", "on": "2023-05-23", "device": "exbody 리포트 2023", "source": "r p.1"},
        {"code": "forward_head_deg", "value": "5", "on": "2024-06-30", "device": "exbody 화면", "source": "photo"},
        {"code": "forward_head_deg", "value": "7", "on": "2025-06-30", "device": "exbody 화면", "source": "photo"},
        {"code": "pelvic_tilt_deg", "value": "8", "on": "2025-06-30", "device": "exbody 화면", "source": "photo"},
        {"code": "overall_grade", "value": "6단계", "on": "2023-05-23", "device": "exbody 리포트 2023", "source": "r p.1"},
    ],
    "genetics": {"on": "2024-12-13", "types": ["혈중 지질 관리형"], "genetics": [
        {"trait": "중성지방 농도", "area": "건강관리", "grade": "높음", "risk_alleles": 18, "alleles_total": 20, "korean_mean": 14.7, "source": "g p.9"},
        {"trait": "요산치", "area": "건강관리", "grade": "주의", "source": "g p.11"},
        {"trait": "비타민 D 농도", "area": "영양소", "grade": "보통", "source": "g p.30"}]},
    "regimen": [{"name": "탈모약", "ingredient": "dutasteride", "frequency": "weekly", "since": "2018-06"}],
    "routine": [{"activity": "테니스", "per_week": 2, "minutes": "30~40"}, {"activity": "회사 헬스장(스트레칭·요가 위주)", "per_week": "1~2", "minutes": "30~40"},
                {"activity": "산책·조깅", "per_week": "1~2", "minutes": "30~40"}],
}
SUNDAY = date(2026, 11, 1)   # ISO week 44.


class LetterTests(unittest.TestCase):
    def setUp(self):
        self.ledger = health.parse(RAW)

    def test_rotation_brings_a_goal_topic_back_every_other_week(self):
        weeks = [health_letter.topic_for(CONFIG, SUNDAY.replace(day=d)) for d in (1, 8, 15, 22, 29)]
        goal_topics = {"vascular", "uric-weight", "balance"}
        kinds = [t in goal_topics for t in weeks]
        self.assertEqual(kinds, [kinds[0], not kinds[0], kinds[0], not kinds[0], kinds[0]])   # Alternating, deterministic.
        self.assertEqual(health_letter.topic_for(CONFIG, SUNDAY), health_letter.topic_for(CONFIG, SUNDAY))
        no_goals = {"health": {"topics": ["balance", "vascular"]}}
        self.assertIn(health_letter.topic_for(no_goals, SUNDAY), ("balance", "vascular"))
        self.assertEqual(health_letter.period(SUNDAY).week_key, "2026-W44")
        self.assertEqual(health_letter.period(SUNDAY).week_start, date(2026, 10, 26))

    def test_trend_and_level_words_come_from_code(self):
        status = {i["code"]: i for i in health_letter.assemble(self.ledger, CONFIG, day=SUNDAY, today=SUNDAY, topic="vascular")["items"]}
        self.assertEqual((status["ldl"]["trend"], status["ldl"]["level"], status["ldl"]["latest"]["text"]), ("worsening", "out", "152"))
        self.assertEqual((status["tg"]["trend"], status["tg"]["level"]), ("improving", "normal"))     # Down is better.
        self.assertEqual((status["hdl"]["trend"], status["hdl"]["level"]), ("single", "out"))
        weight = health_letter.item_status(self.ledger, "weight")
        self.assertEqual((weight["trend"], weight["level"]), ("flat", "normal"))                       # Inside before and after.
        uric = health_letter.item_status(self.ledger, "uric_acid")
        self.assertEqual((uric["trend"], uric["level"], uric["level_word"]), ("flat", "edge", "경계"))   # 0.1 on a 5.2 span.
        fat = health_letter.item_status(self.ledger, "body_fat_pct")
        self.assertEqual((fat["trend"], fat["delta"]), ("worsening", Decimal("1.7")))
        self.assertEqual(health_letter.plain("ggt"), "간 수치(감마GT, 술 영향)")

    def test_one_method_per_trend_and_the_past_judged_by_its_own_range(self):
        # Two devices for body fat: only the latest one's series makes the trend (review 2026-10-25).
        raw = {**RAW, "observations": RAW["observations"] + [
            {"code": "body_fat_pct", "value": "20", "ref": "10~20", "on": "2024-07-18", "flag": "normal", "method": "device-a", "source": "s"},
            {"code": "body_fat_pct", "value": "30", "ref": "10~20", "on": "2025-01-10", "flag": "high", "method": "device-b", "source": "s"}]}
        fat = health_letter.item_status(health.parse(raw), "body_fat_pct")
        self.assertEqual((fat["latest"]["text"], fat["count"]), ("29.2", 2))          # The latest method (None) only.
        single = {"observations": [
            {"code": "body_fat_pct", "value": "20", "ref": "10~20", "on": "2024-07-18", "flag": "normal", "method": "device-a", "source": "s"},
            {"code": "body_fat_pct", "value": "30", "ref": "10~20", "on": "2025-01-10", "flag": "high", "method": "device-b", "source": "s"}]}
        self.assertEqual(health_letter.item_status(health.parse(single), "body_fat_pct")["trend"], "single")
        # Weight inside its own range at both check-ups, though the ranges moved: flat, not improving.
        moved = {"observations": [
            {"code": "weight", "value": "55", "ref": "50~70", "on": "2024-07-18", "flag": "normal", "source": "s"},
            {"code": "weight", "value": "65", "ref": "60~80", "on": "2026-07-07", "flag": "normal", "source": "s"}]}
        self.assertEqual(health_letter.item_status(health.parse(moved), "weight")["trend"], "flat")

    def test_dashboard_findings_and_estimate(self):
        data = health_letter.assemble(self.ledger, CONFIG, day=SUNDAY, today=SUNDAY, topic="vascular")
        goals = {g["key"]: g for g in data["goals"]}
        self.assertEqual(goals["ldl"]["status"]["latest"]["text"], "152")                  # Direct method only.
        self.assertEqual(goals["ldl"]["status"]["previous"]["text"], "118")
        self.assertEqual([(p["code"], p["trend"]) for p in goals["posture"]["posture"]],
                         [("forward_head_deg", "worsening"), ("pelvic_tilt_deg", "single")])   # Latest device only, 5 -> 7.
        self.assertEqual(goals["body_fat"]["status"]["level"], "out")
        self.assertTrue(goals["body_fat"]["do"] and goals["body_fat"]["avoid"])
        self.assertEqual(set(data["series"]), {"ldl", "hdl", "tg"})
        self.assertEqual(data["topic"]["charts"], ["ldl", "hdl", "tg", "tc"])
        self.assertEqual([f["id"] for f in data["findings"]], ["lipids-2026", "ecg-2026", "carotid-2025"])   # Topic tracks, newest first.
        self.assertEqual([f["label"] for f in data["follow_ups"]], ["경동맥 초음파"])
        self.assertEqual([t["trait"] for t in data["genetics"]], ["중성지방 농도"])
        self.assertEqual(data["regimen_notes"], [])                             # PSA is not a vascular code.
        act = data["activity"]
        self.assertEqual((act["source"], act["aerobic_minutes"], act["strength_days"]), ("estimate", [105, 200], 0))
        self.assertEqual(data["uncertain"], ["좋은 콜레스테롤(HDL)"])
        balance = health_letter.assemble(self.ledger, CONFIG, day=SUNDAY, today=SUNDAY, topic="balance")
        self.assertEqual(len(balance["posture"]), 5)

    def test_payload_carries_status_words_but_no_sources_or_identifiers(self):
        data = health_letter.assemble(self.ledger, CONFIG, day=SUNDAY, today=SUNDAY, topic="uric-weight",
                                      previous={"week_key": "2026-W43", "actions": [{"what": "물 2L", "amount": "매일"}]})
        payload = health_letter.payload(data)
        text = str(payload)
        for banned in ("s p.1", "s p.2", "photo", "'id'", "resolved_note", "exbody 리포트"):   # Page refs, ids, other devices.
            self.assertNotIn(banned, text, banned)
        # Free text is masked and a resolved finding is not sent at all (review 2026-10-25).
        raw = {**RAW, "findings": RAW["findings"] + [
            {"id": "note-2026", "area": "위", "summary": "홍길동 환자 등록번호 123456 소견, 생년월일 1989.02.22", "on": "2026-07-07", "track": "egd",
             "severity": "note", "source": "s p.9"},
            {"id": "eye-2025", "area": "눈", "summary": "우측 안압 높음", "on": "2025-06-27", "track": "eye", "severity": "see_doctor", "source": "s",
             "resolved_on": "2026-10-25", "resolved_note": "재측정 정상"}],
               "regimen": [{"name": "홍길동님 약", "frequency": "daily"}]}
        masked = str(health_letter.payload(health_letter.assemble(health.parse(raw), CONFIG, day=SUNDAY, today=SUNDAY, topic="stomach-habits")))
        for banned in ("홍길동", "123456", "1989", "안압"):
            self.assertNotIn(banned, masked, banned)
        self.assertIn("[식별정보 제거]", masked)
        self.assertEqual(payload["previous_actions"], [{"what": "물 2L", "amount": "매일"}])
        uric = next(i for i in payload["items"] if i["code"] == "uric_acid")
        self.assertEqual((uric["latest"]["value"], uric["trend_word"], uric["level_word"], uric["measurements"]), ("7.9", "그대로", "경계", 2))
        self.assertEqual(payload["genetics_reference_only"][0]["trait"], "요산치")

    def test_a_constraint_rules_a_food_out_of_every_suggestion(self):
        raw = {**RAW, "constraints": [{"text": "생선 알레르기가 있어서 생선을 못 먹습니다", "since": "2026-10-25", "source": "메일 답장"}]}
        data = health_letter.assemble(health.parse(raw), CONFIG, day=SUNDAY, today=SUNDAY, topic="vascular")
        self.assertIn("고등어", data["banned_words"])
        self.assertNotIn("생선", " ".join(a["what"] + a["amount"] for a in data["fallback_actions"]))
        self.assertEqual(data["fallback_actions"][0]["what"], "붉은 고기·튀김·가공육 대신 두부·콩·달걀·채소")   # The alternative.
        ldl = next(g for g in data["goals"] if g["key"] == "ldl")
        self.assertNotIn("생선", ldl["do"])
        self.assertIn("귀리", ldl["do"])
        self.assertEqual(health_letter.payload(data)["client_constraints"], ["생선 알레르기가 있어서 생선을 못 먹습니다"])
        self.assertNotIn("생선", health_html.render(data, inline=True)[1].split("이번 주 할 일")[1].split("지난주 몸 상태")[0])

    def test_charts_and_reference_ranges(self):
        self.assertEqual(health_chart.parse_ref("0~129"), (Decimal(0), Decimal(129)))
        self.assertEqual(health_chart.parse_ref("60~"), (Decimal(60), None))
        self.assertEqual(health_chart.parse_ref("10 미만"), (None, Decimal(10)))
        self.assertEqual(health_chart.parse_ref("정상"), (None, None))
        data = health_letter.assemble(self.ledger, CONFIG, day=SUNDAY, today=SUNDAY, topic="vascular")
        images = health_html.charts(data)
        self.assertEqual(set(images), {"chart-ldl", "chart-hdl", "chart-tg"})          # tc has no values: no chart.
        self.assertTrue(all(png.startswith(b"\x89PNG") for png in images.values()))
        one = health_chart.line_chart([health_chart.Point(date(2026, 7, 7), Decimal("58"), "low", "58")], title="HDL", unit="mg/dL", ref="60~")
        self.assertTrue(one.startswith(b"\x89PNG"))

    def test_render_stands_without_prose_and_takes_verified_prose(self):
        data = health_letter.assemble(self.ledger, CONFIG, day=SUNDAY, today=SUNDAY, topic="vascular")
        subject, html, text = health_html.render(data, inline=True)
        self.assertTrue(subject.startswith("[Smith][건강] 11/01 (일) · 혈관·콜레스테롤"))
        for word in ("목표 계기판", "하기", "피하기", "나쁜 콜레스테롤(LDL)", "152", "▲ 나빠지는 중", "범위 밖", "data:image/png;base64",
                     "지난주 몸 상태", "추정", "이번 주 할 일", "공식 지침의 일반 권고", "경동맥 초음파", "생활 코치", "읽기가 불확실한 값"):
            self.assertIn(word, html, word)
        self.assertNotIn("<svg", html)
        self.assertIn("cid:chart-ldl", health_html.render(data)[1])
        self.assertIn("1. 붉은 고기", text)
        data["prose"] = {"headline": "LDL이 다시 오르고 있습니다, 식단부터", "verdict": "나쁜 콜레스테롤이 범위 밖으로 올라왔습니다. 걱정할 수준은 아니지만 지금 잡을 구간입니다.",
                         "items": {"ldl": "범위 밖으로 올라와 식단을 손볼 때입니다."}, "goal_lines": {"ldl": {"do": "귀리 아침", "avoid": "튀김"}},
                         "actions": [{"category": "food", "what": "귀리 아침", "amount": "주 5일", "why": "식이섬유", "check": "다음 검진 LDL"}]}
        subject, html, text = health_html.render(data, inline=True)
        self.assertIn("LDL이 다시 오르고 있습니다, 식단부터", subject)
        for word in ("지금 잡을 구간", "식단을 손볼 때", "귀리 아침", "튀김"):
            self.assertIn(word, html, word)
        self.assertNotIn("붉은 고기", html)
        self.assertNotIn("공식 지침의 일반 권고", html)
        self.assertIn("1. 귀리 아침", text)


def _series(code: str, values: list[str], ref: str | None, **more) -> list[dict]:
    """One reading a year from 2020, each flagged by `ref` being "0~129"-like or absent."""
    return [{"code": code, "value": v, "on": f"{2020 + i}-07-01", "source": "s", **({"ref": ref} if ref else {}), **more}
            for i, v in enumerate(values)]


class ReviewTests(unittest.TestCase):
    """What the letter review of 2026-11-22 changed: trends a window misses, a value told without its report, findings
    a later exam replaced, supplement totals, the protein guide, missed-guideline streaks, the low-sun months, and the
    weekly ask."""
    NOVEMBER = date(2026, 11, 22)

    def test_a_steady_climb_and_a_swing_across_the_range_limit(self):
        raw = {"observations": _series("vitamin_d", ["18.5", "20.3", "21.2", "24.9"], "30.1~100", flag="low")
               + _series("calcium", ["9.6", "9.8", "10.0", "10.1"], "8.6~10.2", flag="normal")
               + _series("ldl", ["127", "145", "123", "126", "145", "123"], "0~129", method="direct")
               + _series("tg", ["100", "120", "100", "120", "100"], "0~149", flag="normal")}
        ledger = health.parse(raw)
        status = {code: health_letter.item_status(ledger, code) for code in ("vitamin_d", "calcium", "ldl", "tg")}
        self.assertEqual(status["vitamin_d"]["trend"], "improving")       # Three rises, a third of the start: not "그대로".
        self.assertEqual(status["calcium"]["trend"], "flat")              # Three rises of five percent in all stay flat.
        self.assertEqual((status["ldl"]["trend"], status["ldl"]["trend_word"]), ("swinging", "오르내리는 중"))
        self.assertEqual(status["ldl"]["band"], {"low": Decimal("123"), "high": Decimal("145"), "readings": 6})
        self.assertEqual((status["tg"]["trend"], status["tg"]["band"]), ("flat", None))   # A wobble inside the range is no swing.

    def test_a_value_told_without_its_report_borrows_the_last_range_and_says_so(self):
        raw = {"observations": _series("ldl", ["126", "145"], "0~129", method="direct")
               + [{"code": "ldl", "value": "123", "on": "2026-11-17", "method": "direct", "source": "고객 진술 2026-11-22 (결과지 미수령)"}]}
        config = {**CONFIG, "health": {**CONFIG["health"], "goals": ["ldl"]}}
        data = health_letter.assemble(health.parse(raw), config, day=self.NOVEMBER, today=self.NOVEMBER, topic="vascular")
        status = data["goals"][0]["status"]
        self.assertEqual((status["level"], status["ref"], status["latest"]["ref_from"]), ("normal", "0~129", date(2021, 7, 1)))
        self.assertTrue(status["latest"]["stated"])
        latest = health_letter.payload(data)["goals"][0]["status"]["latest"]
        self.assertEqual((latest["told_by_client_without_report"], latest["ref_borrowed_from_report_of"]), (True, "2021-07-01"))
        html = health_html.render(data, inline=True)[1]
        for word in ("(알려 주신 값)", "(2021.07 결과지 기준)"):
            self.assertIn(word, html, word)

    def test_a_later_exam_replaces_an_older_finding_and_the_nutrition_survey_joins_its_topic(self):
        raw = {"findings": [
            {"id": "hav-2023", "area": "간염", "summary": "A형 간염 항체 음성", "on": "2023-10-16", "track": "hepatitis-ab", "severity": "note",
             "source": "s", "recommendation": "A형 간염 예방접종"},
            {"id": "hav-2025", "area": "간염", "summary": "A형 간염 항체 양성", "on": "2025-06-27", "track": "hepatitis-ab", "severity": "normal", "source": "s"},
            {"id": "survey-2023", "area": "영양설문", "summary": "칼슘 부족", "on": "2023-10-16", "track": "lifestyle", "severity": "note", "source": "s"},
            {"id": "survey-2025", "area": "영양설문", "summary": "총칼로리 부족", "on": "2025-06-27", "track": "lifestyle", "severity": "note", "source": "s"},
            {"id": "alcohol-2025", "area": "생활습관 - 음주", "summary": "폭음 경향", "on": "2025-06-27", "track": "lifestyle", "severity": "note", "source": "s"}]}
        data = health_letter.assemble(health.parse(raw), CONFIG, day=self.NOVEMBER, today=self.NOVEMBER, topic="nutrition-gut")
        self.assertEqual({f["id"]: f["current"] for f in data["findings"]},
                         {"hav-2025": True, "survey-2025": True, "hav-2023": False, "survey-2023": False})   # No alcohol: another topic.
        self.assertEqual([f["summary"] for f in health_letter.payload(data)["findings"]], ["A형 간염 항체 양성", "총칼로리 부족"])
        html = health_html.render(data, inline=True)[1]
        self.assertIn("총칼로리 부족", html)
        self.assertNotIn("예방접종", html)

    def test_supplement_totals_become_a_fact_and_a_question_never_a_dose(self):
        raw = {"observations": _series("vitamin_d", ["21.2", "24.9"], "30.1~100", flag="low")
               + _series("calcium", ["10.0", "10.1"], "8.6~10.2", flag="normal"),
               "regimen": [{"name": "종합 비타민(해외판)", "frequency": "daily", "nutrients": {"vitamin_d_iu": 800, "calcium_mg": None}},
                           {"name": "칼슘제", "frequency": "daily", "nutrients": {"vitamin_d_iu": 100, "calcium_mg": 150}},
                           {"name": "오메가3", "frequency": "daily", "nutrients": {"vitamin_d_iu": 400}},
                           {"name": "주 1회 약", "frequency": "weekly", "nutrients": {"vitamin_d_iu": 5000}}]}
        data = health_letter.assemble(health.parse(raw), CONFIG, day=self.NOVEMBER, today=self.NOVEMBER, topic="nutrition-gut")
        totals = {t["key"]: t for t in data["supplements"]}
        self.assertEqual(totals["vitamin_d_iu"]["per_day"], Decimal(1300))                 # Daily products only.
        self.assertEqual((totals["calcium_mg"]["per_day"], totals["calcium_mg"]["unread"]), (Decimal(150), ["종합 비타민"]))
        asks = [q["ask"] for q in data["doctor_questions"]]
        self.assertTrue(any("1,300IU" in a and "24.9" in a for a in asks), asks)
        self.assertTrue(any("칼슘이 10.1" in a for a in asks), asks)                          # At the top of its range, on a calcium product.
        html, text = health_html.render(data, inline=True)[1:]
        for word in ("라벨 합계 하루 1,300IU", "다음 진료 때 물어볼 것", "11~2월"):
            self.assertIn(word, html, word)
        self.assertNotIn("영양제로 드시는 칼슘", html)                                       # Calcium is inside its range: no extra line.
        self.assertIn("진료 때 물어볼 것", text)
        self.assertEqual(health_letter.payload(data)["supplement_totals"][0]["per_day"], "1300 IU")
        with self.assertRaises(health.HealthError):
            health.parse({"regimen": [{"name": "x", "frequency": "daily", "nutrients": {"iron_mg": 1}}]})
        self.assertEqual(health_letter.assemble(health.parse(raw), CONFIG, day=self.NOVEMBER, today=self.NOVEMBER,
                                                topic="vascular")["doctor_questions"], [])   # No LDL on file: nothing to ask.

    def test_sunlight_is_not_offered_for_vitamin_d_in_the_low_sun_months(self):
        ledger = health.parse({})
        winter = health_letter.assemble(ledger, CONFIG, day=self.NOVEMBER, today=self.NOVEMBER, topic="nutrition-gut")
        summer = health_letter.assemble(ledger, CONFIG, day=date(2026, 6, 21), today=date(2026, 6, 21), topic="nutrition-gut")
        self.assertFalse(any("햇빛" in a["what"] for a in winter["fallback_actions"]))
        self.assertTrue(any("햇빛" in a["what"] for a in summer["fallback_actions"]))
        self.assertTrue(health_letter.payload(winter)["season_note"])
        self.assertIsNone(health_letter.payload(summer)["season_note"])
        config = {**CONFIG, "health": {**CONFIG["health"], "goals": ["vitamin_d"]}}
        goal = health_letter.assemble(ledger, config, day=self.NOVEMBER, today=self.NOVEMBER, topic="nutrition-gut")["goals"][0]
        self.assertNotIn("햇빛", goal["do"])                                                # The goal's public line too.
        self.assertIn("햇빛", health_letter.assemble(ledger, config, day=date(2026, 6, 21), today=date(2026, 6, 21),
                                                     topic="nutrition-gut")["goals"][0]["do"])

    def test_protein_guide_needs_a_weight_and_a_normal_kidney_value(self):
        weight = _series("weight", ["61.6"], "52.5~71.1", flag="normal")
        kidney = _series("egfr", ["105"], "60~", flag="normal")
        reports = [{"on": date(2026, 11, 16), "weight_kg": Decimal("63.7"), "waist_cm": None, "drink_days": None, "source": "메일 답장"}]
        guide = health_letter.protein_guide(health.parse({"observations": weight + kidney}), reports, self.NOVEMBER, {"달걀"})
        self.assertEqual((guide["weight_kg"], guide["per_day_g"], guide["per_meal_g"]), (Decimal("63.7"), [75, 100], [25, 35]))
        self.assertNotIn("달걀 1개", [f["food"] for f in guide["foods"]])                    # A ruled-out food is not an example.
        self.assertEqual(health_letter.protein_guide(health.parse({"observations": weight + kidney}), [], self.NOVEMBER, set())["weight_kg"],
                         Decimal("61.6"))                                                 # No report: the check-up's weight.
        self.assertIsNone(health_letter.protein_guide(health.parse({"observations": weight}), reports, self.NOVEMBER, set()))
        low = _series("egfr", ["55"], "60~", flag="low")
        self.assertIsNone(health_letter.protein_guide(health.parse({"observations": weight + low}), reports, self.NOVEMBER, set()))

    def test_a_guideline_missed_for_weeks_is_counted_from_the_wearable_only(self):
        def week(strength: str, sedentary: str, source: str = "fitbit") -> dict:
            return {"source": source, "signals": [{"key": "strength", "level": strength, "mine": "주 0일", "guide": "주 2일"},
                                                   {"key": "sedentary", "level": sedentary, "mine": "하루 9시간", "guide": "8시간 미만"}]}
        streaks = health_letter.unmet_streaks(week("serious", "warning"), [week("serious", "good"), week("serious", "serious"),
                                                                           week("good", "serious"), week("serious", "serious")])
        self.assertEqual([(s["key"], s["weeks"]) for s in streaks], [("strength", 3)])      # Sitting was fine a week ago: no streak.
        self.assertEqual(health_letter.unmet_streaks(week("serious", "serious"), [week("serious", "serious", source="estimate")]), [])
        self.assertEqual(health_letter.unmet_streaks({"source": "estimate"}, []), [])

    def test_the_letter_asks_for_the_weekly_figures_and_shows_what_it_has(self):
        client = {"reports": [{"on": date(2026, 11, 9), "weight_kg": Decimal("63.0"), "waist_cm": None, "drink_days": None, "source": "메일 답장"},
                              {"on": date(2026, 11, 16), "weight_kg": Decimal("63.7"), "waist_cm": None, "drink_days": 2, "source": "메일 답장"}],
                  "statements": [{"on": "2026-11-16", "text": "나 63.7kg로 인생 최고몸무게 갱신한듯 010-1234-5678"}]}
        data = health_letter.assemble(health.parse(RAW), CONFIG, day=self.NOVEMBER, today=self.NOVEMBER, topic="vascular", client=client)
        data["prose"] = {"question": "헬스장에 가기 어려웠던 이유가 무엇입니까?"}
        subject, html, text = health_html.render(data, inline=True)
        for word in ("이번 주 기록을 답장으로 알려 주십시오", "63.7kg (11.16)", "11.09 63.0kg에서 +0.7kg", "아직 없음", "2일 (11.16)",
                     health_html.REPLY_EXAMPLE, "한 가지 더", "헬스장에 가기 어려웠던 이유"):
            self.assertIn(word, html, word)
        self.assertIn("받은 기록은 체중, 술 마신 날입니다. 이번에는 허리둘레도", html)          # A report came within the week, one field short.
        self.assertIn("한 가지 더: 헬스장에 가기 어려웠던 이유", text)
        sent = health_letter.payload(data)
        self.assertEqual(sent["weekly_self_report"]["latest"]["weight_kg"]["value"], "63.7")
        self.assertNotIn("010-1234-5678", sent["client_statements"][0]["text"])           # Statements are masked like every free text.
        quiet = health_letter.assemble(health.parse(RAW), CONFIG, day=SUNDAY, today=SUNDAY, topic="vascular")
        self.assertIn("매주 세 가지 기록이 필요합니다", health_html.render(quiet, inline=True)[1])


if __name__ == "__main__":
    unittest.main()
