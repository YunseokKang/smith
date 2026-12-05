"""The household's own deadlines read from the ledger, for the daily mail's 재무 날짜 card (FR-67).

The statutory tax calendar (`daily.TAX_CALENDAR`) is the same for every household; this module adds the dates that
are this household's: a loan's or a lease's maturity, the last day to tell a tenant the lease will not renew on the
same terms, a stock option's last exercise day, and the year-end pension-credit deadline while a member's credit room
is still open. Each line is a label, a date and what there is to decide; never an amount, an institution or an account
(FR-30: no financial figures in the daily thread). A line shows every day inside the window and once on the heads-up
days before it, so a long lead (a lease) is seen months ahead without a daily repeat.
"""
import calendar
from datetime import date
from decimal import Decimal
from typing import Any

from smith import pension, tax
from smith.payload import LedgerView
from smith.records import Kind

HEADS_UP = (90, 60, 30)   # Days before a date on which its line shows once, outside the daily window.
YEAR_END_WINDOW = 31      # The pension deadline shows through December: a transfer takes days to arrange.
# Liability category -> (label, what the date asks of the household). A category not listed reads as a plain loan.
_LOANS = {
    "mortgage": ("주택담보대출 만기", "연장·상환 방법을 정할 때"),
    "jeonse_loan": ("전세대출 만기", "연장·상환 방법을 정할 때"),
    "credit_loan": ("신용대출 만기", "연장·상환 방법을 정할 때"),
    "credit_line": ("마이너스통장 만기", "연장하면 금리·한도가 다시 정해짐"),
    "policy_loan": ("보험계약대출 만기", "연장·상환 방법을 정할 때"),
    "lease_deposit_obligation": ("전세 만기(보증금 반환)", "보증금 돌려줄 돈 준비"),
}
NOTICE_MONTHS = 2   # 주택임대차보호법 제6조: a landlord's notice of non-renewal or new terms is due 6 to 2 months before.


def household(view: LedgerView, today: date, ahead: int) -> list[dict[str, Any]]:
    """The lines due today: {"date", "label", "days", "note"}, nearest first. A record without a date adds nothing."""
    found = [*_maturities(view, ahead), *_pension_year_end(view, today)]
    lines = []
    for on, label, note, window in found:
        days = (on - today).days
        if 0 <= days <= window or days in HEADS_UP:
            lines.append({"date": on, "label": label, "days": days, "note": note})
    return sorted(lines, key=lambda line: (line["date"], line["label"]))


def _maturities(view: LedgerView, ahead: int) -> list[tuple[date, str, str, int]]:
    found = []
    for record in view.records:
        f = record.fields
        who = "" if record.owner_id == "self" else f" ({pension.owner_label(record.owner_id)})"
        if record.kind is Kind.LIABILITY and f.get("maturity"):
            due = date.fromisoformat(f["maturity"])
            label, note = _LOANS.get(f["category"], ("대출 만기", "연장·상환 방법을 정할 때"))
            found.append((due, label + who, note, ahead))
            if f["category"] == "lease_deposit_obligation":
                found.append((_months_before(due, NOTICE_MONTHS), "전세 갱신 통지 마감" + who,
                              "갱신 거절·조건 변경은 만기 6~2개월 전에 알려야 함(주택임대차보호법 제6조)", ahead))
        elif (record.kind is Kind.CASHFLOW and f.get("category") == "stock_compensation" and f.get("expires_on")
              and not f.get("received_on")):
            found.append((date.fromisoformat(f["expires_on"]), "스톡옵션 행사 마감" + who, "행사할지 정할 때", ahead))
    return found


def _pension_year_end(view: LedgerView, today: date) -> list[tuple[date, str, str, int]]:
    """The year's last day for each member with a pension account whose credit room the ledger shows open. The room
    is a reading of the recorded transfers: one paid outside them makes it smaller, so the note says 원장 기준. A
    member with no transfer linked to a pension account this year, or one in a currency without a rate, gets 확인 필요:
    the payments may simply be unrecorded or unlinked (Codex review 2026-12-05), so an open room is not claimed."""
    owners = sorted({r.owner_id for r in view.records
                     if r.kind is Kind.ASSET and r.fields.get("account_type") in ("pension_savings", "irp")})
    found = []
    for owner in owners:
        facts = tax.facts(view, today, None, owner)
        if facts["pension_unconverted"] or facts["pension_savings_paid"] + facts["irp_paid"] <= Decimal(0):
            note = "올해 납입이 원장에 없거나 계좌와 이어지지 않아 남은 공제 한도를 알 수 없음, 확인 필요"
        elif tax.pension_plan(facts)["irp_room"] > Decimal(0):
            note = "올해 공제 한도가 남아 있음(원장 기준)"
        else:
            continue
        found.append((date(today.year, 12, 31), "연금계좌 세액공제 납입 마감",
                      f"{pension.owner_label(owner)}: {note}", YEAR_END_WINDOW))
    return found


def _months_before(day: date, months: int) -> date:
    """The same day `months` earlier, or that month's last day when it is shorter (05-31 minus 3 is 02-28)."""
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))
