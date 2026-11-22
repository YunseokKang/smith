"""Deterministic report data: KPIs, net-worth change decomposition, timeline and sector facts.

Every number a report shows is computed here from one ledger snapshot (see docs/report-design.md
§4-§6). The narrative layer may explain these numbers but never produces new ones.
"""
import logging
import sqlite3
from dataclasses import replace
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, localcontext
from typing import Any

from smith import (cases, checklist, dividends, editions, evidence, fundamentals, future_income, holding_tax, holdings,
                   home_news, insiders, law_watch, lease, ledger, move_plan, nhis, official_price, pension, perspective,
                   picks, principles, product_review, proposals, realestate, stress, tax)
from smith.config import DEFAULT_TIMEZONE, local_time
from smith.fmt import percent, short_won
from smith.payload import LedgerView, base_amount, load_view, unrealized_gain
from smith.records import INFLOW_CATEGORIES, TRANSFER_CATEGORIES, Kind, RecordInput, Status
from smith.summary import BASE_CURRENCY, DECIMAL_PRECISION, build_summary, recurring_active

logger = logging.getLogger(__name__)

CATEGORY_LABELS = {
    "cash": "현금", "deposit": "예금", "installment_savings": "적금·청약", "stock": "주식", "fund": "펀드",
    "bond": "채권", "real_estate": "부동산", "lease_deposit": "임차보증금", "insurance_surrender_value": "보험 해약환급금",
    "crypto": "가상자산", "unclassified": "구성 미상 증권", "other": "기타",
}
LIQUIDITY_LABELS = {"immediate": "즉시", "days": "수일 내", "months": "수개월", "restricted": "인출 제한"}
PAY_LABELS = {"bonus": "성과급", "stock_compensation": "주식 보상"}
CERTAINTY_LABELS = {"confirmed": "확정", "expected": "예상", "possible": "불확실"}
HERMES_LABEL = "Hermes 운용"
# Real changes only: a correction of a past input restates the start and is shown apart (design §6).
COMPONENT_LABELS = {
    "market": "시장 손익(시세 변동)", "fx": "환율 효과", "trades": "매매·입출금·신규(추정)",
    "cash_savings": "현금·예금 증감", "revaluation": "재평가(부동산 등)", "debt": "부채 상환",
}
_CASH_LIKE = ("cash", "deposit", "installment_savings")
_SECURITIES = ("stock", "fund", "bond", "crypto", "unclassified")
_PENSION_ACCOUNTS = ("pension_savings", "irp", "dc")
# The hero's composition bar (report design §18.1): what the balance sheet is made of, by owner.
COMPOSITION_LABELS = {"real_estate": "부동산", "securities": "주식·펀드", "cash": "현금·예금", "pension": "연금·보험",
                      "other": "기타"}
# Outflows read as fixed or discretionary when the record does not say (`commitment`), for the spending split.
_FIXED_CATEGORIES = ("loan_payment", "insurance_premium", "housing_cost", "tax")
_MONTHS = {"monthly": 1, "quarterly": 3, "annual": 12}
EMERGENCY_MONTHS = 6       # Assumption: emergency reserve of six months of outflow ([household] emergency_months).
# Rate moves applied to the variable-rate loans, cuts included (expert review 2026-10-22: scenarios ran one way).
RATE_SHOCKS = (Decimal("-0.01"), Decimal("-0.005"), Decimal("0.005"), Decimal("0.01"), Decimal("0.02"))
FX_SERIES = "731Y001/0000001"  # ECOS won per dollar (BOK reference rate): the year's move for the FX sensitivity.
_FX_ASSUMPTION = ("환율 민감도: 지금 보유한 달러 금액(원장 환율로 환산)에 환율 변화를 곱한 값. 1년 변화는 한국은행 기준 환율의 "
                  "관측일 기준이며 환율 전망이 아님")
SECURED_LOAN_CATEGORIES = ("mortgage",)  # Loans that count in a property's loan-to-value ratio.
TIMELINE_YEARS = 5


def build_report(conn: sqlite3.Connection, *, as_of: datetime, known_at: datetime,
                 baseline: datetime | None, kind: str, tz: str = DEFAULT_TIMEZONE,
                 household: dict[str, Any] | None = None, schedule: dict[str, Any] | None = None,
                 audience: str = "self") -> dict[str, Any]:
    """Assemble report data. `baseline` is the previous report's time; None marks a first report.

    `as_of` is converted to the household timezone first, because calendar dates come from it.
    The whole build reads one ledger snapshot: an import landing mid-build cannot give the KPIs one
    ledger state and the change analysis or proposals another. `schedule` is the `[reports]` table
    (weekdays and editions), so a daily edition can say where the other areas are; None means the default plan.
    `audience` "partner" builds the spouse's letter: the household seen from the spouse (smith.perspective).
    """
    with ledger.snapshot(conn), localcontext() as context:
        context.prec = DECIMAL_PRECISION  # The same precision policy as the summary (no rounded products).
        return _build_report(conn, as_of=local_time(as_of, tz), known_at=known_at,
                             baseline=None if baseline is None else local_time(baseline, tz), kind=kind,
                             household=perspective.household_for(household, audience), schedule=schedule,
                             audience=audience, client_household=household)


def _series_last(conn: sqlite3.Connection, kind: str, as_of: datetime, audience: str = "self") -> datetime | None:
    """When the last letter on this report's theme was sent to this reader before this one (household-local), or None.
    Not the comparison baseline: the first letter of a theme is compared with the last letter of another theme, which
    says nothing about whether this theme's reference tables were delivered this month (report design §49; Codex
    review 2026-11-19). Each reader has their own history: the client's letters are the report runs, the spouse's are
    the runs of the spouse's letter (a letter sent to the spouse alone, or one that failed, is that reader's alone)."""
    series = editions.same_series(kind)
    if audience == "self":
        sent = [datetime.fromisoformat(r["as_of"]) for r in ledger.report_runs(conn, limit=1000)
                if r["status"] == "sent" and r["kind"] in series and r["as_of"]]
    else:
        keys = tuple(f"{perspective.PARTNER_PRODUCT}:{name}:" for name in series)
        sent = [r["created_at"] for r in ledger.daily_runs(conn, limit=1000, product=perspective.PARTNER_PRODUCT)
                if r["status"] == "sent" and r["run_key"].startswith(keys)]
    sent = [at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc) for at in sent]
    earlier = [at for at in sent if at < as_of]
    return max(earlier).astimezone(as_of.tzinfo) if earlier else None


def _build_report(conn: sqlite3.Connection, *, as_of: datetime, known_at: datetime,
                  baseline: datetime | None, kind: str, household: dict[str, Any] | None,
                  schedule: dict[str, Any] | None, audience: str = "self",
                  client_household: dict[str, Any] | None = None, nested: bool = False) -> dict[str, Any]:
    base = load_view(conn, as_of=as_of, known_at=known_at)
    view = perspective.as_seen_by(base, audience)
    change = None if baseline is None else decompose(conn, baseline, as_of, known_at)
    pay = _household_pay(view, household)
    expected = future_income.review(view, pay)
    # The stocks the client's pay arrives in are the employer's: holding them doubles the concentration
    # already carried by the salary (report design §17.4), so they always get an opinion.
    employer = frozenset(s["symbol"] for s in expected["same_stock"] if s["symbol"])
    review = holdings.review(view, employer)
    # The reader's own securities (report design §42): their proposals (concentration, the goal-stocks glide) and
    # their "나의 투자" section; the household review above stays for the narrative and the household section.
    own = holdings.review(view, employer, owner="self")
    kpis, sectors = _kpis(view, change, pay, household), _sectors(view, household)
    # The home move is the client's goal on the client's resources plus the partner's property (§17.3): seen from
    # the spouse it is still that plan, owned by the other member, never re-planned on the spouse's money (§42).
    kpis["home_progress"] = _client_home(base, kpis["home_progress"], audience, client_household)
    # Official transactions matched to each property (local data; only derived figures leave this PC).
    deals = ledger.load_deals(conn, since=as_of.date() - timedelta(days=400))
    market = realestate.analyze(deals, today=as_of.date())
    for prop in sectors["real_estate"]["properties"]:
        prop["market"] = market.get(prop["record_id"])
    # Move-target complexes (report design §18.3) share the official-deal store under "target:<key>" refs.
    targets_market = {ref: found for ref, found in market.items() if ref.startswith(realestate.TARGET_PREFIX)}
    holding = _holding_tax(conn, sectors["real_estate"]["properties"], household, market, as_of=as_of,
                           known_at=known_at, audience=audience)
    # How each lease deposit due is actually returned (report design §17.2): the plans feed the proposals,
    # the stress test (reverse-jeonse gap, not the whole deposit) and the property day's section.
    lease_plans = lease.plans(view, sectors["real_estate"]["properties"], household, today=as_of.date(),
                              property_drop=stress.PROPERTY_DROP)
    plan = tax.facts(view, as_of.date(), household)
    # The pension stack by retirement age (report design §30) follows the credit split the tax proposal makes, and
    # the long-range retirement track reads the same stack, so the report states one retirement picture. Each
    # member's split is their own (§42), so the household figures are the same in either member's letter.
    plans = {owner: tax.pension_plan(tax.facts(view, as_of.date(), household, owner=owner))
             for owner in pension.owners(view) if owner != "self"}
    # The target is what is left after every tax and the health-insurance premium (user decision 2026-11-21, report
    # design §50): the premium of the retired household as regional subscribers, on the homes it holds today at their
    # property-tax base. A home without an official price leaves the property part unknown (a lower bound).
    property_base = _premium_base(conn, sectors["real_estate"]["properties"], household, as_of.year)
    pension_stack = pension.stack(view, household, as_of.date(), plan=tax.pension_plan(plan), plans=plans,
                                  premium=lambda public: nhis.regional_premium(public, property_base))
    # Each owner's yearly dividends from the dividend evidence as known at the report (FR-45).
    yearly_dividends = dividends.yearly(view, dividends.load(conn, known_at), as_of.date())
    # Each letter reads its own proposal history (the spouse's is scoped, smith.perspective).
    active = perspective.proposals_for(ledger.active_proposals(conn), audience)
    # The rate proposals (prepay, variable rate, refinance) weigh the reader's own loans, like the concentration
    # weighs their own holdings (§42): the spouse's credit loan is the spouse's to repay, never the client's proposal.
    own_debt = _debt_sector(view, owner="self")
    advice = proposals.build(view, kpis, {**sectors, "debt": own_debt}, active=active, household=household, pay=pay,
                             dividends=yearly_dividends,
                             review=own, lease_plans=lease_plans, pension_stack=pension_stack)
    # The status follows the day's own theme (report design §45, user decision 2026-11-19: every subject read
    # "대응 필요"). Only a deadline within days is named on every letter, whatever today's theme.
    near = as_of.date() + timedelta(days=proposals.ELSEWHERE_DUE_DAYS)
    advice["household_urgent"] = [p.key for p in advice["proposals"]
                                  if proposals.urgency(p, as_of.date()) == "due" and p.due <= near]
    # A daily edition carries only its own proposal rules and their pending judgements; each rule belongs
    # to one themed day (the overview carries all of them).
    advice["proposals"] = [p for p in advice["proposals"] if editions.carries(kind, p.key)]
    advice["undetermined"] = [u for u in advice["undetermined"] if editions.carries(kind, u.key)]
    advice["assumptions"] = advice["assumptions"] + future_income.assumptions(pay)
    if sectors["macro"]["fx"] is not None:
        advice["assumptions"].append(_FX_ASSUMPTION)
    # Hand-imported listed lots valued at a newer Toss quote of the stock (ledger.reprice, report design §37).
    repriced = [r for r in view.records if r.fields.get("statement_price")]
    if repriced:
        oldest = min(r.effective_at for r in repriced)
        advice["assumptions"].append(f"직접 입력한 계좌의 상장 주식 {len(repriced)}건은 그 종목의 최신 토스 시세로 평가"
                                     f"(수량은 마지막 입력 기준, 가장 오래된 입력 {oldest:%Y-%m-%d})")
    # The products the review team chose for a proposal that moves money (report design §26), sized here. They were
    # reviewed for the client's proposals: the spouse's letter carries none (§42).
    reviews = picks.load(conn, known_at) if audience == "self" else {}
    advice["proposals"] = picks.attach(advice["proposals"], reviews, view.rates)
    # Live, but no usable review yet: the card says so. A card that moves nothing into products (a trim whose money
    # all goes to the reserve and a dated goal carries no `per_quarter`, §54) promises no table.
    advice["pending_products"] = picks.pending({p.key for p in advice["proposals"] if "per_quarter" in p.figures}, reviews)
    # What was bought, sold or vested since last week's report on the theme (report design §32), for the reports
    # that show the holdings in full; the price moves are in `change`.
    edition = editions.of(kind)
    shows_holdings = kind == "monday" if edition is None else "holdings" in edition.sections
    moved = holding_changes(conn, baseline, as_of, known_at) if baseline is not None and shows_holdings else None
    # The rows read the ledger itself, so their owner is the stored one: the reader's are the audience's (§42).
    own_moved = None if moved is None else [row for row in moved if row["owner"] == audience]
    data = {"kind": kind, "audience": audience, "as_of": as_of, "baseline": baseline, "kpis": kpis, "schedule": schedule,
            "series_last": _series_last(conn, kind, as_of, audience),
            "change": change, "timeline": _timeline(view, pay), "sectors": sectors, "holdings": review,
            "own_holdings": own, "own_debt": own_debt,
            "holding_quantity_changes": None if moved is None else quantity_changes(moved),
            "holding_price_moves": None if moved is None else price_moves(moved, baseline),
            "own_holding_quantity_changes": None if own_moved is None else quantity_changes(own_moved),
            "own_holding_price_moves": None if own_moved is None else price_moves(own_moved, baseline),
            # The indices over the same week, for the panel's market comparison (report design §38): the closes before
            # each report's day, as a 06:00 report holds the previous session's prices.
            "index_moves": None if moved is None else evidence.index_moves(
                ledger.load_evidence(conn, known_at=known_at), since=baseline.date() - timedelta(days=1),
                as_of=as_of.date() - timedelta(days=1)),
            # The holdings' latest official quarters as known at the report (fundamentals.py).
            "fundamentals": fundamentals.load(conn, known_at),
            "insiders": insiders.load(conn, known_at),
            "future_income": expected, "advice": advice, "lease_plans": lease_plans,
            # One bad year with several shocks at once (report design §16.2), household-wide like the badge.
            "stress": stress.test(view, kpis, sectors, lease_plans),
            # This year's pension credit room and overseas gains, for the tax day's headline numbers.
            "tax_plan": {**tax.pension_plan(plan), "us_gains": plan["us_gains"], "us_unknown": plan["us_unknown"],
                         "us_positions": plan["us_positions"], "pension_unconverted": plan["pension_unconverted"],
                         "us_realized": plan["us_realized"], "us_sales": len(plan["us_sales"]),
                         "us_realized_unknown": plan["us_realized_unknown"]},
            "holding_tax": holding,
            # The weekly tax-law watch (FR-54): when the laws were read and the amendments not reflected yet.
            "law_watch": law_watch.summary(law_watch.store_for(conn)),
            "requests": checklist.requests(view, household, pension_stack=pension_stack),
            "household_profile": _profile(household, as_of),
            # The balance sheet by kind and owner (hero bar), the four pension pipelines against the monthly
            # target (tax day), the move-target spread (property day) and the month's fixed/discretionary split.
            "composition": _composition(view),
            "pension_stack": pension_stack,
            # What each insurer's annuity is worth on its own illustration (report design §19, FR-24).
            "annuity_reviews": product_review.annuity_reviews(view, household, as_of.date()),
            "move_plan": _official_holding(_household_move(base, view, sectors["real_estate"]["properties"], household,
                                                           client_household, pay, audience=audience, today=as_of.date(),
                                                           lease_plans=lease_plans, market=targets_market),
                                           official_price.store_for(conn), year=as_of.year),
            # The reader's own homes (report design §42): a per-person property day's "나의 부동산" and its hero.
            "own_real_estate": _own_estate(view, sectors["real_estate"]),
            "own_net_worth": _own_net_worth(view),
            "spending_split": _spending_split(view),
            # The reader's own month (report design §42): a per-person life day's "나의 한 달" and its hero.
            "own_month": _spending_split(view, owner="self"),
            "product_reviews": reviews,
            "research_regions": sorted({t["region"] for t in ((household or {}).get("targets") or {}).values()
                                        if t.get("region")}),
            "completeness": {"complete": view.summary.complete, "areas": view.summary.incomplete_areas,
                             "unconverted": view.summary.unconverted},
            "warnings": view.summary.warnings, "freshness": view.summary.freshness, "sync": view.summary.sync,
            "view": view}
    data["policy"] = principles.policy(data)  # Investment policy checks (report design §13), from the data above.
    data["figures"] = _edition_figures(data)
    # What moved in the cards left to the month's first letter, since the last letter of this theme (§51). The
    # earlier letter's figures come from the same build at its time; that build does not look further back.
    data["reference_changes"] = None if nested else _reference_changes(
        conn, data, household=household, schedule=schedule, audience=audience, client_household=client_household)
    # What is new about the homes since the last letter of this theme (FR-64): the property day's first card.
    data["home_news"] = None if nested else _home_news(
        conn, data, deals, market, household=household, client_household=client_household, known_at=known_at)
    return data


def _home_news(conn: sqlite3.Connection, data: dict[str, Any], deals: list[dict[str, Any]],
               market: dict[str, dict[str, Any]], *, household: dict[str, Any] | None,
               client_household: dict[str, Any] | None, known_at: datetime) -> dict[str, Any]:
    """The deals newly filed or cancelled for the homes and the move-target complexes, and the official prices that
    moved, since the last letter of this report's theme was sent (report design §52). `since` is that letter's time,
    None for a theme's first letter, which looks back `home_news.FALLBACK_DAYS`. The window ends at what this build
    knows, so a rebuilt letter says what it said. When an official price replaced an earlier one, `holding_tax` is
    the year's total on the prices at the window's start and at its end under the same rules (None when either is
    unknown)."""
    as_of, since = data["as_of"], data["series_last"]
    after = since or as_of - timedelta(days=home_news.FALLBACK_DAYS)
    homes = data["sectors"]["real_estate"]["properties"]
    targets = (client_household or household or {}).get("targets") or {}
    places = [(prop["record_id"], prop["label"], False) for prop in homes]
    places += [(realestate.target_ref(key), spec.get("label") or key, True) for key, spec in targets.items()]
    labels = {ref: label for ref, label, _ in places}
    store = official_price.store_for(conn)
    moved = {ref: change for ref, change in official_price.changes(store, after=after, until=known_at).items()
             if ref in labels}
    taxes = None
    owned = {prop["record_id"] for prop in homes}
    replaced = {ref: change for ref, change in moved.items()
                if ref in owned and change["earlier_price"] is not None and change["year"] == as_of.year}
    if replaced:
        # The same year's rules on the prices at the two ends of the window: the difference is what the price change
        # alone does, whatever the store holds by the time a letter is rebuilt.
        def total(field: str) -> Decimal | None:
            prices = {**store["prices"], **{ref: {"year": as_of.year, "price": str(change[field]), "units": change["units"]}
                                            for ref, change in replaced.items()}}
            return _holding_tax(conn, homes, household, market, as_of=as_of, known_at=known_at,
                                audience=data["audience"], store={**store, "prices": prices})["total"]
        before, now = total("earlier_price"), total("price")
        taxes = None if before is None or now is None else {"before": before, "after": now}
    # A complex whose baseline was taken inside the window cannot tell what was filed before it: the card says from
    # when it can (the first letters after FR-64, a newly configured complex), or that it cannot yet (never read).
    tracked = ledger.deal_tracking(conn)
    late = [at for ref, at in tracked.items() if ref in labels and after < at <= known_at]
    return {"since": since, "days": None if since else home_news.FALLBACK_DAYS,
            "tracked_from": max(late).astimezone(as_of.tzinfo).date() if late else None,
            "untracked": [label for ref, label, _ in places if ref not in tracked or tracked[ref] > known_at],
            "places": home_news.build(ledger.deal_news(conn, after=after, until=known_at), deals, places,
                                      today=as_of.date()),
            "official": [{"label": labels[ref], **change} for ref, change in moved.items()],
            "holding_tax": taxes, "stale": data["sectors"]["real_estate"]["deals_stale"]}


def _life_digest(data: dict[str, Any]) -> dict[str, str | None]:
    """The figures of the life day's reference cards as the letter prints them (report design §51), by the name the
    letter gives each; None where one is unknown. Two letters with the same digest print the same cards."""
    cash = data["sectors"]["cash"]
    covered = (None if cash.get("reserve_target") in (None, 0) or cash.get("immediate") is None
               else cash["immediate"] / cash["reserve_target"])
    room = (data.get("advice") or {}).get("spending_room")
    home = data["kpis"]["home_progress"]
    found = {"비상금 확보율": None if covered is None else percent(covered, 0),
             "매월 남는 돈": None if room is None else short_won(room["surplus"]),
             "쓰셔도 되는 돈": None if room is None or room["room"] < 0 else short_won(room["free"]),
             "주택 준비율": None if home is None else percent(home["ratio_baseline"], 0),
             "확인할 자료": f"{len(data.get('requests') or [])}건"}
    for track in (data.get("advice") or {}).get("strategy") or []:
        found[f"{track.name} 궤도"] = TRACK_WORDS.get(track.status, track.status)
    return found


TRACK_WORDS = {"on_track": "궤도 위", "attention": "보완 필요", "unknown": "판단 불가"}
# The editions whose reference cards have a digest: only these say what moved since their last letter.
_DIGESTS = {"life": _life_digest}


def _reference_changes(conn: sqlite3.Connection, data: dict[str, Any], *, household: dict[str, Any] | None,
                       schedule: dict[str, Any] | None, audience: str,
                       client_household: dict[str, Any] | None) -> list[str] | None:
    """What moved in an edition's reference cards since the last letter of its theme, as "이름 전 → 후" items in the
    letter's own wording; an empty list when nothing did. None when the edition has no digest, when this is the
    theme's first letter of the month (the cards are printed in full then) or when no earlier letter exists: the
    letter then makes no claim. The earlier figures are the same build at that letter's time, with the ledger as it
    was known when that letter was made. A figure known on one side only is said as "계산 불가"."""
    digest = _DIGESTS.get(data["kind"])
    last, now = data["series_last"], data["as_of"]
    if digest is None or last is None or (last.year, last.month) != (now.year, now.month):
        return None
    known = last
    if audience == "self":
        # The letter was made a little after its slot: what it knew is the ledger at its creation time.
        made = [datetime.fromisoformat(r["created_at"]) for r in ledger.report_runs(conn, limit=1000)
                if r["status"] == "sent" and r["as_of"] and r["created_at"]
                and datetime.fromisoformat(r["as_of"]).astimezone(timezone.utc) == last.astimezone(timezone.utc)]
        known = max(made, default=last)
        known = known if known.tzinfo is not None else known.replace(tzinfo=timezone.utc)
    earlier = _build_report(conn, as_of=last, known_at=known, baseline=None, kind=data["kind"], household=household,
                            schedule=schedule, audience=audience, client_household=client_household, nested=True)
    before, after = digest(earlier), digest(data)
    # A figure that could be computed then and cannot now (or the reverse) moved too: it is never left out as
    # "nothing changed" (Codex review 2026-11-21; unknown is not the same as unchanged).
    unknown = "계산 불가"
    return [f"{name} {before.get(name) or unknown} → {after.get(name) or unknown}"
            for name in dict.fromkeys([*before, *after]) if before.get(name) != after.get(name)]


def _property_figures(props: list[dict[str, Any]]) -> dict[str, Any]:
    """The property sums of the headline tiles for some homes (all of them, or the reader's own)."""
    # The official-trade estimate of the whole property line is known only when every property has enough
    # recent trades; otherwise the gap to the ledger value cannot be stated (missing is not zero).
    estimates = [(p["market"] or {}).get("estimate") if p.get("market") else None for p in props]
    enough = all(p.get("market") and p["market"]["estimate_basis"] >= realestate.MIN_BASIS for p in props)
    # Every home traded at least once lately but one too rarely for a median: the sum is still stated, as 참고,
    # with the thin homes named (user review 2026-10-18 asked for the ledger value against the trade basis).
    thin = [p["label"] for p in props if p.get("market") and p["market"]["estimate"] is not None
            and p["market"]["estimate_basis"] < realestate.MIN_BASIS]
    return {
        "property_value": _total(p["value"] for p in props) if props else None,
        "property_debt": _total(p["debt"] for p in props) if props else None,
        "property_trades_6m": sum(p["market"]["estimate_basis"] for p in props if p.get("market")),
        "property_estimate": _total(estimates) if props and enough else None,
        "property_estimate_reference": _total(estimates) if props and not enough and thin else None,
        "property_estimate_thin": thin,
        "property_valuation": sorted({VALUATION_LABELS.get(p["valuation_method"], p["valuation_method"]) for p in props}),
    }


def _edition_figures(data: dict[str, Any]) -> dict[str, Any]:
    """The few sums the daily editions' headline tiles show beyond the sector data (report design §14). A
    sum with an unknown part is unknown; the listed-holdings figures share one scope (not Hermes-managed)."""
    props = data["sectors"]["real_estate"]["properties"]
    # The reader's own homes' figures, for a per-person property day's hero and "나의 부동산" (report design §42).
    own_props = data["own_real_estate"]["properties"]
    listed = [p for p in data["holdings"]["positions"] if not p["hermes"]]
    gains = [p["unrealized_gain"] for p in listed]
    known = [g for g in gains if g is not None]
    # The reader's own listed holdings, for a per-person markets day's hero (report design §42).
    own = [p for p in data["own_holdings"]["positions"] if not p["hermes"]]
    own_gains = [p["unrealized_gain"] for p in own]
    own_known = [g for g in own_gains if g is not None]
    summary = data["view"].summary
    net = data["kpis"]["monthly_net"]
    return {
        **_property_figures(props), **{f"own_{k}": v for k, v in _property_figures(own_props).items()},
        "listed_count": len(listed), "listed_value": _total(p["value"] for p in listed) if listed else None,
        # Like the holdings section: a partial sum over the holdings whose cost is known, with the counts.
        "listed_gain": sum(known, Decimal(0)) if known else None,
        "listed_gain_counted": len(known), "listed_gain_missing": len(gains) - len(known),
        "own_listed_count": len(own), "own_listed_value": _total(p["value"] for p in own) if own else None,
        "own_listed_gain": sum(own_known, Decimal(0)) if own_known else None,
        "own_listed_gain_counted": len(own_known), "own_listed_gain_missing": len(own_gains) - len(own_known),
        # What is left after spending and the transfers to the client's own savings and investment accounts.
        "monthly_left": None if net is None or "cash_flow" in summary.incomplete_areas else net - summary.monthly_transfers,
    }


def decompose(conn: sqlite3.Connection, t0: datetime, t1: datetime, known_at: datetime) -> dict[str, Any]:
    """Split the real net-worth change between t0 and t1 into causes whose sum equals it.

    Corrections recorded after t0 restate the starting point. They are not a real change (design §6),
    so `total` runs from the restated start and the restatement is reported apart as `correction`.
    Positions with quantity and price split into market, trade and FX parts. If the parts do not add up
    (a defect, never rounding), `balanced` is False and the report shows the total without the parts:
    one wrong breakdown must not stop the report from going out.
    """
    with ledger.snapshot(conn):
        original = _active(conn, t0, t0)
        restated = _active(conn, t0, known_at)
        current = _active(conn, t1, known_at)
        rates0 = _rates(conn, t0, t0)
        rates0_restated = _rates(conn, t0, known_at)
        rates1 = _rates(conn, t1, known_at)
    parts = {key: Decimal(0) for key in COMPONENT_LABELS}
    unconverted: set[str] = set()
    # Enough precision that quantity x price x rate is exact, so the sum check only fails when the
    # decomposition itself is wrong, never because of rounding.
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        start = _net_worth(original, rates0, unconverted)
        restated_start = _net_worth(restated, rates0_restated, unconverted)
        for record_id in sorted(set(restated) | set(current)):
            before, after = restated.get(record_id), current.get(record_id)
            for key, amount in _record_change(before, after, rates0_restated, rates1, unconverted).items():
                parts[key] += amount
        end = _net_worth(current, rates1, unconverted)
        total = end - restated_start
        balanced = bool(unconverted) or abs(sum(parts.values()) - total) <= Decimal("0.5")
    if not balanced:
        logger.warning("Net-worth change components do not add up; the breakdown is withheld from the report")
    # Two headline figures (report design §18.2): what the markets did to what the household already held
    # (prices, FX, revaluations) and what moved in or out (trades and deposits, cash saved, debt repaid, records
    # added). Summing them into one total hid a market loss behind new ledger entries (user review 2026-10-18).
    groups = None if not balanced else {"market_and_valuation": parts["market"] + parts["fx"] + parts["revaluation"],
                                        "net_inflow": parts["trades"] + parts["cash_savings"] + parts["debt"]}
    return {"start": start, "restated_start": restated_start, "end": end, "total": total,
            "correction": restated_start - start, "parts": parts, "balanced": balanced, "groups": groups,
            "from": t0.date(), "to": t1.date(),
            "complete": not unconverted, "unconverted_currencies": sorted(unconverted)}


def holding_changes(conn: sqlite3.Connection, t0: datetime, t1: datetime, known_at: datetime) -> list[dict[str, Any]]:
    """Per listed holding (a record with a symbol), its base-currency value at t0 and the market, FX and trade
    parts of its change to t1: the split of `decompose`, one row per holding, for the event note that asks which
    holdings moved (report design §29). A holding whose currency has no rate reads `unconverted` with zero parts
    (unknown, left out of the caller's sums); one bought after t0 has no `start`, one closed by t1 no `end`."""
    with ledger.snapshot(conn):
        before, after = _active(conn, t0, known_at), _active(conn, t1, known_at)
        rates0, rates1 = _rates(conn, t0, known_at), _rates(conn, t1, known_at)
    rows = []
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        for record_id in sorted(set(before) | set(after)):
            earlier, later = before.get(record_id), after.get(record_id)
            record = later or earlier
            if record.kind is not Kind.ASSET or not record.fields.get("symbol"):
                continue
            unconverted: set[str] = set()
            parts = _record_change(earlier, later, rates0, rates1, unconverted)
            currency = record.fields["currency"]
            start = (None if earlier is None or currency not in rates0
                     else Decimal(earlier.fields["value"]) * rates0[currency])
            end = None if later is None or currency not in rates1 else Decimal(later.fields["value"]) * rates1[currency]
            rows.append({"record_id": record_id, "owner": record.owner_id,
                         "name": record.fields.get("instrument_name") or record.fields["symbol"],
                         "symbol": record.fields["symbol"], "market": record.fields.get("market"),
                         "currency": currency, "hermes": record.fields.get("managed_by") == "hermes", "start": start, "end": end,
                         "quantity_start": _quantity(earlier), "quantity_end": _quantity(later),
                         "price_start": _price(earlier), "price_end": _price(later),
                         "priced_at_start": _priced_at(earlier), "priced_at_end": _priced_at(later),
                         "rate_start": rates0.get(currency), "rate_end": rates1.get(currency),
                         "market_change": parts.get("market", Decimal(0)), "fx": parts.get("fx", Decimal(0)),
                         "trades": parts.get("trades", Decimal(0)), "unconverted": bool(unconverted)})
    return rows


QUANTITY_CHANGES = {"new": "새로 보유", "closed": "전량 정리", "more": "늘어남", "less": "줄어듦"}


def quantity_changes(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The listed positions whose quantity changed, from `holding_changes` rows (report design §32): lots of one
    instrument (market, symbol, currency, Hermes or not) add up as in `holdings.review`, so a move between two
    of the client's accounts is not a change.

    `changes[].amount` is the net quantity change at today's price and rate (a position sold out: at its price
    and rate at the comparison time), None when that price or rate is unknown. It is not the decomposition's
    trade part, which sums per account and can disagree in sign when one account closes as another grows
    (review 2026-10-27). `uncompared` names the client's positions held at both times whose quantity is unknown
    at either: whether they changed is unknown, so an empty `changes` alone does not mean nothing changed."""
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row["market"], row["symbol"], row["currency"], row["hermes"]), []).append(row)
    changes, uncompared = [], []
    for (market, symbol, _, hermes), lots in groups.items():
        traded = _group_trade(lots)
        if traded is None:
            if not hermes:
                uncompared.append(lots[0]["name"])
            continue
        before, after, amount = traded
        if before == after:
            continue
        change = "new" if before == 0 else "closed" if after == 0 else "more" if after > before else "less"
        changes.append({"name": lots[0]["name"], "symbol": symbol, "market": market, "hermes": hermes,
                        "quantity_start": before, "quantity_end": after, "change": change, "amount": amount})
    changes.sort(key=lambda c: (c["amount"] is None, -abs(c["amount"] or 0), c["symbol"]))
    return {"changes": changes, "uncompared": sorted(uncompared)}


def _group_trade(lots: list[dict[str, Any]]) -> tuple[Decimal | None, Decimal | None, Decimal | None] | None:
    """One instrument's quantities at both times and its net quantity change at today's price and rate (sold out: at
    the comparison price and rate), the amount None when that price or rate is unknown. None when a quantity is unknown
    and the position was held at both times: whether it changed is unknown."""
    before, after = _total(l["quantity_start"] for l in lots), _total(l["quantity_end"] for l in lots)
    if (before is None or after is None) and 0 not in (before, after):
        return None
    if before == after:
        return before, after, Decimal(0)
    side = "start" if after == 0 else "end"
    # The newest valuation's price, as in holdings.review: a manual lot can carry an older price (review 2026-10-27).
    priced = [l for l in lots if l[f"price_{side}"] is not None]
    price = max(priced, key=lambda l: l[f"priced_at_{side}"])[f"price_{side}"] if priced else None
    rate = lots[0][f"rate_{side}"]
    return before, after, None if None in (before, after, price, rate) else (after - before) * price * rate


RESTATED_AFTER = timedelta(days=7)  # A comparison price older than this before the report spans more than the week.


def price_moves(rows: list[dict[str, Any]], since: datetime) -> dict[str, Any]:
    """What prices and the won/dollar rate did to the client's listed positions since the comparison report
    (report design §36), from `holding_changes` rows grouped as in `quantity_changes`; Hermes lots are left out.

    `moves[].effect` is the instrument's change in value less its trade amount from `quantity_changes`, so the two
    figures always add up to the change in value: a move between two own accounts, a lot set to zero shares, or a lot
    valued without a unit price all fall out right (Codex review 2026-11-03). A position whose trade amount or
    quantity is unknown, or whose currency has no rate, cannot be split and is named in `unknown` (not zero).

    A lot held at both times whose price was last recorded at or before `since` (a manual statement) shows no price
    move and is listed in `stale` with its price date. `ratio` leaves such lots out of numerator and denominator
    alike, so they neither shrink a stock's move nor add their FX to it; it is None for a new position, or when a
    stale lot's quantity changed (its share of the trade cannot be told apart). `total`, `start`, `repriced` and
    `repriced_effect` sum the split positions only."""
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for row in rows:
        if not row["hermes"]:
            groups.setdefault((row["market"], row["symbol"], row["currency"]), []).append(row)
    moves, unknown, stale, early_priced = [], [], [], []
    for (market, symbol, _), lots in groups.items():
        traded = None if any(l["unconverted"] for l in lots) else _group_trade(lots)
        if traded is None or traded[2] is None:
            unknown.append(lots[0]["name"])
            continue
        start = sum((l["start"] for l in lots if l["start"] is not None), Decimal(0))
        effect = sum((l["end"] for l in lots if l["end"] is not None), Decimal(0)) - start - traded[2]
        old = [l for l in lots if None not in (l["start"], l["end"]) and l["quantity_end"] != 0
               and l["priced_at_end"] is not None and l["priced_at_end"] <= since]
        stale += [{"name": l["name"], "quantity": l["quantity_end"], "priced_at": l["priced_at_end"]} for l in old]
        # A lot whose comparison price was already old (a statement first repriced since) carries the move from that
        # price's date, not the week's: kept in the amount, left out of the ratio and named (Codex review 2026-11-03).
        early = [l for l in lots if None not in (l["start"], l["end"]) and l["quantity_end"] != 0 and l not in old
                 and l["priced_at_start"] is not None and l["priced_at_start"] < since - RESTATED_AFTER]
        early_priced += [{"name": l["name"], "quantity": l["quantity_end"], "priced_at": l["priced_at_start"]} for l in early]
        apart = old + early
        repriced = start - sum((l["start"] for l in apart), Decimal(0))
        repriced_effect = effect - sum((l["end"] - l["start"] for l in apart), Decimal(0))
        split = repriced and all(l["quantity_start"] == l["quantity_end"] for l in apart)
        moves.append({"name": lots[0]["name"], "symbol": symbol, "market": market, "effect": effect, "start": start,
                      "new": all(l["start"] is None for l in lots),
                      "ratio": repriced_effect / repriced if split else None,
                      "repriced": repriced if split else Decimal(0), "repriced_effect": repriced_effect if split else Decimal(0)})
    moves.sort(key=lambda m: (-abs(m["effect"]), m["symbol"]))
    stale.sort(key=lambda s: (s["priced_at"], str(s["name"])))
    return {"total": sum((m["effect"] for m in moves), Decimal(0)),
            "start": sum((m["start"] for m in moves), Decimal(0)),
            "repriced": sum((m["repriced"] for m in moves), Decimal(0)),
            "repriced_effect": sum((m["repriced_effect"] for m in moves), Decimal(0)),
            "moves": moves, "unknown": sorted(unknown), "stale": stale,
            "early_priced": sorted(early_priced, key=lambda s: (s["priced_at"], str(s["name"])))}


def _priced_at(record: RecordInput | None) -> datetime | None:
    """When a lot's price was observed: the market quote it was revalued at (`ledger.reprice`), else its revision."""
    if record is None:
        return None
    quoted = record.fields.get("priced_at")
    return datetime.fromisoformat(quoted) if quoted else record.effective_at


def _price(record: RecordInput | None) -> Decimal | None:
    price = None if record is None else record.fields.get("unit_price")
    return None if price in (None, "") else Decimal(price)


def _quantity(record: RecordInput | None) -> Decimal | None:
    """A lot's quantity: zero when it is not held, unknown when held without a quantity."""
    if record is None:
        return Decimal(0)
    quantity = record.fields.get("quantity")
    return None if quantity in (None, "") else Decimal(quantity)


def _active(conn: sqlite3.Connection, as_of: datetime, known_at: datetime) -> dict[str, RecordInput]:
    return {s.record.record_id: s.record for s in ledger.valued_states(conn, as_of=as_of, known_at=known_at)
            if s.record.status is Status.ACTIVE and s.record.kind in (Kind.ASSET, Kind.LIABILITY)}


def _rates(conn: sqlite3.Connection, as_of: datetime, known_at: datetime) -> dict[str, Decimal]:
    summary = build_summary(conn, as_of=as_of, known_at=known_at)
    return {BASE_CURRENCY: Decimal(1), **{f["subject"]: f["value"] for f in summary.fx}}


def _signed_native(record: RecordInput) -> Decimal:
    if record.kind is Kind.ASSET:
        return Decimal(record.fields["value"])
    return -Decimal(record.fields["outstanding_principal"])


def _net_worth(records: dict[str, RecordInput], rates: dict[str, Decimal], unconverted: set[str]) -> Decimal:
    total = Decimal(0)
    for record in records.values():
        currency = record.fields["currency"]
        if currency not in rates:
            unconverted.add(currency)
            continue
        total += _signed_native(record) * rates[currency]
    return total


def _record_change(before: RecordInput | None, after: RecordInput | None, rates0: dict[str, Decimal],
                   rates1: dict[str, Decimal], unconverted: set[str]) -> dict[str, Decimal]:
    record = after or before
    currency = record.fields["currency"]
    # A new record needs only today's rate and a closed one only the old rate.
    needed = [rates for rates, present in ((rates0, before), (rates1, after)) if present is not None]
    if any(currency not in rates for rates in needed):
        unconverted.add(currency)
        return {}
    # Kind first: a new or paid-off loan is a debt change, not a trade.
    opened_or_closed = "debt" if record.kind is Kind.LIABILITY else "trades"
    if before is None:
        return {opened_or_closed: _signed_native(after) * rates1[currency]}
    if after is None:
        return {opened_or_closed: -_signed_native(before) * rates0[currency]}
    fx0, fx1 = rates0[currency], rates1[currency]
    f0, f1 = before.fields, after.fields
    if record.kind is Kind.ASSET and all(f.get(k) for f in (f0, f1) for k in ("quantity", "unit_price")):
        q0, p0 = Decimal(f0["quantity"]), Decimal(f0["unit_price"])
        q1, p1 = Decimal(f1["quantity"]), Decimal(f1["unit_price"])
        # Value = q*p*fx. Market at old quantity and rate, trades at new price, FX on the new value.
        # Residual between quoted value and q*p (fees, rounding) is booked as market movement.
        v0, v1 = Decimal(f0["value"]), Decimal(f1["value"])
        market = q0 * (p1 - p0) * fx0 + ((v1 - q1 * p1) - (v0 - q0 * p0)) * fx0
        return {"market": market, "trades": (q1 - q0) * p1 * fx0, "fx": v1 * (fx1 - fx0)}
    n0, n1 = _signed_native(before), _signed_native(after)
    if record.kind is Kind.LIABILITY:
        key = "debt"
    else:
        key = "cash_savings" if record.fields["category"] in _CASH_LIKE else "revaluation"
    return {key: (n1 - n0) * fx0, "fx": n1 * (fx1 - fx0)}


GROUP_LABELS = {"market_and_valuation": "시장·평가 변동", "net_inflow": "입출금·원장 등록"}
VALUATION_LABELS = {"manual": "원장 수동 입력가", "statement": "기관 명세서 값", "market": "시세×수량",
                    "appraisal": "외부 평가(KB 시세 등)", "api": "API 조회값"}


def _composition(view: LedgerView) -> dict[str, Any]:
    """Assets by kind (property, securities, cash, pensions and insurance, other) and by owner, for the hero's
    composition bar. An asset without an FX rate is left out and the result says so (`complete`)."""
    groups: dict[str, dict[str, Any]] = {key: {"key": key, "label": label, "value": Decimal(0), "by_owner": {}}
                                         for key, label in COMPOSITION_LABELS.items()}
    complete = True
    for record in view.records:
        if record.kind is not Kind.ASSET:
            continue
        value = base_amount(view, record)
        if value is None:
            complete = False
            continue
        f = record.fields
        if f.get("account_type") in _PENSION_ACCOUNTS or f["category"] == "insurance_surrender_value":
            key = "pension"
        elif f["category"] == "real_estate":
            key = "real_estate"
        elif f["category"] in _SECURITIES:
            key = "securities"
        elif f["category"] in _CASH_LIKE:
            key = "cash"
        else:
            key = "other"
        group = groups[key]
        group["value"] += value
        group["by_owner"][record.owner_id] = group["by_owner"].get(record.owner_id, Decimal(0)) + value
    found = sorted((g for g in groups.values() if g["value"]), key=lambda g: -g["value"])
    total = sum((g["value"] for g in found), Decimal(0))
    for group in found:
        group["share"] = group["value"] / total if total else None
    return {"groups": found, "total": total, "complete": complete}


def _spending_split(view: LedgerView, owner: str | None = None) -> dict[str, Any] | None:
    """The month as fixed costs, discretionary spending, transfers to the client's own accounts and what is
    left (report design §18.6). A flow says which it is (`commitment`); otherwise loan payments, premiums,
    housing costs and taxes are fixed and the rest discretionary. None when a flow could not be converted.
    `owner` limits it to one member's own flows (a per-person life letter's "나의 한 달", report design §42), the
    income and transfers then summed on the ledger summary's own rules."""
    summary = view.summary
    if "cash_flow" in summary.incomplete_areas:
        return None
    today = view.as_of.date()
    fixed = discretionary = inflow = transfers = Decimal(0)
    for record in view.records:
        f = record.fields
        if record.kind is not Kind.CASHFLOW or (owner is not None and record.owner_id != owner) \
                or f["frequency"] not in _MONTHS or not recurring_active(f, today):
            continue
        amount = base_amount(view, record)
        if amount is None:
            return None
        monthly = amount / _MONTHS[f["frequency"]]
        if f["category"] in TRANSFER_CATEGORIES:
            transfers += monthly
            continue
        if f["category"] in INFLOW_CATEGORIES:
            inflow += monthly
            continue
        if f["direction"] != "outflow":
            continue
        commitment = f.get("commitment") or ("fixed" if f["category"] in _FIXED_CATEGORIES else "discretionary")
        if commitment == "fixed":
            fixed += monthly
        else:
            discretionary += monthly
    if owner is None:
        inflow, transfers = summary.monthly_inflow, summary.monthly_transfers
    return {"inflow": inflow, "fixed": fixed, "discretionary": discretionary, "transfers": transfers,
            "left": inflow - fixed - discretionary - transfers,
            "fixed_share": fixed / inflow if inflow else None,
            "discretionary_share": discretionary / inflow if inflow else None}


def holding_tax_now(conn: sqlite3.Connection, household: dict[str, Any] | None, *, as_of: datetime,
                    known_at: datetime) -> dict[str, Any] | None:
    """The year's holding tax (FR-53) the way the reports compute it, for a caller without a report: the daily mail's
    tax dates (user decision 2026-11-15). `as_of` is in the household's timezone. None when the ledger holds no home."""
    view = load_view(conn, as_of=as_of, known_at=known_at)
    properties = _real_estate_sector(view)["properties"]
    if not properties:
        return None
    market = realestate.analyze(ledger.load_deals(conn, since=as_of.date() - timedelta(days=400)), today=as_of.date())
    for prop in properties:
        prop["market"] = market.get(prop["record_id"])
    return _holding_tax(conn, properties, household, market, as_of=as_of, known_at=known_at, audience="self")


def _official_holding(plan: dict[str, Any] | None, store: dict[str, Any], *, year: int) -> dict[str, Any] | None:
    """Each move target's yearly holding tax on the year's official price of its same-area units when one was read
    (FR-53), else on the market price at the realization rate; the basis is named either way."""
    if plan is None:
        return None
    for target in plan["targets"]:
        price, units = official_price.price_of(store, realestate.target_ref(target["key"]), year)
        if price is not None:
            target["holding"] = {**holding_tax.target(price, estimated=False),
                                 "basis": f"{year}년 공시가격 기준(같은 면적 {units}세대 중간값)"}
        elif target.get("holding"):
            target["holding"] = {**target["holding"],
                                 "basis": f"공시가격은 시세의 {round(holding_tax.REALIZATION_RATE * 100)}%로 추정"}
    return plan


def _premium_base(conn: sqlite3.Connection, properties: list[dict[str, Any]], household: dict[str, Any] | None,
                  year: int) -> Decimal | None:
    """The property-tax base of the homes the household holds today, every home added, for the health-insurance
    premium of the retired household (report design §50); None when a home has no official price or estimate. Today's
    homes, never the holding tax's: that one keeps a home sold after the assessment day for the year's bill, which
    the premium of a later decade must not carry (Codex review 2026-11-21)."""
    homes = holding_tax.homes(properties, household, official_price.store_for(conn), year=year)
    rows = holding_tax.household(homes, household, year=year, projected=True)["homes"]
    bases = [None if row["property"] is None else row["property"]["base"] for row in rows]
    return None if None in bases else sum(bases, Decimal(0))


def _holding_tax(conn: sqlite3.Connection, properties: list[dict[str, Any]], household: dict[str, Any] | None,
                 market: dict[str, dict[str, Any]], *, as_of: datetime, known_at: datetime, audience: str,
                 store: dict[str, Any] | None = None) -> dict[str, Any]:
    """The year's holding tax (FR-53), per owner as the law taxes it (each letter reads its own owner as "self").
    `store` replaces the official prices kept beside the ledger (the home news asks what earlier prices would owe).

    It falls on the homes held on the assessment day (1 June): from that day on they are read from the ledger as of
    then, so a home sold in July still owes the year's tax and one bought after it does not (Codex review
    2026-11-15); before it, today's homes, and the result says it is a projection."""
    day = holding_tax.assessment_day(as_of.year)
    held = properties
    if as_of.date() >= day:
        on_day = perspective.as_seen_by(load_view(conn, as_of=datetime.combine(day, time.min, tzinfo=as_of.tzinfo),
                                                  known_at=known_at), audience)
        held = [{**prop, "market": market.get(prop["record_id"])} for prop in _real_estate_sector(on_day)["properties"]]
        # The ledger often begins after a home was bought (records entered later, as these were in October 2026):
        # a home bought before this year was held on 1 June whatever the ledger's first date. One whose purchase
        # is unknown or this year is counted as held and says so, so the figure is never too low.
        seen = {prop["record_id"] for prop in held}
        bought = (household or {}).get("properties") or {}
        for prop in properties:
            if prop["record_id"] in seen:
                continue
            year = (bought.get(prop["record_id"]) or {}).get("acquired_year")
            held.append(prop if isinstance(year, int) and year < as_of.year else {**prop, "held_assumed": True})
    homes = holding_tax.homes(held, household, official_price.store_for(conn) if store is None else store,
                              year=as_of.year)
    return holding_tax.household(homes, household, year=as_of.year, projected=as_of.date() < day)


def _household_move(base: LedgerView, view: LedgerView, properties: list[dict[str, Any]],
                    household: dict[str, Any] | None, client_household: dict[str, Any] | None,
                    pay: list[future_income.Inflow], *, audience: str, today: date, lease_plans: list[dict[str, Any]],
                    market: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The move-up plan, the household's in either letter (report design §17.3, §42): seen from the spouse it is
    still computed on the client's ledger, settings and expected pay (the one-home exemption of the client's own
    residence reads the client as "self", and the pay closing the gap is the client's), so both letters state the
    same plan. The homes keep the reader's labels and owners; `pay_owner` says whose pay it is in the reader's
    terms ("partner" in the spouse's letter)."""
    if audience == "self":
        found = move_plan.plan(view, properties, household, pay, today=today, horizon=_move_horizon(view, lease_plans),
                               market=market)
        return None if found is None else {**found, "pay_owner": "self"}
    salary = (client_household or {}).get("annual_gross_salary")
    client_pay = future_income.inflows(base, salary=None if salary is None else Decimal(salary))
    found = move_plan.plan(base, properties, client_household, client_pay, today=today,
                           horizon=_move_horizon(base, lease_plans), market=market)
    if found is None:
        return None
    swap = {audience: "self", "self": audience}
    homes = [{**h, "owner": swap.get(h["owner"], h["owner"])} for h in found["homes"]]
    return {**found, "homes": homes, "pay_owner": audience}


def _own_net_worth(view: LedgerView) -> Decimal | None:
    """The reader's own net worth (the overview's "나의 자산 한눈에", report design §42.9), None when one of the reader's
    assets or liabilities cannot be converted: a partial sum is never stated as the figure (Codex review 2026-11-08)."""
    mine = [r for r in view.records if r.owner_id == "self" and r.kind in (Kind.ASSET, Kind.LIABILITY)]
    if any(base_amount(view, r) is None for r in mine):
        return None
    return view.summary.net_worth_by_owner.get("self", Decimal(0))


def _own_estate(view: LedgerView, estate: dict[str, Any]) -> dict[str, Any]:
    """The reader's own homes (report design §42), with their market figures, and their share of the reader's own
    assets (unknown when an asset of theirs cannot be converted)."""
    own = [p for p in estate["properties"] if p["owner"] == "self"]
    assets = [base_amount(view, r) for r in view.records if r.kind is Kind.ASSET and r.owner_id == "self"]
    total = None if any(a is None for a in assets) else sum(assets, Decimal(0))
    value = _total(p["value"] for p in own)
    share = value / total if total and value is not None else None
    return {**estate, "properties": own, "share_of_assets": share}


def _move_horizon(view: LedgerView, lease_plans: list[dict[str, Any]]) -> date:
    """When the move is planned: the nearest home goal, else the nearest lease deposit due, else two years."""
    today = view.as_of.date()
    goals = [g["target_date"] for g in view.summary.goals if g["category"] == "home" and g["target_date"] > today]
    if goals:
        return min(goals)
    if lease_plans:
        return lease_plans[0]["due"]
    return date(today.year + 2, today.month, min(today.day, 28))


def _profile(household: dict[str, Any] | None, as_of: datetime) -> dict[str, Any] | None:
    """The part of the local household profile the narrative may see: age, not birth date."""
    if not household:
        return None
    birth, partner = household.get("birth_year"), household.get("partner_birth_year")
    return {"age": None if birth is None else as_of.year - int(birth),
            "spouse_age": None if partner is None else as_of.year - int(partner),
            "marriage_registered": household.get("marriage_registered"), "cohabiting": household.get("cohabiting"),
            "retirement_monthly_spend": None if household.get("retirement_monthly_spend") is None
            else str(household["retirement_monthly_spend"]),
            "risk_preference": household.get("risk_preference")}


def _liquidity(view: LedgerView) -> dict[str, Decimal | None]:
    """Asset totals by liquidity; a bucket holding an amount without an FX rate is unknown, not partial.

    Hermes-managed assets are left out: Smith never proposes selling or changing them, so they are not
    money the client can draw on for a reserve, a deposit return or a home (see `_hermes_total`)."""
    totals: dict[str, Decimal | None] = {key: Decimal(0) for key in LIQUIDITY_LABELS}
    for record in view.records:
        if record.kind is not Kind.ASSET or is_hermes(record):
            continue
        key, amount = record.fields["liquidity"], base_amount(view, record)
        current = totals.get(key, Decimal(0))
        totals[key] = None if current is None or amount is None else current + amount
    return totals


# What a rung of the liquidity ladder is made of, in the client's words (user review 2026-10-24: the amounts
# alone did not say which assets could be turned into cash). Keyed by (category, account_type); stocks split by market.
_CASH_ACCOUNT_LABELS = {"bank": "은행 통장·예금", "brokerage": "증권 계좌 현금", "isa": "ISA 계좌 현금",
                        "pension_savings": "연금저축 현금", "irp": "IRP", "dc": "퇴직연금(DC)"}
_FUND_ACCOUNT_LABELS = {"pension_savings": "연금저축 펀드", "irp": "IRP", "dc": "퇴직연금(DC)", "isa": "ISA 펀드"}


def _source_label(record: RecordInput) -> tuple[str, str]:
    """(kind of asset, counting unit) for the liquidity breakdown."""
    category, account = record.fields["category"], record.fields.get("account_type")
    if category in ("cash", "deposit"):
        return _CASH_ACCOUNT_LABELS.get(account or "", CATEGORY_LABELS[category]), "개"
    if category == "stock":
        market = record.fields.get("market")
        return ("국내 주식" if market == "KR" else "해외 주식" if market not in (None, "other") else "주식"), "종목"
    if category == "fund":
        return _FUND_ACCOUNT_LABELS.get(account or "", "펀드"), "개"
    if category == "real_estate":
        return _asset_label(record), "채"
    return CATEGORY_LABELS.get(category, "기타"), "개"


def _liquidity_sources(view: LedgerView) -> dict[str, list[dict[str, Any]]]:
    """Per liquidity rung, the kinds of asset in it with their count and total, largest first. Hermes-managed
    assets are left out as in `_liquidity`; an amount without an FX rate makes its kind's total unknown."""
    groups: dict[str, dict[str, dict[str, Any]]] = {key: {} for key in LIQUIDITY_LABELS}
    for record in view.records:
        if record.kind is not Kind.ASSET or is_hermes(record):
            continue
        label, unit = _source_label(record)
        entry = groups.setdefault(record.fields["liquidity"], {}).setdefault(
            label, {"label": label, "unit": unit, "count": 0, "amount": Decimal(0)})
        amount = base_amount(view, record)
        entry["count"] += 1
        entry["amount"] = None if entry["amount"] is None or amount is None else entry["amount"] + amount
    return {key: sorted(kinds.values(), key=lambda e: (e["amount"] is None, -(e["amount"] or 0)))
            for key, kinds in groups.items()}


def _flows(view: LedgerView) -> tuple[Decimal | None, Decimal | None]:
    """(monthly net, monthly outflow), both unknown when a cash flow could not be converted."""
    summary = view.summary
    if "cash_flow" in summary.incomplete_areas:
        return None, None
    return summary.monthly_net, summary.monthly_outflow


def _kpis(view: LedgerView, change: dict[str, Any] | None, pay: list[future_income.Inflow],
          household: dict[str, Any] | None = None) -> dict[str, Any]:
    summary = view.summary
    immediate = _liquidity(view)["immediate"]
    monthly_net, outflow = _flows(view)
    months = immediate / outflow if immediate is not None and outflow else None
    home = _home_progress(view, pay, household)
    return {"net_worth": summary.net_worth, "net_worth_change": None if change is None else change["total"],
            "monthly_net": monthly_net, "immediate": immediate, "immediate_months": months,
            "home_progress": home}


def _household_pay(view: LedgerView, household: dict[str, Any] | None) -> list[future_income.Inflow]:
    """Every member's expected pay, each taxed on that member's own stated salary (report design §42). The pay
    model applies the salary to "self" only, so the other member's pay is computed from that member's side
    (`partner_annual_gross_salary`) and handed back under their owner id (Codex review 2026-11-08: it took the assumed
    rate, and the two letters stated different after-tax pay for the same grant)."""
    def salary(key: str) -> Decimal | None:
        value = (household or {}).get(key)
        return None if value is None else Decimal(value)
    own = [i for i in future_income.inflows(view, salary=salary("annual_gross_salary")) if i.owner_id != "partner"]
    other = perspective.as_seen_by(view, "partner")
    theirs = [replace(i, owner_id="partner") for i in future_income.inflows(other, salary=salary("partner_annual_gross_salary"))
              if i.owner_id == "self"]
    return sorted(own + theirs, key=lambda i: (i.paid_on, i.record_id))


def _client_home(base: LedgerView, home: dict[str, Any] | None, audience: str,
                 household: dict[str, Any] | None) -> dict[str, Any] | None:
    """The home plan as the client's (report design §42): the reader's own when the reader is the client, else the
    plan built from the unswapped ledger and the client's [household], marked as the other member's (`owner`)."""
    if audience == "self":
        return None if home is None else {**home, "owner": "self"}
    salary = (household or {}).get("annual_gross_salary")
    client = _home_progress(base, future_income.inflows(base, salary=None if salary is None else Decimal(salary)), household)
    return None if client is None else {**client, "owner": audience}


def _home_progress(view: LedgerView, pay: list[future_income.Inflow],
                   household: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The nearest home goal in the base scenario, on three bases (report design §17.3):

    - conservative: what exists today, the client's own resources plus the partner's property equity
      (`available_household`); the client-only figure (`available_self`) stays beside it;
    - baseline: the conservative figure plus the confirmed and expected pay due before the goal, after the
      estimated final tax (`available_household_with_pay`); this is the headline (user decision 2026-10-17);
    - tax variants: the baseline less the estimated capital-gains tax on the partner's home when it is sold
      for the move, with and without the one-home exemption (`after_tax`), when its acquisition is known.

    The stock glide plan (`from_liquid`) uses the conservative household basis: a dated need is never planned
    on pay that is not yet certain, but the partner's equity is the household's money.
    """
    goals = [g for g in view.summary.goals if g["category"] == "home" and g["target"] is not None
             and g["target_date"] > view.as_of.date()]
    if not goals:
        return None
    goal = min(goals, key=lambda g: g["target_date"])
    facts = cases.home_facts(view, target_price=goal["target"], target_date=goal["target_date"], pay=pay)
    base = facts["scenarios"][0]
    if base["available_self"] is None:
        return None
    required, available = Decimal(base["required_with_costs"]), Decimal(base["available_self"])
    partner_equity = _dec(facts["partner_property_equity"])
    with_partner = None if partner_equity is None else available + partner_equity
    # What liquid money (grown at the scenario's return) and savings must cover once the home equity is
    # used: the holdings glide plan (§12.4) asks how much of that rests on stocks.
    grown = Decimal(facts["liquid_assets_self"]) * (1 + Decimal(base["assumptions"]["investment_return"])) ** (
        Decimal(facts["months"]) / 12)
    from_liquid = max(Decimal(0), required - (with_partner if with_partner is not None else available) + grown
                      + Decimal(facts["projected_savings_from_monthly_net"]))
    with_pay = _dec(base["available_self_with_expected_pay"])
    household_with_pay = _dec(base["available_household_with_expected_pay"])
    baseline, label = _home_baseline(available, with_partner, household_with_pay)
    after_tax = _partner_home_tax(view, household, baseline, view.as_of.date())
    return {"target_date": goal["target_date"], "required": required, "available_self": available,
            "available_with_partner": with_partner, "ratio_self": available / required,
            "available_household": with_partner, "partner_equity": partner_equity,
            "ratio_household": None if with_partner is None else with_partner / required,
            "available_household_with_pay": household_with_pay,
            "ratio_household_with_pay": None if household_with_pay is None else household_with_pay / required,
            "baseline": baseline, "baseline_label": label, "ratio_baseline": baseline / required,
            "gap_baseline": required - baseline, "after_tax": after_tax,
            "from_liquid": from_liquid, "scenarios": facts["scenarios"],
            # The plan's own monthly saving and horizon: the spending room (§16.3) must not spend them twice.
            "monthly_net_self": _dec(facts["monthly_net_cash_flow_self"]), "months": facts["months"],
            "pay_at_target": _dec(base["expected_pay_at_target"]), "pay_after_target": _dec(base["expected_pay_after_target"]),
            "available_with_pay": with_pay, "ratio_with_pay": None if with_pay is None else with_pay / required}


def _home_baseline(available_self: Decimal, household: Decimal | None, household_with_pay: Decimal | None) -> tuple[Decimal, str]:
    """The headline figure and what it counts: the household basis with expected pay when known, else the
    household basis, else the client alone (an unknown part never silently drops to zero)."""
    if household_with_pay is not None:
        return household_with_pay, "가구 통합 + 예정 소득(확정·예상, 세후)"
    if household is not None:
        return household, "가구 통합(지금 있는 자산)"
    return available_self, "본인 자원(배우자 자산 미상)"


def _partner_home_tax(view: LedgerView, household: dict[str, Any] | None, baseline: Decimal,
                      today: date) -> dict[str, Any] | None:
    """The baseline less the estimated capital-gains tax when the partner's home is sold for the move:
    the one-home exemption case (two years of residence) and the general case, and which one leads (`case`:
    the exemption when the residence is recorded, client e-mail 2026-10-21). None without the partner's home
    or its acquisition data in the local profile."""
    config = (household or {}).get("properties") or {}
    homes = [r for r in view.records if r.kind is Kind.ASSET and r.fields["category"] == "real_estate"
             and r.owner_id != "self"]
    if not homes:
        return None
    totals = {"exempt": Decimal(0), "general": Decimal(0)}
    cases = set()
    for record in homes:
        spec = config.get(record.record_id) or {}
        value = base_amount(view, record)
        taxes = lease._capital_gains(value, spec, record.owner_id, record.fields.get("occupancy"), today) if value is not None else None
        if taxes is None:
            return None
        for key in lease.TAX_CASES:
            totals[key] += taxes[key]["total"]
        cases.add(taxes["headline"])
    return {"tax": totals, "available": {key: baseline - total for key, total in totals.items()},
            "case": "exempt" if cases == {"exempt"} else "general"}


def _timeline(view: LedgerView, pay: list[future_income.Inflow]) -> list[dict[str, Any]]:
    """Dated cash needs, goals and expected pay (net, kind "inflow") within the next few years, oldest first."""
    today = view.as_of.date()
    horizon = date(today.year + TIMELINE_YEARS, today.month, min(today.day, 28))
    # Overdue pay is not a coming date: the expected-pay section lists it for the client to confirm.
    items = _pay_rows(pay, horizon)
    for record in view.records:
        f = record.fields
        if record.kind is Kind.LIABILITY and f.get("maturity"):
            due = date.fromisoformat(f["maturity"])
            amount = base_amount(view, record)
            # A credit line with nothing drawn has a maturity but no money to find (review 2026-10-18: the
            # nearest "big money date" read 마이너스통장 0원). An unknown amount stays: it is not zero.
            if today < due <= horizon and amount != 0:
                items.append({"date": due, "label": _liability_label(record), "amount": amount,
                              "kind": "cash_need", "category": f["category"]})
    for goal in view.summary.goals:
        if today < goal["target_date"] <= horizon:
            # A home goal's amount is today's price; the plan needs the price then plus purchase costs, shown
            # beside it as 필요 자금 (the letter of 2026-11-02 read 30.0억 here and 32.1억 there, user review).
            label = f"목표: {_goal_label(goal['category'])}" + ("(지금 집값)" if goal["category"] == "home" else "")
            items.append({"date": goal["target_date"], "label": label,
                          "amount": goal["target"], "kind": "goal"})
    return sorted(items, key=lambda item: item["date"])


def option_text(i: future_income.Inflow) -> str:
    """A stock option in words: its shares, exercise price, the close it is valued at (with its day) and expiry."""
    unit = "NT$" if i.currency == "TWD" else f"{i.currency} "
    text = f"스톡옵션 {i.quantity:,f}주(행사가 {unit}{i.exercise_price:,f}"
    text += ", 시세 없음: 입력 추정액" if i.price is None else f", {i.priced_on:%m/%d} 종가 {unit}{i.price:,f} 기준"
    return text + ("" if i.expires_on is None else f", {i.expires_on:%Y.%m.%d} 만료") + ")"


def option_status(i: future_income.Inflow) -> str:
    """Whether a stock option can be exercised now, from when it can, or whether its expiry needs confirming."""
    return "지금 행사 가능" if i.exercisable else "행사·만료 확인 필요" if i.overdue else f"{i.paid_on:%Y.%m} 행사 시작"


def _pay_rows(pay: list[future_income.Inflow], horizon: date) -> list[dict[str, Any]]:
    """Expected pay as timeline rows. The tranches of one payment (same day, category, certainty and owner,
    entered as separate records because each part becomes usable on its own date, data contract) are one row
    with the later usable dates: three rows of one day read as a duplicate (user review 2026-10-18). A sum
    with an unknown part is unknown."""
    rows: dict[tuple[date, str], dict[str, Any]] = {}
    for i in pay:
        if i.overdue or i.paid_on > horizon:
            continue
        label = (f"{'스톡옵션' if i.option else PAY_LABELS.get(i.category, '예정 수입')}({CERTAINTY_LABELS[i.certainty]})"
                 + ("" if i.owner_id == "self" else "·배우자"))
        if i.option:
            # The overview has no pay table (Codex review 2026-11-11): its timeline row says what the option is.
            label += f" · {option_status(i)} · {option_text(i).removeprefix('스톡옵션 ')}"
        row = rows.setdefault((i.paid_on, label), {"date": i.paid_on, "label": label, "amount": Decimal(0), "gross": Decimal(0),
                                                   "kind": "inflow", "category": i.category, "count": 0, "usable": []})
        row["count"] += 1
        row["amount"] = None if row["amount"] is None or i.net is None else row["amount"] + i.net
        row["gross"] = None if row["gross"] is None or i.gross is None else row["gross"] + i.gross
        if i.usable_from != i.paid_on:
            row["usable"].append(i.usable_from)
    return list(rows.values())


def _sectors(view: LedgerView, household: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"cash": _cash_sector(view, household), "debt": _debt_sector(view), "securities": _securities_sector(view),
            "real_estate": _real_estate_sector(view), "pension_insurance": _pension_insurance_sector(view),
            "macro": {"evidence": view.evidence, "exposures": view.exposures, "announcements": view.announcements,
                      "fx": _fx_sensitivity(view), "policy": _policy_outlook(view)}}


def _policy_outlook(view: LedgerView) -> dict[str, Any]:
    """Where the policy rates stand and the next Bank of Korea rate meeting (report design §28, learnt from a bank's
    same-day market note): each policy series' steps over the past year come from the stored series, the meeting on
    or after the report day from the published calendar. `next_meeting` is None, and logged, once the calendar
    table is behind the report day: the reports then say nothing about the next meeting rather than guess."""
    today = view.as_of.date()
    rows = {r["spec"].series_id: r for r in view.evidence if r["spec"].policy}
    meeting = evidence.next_policy_meeting(today)
    if meeting is None:
        logger.warning("No Bank of Korea rate meeting on or after %s in evidence.BOK_RATE_MEETINGS: extend the table", today)
    return {"bok": rows.get(evidence.BOK_BASE_RATE), "fed": rows.get(evidence.FED_TARGET_UPPER),
            "next_meeting": meeting, "meeting_today": meeting == today}


def _cash_sector(view: LedgerView, household: dict[str, Any] | None = None) -> dict[str, Any]:
    """The liquidity ladder, what each rung is made of, and the reserve. The reserve is `[household]
    emergency_months` of spending when set (client 2026-10-24: a gap in pay is not a near-term risk, so six
    months read as advice of little use), otherwise the six-month assumption. `emergency_months_basis` says
    whose number it is: "client" only with `emergency_months_confirmed`, "proposed" for a size Smith chose and
    the client has not confirmed (review 2026-10-24), "default" for the assumption."""
    liquidity = _liquidity(view)
    _, outflow = _flows(view)
    chosen = (household or {}).get("emergency_months")
    months = EMERGENCY_MONTHS if chosen is None else chosen
    basis = ("default" if chosen is None else "client" if (household or {}).get("emergency_months_confirmed")
             else "proposed")
    reserve = None if outflow is None else outflow * months
    immediate = liquidity["immediate"]
    gap = None if reserve is None or immediate is None else max(Decimal(0), reserve - immediate)
    ladder = [(LIQUIDITY_LABELS[k], liquidity[k]) for k in ("immediate", "days", "months", "restricted")]
    hermes = _hermes_total(view)
    if hermes != 0:
        ladder.append((HERMES_LABEL, hermes))
    return {"ladder": ladder, "liquidity": liquidity, "sources": _liquidity_sources(view), "immediate": immediate,
            "reserve_target": reserve, "reserve_gap": gap, "emergency_months_assumption": months,
            "emergency_months_basis": basis, "hermes": hermes, "toss_cash": _toss_cash(view)}


def is_hermes(record: RecordInput) -> bool:
    """Managed by Hermes, the separate fund manager: never proposed for sale or counted as spendable."""
    return record.fields.get("managed_by") == "hermes"


def _hermes_total(view: LedgerView) -> Decimal | None:
    return _total(base_amount(view, r) for r in view.records if r.kind is Kind.ASSET and is_hermes(r))


def _toss_cash(view: LedgerView) -> dict[str, Any]:
    """The Toss API has no cash balance (only buying power), so brokerage cash is never collected
    automatically. Report that plainly, with buying power as a reference and any manual cash records."""
    toss = any(s["source"] == "toss" for s in view.summary.freshness)
    power = [r for r in view.summary.reference if r["metric"] == "cash_buying_power"]
    manual = [r for r in view.records if r.kind is Kind.ASSET and r.fields["category"] == "cash"
              and r.fields.get("account_type") == "brokerage"]
    return {"synced": toss, "buying_power": power, "manual_records": len(manual),
            "manual_as_of": max((r.effective_at for r in manual), default=None)}


def _total(amounts: Iterable[Decimal | None]) -> Decimal | None:
    """Sum that is unknown when any part is unknown (missing is not zero)."""
    total = Decimal(0)
    for amount in amounts:
        if amount is None:
            return None
        total += amount
    return total


def _debt_sector(view: LedgerView, owner: str | None = None) -> dict[str, Any]:
    """The loan line-up: every member's loans, or one member's own with `owner` (a per-person letter's "나의 금리·대출"
    and the rate proposals, report design §42)."""
    loans = [r for r in view.records if r.kind is Kind.LIABILITY and (owner is None or r.owner_id == owner)]
    variable = [r for r in loans if r.fields["rate_type"] in ("variable", "mixed")]
    variable_total = _total(base_amount(view, r) for r in variable)
    rows = [{"label": _liability_label(r), "category": r.fields["category"], "amount": base_amount(view, r),
             "rate": Decimal(r.fields["annual_rate"]), "rate_type": r.fields["rate_type"],
             "maturity": r.fields.get("maturity"), "owner": r.owner_id, "repayment": r.fields.get("repayment_method"),
             "credit_limit": _dec(r.fields.get("credit_limit"))} for r in loans]
    # A credit line with nothing drawn costs nothing and is a liquidity backstop, not a debt to repay
    # (user review 2026-10-18): the unused room is reported apart. Unknown when a drawn amount is unknown.
    lines = [l for l in rows if l["credit_limit"] is not None]
    unused = _total(None if l["amount"] is None else max(Decimal(0), l["credit_limit"] - l["amount"]) for l in lines)
    return {"loans": rows, "variable_total": variable_total,
            # The month's interest change for each rate move, negative for a cut (RATE_SHOCKS runs both ways).
            "shocks": [{"shock": s, "monthly_change": None if variable_total is None else variable_total * s / 12}
                       for s in RATE_SHOCKS],
            "monthly_interest_estimate": view.summary.monthly_loan_interest_estimate if owner is None
            else _interest_estimate(view, loans),
            "unused_credit": unused if lines else None,
            "credit_lines": [{"label": l["label"], "limit": l["credit_limit"], "drawn": l["amount"]} for l in lines]}


def _interest_estimate(view: LedgerView, loans: list[RecordInput]) -> Decimal:
    """The month's interest of some loans, on the ledger summary's own rule: principal x annual rate / 12 for the
    loans whose repayment the ledger records (summary._add_loan_interest)."""
    counted = set(view.summary.interest_estimated_for)
    amounts = [(base_amount(view, r), Decimal(r.fields["annual_rate"])) for r in loans if r.record_id in counted]
    return sum((amount * rate / 12 for amount, rate in amounts if amount is not None), Decimal(0))


def _fx_sensitivity(view: LedgerView) -> dict[str, Any] | None:
    """What the won/dollar rate does to the dollar assets (expert review 2026-10-22: the rates report listed them
    without saying what a move costs): the won value of today's dollars per 100 won of move, and over the past
    year's move of the BOK reference rate. The ledger rate (the one the balance sheet converts with) sizes the
    dollars; the year's change is the evidence series', so both rates are kept for the notes. None without dollar
    assets or a ledger rate; the year's effect is None without the series, never zero."""
    usd_in_won = view.summary.by_currency.get("USD")
    rate = view.rates.get("USD")
    if not usd_in_won or not rate:
        return None
    dollars = usd_in_won / rate
    row = next((r for r in view.evidence if r["spec"].series_id == FX_SERIES and r["value"] is not None), None)
    change = None if row is None else row["change_12m"]
    return {"usd_assets": usd_in_won, "usd_amount": dollars, "ledger_rate": rate, "per_100_won": dollars * 100,
            "series_rate": None if row is None else row["value"],
            "series_observed_on": None if row is None else row["observed_on"],
            "change_12m": change, "year_effect": None if change is None else dollars * change}


def _securities_sector(view: LedgerView) -> dict[str, Any]:
    facts = cases.portfolio_facts(view)
    labels = {view.aliases[r.record_id]: r.fields.get("instrument_name") or r.fields.get("symbol")
              for r in view.records if r.kind is Kind.ASSET}
    positions = [{"name": labels.get(p["ref"]) or p["symbol"], "value": Decimal(p["value"]),
                  "share": Decimal(p["share_of_securities"])} for p in facts["top_positions"]
                 if p["value"] is not None and p["share_of_securities"] is not None]
    gains = [unrealized_gain(view, r) for r in view.records if r.kind is Kind.ASSET and r.fields.get("symbol")]
    known = [g for g in gains if g is not None]
    # Positions without a cost basis are left out; their count is kept so the sum reads as partial.
    return {"total": None if facts["securities_total"] is None else Decimal(facts["securities_total"]),
            "positions": positions, "unclassified": _dec(facts["unclassified_securities"]),
            "unrealized_gain": sum(known, Decimal(0)) if known else None,
            "unrealized_gain_counted": len(known), "unrealized_gain_missing": len(gains) - len(known),
            "hermes": _hermes_total(view)}


def _real_estate_sector(view: LedgerView) -> dict[str, Any]:
    properties = []
    for record in (r for r in view.records if r.kind is Kind.ASSET and r.fields["category"] == "real_estate"):
        value = base_amount(view, record)
        claims = [r for r in view.records if r.kind is Kind.LIABILITY
                  and r.fields.get("collateral_record_id") == record.record_id]
        # `debt` is every claim on the property; the loan-to-value ratio counts only loans secured on it.
        # A lease deposit owed to a tenant is a separate obligation (it is not a loan against the price).
        debt = _total(base_amount(view, r) for r in claims)
        loans = _total(base_amount(view, r) for r in claims if r.fields["category"] in SECURED_LOAN_CATEGORIES)
        deposits = _total(base_amount(view, r) for r in claims if r.fields["category"] == "lease_deposit_obligation")
        properties.append({"record_id": record.record_id, "label": _asset_label(record), "value": value, "debt": debt,
                           "loans": loans, "deposits": deposits,
                           "ltv": loans / value if value and loans is not None else None,
                           "valued_on": record.effective_at.date(), "owner": record.owner_id,
                           "occupancy": record.fields.get("occupancy"),
                           "valuation_method": record.fields["valuation_method"]})
    total = view.summary.total_assets
    share = view.summary.by_category.get("real_estate", Decimal(0)) / total if total else None
    return {"properties": properties, "share_of_assets": share, "deals_stale": _deals_stale(view)}


def _deals_stale(view: LedgerView) -> dict[str, Any] | None:
    """The last apartment-deal refresh (source "molit") failed after the last success: the sections that show
    deal figures say so next to them (user review 2026-10-24: not at the top of the letter). None when fresh."""
    entry = next((s for s in view.summary.sync if s["source"] == "molit"), None)
    if entry is None or entry["last_failure"] is None:
        return None
    if entry["last_success"] is not None and entry["last_success"] > entry["last_failure"]:
        return None
    local = view.as_of.tzinfo  # The report's household timezone: the date the client reads.
    success = entry["last_success"]
    return {"last_success_on": None if success is None else success.astimezone(local).date(),
            "last_failure_on": entry["last_failure"].astimezone(local).date(), "error": entry["last_error"]}


def _pension_insurance_sector(view: LedgerView) -> dict[str, Any]:
    summary = view.summary
    today = view.as_of.date()
    active = [r for r in view.records if r.kind is Kind.CASHFLOW and r.fields["category"] == "insurance_premium"
              and recurring_active(r.fields, today)]
    premiums = _total(_monthly(base_amount(view, r), r.fields["frequency"]) for r in active)
    restricted = summary.by_liquidity.get("restricted", Decimal(0))
    has_surrender = any(r.kind is Kind.ASSET and r.fields["category"] == "insurance_surrender_value"
                        for r in view.records)
    return {"restricted_total": restricted, "monthly_premiums": premiums,
            "premium_to_income": premiums / summary.monthly_inflow
            if premiums is not None and summary.monthly_inflow else None,
            "surrender_values_known": has_surrender}


def _monthly(amount: Decimal | None, frequency: str) -> Decimal | None:
    return None if amount is None else amount / _MONTHS[frequency]


def _dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def _owner_label(owner_id: str) -> str:
    return "본인" if owner_id == "self" else "배우자"


def _asset_label(record: RecordInput) -> str:
    occupancy = {"owner_occupied": "실거주 주택", "leased_out": "임대 중인 주택"}.get(record.fields.get("occupancy") or "")
    base = occupancy or CATEGORY_LABELS.get(record.fields["category"], "자산")
    return f"{base}({_owner_label(record.owner_id)})"


def _liability_label(record: RecordInput) -> str:
    names = {"mortgage": "주택담보대출", "jeonse_loan": "전세자금대출", "credit_loan": "신용대출",
             "credit_line": "마이너스통장", "card_balance": "카드대금", "policy_loan": "보험계약대출",
             "lease_deposit_obligation": "전세보증금 반환", "other": "기타 부채"}
    return f"{names.get(record.fields['category'], '부채')}({_owner_label(record.owner_id)})"


def _goal_label(category: str) -> str:
    return {"home": "주택 이전", "emergency_fund": "비상금", "retirement": "은퇴", "education": "교육",
            "major_purchase": "큰 지출", "debt_repayment": "부채 상환", "other": "기타"}.get(category, category)
