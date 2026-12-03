"""The taste profile (FR-65): categories, degree, who, why and places from the client's own words, and the summary in
fixed words that every shared call receives. Every sentence here is synthetic."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from smith import memory, taste_profile as tp


def fact(text: str, topic: str = "taste", on: date | None = None) -> memory.Fact:
    return memory.Fact(topic, text, on, "대화")


class ProfileTest(unittest.TestCase):
    def test_only_leisure_lines_count_and_a_place_not_seen_says_nothing(self) -> None:
        found = tp.profile([fact("경험 소비 취향: 미술·역사 전시 관람, 테니스 등 웰니스", "preference"),
                            fact("역사적 저점에서는 분할 매수한다", "preference"),     # Finance, no leisure cue.
                            fact("주말에 공원 산책을 즐겨요", "plan"),                # Not a preference line.
                            fact("클래식 공연이 좋았어", "counsel")])                 # Counsel lines are not read.
        self.assertEqual(set(found.liked()), {"art", "history", "wellness"})
        found = tp.profile([fact("전망대가 가장 좋았어. 미디어 아트와 멋진 야경조합이 만족도가 높았어. 미술관은 전시는 못봤어."),
                            fact("색다른 이벤트와 체험거리가 많고 깔끔하고 그래서")])
        self.assertEqual(set(found.liked()), {"media", "festival", "craft"})
        self.assertNotIn("art", found.weights)
        for unseen in ("미술관 전시는 보지 못했어.", "미술관 전시는 못 봤어.", "전시는 못봐서 다음에 가려고", "물리치료가 좋았어"):
            with self.subTest(unseen=unseen):
                self.assertEqual(tp.profile([fact(unseen)]).weights, {})
        self.assertEqual(tp.profile([]).liked(), [])

    def test_a_dislike_is_never_a_liking(self) -> None:
        for text, liked, disliked in (
                ("미술 전시를 좋아하지 않습니다", [], ["art"]),
                ("미술 전시는 싫고 클래식을 좋아합니다", ["music"], ["art"]),
                ("클래식 공연은 좋아하지만 뮤지컬은 별로예요", ["music"], ["stage"]),
                ("미술 전시를 좋아해요. 현대 미술 전시는 싫어요", [], [])):      # Both ways in one line: unclear.
            with self.subTest(text=text):
                found = tp.profile([fact(text, "preference")])
                self.assertEqual((found.liked(), found.disliked()), (liked, disliked))

    def test_degree_who_why_and_places(self) -> None:
        found = tp.profile([fact("나는 놀이공원을 정말 좋아해. 롯데월드랑 디즈니 랜드가 즐거웠어. "
                                 "화려한 퍼레이드에 다들 아이가 되는 신나는 분위기가 좋아. 아내는 미술관을 좋아하고", on=date(2031, 1, 5))])
        self.assertEqual(found.weights["themepark"], tp.STRONG)
        self.assertEqual(found.weights["art"], tp.LIKED)
        self.assertEqual((found.who["themepark"], found.who["art"]), (("self",), ("wife",)))
        self.assertLess(found.liked().index("themepark"), found.liked().index("art"))
        self.assertTrue({"spectacle", "joy"} <= set(found.reasons["themepark"]))
        self.assertEqual(found.places, ("롯데월드", "디즈니랜드"))
        # A visit is not a liking, a mall is not the park, a place called dull is kept apart, and a like cue speaks only
        # for the places named before it in its sentence (Codex review 2026-11-29).
        for text, places, avoided in (("에버랜드에 갔어", (), ()), ("롯데월드몰 쇼핑이 즐거웠어", (), ()),
                                      ("서울랜드는 지루했어", (), ("서울랜드",)),
                                      ("에버랜드는 좋지 않았고 롯데월드에 갔어", (), ("에버랜드",)),
                                      ("에버랜드는 좋았고 롯데월드에 갔어", ("에버랜드",), ()),
                                      ("에버랜드, 롯데월드 모두 좋았어", ("에버랜드", "롯데월드"), ())):
            with self.subTest(text=text):
                found = tp.profile([fact(text)])
                self.assertEqual((found.places, found.avoided), (places, avoided))
        self.assertEqual(tp.venues_in("코엑스 아쿠아리움 체험, 리움"), ["코엑스 아쿠아리움", "리움"])
        self.assertEqual(tp.venues_in("아쿠아리움 체험"), [])
        found = tp.profile([fact("에버랜드는 별로였어", on=date(2031, 1, 1)), fact("에버랜드가 정말 좋았어", on=date(2031, 2, 1))])
        self.assertEqual((found.places, found.avoided), (("에버랜드",), ()))

    def test_newer_line_settles_repeats_rank_first_and_two_people_can_split(self) -> None:
        old, new = date(2031, 1, 1), date(2031, 2, 1)
        found = tp.profile([fact("뮤지컬을 좋아해", on=old), fact("요즘 뮤지컬은 별로야", on=new)])
        self.assertEqual(found.disliked(), ["stage"])
        found = tp.profile([fact("뮤지컬은 별로야", on=old), fact("뮤지컬이 좋아졌어", on=new)])
        self.assertEqual(found.liked(), ["stage"])
        self.assertEqual(tp.profile([fact("뮤지컬을 좋아해", on=old), fact("뮤지컬은 별로야", on=old)]).weights, {})
        found = tp.profile([fact("재즈 공연이 좋았어"), fact("재즈 클럽도 좋아"), fact("뮤지컬을 정말 좋아해")])
        self.assertGreater(found.weight("music"), found.weight("stage"))   # Two lines beat one strong word.
        found = tp.profile([fact("나는 캠핑장 숲이 좋아. 아내는 숲은 싫어해")])
        self.assertEqual((found.weights, found.split), ({}, ("nature",)))
        self.assertIn("두 분 취향이 갈림: 자연·산책", found.summary())
        # A view the two shared, then each corrected, is each one's newer view (Codex review 2026-11-29).
        found = tp.profile([fact("우리 둘 다 뮤지컬은 별로였어", on=old),
                            fact("나는 뮤지컬을 좋아해. 아내도 뮤지컬이 좋아졌어", on=new)])
        self.assertEqual((found.liked(), found.split, found.who["stage"]), (["stage"], (), ("both",)))


class SharedSummaryTest(unittest.TestCase):
    def test_the_summary_is_fixed_words_pinned_in_every_shared_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "smith.db"
            folder = memory.directory(db)
            folder.mkdir(parents=True)
            body = "아내가 임신 중이라 오래 걷기 힘들지만 아쿠아리움은 정말 좋았어. 코엑스 아쿠아리움이 최고"
            (folder / "taste.md").write_text(f"- 2031-01-05 · 메일 · {body}\n", encoding="utf-8")
            (folder / "other.md").write_text("".join(f"- 2031-01-0{i % 9 + 1} · 메일 · {'긴 기억 ' * 40}{i}\n"
                                                     for i in range(20)), encoding="utf-8")
            shared = tp.load_shared(folder)
            summary = [f for f in shared if f.topic == tp.SUMMARY_TOPIC]
            self.assertEqual(len(summary), 1)
            self.assertNotIn("taste", {f.topic for f in shared})          # The sentence itself stays private.
            for word in ("임신", "걷기", "힘들"):
                self.assertNotIn(word, summary[0].text)
            self.assertIn("동물원·아쿠아리움(아내", summary[0].text)
            self.assertIn("좋았다고 한 곳: 코엑스 아쿠아리움", summary[0].text)
            self.assertIn(summary[0], memory.retrieve(shared, "이번 달 예산"))   # Over budget, still sent.
            # Newer pinned lines that fill the budget alone do not crowd it out (Codex review 2026-11-29).
            crowd = [memory.Fact("preference", "원칙 " * 140, date(2031, 3, 1), "메일") for _ in range(14)]
            self.assertIn(summary[0], memory.retrieve(crowd + shared, "이번 달 예산"))
            self.assertEqual(tp.liked_labels(db), ["동물원·아쿠아리움"])
            (folder / "taste.md").write_bytes("- 취향 ".encode("cp949"))   # Not UTF-8: no summary, no failure.
            with self.assertLogs("smith.taste_profile", "WARNING"):
                self.assertEqual([f.topic for f in tp.load_shared(folder)], ["other"] * 20)
            self.assertEqual(tp.liked_labels(db), [])
        self.assertEqual(tp.summary_facts(Path(tmp) / "gone"), [])
        self.assertEqual(tp.Profile({}, {}).summary(), "")


if __name__ == "__main__":
    unittest.main()
