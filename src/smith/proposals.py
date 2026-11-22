"""Deterministic proposals: calculators plus rules that turn the household's numbers into concrete,
dated suggestions (docs/report-design.md §10.2, §10.5).

Every amount here is computed in code from one ledger snapshot. The narrative stage (6c) may later
reorder and explain these proposals with policy and market briefs, but it never invents an amount.
Text is formal Korean addressed to the client; terms are explained where they first appear.
"""
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import ROUND_CEILING, Decimal
from typing import Any

from smith import future_income, holdings, pension, tax
from smith.fmt import josa, particle, percent, short_won
from smith.payload import LedgerView, base_amount
from smith.realestate import MIN_BASIS
from smith.records import Kind
from smith.summary import recurring_active

# Assumptions and tax constants are explicit so the reader can question them.
INTEREST_TAX = Decimal("0.154")           # Interest income tax incl. local tax (Korea, standard rate).
PENSION_CREDIT_LIMIT = Decimal(9_000_000)  # Pension savings + IRP combined annual credit base (2023 rule).
PENSION_SAVINGS_LIMIT = Decimal(6_000_000)
PENSION_CREDIT_RATE = Decimal("0.132")     # Above 55M won gross salary; 16.5% at or below.
DECISION_LEAD_MONTHS = 6                    # Decide how to return a lease deposit this long before it is due.
# Urgency (report design §45, user decision 2026-11-19). A proposal is urgent while it is new or its deadline is near;
# after STALE_AFTER deliveries without a decision it asks for the decision instead of repeating "act now".
STALE_AFTER = 4          # Deliveries (about two weeks: the themed day and the overview each week).
DUE_SOON_DAYS = 30       # A deadline this near makes its proposal urgent again.
ELSEWHERE_DUE_DAYS = 7   # A deadline this near is named on every day's letter, whatever its theme.
LEASE_HORIZON_MONTHS = 48
CD_SERIES, BASE_RATE_SERIES = "817Y002/010502000", "722Y001/0101000"
# Deposit banks' weighted average mortgage rate on new loans (ECOS, monthly): the market band a household
# mortgage is judged against for refinancing (report design §18.4).
MORTGAGE_MARKET_SERIES = "121Y006/BECBLA0302"
REFINANCE_MARGIN = Decimal("0.003")     # A loan within 0.3%p of the market average is not worth moving.
# Assumption: the early-repayment fee on a bank mortgage, 1.2% of the balance (often sliding to zero over
# three years); the loan contract decides the real figure.
PREPAYMENT_FEE_RATE = Decimal("0.012")
# Differences smaller than this are within the error of approximating deposit rates by the CD rate.
DECISION_MARGIN = Decimal("0.005")
# Loans an extra payment can reduce (a lease deposit is returned, not prepaid).
REPAYABLE = ("mortgage", "jeonse_loan", "credit_loan", "credit_line", "policy_loan", "other")
_PENSION_ACCOUNTS = ("pension_savings", "irp")


@dataclass(frozen=True)
class Proposal:
    key: str           # Stable rule id; the proposal ledger (§10.6) tracks follow-up by it.
    priority: int      # 1 = act now, 2 = this month or quarter, 3 = keep or review.
    title: str         # One actionable sentence.
    why: str           # Why now: the outside change plus this household's numbers.
    effect: str        # Expected effect, with computed amounts.
    risks: str         # Risks and the alternative, including doing nothing.
    timing: str
    reconsider: str    # The condition that would change this judgement.
    certainty: str     # 계산 / 가정 / 세법 기준(확인 필요) / 자료 요청
    figures: dict[str, Decimal] = field(default_factory=dict)  # Inputs for verification (6d).
    # Follow-up lifecycle (§10.6): the identity names what a decision is about (for example the lease due
    # date or the tax year); a decision stands until the identity changes or a watched figure moves by more
    # than `tolerance` (relative) from the figures the proposal was raised on.
    identity: str = ""
    watch: tuple[str, ...] = ()
    # The form of the action when one rule has several (the reserve: sell stock, save monthly, a short top-up).
    # A change of form renews the instance, so a decision on one form never carries over to another.
    form: str = ""
    # The last day the action still has its effect (a tax year's end, the day a decision is needed by); None when
    # nothing is lost by waiting. Urgency reads it (`urgency`), never the free-text `timing`.
    due: date | None = None
    tolerance: Decimal = Decimal("0.2")
    times_shown: int = 0  # Delivered reports that already carried this instance.
    instance_id: str = ""  # The ledger instance this proposal continues ("" when new or renewed: delivery creates one).
    renewed: bool = True  # New identity or materially changed figures: a new instance when delivered.
    context: str = ""     # Market and policy context added by the narrative stage (verified, sourced).
    context_memo: str = ""  # A verification caveat on `context`, shown in the footer's system notes only.
    links: tuple[tuple[str, str], ...] = ()  # (title, https URL) sources for `context`.
    # The status-line badge: the action in about 15-25 characters, no sentence (report design §20, user review
    # 2026-10-18: the full title repeated three times on the first screen). Empty falls back to the title.
    headline: str = ""
    # Researched products for the action (narrative `picks`, priced and sized by code): a header row then rows,
    # and their sources. Empty without a verified pick.
    table: tuple[tuple[str, ...], ...] = ()
    table_links: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Track:
    """One long-range goal in the strategy view: on track, needs attention, or not assessable."""
    name: str
    status: str        # on_track / attention / unknown
    headline: str
    detail: str


@dataclass(frozen=True)
class Undetermined:
    """A judgement a rule could not make because an input it needs is unknown. This is not "nothing to
    do": the report must not reassure the client about it."""
    topic: str     # What could not be judged.
    missing: str   # Which input is unknown.
    key: str = ""  # The rule (proposal key) that could not judge; set by `build`, used by the daily editions.


# The proposal rules in `build`, in order. A rule's proposals and undetermined judgements carry its key.
RULE_KEYS = ("lease-return", "emergency-reserve", "goal-stocks-glide", "concentration-trim", "surplus-plan",
             "pension-credit", "pension-split", "overseas-harvest", "isa-open", "insurance-review", "prepayment",
             "variable-rate", "refinance", "spending-room")
SPENDING_FILL_MONTHS = 12  # Assumption (§16.3): an emergency-reserve gap is filled within a year.
# Of the surplus left after the reserve and the contractual payments, this share goes to a standing transfer first
# (the surplus card always said "80~90%"); what is left after it is the reader's to spend (report design §51).
TRANSFER_SHARE = Decimal("0.85")
TRANSFER_STEP = Decimal(100_000)   # The transfer is said in 10만 원 steps.
# Below this unallocated surplus no surplus plan is raised and no transfer is split off: the whole room is the
# reader's to spend, as the spending-room card then says (Codex review 2026-11-21: the two gave different amounts).
SURPLUS_PLAN_MIN = Decimal(500_000)
# Assumption (§17.1): when assets sellable within days are at least this many times the reserve gap, the gap
# is filled by moving money between assets once, not by diverting the monthly surplus for months.
SWAP_MULTIPLE = Decimal(3)
# Assumption: a reserve gap the monthly surplus closes within this many months is filled from it. Selling stock
# for a small gap costs tax and bother, and the gap is no headline (user review 2026-10-24).
SMALL_GAP_MONTHS = 2
# Assumption (§17.5): premiums above this share of monthly income are a cash-flow target; a premium at or
# above the savings-type threshold whose tax-free maturity (10 years) falls after the home move is a mismatch.
INSURANCE_SHARE_LIMIT = Decimal("0.10")
SAVINGS_PREMIUM_MIN = Decimal(500_000)
SAVINGS_INSURANCE_YEARS = 10
GUARD_YEARS = 3  # Assumption: pay arriving within three years is weighed against the financial-income threshold.
HEADLINE_MAX = 32  # Characters of the status-line badge (proposals.fit_headline).


def build(view: LedgerView, kpis: dict[str, Any], sectors: dict[str, Any],
          active: dict[str, dict[str, Any]] | None = None, household: dict[str, Any] | None = None,
          pay: list[future_income.Inflow] | None = None, review: dict[str, Any] | None = None,
          lease_plans: list[dict[str, Any]] | None = None, pension_stack: dict[str, Any] | None = None,
          dividends: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return proposals (most urgent first), the strategy tracks and the follow-up of earlier proposals.

    `active` maps proposal identities to their current instance (ledger.active_proposals). Unless the
    proposal is renewed, a declined or done instance is not raised again, an accepted one moves to
    `in_progress`, and an open one carries how often it was shown. `review` is holdings.review (computed
    here when absent) and `lease_plans` smith.lease.plans (none when absent: the lease rule then falls back
    to the whole deposit).
    """
    facts = _facts(view, kpis, sectors, review, lease_plans or [])
    facts["tax"] = tax.facts(view, facts["today"], household)
    # The retirement track reads the pension stack by retirement age (report design §30), the same one the tax
    # day shows; report_data passes it in, other callers get it computed here.
    facts["pension_stack"] = (pension.stack(view, household, facts["today"], plan=tax.pension_plan(facts["tax"]))
                              if pension_stack is None else pension_stack)
    facts["pay"] = pay or []  # Expected pay (future_income.inflows): shown beside the long-range tracks only.
    facts["dividends"] = dividends   # Each owner's yearly dividend run rate (dividends.yearly), None when not loaded.
    facts["reserve_swap"] = reserve_swap(facts)   # Before the glide: the stocks sold for the reserve are not goal money.
    facts["glide"] = _glide(facts)
    facts["sale_order"] = sale_order(facts)
    facts["spending_room"] = spending_room(facts)
    # Every other member's tax facts, and the settings their pay is in: the couple's pension split reads both (§50).
    facts["tax_others"] = {owner: tax.facts(view, facts["today"], household, owner=owner)
                           for owner in pension.owners(view) if owner != "self"}
    facts["household"] = household or {}
    # Who is paid a salary today: a pension credit comes off the tax on pay, which a tax-free annuity or any other
    # inflow does not carry (Codex review 2026-11-21).
    facts["salaried"] = {r.owner_id for r in view.records if r.kind is Kind.CASHFLOW and r.fields["category"] == "salary"
                         and r.fields["direction"] == "inflow" and recurring_active(r.fields, facts["today"])}
    rules = (_lease_return, _emergency_reserve, _goal_stocks_glide, _concentration_trim, _surplus_plan, _pension_credit,
             _pension_split, _overseas_harvest, _isa, _insurance_review, _prepayment, _variable_rate, _refinance,
             _spending_room)
    outcomes = [(i, rule(facts)) for i, rule in enumerate(rules)]
    found = [(i, p) for i, p in outcomes if isinstance(p, Proposal)]
    undetermined = [replace(p, key=RULE_KEYS[i]) for i, p in outcomes if isinstance(p, Undetermined)]
    ranked = [replace(p, headline=fit_headline(p.headline))
              for _, p in sorted(found, key=lambda item: (item[1].priority, item[0]))]
    active = active or {}
    proposals, in_progress = [], []
    for proposal in ranked:
        proposal = replace(proposal, identity=proposal.identity or proposal.key)
        current = active.get(proposal.identity)
        if current is None or materially_changed(proposal, current["figures"]):
            proposals.append(replace(proposal, renewed=True))
        elif current["status"] == "accepted":
            in_progress.append(proposal)
        elif current["status"] == "open":
            proposals.append(replace(proposal, times_shown=current["times_shown"], renewed=False,
                                     instance_id=current.get("instance_id") or ""))
        elif current["status"] == "declined" and _due_again(proposal, current, facts["today"], view.as_of.tzinfo):
            proposals.append(replace(proposal, renewed=True))
    # What presses comes first (report design §45): a near deadline, a new act-now proposal, a decision Smith waits
    # for, then the rest; within each the priority and rule order above stand (the sort is stable).
    rank = {"due": 0, "new": 1, "decide": 2, "": 3}
    proposals.sort(key=lambda p: rank[urgency(p, facts["today"])])
    decided = [item for item in active.values() if item["status"] in ("declined", "done")]
    return {"proposals": proposals, "in_progress": in_progress, "decided": decided, "undetermined": undetermined,
            "strategy": _strategy(facts), "glide": facts["glide"], "spending_room": facts["spending_room"],
            "reserve_swap": facts["reserve_swap"], "concentration": facts["concentration"],
            "sale_order": facts["sale_order"], "insurance_review": insurance_review(facts), "refinance": refinance_facts(facts),
            "assumptions": _assumptions() + tax.assumptions(),
            "tax_notes": tax.notes(facts["tax"], _income_guard(view, facts)), "tax_checklist": tax.checklist(facts["tax"])}


def _income_guard(view: LedgerView, facts: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The reader's financial-income figures (tax.financial_income_guard): the threshold is each person's own yearly
    interest and dividends (review 2026-10-18: a household total let the partner's money raise, or an unconverted
    amount blank, the client's figure), and each person's letter carries their own (report design §42). With
    interest-bearing money or expected pay: the reader's cash and deposits (unknown when one is unconverted), the
    CD rate as the deposit-rate proxy, and the reader's base-scenario pay usable within GUARD_YEARS."""
    cd = facts["cd"]
    rate = None if cd is None else cd["value"] / 100
    today = facts["today"]
    horizon = date(today.year + GUARD_YEARS, today.month, min(today.day, 28))
    found = []
    # The reader's own figures only (report design §42): each person's letter carries that person's threshold, and a
    # reader with no money of their own gets no figures rather than the other member's.
    for owner in ("self",):
        amounts = [base_amount(view, r) for r in view.records if r.owner_id == owner and r.kind is Kind.ASSET
                   and r.fields.get("category") in ("cash", "deposit", "installment_savings")]
        pay = future_income.at_goal(facts["pay"], owner_id=owner, scenario="base", horizon=horizon, today=today,
                                    rate=Decimal(0))["value"]
        held = (facts.get("dividends") or {}).get(owner)
        if not amounts and not pay and not (held and held["amount"]):
            continue
        balance = None if any(a is None for a in amounts) else sum(amounts, Decimal(0))
        guard = tax.financial_income_guard(balance, rate, pay, None if facts.get("dividends") is None else
                                           held or {"amount": Decimal(0), "parts": [], "unknown": [], "excluded": []})
        if guard is not None:
            found.append((owner, guard))
    return found


def urgency(proposal: Proposal, today: date) -> str:
    """How a proposal presses on the reader today (report design §45): "due" (its deadline is within DUE_SOON_DAYS),
    "new" (act-now, delivered fewer than STALE_AFTER times), "decide" (an action delivered STALE_AFTER times or more
    without a decision: the letter asks for the decision) or "" (keep-or-review, or an action still being introduced).
    A deadline that has passed presses no more; a keep-or-review proposal (priority 3) never asks for a decision."""
    if proposal.priority > 2:
        return ""
    if proposal.due is not None and timedelta(0) <= proposal.due - today <= timedelta(days=DUE_SOON_DAYS):
        return "due"
    if proposal.times_shown >= STALE_AFTER:
        return "decide"
    return "new" if proposal.priority == 1 else ""


def _due_again(proposal: Proposal, current: dict[str, Any], today: date, tz: tzinfo | None = None) -> bool:
    """A put-off proposal whose deadline has come near since the decision: raised once more. A decision made inside
    the window stands, so the same deadline never asks twice. The decision's day is read in the report's timezone
    `tz` (the ledger keeps UTC: a decision at 01:00 in Seoul on the window's first day is the day before in UTC,
    Codex review 2026-11-19)."""
    if urgency(proposal, today) != "due":
        return False
    try:
        at = datetime.fromisoformat(current.get("status_at") or "")
    except ValueError:
        return True   # No readable decision time: the deadline is said again rather than silently dropped.
    at = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
    decided = (at.astimezone(tz) if tz is not None else at).date()
    return decided < proposal.due - timedelta(days=DUE_SOON_DAYS)


# What a rule's proposals are about, in the reader's words: the follow-up of a decision names it by this (the ledger
# keeps the rule key, never the title).
RULE_LABELS = {
    "lease-return": "전세보증금 반환 계획", "emergency-reserve": "비상금 채우기", "goal-stocks-glide": "이사 자금을 안전 자산으로",
    "concentration-trim": "한 종목 비중 줄이기", "surplus-plan": "남는 돈 자동이체", "pension-credit": "연금 세액공제",
    "pension-split": "연금 납입 부부 분산",
    "overseas-harvest": "해외주식 양도세 공제", "isa-open": "ISA 계좌", "insurance-review": "보험료 점검",
    "prepayment": "대출 미리 갚기", "variable-rate": "변동금리 점검", "refinance": "대환 검토", "spending-room": "쓸 수 있는 돈"}


def fit_headline(text: str) -> str:
    """The status-line badge within HEADLINE_MAX characters, cut at a word with an ellipsis (review 2026-10-18: a
    holding name may be 100 characters, so a rule's headline had no bound)."""
    if len(text) <= HEADLINE_MAX:
        return text
    cut = text[:HEADLINE_MAX - 1]
    space = cut.rfind(" ")
    return (cut[:space] if space >= HEADLINE_MAX // 2 else cut).rstrip(" ,(·") + "…"


def _short_name(name: Any) -> str:
    text = str(name)
    return text if len(text) <= 12 else text[:11] + "…"


def materially_changed(proposal: Proposal, anchor: dict[str, str]) -> bool:
    """True when a watched figure moved by more than the tolerance from the anchor (the figures the
    instance was raised on), or the action's form differs from the anchored one. Comparing with the anchor,
    not the last report, adds hysteresis."""
    if proposal.form and anchor.get("form") != proposal.form:
        return True
    for name in proposal.watch:
        if name not in proposal.figures:
            continue
        if name not in anchor:
            return True
        base, now = Decimal(anchor[name]), proposal.figures[name]
        if base == 0:
            if now != 0:
                return True
        elif abs(now - base) / abs(base) > proposal.tolerance:
            return True
    return False


def snapshot(proposal: Proposal, ask: int | None = None) -> dict[str, Any]:
    """What the ledger keeps about a delivered proposal. `ask` is the number on its card in that letter
    (report_html.card_numbers), kept with a short label so a reply "2번 보류" finds the proposal it answers (report
    design §45); None for a proposal the letter only listed."""
    found = {"key": proposal.key, "identity": proposal.identity or proposal.key, "renewed": proposal.renewed,
             "figures": {**{name: str(value) for name, value in proposal.figures.items()},
                         **({"form": proposal.form} if proposal.form else {})},
             # The ledger instance the report read ("" for a new or renewed proposal): delivery counts the showing on
             # it, not on an instance another report raised meanwhile.
             "instance": proposal.instance_id}
    if ask is not None:
        found.update(ask=ask, label=proposal.headline or RULE_LABELS.get(proposal.key, proposal.key))
    return found


# --- facts ------------------------------------------------------------------------------------------------

def _facts(view: LedgerView, kpis: dict[str, Any], sectors: dict[str, Any], review: dict[str, Any] | None,
           lease_plans: list[dict[str, Any]]) -> dict[str, Any]:
    summary = view.summary
    today = view.as_of.date()
    plans = {p["record_id"]: p for p in lease_plans}
    leases = []
    for record in view.records:
        f = record.fields
        if record.kind is Kind.LIABILITY and f["category"] == "lease_deposit_obligation" and f.get("maturity"):
            due = date.fromisoformat(f["maturity"])
            months = max(1, _months_between(today, due))  # Due later this month: one month away, never dropped.
            if today < due and months <= LEASE_HORIZON_MONTHS:
                market = next((p.get("market") for p in sectors["real_estate"]["properties"]
                               if p["record_id"] == f.get("collateral_record_id")), None)
                amount = base_amount(view, record)
                plan = plans.get(record.record_id)
                leases.append({"due": due, "months": months, "amount": amount, "owner": record.owner_id,
                               "jeonse": None if market is None else market["jeonse"],
                               "jeonse_basis": 0 if market is None else market["jeonse_basis"],
                               # The household's own cash in the default (re-let) scenario; the whole deposit
                               # when the market level is unknown or no plan was computed.
                               "need": amount if plan is None else plan["need"], "plan": plan})
    review = holdings.review(view) if review is None else review
    # Inputs come from report_data, where a total that includes an unconverted amount is None.
    # Rules skip or say "unknown" rather than turn a partial total into a confident figure.
    liquidity = sectors["cash"]["liquidity"]
    immediate, days = liquidity.get("immediate"), liquidity.get("days")
    liquid = None if immediate is None or days is None else immediate + days
    pension = [base_amount(view, r) for r in view.records
               if r.kind is Kind.ASSET and r.fields.get("account_type") in _PENSION_ACCOUNTS]
    pension_total = None if not pension or any(v is None for v in pension) else sum(pension, Decimal(0))
    return {"today": today, "summary": summary, "kpis": kpis, "sectors": sectors, "leases": leases,
            "liquid": liquid, "surplus": kpis["monthly_net"],
            # What can actually pile up as cash: the surplus minus standing transfers (for example pension
            # contributions, which become restricted money).
            # Money moved to restricted accounts (pensions) cannot fund a deposit return or a home; money
            # moved to liquid accounts still can. Unallocated surplus subtracts every standing transfer.
            "available": None if kpis["monthly_net"] is None else kpis["monthly_net"] - _restricted_transfers(view),
            "unallocated": None if kpis["monthly_net"] is None else kpis["monthly_net"] - summary.monthly_transfers,
            "pension_accounts": len(pension),
            "pension_total": pension_total, "cd": _series(view, CD_SERIES),
            "base_rate": _series(view, BASE_RATE_SERIES), "market_mortgage": _series(view, MORTGAGE_MARKET_SERIES),
            "resources": holdings.owner_resources(view),
            "review": review, "concentration": holdings.concentration_plan(review)}


def _restricted_transfers(view: LedgerView) -> Decimal:
    """Monthly transfers into restricted (for example pension) accounts."""
    restricted = {r.record_id for r in view.records if r.kind is Kind.ASSET and r.fields["liquidity"] == "restricted"}
    total = Decimal(0)
    for r in view.records:
        f = r.fields
        if r.kind is Kind.CASHFLOW and f["category"] == "internal_transfer" and f.get("target_record_id") in restricted \
                and f["frequency"] in ("monthly", "quarterly", "annual") and recurring_active(f, view.as_of.date()):
            amount = base_amount(view, r)
            total += Decimal(0) if amount is None else amount / {"monthly": 1, "quarterly": 3, "annual": 12}[f["frequency"]]
    return total


def _series(view: LedgerView, series_id: str) -> dict[str, Any] | None:
    for row in view.evidence:
        if row["spec"].series_id == series_id and row["value"] is not None:
            return row
    return None


def _months_between(start: date, end: date) -> int:
    # Calendar-month difference, the same count the timeline and the home calculator show.
    return (end.year - start.year) * 12 + end.month - start.month


def _accumulated(facts: dict[str, Any], months: int) -> Decimal | None:
    """Liquid assets plus the monthly surplus saved until then; unknown if either input is unknown."""
    if facts["liquid"] is None or facts["available"] is None:
        return None
    return facts["liquid"] + max(facts["available"], Decimal(0)) * months


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, min(day.day, 28))


# --- rules ------------------------------------------------------------------------------------------------

def _lease_return(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    """The deposit due is returned mostly by the next tenant's deposit (report design §17.2): the proposal
    sizes the household's own cash in that default scenario, and shows the sale and the loan beside it."""
    if not facts["leases"]:
        return None
    lease = min(facts["leases"], key=lambda item: item["due"])
    amount, months, surplus, need = lease["amount"], lease["months"], facts["available"], lease["need"]
    plan = lease["plan"]
    if amount is not None and _planned_sale(lease):
        return _lease_sale(lease, plan)   # The plan's proposal says itself when the sale cannot be priced.
    if amount is None or need is None:
        return Undetermined("전세보증금 반환 계획", "보증금 금액을 원화로 환산하지 못했습니다(환율 없음).")
    relet = plan is not None and plan["default"] == "relet"
    accumulated = _accumulated(facts, months)
    coverage = accumulated / need if accumulated is not None and need else None
    deadline = _add_months(lease["due"], -DECISION_LEAD_MONTHS)
    short = coverage is not None and coverage < 1
    priority = 1 if (months <= 12 and short) or (short and months <= 24 and not relet) else 2
    home = facts["kpis"]["home_progress"]
    overlap = (" 같은 자산과 여유 자금을 주택 이전 목표 계산에도 쓰고 있어, 두 목표가 같은 돈을 나눠 써야 합니다."
               if home else "")
    if accumulated is None:
        readiness = (" 일부 자산이나 현금흐름을 원화로 환산하지 못해 만기 때 준비할 수 있는 금액은 계산하지 않았습니다.")
    elif need == 0:
        readiness = " 지금 시세라면 직접 마련하실 돈은 없고, 안전 버퍼만 준비하시면 됩니다."
    else:
        readiness = (f" 지금 며칠 안에 현금으로 바꿀 수 있는 자산 {short_won(facts['liquid'])}에 매월 여유 "
                     f"{short_won(surplus)}이 쌓인다고 보면 만기 때 약 {short_won(accumulated)}이 되어, 준비하실 돈의 "
                     f"{percent(coverage, 0)}입니다.{overlap}")
    jeonse, gap = lease["jeonse"], None
    market = ""
    if relet:
        gap = plan["relet"]["gap"]
        market = (f" 같은 단지·같은 면적의 최근 6개월 전세 계약 {lease['jeonse_basis']}건의 중간값은 {short_won(jeonse)}입니다. "
                  f"새 세입자를 받으면 그 보증금이 기존 보증금을 대신하므로, 고객님이 직접 준비하실 돈은 차액 "
                  f"{short_won(gap)}에 안전 버퍼 {short_won(plan['relet']['buffer'])}을 더한 약 {short_won(need)}입니다."
                  + _lease_alternatives(plan))
    elif jeonse is not None:
        # One or two contracts: shown for reference, but too few to put a gap figure on.
        market = (f" 같은 단지·같은 면적의 최근 6개월 전세 계약은 {lease['jeonse_basis']}건뿐이라 중간값 {short_won(jeonse)}은 "
                  "참고용으로만 보시고, 보증금 전액을 보수적으로 잡았습니다." + ("" if plan is None else _lease_alternatives(plan)))
    title = (f"{lease['due']:%Y년 %m월} 돌려드릴 전세보증금 {short_won(amount)}은 새 세입자 승계가 기본이고, 직접 준비하실 돈은 "
             f"약 {short_won(need)}입니다. 반환 방법을 {deadline:%Y년 %m월}까지 정해 두시길 권합니다." if relet else
             f"{lease['due']:%Y년 %m월} 돌려드려야 할 전세보증금 {short_won(amount)}의 반환 방법을 "
             f"{deadline:%Y년 %m월}까지 정해 두시길 권합니다.")
    figures = {"amount": amount, "months": Decimal(months), "need": need,
               **({} if accumulated is None else {"accumulated": accumulated}),
               **({} if gap is None else {"jeonse_gap": gap})}
    if plan is not None:
        sale, loan = plan["sale"], plan["loan"]
        if sale["cash_out"] is not None:
            figures["sale_net_inflow"] = -sale["cash_out"]
        if loan["amount"] is not None:
            figures["loan_capacity"] = loan["amount"]
    return Proposal(
        key="lease-return", priority=priority, identity=f"lease-return:{lease['due']}", due=deadline,
        headline=f"전세보증금 반환 방법 결정({deadline:%Y.%m}까지)",
        watch=("need", "accumulated"), tolerance=Decimal("0.15"),
        title=title,
        why=(f"전세보증금은 계약이 끝나면 세입자에게 돌려줘야 하는, 날짜가 정해진 큰 돈입니다(남은 기간 {months}개월). 다만 보증금 "
             "전액이 고객님 주머니에서 나가는 것은 아닙니다." + market + readiness),
        effect=("반환 방법(새 세입자 승계, 재계약, 매도, 퇴거자금대출)을 미리 정해 두면 만기 직전에 주식을 불리한 시세에 팔거나 "
                "급히 대출을 받는 일을 피하고, 월 여유 자금을 보증금에 묶지 않을 수 있습니다."),
        risks=("새 세입자의 보증금이 지금 시세보다 낮으면 차액이 커지고, 새 세입자가 늦게 들어오면 그 사이 보증금을 먼저 돌려줘야 "
               "할 수 있습니다. 아무것도 정하지 않으면 만기 무렵의 시세와 금리에 따라 선택지가 좁아집니다."),
        timing=f"{deadline:%Y.%m}까지 방법 결정(만기 {DECISION_LEAD_MONTHS}개월 전)",
        reconsider="주변 전세 시세가 크게 바뀌거나, 재계약·매도 여부가 정해지면 다시 계산합니다.",
        certainty=("계산(현재 잔액과 현금흐름이 유지된다는 가정) + 국토교통부 실거래가 + 가정(안전 버퍼 "
                   f"{percent(plan['assumptions']['relet_buffer_rate'], 0)})" if relet else
                   "계산(현재 잔액과 현금흐름이 유지된다는 가정, 보증금 전액 기준)"),
        figures=figures)


def _planned_sale(lease: dict[str, Any]) -> bool:
    """The client plans to sell the home when its lease ends (`lease_exit = "sell"`, e-mail 2026-10-19)."""
    return lease.get("plan") is not None and lease["plan"]["default"] == "sale"


def _lease_sale(lease: dict[str, Any], plan: dict[str, Any]) -> Proposal:
    """The deposit returned from the planned sale at the lease's end (client e-mail 2026-10-19): what the sale
    leaves after the deposit, the loans and the tax, and the decisions it needs by the deadline (when and in
    which order to sell, a fallback if the sale is late)."""
    amount, months = lease["amount"], lease["months"]
    deadline = _add_months(lease["due"], -DECISION_LEAD_MONTHS)
    sale = plan["sale"]
    priced = sale["cash_out"] is not None
    inflow = -sale["cash_out"] if priced else None
    taxed = sale["net_inflow"]
    exempt_led = sale.get("tax_case") == "exempt"
    exempt = ("" if not priced else
              f"(요건을 못 갖추면 일반 과세로 약 {short_won(taxed['general'])})" if exempt_led else
              f"(1세대 1주택 비과세 요건을 갖추면 약 {short_won(taxed['exempt'])})" if taxed else
              "(취득가를 몰라 양도세는 빼지 않았습니다)")
    shortfall = plan["need"]
    left = (f"남는 금액은 아직 계산하지 못했습니다({sale['basis']})" if not priced else
            f"약 {short_won(inflow)}이 남습니다" if inflow >= 0 else f"약 {short_won(shortfall)}이 모자랍니다")
    # Within a year of the due date with the sale short of the deposit, the decision cannot wait (review 2026-10-20).
    priority = 1 if months <= 12 and shortfall is not None and shortfall > 0 else 2
    figures = {"amount": amount, "months": Decimal(months)}
    if priced:
        figures.update(need=shortfall, sale_net_inflow=inflow)
    return Proposal(
        key="lease-return", priority=priority, identity=f"lease-return:{lease['due']}:sale", due=deadline,
        headline=f"보증금 매도 대금 반환·일정 확정({deadline:%Y.%m})",
        watch=("sale_net_inflow",), tolerance=Decimal("0.15"),
        title=(f"{lease['due']:%Y년 %m월} 돌려드릴 전세보증금 {short_won(amount)}은 계획하신 대로 만기에 맞춰 집을 팔아 매도 대금으로 "
               f"돌려드리고, {left}. 매도 시점과 두 집의 매도 순서를 {deadline:%Y년 %m월}까지 정해 두시길 권합니다."),
        why=(f"보증금 만기가 {months}개월 남았고, 고객님 계획은 만기에 맞춰 이 집을 파는 것입니다. "
             + (f"{sale['price_basis']} 기준 매도가에서 보증금과 담보대출, 양도세"
                + ("(2년 보유·거주가 확인되어 1세대 1주택 비과세 기준, 12억 원 초과분만 과세)" if exempt_led else "(일반 과세)")
                + f"를 빼면 {left}{exempt}." if priced else f"매도가나 담보대출을 환산하지 못해 {left}.")),
        effect=("매도 잔금일을 보증금 만기에 맞추면 고객님 돈 없이 보증금을 돌려드리고, 양도세가 적게 나오는 매도 순서를 미리 고를 수 "
                "있습니다."),
        risks=("만기까지 팔리지 않으면 보증금을 먼저 돌려줘야 하므로, 새 세입자 승계나 퇴거자금대출을 예비로 확인해 두십시오. "
               + ("혼인신고를 하시면 혼인일부터 10년 안에 이 집을 먼저 파는 순서가 안전하고, 새 집을 먼저 사면 세대 주택 수가 늘어 비과세 요건이 "
                  "달라집니다." if exempt_led else
                  "매도 순서와 혼인신고 시점에 따라 양도세가 크게 달라집니다.")),
        timing=f"{deadline:%Y.%m}까지 매도 일정·순서 결정(만기 {DECISION_LEAD_MONTHS}개월 전)",
        reconsider="매도 계획이 바뀌거나 집값·대출 잔액이 크게 바뀌면 다시 계산합니다.",
        certainty=("계산(실거래·원장 기준 매도가, 양도세 1세대 1주택 비과세 추정: 2년 보유·거주 확인) + 고객님 계획(만기 매도)" if exempt_led
                   else "계산(실거래·원장 기준 매도가, 양도세 일반 과세 추정) + 고객님 계획(만기 매도)"),
        figures=figures)


def _lease_alternatives(plan: dict[str, Any]) -> str:
    """The sale and the loan scenarios in one or two sentences, with their figures when known."""
    sale, loan = plan["sale"], plan["loan"]
    parts = []
    if sale["cash_out"] is not None:
        inflow = -sale["cash_out"]
        taxed = sale["net_inflow"]
        parts.append(f" 전세를 끼고 팔거나 만기에 맞춰 파는 경우에는 돈이 나가지 않고, {sale['price_basis']}에서 보증금과 담보대출"
                     + (f", 양도세(비과세 기준)를 빼면 약 {short_won(inflow)}이 들어옵니다(요건을 못 갖추면 약 "
                        f"{short_won(taxed['general'])})." if taxed and sale.get("tax_case") == "exempt" else
                        f", 양도세를 빼면 약 {short_won(inflow)}이 들어옵니다(1세대 1주택 비과세 요건을 갖추면 약 "
                        f"{short_won(taxed['exempt'])})." if taxed else
                        f"을 빼면 약 {short_won(inflow)}이 들어옵니다(취득가를 몰라 양도세는 빼지 않았습니다)."))
    if loan["amount"] is not None:
        parts.append(f" 퇴거자금대출은 소득 대비 상환 비율 기준으로 약 {short_won(loan['amount'])}까지 가능할 수 있지만, "
                     "확정 승인이 아니라 가정입니다(현행 규정 확인 필요).")
    elif loan["basis"].startswith("이 명의"):
        parts.append(" 퇴거자금대출 한도는 이 명의의 소득 기록이 없어 계산하지 않았습니다.")
    return "".join(parts)


def reserve_swap(facts: dict[str, Any]) -> dict[str, Any] | None:
    """Whether the emergency-reserve gap is filled in one step by moving money between assets (report design
    §17.1): assets sellable within days (Hermes-managed ones never count) are at least SWAP_MULTIPLE times the
    gap. The natural source is the excess of any individual stock above the single-company limit; the rest
    comes from holdings with an exit or trim opinion. None when there is no gap or an input is unknown."""
    cash = facts["sectors"]["cash"]
    gap, days = cash["reserve_gap"], cash["liquidity"].get("days")
    if gap is None or gap == 0 or days is None:
        return None
    plan = facts["concentration"]
    excess = Decimal(0) if plan is None or plan.get("unknown") else plan["excess_total"]
    return {"gap": gap, "sellable_within_days": days, "concentration_excess": excess,
            "multiple": days / gap, "one_step": days >= gap * SWAP_MULTIPLE and not small_reserve_gap(facts)}


def sale_order(facts: dict[str, Any]) -> dict[str, Any] | None:
    """Where the money from trimming a stock above the single-company limit goes, decided once for every card and
    for the narrative (report design §54). The letter of 2026-11-17 sent the same excess to the broad-index core
    (the trim), to safe assets (the glide counted every stock for the move) and to the reserve "over two quarters".

    The order: the reserve gap first, this month and in one sale, when the swap applies (`reserve`); then a dated
    goal the reader's stocks are counted for (`to_goal`: safe assets, the first stocks the glide sells, never a
    second sale); the broad-index core only with what no dated goal rests on (`to_core`: the glide's `free`, counted
    after the reserve's sale).

    Money that leaves the stocks shrinks their total too, so the share comes back to the limit only after a larger
    sale than today's excess: with `out` leaving (the reserve's and the goal's part), each holding sells its excess
    plus limit x out (`sale`; Codex review 2026-11-22: selling the excess alone left the fixture's stock at 29.8%).
    The reserve gap is the household's and may be larger than these stocks can give: the trims pay it up to what
    they release when all of it leaves (`cap`), never more than is held, and the rest of the gap comes from other
    holdings, as the reserve card says.

    `positions` gives each trimmed holding its sale and where it goes: `reserve` now, then `left` in `per_quarter`
    steps over `quarters`, of which `to_goal` and `to_core`; the largest excess pays the reserve and the goal first.
    A holding with money for the goal is sold within the goal's own window when that is shorter than the plan's
    quarters. `goal` names the dated needs that money reaches, nearest first. None without a computable trim plan."""
    plan = facts["concentration"]
    if plan is None or plan.get("unknown"):
        return None
    swap, glide = facts["reserve_swap"], facts["glide"]
    gap = swap["gap"] if swap is not None and swap["one_step"] else Decimal(0)
    steps = [] if glide is None else glide["steps"]
    limit, count = plan["limit"], len(plan["positions"])
    kept = 1 - count * limit   # Above zero: no more than three holdings can each be above a quarter of the whole.
    if kept <= 0:
        return None
    whole_won = Decimal(1)
    cap = plan["excess_total"] / kept                           # Every trim together when all of it leaves the stocks.
    reserve = min(gap, cap).quantize(whole_won)
    rest = plan["excess_total"] + count * limit * reserve - reserve   # Left of the trims once the reserve is paid.
    to_core = min(rest, rest if not steps else max(Decimal(0), glide["free"]))
    # Each won for the goal leaves the stocks as well and asks for limit x itself more of every trimmed holding.
    to_goal = ((rest - to_core) / kept).quantize(whole_won)
    out = reserve + to_goal
    # The dated needs the goal's money reaches, nearest first, and the quarters left to the nearest one's window.
    reached, unpaid = [], to_goal
    for step in steps:
        if unpaid <= 0:
            break
        reached.append(step["label"])
        unpaid -= step["from_stocks"]
    window = plan["quarters"] if not steps else min(plan["quarters"], max(1, -(-_months_between(facts["today"], steps[0]["end"]) // 3)))
    positions, for_reserve, for_goal = {}, reserve, to_goal
    for p in plan["positions"]:
        sale = (p["excess"] + limit * out).quantize(whole_won)
        now = min(for_reserve, sale)
        if sale - now < _DUST:      # A won or two of rounding is not a second sale.
            now = sale
        left = sale - now
        goal = min(for_goal, left)
        if to_core == 0 or left - goal < _DUST:   # Nothing, or only rounding, for the core: the rest is the goal's.
            goal = left
        for_reserve, for_goal = max(Decimal(0), for_reserve - now), max(Decimal(0), for_goal - goal)
        quarters = window if goal > 0 else plan["quarters"]
        positions[p["key"]] = {"name": p["name"], "sale": sale, "reserve": now, "left": left, "to_goal": goal,
                               "to_core": left - goal, "quarters": quarters, "per_quarter": left / quarters}
    return {"reserve": reserve, "left": to_goal + to_core, "to_goal": to_goal, "to_core": to_core,
            "goal": "·".join(dict.fromkeys(reached)) or (steps[0]["label"] if steps else None), "positions": positions}


_DUST = Decimal(1000)  # Won: below this a remainder is rounding, not money to place.


def small_reserve_gap(facts: dict[str, Any]) -> bool:
    """What is left each month after the investing transfers closes the reserve gap within SMALL_GAP_MONTHS
    (the same money the spending room sets the gap aside from)."""
    gap, surplus = facts["sectors"]["cash"]["reserve_gap"], facts["unallocated"]
    return bool(gap) and surplus is not None and surplus > 0 and gap <= surplus * SMALL_GAP_MONTHS


def _reserve_purpose(cash: dict[str, Any]) -> str:
    """Why the reserve, in terms of what can really happen to this household. A gap in pay is not named: the
    client does not see it as a near-term risk (2026-10-24), and the client-set size already reflects that."""
    months, whose, target = cash["emergency_months_assumption"], cash["emergency_months_basis"], short_won(cash["reserve_target"])
    basis = (f"기준은 고객님이 정하신 월 지출 {months}개월분인 {target}입니다. " if whose == "client" else
             f"기준은 Smith가 제안하는 월 지출 {months}개월분인 {target}이며, 아직 고객님 확인 전입니다. " if whose == "proposed"
             else f"기준은 월 지출 {months}개월분인 {target}으로, 가정한 값입니다. ")
    return ("비상금은 의료비·경조사·집 수리처럼 갑자기 생기는 큰 지출을 치르고, 주가가 떨어진 때 주식을 싸게 팔지 않아도 되게 "
            "하는 완충입니다. " + basis)


def _reserve_basis(cash: dict[str, Any]) -> str:
    """The certainty label of the reserve size: the client's own, Smith's unconfirmed proposal, or the default."""
    months, whose = cash["emergency_months_assumption"], cash["emergency_months_basis"]
    return (f"기준(고객님 설정, 비상금 월 지출 {months}개월)" if whose == "client" else
            f"가정(Smith 제안 비상금 기준 월 지출 {months}개월, 고객 확인 전)" if whose == "proposed" else
            f"가정(비상금 기준 월 지출 {months}개월)")


def _confirm_ask(cash: dict[str, Any]) -> str:
    """Asks the client to confirm a size Smith proposed; nothing for the client's own or the default."""
    if cash["emergency_months_basis"] != "proposed":
        return ""
    return f" 기준 {cash['emergency_months_assumption']}개월이 맞는지 알려 주시면 그 기준으로 확정하겠습니다."


def _emergency_reserve(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    cash = facts["sectors"]["cash"]
    gap, surplus = cash["reserve_gap"], facts["available"]
    if gap == 0:  # Met.
        return None
    if gap is None or surplus is None:
        return Undetermined("비상금", "현금이나 월 현금흐름 가운데 원화로 환산하지 못한 금액이 있습니다.")
    months_cover = facts["kpis"]["immediate_months"]
    fill_months = None if surplus <= 0 else (gap / surplus).to_integral_value(rounding=ROUND_CEILING)
    small = small_reserve_gap(facts)
    priority = 1 if months_cover is not None and months_cover < 1 else 3 if small else 2
    days = cash["liquidity"].get("days")  # Hermes-managed assets are not counted (never proposed for sale).
    swap = facts["reserve_swap"]
    if swap is not None and swap["one_step"]:
        return _reserve_by_swap(facts, swap, priority, months_cover)
    now = f"지금은 월 지출의 {'미상' if months_cover is None else f'{months_cover:.1f}개월'}분({short_won(cash['immediate'])})입니다. "
    basis = _reserve_basis(cash)
    if small:
        return Proposal(
            key="emergency-reserve", priority=priority, watch=("gap", "target"), tolerance=Decimal("0.25"),
            form="surplus-short", headline=f"비상금 {short_won(gap)}, 두 달 여유로 채움",
            title=(f"비상금은 기준까지 {short_won(gap)}만 남아, 주식을 팔 필요 없이 앞으로 {SMALL_GAP_MONTHS}개월 동안 "
                   f"남는 돈에서 매월 {short_won(gap / SMALL_GAP_MONTHS)}씩 채우시면 됩니다."),
            why=_reserve_purpose(cash) + now + "이 정도 차이는 주식을 팔아 세금과 수수료를 치를 일이 아닙니다.",
            effect=(f"정기 적립·연금 이체를 그대로 두고도 매월 남는 {short_won(facts['unallocated'])} 가운데 "
                    f"{short_won(gap / SMALL_GAP_MONTHS)}이면 {SMALL_GAP_MONTHS}개월 뒤 기준에 닿습니다."),
            risks="비상금은 수시로 넣고 빼면서 이자가 붙는 계좌(CMA·파킹통장)에 두시면 손해를 줄일 수 있습니다." + _confirm_ask(cash),
            timing="다음 월급일부터", reconsider="월 지출이 크게 바뀌면 다시 계산합니다.",
            certainty=f"계산(기록된 현금흐름) + {basis}", figures={"gap": gap, "target": cash["reserve_target"]})
    return Proposal(
        key="emergency-reserve", priority=priority, watch=("gap", "target"), tolerance=Decimal("0.25"),
        form="surplus", headline=f"비상금 {short_won(gap)} 보강",
        title=f"바로 꺼내 쓸 수 있는 비상금을 {short_won(cash['reserve_target'])}까지 {short_won(gap)} 더 마련하시길 권합니다.",
        why=(_reserve_purpose(cash) + now
             + f"주식 등 며칠 안에 팔 수 있는 자산({short_won(days)})도 있지만, 시세가 떨어진 때 팔아야 할 수 있습니다."),
        effect=(f"매월 여유 {short_won(surplus)}을 먼저 비상금에 넣으면 약 {fill_months}개월이면 채워집니다."
                if fill_months else "매월 여유 자금이 없어 다른 자산을 옮겨 채워야 합니다."),
        risks=("비상금은 수익이 낮습니다. 수시로 넣고 빼면서 이자가 붙는 계좌(CMA·파킹통장)에 두면 손해를 줄일 수 있습니다."
               + (" 소득이 안정적이라면 기준을 3개월로 낮추셔도 됩니다." if cash["emergency_months_basis"] == "default"
                  else _confirm_ask(cash))),
        timing="다음 월급일부터",
        reconsider="월 지출이 바뀌거나 기준 개월 수를 바꾸기로 하시면 다시 계산합니다.",
        certainty=basis,
        figures={"gap": gap, "target": cash["reserve_target"]})


def _reserve_by_swap(facts: dict[str, Any], swap: dict[str, Any], priority: int, months_cover: Decimal | None) -> Proposal:
    """The one-step fill: sell the excess above the single-company limit (or holdings with an exit opinion) for
    the gap, and leave the monthly surplus to its investing and spending. A total-balance-sheet view, not a
    mental-accounting one (report design §17.1)."""
    cash, left = facts["sectors"]["cash"], facts["unallocated"]
    gap, excess = swap["gap"], swap["concentration_excess"]
    source = (f" 한 종목 한도({percent(holdings.CONCENTRATION_LIMIT, 0)})를 넘는 금액이 {short_won(excess)}이라, 그 초과분부터 "
              "정리하면 비상금 마련과 집중 완화를 한 번에 해결합니다." if excess >= gap else
              (f" 한 종목 한도를 넘는 초과분 {short_won(excess)}을 먼저 쓰고, 나머지는 정리 의견이 있는 종목에서 채웁니다."
               if excess > 0 else " 정리 의견이 있는 종목(손실 종목, 역할이 겹치는 종목)부터 정리해 채웁니다."))
    return Proposal(
        key="emergency-reserve", priority=priority, watch=("gap", "target"), tolerance=Decimal("0.25"),
        form="swap", headline=f"비상금 {short_won(gap)}, 과비중 주식으로 마련",
        title=(f"비상금 부족분 {short_won(gap)}은 월급에서 떼지 말고, 보유 주식 가운데 비중이 과한 종목이나 정리할 종목을 "
               f"{short_won(gap)}만큼 정리해 한 번에 채우시길 권합니다."),
        why=(_reserve_purpose(cash) + f"지금은 월 지출의 "
             f"{'미상' if months_cover is None else f'{months_cover:.1f}개월'}분({short_won(cash['immediate'])})으로 기준에 "
             f"{short_won(gap)}이 모자랍니다. 그런데 며칠 안에 팔 수 있는 주식·펀드가 "
             f"{short_won(swap['sellable_within_days'])}으로 부족분의 {swap['multiple']:.0f}배가 넘습니다. 통장 하나만 보고 월 여유 자금을 "
             "몇 달씩 비상금에 묶는 것은 자산 전체를 보지 않는 계산입니다." + source),
        # One monthly figure, the one the surplus cards call 남는 돈 (what is left after every standing transfer): the
        # letter of 2026-11-21 gave 585만 here (before the investing transfers) beside 410만 everywhere else.
        effect=("비상금은 이번 달 안에 채워지고, 정기 적립과 연금 이체는 그대로 이어집니다."
                + (f" 그 이체 뒤에 매월 남는 {short_won(left)}도 비상금에 묶이지 않습니다." if left is not None and left > 0 else "")),
        risks=("주식을 팔 때는 시세와 세금(해외 종목은 양도세와 연 기본공제), 수수료가 따릅니다. 시세가 낮을 때 "
               "파는 것이 아깝다면 두세 번에 나눠 옮기셔도 되지만, 비상금은 수익을 내는 돈이 아니라 보험입니다. 비상금은 수시로 "
               "넣고 빼면서 이자가 붙는 계좌(CMA·파킹통장)에 두십시오." + _confirm_ask(cash)),
        timing="이번 달 안에 한 번",
        reconsider="월 지출이 바뀌거나, 팔 수 있는 자산이 크게 줄거나, 기준 개월 수를 바꾸기로 하시면 다시 계산합니다.",
        certainty=(f"계산(현재 평가액) + {_reserve_basis(cash)} + 가정(매도 가능 자산이 부족분의 {SWAP_MULTIPLE}배 이상이면 "
                   "일시 충당)"),
        figures={"gap": gap, "target": cash["reserve_target"], "sellable_within_days": swap["sellable_within_days"],
                 "concentration_excess": excess})


def _glide(facts: dict[str, Any]) -> dict[str, Any] | None:
    """Dated needs within the horizon that an owner pays from their own money, and how much of them rests on
    that owner's stocks (holdings.glide_plan). A lease deposit belongs to the owner of the obligation and is
    net of a new tenant's deposit when enough recent contracts show the market level; the home goal is the
    client's (the home calculation is self-only) and is what liquid money must add to the home equity.
    Another member's money is never assumed to pay the client's goal, nor the other way round, and since each member
    gets their own letter (report design §42) only the reader's own needs are planned here: the other member's
    lease is moved out of their stocks in their own letter."""
    needs = []
    for lease in facts["leases"]:
        if lease["amount"] is None or lease["owner"] != "self":
            continue
        own = lease["amount"]
        if _planned_sale(lease) and lease["need"] is not None:
            own = lease["need"]  # The sale at the lease's end returns the deposit; only a shortfall is own money
            #                      (an unpriced sale keeps the whole deposit: the conservative figure).
        elif lease["jeonse"] is not None and lease["jeonse_basis"] >= MIN_BASIS:
            own = max(Decimal(0), own - lease["jeonse"])
        label = "전세보증금 반환" + ("" if lease["owner"] == "self" else "(가족 명의)")
        needs.append(holdings.Need(label, lease["due"], own, lease["owner"]))
    home = facts["kpis"]["home_progress"]
    # The home move rests on the client's money: in the spouse's letter it is the other member's need (§42).
    if home and home.get("from_liquid") is not None and home.get("owner", "self") == "self":
        needs.append(holdings.Need("주택 이전", home["target_date"], home["from_liquid"], "self"))
    # The stocks sold this month for the reserve are no longer there to pay a goal (Codex review 2026-11-22: the two
    # cards together sold more than the reader holds). The reserve's cash is not goal money either, so only the
    # stocks shrink.
    resources, swap = facts["resources"], facts["reserve_swap"]
    mine = resources.get("self") or {}
    if swap is not None and swap["one_step"] and mine.get("stocks") is not None:
        resources = {**resources, "self": {**mine, "stocks": max(Decimal(0), mine["stocks"] - swap["gap"])}}
    return holdings.glide_plan(today=facts["today"], needs=needs, resources=resources)


_GLIDE_RECONSIDER = {"전세보증금 반환": "보증금을 새 세입자 보증금이나 재계약으로 돌려드리기로 정하시면 그 부분은 빠집니다. ",
                     "주택 이전": "주택 이전 시기·금액이나 자금 조달 방법(대출, 배우자 부동산)이 정해지면 다시 계산합니다. "}


def _goal_stocks_glide(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    """Money needed at a known date within three years should not depend on the stock price that day:
    move the part that rests on stocks to safe assets in quarterly steps (report design §12.4)."""
    plan = facts["glide"]
    if plan is None:
        return None
    if not plan["steps"]:
        return Undetermined("목표 자금 안의 주식", "주식·현금·월 현금흐름 가운데 원화로 환산하지 못한 금액이 있습니다.")
    first, rest = plan["steps"][0], plan["steps"][1:]
    later = "".join(f" {s['due']:%Y년 %m월} {s['label']}에도 주식 {short_won(s['from_stocks'])}이 필요하며, "
                    f"{s['start']:%Y년 %m월}부터 분기마다 약 {short_won(s['per_quarter'])}씩 옮기는 계획입니다." for s in rest)
    begin = "부터 분기마다" if first["started"] else "부터(아직 시작 전) 분기마다"
    # Which stocks are sold first, from the one sale order (§54): the reserve's sale this month is outside this
    # amount (the plan counts the stocks left after it), and the trim of a stock above the single-company limit is
    # the first of these sales, not a second one.
    order, swap = facts["sale_order"], facts["reserve_swap"]
    swapped = swap is not None and swap["one_step"]
    apart = f"이번 달 비상금으로 정리할 {short_won(swap['gap'])}은 이 금액에 들어 있지 않습니다. " if swapped else ""
    sequence = ""
    if order is not None and order["to_goal"] > 0:
        names = "·".join(p["name"] for p in order["positions"].values() if p["to_goal"] > 0)
        sequence = (f"옮길 주식 가운데 한 종목 한도를 넘는 {names} 정리분 약 {short_won(order['to_goal'])}부터 팝니다. "
                    "한 종목 비중 줄이기 제안과 같은 매도이며 따로 더 파는 것이 아닙니다. ")
    return Proposal(
        key="goal-stocks-glide", priority=2 if first["started"] else 3, identity=f"goal-stocks-glide:{first['due']}",
        watch=("earmarked",), tolerance=Decimal("0.25"),
        headline=f"{first['label']} 자금 안전자산 이동(분기 {short_won(first['per_quarter'])})",
        title=(f"{first['due']:%Y년 %m월} {first['label']}에 쓸 돈 가운데 약 {short_won(first['from_stocks'])}이 주식에 "
               f"있습니다. {first['start']:%Y년 %m월}{begin} 약 {short_won(first['per_quarter'])}씩 예금·단기채 같은 안전 자산으로 "
               "옮기시길 권합니다."),
        # The reason first: the overview card shows only the first sentence (user review 2026-11-02: it showed
        # how Smith counts, not why to move the money).
        why=(f"주식은 한 해에 {percent(plan['drawdown'], 0)} 넘게 떨어지는 해도 있어, {first['label']} 때 주가가 그만큼 내려 "
             f"있으면 계획보다 약 {short_won(first['from_stocks'] * plan['drawdown'])}이 모자랍니다. 지금 현금과 그때까지 모일 여유 자금만으로는 모자라 "
             f"그 날짜에 주식을 팔아 마련해야 하는 금액이 약 {short_won(first['from_stocks'])}이고, Smith는 이 계획에 주식을 "
             "지금 평가액 그대로 넣어 계산합니다. 날짜가 정해진 돈은 날짜가 가까워질수록 값이 덜 흔들리는 곳에 두는 것이 원칙입니다."
             + later),
        effect=(f"목표 {holdings.GLIDE_END_MONTHS}개월 전까지 나눠 옮겨 두면, 그 사이 주가가 떨어져도 계획이 흔들리지 않습니다. "
                + apart
                + (f"나머지 주식 {short_won(plan['free'])}은 장기 성장 자산으로 그대로 둡니다. " if plan["free"] > 0 else
                   ("그 밖의 보유 주식" if swapped else "지금 보유한 주식") + " 전부가 이 목표 자금에 해당합니다. 장기 성장 투자는 "
                   "목표 이후에 쓸 돈(연금 계좌 등)에서 이어 가시는 것이 맞습니다. ")
                + sequence + "한 번에 팔지 않고 나눠 옮기므로 특정 시점의 주가에 덜 좌우됩니다."),
        risks=("옮긴 뒤 주가가 오르면 그만큼의 이익을 놓칩니다. 공격형 성향을 우선하신다면 옮기는 금액을 줄이는 대신, 부족할 때 쓸 "
               "다른 재원(재계약, 대출 한도)을 미리 확인해 두는 방법도 있습니다. 미국 주식은 한 해 이익이 "
               f"{short_won(tax.OVERSEAS_DEDUCTION)}을 넘으면 넘는 부분에 양도세 {percent(tax.OVERSEAS_RATE, 0)}가 붙으므로, 손실 종목이나 국내 종목부터 "
               "팔거나 해마다 공제 한도 안에서 나눠 파는 편이 세금에 유리합니다."),
        timing=f"{first['start']:%Y.%m}~{first['end']:%Y.%m}, 분기마다 {first['quarters']}번",
        # By the need's kind, whatever qualifier its label carries (a missing key once failed the whole report).
        reconsider=("".join(dict.fromkeys(_GLIDE_RECONSIDER.get(s["label"].split("(")[0], "") for s in plan["steps"]))
                    + "월 여유 자금이 크게 달라지거나 주식 평가액이 크게 바뀌면 다시 계산합니다."),
        certainty=(f"계산(현재 평가액·현금흐름 유지 가정) + 가정(주가 {percent(plan['drawdown'], 0)} 하락 스트레스, "
                   "주택은 기준 시나리오)"),
        figures={"earmarked": plan["earmarked"], "from_stocks": first["from_stocks"],
                 "per_quarter": first["per_quarter"], "stress": plan["stress"]})


def _concentration_trim(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    """An individual stock above the single-company limit is sold down to it in quarterly steps, into the
    broad-index core or, while a dated goal counts those stocks, into safe assets (report design §17.4, the
    destination from sale_order, §54). When the stock is the employer's, the client's salary and share
    grants already ride on that company: human capital and financial assets are concentrated twice, so this
    is the first investment proposal."""
    plan = facts["concentration"]
    if plan is None:
        return None
    if plan["unknown"]:
        return Undetermined("집중 종목 정리", "증권 가운데 원화로 환산하지 못한 금액이 있어 종목 비중을 계산하지 못했습니다.")
    first = plan["positions"][0]
    limit, quarters = percent(plan["limit"], 0), plan["quarters"]
    drop = holdings.STRESS_DRAWDOWN
    employer = first["employer"]
    grants = any(i.in_stock and i.owner_id == "self" and i.symbol == first["symbol"] for i in facts["pay"])
    double = ("" if not employer else
              " 월급" + ("과 예정된 주식 보상" if grants else "") + "도 같은 회사에서 나오므로, 인적 자본(앞으로 벌 소득)과 금융 자산이 "
              "한 회사에 겹쳐 있습니다(이중 집중). 회사 실적이 나빠져 성과급이 줄고 주가가 내리면 소득과 자산이 같은 때에 함께 줄어듭니다.")
    # What is sold when and where the money goes come from the one sale order (§54): the reserve's part this month,
    # the rest in quarterly steps, to safe assets while a dated goal counts these stocks and to the core otherwise.
    order = facts["sale_order"]
    part, goal = order["positions"][first["key"]], order["goal"]
    others = "".join(f" {p['name']}도 한도를 {short_won(p['excess'])} 넘어 같은 방식으로 분기마다 약 "
                     f"{short_won(order['positions'][p['key']]['per_quarter'])}씩 정리합니다."
                     for p in plan["positions"][1:] if order["positions"][p["key"]]["left"] > 0)
    where = trim_destination(part, goal)
    if part["left"] == 0:
        after = "정리한 돈은 이번 달 비상금이 됩니다."
    else:
        kept = ("" if part["to_goal"] == 0 else
                f"이 주식은 {goal}에 쓸 돈으로 계산되어 있어, 정리한 돈을 지수펀드에 넣으면 그 날짜 전에 다시 팔아야 합니다. 그래서 "
                f"안전 자산에 둡니다. 이 정리는 {goal} 자금을 안전 자산으로 옮기는 제안에서 가장 먼저 파는 주식이며 따로 더 파는 것이 "
                "아닙니다. ")
        grown = ("" if part["to_core"] == 0 else
                 ("그 뒤에 정리하는 몫은" if part["to_goal"] > 0 else "옮긴 돈은") + " 넓은 지수펀드에서 시장 전체의 성장을 따릅니다. ")
        after = kept + grown + "실적 발표 뒤 주가가 좋은 구간에 나눠 팔면 한 시점의 주가에 덜 좌우됩니다."
    # The base is named and the share has one decimal, as in the holdings list: the letter of 2026-11-17 gave this
    # share as 39%, 39.5% and 40%, beside the household's 23% with no word on whose holdings each was.
    quarters = part["quarters"]
    title = (f"{first['name']} 비중이 고객님 명의 주식의 {percent(first['share'], 1)}로 한 종목 한도 {limit}를 넘습니다. "
             + trim_schedule(part, first["excess"], f"정리해 {where} 옮기시길 권합니다."))
    grant_rule = ("" if not employer else
                  " 앞으로 받는 자사주 보상은 비중이 한도 안으로 내려올 때까지 받는 즉시 전부 지수펀드로 분산하는 원칙을 권합니다."
                  # By whether a dated goal rests on the reader's stocks at all, not by this sale's own split: a trim
                  # wholly spent on the reserve still leaves the goal waiting for the next shares (Codex review 2026-11-22).
                  if not (facts["glide"] or {}).get("steps") else
                  " 앞으로 받는 자사주 보상도 비중이 한도 안으로 내려올 때까지 받는 즉시 팔아 같은 순서(비상금, 목표 자금, 그다음 "
                  "지수펀드)로 두시길 권합니다.")
    # The picks table buys the broad-index core with `per_quarter` (picks.pick_table): absent when none of this
    # holding's money goes there, so the card names no index fund for money it sends to safe assets.
    core_step = {} if part["to_core"] == 0 else {"per_quarter": part["to_core"] / quarters}
    return Proposal(
        key="concentration-trim", priority=1 if employer else 2, identity=f"concentration-trim:{first['key']}",
        watch=("excess",), tolerance=Decimal("0.25"),
        headline=(f"{_short_name(first['name'])} 초과분, 비상금 매도로 정리" if part["left"] == 0 else
                  f"{_short_name(first['name'])} 초과분 1차 리밸런싱(분기 {short_won(part['per_quarter'])})"),
        title=title,
        # In figures, not "자산이 흔들립니다" (user review 2026-10-18): what a fall of that stock takes off the stocks.
        why=(f"{first['name']} 주가가 {percent(drop, 0)} 빠지면 주식 자산 전체가 {percent(first['share'] * drop, 1)} 줄어듭니다. "
             f"지금 {josa(first['name'], '은는')} {short_won(first['value'])}으로 고객님 명의 주식의 {percent(first['share'], 1)}입니다." + double + others),
        effect=(f"한도 {limit} 안으로 낮추면 같은 {percent(drop, 0)} 하락에도 주식 자산이 줄어드는 폭이 {percent(plan['limit'] * drop, 1)}에 "
                "그칩니다. " + after + grant_rule),
        risks=("정리한 뒤 그 종목이 더 오르면 그만큼의 이익을 놓칩니다. 세금은 종목의 시장에 따라 다르니(국내 상장 주식은 대주주가 아니면 "
               "양도세가 없고, 해외 종목은 연 기본공제를 넘는 이익에 양도세) 팔기 전에 확인하십시오. 회사를 깊이 "
               "이해하셔서 집중을 유지하시겠다면, 그 판단의 근거를 기록해 두시길 권합니다."),
        timing=("이번 달 비상금 매도와 함께" if part["left"] == 0 else f"{facts['today']:%Y.%m}, 이번 분기에 한 번" if quarters == 1
                else f"{facts['today']:%Y.%m}부터 {quarters}분기, 분기마다 한 번(실적 발표 뒤)"),
        reconsider="비중이 한도 아래로 내려오거나, 회사 주식 보상 계획이 바뀌거나, 한 종목 한도를 바꾸기로 하시면 다시 계산합니다.",
        certainty=f"계산(현재 평가액) + 가정(한 종목 한도 {limit}, {quarters}분기 분할)",
        figures={"excess": first["excess"], "sale": part["sale"], "sell_per_quarter": part["per_quarter"], **core_step,
                 "share": first["share"], "value": first["value"]})


def trim_destination(part: dict[str, Any], goal: str | None) -> str:
    """Where the quarterly part of a trimmed holding goes (its part of sale_order), as "…으로"; "" when its whole
    sale fills the reserve."""
    if part["left"] == 0:
        return ""
    safe = f"{goal} 자금을 두는 예금·단기채 같은 안전 자산으로"
    if part["to_goal"] > 0 and part["to_core"] > 0:
        return f"약 {short_won(part['to_goal'])}까지는 {safe}, 그 뒤 약 {short_won(part['to_core'])}은 넓은 지수펀드(코어)로"
    return safe if part["to_goal"] > 0 else "넓은 지수펀드(코어)로"


def trim_schedule(part: dict[str, Any], excess: Decimal, ending: str) -> str:
    """A trimmed holding's sale in the reader's words, closed by `ending` (the card's recommendation or the code
    opinion's standard): today's excess when the money stays in stocks; otherwise the larger sale that reaches the
    limit, the reserve's part of it this month and the rest in quarterly steps."""
    steps = (f"이번 분기에 {ending}" if part["quarters"] == 1 else
             f"{part['quarters']}분기에 걸쳐 분기마다 약 {short_won(part['per_quarter'])}씩 {ending}")
    if part["sale"] == excess:
        return f"초과분 약 {short_won(excess)}을 {steps}"
    lead = (f"한도에 맞추려면 약 {short_won(part['sale'])}을 정리해야 합니다. 판 돈이 주식 밖으로 나가 주식 전체도 함께 줄기 때문에, "
            f"지금 기준 초과분 {short_won(excess)}보다 많습니다. ")
    if part["left"] == 0:
        return lead + "이 금액은 이번 달 비상금을 채우는 매도에 모두 들어가, 따로 더 정리할 금액은 없습니다."
    if part["reserve"] > 0:
        return (lead + f"이 가운데 {short_won(part['reserve'])}은 이번 달 비상금으로 먼저 정리하고, 남는 약 "
                f"{short_won(part['left'])}을 {steps}")
    return lead + f"이 금액을 {steps}"


def insurance_review(facts: dict[str, Any]) -> dict[str, Any] | None:
    """The client's own premiums against the client's own income and the home date (report design §17.5, per person
    since §42): the share of monthly income, the premiums large enough to be savings-type (SAVINGS_PREMIUM_MIN a
    month) with their tax-free maturity year, and whether that maturity falls after the home move (a duration
    mismatch). None without premiums of the client's own, or when one could not be converted."""
    home = facts["kpis"]["home_progress"]
    goal_year = None if home is None else home["target_date"].year
    monthly_of = {"monthly": 1, "quarterly": 3, "annual": 12}
    # The premiums still being paid (recurring and running today), as the household sector counted them.
    flows = [(None if amount is None else amount / monthly_of[frequency], start)
             for amount, frequency, start in facts["tax"]["premiums_running"]]
    if not flows or any(monthly is None for monthly, _ in flows):
        return None
    premiums, income = sum((monthly for monthly, _ in flows), Decimal(0)), facts["tax"]["monthly_income"]
    share = premiums / income if income else None
    if not premiums:
        return None
    savings = []
    for monthly, start in flows:
        if monthly >= SAVINGS_PREMIUM_MIN:
            maturity = int(start[:4]) + SAVINGS_INSURANCE_YEARS
            savings.append({"monthly": monthly, "maturity_year": maturity,
                            "mismatch": goal_year is not None and maturity > goal_year})
    savings_total = sum((s["monthly"] for s in savings), Decimal(0))
    return {"monthly_premiums": premiums, "share_of_income": share, "limit": INSURANCE_SHARE_LIMIT,
            "over_limit": share is not None and share > INSURANCE_SHARE_LIMIT,
            "savings_type": savings, "savings_monthly": savings_total, "home_year": goal_year,
            "mismatch": any(s["mismatch"] for s in savings)}


def _insurance_review(facts: dict[str, Any]) -> Proposal | None:
    review = insurance_review(facts)
    if review is None or not (review["over_limit"] or review["mismatch"]):
        return None
    share, premiums = review["share_of_income"], review["monthly_premiums"]
    savings = review["savings_monthly"]
    over = (f"월 보험료 {short_won(premiums)}이 월 소득의 {percent(share, 0)}로 기준 {percent(INSURANCE_SHARE_LIMIT, 0)}를 넘습니다."
            if review["over_limit"] else f"월 보험료는 {short_won(premiums)}입니다.")
    mismatch = "".join(
        f" 월 {short_won(s['monthly'])}을 내는 보험이 저축성이라면 비과세 만기(가입 {SAVINGS_INSURANCE_YEARS}년, {s['maturity_year']}년)가 "
        f"주택 이전 시점({review['home_year']}년)보다 늦어, 그 돈은 가장 필요한 때 쓸 수 없습니다(기간 불일치)."
        for s in review["savings_type"] if s["mismatch"])
    title = (f"{over} 저축성 보험의 감액완납·중도인출·추가 납입 중단을 검토해 매월 현금흐름을 되찾으시길 권합니다."
             if review["over_limit"] else
             "저축성 보험의 만기가 주택 이전보다 늦습니다. 감액완납이나 추가 납입 중단으로 그 돈을 필요한 시점에 맞추시길 권합니다.")
    return Proposal(
        key="insurance-review", priority=2, watch=("premiums",), tolerance=Decimal("0.2"),
        headline="저축성 보험 납입·만기 조정 검토",
        title=title,
        why=(over + mismatch + " 보장성 보험(사고·질병에 대비하는 보험)은 유지하되, 저축성 보험(목돈을 모으는 보험)은 수익이 낮고 "
             "중간에 꺼내기 어려워 현금흐름 개선의 첫 후보입니다."),
        effect=(f"저축성으로 보이는 납입 {short_won(savings)}을 멈추면 매월 그만큼 여유가 늘어 1년에 {short_won(savings * 12)}입니다. "
                if savings else "저축성 납입을 줄이면 그만큼 매월 여유가 늘어납니다. ")
               + "감액완납(더 내지 않고 보장·적립을 줄여 유지)은 계약을 지키면서 납입을 멈추고, 중도인출은 계약을 유지한 채 일부를 꺼냅니다.",
        risks=("중도 해지는 환급금 손실과 비과세 혜택 상실이 함께 생기므로 가장 마지막 선택입니다. 보험 종류(보장성·저축성)와 "
               "해약환급금을 알려 주시면 어느 계약부터 손볼지 정확히 계산해 드립니다. 보장 공백이 생기지 않는지 함께 확인하십시오."),
        timing="다음 보험료 납입일 전까지 보험사 앱에서 계약 종류와 환급금 확인",
        reconsider="보험료가 바뀌거나, 보험 종류와 해약환급금이 확인되거나, 주택 이전 시점이 바뀌면 다시 계산합니다.",
        certainty=(f"계산(기록된 보험료) + 가정(보험료 기준 소득의 {percent(INSURANCE_SHARE_LIMIT, 0)}, 월 "
                   f"{short_won(SAVINGS_PREMIUM_MIN)} 이상이면 저축성 가능, 비과세 만기 {SAVINGS_INSURANCE_YEARS}년) + 세법 기준"),
        figures={"premiums": premiums, **({} if share is None else {"share": share}), "savings_monthly": savings})


def _surplus_plan(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    summary, surplus = facts["summary"], facts["surplus"]
    if surplus is None:
        return Undetermined("매월 남는 돈의 쓰임새", "월 현금흐름 가운데 원화로 환산하지 못한 항목이 있습니다.")
    allocated = summary.monthly_transfers
    surplus = facts["unallocated"]  # Transfers (for example pension contributions) are already allocated.
    if surplus < SURPLUS_PLAN_MIN:
        return None
    already = (f" 이 가운데 {short_won(allocated)}은 연금 등으로 이미 매월 이체되고 있고, 나머지는" if allocated
               else " 그런데 이 돈이")
    # The one recommendation for this money (§51): how much goes to a standing transfer first and what is left to
    # spend, from the same split the room card prints. Without a computable room the title keeps to the transfer.
    room = facts.get("spending_room")
    split = room is not None and room["transfer"] > 0
    where = "" if not split or not room["transfer_target"] else f"{_transfer_name(room['transfer_target'])} "
    tail = (f"{where}자동이체로 약 {short_won(room['transfer'])}을 먼저 묶고, 남는 약 {short_won(room['free'])}만 쓰시길 권합니다."
            if split else "자동이체로 묶어 두시길 권합니다.")
    return Proposal(
        # The split is watched too: a transfer that moved while the surplus stood still (the reserve or a deposit
        # taking more of it) is another recommendation, never a line in the waiting list or an old decision's
        # (Codex review 2026-11-21). An instance raised before the split existed renews once for the same reason.
        key="surplus-plan", priority=2, watch=("surplus", "transfer") if split else ("surplus",),
        # Named as the part of the monthly surplus without a destination: the letter of 2026-11-02 showed 321만
        # (the tile), this 97만 and the spending room 9만 all as "월 여유" (user review).
        headline=(f"월 {short_won(surplus)}: 자동이체 {short_won(room['transfer'])} 먼저" if split
                  else f"쓰임새 미정 월 {short_won(surplus)} 자동이체 배정"),
        # "남는 돈" names one figure in a letter, what is left after the transfers too (letter review 2026-11-22: the
        # larger figure was "매월 남는" here beside "남는 돈" for the smaller one everywhere else).
        title=(f"수입에서 지출을 뺀 매월 {short_won(surplus + allocated)} 가운데 쓰임새가 정해지지 않은 약 {short_won(surplus)}은 {tail}"
               if allocated else f"매월 남는 약 {short_won(surplus)}은 {tail}"),
        why=(f"수입 {short_won(summary.monthly_inflow)}에서 생활비·대출 상환·보험료 {short_won(summary.monthly_outflow)}을 "
             f"빼면 매월 {short_won(surplus + allocated)}이 남습니다.{already} 어디로 가는지(저축·투자 이체)가 기록되어 있지 않습니다. "
             "정해 두지 않은 돈은 이자가 거의 없는 통장에 머물거나 소비로 흘러가기 쉽습니다."),
        effect=(f"1년이면 {short_won(surplus * 12)}입니다. 순서는 비상금 → 전세보증금 반환 자금 → 주택 이전 자금처럼 "
                "날짜가 가까운 목표부터 채우는 것이 일반적입니다."),
        risks="자동이체 금액을 너무 크게 잡으면 생활비가 모자랄 수 있으니, 여유의 80~90% 수준에서 시작하시길 권합니다.",
        timing="다음 월급일부터",
        reconsider="실제로 이미 자동 저축·투자를 하고 계시면 그 이체를 원장에 기록해 주십시오. 이 제안은 사라집니다.",
        certainty="계산(기록된 현금흐름 기준)" + (f" + 가정(여유의 {percent(TRANSFER_SHARE, 0)}를 먼저 이체)" if split else ""),
        figures={"surplus": surplus, **({"transfer": room["transfer"], "free": room["free"]} if split else {})})


def _transfer_name(label: str) -> str:
    """A planned goal's label as the name of the money sent to it: "주택 이전 목표" -> "주택 이전 자금", and a dated
    one without its date ("큰 지출 목표(2026.11)" -> "큰 지출 자금")."""
    return re.sub(r" 목표(\([^)]*\))?$", " 자금", label)


def _pension_credit(facts: dict[str, Any]) -> Proposal | None:
    """Fill this year's pension credit room (IRP) and split future contributions to use the limits."""
    if not facts["pension_accounts"]:
        return None
    today, plan = facts["today"], tax.pension_plan(facts["tax"])
    gain, rest = plan["credit_gain"], plan["next_rest"]
    # Without credit room this year, more credit next year or a part no credit covers, there is nothing to do.
    if not plan["irp_room"] and not gain and not rest:
        return None
    room = bool(plan["irp_room"])
    # Only the part no credit covers is left to place, and the other member has credit room for it: the split
    # proposal says where it goes (with the ISA as its alternative), so this one does not say it a second way.
    split = pension_split(facts)
    moved = split["monthly"] if split is not None and split["giver"] == "self" else Decimal(0)
    if not room and not gain and moved:
        return None
    # What the split sends to the other member is not also sent to an ISA here (Codex review 2026-11-21).
    rest -= moved
    if room:
        title = f"{today.year}년 12월 31일까지 IRP에 {short_won(plan['irp_room'])}을 넣어 세액공제 한도를 채우시길 권합니다."
        headline = f"연내 IRP {short_won(plan['irp_room'])} 납입(세액공제)"
    elif gain:
        title = f"연금 납입을 연금저축과 IRP로 나눠 세액공제 대상을 연 {short_won(gain)} 늘리시길 권합니다."
        headline = "연금 납입 계좌 나누기"
    else:
        # The credit is already full (review 2026-10-23: the card said splitting would earn it): only where the part
        # no credit covers is kept is open, and it is no deadline.
        title = f"연금저축에 공제 한도를 넘게 넣는 월 {short_won(rest)}은 내년부터 ISA로 돌리는 방안을 검토해 보십시오."
        headline = "공제 밖 연금 납입, ISA 검토"
    excess = (f" 올해 납입 예상은 연금저축 {short_won(plan['savings_paid'])}, IRP {short_won(plan['irp_paid'])}으로, 공제 한도를 "
              f"넘는 {short_won(plan['excess'])}은 공제를 받지 못하지만 꺼낼 때 원금에 세금이 붙지 않습니다." if plan["excess"] else "")
    split = (f" 내년부터 월 {short_won(plan['monthly'])}을 연금저축 {short_won(plan['next_savings'])}, IRP "
             f"{short_won(plan['next_irp'])}으로 나누면 공제 대상이 연 {short_won(gain)} 늘어 세금이 최대 약 "
             f"{short_won(gain * tax.CREDIT_RATE_HIGH)} 줄어듭니다." if gain else
             " 세액공제는 지금 납입으로도 내년 한도를 다 받아 나눠도 늘지 않습니다." if plan["monthly"] else "")
    elsewhere = (f" 공제 밖 월 {short_won(rest)}을 ISA에 넣으면 이익 {short_won(tax.ISA_TAX_FREE)}까지 비과세이고, 3년 만기 뒤 연금 "
                 f"계좌로 옮기면 옮긴 돈의 10%(최대 {short_won(tax.ISA_TRANSFER_CREDIT_CAP)})를 더 공제받습니다. 연금저축에 그대로 두어도 "
                 "원금은 비과세이고 이익은 연금으로 받을 때 낮은 세율이라, 손해가 아니라 선택입니다." if rest else "")
    if moved:
        elsewhere += f" 공제 밖 월 {short_won(moved)}은 배우자분 명의 연금계좌로 돌리는 제안을 따로 드립니다."
    return Proposal(
        key="pension-credit", priority=(1 if today.month >= 10 else 2) if room else 2 if gain else 3,
        identity=f"pension-credit:{today.year}", headline=headline,
        due=date(today.year, 12, 31) if room else None,   # The credit room is this tax year's; next year's split has no deadline.
        watch=("irp_room", "excess", "credit_gain"), tolerance=Decimal("0.2"),
        title=title,
        why=("연금저축과 IRP(개인형 퇴직연금)에 넣은 돈은 합해서 연 900만 원(연금저축만은 600만 원)까지 세금을 돌려받습니다"
             "(세액공제, 공제율 13.2%: 소득세 12%와 지방소득세 1.2%를 합한 실효율)." + excess
             + (f" IRP에는 올해 {short_won(plan['irp_paid'])}이 들어가 공제 한도가 {short_won(plan['irp_room'])} 남아 있습니다."
                if room else "")),
        effect=((f"남은 한도를 채우면 세금이 최대 약 {short_won(plan['refund_gain'])} 줄어듭니다(실제 감소액은 내실 세금 "
                 "범위 안에서 정해집니다)." if room else "") + split + elsewhere).strip(),
        risks=("연금 계좌의 돈은 55세 전에 꺼내면 공제받은 세금을 다시 내야 합니다. 가까운 큰 지출(보증금 반환)에 쓸 돈은 넣지 "
               "마십시오. 한도를 넘게 낸 연금저축 납입분은 다음 해 공제로 돌려 신청할 수 있는지 금융회사에 확인하십시오."
               + (" ISA는 의무 가입 기간이 3년입니다." if rest else "")),
        timing=f"{today.year}.12.31까지(올해 공제분)" if room else f"{today.year + 1}년 1월 납입부터",
        reconsider="올해 IRP에 이미 넣은 금액이 있거나 납입 계획이 바뀌면 다시 계산합니다.",
        certainty=(f"계산(정기 이체를 공제 대상 납입으로 가정) + 세법 기준 {tax.RULES_YEAR}년"),
        figures={"irp_room": plan["irp_room"], "excess": plan["excess"], "refund_gain": plan["refund_gain"],
                 "credit_gain": gain, "next_rest": rest})


def pension_split(facts: dict[str, Any]) -> dict[str, Any] | None:
    """Whose pension contributions should go into the other member's accounts (report design §50, user decision
    2026-11-21: tax-saving moves such as spreading contributions over the couple must be in the letter). The
    credit limit and the low-rate limit on payouts are each person's own, so the money one member pays above their
    credit limit (`next_rest`) earns a credit in the other member's unused room, as far as that room goes.

    Keys: giver, receiver (owner ids), monthly, rate (the receiver's credit rate), rate_assumed (their pay is not
    in the settings), gain (yearly), room_this_year (the receiver's credit room left this year). None unless the
    household has exactly one other member, one of the two pays above their limit while the other has room, and the
    receiver has pay to take a credit from (their gross pay in the settings, or a salary running in the ledger)."""
    others = facts.get("tax_others") or {}
    if len(others) != 1:
        return None
    (other, theirs), = others.items()
    household = facts.get("household") or {}
    members = {"self": facts["tax"], other: theirs}
    plans = {owner: tax.pension_plan(t) for owner, t in members.items()}
    found = None
    for giver, receiver in (("self", other), (other, "self")):
        room = tax.PENSION_TOTAL_LIMIT / 12 - plans[receiver]["next_savings"] - plans[receiver]["next_irp"]
        monthly = min(plans[giver]["next_rest"], room)
        prefix = pension.MEMBER_PREFIX.get(receiver)
        pay = None if prefix is None else household.get(f"{prefix}annual_gross_salary")
        # Without pay there is no income tax for the credit to come off.
        if monthly <= 0 or not (pay or receiver in facts.get("salaried", ())):
            continue
        if found is None or monthly > found["monthly"]:
            rate = tax.credit_rate(pay)
            found = {"giver": giver, "receiver": receiver, "monthly": monthly, "rate": rate, "rate_assumed": not pay,
                     "gain": monthly * 12 * rate, "room_this_year": plans[receiver]["irp_room"]}
    return found


def _pension_split(facts: dict[str, Any]) -> Proposal | None:
    """Move the contributions no credit covers into the other member's pension accounts (`pension_split`)."""
    split = pension_split(facts)
    if split is None:
        return None
    today, monthly = facts["today"], split["monthly"]

    def who(owner: str) -> str:
        return "고객님" if owner == "self" else "배우자분"
    giver, receiver = who(split["giver"]), who(split["receiver"])
    stack = facts.get("pension_stack") or {}
    limits = {owner: pension.private_limit([p for p in stack.get("pipelines", []) if p.get("owner", "self") == owner])
              for owner in (split["giver"], split["receiver"])}
    paying, taking = limits[split["giver"]], limits[split["receiver"]]
    later = ""
    if paying and taking and paying["over"] and not taking["over"] and not taking["incomplete"]:
        later = (f" 받을 때도 {giver}의 연금저축·IRP는 한 해 약 {short_won(paying['yearly'])}으로 그 기준을 넘고, {receiver}은 약 "
                 f"{short_won(taking['yearly'])}으로 여유가 있습니다.")
    married = facts["tax"]["married"]
    gift = ("혼인신고 전에는 배우자 사이 증여 공제(10년간 6억 원)가 적용되지 않아, 한 사람의 돈을 상대 계좌에 직접 넣으면 증여로 볼 수 "
            f"있습니다. {receiver} 본인 급여에서 납입하고 생활비 분담을 그만큼 조정하는 방식이 안전합니다." if married is False else
            f"부부 사이에 옮기는 돈은 증여이지만 10년간 6억 원까지 공제됩니다. {receiver} 본인 급여에서 납입하고 생활비 분담을 "
            "조정하면 옮길 필요도 없습니다.")
    rate = f"{percent(split['rate'], 1)}" + ("로 가정(총급여를 몰라 낮은 쪽)" if split["rate_assumed"] else "")
    this_year = (f" 올해 12월 31일까지 {receiver} 명의로 넣는 돈도 올해 공제에 들어갑니다(올해 한도 {short_won(split['room_this_year'])} 남음)."
                 if split["room_this_year"] else "")
    return Proposal(
        key="pension-split", priority=2, identity=f"pension-split:{today.year}", headline="연금 납입 부부 분산",
        watch=("monthly", "gain"), tolerance=Decimal("0.2"),
        # The saving is in the title: a themed letter prints the title, one sentence of `why` and the timing only.
        title=(f"{giver}이 세액공제 한도를 넘게 넣는 월 {short_won(monthly)}을 {receiver} 명의 연금계좌로 돌려, 세금을 해마다 최대 약 "
               f"{short_won(split['gain'])} 줄이시길 권합니다."),
        why=("연금저축·IRP에 넣을 때 세금을 돌려받는 한도(연 900만 원)와, 연금으로 받을 때 낮은 세율로 끝나는 기준(연 1,500만 원)은 "
             f"사람마다 따로입니다. {giver}은 한도를 다 채우고도 월 {short_won(monthly)}을 더 넣어 그 돈은 공제를 받지 못하는데, "
             f"{receiver} 명의 한도는 비어 있습니다." + later),
        effect=(f"월 {short_won(monthly)}(연 {short_won(monthly * 12)})을 {receiver} 명의 연금저축이나 IRP에 넣으면 {receiver}의 세금이 "
                f"해마다 최대 약 {short_won(split['gain'])} 줄어듭니다(공제율 {rate}). 나중에 연금으로 받을 때는 두 분의 기준을 "
                "나눠 쓰게 됩니다." + this_year),
        risks=(gift + " 연금 계좌의 돈은 55세 전에 꺼내면 공제받은 세금을 다시 냅니다. 가까운 주택 자금으로 쓸 돈이라면 3년 뒤 꺼낼 수 "
               "있는 ISA에 두는 쪽이 맞습니다."),
        timing=f"{today.year + 1}년 1월 납입부터",
        reconsider=f"{receiver}의 급여가 없어져 공제받을 세금이 없거나, 두 분의 납입 계획이 바뀌면 다시 계산합니다.",
        certainty=f"계산(정기 이체를 공제 대상 납입으로 가정) + 세법 기준 {tax.RULES_YEAR}년",
        figures={"monthly": monthly, "gain": split["gain"]})


def _overseas_harvest(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    """Realize overseas gains up to what is left of the yearly basic deduction after this year's sales, so they
    never reach the 22% tax; when the sales already used it, hold further gains until the sale settles next year.
    Hermes-managed positions are left out (Smith never proposes selling them)."""
    t = facts["tax"]
    plan = tax.harvest_plan(t)
    today = facts["today"]
    if plan is None and t["us_positions"] and t["us_unknown"] == t["us_positions"]:
        return Undetermined("해외주식 양도세 기본공제 활용", "미국 주식의 매입 단가가 없어 평가이익을 계산하지 못했습니다.")
    if plan is None or today > plan["trade_by"]:
        return None  # After the last trading day that settles this year, the year's deduction is gone.
    if plan["room"] is None:
        return Undetermined("해외주식 양도세 기본공제 활용",
                            f"올해 판 미국 주식 {t['us_realized_unknown']}건의 이익을 계산하지 못해(환율 없음, 또는 다른 계좌로 "
                            "옮긴 것인지 판 것인지 구분 불가) 남은 공제를 알 수 없습니다.")
    # Used up is about the deduction left, not about how much gain is there to harvest (review 2026-11-03).
    if plan["realized"] > 0 and plan["room"] < tax.HARVEST_EXTRA_MIN:
        return _overseas_used(t, plan, today)
    if plan["realize"] <= 0:
        return None
    # The action first, with the shares and the day (user review 2026-11-02: the card opened with a condition and
    # named neither); the sales Smith has seen this year are already taken off the deduction.
    trade_by = plan["trade_by"]
    realized = plan["sold_gain"] if plan["sell"] else plan["realize"]  # One amount on the card (review 2026-11-02).
    day = f"{trade_by.month}월 {trade_by.day}일({_WEEKDAYS[trade_by.weekday()]})"
    shares = "·".join(f"{s['symbol']} {s['shares']}주" for s in plan["sell"])
    rest = (f"올해 이미 실현한 이익 약 {short_won(plan['realized'])}을 뺀 남은 공제 {short_won(plan['room'])} 안에서 계산했습니다."
            if plan["realized"] else "다른 증권사에서 올해 판 해외 주식 이익이 있다면 그만큼 덜 파십시오.")
    if shares:
        headline = f"연내 {shares} 팔고 다시 사기(이익 {short_won(plan['sold_gain'])})"
        title = (f"미국 현지 {day} 거래까지 {shares}를 팔았다가 다시 사서, 이익 약 {short_won(plan['sold_gain'])}을 해외주식 "
                 f"양도세 기본공제 {short_won(tax.OVERSEAS_DEDUCTION)} 안에서 실현하시길 권합니다. " + rest)
    else:
        headline = f"연내 미국 주식 이익 {short_won(plan['realize'])} 실현"
        title = (f"미국 현지 {day} 거래까지 미국 주식 이익 {short_won(plan['realize'])}만큼을 소수점 매매로 팔았다가 다시 사서 "
                 "해외주식 양도세 기본공제를 쓰시길 권합니다. " + rest)
    return Proposal(
        key="overseas-harvest", priority=1 if today.month >= 11 else 3, identity=f"overseas-harvest:{today.year}",
        due=trade_by,   # The deduction lapses with the year's last settlement. The "used" form below only says to wait.
        watch=("realize",), tolerance=Decimal("0.3"),
        headline=headline, title=title,
        why=(f"해외 주식(과세 대상 국내 주식 포함)은 한 해 이익 {short_won(tax.OVERSEAS_DEDUCTION)}까지 세금이 없고, 넘는 부분에 "
             f"22%가 붙습니다. 지금 이익이 난 미국 주식의 평가이익은 약 {short_won(plan['gains'])}입니다"
             + (f"(손실 중인 종목 {short_won(-plan['losses'])}은 팔기 전까지 상계되지 않습니다)" if plan["losses"] else "")
             + ". 공제는 해마다 새로 주어지고 이월되지 않습니다."),
        effect=(f"이익이 난 종목만 {short_won(realized)}만큼 실현하고 다시 사면, 나중에 낼 세금이 최대 약 "
                f"{short_won(realized * tax.OVERSEAS_RATE)} 줄어드는 시나리오입니다."),
        risks=(_sales_seen(t, plan) + " 원화 손익은 현재 환율로 계산한 근사값이며, 실제 세금은 사고판 날의 환율로 계산됩니다. "
               "매매 수수료·환전 비용과 다시 사는 사이의 가격 변동도 있습니다."
               + (f" 매입 원가를 모르는 종목 {int(plan['unknown'])}개는 계산에서 빠졌습니다." if plan["unknown"] else "")
               + _HERMES_SHARE * bool(t.get("hermes_managed"))),
        timing=(f"미국 현지 {trade_by:%Y.%m.%d} 거래까지. 세금은 결제일로 세고 미국 주식은 다음 거래일(T+1)에 결제되므로 "
                "이날 판 주식은 그해 마지막 거래일에 결제됩니다."),
        reconsider="다른 증권사에서 올해 판 해외 주식이 있거나, 장기 보유 종목의 비중을 바꿀 계획이면 다시 계산합니다.",
        certainty=(f"조건부 시나리오(토스 밖 계좌의 올해 실현 손익 없음·현재 환율 가정) + 세법 기준 {tax.RULES_YEAR}년"),
        figures={"realize": plan["realize"], "saving": plan["saving"], "gains": plan["gains"]})


_HERMES_SHARE = (" Hermes가 운용하는 종목은 매도 대상에서 뺐지만, 그 계좌에서 올해 실현한 이익도 같은 기본공제를 함께 쓰므로 "
                 "Hermes와 상의해 확인하십시오.")


def _overseas_used(t: dict[str, Any], plan: dict[str, Any], today: date) -> Proposal:
    """This year's sales already used (nearly) all of the deduction: a further gain sold before the year's last
    settlement is taxed, the same gain sold a day later falls in next year's deduction (client reply 2026-11-03)."""
    trade_by, room = plan["trade_by"], max(Decimal(0), plan["room"])
    day = f"{trade_by.month}월 {trade_by.day}일({_WEEKDAYS[trade_by.weekday()]})"
    per = Decimal(1_000_000)
    return Proposal(
        key="overseas-harvest", priority=1 if today.month >= 11 else 2, identity=f"overseas-harvest:{today.year}:used",
        watch=("realized",), tolerance=Decimal("0.3"),
        headline="올해 해외주식 공제 소진, 추가 매도는 내년으로",
        title=(f"올해 판 미국 주식 이익이 약 {short_won(plan['realized'])}으로 해외주식 양도세 기본공제 "
               f"{short_won(tax.OVERSEAS_DEDUCTION)}을 {'다' if plan['room'] <= 0 else '거의 다'} 썼습니다. 이익이 난 미국 주식을 "
               f"더 파실 계획이면, 결제일이 내년이 되도록 미국 현지 {day} 다음 거래일부터 파시길 권합니다."),
        why=(f"해외 주식은 한 사람의 한 해 이익 {short_won(tax.OVERSEAS_DEDUCTION)}까지 세금이 없고, 넘는 부분에 "
             f"{percent(tax.OVERSEAS_RATE, 0)}가 붙습니다. 올해 남은 공제는 약 {short_won(room)}입니다. " + _sales_seen(t, plan)),
        effect=(f"올해 더 실현하는 이익은 {short_won(per)}마다 약 {short_won(per * tax.OVERSEAS_RATE)}의 세금이 붙지만, 결제일을 "
                f"내년으로 넘기면 내년 공제 {short_won(tax.OVERSEAS_DEDUCTION)} 안에서는 세금이 없습니다."),
        risks=("주식을 줄여 가는 일정이 있다면, 올해 남은 매도는 국내 주식이나 손실 중인 미국 주식부터 하시면 세금이 늘지 않습니다. "
               "손실 중인 미국 주식을 팔면 그 손실만큼 공제 여유가 다시 생깁니다." + _HERMES_SHARE * bool(t.get("hermes_managed"))),
        timing=f"미국 현지 {trade_by:%Y.%m.%d} 거래까지는 이익 난 미국 주식 매도를 피하기",
        reconsider="다른 증권사에서 올해 해외 주식 손실을 실현했거나, 실제 체결가로 계산한 이익이 공제보다 충분히 작으면 다시 계산합니다.",
        certainty=f"추정(매도 직전 시세·매도 시점 환율) + 세법 기준 {tax.RULES_YEAR}년",
        figures={"realized": plan["realized"], "room": room})


def _sales_seen(t: dict[str, Any], plan: dict[str, Any]) -> str:
    """What Smith knows of this year's overseas sales, and what it cannot see."""
    since = t.get("us_sales_since")
    scope = (f"Smith가 토스 계좌를 읽기 시작한 {since:%Y.%m.%d} 이후" if since is not None and since.year == t["year"]
             else "올해")
    if not t.get("us_sales"):
        return (f"{scope} 토스 계좌에서 판 미국 주식은 없습니다. 다른 증권사 계좌에서 판 해외 주식이 있다면 그 손익과 합쳐 공제가 "
                "한 번만 적용되므로, 증권사 양도소득 내역을 먼저 확인하십시오.")
    names = "·".join(f"{s.name} {s.quantity.normalize():f}주" for s in t["us_sales"])
    return (f"{scope} 토스 계좌에서 판 미국 주식({names})의 이익은 약 {short_won(plan['realized'])}으로 계산했습니다. 매도 직전 "
            "시세로 추정한 값이라 실제 체결가와 다를 수 있고, 다른 증권사 계좌에서 판 주식은 빠져 있으므로 증권사 양도소득 "
            "내역과 대조하십시오.")


_WEEKDAYS = "월화수목금토일"


def _isa(facts: dict[str, Any]) -> Proposal | None:
    """Without an ISA, the tax-free allowance and the extra pension credit at maturity go unused."""
    t = facts["tax"]
    if t["has_isa"] or facts["surplus"] is None or facts["surplus"] <= 0:
        return None
    return Proposal(
        key="isa-open", priority=3, identity="isa-open",
        headline="ISA 개설로 절세 계좌 넓히기",
        title="ISA(개인종합자산관리계좌)를 열어 연금 한도를 넘는 투자금을 그곳에서 굴리시길 권합니다.",
        why=("ISA는 3년 이상 유지하면 계좌 안에서 난 이익 중 200만 원까지 세금이 없고, 넘는 부분도 9.9%로 낮게 과세되는 "
             "계좌입니다(일반 계좌 이자·배당은 15.4%). 만기 때 연금계좌로 옮기면 옮긴 금액의 10%, 최대 300만 원까지 "
             "추가 세액공제도 받습니다. 지금은 ISA가 없습니다."),
        effect=(f"연금 한도를 넘는 투자금이나 매월 남는 여유 자금을 ISA로 돌리면 배당·이자 세금을 줄이고, 만기 후 연금 이전으로 "
                f"최대 약 {short_won(tax.ISA_TRANSFER_CREDIT_CAP * tax.CREDIT_RATE_HIGH)}의 세금을 더 돌려받을 수 있습니다."),
        risks="3년 안에 깨면 혜택이 사라집니다. 2026년 세법개정안에 ISA 개편 내용이 있어, 가입 전 확정 내용을 확인하십시오.",
        timing="개편 확정 후 또는 연내",
        reconsider="ISA 제도 개편 내용이 확정되면 다시 계산합니다.",
        certainty=f"세법 기준 {tax.RULES_YEAR}년",
        figures={})


def _prepayment(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    """The marginal effect of prepaying is set by the highest-rate loan that can be repaid, fixed or not. A
    loan with nothing outstanding (an unused credit line) costs no interest and cannot be prepaid: it is left
    out here and reported as liquidity room instead (user review 2026-10-18)."""
    loans = [l for l in facts["sectors"]["debt"]["loans"] if l["category"] in REPAYABLE and l["rate"] > 0
             and (l["amount"] is None or l["amount"] > 0)]
    cd = facts["cd"]
    if not loans:
        return None
    if cd is None:
        return Undetermined("대출 추가 상환과 예금 비교", "비교 기준인 CD 금리 자료가 없습니다(금리 동기화를 확인하십시오).")
    loan = max(loans, key=lambda l: l["rate"])
    rate, label = loan["rate"], loan["label"]
    deposit = cd["value"] / 100 * (1 - INTEREST_TAX)
    example = Decimal(10_000_000)
    gap = rate - deposit
    verdict = "keep" if gap >= DECISION_MARGIN else "deposit" if gap <= -DECISION_MARGIN else "close"
    # A loan repaid at maturity in one sum has no prepayment running to keep (sample 2026-11-08: the spouse's credit
    # loan read "keep prepaying as now"): the advice is to repay principal early from spare money.
    bullet = loan.get("repayment") == "bullet"
    titles = {"keep": (f"{josa(label, '은는')} 만기에 한 번에 갚는 방식이니, 여유 자금이 생기면 원금을 먼저 줄이는 편이 예금보다 유리합니다."
                       if bullet else f"{label} 원금을 미리 갚는 지금의 방식을 이어가시는 것이 합리적입니다."),
              "deposit": f"{josa(label, '을를')} 미리 갚기보다 예금·채권에 두는 편이 나은지 점검하시길 권합니다.",
              "close": f"{label} 추가 상환과 예금의 차이가 작으니, 꺼내 쓸 수 있는 쪽을 우선하셔도 됩니다."}
    effects = {"keep": "확실한 이자 절감이 예금 이자보다 뚜렷하게 큽니다. 주식 투자는 기대수익이 더 높을 수 있지만 손실 "
                       "가능성이 있어 확실한 절감과 직접 비교할 수는 없습니다.",
               "deposit": "예금 이자가 대출 이자 절감보다 뚜렷하게 커졌습니다. 다만 대출 금리도 곧 다시 정해질 수 있습니다.",
               "close": (f"차이가 {percent(DECISION_MARGIN, 1)}p보다 작아 어느 쪽도 뚜렷이 낫지 않습니다. 이럴 때는 필요할 때 "
                         "다시 꺼내 쓸 수 있는 예금이 더 유연합니다.")}
    return Proposal(
        # Which loan the decision is about (Codex review 2026-11-08): a decision on one loan never stands for another.
        # A mortgage keeps the identity the rule always had, so the client's history on it carries on.
        key="prepayment", priority=2 if verdict == "deposit" else 3,
        identity=f"prepayment:{verdict}" if loan["category"] == "mortgage" else f"prepayment:{verdict}:{loan['category']}",
        watch=("loan_rate", "deposit_after_tax"), tolerance=Decimal("0.15"),
        headline={"keep": f"{label} 여유 자금으로 원금 상환" if bullet else f"{label} 원금 선상환 유지",
                  "deposit": f"{label} 선상환 대신 예금 점검",
                  "close": f"{label} 상환·예금 중 유연한 쪽"}[verdict],
        title=titles[verdict],
        why=(f"갚을 수 있는 대출 중 금리가 가장 높은 것은 {label}({percent(rate)})입니다. 대출을 갚으면 그만큼의 이자를 확실히 "
             f"아끼는 '세금 없는 수익'과 같습니다. 같은 1,000만 원을 단기 예금에 두면 연 {short_won(example * deposit)}"
             f"(CD 91일물 {cd['value']}%에서 이자소득세 15.4%를 뗀 {percent(deposit)}로 근사)을 받고, 대출을 갚으면 연 "
             f"{short_won(example * rate)}의 이자를 아낍니다."),
        effect=effects[verdict],
        risks=("CD 91일물은 은행 간 단기 금리로, 실제 정기예금 금리와 다를 수 있습니다. 갚은 돈은 다시 꺼내 쓰기 어렵고, "
               "중도상환수수료는 대출 약정서를 확인하셔야 합니다. 비상금과 보증금 반환 자금을 먼저 확보하십시오."),
        timing=("여유 자금이 생길 때(중도상환수수료 확인)" if verdict == "keep" and bullet else
                "매월(현행 유지)" if verdict == "keep" else "다음 대출 금리 재산정 전"),
        reconsider=(f"세후 예금 금리와 대출 금리({percent(rate)})의 차이가 {percent(DECISION_MARGIN, 1)}p 안팎으로 바뀌거나, "
                    "보증금 반환 자금이 부족해 보이면 다시 판단합니다."),
        certainty="계산(현재 금리가 유지된다는 가정, 예금 금리는 근사)",
        figures={"loan_rate": rate, "deposit_after_tax": deposit})


def refinance_facts(facts: dict[str, Any]) -> dict[str, Any] | None:
    """The largest mortgage against the market average rate on new bank mortgages (report design §18.4):
    the gap, the yearly interest it costs, the assumed early-repayment fee and the months to earn it back.
    None without a mortgage; `verdict` "unknown" without the market series."""
    mortgages = [l for l in facts["sectors"]["debt"]["loans"] if l["category"] == "mortgage" and l["rate"] > 0
                 and l["amount"] is not None and l["amount"] > 0]
    if not mortgages:
        return None
    loan = max(mortgages, key=lambda l: l["amount"])
    series = facts["market_mortgage"]
    found = {"label": loan["label"], "balance": loan["amount"], "loan_rate": loan["rate"], "rate_type": loan["rate_type"],
             "maturity": loan["maturity"], "market_rate": None, "observed_on": None, "gap": None, "verdict": "unknown",
             "yearly_saving": None, "fee": None, "break_even_months": None, "margin": REFINANCE_MARGIN,
             "fee_rate": PREPAYMENT_FEE_RATE, "stale": False}
    if series is None:
        return found
    if series["stale"]:  # An old monthly figure must not settle a refinancing verdict (review 2026-10-18).
        found.update(stale=True, observed_on=series["observed_on"])
        return found
    market = series["value"] / 100
    gap = loan["rate"] - market
    found.update(market_rate=market, observed_on=series["observed_on"], gap=gap,
                 verdict="keep" if gap <= REFINANCE_MARGIN else "review")
    if found["verdict"] == "review":
        yearly = loan["amount"] * gap
        fee = loan["amount"] * PREPAYMENT_FEE_RATE
        found.update(yearly_saving=yearly, fee=fee, break_even_months=fee / (yearly / 12))
    return found


def _refinance(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    """Keep the mortgage when its rate sits at or below the market average on new loans (plus the margin);
    otherwise size the saving against the early-repayment fee and suggest a refinancing check."""
    r = refinance_facts(facts)
    if r is None:
        return None
    if r["verdict"] == "unknown":
        return Undetermined("주택담보대출 대환 실익",
                            f"시중 주담대 평균 금리(한국은행 신규취급액 기준) 자료가 오래되었습니다(마지막 {r['observed_on']:%Y년 %m월}분, 금리 "
                            "동기화를 확인하십시오)." if r["stale"] else
                            "시중 주담대 평균 금리(한국은행 신규취급액 기준) 자료가 없습니다(금리 동기화를 확인하십시오).")
    label, rate, market = r["label"], r["loan_rate"], r["market_rate"]
    basis = f"한국은행이 집계한 은행 주담대 신규취급 평균 금리 {percent(market)}({r['observed_on']:%Y년 %m월} 기준)"
    if r["verdict"] == "keep":
        return Proposal(
            key="refinance", priority=3, identity="refinance:keep", watch=("loan_rate", "market_rate"), tolerance=Decimal("0.1"),
            headline=f"{label} 대환 없이 유지({percent(rate)})",
            title=f"{label} 금리 {percent(rate)}는 시중 평균 이하 수준이므로, 대환 없이 유지하시는 것이 유리합니다.",
            why=(f"{basis}와 견주면 고객님 대출 금리가 {percent(abs(r['gap']))}p {'낮습니다' if r['gap'] < 0 else '높을 뿐입니다'}. "
                 f"차이가 {percent(REFINANCE_MARGIN, 1)}p 안이면 중도상환수수료와 새 대출의 부대비용을 감안할 때 갈아탈 실익이 없습니다."),
            effect="지금 조건을 유지하면 추가 비용 없이 시중 최저 수준의 금리를 계속 누립니다.",
            risks=("변동금리라면 다음 재산정 때 금리가 오를 수 있습니다. 시중 금리가 더 내려 차이가 벌어지면 그때 다시 비교합니다. "
                   "평균 금리는 신용·담보 조건이 다른 대출의 평균이라 개별 조건과 다를 수 있습니다."),
            timing="유지(다음 금리 재산정일 전 재확인)",
            reconsider=f"시중 평균이 고객님 금리보다 {percent(REFINANCE_MARGIN, 1)}p 넘게 낮아지면 대환을 다시 검토합니다.",
            certainty="계산(한국은행 월간 통계 기준, 개별 대출 조건은 은행 확인 필요)",
            figures={"loan_rate": rate, "market_rate": market})
    return Proposal(
        key="refinance", priority=2, identity="refinance:review", watch=("loan_rate", "market_rate"), tolerance=Decimal("0.1"),
        headline=f"{label} 대환 조건 문의(연 {short_won(r['yearly_saving'])} 절감)",
        title=f"{label} 금리 {percent(rate)}가 시중 평균보다 높으니 대환 조건을 은행에 문의해 보시길 권합니다.",
        why=(f"{basis}보다 고객님 금리가 {percent(r['gap'])}p 높습니다. 잔액 {short_won(r['balance'])} 기준으로 그 차이만큼 "
             f"한 해 약 {short_won(r['yearly_saving'])}의 이자를 더 내는 셈입니다."),
        effect=(f"같은 조건으로 갈아타면 한 해 약 {short_won(r['yearly_saving'])}을 아끼고, 중도상환수수료를 잔액의 "
                f"{percent(PREPAYMENT_FEE_RATE, 1)}로 보면 약 {short_won(r['fee'])}이어서 {r['break_even_months']:.0f}개월이면 "
                "수수료를 회수합니다(가정)."),
        risks=("중도상환수수료율과 잔여 면제 기간은 대출 약정서에 따라 다르고, 새 대출의 한도(LTV·DSR)와 금리는 심사 결과에 달려 "
               "확정이 아닙니다. 규제지역 여부와 주택 수에 따라 대환 자체가 제한될 수 있습니다."),
        timing="이번 달 은행 두 곳 이상 견적 비교",
        reconsider=f"고객님 금리와 시중 평균의 차이가 {percent(REFINANCE_MARGIN, 1)}p 안으로 좁혀지면 유지로 돌아갑니다.",
        certainty="계산(한국은행 월간 평균 금리와 수수료 가정 기준, 실제 조건은 은행 확인 필요)",
        figures={"loan_rate": rate, "market_rate": market, "yearly_saving": r["yearly_saving"]})


def _variable_rate(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    debt, cd = facts["sectors"]["debt"], facts["cd"]
    total = debt["variable_total"]
    topic = "변동금리 대출 이자 변화"
    if total is None:
        return Undetermined(topic, "변동금리 대출 가운데 원화로 환산하지 못한 대출이 있습니다.")
    if not total:
        return None
    if cd is None or cd["change_12m"] is None:
        return Undetermined(topic, "CD 금리의 1년 변화 자료가 없습니다(금리 동기화를 확인하십시오).")
    change = cd["change_12m"] / 100
    monthly = total * change / 12
    one = next(s["monthly_change"] for s in debt["shocks"] if s["shock"] == Decimal("0.01"))
    direction = "내렸습니다" if change < 0 else "올랐습니다" if change > 0 else "그대로입니다"
    return Proposal(
        key="variable-rate", priority=3, watch=("variable_total", "monthly_change"), tolerance=Decimal("0.3"),
        headline="변동금리 재산정 영향 미리 확인",
        title="다음 대출 금리 재산정 때 월 이자가 얼마나 바뀔지 미리 확인해 두시길 권합니다.",
        why=(f"변동금리 대출 {short_won(total)}은 몇 달마다 시장 금리에 맞춰 이자율이 다시 정해집니다. 지난 1년 단기 시장 금리"
             f"(CD 91일물)는 {abs(cd['change_12m']):.2f}%p {direction}. 대출 금리가 같은 폭으로 바뀌면 월 이자는 약 "
             f"{short_won(abs(monthly))} {'줄어듭니다' if monthly < 0 else '늘어납니다'}."),
        effect=f"반대로 금리가 1%p 오르면 월 이자가 약 {short_won(one)} 늘어납니다. 매월 여유 자금으로 감당 가능한 범위인지 함께 보십시오.",
        risks="대출 금리가 어떤 기준(COFIX·금융채 등)을 따르는지에 따라 실제 변화 폭은 다릅니다. 대출 약정서에서 확인하실 수 있습니다.",
        timing="다음 금리 재산정일 전",
        reconsider="기준금리 결정이나 시장 금리가 0.5%p 이상 움직이면 다시 계산합니다.",
        certainty="계산(대출 금리가 시장 금리와 같은 폭으로 움직인다는 가정)",
        figures={"variable_total": total, "monthly_change": monthly})


# --- strategy ---------------------------------------------------------------------------------------------

GOAL_LABELS = {"education": "교육", "major_purchase": "큰 지출", "debt_repayment": "부채 상환", "other": "기타"}
NEAR_COMMITMENT_MONTHS = 12  # A contractual payment due within this long that the surplus cannot reach: act now.


def spending_room(facts: dict[str, Any]) -> dict[str, Any] | None:
    """Guilt-free spending room (report design §16.3), in two figures.

    `room` is the committed basis: the unallocated monthly surplus minus what the emergency reserve
    (filled within SPENDING_FILL_MONTHS, or SMALL_GAP_MONTHS for a small gap) and contractual payments (the nearest lease deposit, net of a new
    tenant's deposit at the market level and of liquid money) need every month. `room_with_goals` also
    keeps the planned dated goals at their current pace: the home goal (what the base scenario's plan
    already saves every month plus its gap spread over the months left, plus the liquid money the lease
    consumed first) and every other dated goal (its whole target spread over the months left, since no
    money is recorded as set aside for it). Each need is floored at zero. None when an input is unknown,
    a goal could not be converted, or a home goal exists but its plan could not be computed.
    """
    surplus, liquid, cash, summary = facts["unallocated"], facts["liquid"], facts["sectors"]["cash"], facts["summary"]
    if surplus is None or cash["reserve_gap"] is None:
        return None
    goals = [g for g in summary.goals if g["target_date"] > facts["today"]]
    if any(g["target"] is None for g in goals):
        return None
    # A gap the sellable assets fill in one step (reserve_swap) takes nothing from the monthly surplus.
    swap = facts["reserve_swap"]
    one_step = swap is not None and swap["one_step"]
    fill_over = SMALL_GAP_MONTHS if small_reserve_gap(facts) else SPENDING_FILL_MONTHS
    committed = [("비상금 채우기", Decimal(0) if one_step else cash["reserve_gap"] / fill_over)]
    used, near_short = Decimal(0), False
    if facts["leases"]:
        lease = min(facts["leases"], key=lambda item: item["due"])
        if lease["amount"] is None or liquid is None:
            return None
        # The household's own cash in the default scenario (lease.plans): the re-let gap plus the buffer, or
        # the whole deposit when the market level is unknown or a planned sale cannot be priced.
        net = lease["need"] if lease["need"] is not None else lease["amount"]
        used = min(liquid, net)
        need = max(Decimal(0), (net - liquid) / lease["months"])
        committed.append(("보증금 반환 준비", need))
        near_short = need > 0 and lease["months"] <= NEAR_COMMITMENT_MONTHS
    planned = []
    home = facts["kpis"]["home_progress"]
    if home is None and any(g["category"] == "home" for g in goals):
        return None
    if home:
        # The home gap on the household baseline (§17.3), not the client alone: the partner's equity and the
        # expected pay are part of the plan, so the monthly need is the realistic one.
        gap = home["gap_baseline"]
        planned.append(("주택 이전 목표", max(Decimal(0), home["monthly_net_self"] + (gap + used) / max(1, home["months"]))))
    for goal in goals:
        # The home goal is above; the emergency fund is the reserve; retirement keeps its current transfers.
        if goal["category"] in ("home", "emergency_fund", "retirement"):
            continue
        label = f"{GOAL_LABELS.get(goal['category'], goal['category'])} 목표({goal['target_date']:%Y.%m})"
        planned.append((label, goal["target"] / max(1, goal["months_left"])))
    committed_total = sum((amount for _, amount in committed), Decimal(0))
    planned_total = sum((amount for _, amount in planned), Decimal(0))
    # One recommendation for the room (report design §51, user decision 2026-11-21: the letter called the same money
    # "tie it up", "free to spend" and "all for the move" at once): a standing transfer first, toward the nearest
    # planned goal that still needs money, and what is left after it to spend.
    room = surplus - committed_total
    transfer = (Decimal(0) if surplus < SURPLUS_PLAN_MIN
                else max(Decimal(0), (room * TRANSFER_SHARE) // TRANSFER_STEP * TRANSFER_STEP))
    target = next((label for label, amount in planned if amount > 0), None)
    return {"surplus": surplus, "committed": committed, "reserve_fill_months": fill_over, "planned": planned, "committed_total": committed_total,
            "transfer": transfer, "free": max(Decimal(0), room - transfer), "transfer_target": target,
            "transfer_name": None if target is None else _transfer_name(target),
            "planned_total": planned_total, "room": surplus - committed_total,
            "room_with_goals": surplus - committed_total - planned_total, "near_commitment_short": near_short,
            "reserve_swap": cash["reserve_gap"] if one_step else None}


def _spending_room(facts: dict[str, Any]) -> Proposal | Undetermined | None:
    """What the client may spend every month without touching the reserve or a contractual payment, the
    smaller figure when the planned goals are kept too, and where a private banker would point it:
    experiences that keep their value rather than goods that lose it (§16.3)."""
    room = facts["spending_room"]
    if room is None:
        return Undetermined("안심 소비 한도", "월 현금흐름·현금·보증금·목표 금액 가운데 원화로 환산하지 못했거나 계획을 "
                                       "계산하지 못한 것이 있습니다.")

    def parts(items: list[tuple[str, Decimal]]) -> str:
        return ", ".join(f"{label} {short_won(amount)}" for label, amount in items if amount)
    basis = (f"남는 돈 {short_won(room['surplus'])}은 수입에서 지출과 본인 계좌로의 이체를 뺀 금액입니다. 여기서 비상금과 약정에 "
             f"매월 필요한 적립 {short_won(room['committed_total'])}"
             + (f", 곧 {parts(room['committed'])}" if parts(room["committed"]) else "") + f"을 빼면 {short_won(room['room'])}입니다."
             + (f" 비상금 부족분 {short_won(room['reserve_swap'])}은 주식 일부를 정리해 한 번에 채우는 방안을 따로 제안했으므로 "
                "매월 적립에서 뺐습니다." if room.get("reserve_swap") else ""))
    with_goals = room["room_with_goals"]
    goals_note = ""
    if room["planned"]:
        goals_note = (f" 계획한 목표({parts(room['planned'])})까지 지금 속도로 지키려면 "
                      + (f"{short_won(with_goals)}이 남습니다." if with_goals >= 0 else
                         f"매월 {short_won(-with_goals)}이 모자라, 그 목표의 시점·금액을 조정하지 않는 한 여유가 없습니다."))
    certainty = (f"계산(기록된 현금흐름) + 가정(비상금은 {room['reserve_fill_months']}개월 안에 채움, 주택은 기준 시나리오, 다른 목표는 "
                 "배정된 자금 없이 전액 새로 모음)")
    figures = {"room": room["room"], "room_with_goals": with_goals, "surplus": room["surplus"],
               "needs": room["committed_total"] + room["planned_total"]}
    reconsider = "월 현금흐름, 목표 금액·시점, 전세 시세가 바뀌면 다시 계산합니다."
    if room["room"] >= 0 and isinstance(_surplus_plan(facts), Proposal):
        # The surplus plan already says where this money goes and what is left to spend: a second card calling the
        # whole of it free to spend said the opposite (user decision 2026-11-21, §51).
        return None
    if room["room"] >= 0:
        tail = ("" if not room["planned"] else
                f" 계획한 목표까지 지키면 약 {short_won(with_goals)}입니다." if with_goals >= 0 else
                " 다만 계획한 목표까지 지금 속도로 지키려면 여유가 없습니다.")
        return Proposal(
            key="spending-room", priority=3, watch=("room",), tolerance=Decimal("0.25"),
            headline=f"비상금·약정 적립 뒤 월 {short_won(room['room'])} 소비 여유",
            title=f"매월 약 {short_won(room['room'])}은 비상금과 약정을 지키고도 쓰실 수 있는 돈입니다.{tail}",
            why=basis + goals_note + " 약정 기준 한도 안의 소비는 비상금과 보증금 반환을 늦추지 않습니다. 돈을 끝까지 쌓아 두는 "
                                     "것은 계획의 목적이 아니며, 제때 삶으로 바꾸는 것도 자산 관리의 일부입니다.",
            effect=(("두 숫자 가운데 작은 쪽은 어떤 계획도 건드리지 않는 돈입니다. " if room["planned"] and with_goals >= 0 else "")
                    + "값이 떨어지는 물건보다 시간이 지나도 남는 경험(건강, 배움, 여행, 전시·공연, 가족과 보내는 시간)에 먼저 "
                      "배정하시길 권합니다. 어떤 경험을 좋아하시는지 알려 주시면 그에 맞춰 제안드리겠습니다."),
            risks=("한도는 기록된 현금흐름과 목표 가정 위의 계산값입니다. 수입이 줄거나 큰 지출이 생기면 줄어들고, 노후 적립을 "
                   "지금보다 늘리기로 하시면 그만큼 줄어듭니다. 한도를 넘겨 쓰면 가장 가까운 약정부터 늦어집니다."),
            timing="이번 달부터 매월", reconsider=reconsider, certainty=certainty, figures=figures)
    return Proposal(
        key="spending-room", priority=1 if room["near_commitment_short"] else 2, watch=("room",), tolerance=Decimal("0.25"),
        headline=f"적립 우선, 소비 여유 {short_won(-room['room'])} 부족",
        title=f"지금은 비상금과 약정에 필요한 적립이 남는 돈보다 약 {short_won(-room['room'])} 많아, 마음 편히 쓸 여유가 없습니다.",
        why=basis + goals_note + (f" {NEAR_COMMITMENT_MONTHS}개월 안에 돌려드려야 할 보증금을 지금 속도로는 마련하지 못하므로 "
                                  "먼저 손봐야 합니다." if room["near_commitment_short"] else
                                  " 남는 돈을 모두 넣어도 모자라므로, 소비를 늘리기 전에 약정 쪽을 먼저 손봐야 합니다."),
        effect=("멈출 수 있는 지출을 찾아 적립으로 돌리거나, 반환 방법(재계약·새 세입자 보증금·매도·대출)을 앞당겨 정하면 "
                "한도가 생깁니다. 어느 쪽이 나은지는 고객님의 판단이 필요합니다."),
        risks="그대로 두면 가장 가까운 약정(보증금 반환)부터 늦어지고, 만기 직전에 불리한 선택을 하게 될 수 있습니다.",
        timing=("이번 달 안에 반환 방법 결정" if room["near_commitment_short"] else "다음 생활·목표 보고 전까지 우선순위 결정"),
        reconsider=reconsider, certainty=certainty, figures=figures)

def _strategy(facts: dict[str, Any]) -> list[Track]:
    tracks = []
    home = facts["kpis"]["home_progress"]
    if home:
        gap = home["gap_baseline"]
        months = _months_between(facts["today"], home["target_date"])
        # The headline is the household baseline (§17.3): the client's and the partner's resources plus the
        # confirmed and expected pay due before the goal. The conservative tiers are written beside it.
        status = "on_track" if gap <= 0 else "attention"
        tracks.append(Track(
            "주택 이전", status,
            f"{home['target_date']:%Y년 %m월} 목표, 가구 통합 기준 필요액의 {percent(home['ratio_baseline'], 0)} 준비 가능",
            f"기준 시나리오(집값 연 2%·투자 수익 연 4%)에서 {home['baseline_label']} 기준입니다." + (
                # What the gap is left after, and so what can still fill it: the letter of 2026-11-21 had the two
                # homes' sale fill a gap that was computed after that sale ("주택 매도 순서로 메우는" stood here).
                f" 부족분 {short_won(gap)}은 {home_gap_counts(home)}을 모두 넣고도 모자라는 금액이라, 집이나 주식을 판 돈으로 다시 메울 "
                "수는 없습니다. 새 집 담보대출을 쓰거나 목표 가격·시점을 조정해 메워야 하며, 저축만으로 메우려면 남은 "
                f"{months}개월 동안 매월 약 {short_won(gap / months)}을 더 모아야 합니다." if gap > 0 and months > 0 else
                f" 필요액을 넘어 약 {short_won(-gap)}이 남습니다." if gap < 0 else "") + _home_tiers(home) + _pay_note(home)))
    for lease in facts["leases"]:
        if lease["amount"] is None:
            continue
        if _planned_sale(lease):
            cash_out = lease["plan"]["sale"]["cash_out"]
            inflow = None if cash_out is None else -cash_out
            tracks.append(Track(
                "전세보증금 반환", "unknown" if inflow is None else "on_track" if lease["need"] == 0 else "attention",
                f"{lease['due']:%Y년 %m월} {short_won(lease['amount'])}, 계획대로 만기에 매도하면 매도 대금으로 반환"
                + ("(매도가·대출을 환산하지 못해 남는 금액 미상)" if inflow is None else
                   f"(약 {short_won(inflow)} 남음)" if inflow >= 0 else f"(약 {short_won(lease['need'])} 부족)"),
                "매도가 만기보다 늦어질 때를 대비해 새 세입자 승계나 퇴거자금대출을 예비로 확인해 두십시오."))
            continue
        accumulated = _accumulated(facts, lease["months"])
        status = "unknown" if accumulated is None else "on_track" if accumulated >= lease["amount"] else "attention"
        tracks.append(Track(
            "전세보증금 반환", status,
            f"{lease['due']:%Y년 %m월} {short_won(lease['amount'])}, 만기 때 예상 가용 자금 {short_won(accumulated)}",
            "주택 이전 목표와 같은 자금을 나눠 써야 하므로, 두 목표를 합친 자금 계획이 필요합니다." if home else ""))
    tracks.append(_retirement_track(facts, home))
    return tracks


def _retirement_track(facts: dict[str, Any], home: dict[str, Any] | None) -> Track:
    """The long-range retirement track from the pension stack by retirement age (report design §30): the four
    pipelines' after-tax readiness at 50, 55 and 60, and what must be held outside the pensions at each. The
    status is the headline tier's (the client's retirement age, or 60); expected pay is shown beside it."""
    accounts = facts["pension_total"]
    stack = facts["pension_stack"]
    tiers = [] if stack is None or stack["age"] is None else [t for t in stack["tiers"] if t["retire_age"] > stack["age"]]
    if not tiers:
        return Track("노후 준비", "unknown",
                     f"연금 계좌 {short_won(accounts)}" if accounts is not None else "연금 계좌 정보 없음",
                     "출생 연도와 은퇴 후 월 생활비 목표가 없어 궤도를 판단할 수 없습니다. 알려 주시면 은퇴 나이별로 계산해 드리겠습니다.")
    head = next((t for t in tiers if t["retire_age"] == stack["retirement_age"]), tiers[-1])
    ratios = ", ".join(f"{t['retire_age']}세 {percent(t['ratio'], 0)}" for t in tiers)
    needs = [(t["retire_age"], t["outside_need"]) for t in tiers]
    need_text =", ".join(f"{a}세 {'최대 ' if n['upper_bound'] else ''}{short_won(n['total'])}" for a, n in needs if n is not None)
    gaps = [t for t in tiers if t["years_without_pension"]]
    names = {p["id"]: pension.row_label(p) for p in stack["pipelines"]}
    unknown = ", ".join(names.get(k, k) for k in stack["unknown"])
    lower = (f" {josa(unknown, '은는')} 수령액을 몰라, 준비율은 그 이상이고 연금 밖에서 "
             "준비할 돈은 최대치입니다." if stack["unknown"] else "")
    shared = "두 분 연금을 합친 " if len(stack.get("owners") or []) > 1 else ""
    # The home goal is the client's plan, drawing on the client's pay (report design §42): in the spouse's letter it
    # takes nothing of the spouse's pay, which then all counts for retirement (Codex review 2026-11-08: the client's
    # allocation was applied to the spouse's pay).
    own_plan = home is None or home.get("owner", "self") == "self"
    home_goal = own_plan and any(g["category"] == "home" and g["target_date"] > facts["today"] for g in facts["summary"].goals)
    share = future_income.retirement_share(facts["pay"], home=home if own_plan else None, home_goal=home_goal,
                                           today=facts["today"])
    birth = facts["tax"]["birth_year"]
    added = None if birth is None else tax.set_aside(share, int(birth) + head["retire_age"])
    need = head["outside_need"]
    # An upper bound above zero cannot say the plan falls short: the unknown pension may cover it (unknown, not zero).
    # Nor can a premium whose property part is unknown say the plan is met: the true premium is larger.
    status = ("unknown" if need is None else ("unknown" if need.get("premium_partial") else "on_track") if need["total"] <= 0
              else "unknown" if need["upper_bound"] else "attention")
    if need is not None and need["upper_bound"]:
        need = None  # The expected-pay share of a ceiling would understate what the pay covers: left out.
    # The headline age spelled out in the client's wording (mail of 2026-11-09), then every age's amount.
    words = pension.need_words(head, stack["target"])
    return Track(
        "노후 준비", status,
        (f"월 {short_won(stack['target'])}(세금·건강보험료를 뺀 금액, 현재 가치) 목표에 {shared}연금(세금·건강보험료를 뺀 금액) 준비율은 "
         f"은퇴 나이별로 {ratios}" if stack.get("health") is not None else
         f"월 {short_won(stack['target'])}(세후, 현재 가치) 목표에 {shared}연금 세후 준비율은 은퇴 나이별로 {ratios}"),
        ((f"{words} " if words else "")
         + (f"연금 밖에서 준비할 돈은 은퇴 나이별로 {need_text}입니다. " if need_text else "")
         + (f"{gaps[0]['retire_age']}세에 은퇴하면 첫 연금까지 {gaps[0]['years_without_pension']}년이 비어 그동안의 생활비가 "
            "모두 연금 밖의 돈입니다. " if gaps else "")
         + "연금 계좌는 납입이 은퇴 때 멈추고 55세부터 받으며, 국민연금은 줄어든 가입 기간만큼 줄여 계산했습니다(퇴직금·부동산 제외)."
         + lower + " " + _retirement_pay_note(share, added, need, tax.set_aside(share, None), head["retire_age"], home_goal)
         + ("" if stack["retirement_age_set"] else "은퇴 나이를 정하시면 그 나이를 기준으로 계산합니다.")))


def _retirement_pay_note(share: list[Any] | None, added: Decimal | None, need: dict[str, Decimal] | None,
                         total: Decimal | None, retire: int, home_goal: bool) -> str:
    """How expected pay enters the retirement plan beside it (never in the status): the pay set aside, grown to
    the retirement age, against what must be held outside the pensions then."""
    if share is None:
        return "예정 소득을 더한 노후 계산은 주택 목표 계산에 미상 금액이 있어 하지 않았습니다. "
    if not share:
        return ""
    used = ("주택 목표에 필요한 만큼을 먼저 쓰고 남는 몫과 주택 목표일 이후에 받는 몫" if home_goal
            else "기준 시나리오의 예정 소득")
    if not total:
        return f"예정 소득은 모두 주택 목표에 필요해, 노후 계산에 더할 몫이 없습니다({used} 기준). "
    if added is None or need is None or not need["total"]:
        return ""
    covered = min(Decimal(1), added / need["total"])
    return (f"{used}(확정·예상분, 세후 추정 약 {short_won(total)})을 노후 자금으로 모아 실질 연 3%로 불리면 {retire}세 은퇴 때 "
            f"약 {short_won(added)}으로, 연금 밖에서 필요한 돈의 {percent(covered, 0)}입니다. 받기 전까지는 확정이 아니어서 상태 "
            "판단에는 넣지 않았습니다. ")


def _home_tiers(home: dict[str, Any]) -> str:
    """The conservative tiers beside the baseline: the client alone, the household's existing assets, and the
    baseline after the partner's home-sale tax in both cases (report design §17.3)."""
    planner, other = home_words(home)
    text = f" 보수적으로 지금 있는 자산만 보면 {planner} 자원 {percent(home['ratio_self'], 0)}"
    if home.get("ratio_household") is not None:
        text += f", {other} 부동산 순자산을 더해 {percent(home['ratio_household'], 0)}"
    text += "입니다."
    after = home.get("after_tax")
    if after and after.get("case") == "exempt":
        text += (f" {other} 주택은 2년 보유·거주가 확인되어 팔 때 양도세를 비과세 기준 약 {short_won(after['tax']['exempt'])}으로 보아 "
                 f"준비 가능액은 약 {short_won(after['available']['exempt'])}이고, 요건을 못 갖추면 약 {short_won(after['tax']['general'])}을 "
                 f"내 약 {short_won(after['available']['general'])}입니다.")
    elif after:
        text += (f" {other} 주택을 팔아 쓰는 경우 양도세는 1세대 1주택 비과세 요건을 갖추면 약 {short_won(after['tax']['exempt'])}, 일반 "
                 f"과세면 약 {short_won(after['tax']['general'])}이어서, 준비 가능액은 각각 약 {short_won(after['available']['exempt'])}과 "
                 f"{short_won(after['available']['general'])}입니다(혼인신고 시점과 2년 거주 여부에 따름).")
    return text


def home_words(home: dict[str, Any]) -> tuple[str, str]:
    """(the plan's owner, the other member) as the reader calls them (report design §42): the home goal is the
    client's plan with the spouse's home in it, so the client's letter says "본인 … 배우자" and the spouse's letter,
    where the plan is marked as the other member's (`owner`), says "배우자분 … 고객님"."""
    return ("본인", "배우자") if home.get("owner", "self") == "self" else ("배우자분", "고객님")


def home_gap_counts(home: dict[str, Any]) -> str:
    """What the home plan's headline figure already counts, in the reader's words, so its gap reads as what is
    missing after all of it (report design §54): the homes' net equity, liquid assets grown, saving at today's
    pace and, on the baseline with pay, the pay due before the goal (the tiers of report_data._home_baseline)."""
    planner, _ = home_words(home)
    household = home.get("available_household") is not None
    whose = "두 분이 가진 집" if household else f"{planner} 집"
    pay = ", 예정된 성과급·주식 보상" if household and home.get("available_household_with_pay") is not None else ""
    return f"{whose}의 순자산(시세에서 대출과 보증금을 뺀 금액)과 금융자산, 지금 속도의 저축{pay}"


def _pay_note(home: dict[str, Any]) -> str:
    """What expected pay (confirmed and expected, after estimated tax) is in the home plan."""
    if not home.get("pay_at_target") and not home.get("pay_after_target"):
        return ""
    note = ""
    if home.get("pay_at_target"):
        note = (f" 기준에 넣은 목표일 전 성과급·주식 보상(확정·예상분, 세후 추정)은 그때 가치로 약 {short_won(home['pay_at_target'])}이며, "
                "받기 전까지는 확정이 아닙니다.")
    if home.get("pay_after_target"):
        note += f" 목표일 이후에 받을 예정분 약 {short_won(home['pay_after_target'])}은 주택 계산에 넣지 않았습니다."
    return note


def _assumptions() -> list[str]:
    return [f"이자소득세 {percent(INTEREST_TAX, 1)}",
            f"비상금 부족분은 며칠 안에 팔 수 있는 자산이 부족분의 {SWAP_MULTIPLE}배 이상이면 자산 간 이동으로 한 번에 채운다고 봄",
            "주식을 정리한 돈은 비상금 부족분, 날짜가 정해진 목표 자금(안전 자산), 넓은 지수펀드 순으로 배정한다고 봄",
            f"주택 목표 머리 숫자는 가구 통합(본인 + 배우자 부동산 순자산 + 목표일 전 확정·예상 소득의 세후 가치) 기준, 보수 기준을 병기",
            f"보험료 기준 월 소득의 {percent(INSURANCE_SHARE_LIMIT, 0)}, 월 {short_won(SAVINGS_PREMIUM_MIN)} 이상 보험료는 저축성 가능으로 보고 "
            f"비과세 만기 {SAVINGS_INSURANCE_YEARS}년과 주택 이전 시점을 비교",
            f"연금계좌 세액공제 한도 연 {short_won(PENSION_CREDIT_LIMIT)}(연금저축 {short_won(PENSION_SAVINGS_LIMIT)}), "
            f"공제율 {percent(PENSION_CREDIT_RATE, 1)}(소득세 12%+지방소득세, 총급여 5,500만 원 초과 가정)",
            "예금 금리는 CD 91일물 유통수익률로 근사(실제 정기예금 금리와 다를 수 있음)",
            f"대환 판정: 은행 주담대 신규취급 평균 금리(한국은행) 대비 {percent(REFINANCE_MARGIN, 1)}p 안이면 유지, "
            f"중도상환수수료는 잔액의 {percent(PREPAYMENT_FEE_RATE, 1)} 가정(약정서 확인 필요)"]
