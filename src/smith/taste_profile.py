"""Taste profile (FR-65): the household's likes, sorted by code into fixed categories from the client's own words.

The client says what they liked in counsel replies, in the monthly memory check and in chat (`smith memory add
taste`). Those sentences stay in the private `taste` topic and only the counsel letters read them whole
(memory.PRIVATE: a sentence about an outing may say something about someone's body, Codex review 2026-11-22). From
them, and from the preference lines about liking or leisure, code builds a profile:

- category (TAGS, grouped into DOMAINS): what kind of thing it is (테마파크·놀이공원, 미술·전시, 예능 ...);
- strength: 아주 좋아함 (a word of degree in the sentence, such as 굉장히·가장·깊이, or liked in two lines or more),
  좋아함, 덜 좋아함 (a negative clause), and unclear (both ways in one line) or 갈림 (one person likes it, another
  does not), both of which stay neutral; a newer dated line wins over an older one that said the opposite;
- who: 본인, 아내 or 두 분, when the clause or its sentence says so;
- why (REASONS): the qualities the same line praises (볼거리, 오감 체험, 색다른 이벤트, 깔끔함 ...);
- places (VENUES): public venue names in a sentence that says it was liked.

Every word of `Profile.summary()` comes from these fixed tables and never from a client sentence. That is why the
summary can go with every call that reads the shared memory (`load_shared`): the weekly letters, the daily and
evening mails, the mail answers, the spending letter and the counsel. The outing picks weigh events by
`Profile.weight`, and the Netflix picks send only `liked_labels` to their web call.
"""
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from smith import memory

logger = logging.getLogger(__name__)

STRONG = 1.0           # Liked with a word of degree, or in two lines or more.
LIKED = 0.8            # Liked.
NEUTRAL = 0.3          # Never mentioned, unclear or split.
DISLIKED = 0.15
REPEAT_BONUS = 0.05    # Each further line that likes it, up to MAX_REPEAT_BONUS: what keeps coming up ranks first.
MAX_REPEAT_BONUS = 0.2
SUMMARY_TOPIC = memory.TASTE_SUMMARY   # Not a memory file: made by code from the taste lines, never written or corrected.
SUMMARY_SOURCE = "Smith 분류"
MAX_SUMMARY_CHARS = 600
SHOWN = {"strong": 12, "liked": 10, "reasons": 4, "places": 8}

DOMAINS: dict[str, tuple[str, tuple[str, ...]]] = {
    "outing": ("나들이·체험", ("themepark", "animal", "media", "festival", "craft", "nature", "drive")),
    "culture": ("전시·공연", ("art", "history", "music", "stage")),
    "content": ("책·강연·영상", ("books", "science", "variety")),
    "living": ("미식·운동·쇼핑", ("food", "wellness", "shopping")),
}
# Category: the label a reader sees and the words that name it in the client's memory or in an event's title.
TAGS: dict[str, tuple[str, tuple[str, ...]]] = {
    # Parks of rides, parades and shows (client 2026-11-29: "에버랜드와 사파리, 롯데월드, 레고랜드 ... 디즈니 랜드나
    # 유니버셜 스튜디오"). "디즈니" alone is also a streaming service.
    "themepark": ("테마파크·놀이공원", ("테마파크", "테마 파크", "놀이공원", "놀이동산", "놀이기구", "어트랙션", "롤러코스터",
                                  "퍼레이드", "에버랜드", "롯데월드", "서울랜드", "레고랜드", "디즈니랜드", "디즈니 랜드",
                                  "디즈니씨", "디즈니월드", "디즈니 월드", "유니버설 스튜디오", "유니버셜 스튜디오",
                                  "유니버설스튜디오", "유니버셜스튜디오")),
    "animal": ("동물원·아쿠아리움", ("동물원", "아쿠아리움", "수족관", "사파리", "아쿠아플라넷")),
    "art": ("미술·전시", ("미술", "전시", "갤러리", "미술관", "사진전", "비엔날레", "아트페어", "작품전", "개인전", "기획전")),
    # Light and screens one walks into (the client's feedback of 2026-11-21: "미디어 아트와 멋진 야경조합").
    "media": ("미디어아트·야경", ("미디어아트", "미디어 아트", "미디어파사드", "몰입형", "야경", "전망대", "일루미네이션",
                            "루미나리에", "빛축제", "라이트쇼", "프로젝션")),
    "history": ("역사·문화유산", ("역사", "박물관", "고궁", "궁궐", "유적", "문화유산", "국가유산", "전통", "한옥", "왕릉")),
    "books": ("인문·책", ("인문", "철학", "고전", "독서", "서점", "도서관", "문학", "북토크", "낭독", "에세이")),
    # Talks and programmes that explain science and ideas to the public (client 2026-11-29: the books, talks and TV
    # appearances of popular-science lecturers, EBS documentaries, 교양 shows). "물리학", not "물리": 물리치료.
    "science": ("과학·교양(강연·다큐)", ("과학", "강연", "특강", "강좌", "렉처", "교양", "천문", "우주", "물리학", "뇌과학",
                                     "다큐")),
    # Variety and reality shows (client 2026-11-29: "넷플에 예능도 다큐도 있으니"); for an outing, a show taped before
    # an audience.
    "variety": ("예능", ("예능", "리얼리티", "버라이어티", "토크쇼", "공개방송")),
    "music": ("음악 공연", ("클래식", "음악회", "콘서트", "오케스트라", "국악", "재즈", "리사이틀", "독주회", "독창회", "실내악")),
    "stage": ("무대 공연", ("뮤지컬", "연극", "오페라", "무용", "발레")),
    "nature": ("자연·산책", ("산책", "공원", "숲", "정원", "수목원", "자연", "호수", "단풍", "둘레길", "트레킹", "경관")),
    "drive": ("드라이브·근교", ("드라이브", "근교", "바다", "해안", "여행지")),
    "food": ("미식", ("미식", "다이닝", "맛집", "푸드", "디저트", "와인", "커피", "티룸", "먹거리")),
    "wellness": ("운동·웰니스", ("테니스", "웰니스", "요가", "명상", "스파", "러닝", "마라톤", "자전거")),
    "festival": ("축제", ("축제", "페스티벌", "불꽃", "등불", "빛축제", "이벤트", "크리스마스", "핼러윈", "벚꽃")),
    "craft": ("체험", ("체험", "공방", "원데이", "만들기", "클래스", "워크숍", "즐길거리")),
    "shopping": ("쇼핑·마켓", ("쇼핑", "팝업", "마켓", "장터", "플리마켓", "아울렛")),
}
# Why a place pleased them: the qualities a liked line praises, attached to that line's liked categories.
REASONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "spectacle": ("볼거리", ("눈요기", "볼거리", "화려", "멋진", "멋있", "장관", "웅장", "퍼레이드")),
    "senses": ("오감 체험", ("오감", "체험거리", "몸으로", "놀이기구", "어트랙션", "직접 해")),
    "novelty": ("색다른 이벤트", ("색다른", "색다르", "이벤트", "시즌", "한정", "특별한")),
    "joy": ("동심·신나는 분위기", ("아이가 되", "아이처럼", "동심", "신나", "신이 나", "설레", "즐겁", "즐거")),
    "clean": ("깔끔·쾌적", ("깔끔", "쾌적", "청결", "정돈")),
    "calm": ("조용·여유", ("조용", "한적", "여유", "붐비지 않")),
    "inspire": ("영감·배움", ("영감", "배움", "배우는", "지식", "깊이 있는")),
    "premium": ("고급·프라이빗", ("프라이빗", "고급", "프리미엄", "파인")),
}
# Public venues a liked sentence may name: the name shown, then the ways it is written.
VENUES: dict[str, tuple[str, ...]] = {
    "에버랜드": ("에버랜드",), "롯데월드": ("롯데월드", "롯데월드 어드벤처"), "서울랜드": ("서울랜드",),
    "레고랜드": ("레고랜드",), "캐리비안베이": ("캐리비안베이",),
    "디즈니랜드": ("디즈니랜드", "디즈니 랜드", "디즈니씨", "디즈니월드", "디즈니 월드"),
    "유니버설 스튜디오": ("유니버설 스튜디오", "유니버셜 스튜디오", "유니버설스튜디오", "유니버셜스튜디오"),
    "서울대공원": ("서울대공원",), "한국민속촌": ("한국민속촌",), "남이섬": ("남이섬",),
    "아쿠아플라넷": ("아쿠아플라넷",), "코엑스 아쿠아리움": ("코엑스 아쿠아리움", "코엑스아쿠아리움"),
    "서울스카이": ("서울스카이", "롯데월드타워 전망대"), "남산서울타워": ("남산서울타워", "남산타워", "N서울타워"),
    "경복궁": ("경복궁",), "창덕궁": ("창덕궁",), "국립중앙박물관": ("국립중앙박물관",),
    "국립현대미술관": ("국립현대미술관",), "리움": ("리움",), "예술의전당": ("예술의전당",),
    "세종문화회관": ("세종문화회관",), "동대문디자인플라자": ("동대문디자인플라자", "DDP"),
    "더현대 서울": ("더현대 서울", "더현대서울", "더현대"), "코엑스": ("코엑스",), "퐁피두센터": ("퐁피두센터",),
}
# A memory fact counts as taste only when it is about liking or leisure (finance principles also say 역사·전통).
TASTE_CUES = ("취향", "좋아", "즐기", "즐겨", "관람", "여가", "취미", "주말", "데이트", "경험 소비", "가보고")
# A clause with one of these is a dislike (or unclear), never a liking (Codex review 2026-11-18).
NEGATIVE = ("싫", "않", "별로", "피하", "꺼리", "질색", "관심 없", "흥미 없", "안 좋아", "안 가", "못 가", "실망", "지루",
            "재미없", "재미 없")
# A clause saying the client did not get to it ("전시는 못봤어") tells neither liking nor dislike.
UNSEEN = re.compile(r"못\s*(?:봤|봐서|보았|본|갔|들어갔|탔)|안\s*(?:봤|갔|들어갔)|지\s*(?:못했|못해|못한)")
STRONG_WORDS = ("굉장히", "정말", "너무", "엄청", "진짜", "가장", "제일", "최고", "깊이", "특히", "무척", "아주", "매우",
                "완전", "푹 빠", "만족도가 높", "인생")
# A venue is a liked place only when its clause or a later one in the sentence says so ("에버랜드에 갔어" alone is a
# visit, not a liking).
LIKE_CUES = ("좋", "즐거", "즐겁", "즐기", "최고", "만족", "기억에 남", "기억에남", "재미있", "재밌", "행복", "인상적", "신나")
WHO_LABELS = {"self": "본인", "wife": "아내", "both": "두 분"}
# Whose view a statement is: a line that names no one speaks for the household, so it counts for each of the two, but
# only a named statement shows as 본인·아내·두 분 (Codex review 2026-11-29: "우리 둘 다" then each correcting it).
PEOPLE = {"self": ("self",), "wife": ("wife",), "both": ("self", "wife"), "": ("self", "wife")}
_WHO = (("wife", re.compile(r"와이프|아내|집사람")),
        ("both", re.compile(r"(?<![가-힣])(?:우리(?!나라)|둘 ?다|둘이|부부|같이|함께)")),
        ("self", re.compile(r"(?<![가-힣])(?:나는|나도|내가|난|저는|저도|제가)(?![가-힣])")))
_SENTENCE = re.compile(r"[.!?\n]+")
_CLAUSE = re.compile(r"[,;]|(?<=[가-힣])(?:고|지만|는데|며|면서)\s")
_PARTICLE = r"(?:은|는|이|가|을|를|에서|에|와|과|도|의|랑|이랑|나|이나|로|으로|엔|만|까지|부터)?"
# Longest alias first, each matched as a word of its own: "리움" is not in "아쿠아리움", "롯데월드" not in "롯데월드몰".
_VENUE = [(name, re.compile(r"(?<![가-힣A-Za-z])" + re.escape(alias) + _PARTICLE + r"(?![가-힣])"))
          for name, alias in sorted(((n, a) for n, aliases in VENUES.items() for a in aliases), key=lambda x: -len(x[1]))]


@dataclass(frozen=True)
class Profile:
    """The household's taste by category. Only `weights` and the fixed-word fields leave the machine's code paths;
    `basis` (the first 80 characters of the line that named a category) is for the client's own listing."""
    weights: dict[str, float]
    basis: dict[str, str]
    who: dict[str, tuple[str, ...]] = field(default_factory=dict)       # category -> WHO_LABELS keys that like it
    reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)   # category -> REASONS keys, most said first
    split: tuple[str, ...] = ()       # Categories one person likes and another does not: neutral, shown as 갈림.
    places: tuple[str, ...] = ()      # VENUES names said in a liked sentence, most recent line first.
    avoided: tuple[str, ...] = ()     # VENUES names in a negative clause.
    latest: date | None = None        # The newest dated line read.

    def weight(self, tag: str) -> float:
        return self.weights.get(tag, NEUTRAL)

    def liked(self) -> list[str]:
        """Liked categories, strongest first (TAGS order between equals)."""
        order = list(TAGS)
        return sorted((t for t, w in self.weights.items() if w >= LIKED), key=lambda t: (-self.weights[t], order.index(t)))

    def disliked(self) -> list[str]:
        return [t for t, w in self.weights.items() if w < NEUTRAL]

    def summary(self) -> str:
        """One line of fixed words for a model call: what is liked how much, by whom and why, the liked places.
        "" when nothing is known."""
        liked = self.liked()
        groups = [("아주 좋아함", [t for t in liked if self.weights[t] >= STRONG][:SHOWN["strong"]]),
                  ("좋아함", [t for t in liked if self.weights[t] < STRONG][:SHOWN["liked"]]),
                  ("덜 좋아함", self.disliked()), ("두 분 취향이 갈림", list(self.split))]
        parts = [f"{head}: " + ", ".join(self.describe(t) for t in tags) for head, tags in groups if tags]
        if self.places:
            parts.append("좋았다고 한 곳: " + ", ".join(self.places[:SHOWN["places"]]))
        if self.avoided:
            parts.append("별로라고 한 곳: " + ", ".join(self.avoided[:SHOWN["places"]]))
        if not parts:
            return ""
        head = "고객이 한 취향 말을 Smith가 고정 분류로 정리한 것(고객의 문장이 아님)"
        return " · ".join([head, *parts])[:MAX_SUMMARY_CHARS]

    def describe(self, tag: str) -> str:
        """A category's label with who likes it and why: "테마파크·놀이공원(본인; 볼거리, 오감 체험)"."""
        inner = [", ".join(WHO_LABELS[w] for w in self.who.get(tag, ()))]
        inner.append(", ".join(REASONS[r][0] for r in self.reasons.get(tag, ())[:SHOWN["reasons"]]))
        inner = [part for part in inner if part]
        return TAGS[tag][0] + (f"({'; '.join(inner)})" if inner else "")


@dataclass(frozen=True)
class _Said:
    tag: str
    liked: bool
    strong: bool
    people: tuple[str, ...]   # PEOPLE: whose view it is.
    named: bool               # The clause or its sentence names who.
    line: int                 # Index of the fact it came from.
    on: date | None


def profile(facts: list[memory.Fact]) -> Profile:
    """The profile of every taste line and every preference line about liking or leisure in `facts`; other topics
    (and counsel lines) are not read. Every category never mentioned stays neutral."""
    said: list[_Said] = []
    reasons: dict[str, Counter[str]] = {}
    basis: dict[str, str] = {}
    venues: dict[str, list[tuple[date | None, bool, int]]] = {}
    read = [f for f in facts if f.topic == "taste" or (f.topic == "preference" and any(c in f.text for c in TASTE_CUES))]
    for index, fact in enumerate(read):
        found = _read_line(fact, index)
        said += found
        for item in found:
            basis.setdefault(item.tag, fact.text[:80])
        liked_here = {item.tag for item in found if item.liked}
        for reason in _reasons(fact.text) if liked_here else ():
            for tag in liked_here:
                reasons.setdefault(tag, Counter())[reason] += 1
        for name, liked in _venues(fact.text):
            venues.setdefault(name, []).append((fact.recorded_on, liked, index))
    weights, who, split = _resolve(said)
    sides = {name: _side([(on, liked) for on, liked, _ in said_of]) for name, said_of in venues.items()}
    return Profile(weights, {t: basis[t] for t in (*weights, *split)}, who,
                   {t: tuple(r for r, _ in reasons[t].most_common()) for t in weights if t in reasons and weights[t] >= LIKED},
                   split, _newest(venues, [n for n, s in sides.items() if s is True]),
                   _newest(venues, [n for n, s in sides.items() if s is False]),
                   max((f.recorded_on for f in read if f.recorded_on), default=None))


def _newest(venues: dict[str, list[tuple[date | None, bool, int]]], names: list[str]) -> tuple[str, ...]:
    """`names` by their latest mention, newest first (an undated line counts as oldest, then the later line)."""
    last = {n: max(((on or date.min).toordinal(), line) for on, _, line in venues[n]) for n in names}
    return tuple(sorted(names, key=lambda n: last[n], reverse=True))


def _read_line(fact: memory.Fact, index: int) -> list[_Said]:
    """Clause by clause: a category in a clause with a negative word is disliked, one in a clause saying they did
    not get to it counts for neither, the rest are liked. Degree and who come from the clause, else its sentence."""
    out = []
    for sentence in _SENTENCE.split(fact.text):
        strong = any(w in sentence for w in STRONG_WORDS)
        sentence_who = _who(sentence)
        for clause in _CLAUSE.split(sentence):
            if not clause or not clause.strip() or UNSEEN.search(clause):
                continue
            liked = not any(n in clause for n in NEGATIVE)
            who = _who(clause) or sentence_who
            out += [_Said(tag, liked, strong and liked, PEOPLE[who], bool(who), index, fact.recorded_on)
                    for tag, (_, words) in TAGS.items() if any(w in clause for w in words)]
    return out


def _resolve(said: list[_Said]) -> tuple[dict[str, float], dict[str, tuple[str, ...]], tuple[str, ...]]:
    """Per category and person (a statement naming no one counts for each): liked, disliked or unclear (both ways
    with no newer dated line to settle it); then across the two: all liked is liked, all disliked is disliked, a mix
    is split. Unclear and split stay neutral."""
    weights: dict[str, float] = {}
    who: dict[str, tuple[str, ...]] = {}
    split: list[str] = []
    for tag in dict.fromkeys(s.tag for s in said):
        mine = [s for s in said if s.tag == tag]
        verdicts = {person: _verdict([s for s in mine if person in s.people]) for person in ("self", "wife")}
        known = {p: v for p, v in verdicts.items() if v is not None}
        if not known:
            continue
        if all(v > NEUTRAL for v in known.values()):
            weights[tag] = max(known.values())
            named = [p for p in known if any(s.named and s.liked and p in s.people for s in mine)]
            who[tag] = ("both",) if len(named) == 2 else tuple(named)
        elif all(v < NEUTRAL for v in known.values()):
            weights[tag] = DISLIKED
        else:
            split.append(tag)
    return weights, who, tuple(split)


def _side(said: list[tuple[date | None, bool]]) -> bool | None:
    """Liked (True), disliked (False) or unclear (None) from dated statements: one way is that way; both ways go to
    the newer dated side, and are unclear when either side is undated or both last spoke on the same day. None for
    no statement."""
    liked = [on for on, ok in said if ok]
    disliked = [on for on, ok in said if not ok]
    if not liked or not disliked:
        return bool(liked) if said else None
    last_liked = max((on for on in liked if on), default=None)
    last_disliked = max((on for on in disliked if on), default=None)
    if last_liked is None or last_disliked is None or last_liked == last_disliked:
        return None
    return last_liked > last_disliked


def _verdict(said: list[_Said]) -> float | None:
    """One person's weight for one category: None when unclear or never said. Only the likes after the last dislike
    count towards degree and repeats."""
    side = _side([(s.on, s.liked) for s in said])
    if side is None or side is False:
        return None if side is None else DISLIKED
    last_disliked = max((s.on for s in said if not s.liked and s.on), default=None)
    liked = [s for s in said if s.liked and (last_disliked is None or (s.on is not None and s.on > last_disliked))]
    lines = len({s.line for s in liked})
    base = STRONG if any(s.strong for s in liked) or lines > 1 else LIKED
    return base + min(MAX_REPEAT_BONUS, REPEAT_BONUS * (lines - 1))


def _who(text: str) -> str:
    return next((person for person, pattern in _WHO if pattern.search(text)), "")


def _reasons(text: str) -> list[str]:
    """REASONS a line praises, outside its negative and not-seen clauses."""
    kept = " ".join(c for s in _SENTENCE.split(text) for c in _CLAUSE.split(s)
                    if c and not UNSEEN.search(c) and not any(n in c for n in NEGATIVE))
    return [key for key, (_, words) in REASONS.items() if any(w in kept for w in words)]


def venues_in(text: str) -> list[str]:
    """The VENUES names `text` holds, each as a word of its own, in the order the text names them; a longer name's
    span is not read again ("코엑스 아쿠아리움" is not also "코엑스")."""
    found: dict[str, int] = {}
    for name, pattern in _VENUE:
        for match in list(pattern.finditer(text)):
            found.setdefault(name, match.start())
            text = text[:match.start()] + " " * (match.end() - match.start()) + text[match.end():]
    return sorted(found, key=found.__getitem__)


def _venues(text: str) -> list[tuple[str, bool]]:
    """(venue, liked) for each VENUES name in a clause, settled by the first clause from it onwards in its sentence
    that judges: a negative word makes it disliked, a like cue liked ("에버랜드와 롯데월드 모두 좋았어"), and none
    leaves it out ("에버랜드는 좋았고 롯데월드에 갔어" says nothing of 롯데월드). A not-seen clause stops the search."""
    out: list[tuple[str, bool]] = []
    for sentence in _SENTENCE.split(text):
        clauses = [c for c in _CLAUSE.split(sentence) if c and c.strip()]
        for i, clause in enumerate(clauses):
            verdict = None
            for later in clauses[i:]:
                if UNSEEN.search(later):
                    break
                if any(n in later for n in NEGATIVE):
                    verdict = False
                    break
                if any(cue in later for cue in LIKE_CUES):
                    verdict = True
                    break
            out += [(name, verdict) for name in venues_in(clause) if verdict is not None]
    return out


def load(folder: Path) -> Profile:
    """The profile of the memory in `folder` (the taste topic included, read here by code only).

    Raises:
        OSError, UnicodeError: a memory file could not be read.
    """
    return profile(memory.load(folder, private=("taste",)))


def summary_facts(folder: Path) -> list[memory.Fact]:
    """The summary as one fact (topic SUMMARY_TOPIC), [] when nothing is known or the files cannot be read: the
    summary is a hint and must never stop the call that asked for it."""
    try:
        found = load(folder)
    except (OSError, UnicodeError) as error:
        logger.warning("taste summary left out: memory unreadable (%s)", type(error).__name__)
        return []
    text = found.summary()
    return [memory.Fact(SUMMARY_TOPIC, text, found.latest, SUMMARY_SOURCE)] if text else []


def load_shared(folder: Path) -> list[memory.Fact]:
    """What every call may read: `memory.load(folder)` (the private topics left out) and then the taste summary.

    Raises:
        OSError, UnicodeError: a shared memory file could not be read (as `memory.load`).
    """
    return memory.load(folder) + summary_facts(folder)


def liked_labels(db: Path) -> list[str]:
    """The labels of the liked categories, strongest first: coarse words such as "인문·책" that say nothing of the
    sentences behind them, for a call that may carry no memory text (the Netflix picks). [] when the memory cannot be
    read or decoded: the hint is optional and must never stop the mail that asked for it (Codex review 2026-11-29)."""
    try:
        found = load(memory.directory(db))
    except (OSError, UnicodeError):
        return []
    return [TAGS[tag][0] for tag in found.liked()]


def render(found: Profile) -> list[str]:
    """The client's own listing (`smith memory taste`): every category by domain, with the line that named it."""
    if not (found.weights or found.split or found.places or found.avoided):
        return ["아직 기억된 취향이 없습니다. 모든 분류를 고르게 봅니다."]
    lines = []
    for label, tags in DOMAINS.values():
        rows = []
        for tag in tags:
            if tag in found.split:
                rows.append(f"  갈림 · {TAGS[tag][0]}: \"{found.basis[tag]}\"")
            elif tag in found.weights:
                w = found.weights[tag]
                level = "아주 좋아함" if w >= STRONG else "좋아함" if w >= LIKED else "덜 좋아함"
                rows.append(f"  {level} · {found.describe(tag)}: \"{found.basis[tag]}\"")
        if rows:
            lines += [f"[{label}]", *rows]
    if found.places:
        lines.append("좋았다고 한 곳: " + ", ".join(found.places))
    if found.avoided:
        lines.append("별로라고 한 곳: " + ", ".join(found.avoided))
    lines.append(f"그 밖의 분류는 중립({NEUTRAL})으로 봅니다. 메일·편지 호출에는 고정 낱말 요약만 갑니다:")
    lines.append(found.summary())
    return lines
