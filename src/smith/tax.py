"""Tax view of the household (requirement FR-17): deterministic calculations and rule notes.

Smith reasons about after-tax outcomes: which account a won should go into, when gains should be
realized, and how housing, marriage registration and gifts interact with tax rules. Every rule below is
an explicit constant tagged with the tax year it reflects; the report's footer names that year and asks to
confirm current law once (user decision 2026-11-02: not per sentence) because the rules change (the 2026
tax bill was still pending when these were written). Amounts are computed
here; the narrative stage may explain them but never produces new ones.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from smith.fmt import percent, short_won
from smith.payload import LedgerView, base_amount, unrealized_gain, won
from smith.records import COMPENSATION_CATEGORIES, INFLOW_CATEGORIES, Kind
from smith.summary import recurring_active

RULES_YEAR = 2026
RULES_CHECKED = "2026-10-05"
SOURCES = {
    "pension": ("소득세법 제59조의3(연금계좌세액공제)",
                "https://law.go.kr/lsLinkCommonInfo.do?chrClsCd=010202&lsJoLnkSeq=1030454707"),
    "overseas": ("국세청 국외주식 양도소득세 안내", "https://d.nts.go.kr/yeosu/na/ntt/selectNttInfo.do?mi=2201&nttSn=1350890"),
    "home": ("국세청 고가주택 양도차익 계산요령", "https://www.nts.go.kr/nts/cm/cntnts/cntntsView.do?cntntsId=8799&mi=12271"),
    "year_end": ("국세청 연말정산 안내(혼인세액공제 포함)",
                 "https://www.nts.go.kr/nts/cm/cntnts/cntntsView.do?cntntsId=7875&mi=6467"),
    "earned": ("소득세법 제47조(근로소득공제)·제55조(세율)", "https://www.law.go.kr/법령/소득세법/제55조"),
    # Checked 2026-11-21 against the text in force from 2026-07-01 (the rest of the table: RULES_CHECKED).
    "pension_income": ("소득세법 제47조의2(연금소득공제)·제14조·제64조의4(사적연금 분리과세)·제129조(원천징수세율)",
                       "https://www.law.go.kr/법령/소득세법/제47조의2"),
    # A government proposal, not law: named beside the home capital-gains estimates (GAINS_PENDING). Read 2026-11-22.
    "gains_reform": ("재정경제부 2026년 세제개편안(정책브리핑 2026-08-03, 정부안)",
                     "https://www.korea.kr/news/policyNewsView.do?newsId=148969278"),
}
MARRIAGE_CREDIT = Decimal(500_000)    # Per person, once, for marriages registered in 2024-2026.
# Pension accounts (소득세법 제59조의3): credit base 6M for pension savings, 9M with IRP; 13.2% effective
# (12% income tax + local tax) above 55M won gross pay, 16.5% at or below.
PENSION_SAVINGS_LIMIT = Decimal(6_000_000)
PENSION_TOTAL_LIMIT = Decimal(9_000_000)
CREDIT_RATE_HIGH, CREDIT_RATE_LOW = Decimal("0.132"), Decimal("0.165")
CREDIT_PAY_LINE = Decimal(55_000_000)   # Gross pay at or below this earns the 16.5% rate.
# Overseas listed shares: 22% (incl. local tax) on net gains above a 2.5M won yearly basic deduction.
OVERSEAS_DEDUCTION, OVERSEAS_RATE = Decimal(2_500_000), Decimal("0.22")
# ISA (general type): 2M won of net income tax-free after three years, 9.9% above; 20M won yearly payment
# limit; moving the matured balance to a pension account adds a 10% credit base up to 3M won.
ISA_TAX_FREE, ISA_TRANSFER_CREDIT_CAP = Decimal(2_000_000), Decimal(3_000_000)
INTEREST_TAX = Decimal("0.154")
FINANCIAL_INCOME_THRESHOLD = Decimal(20_000_000)  # Interest and dividends above this are taxed progressively.
HIGH_VALUE_HOME = Decimal(1_200_000_000)          # One-home exemption covers the price up to this.
MARRIAGE_MERGE_YEARS = 10                          # Sell either home within this many years of marriage.
MARRIAGE_GIFT_EXTRA = Decimal(100_000_000)         # Extra gift exemption within 2 years around registration.
SAVINGS_INSURANCE_MONTHLY_CAP = Decimal(1_500_000)  # Tax-free if <= this monthly, paid 5+ and kept 10+ years.
# Retirement: spending in today's won, real return and withdrawal rate are assumptions shown to the reader.
REAL_RETURN, WITHDRAWAL_RATE = Decimal("0.03"), Decimal("0.04")
# Capital gains on homes: progressive brackets (taxable base upper bound, rate, quick deduction), local tax
# 10% on top; one-home long-term deduction 4% a year each for holding (3+ years) and residence (2+ years),
# 40% caps; otherwise 2% a year from 3 years, 30% cap; 2.5M won basic deduction.
CGT_BRACKETS = ((14_000_000, "0.06", 0), (50_000_000, "0.15", 1_260_000), (88_000_000, "0.24", 5_760_000),
                (150_000_000, "0.35", 15_440_000), (300_000_000, "0.38", 19_940_000), (500_000_000, "0.40", 25_940_000),
                (1_000_000_000, "0.42", 35_940_000), (None, "0.45", 65_940_000))
CGT_BASIC_DEDUCTION = Decimal(2_500_000)
# The 2026 tax bill (announced 2026-08-03) would turn the long-term deduction from holding years to residence years
# and cap the deducted amount, for sales from GAINS_PENDING_FROM after a year's deferral. Its figures kept moving in
# the reports of November 2026 and it was not law on 2026-11-22, so it is named beside every estimate, not computed
# (letter review 2026-11-22: the weekly briefs carried it and no letter said it; the household plans to sell in
# 2028). The law watch (FR-54) tells the report when 소득세법 changes: compute the new rule then and drop this.
GAINS_PENDING_FROM = 2028
GAINS_PENDING = ("정부의 2026년 세제개편안은 양도세 장기보유특별공제(집을 오래 가진 만큼 차익에서 빼 주는 공제)를 "
                 f"{GAINS_PENDING_FROM}년부터 보유 기간이 아니라 거주 기간 중심으로 바꾸고 공제액에 상한을 두는 내용이며, 아직 법이 "
                 f"아닙니다. 이 양도세 추정은 현행법 기준이라, 법이 확정되면 {GAINS_PENDING_FROM}년 이후에 파는 집의 세금을 새 기준으로 "
                 "다시 계산합니다.")
# Earned income (소득세법 제47조): the employment-income deduction by band of gross pay (band upper bound,
# rate), capped at 20M won; the taxable base then meets the same basic rates as above (제55조).
EARNED_DEDUCTION = ((5_000_000, "0.7"), (15_000_000, "0.4"), (45_000_000, "0.15"), (100_000_000, "0.05"), (None, "0.02"))
EARNED_DEDUCTION_CAP = Decimal(20_000_000)
# Without the client's base salary, extra pay is assumed to fall in the 38% bracket (150M-300M won taxable).
ASSUMED_MARGINAL_RATE = Decimal("0.38")
# Employee health, long-term care and employment insurance on extra pay (about 5%); the national pension is
# assumed to be at its monthly ceiling already, so a bonus adds none.
PAYROLL_INSURANCE_RATE = Decimal("0.05")
# Pensions taxed with the person's other income (종합과세, 소득세법 제47조의2): the pension-income deduction by band of
# the year's taxable pensions (band upper bound, deduction at the band's floor, rate on the part above the floor),
# capped at 9M won; then the person's own basic deduction (제50조).
PENSION_DEDUCTION = ((3_500_000, 0, "1"), (7_000_000, 3_500_000, "0.4"), (14_000_000, 4_900_000, "0.2"),
                     (None, 6_300_000, "0.1"))
PENSION_DEDUCTION_CAP = Decimal(9_000_000)
PERSONAL_DEDUCTION = Decimal(1_500_000)
_MONTHS = {"monthly": 1, "quarterly": 3, "annual": 12}


def progressive(base: Decimal) -> Decimal:
    """National income tax at the basic rates (소득세법 제55조) on a taxable base, before local tax."""
    for upper, rate, quick in CGT_BRACKETS:
        if upper is None or base <= upper:
            return max(Decimal(0), base * Decimal(rate) - quick)
    raise AssertionError("the last bracket has no upper bound")


def earned_income_tax(pay: Decimal) -> Decimal:
    """Income tax plus local tax on a year's gross pay, after only the employment-income deduction.

    Personal and other deductions are left out: they lower the base a little but rarely the bracket that
    extra pay falls in, which is what `extra_pay_withholding` needs."""
    deduction, lower = Decimal(0), Decimal(0)
    for upper, rate in EARNED_DEDUCTION:
        top = pay if upper is None else min(pay, Decimal(upper))
        deduction += max(Decimal(0), top - lower) * Decimal(rate)
        if upper is None or pay <= upper:
            break
        lower = Decimal(upper)
    return progressive(max(Decimal(0), pay - min(deduction, EARNED_DEDUCTION_CAP))) * Decimal("1.1")


def pension_income_tax(pensions: Decimal) -> Decimal:
    """Income tax plus local tax on a year's taxable pensions taxed together (종합과세) when they are the person's
    only such income: after the pension-income deduction and the person's own basic deduction, nothing else.

    Other deductions and credits are left out (the result is a little high), and so is any other income taxed
    together (pay, a business, interest and dividends above their threshold), which would lift the bracket."""
    deduction, floor = Decimal(0), Decimal(0)
    for upper, base, rate in PENSION_DEDUCTION:
        if upper is None or pensions <= upper:
            deduction = Decimal(base) + (pensions - floor) * Decimal(rate)
            break
        floor = Decimal(upper)
    taxable = pensions - min(deduction, PENSION_DEDUCTION_CAP) - PERSONAL_DEDUCTION
    return progressive(max(Decimal(0), taxable)) * Decimal("1.1")


def extra_pay_withholding(amount: Decimal, *, pay_before: Decimal | None) -> tuple[Decimal, str]:
    """(tax and insurance, basis) on extra pay (a bonus or shares) of `amount` gross.

    With `pay_before`, the year's gross pay before this payment, the tax is the increase in the year's
    earned-income tax: a large bonus climbs the brackets. Without it the assumed marginal rate applies.
    The amount withheld on payday differs; this is the year's final cost after the settlement."""
    insurance = amount * PAYROLL_INSURANCE_RATE
    if pay_before is None:
        return amount * ASSUMED_MARGINAL_RATE * Decimal("1.1") + insurance, "assumed"
    return earned_income_tax(pay_before + amount) - earned_income_tax(pay_before) + insurance, "estimated"


@dataclass(frozen=True)
class Note:
    """A tax strategy point that is not a single action: what the rule is and what it means here. `household` marks
    a point about both members (marriage, gifts, the other member's home): a per-person letter shows it in the
    household's group, never among the reader's own (report design §42)."""
    title: str
    body: str
    when: str
    certainty: str
    household: bool = False


def facts(view: LedgerView, today: date, household: dict[str, Any] | None, owner: str = "self") -> dict[str, Any]:
    """Tax-relevant facts computed from the ledger and the local household profile, for one taxpayer (`owner`, the
    client by default; the household pension stack reads each member's credit split, report design §42)."""
    household = household or {}
    # Credits, limits and capital-gains netting are per taxpayer: only that taxpayer's own records count.
    mine = [r for r in view.records if r.owner_id == owner]
    accounts = {r.record_id: r.fields.get("account_type") for r in mine if r.kind is Kind.ASSET}
    contributions: dict[str, Decimal] = {}
    unconverted = 0  # Pension assets or contributions without an FX rate: left out, and said so.
    for r in mine:
        f = r.fields
        if r.kind is not Kind.CASHFLOW or f["category"] != "internal_transfer" or not f.get("target_record_id"):
            continue
        kind = accounts.get(f["target_record_id"])
        amount = base_amount(view, r)
        if kind is None:
            continue
        if amount is None:
            unconverted += kind in ("pension_savings", "irp")
            continue
        if f["frequency"] == "once":
            per_month = Decimal(0)
            total = amount if date.fromisoformat(f["start_date"]).year == today.year else Decimal(0)
        else:
            # An ended standing transfer still counts in this year's total, never in the monthly plan; nor does one
            # that starts later (Codex review 2026-11-08: a 2040 transfer was split as if paid from today). The same
            # reading as the pension stack's contributions.
            per_month = amount / _MONTHS[f["frequency"]] if recurring_active(f, today) else Decimal(0)
            total = amount / _MONTHS[f["frequency"]] * _months_in_year(f, today.year)  # Paid and still due this year.
        contributions[kind] = contributions.get(kind, Decimal(0)) + total
        contributions[f"{kind}:monthly"] = contributions.get(f"{kind}:monthly", Decimal(0)) + per_month
    pensions = [base_amount(view, r) for r in mine
                if r.kind is Kind.ASSET and r.fields.get("account_type") in ("pension_savings", "irp")]
    unconverted += sum(1 for amount in pensions if amount is None)
    # Hermes-managed positions are never proposed for sale; their realized gains still share the yearly
    # deduction, which the harvest proposal says (`hermes_us`).
    listed = [r for r in mine if r.kind is Kind.ASSET and r.fields.get("market") == "US" and r.fields.get("symbol")]
    us = [r for r in listed if r.fields.get("managed_by") != "hermes"]
    gains = [unrealized_gain(view, r) for r in us]
    known = [g for g in gains if g is not None]
    # This year's US sales seen in the broker sync share the yearly deduction (realized.sales: estimated prices).
    sold = [sale for sale in view.sales if sale.owner_id == owner and sale.market == "US"]
    return {
        "today": today, "year": today.year,
        "pension_savings_paid": contributions.get("pension_savings", Decimal(0)),
        "irp_paid": contributions.get("irp", Decimal(0)),
        "pension_monthly": contributions.get("pension_savings:monthly", Decimal(0)) + contributions.get("irp:monthly", Decimal(0)),
        "savings_monthly": contributions.get("pension_savings:monthly", Decimal(0)),
        "irp_monthly": contributions.get("irp:monthly", Decimal(0)),
        "has_irp": "irp" in accounts.values(), "has_isa": "isa" in accounts.values(),
        "us_gains": sum((g for g in known if g > 0), Decimal(0)), "us_losses": sum((g for g in known if g < 0), Decimal(0)),
        "us_unknown": len(gains) - len(known), "us_positions": len(us),
        # The positions with a gain, for the shares to sell (harvest_lots): symbol, shares held, gain in won.
        "us_lots": _lots(us, gains),
        "us_sales": sold, "us_sales_since": view.sales_since,
        # One sale without a won gain (no FX rate, or an unclear move between accounts) makes the year's total
        # unknown, not smaller: a missing sale may be a gain or a loss (review 2026-11-03).
        "us_realized_unknown": sum(1 for sale in sold if sale.gain_won is None),
        "us_realized": (None if any(sale.gain_won is None for sale in sold)
                        else sum((sale.gain_won for sale in sold), Decimal(0))),
        "hermes_managed": any(r.fields.get("managed_by") == "hermes" for r in mine if r.kind is Kind.ASSET),
        "homes": [(r.owner_id, base_amount(view, r), r.fields.get("occupancy")) for r in view.records
                  if r.kind is Kind.ASSET and r.fields["category"] == "real_estate"],
        "home_records": [{"record_id": r.record_id, "owner": r.owner_id, "value": base_amount(view, r),
                          "occupancy": r.fields.get("occupancy"),
                          **{k: (household.get("properties") or {}).get(r.record_id, {}).get(k)
                             for k in ("acquired_year", "acquired_price", "residence_years")}}
                         for r in view.records if r.kind is Kind.ASSET and r.fields["category"] == "real_estate"],
        # The taxpayer's own premiums and recurring income: the insurance review weighs a person's policies against
        # that person's pay, not the household's (§42: the spouse's pay diluted the share, and the spouse's letter
        # showed the client's policy).
        "premiums": [(base_amount(view, r), r.fields["frequency"], r.fields["start_date"]) for r in mine
                     if r.kind is Kind.CASHFLOW and r.fields["category"] == "insurance_premium"],
        "premiums_running": [(base_amount(view, r), r.fields["frequency"], r.fields["start_date"]) for r in mine
                             if r.kind is Kind.CASHFLOW and r.fields["category"] == "insurance_premium"
                             and recurring_active(r.fields, today)],
        "monthly_income": _monthly_income(view, mine, today),
        # Known amounts only; `pension_unconverted` > 0 makes every figure built on these a lower bound.
        "pension_assets": sum((a for a in pensions if a is not None), Decimal(0)),
        "pension_unconverted": unconverted,
        "birth_year": household.get("birth_year"), "monthly_spend": household.get("retirement_monthly_spend"),
        "married": household.get("marriage_registered"), "cohabiting": household.get("cohabiting"),
    }


def _lots(records: list[Any], gains: list[Decimal | None]) -> list[dict[str, Any]]:
    """One lot per symbol across the accounts holding it (review 2026-11-02: per record, VOO in two accounts read
    "VOO 4주·VOO 1주"): the shares and the gain added up. A symbol with any lot of unknown gain is left out
    (its average per-share gain is unknown), as is one with no gain."""
    found: dict[str, dict[str, Any]] = {}
    unknown = set()
    for record, gain in zip(records, gains):
        symbol = record.fields["symbol"]
        if gain is None or not record.fields.get("quantity"):
            unknown.add(symbol)
            continue
        lot = found.setdefault(symbol, {"symbol": symbol, "quantity": Decimal(0), "gain": Decimal(0)})
        lot["quantity"] += Decimal(record.fields["quantity"])
        lot["gain"] += gain
    return [lot for symbol, lot in sorted(found.items())
            if symbol not in unknown and lot["gain"] > 0 and lot["quantity"] > 0]


def _monthly_income(view: LedgerView, records: list[Any], today: date) -> Decimal | None:
    """One person's recurring income running today, monthly: the income categories only (a transfer between their
    own accounts is not income, Codex review 2026-11-08), without pay not yet received or pensions not yet paying;
    None when an amount could not be converted."""
    total = Decimal(0)
    for r in records:
        f = r.fields
        if (r.kind is not Kind.CASHFLOW or f["category"] not in INFLOW_CATEGORIES or f["category"] in COMPENSATION_CATEGORIES
                or not recurring_active(f, today)):
            continue
        amount = base_amount(view, r)
        if amount is None:
            return None
        total += amount / _MONTHS[f["frequency"]]
    return total


def _months_in_year(fields: dict[str, Any], year: int) -> int:
    start = max(date.fromisoformat(fields["start_date"]), date(year, 1, 1))
    end = min(date.fromisoformat(fields["end_date"]) if fields.get("end_date") else date(year, 12, 31), date(year, 12, 31))
    return 0 if end < start else (end.year - start.year) * 12 + end.month - start.month + 1


# --- calculations behind proposals ------------------------------------------------------------------------

def pension_plan(t: dict[str, Any]) -> dict[str, Decimal]:
    """This year's credit room, and the monthly split of the standing contributions that earns the full credit
    from next year (`credit_split`) with the credit it gains over the current split (`credit_gain`, yearly base)."""
    savings, irp = t["pension_savings_paid"], t["irp_paid"]
    credited_savings = min(savings, PENSION_SAVINGS_LIMIT)
    credited = min(credited_savings + irp, PENSION_TOTAL_LIMIT)
    irp_room = max(Decimal(0), PENSION_TOTAL_LIMIT - credited_savings - irp)
    # Everything paid above what can be credited: 6M + 5M gives 11M paid, 9M credited, 2M excess.
    excess = savings + irp - credited
    now_savings, now_irp = t.get("savings_monthly", t["pension_monthly"]), t.get("irp_monthly", Decimal(0))
    next_savings, next_irp, rest = credit_split(now_savings, now_irp)
    return {"savings_paid": savings, "irp_paid": irp, "irp_room": irp_room, "excess": excess,
            "savings_excess": max(Decimal(0), savings - PENSION_SAVINGS_LIMIT), "credited": credited,
            "refund_gain": irp_room * CREDIT_RATE_HIGH, "max_refund": PENSION_TOTAL_LIMIT * CREDIT_RATE_HIGH,
            "monthly": t["pension_monthly"], "savings_monthly": now_savings, "irp_monthly": now_irp,
            "next_savings": next_savings, "next_irp": next_irp, "next_rest": rest,
            "credit_gain": yearly_credit_base(next_savings, next_irp) - yearly_credit_base(now_savings, now_irp)}


def credit_rate(gross_pay: Any) -> Decimal:
    """The pension credit rate, local tax included, for a year's gross pay: 16.5% at or below CREDIT_PAY_LINE, 13.2%
    above it, and 13.2% (the lower) while the pay is unknown."""
    return CREDIT_RATE_LOW if gross_pay and Decimal(gross_pay) <= CREDIT_PAY_LINE else CREDIT_RATE_HIGH


def credit_split(savings: Decimal, irp: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """Monthly (pension savings, IRP, rest) that earns the full pension credit with the fewest changes: pension
    savings kept up to its own limit, what that frees moved to the IRP up to the combined limit, and the part no
    credit covers (`rest`) left for another tax-advantaged account such as an ISA. 80만 + 20만 gives 50만 + 25만 and
    25만 rest; 90만 alone gives 50만 + 25만 and 15만 rest; 30만 + 0 is already optimal (review 2026-10-23: the split
    used fixed limits and proposed 75만 for a 60만 budget)."""
    savings_cap, total_cap = PENSION_SAVINGS_LIMIT / 12, PENSION_TOTAL_LIMIT / 12
    kept = min(savings, savings_cap)
    to_irp = min(irp + savings - kept, total_cap - kept)
    return kept, to_irp, savings + irp - kept - to_irp


def yearly_credit_base(savings_monthly: Decimal, irp_monthly: Decimal) -> Decimal:
    """The yearly contributions the pension credit covers for a standing monthly split."""
    return min(min(savings_monthly * 12, PENSION_SAVINGS_LIMIT) + irp_monthly * 12, PENSION_TOTAL_LIMIT)


_UNCLEAR = {"moved": "the same stock grew in another account around the fall: a move or a buy-back, so the gain is unknown",
            "cost-changed": "the average cost changed with the fall: a split or another trade, so the gain is unknown",
            "pending": "fell in the last 7 days while the owner has another broker account: may still arrive there"}


def realized_payload(view: LedgerView) -> dict[str, Any]:
    """This year's listed-stock sales the broker sync saw (realized.sales), for the model. The client's own US total
    and the deduction left are computed here; the model only reads them (client reply 2026-11-03)."""
    mine = [sale for sale in view.sales if sale.owner_id == "self" and sale.market == "US"]
    # A sale without a won amount makes the total unknown, not smaller (an unknown amount is never zero).
    realized = (None if any(sale.gain_won is None for sale in mine)
                else sum((sale.gain_won for sale in mine), Decimal(0)))
    return {
        "scope": ("sales seen in the Toss brokerage sync since covered_since; other brokerages are not included; "
                  "estimated_price is the last quote before the sale, not the fill, so gains are estimates"),
        "covered_since": None if view.sales_since is None else view.sales_since.date().isoformat(),
        "sales": [{"owner": view.owner_aliases.get(sale.owner_id, "household_member"), "symbol": sale.symbol,
                   "name": sale.name, "market": sale.market, "currency": sale.currency,
                   "quantity": str(sale.quantity), "average_cost": str(sale.average_cost),
                   "estimated_price": str(sale.price),
                   "sold_between": [sale.held_at.date().isoformat(), sale.seen_at.date().isoformat()],
                   "gain": None if sale.gain is None else str(sale.gain), "gain_won": won(sale.gain_won),
                   **({"unclear": _UNCLEAR[sale.unclear]} if sale.unclear else {})} for sale in view.sales],
        "self_us_realized_gain_won": won(realized),
        "self_us_deduction_left_won": None if realized is None else won(max(Decimal(0), OVERSEAS_DEDUCTION - realized)),
    }


def harvest_plan(t: dict[str, Any]) -> dict[str, Any] | None:
    """Realizing overseas gains up to the yearly basic deduction each year keeps them out of tax later. `sell`
    names the whole shares that do it (harvest_lots) and `trade_by` the last US trading day that still settles
    within the year (user review 2026-11-02: the card said neither)."""
    if t["us_positions"] == 0 or t["us_gains"] <= 0:
        return None
    net = t["us_gains"] + t["us_losses"]
    # What this year's sales already used (a net loss widens the room); selling only positions with gains: losses
    # still held are not netted until they are sold too.
    # A sale whose gain could not be put in won leaves the room unknown (None), never the whole deduction (review
    # 2026-11-03): nothing is proposed for sale then.
    realized = t.get("us_realized", Decimal(0))
    room = None if realized is None else OVERSEAS_DEDUCTION - realized
    realize = Decimal(0) if room is None else max(Decimal(0), min(t["us_gains"], room))
    sell = harvest_lots(t.get("us_lots") or [], realize)
    return {"gains": t["us_gains"], "losses": t["us_losses"], "net": net, "realize": realize,
            "realized": realized, "room": room,
            "saving": realize * OVERSEAS_RATE, "unknown": Decimal(t["us_unknown"]),
            "tax_if_all_sold": None if realized is None else max(Decimal(0), net + realized - OVERSEAS_DEDUCTION) * OVERSEAS_RATE,
            "sell": sell, "sold_gain": sum((s["gain"] for s in sell), Decimal(0)), "trade_by": us_year_end_trade_day(t["year"])}


# Assumption: a further position whose shares add less gain than this is not worth another sale and purchase
# (the real ledger's second position added about 30 thousand won, user review 2026-11-02).
HARVEST_EXTRA_MIN = Decimal(300_000)


def harvest_lots(lots: list[dict[str, Any]], cap: Decimal) -> list[dict[str, Any]]:
    """Whole shares whose gain stays within `cap`, from the position with the largest gain first (fewest
    trades): [{"symbol", "shares", "gain"}]. A share whose own gain exceeds what is left is skipped, so the
    total never passes the deduction, and a further position adding less than HARVEST_EXTRA_MIN is left out;
    empty when no single share fits."""
    left, found = cap, []
    for lot in sorted(lots, key=lambda x: (-x["gain"], x["symbol"])):
        per_share = lot["gain"] / lot["quantity"]
        shares = min(int(lot["quantity"]), int(left / per_share)) if per_share > 0 else 0
        if shares <= 0:
            continue
        gain = per_share * shares
        if found and gain < HARVEST_EXTRA_MIN:
            continue
        found.append({"symbol": lot["symbol"], "shares": shares, "gain": gain})
        left -= gain
    return found


def us_year_end_trade_day(year: int) -> date:
    """The last US trading day whose T+1 settlement (since 2024-05-28) still falls in `year`: the business day
    before the year's last one. Korean tax counts an overseas sale on its settlement day. Business days are
    weekdays except Christmas (Friday the 24th or Monday the 26th when it falls on a weekend); the exchange does
    not close on 31 December for a New Year's Day on Saturday. Other closures before Christmas are not modelled."""
    christmas = date(year, 12, 25)
    closed = {christmas, date(year, 12, 24) if christmas.weekday() == 5 else date(year, 12, 26) if christmas.weekday() == 6
              else christmas}
    days = [date(year, 12, d) for d in range(31, 19, -1)]
    open_days = [d for d in days if d.weekday() < 5 and d not in closed]
    return open_days[1]


def capital_gains(price: Decimal, acquired: Decimal, *, held: int, lived: int, one_home: bool) -> dict[str, Decimal]:
    """Estimated tax when selling a home at `price` (amounts in won). With the one-home exemption only
    the share of the gain above HIGH_VALUE_HOME is taxed, with the larger long-term deduction."""
    gain = max(Decimal(0), price - acquired)
    if one_home:
        taxable = Decimal(0) if price <= HIGH_VALUE_HOME else gain * (price - HIGH_VALUE_HOME) / price
        rate = (min(Decimal("0.04") * held, Decimal("0.4")) if held >= 3 else Decimal(0)) + \
            (min(Decimal("0.04") * lived, Decimal("0.4")) if lived >= 2 and held >= 3 else Decimal(0))
    else:
        taxable = gain
        rate = min(Decimal("0.02") * held, Decimal("0.3")) if held >= 3 else Decimal(0)
    base = max(Decimal(0), taxable * (1 - rate) - CGT_BASIC_DEDUCTION)
    return {"gain": gain, "taxable": taxable, "deduction_rate": rate, "base": base,
            "total": progressive(base) * Decimal("1.1")}


def set_aside(extra: list[tuple[date, Decimal | None]] | None, retire_year: int | None) -> Decimal | None:
    """Expected pay usable before `retire_year`, grown at the real return until then (today's won); with no
    year, the plain total. None when any amount is unknown."""
    if extra is None:
        return None
    total = Decimal(0)
    for usable, amount in extra:
        if retire_year is not None and usable.year >= retire_year:
            continue
        if amount is None:
            return None
        total += amount if retire_year is None else amount * (1 + REAL_RETURN) ** (retire_year - usable.year)
    return total


# --- strategy notes and year-end checklist -----------------------------------------------------------------

def financial_income_guard(balance: Decimal | None, rate: Decimal | None, pay: Decimal | None,
                           dividends: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """How close deposit interest comes to the financial-income threshold (report design §20): the balance at
    which interest reaches it at `rate` (a yearly fraction, the short market rate as a deposit-rate proxy) with
    the dividends already counted, the interest on today's interest-bearing `balance`, and on it plus the expected `pay` if that were
    parked in deposits. `dividends` is that owner's yearly dividend run rate in general accounts (dividends.yearly,
    FR-45): with it the figures are interest plus dividends ("income_*"); without it, or for the holdings it lists
    as unknown, they stay lower bounds. None without a positive rate; an unknown balance or pay leaves its figures
    unknown."""
    if rate is None or rate <= 0:
        return None
    now = None if balance is None else balance * rate
    with_pay = None if balance is None or pay is None else (balance + pay) * rate
    paid = None if dividends is None else dividends["amount"]
    income = None if now is None else now + (paid or 0)
    income_with_pay = None if with_pay is None else with_pay + (paid or 0)
    # The dividends use part of the threshold: the deposit that reaches it is what interest has left (never below 0).
    room = max(FINANCIAL_INCOME_THRESHOLD - (paid or 0), Decimal(0))
    return {"rate": rate, "threshold": FINANCIAL_INCOME_THRESHOLD, "threshold_balance": room / rate,
            "balance": balance, "interest_now": now, "pay": pay, "interest_with_pay": with_pay,
            "dividends": paid, "dividends_unknown": [] if dividends is None else list(dividends["unknown"]),
            "dividends_none": [] if dividends is None else list(dividends.get("none_reported", [])),
            "dividend_parts": [] if dividends is None else list(dividends["parts"]),
            "income_now": income, "income_with_pay": income_with_pay,
            "share_now": None if income is None else income / FINANCIAL_INCOME_THRESHOLD,
            "share_with_pay": None if income_with_pay is None else income_with_pay / FINANCIAL_INCOME_THRESHOLD}


def notes(t: dict[str, Any], guards: list[tuple[str, dict[str, Any]]] = ()) -> list[Note]:
    """Tax strategy notes for the household; `guards` ((owner id, financial_income_guard) per person, the client
    first) put numbers on the financial-income note."""
    found = []
    homes = t["homes"]
    own = [h for h in homes if h[0] == "self"]
    other = [h for h in homes if h[0] != "self"]
    if own and other and t["married"] is False:
        found.append(Note(
            "혼인신고 시점이 주택 세금과 대출을 바꿉니다",
            ("지금은 혼인신고 전이라 세법상 고객님과 배우자분은 대개 각자 1주택자로 봅니다(같은 집에 살아도 법률상 배우자가 "
             "아니면 한 세대로 묶이지 않는 것이 일반적입니다). 혼인신고를 하면 한 세대 2주택이 되며, 혼인일부터 "
             f"{MARRIAGE_MERGE_YEARS}년 안에 먼저 파는 집은 요건을 갖추면 1세대 1주택처럼 비과세 특례를 받을 수 있습니다. "
             "반면 규제지역에서는 다주택 세대의 신규 주택담보대출이 막혀 있어, 새 집 매수·기존 집 매도·혼인신고의 순서에 따라 "
             "대출 가능 여부와 취득세가 달라질 수 있습니다. 또 2024~2026년에 혼인신고를 하면 두 분 각각 "
             f"{short_won(MARRIAGE_CREDIT)}의 혼인 세액공제(생애 1회)를 받을 수 있어, 올해 안에 신고하실지도 함께 따져 볼 만합니다."),
            "주택 이전 계획을 정하기 전", "세법 기준(실행 전 세무사·은행 상담 권장)", household=True))
    year = t["year"]
    estimated_from = len(found)
    for home in t["home_records"]:
        if home["value"] is None or not home["acquired_price"] or not home["acquired_year"]:
            continue
        # Only the year is known, so count full years conservatively (the anniversary may not have passed).
        held = max(0, year - int(home["acquired_year"]) - 1)
        price, acquired = home["value"], Decimal(home["acquired_price"])
        # The home the household lives in, then any other by its owner's confirmed residence; the reader is 고객님
        # and the other member 배우자분 (a letter seen from the spouse swaps them, report design §42).
        who = "고객님" if home["owner"] == "self" else "배우자분"
        if home["occupancy"] == "owner_occupied":
            exempt = capital_gains(price, acquired, held=held, lived=held, one_home=True)
            general = capital_gains(price, acquired, held=held, lived=0, one_home=False)
            found.append(Note(
                "거주 주택을 지금 판다면 예상 양도세" if home["owner"] == "self" else "배우자분 명의 거주 주택을 판다면 예상 양도세",
                (f"평가액 {short_won(price)}에 팔면 차익은 약 {short_won(exempt['gain'])}입니다. 1세대 1주택 비과세 요건을 "
                 f"갖추면 {short_won(HIGH_VALUE_HOME)}을 넘는 비율만큼만 과세되어 약 {short_won(exempt['total'])}"
                 f"(보유·거주 {held}년 가정, 장기보유특별공제 {percent(exempt['deduction_rate'], 0)}), 요건을 못 갖추면 약 "
                 f"{short_won(general['total'])}(지방소득세 포함)입니다. 세대의 주택 수, 정확한 취득일과 실제 거주 기간에 따라 "
                 "이 범위 안에서 달라지며, 보유·거주가 1년 늘 때마다 1주택 공제가 8%p씩 커집니다."),
                "매도 시점을 정할 때", "계산(취득가·평가액 기준, 범위 추정) + 세법 기준", household=home["owner"] != "self"))
        elif (home.get("residence_years") or 0) >= 2:
            # The client confirmed the residence (e-mail 2026-10-21): the exemption is the figure, the general
            # case the fallback, and the sale order under a marriage is what remains to plan.
            lived = capital_gains(price, acquired, held=held, lived=int(home["residence_years"]), one_home=True)
            not_lived = capital_gains(price, acquired, held=held, lived=0, one_home=False)
            found.append(Note(
                f"{who} 주택은 2년 거주가 확인되어 비과세 기준으로 봅니다",
                (f"평가액 {short_won(price)}에 팔면 차익은 약 {short_won(lived['gain'])}입니다. {home['acquired_year']}년 취득 뒤 "
                 f"{home['residence_years']}년 이상 거주가 확인되어 1세대 1주택 비과세 기준(양도가액 {short_won(HIGH_VALUE_HOME)} "
                 f"초과분만 과세)으로 약 {short_won(lived['total'])}을 예상하고, 요건을 못 갖추면 약 {short_won(not_lived['total'])}"
                 f"(지방소득세 포함)입니다. 혼인신고를 하시면 혼인일부터 {MARRIAGE_MERGE_YEARS}년 안에 이 집을 먼저 파는 순서가 안전하고, "
                 f"혼인신고 전에는 각자 1주택으로 봅니다. 거주 요건은 소유자인 {who} 세대의 거주로 따집니다."),
                "주택 이전 순서를 정하기 전", "계산(취득가·평가액 기준, 거주 기간은 고객님 확인) + 세법 기준",
                household=home["owner"] != "self"))
        else:
            lived = capital_gains(price, acquired, held=held, lived=2, one_home=True)  # The owner's own tax.
            not_lived = capital_gains(price, acquired, held=held, lived=0, one_home=False)
            found.append(Note(
                f"{who} 주택은 2년 거주 여부에 따라 양도세가 크게 달라집니다",
                (f"평가액 {short_won(price)}에 팔면 차익은 약 {short_won(not_lived['gain'])}입니다. 취득 당시({home['acquired_year']}년) "
                 "그 지역이 조정대상지역이었다면 1세대 1주택 비과세에 2년 거주가 필요합니다. 2년 이상 사셨다면 세금은 약 "
                 f"{short_won(lived['total'])}이지만, 거주하지 않아 비과세가 안 되면 약 {short_won(not_lived['total'])}"
                 "(지방소득세 포함)으로 커집니다. 어느 집을 먼저 팔지, 혼인신고를 언제 할지 정하기 전에 거주 이력을 확인해 두시는 것이 "
                 "중요합니다."),
                "주택 이전 순서를 정하기 전", "계산(취득가·평가액 기준) + 세법 기준(세무사 확인 권장)",
                household=home["owner"] != "self"))
    if len(found) > estimated_from:
        # Every estimate above is today's law; a sale in or after GAINS_PENDING_FROM may meet the proposed rule.
        found.append(Note(
            f"{GAINS_PENDING_FROM}년부터 집을 팔 때의 양도세 공제가 바뀔 수 있습니다", GAINS_PENDING,
            "국회에서 세법이 확정될 때", "정부 2026년 세제개편안(재정경제부 2026-08-03 발표, 아직 법 아님)", household=True))
    for owner, value, occupancy in own:
        if value is not None and value > HIGH_VALUE_HOME and not any(
                h["owner"] == "self" and h["acquired_price"] for h in t["home_records"]):
            found.append(Note(
                "거주 주택은 고가주택이라 매도 시 일부에 양도세가 붙습니다",
                (f"1세대 1주택 비과세는 양도가액 {short_won(HIGH_VALUE_HOME)}까지이고, 넘는 부분 비율만큼 양도차익에 세금이 "
                 f"붙습니다(현재 평가액 {short_won(value)}). 이때 보유·거주 기간에 따라 장기보유특별공제가 크게 달라지므로, "
                 "취득일과 취득가를 알려 주시면 이전 시점별 예상 세금을 계산해 드리겠습니다."),
                "매도 시점을 정하기 전", "세법 기준 + 자료 요청"))
    if t["married"] is False:
        found.append(Note(
            "혼인 전후 2년은 부모님 증여 공제가 커집니다",
            (f"혼인신고일 전후 2년 안에 부모님께 받는 증여는 기본 공제에 더해 {short_won(MARRIAGE_GIFT_EXTRA)}을 추가로 "
             "공제받을 수 있습니다. 주택 이전에 가족의 도움이 있다면, 그 시기를 혼인신고 일정과 맞추는 것이 세금상 유리합니다."),
            "가족 지원 계획이 있을 때", "세법 기준", household=True))
    for amount, frequency, start in t["premiums"]:
        monthly = None if amount is None or frequency not in _MONTHS else amount / _MONTHS[frequency]
        if monthly is not None and Decimal(500_000) <= monthly <= SAVINGS_INSURANCE_MONTHLY_CAP:
            found.append(Note(
                "저축성 보험은 10년 유지가 비과세 조건입니다",
                (f"월 {short_won(monthly)}을 내는 보험이 저축성이라면, 월 납입 {short_won(SAVINGS_INSURANCE_MONTHLY_CAP)} "
                 "이하로 5년 이상 내고 10년 이상 유지해야 이자(보험차익)가 비과세입니다. 중간에 해지하면 세금과 해지 손실이 "
                 f"함께 생기므로, 비상금은 따로 마련해 두시는 것이 안전합니다({start[:4]}년 가입 기준)."),
                "가입 기간 내내", "세법 기준(보험 종류 확인 필요)"))
    # First: the one note with the household's own numbers on the tax day (user review 2026-10-18).
    found.insert(0, Note(
        "금융소득종합과세 선제 방어: 이자·배당이 연 2천만 원을 넘기 전에 계좌를 고릅니다",
        (_guard_text(guards)
         + f"이자와 배당을 합해 연 {short_won(FINANCIAL_INCOME_THRESHOLD)}을 넘으면 다른 소득과 합쳐 높은 세율로 과세됩니다. "
         "성과급과 자사주 보상이 들어올수록 예금 이자와 배당이 그 기준에 가까워지므로, 새 돈을 둘 때마다 세후 수익률로 비교하는 것이 "
         "원칙입니다. 우선순위는 비과세·분리과세 통로입니다: ISA(순이익 일정액 비과세, 초과분 저율 분리과세), 연금저축·IRP(과세 이연과 "
         "세액공제), 저축성 보험의 비과세 한도, 분리과세가 적용되는 채권·인프라펀드, 그리고 배당이 아니라 양도차익으로 과세돼 종합과세와 "
         "분리되는 해외주식입니다. 같은 수익이라도 어느 통로에 두느냐에 따라 세후 결과가 달라집니다."),
        "자산 배치를 바꾸거나 큰 돈이 들어올 때",
        "세법 기준" + (" + 계산(단기 시장 금리를 예금 금리로 가정"
                                         + (", 배당은 최근 1년 기준" if any(g["dividends"] is not None for _, g in guards)
                                            else ", 배당 제외") + ")" if guards else "")))
    return found


def _guard_text(guards: list[tuple[str, dict[str, Any]]]) -> str:
    """Each person's own numbers, the client first and first in the note (the mail shows a note's first sentence):
    the threshold is per person, so every figure is that person's money and pay."""
    if not guards:
        return ""
    text = "".join(_person_guard(owner, g) for owner, g in guards)
    rate = guards[0][1]["rate"]
    if not any(g["dividends"] is not None for _, g in guards):
        return text + f"금리는 단기 시장 금리(연 {percent(rate)})를 예금 금리로 본 값이고, 배당은 원장에 없어 빠진 하한입니다. "
    return text + (f"금리는 단기 시장 금리(연 {percent(rate)})를 예금 금리로 본 값입니다. 배당은 최근 1년 동안 주당 받은 금액에 "
                   "지금 보유 수량을 곱한 연간 수준으로, 국내 주식은 전자공시 배당 결정, 미국 주식은 SEC 공시, ETF는 웹 조사 "
                   "추정이며, "
                   "ISA·연금계좌 배당은 따로 과세되어 뺐습니다. ")


def _person_guard(owner: str, g: dict[str, Any]) -> str:
    who = "본인" if owner == "self" else "배우자"
    if g["interest_with_pay"] is not None and g["pay"]:
        income = (f"이자만 연 약 {short_won(g['interest_with_pay'])}" if g["dividends"] is None else
                  f"이자 연 약 {short_won(g['interest_with_pay'])}에 배당까지 더해 연 약 {short_won(g['income_with_pay'])}")
        text = (f"{who} 명의로는 3년 안에 받을 성과급·주식 보상(확정·예상, 세후) {short_won(g['pay'])}까지 예금에 두면 {income}"
                f"(기준의 {percent(g['share_with_pay'], 0)})이므로, 예금에 약 {short_won(g['threshold_balance'])}을 넘게 두지 말고 "
                # The letter shows a note's first sentence only, so the channels are named here, not pointed to
                # ("아래 통로"; client reply 2026-11-06: the channels below could not be seen).
                "처음부터 ISA·연금저축·IRP·해외주식 같은 비과세·분리과세 통로에 나눠 두십시오. ")
    elif owner == "self":
        text = (f"{who} 명의로는 예금에 약 {short_won(g['threshold_balance'])}을 넘게 두면 "
                + ("이자만으로" if g["dividends"] is None else "배당과 합쳐") + " 기준을 넘습니다. ")
    else:
        text = ""
    if g["interest_now"] is not None and g["dividends"] is not None:
        top = ", ".join(f"{name} {short_won(won)}" for name, won, _ in g["dividend_parts"][:3])
        text += (f"{who} 명의 현금·예금 {short_won(g['balance'])}의 이자는 연 약 {short_won(g['interest_now'])}이고, 일반 계좌 "
                 f"배당은 연 약 {short_won(g['dividends'])}" + (f"({top})" if top else "") + "이라 이자와 배당을 합하면 연 약 "
                 f"{short_won(g['income_now'])}(기준의 {percent(g['share_now'], 0)})입니다. ")
        if g["dividends_unknown"]:
            text += (f"배당을 확인하지 못한 {len(g['dividends_unknown'])}종목({', '.join(g['dividends_unknown'][:3])})은 빠진 "
                     "하한입니다. ")
        if g["dividends_none"]:
            text += (f"공시에 배당 기록이 없는 {len(g['dividends_none'])}종목({', '.join(g['dividends_none'][:3])})은 0으로 "
                     "보았습니다. ")
    elif g["interest_now"] is not None:
        text += (f"{who} 명의 현금·예금 {short_won(g['balance'])}의 이자는 연 약 {short_won(g['interest_now'])}"
                 f"(기준의 {percent(g['share_now'], 0)})입니다. ")
    elif g["balance"] is None:
        text += f"{who} 명의 현금·예금 가운데 원화로 환산하지 못한 금액이 있어 이자는 미상입니다. "
    return text


def checklist(t: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Year-end settlement items: (item, this year's status, what to do)."""
    plan = pension_plan(t)
    rows = [("연금저축", f"{short_won(plan['savings_paid'])} 납입 예상 / 공제 한도 {short_won(PENSION_SAVINGS_LIMIT)}",
             f"연금계좌 전체로 {short_won(plan['excess'])} 초과, 올해 공제 없음(다음 해 공제 전환 신청 가능 여부 확인)"
             if plan["excess"] else "한도 안"),
            ("IRP", f"{short_won(plan['irp_paid'])} 납입 / 남은 한도 {short_won(plan['irp_room'])}",
             f"12월 31일까지 {short_won(plan['irp_room'])} 납입 시 최대 약 {short_won(plan['refund_gain'])} 세액 감소"
             if plan["irp_room"] else "한도 채움")]
    rows.append(("보장성 보험료", "연 100만 원까지 12% 세액공제", "회사 연말정산에 자동 반영되는지 확인"))
    rows.append(("신용·체크카드", "총급여의 25% 초과분부터 소득공제", "연말까지는 공제율이 높은 체크카드·현금영수증 사용이 유리"))
    if t.get("us_sales"):
        realized, count = t["us_realized"], len(t["us_sales"])
        rows.append(("해외주식 양도소득",
                     f"올해 실현 이익 미상(토스 매도 {count}건 중 {t['us_realized_unknown']}건 계산 불가) / 남은 공제 미상"
                     if realized is None else
                     f"올해 실현 이익 약 {short_won(realized)}(토스 매도 {count}건, 추정) / "
                     f"남은 공제 {short_won(max(Decimal(0), OVERSEAS_DEDUCTION - realized))}",
                     "다른 증권사에서 판 해외주식 손익과 합산해 확인, 공제를 넘으면 다음 해 5월 양도소득세 신고"))
    return rows


def sources() -> list[tuple[str, str]]:
    """(title, URL) of the official pages the rules were checked against, for the report."""
    return list(SOURCES.values())


def assumptions() -> list[str]:
    return [f"세법 기준 {RULES_YEAR}년(개정안 반영 전, {RULES_CHECKED} 공식 자료로 확인)",
            "연금계좌 납입: 원장의 정기 이체를 공제 대상 납입으로 가정(계좌 간 이전·ISA 만기 이전액은 제외 대상)",
            f"연금계좌 공제율 {percent(CREDIT_RATE_HIGH, 1)}(총급여 5,500만 원 초과 가정)",
            f"해외주식 양도세 {percent(OVERSEAS_RATE, 0)}, 기본공제 연 {short_won(OVERSEAS_DEDUCTION)}, 원화 손익은 현재 환율 기준 근사",
            "올해 실현한 해외주식 이익: 토스 동기화에서 보유 수량이 줄어든 종목을 매도로 보고, 매도 직전 시세로 추정(체결가 아님)",
            f"은퇴 필요 자금(연금 밖): 현재 가치 월 생활비 목표에서 연금을 뺀 부족분을 100세까지, 실질 수익률 연 {percent(REAL_RETURN, 0)}",
            "양도세 추정: 원장 평가액에 판다고 가정, 누진세율·장기보유특별공제·기본공제 250만 원 반영, 필요경비 제외"]
