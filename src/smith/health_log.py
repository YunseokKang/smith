"""What the client reports each week by replying to the health letter (FR-38, user decision 2026-11-22): body weight,
waist and the number of days they drank. Check-up values move once a year, so these are the figures the goal dashboard
can follow from week to week; the letter asks for them every Sunday and shows what came back.

The figures are read from the client's own words by rules, never by a model and never from a model's restatement
(review 2026-11-22: a model's "remember" line could have overwritten the client's figure), and kept one record per day
in `data/health/selfreports.json` (Git-ignored, beside the health ledger). A clause about a goal, a plan, another time
or another person is not a report, nor is a value outside a plausible human range; an unknown field stays absent,
never zero. Also here: the client's recent mail statements
from `client-notes.md`, which the letter's writer reads so that what the client said last week is not ignored.
"""
import logging
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from smith import health

logger = logging.getLogger(__name__)
FILE = "selfreports"
FIELDS = ("weight_kg", "waist_cm", "drink_days")
LABELS = {"weight_kg": ("체중", "kg"), "waist_cm": ("허리둘레", "cm"), "drink_days": ("술 마신 날", "일")}
# Plausible ranges: outside them the number is something else (a goal, a loss, a typo), not a measurement.
WEIGHT_RANGE = (Decimal(30), Decimal(200))
WAIST_RANGE_CM = (Decimal(50), Decimal(150))
WAIST_INCH_BELOW = Decimal(50)   # "허리 32": a waist under 50 with no unit is inches (trouser size), converted.
INCH = Decimal("2.54")
STATEMENT_DAYS = 28
MAX_STATEMENTS = 8
_NUMBER = r"(\d{2,3}(?:\.\d{1,2})?)"
_WEIGHT = re.compile(rf"(?:체중|몸무게)[^\d\n]{{0,8}}{_NUMBER}\s*(?:kg|킬로)?|(?<![\d.]){_NUMBER}\s*(?:kg|킬로)", re.IGNORECASE)
# Clauses that are not this week's own measurement (review 2026-11-22): a goal or a plan ("60kg까지 빼고 싶다", "목표 허리
# 80", "다음 주는 금주할 계획"), another time ("예전에는 80kg였다", "3년 전 70kg") or another person ("아내 체중 55kg").
# A clause that trips one of these is skipped whole; the confirmation line in the reply shows what was recorded.
_NOT_NOW = re.compile(r"목표|계획|예정|다음\s*(?:주|달)|내년|까지|싶|하려고|할\s*게|할게|해야|빼야|줄여야|"
                      r"예전|옛날|작년|재작년|\d+\s*(?:년|개월|달)\s*전|시절|때는|였던|이었던|였을\s*때|이었을\s*때")
_NOT_ME = re.compile(r"아내|와이프|남편|배우자|아버지|어머니|엄마|아빠|부모|아이|자녀|아들|딸|친구|동료|누나|언니|오빠|동생")
_CLAUSE = re.compile(r"[,\n!?;]|\.(?!\d)")   # A decimal point is not a clause end.
_WAIST = re.compile(rf"허리(?:\s*둘레)?[^\d\n]{{0,6}}{_NUMBER}\s*(cm|센티|센치|인치|inch)?", re.IGNORECASE)
_DRINK_NONE = re.compile(r"(?:술|음주)[^.\n\d]{0,10}(?:안\s*마|못\s*마|없|0\s*(?:일|번|회|날))|금주")
_DRINK_DAYS = re.compile(r"(?:술|음주)[^.\n\d]{0,12}(?:(\d)|(한|두|세|네|다섯|여섯|일곱))\s*(?:일|번|회|날)")
_KOREAN_COUNT = {"한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7}
_STATEMENT = re.compile(r"^- (\d{4}-\d{2}-\d{2}) \(메일 답장\): (.+)$")


def parse(text: str) -> dict[str, Any]:
    """The weekly figures in a client's message: {"weight_kg": Decimal, "waist_cm": Decimal, "drink_days": int},
    each only when the message states it plausibly."""
    found: dict[str, Any] = {}
    for clause in _CLAUSE.split(text):
        if _NOT_NOW.search(clause) or _NOT_ME.search(clause):
            continue
        for field, value in _clause_figures(clause).items():
            found.setdefault(field, value)   # The first clause that states a field is the report.
    return found


def _clause_figures(clause: str) -> dict[str, Any]:
    found: dict[str, Any] = {}
    weight = _WEIGHT.search(clause)
    if weight:
        value = Decimal(weight.group(1) or weight.group(2))
        if WEIGHT_RANGE[0] <= value <= WEIGHT_RANGE[1]:
            found["weight_kg"] = value
    waist = _WAIST.search(clause)
    if waist:
        value, unit = Decimal(waist.group(1)), (waist.group(2) or "").lower()
        if unit in ("인치", "inch") or (not unit and value < WAIST_INCH_BELOW):
            value = (value * INCH).quantize(Decimal("0.1"))
        if WAIST_RANGE_CM[0] <= value <= WAIST_RANGE_CM[1]:
            found["waist_cm"] = value
    if _DRINK_NONE.search(clause):
        found["drink_days"] = 0
    else:
        drink = _DRINK_DAYS.search(clause)
        if drink:
            days = int(drink.group(1)) if drink.group(1) else _KOREAN_COUNT[drink.group(2)]
            if 0 <= days <= 7:
                found["drink_days"] = days
    return found


def record(folder: Path, text: str, *, on: date, source: str) -> dict[str, Any]:
    """Keep the weekly figures stated in `text` (the client's own message) under the day `on`; a second message the
    same day adds to or corrects that day's record. Returns the fields recorded, {} when the text states none.

    Raises:
        HealthError: the figures could not be stored (another write holds the folder lock, or the file is broken).
            "Nothing stated" and "not stored" are different outcomes: the caller must not finish the reply as if
            the figures were kept (review 2026-11-22).
    """
    found = parse(text)
    if not found:
        return {}
    with health._locked(folder):   # noqa: SLF001 - the health folder's one write lock.
        rows = _raw(folder)
        row = next((r for r in rows if r.get("on") == on.isoformat()), None)
        if row is None:
            row = {"on": on.isoformat(), "source": source}
            rows.append(row)
        row.update({key: str(value) for key, value in found.items()})
        _validate(rows)
        health._write_all(folder, {FILE: {"reports": sorted(rows, key=lambda r: r["on"])}})   # noqa: SLF001
    return found


def load(folder: Path) -> list[dict[str, Any]]:
    """Every report in date order: {"on": date, "weight_kg": Decimal | None, "waist_cm": Decimal | None,
    "drink_days": int | None, "source": str}.

    Raises:
        HealthError: the file is unreadable or holds a record outside the rules.
    """
    return _validate(_raw(folder))


def _raw(folder: Path) -> list[dict[str, Any]]:
    stored = health._read(folder / f"{FILE}.json")   # noqa: SLF001
    rows = health._list(stored, "reports")   # noqa: SLF001
    if any(not isinstance(row, dict) for row in rows):
        raise health.HealthError("selfreports: each record must be an object")
    return rows


def _validate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reports = []
    for row in rows:
        unknown = sorted(set(row) - {"on", "source", *FIELDS})
        if unknown:
            raise health.HealthError(f"selfreports: unknown key(s) {', '.join(unknown)}")
        try:
            report: dict[str, Any] = {"on": date.fromisoformat(str(row.get("on"))), "source": str(row.get("source") or ""),
                                      "weight_kg": None if row.get("weight_kg") is None else Decimal(str(row["weight_kg"])),
                                      "waist_cm": None if row.get("waist_cm") is None else Decimal(str(row["waist_cm"])),
                                      "drink_days": None if row.get("drink_days") is None else int(str(row["drink_days"]))}
        except (ValueError, ArithmeticError):
            raise health.HealthError(f"selfreports: unreadable record for {row.get('on')!r}") from None
        if ((report["weight_kg"] is not None and not WEIGHT_RANGE[0] <= report["weight_kg"] <= WEIGHT_RANGE[1])
                or (report["waist_cm"] is not None and not WAIST_RANGE_CM[0] <= report["waist_cm"] <= WAIST_RANGE_CM[1])
                or (report["drink_days"] is not None and not 0 <= report["drink_days"] <= 7)):
            raise health.HealthError(f"selfreports: a value out of range on {report['on']}")
        reports.append(report)
    return sorted(reports, key=lambda r: r["on"])


def view(reports: list[dict[str, Any]], day: date) -> dict[str, Any]:
    """What the letter of `day` shows: the latest value of each field with its day, the one before it, whether a
    report came in during the seven days up to `day`, and how many whole weeks have passed without one (None: the
    client has never reported)."""
    past = [r for r in reports if r["on"] <= day]
    latest: dict[str, Any] = {}
    for field in FIELDS:
        having = [r for r in past if r[field] is not None]
        if having:
            latest[field] = {"value": having[-1][field], "on": having[-1]["on"],
                             "previous": None if len(having) < 2 else {"value": having[-2][field], "on": having[-2]["on"]}}
    week = [r for r in past if r["on"] >= day - timedelta(days=7)]
    return {"latest": latest, "reported_this_week": bool(week),
            "fields_this_week": [f for f in FIELDS if any(r[f] is not None for r in week)],
            "weeks_silent": None if not past else (day - past[-1]["on"]).days // 7}


def statements(folder: Path, day: date) -> list[dict[str, str]]:
    """What the client wrote about their own body or habits in mail replies over the last STATEMENT_DAYS, newest last
    (the lines `health_qa.note` appended to client-notes.md). Notes typed in a development session are not read: what
    they hold is entered into the ledger itself."""
    file = folder / "client-notes.md"
    if not file.exists():
        return []
    found = []
    for line in file.read_text(encoding="utf-8").splitlines():
        match = _STATEMENT.match(line.strip())
        if not match:
            continue
        try:
            on = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if day - timedelta(days=STATEMENT_DAYS) <= on <= day:
            found.append({"on": on.isoformat(), "text": match.group(2).strip()[:200]})
    return found[-MAX_STATEMENTS:]


def inputs(folder: Path, day: date) -> dict[str, Any]:
    """The client's side of the letter of `day`, read once: {"reports": [...], "statements": [...]}. A broken report
    file is reported as empty with a warning rather than stopping the letter."""
    try:
        reports = load(folder)
    except health.HealthError as error:
        logger.warning("health self-reports unreadable: %s", error)
        reports = []
    return {"reports": reports, "statements": statements(folder, day)}
