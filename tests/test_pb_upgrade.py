"""The world-class PB upgrade (report design §17, user spec 2026-10-17): the reserve filled by an asset swap,
the lease deposit's net outflow by scenario, the household basis for the home goal, the employer stock that
always gets an opinion (and the repair-merge defect that lost it, BUG-2026-002), the insurance review, and
the prose rules (rounded amounts, no internal vocabulary, no alarm banner, system notes in the footer).
Synthetic household; every figure is checked against hand arithmetic."""
import json
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from smith import delivery, ledger, narrative, proposals, report_html, stress
from smith.fmt import short_won
from smith.importer import parse_import
from smith.payload import load_view, won
from smith.report_data import build_report
from smith.report_html import render

AT = datetime(2026, 10, 17, tzinfo=timezone.utc)
HOUSEHOLD = {"annual_gross_salary": 100_000_000, "marriage_registered": False,
             "properties": {"rental": {"acquired_year": 2019, "acquired_price": 600_000_000}}}


def rec(record_id, kind, owner="self", **fields):
    return {"id": record_id, "kind": kind, "owner_id": owner, "effective_at": AT.isoformat(), "revision": 1,
            "status": "active", **fields}


def flow(record_id, category, amount, direction="outflow", owner="self", **extra):
    return rec(record_id, "cashflow", owner, category=category, direction=direction, currency="KRW", amount=amount,
               frequency="monthly", start_date="2024-01-01", **extra)


def stock(record_id, symbol, market, quantity, price, cost, **extra):
    return rec(record_id, "asset", category="stock", account_type="brokerage", currency="KRW", value=str(quantity * price),
               valuation_method="market", liquidity="days", symbol=symbol, market=market, quantity=str(quantity),
               unit_price=str(price), average_cost=str(cost), instrument_name=symbol, **extra)


RECORDS = [
    rec("cash", "asset", category="cash", account_type="bank", currency="KRW", value="10000000",
        valuation_method="manual", liquidity="immediate"),
    stock("samsung", "005930", "KR", 1000, 90_000, 70_000),           # 90M: 52.9% of 170M of securities.
    stock("voo", "VOO", "KR", 600, 100_000, 90_000),                   # 60M (listed here in won for one FX-free fixture).
    stock("smr", "SMR", "KR", 200, 100_000, 120_000),                  # 20M, a loss.
    rec("home", "asset", category="real_estate", account_type="none", currency="KRW", value="1500000000",
        valuation_method="manual", liquidity="months", occupancy="owner_occupied"),
    rec("rental", "asset", "partner", category="real_estate", account_type="none", currency="KRW", value="1100000000",
        valuation_method="manual", liquidity="months", occupancy="leased_out"),
    rec("lease", "liability", "partner", category="lease_deposit_obligation", currency="KRW", outstanding_principal="336000000",
        annual_rate="0", rate_type="fixed", repayment_method="bullet", maturity="2028-08-01", collateral_record_id="rental"),
    rec("goal", "goal", category="home", currency="KRW", target_amount="3000000000", target_date="2029-10-01", priority="high"),
    flow("salary", "salary", "9000000", "inflow"),
    flow("living", "living_expense", "5000000"),
    flow("insurance-savings", "insurance_premium", "1000000"),         # 1.0M a month: possibly savings-type, since 2024.
    flow("insurance-cover", "insurance_premium", "240000"),
    rec("grant", "cashflow", category="stock_compensation", direction="inflow", currency="KRW", amount="30000000",
        frequency="once", start_date="2027-03-01", certainty="expected", amount_basis="gross", symbol="005930",
        market="KR", quantity="300"),
]


def jeonse(day, price="315000000"):
    return {"property_ref": "rental", "kind": "rent", "deal_date": day, "area": "84.9", "price": price,
            "monthly_rent": "0", "floor": "7", "contract_type": None, "cancelled": False}


def trade(day, price="1100000000"):
    return {**jeonse(day, price), "kind": "trade"}


class Upgrade(unittest.TestCase):
    def setUp(self):
        self.conn = ledger.connect(":memory:")
        self.addCleanup(self.conn.close)
        doc = {"schema_version": 1, "import_id": "u1", "source": "manual", "mode": "patch", "as_of": AT.isoformat(),
               "owners": [{"id": "self"}, {"id": "partner"}], "records": RECORDS}
        ledger.apply_import(self.conn, parse_import(json.dumps(doc)), recorded_at=AT)
        deals = [jeonse("2026-08-10"), jeonse("2026-09-05"), jeonse("2026-10-01"),
                 trade("2026-07-15"), trade("2026-08-20"), trade("2026-09-25")]
        ledger.replace_deals(self.conn, deals, months={("rental", k, m) for k in ("rent", "trade")
                                                      for m in ("202607", "202608", "202609", "202610")},
                             properties={"rental"}, fetched_at=AT)

    def report(self, kind="monday"):
        return build_report(self.conn, as_of=AT, known_at=AT, baseline=None, kind=kind, household=HOUSEHOLD)

    def proposal(self, data, key):
        return next(p for p in data["advice"]["proposals"] if p.key == key)


class CalculatorTests(Upgrade):
    def test_the_reserve_gap_is_filled_by_one_asset_swap_not_the_monthly_surplus(self):
        data = self.report("life")
        swap = data["advice"]["reserve_swap"]
        # Target 6 x 5.0M (living only; premiums are outflows too: 6.24M x 6 = 37.44M) minus 10M cash.
        self.assertEqual(swap["gap"], Decimal(37_440_000) - Decimal(10_000_000))
        self.assertEqual(swap["sellable_within_days"], Decimal(170_000_000))        # 90M + 60M + 20M, all within days.
        self.assertTrue(swap["one_step"])                                            # 170M >= 3 x 27.44M.
        self.assertEqual(swap["concentration_excess"], Decimal(90_000_000) - Decimal("0.25") * Decimal(170_000_000))
        reserve = self.proposal(data, "emergency-reserve")
        self.assertIn("한 번에 채우시길", reserve.title)
        self.assertIn("초과분부터 정리하면", reserve.why)                             # 47.5M of excess covers the 27.4M gap.
        self.assertNotIn("매월 여유 자금을 먼저 비상금에", reserve.effect)
        room = data["advice"]["spending_room"]
        # One monthly figure in the letter, the surplus cards' 남는 돈 (after every standing transfer): the letter of
        # 2026-11-21 gave a larger "매월 여유" here, counted before the investing transfers (letter review, finding 3).
        self.assertIn(f"그 이체 뒤에 매월 남는 {short_won(room['surplus'])}도 비상금에 묶이지 않습니다.", reserve.effect)
        self.assertNotIn("매월 여유", reserve.effect)
        self.assertEqual(dict(room["committed"])["비상금 채우기"], Decimal(0))         # Nothing from the surplus.
        self.assertEqual(room["reserve_swap"], swap["gap"])
        page = render(data)[1]
        self.assertIn("일시 충당", page)
        self.assertIn("자산 전체를 보는 방법", page)

    def test_the_reserve_follows_the_household_months_and_a_small_gap_comes_from_the_surplus(self):
        # User review 2026-10-24: a gap in pay is not a near-term risk, so the reason names real shocks and the
        # size is the household's own; a gap two months of surplus close is no reason to sell stock.
        default = self.proposal(self.report("life"), "emergency-reserve")
        self.assertNotIn("실직", default.why)
        self.assertIn("의료비·경조사·집 수리", default.why)
        self.assertIn("가정", default.certainty)
        three = build_report(self.conn, as_of=AT, known_at=AT, baseline=None, kind="life",
                             household=dict(HOUSEHOLD, emergency_months=3))
        self.assertEqual(three["sectors"]["cash"]["reserve_target"], Decimal(18_720_000))  # 6.24M x 3.
        reserve = self.proposal(three, "emergency-reserve")
        self.assertTrue(three["advice"]["reserve_swap"]["one_step"])                  # 8.72M gap > two months of surplus.
        # Review 2026-10-24: a size in the config is Smith's proposal until the client confirms it.
        self.assertIn("Smith가 제안하는 월 지출 3개월분", reserve.why)
        self.assertIn("고객 확인 전", reserve.certainty)
        self.assertIn("확정하겠습니다", reserve.risks)
        self.assertEqual(narrative.sector_metrics(three["view"], three)["cash"]["reserve_basis"], "proposed")
        confirmed = self.proposal(build_report(self.conn, as_of=AT, known_at=AT, baseline=None, kind="life",
                                               household=dict(HOUSEHOLD, emergency_months=3, emergency_months_confirmed=True)),
                                  "emergency-reserve")
        self.assertIn("고객님이 정하신 월 지출 3개월분", confirmed.why)
        self.assertIn("기준(고객님 설정", confirmed.certainty)
        self.assertNotIn("확정하겠습니다", confirmed.risks)
        two = build_report(self.conn, as_of=AT, known_at=AT, baseline=None, kind="life",
                           household=dict(HOUSEHOLD, emergency_months=2))
        gap = two["sectors"]["cash"]["reserve_gap"]
        self.assertEqual(gap, Decimal(2_480_000))                                      # 12.48M - 10M cash.
        self.assertFalse(two["advice"]["reserve_swap"]["one_step"])
        small = self.proposal(two, "emergency-reserve")
        self.assertEqual(small.priority, 3)
        self.assertIn("주식을 팔 필요 없이", small.title)
        self.assertEqual(dict(two["advice"]["spending_room"]["committed"])["비상금 채우기"], gap / 2)

    def test_a_decision_on_one_form_of_the_reserve_never_carries_over_to_another(self):
        # Review 2026-10-24: the three forms share one identity and the gap and target can stay put while only
        # the surplus moves; a decision on selling stock must not mark a monthly top-up as in progress or hide it.
        household = dict(HOUSEHOLD, emergency_months=2)
        data = build_report(self.conn, as_of=AT, known_at=AT, baseline=None, kind="life", household=household)
        shown = proposals.snapshot(self.proposal(data, "emergency-reserve"))
        self.assertEqual(shown["figures"]["form"], "surplus-short")
        for form, status, outcome in (("swap", "accepted", "renewed"), ("swap", "declined", "renewed"),
                                      ("surplus", "done", "renewed"), (None, "accepted", "renewed"),
                                      ("surplus-short", "accepted", "in_progress"),
                                      ("surplus-short", "declined", "hidden")):
            with self.subTest(form=form, status=status):
                figures = {k: v for k, v in shown["figures"].items() if k != "form"}
                anchor = {**figures, **({"form": form} if form else {})}
                active = {"emergency-reserve": {"identity": "emergency-reserve", "status": status, "figures": anchor,
                                                "times_shown": 2}}
                built = proposals.build(data["view"], data["kpis"], data["sectors"], active=active, household=household)
                listed = [p for p in built["proposals"] if p.key == "emergency-reserve"]
                progress = [p for p in built["in_progress"] if p.key == "emergency-reserve"]
                found = ("renewed" if listed and listed[0].renewed else "in_progress" if progress else
                         "hidden" if not listed else "shown")
                self.assertEqual(found, outcome)

    def test_the_liquidity_ladder_names_the_assets_on_each_rung(self):
        data = self.report("life")
        sources = data["sectors"]["cash"]["sources"]
        self.assertEqual(sources["days"], [{"label": "국내 주식", "unit": "종목", "count": 3, "amount": Decimal(170_000_000)}])
        self.assertEqual([k["label"] for k in sources["months"]], ["실거주 주택(본인)", "임대 중인 주택(배우자)"])
        page = render(data)[1]
        self.assertIn("어떤 자산에서", page)
        self.assertIn("국내 주식 3종목 1.7억 원", page)
        self.assertIn("은행 통장·예금 1,000만 원", page)

    def test_failed_deal_refresh_is_named_beside_the_deals_not_at_the_top(self):
        ledger.record_sync_run(self.conn, source="molit", attempted_at=AT - timedelta(days=1), outcome="success")
        ledger.record_sync_run(self.conn, source="molit", attempted_at=AT - timedelta(hours=1), outcome="failure",
                               error_code="network-error")
        data = self.report("property")
        self.assertEqual(data["sectors"]["real_estate"]["deals_stale"]["last_success_on"], (AT - timedelta(days=1)).date())
        page = render(data)[1]
        self.assertIn("실거래가 새로 받지 못함 · 10/16에 받은 값", page)
        self.assertTrue(any("갱신 실패(network-error)" in n for n in report_html.system_notes(data)))
        note = delivery._delivery_note(None, [], AT, [], "Asia/Seoul", ["토스증권 보유 내역", delivery.DEALS_FEED])
        self.assertIn("토스증권 보유 내역", note)
        self.assertNotIn(delivery.DEALS_FEED, note)
        self.assertIsNone(delivery._delivery_note(None, [], AT, [], "Asia/Seoul", [delivery.DEALS_FEED]))
        # The stress year's lease gap rests on the jeonse contracts: a judgement-changing derived figure.
        life = self.report("life")
        self.assertTrue(stress.uses_deals(life["stress"]))
        self.assertIn("실거래가 새로 받지 못함", render(life)[1])
        metrics = narrative.sector_metrics(life["view"], life)
        self.assertEqual((metrics["real_estate"]["deals_stale_since"], metrics["stress"]["lease_uses_deals"]),
                         ("2026-10-16", True))
        ledger.record_sync_run(self.conn, source="molit", attempted_at=AT - timedelta(minutes=5), outcome="success")
        self.assertIsNone(self.report("property")["sectors"]["real_estate"]["deals_stale"])

    def test_the_lease_deposit_is_a_net_outflow_by_scenario(self):
        data = self.report("property")
        (plan,) = data["lease_plans"]
        relet, sale, loan, st = plan["relet"], plan["sale"], plan["loan"], plan["stress"]
        # Three jeonse contracts at 315M: the household's own cash is the 21M gap plus a 5% buffer (16.8M).
        self.assertEqual((plan["default"], relet["gap"], relet["buffer"]), ("relet", Decimal(21_000_000), Decimal(16_800_000)))
        self.assertEqual(plan["need"], Decimal(37_800_000))
        # Sale: 1,100M median less the 336M deposit, no secured loan; the general-tax case is the headline.
        self.assertEqual((sale["price"], sale["before_tax"]), (Decimal(1_100_000_000), Decimal(764_000_000)))
        self.assertLess(sale["net_inflow"]["general"], sale["net_inflow"]["exempt"])
        self.assertEqual(-sale["cash_out"], sale["net_inflow"]["general"])
        self.assertGreater(-sale["cash_out"], Decimal(500_000_000))
        # The partner has no income on record: the move-out loan is unknown, not zero.
        self.assertIsNone(loan["amount"])
        self.assertIn("소득 기록이 없어", loan["basis"])
        # Stress: the jeonse level falls 20% to 252M, so the deposit needs 84M, not 336M.
        self.assertEqual((st["basis"], st["need"]), ("reverse_jeonse", Decimal(84_000_000)))
        lease = data["stress"]["lease"]
        self.assertEqual((lease["need"], lease["basis"]), (Decimal(84_000_000), "reverse_jeonse"))
        # Twelve months without the only salary burn 6.24M a month: 10M cash + 119M stressed sales - 74.88M
        # leaves 54.12M, short of the 84M gap (but nowhere near the old test against the whole 336M).
        self.assertEqual((lease["available"], lease["covered"]), (Decimal(54_120_000), False))
        self.assertEqual(data["stress"]["flags"], [stress.LEASE_UNCOVERED])
        self.assertIn("메우지 못하는 차액 8,400만 원", render(self.report("life"))[1])
        proposal = self.proposal(data, "lease-return")
        self.assertIn("직접 준비하실 돈은 약 3,780만 원", proposal.title)
        self.assertIn("들어옵니다", proposal.why)                                     # The sale scenario brings cash in.
        self.assertEqual(proposal.figures["need"], Decimal(37_800_000))
        page = render(data)[1]
        self.assertIn("보증금 반환: 실제로 준비할 돈", page)
        self.assertIn("새 세입자 승계(기본)", page)
        self.assertNotIn("목표와 일정", page)                                         # The full timeline is the overview's.

    def test_the_home_goal_leads_with_the_household_baseline(self):
        data = self.report("overview")
        home = data["kpis"]["home_progress"]
        self.assertEqual(home["partner_equity"], Decimal(1_100_000_000) - Decimal(336_000_000))
        self.assertEqual(home["available_household"], home["available_self"] + home["partner_equity"])
        self.assertEqual(home["baseline_label"], "가구 통합 + 예정 소득(확정·예상, 세후)")
        self.assertGreater(home["available_household_with_pay"], home["available_household"])
        self.assertEqual(home["baseline"], home["available_household_with_pay"])
        self.assertGreater(home["ratio_baseline"], home["ratio_self"])
        after = home["after_tax"]
        self.assertLess(after["tax"]["exempt"], after["tax"]["general"])            # One-home exemption taxes less.
        self.assertEqual(after["available"]["general"], home["baseline"] - after["tax"]["general"])
        track = next(t for t in data["advice"]["strategy"] if t.name == "주택 이전")
        self.assertIn("가구 통합 기준", track.headline)
        self.assertIn("본인 자원", track.detail)
        self.assertIn("비과세 요건을 갖추면", track.detail)
        room = data["advice"]["spending_room"]
        # The lease's own cash (37.8M, see the lease test) uses liquid money first; the home gap is the baseline's.
        self.assertEqual(dict(room["planned"])["주택 이전 목표"],
                         home["monthly_net_self"] + (home["gap_baseline"] + Decimal(37_800_000)) / home["months"])
        page = render(data)[1]
        self.assertIn("가구 통합", page)
        self.assertIn("본인 자원", page)                              # The client-only tier stays a table column.
        # The gap is what is missing after the homes' sale, the stocks and the pay (letter review 2026-11-22, finding 1:
        # "부족분은 두 채 매도 대금으로 메우는 계획이 현실적" counted the same money twice), so it names what can fill it.
        counts = "두 분이 가진 집의 순자산(시세에서 대출과 보증금을 뺀 금액)과 금융자산, 지금 속도의 저축, 예정된 성과급·주식 보상"
        self.assertEqual(proposals.home_gap_counts(home), counts)
        self.assertIn(f"{counts}을 모두 넣고도 모자라는 금액이라, 집이나 주식을 판 돈으로 다시 메울 수는 없습니다. 새 집 담보대출을 쓰거나 "
                      "목표 가격·시점을 조정해 메워야 하며", track.detail)
        self.assertNotIn("주택 매도 순서로 메우는", track.detail)
        self.assertIn(f"{counts}을 모두 넣고도 약 <b>", page)
        self.assertEqual(proposals.home_gap_counts({**home, "available_household_with_pay": None}), counts.rsplit(", ", 1)[0])
        self.assertEqual(proposals.home_gap_counts({**home, "available_household": None, "available_household_with_pay": None}),
                         "본인 집의 순자산(시세에서 대출과 보증금을 뺀 금액)과 금융자산, 지금 속도의 저축")
        view = load_view(self.conn, as_of=AT, known_at=AT)
        self.assertEqual(narrative.build_payload(view, data, None)["sector_metrics"]["home_plan"]["gap_left_after"], counts)
        self.assertIn("never write that selling a home, selling stocks or", narrative.SYSTEM_PROMPT)
        # Finding 4: a rule change keeps the scope and the date its source gives.
        self.assertIn("its effective date, and apply it to this household only as far as the input shows the scope fits",
                      narrative.SYSTEM_PROMPT)

    def test_the_employer_stock_gets_a_trim_schedule_and_never_reads_no_opinion(self):
        data = self.report("markets")
        samsung = next(p for p in data["holdings"]["positions"] if p["symbol"] == "005930")
        self.assertTrue(samsung["employer"] and samsung["must_opine"] and samsung["concentrated"])
        plan = data["advice"]["concentration"]
        self.assertEqual((plan["excess_total"], plan["quarters"], plan["employer_double"]), (Decimal(47_500_000), 4, True))
        self.assertEqual(plan["positions"][0]["per_quarter"], Decimal(11_875_000))
        trim = self.proposal(data, "concentration-trim")
        self.assertEqual(trim.priority, 1)                                           # The employer's stock: act now.
        self.assertIn("4분기에 걸쳐", trim.title)
        self.assertIn("이중 집중", trim.why)
        view = load_view(self.conn, as_of=AT, known_at=AT)
        payload = narrative.build_payload(view, data, None)
        held = {h["symbol"]: h for h in payload["holdings"]}
        self.assertTrue(held["005930"]["employer_stock"] and held["005930"]["must_opine"])
        self.assertFalse(held["VOO"]["must_opine"])
        self.assertEqual(payload["portfolio_facts"]["concentration_plan"]["holdings"][0]["symbol"], "005930")
        self.one_sale_order(data, trim, payload)
        empty = {"situation": {"text": "", "refs": []}, "direction": {"text": "", "refs": []},
                 "portfolio": {"text": "", "refs": [], "principles": []}, "order": [], "proposal_notes": [],
                 "holdings": [], "insights": [], "watch": []}
        _, dropped = narrative.verify(empty, payload)
        self.assertEqual(dropped, ["holdings[missing]:missing-opinion:005930"])
        self.assertEqual(narrative._rejection_reason(dropped[0])["field"], "holdings")
        # Without a verified opinion the code writes one from the plan: never "의견 없음" on this holding.
        narrative.attach(data, {"output": empty, "dropped": dropped, "memos": {}, "cost_usd": "0"}, None, {"outcome": "success"})
        opinion = data["narrative"]["holdings"]["005930"]
        self.assertEqual((opinion["stance"], opinion["by_code"]), ("trim", True))
        # The same sale, schedule and destination as the trim card.
        self.assertIn("한도에 맞추려면 약 6,333만 원을 정리해야 합니다.", opinion["reason"])
        self.assertIn("이 가운데 2,744만 원은 이번 달 비상금으로 먼저 정리하고, 남는 약 3,589만 원을 4분기에 걸쳐 분기마다 약 897만 원씩 "
                      "정리하는 것이 Smith의 기준입니다.", opinion["reason"])
        self.assertIn("정리한 돈은 주택 이전 자금을 두는 예금·단기채 같은 안전 자산으로 옮기고", opinion["alternative"])
        page = render(data)[1]
        self.assertIn("집중도 기준에 따라 계산으로 작성", page)
        self.assertIn("이중 집중", page)
        self.assertEqual(page.count("의견 없음"), 2)                                 # VOO and SMR, which need none.

    def one_sale_order(self, data, trim, payload):
        """The money of one sale has one destination in every card and in the model's input (letter review 2026-11-22,
        finding 2: the trim sent the excess to an index fund, the glide counted every stock for the move, and the
        reserve was filled "over two quarters" in one place and "this month" in another)."""
        order, gap = data["advice"]["sale_order"], data["advice"]["reserve_swap"]["gap"]
        glide_plan = data["advice"]["glide"]
        # The reserve's stocks are sold once: the glide counts what is left, so the two cards sell no more than is held.
        self.assertEqual((glide_plan["earmarked"], glide_plan["free"]), (Decimal(170_000_000) - gap, Decimal(0)))
        # Every stock left is counted for the move, so all the trimmed money leaves the stocks and their total shrinks
        # with it: the sale that reaches the limit is larger than today's excess of 47.5M.
        part = order["positions"]["005930"]
        sale, left = part["sale"], part["left"]
        out = gap + order["to_goal"]
        self.assertEqual(round(sale), 63_333_333)                           # 47.5M + 25% x (27.44M + 35.89M).
        self.assertEqual(round((Decimal(90_000_000) - sale) / (Decimal(170_000_000) - out), 6), Decimal("0.25"))
        self.assertEqual((order["reserve"], part["reserve"], order["to_core"], part["to_core"], order["goal"]),
                         (gap, gap, Decimal(0), Decimal(0), "주택 이전"))
        self.assertEqual((left, part["to_goal"]), (sale - gap, sale - gap))
        self.assertIn("한도에 맞추려면 약 6,333만 원을 정리해야 합니다. 판 돈이 주식 밖으로 나가 주식 전체도 함께 줄기 때문에, 지금 기준 "
                      f"초과분 4,750만 원보다 많습니다. 이 가운데 {short_won(gap)}은 이번 달 비상금으로 먼저 정리하고, 남는 약 "
                      f"{short_won(left)}을 4분기에 걸쳐 분기마다 약 {short_won(left / 4)}씩 정리해 주택 이전 자금을 두는 예금·단기채 "
                      "같은 안전 자산으로 옮기시길 권합니다.", trim.title)
        self.assertNotIn("지수펀드(코어)", trim.title)
        self.assertIn("가장 먼저 파는 주식이며 따로 더 파는 것이 아닙니다", trim.effect)
        self.assertNotIn("받는 즉시 전부 지수펀드로 분산", trim.effect)          # Pay in the same stock follows the same order.
        self.assertEqual(round(trim.figures["sell_per_quarter"]), round(left / 4))
        self.assertNotIn("per_quarter", trim.figures)                          # No index fund to buy: no picks table.
        glide = self.proposal(data, "goal-stocks-glide")
        self.assertIn(f"이번 달 비상금으로 정리할 {short_won(gap)}은 이 금액에 들어 있지 않습니다. 그 밖의 보유 주식 전부가", glide.effect)
        self.assertIn(f"정리분 약 {short_won(left)}부터 팝니다. 한 종목 비중 줄이기 제안과 같은 매도이며", glide.effect)
        self.assertEqual(self.proposal(self.report("life"), "emergency-reserve").timing, "이번 달 안에 한 번")
        plan = payload["portfolio_facts"]["concentration_plan"]
        self.assertEqual((plan["holdings"][0]["sell_total"], plan["holdings"][0]["sell_now_for_reserve"],
                          plan["holdings"][0]["sell_per_quarter"]), (won(sale), won(gap), won(left / 4)))
        self.assertEqual(plan["proceeds"], {"reserve_now": won(gap), "goal_safe_assets": won(left), "goal": "주택 이전",
                                            "broad_index_core": "0"})
        self.assertIn("never another destination, split or timing for the same money", narrative.SYSTEM_PROMPT)

    def test_the_trim_goes_to_the_index_core_when_no_dated_goal_counts_the_stocks(self):
        with closing(ledger.connect(":memory:")) as conn:
            doc = {"schema_version": 1, "import_id": "v1", "source": "manual", "mode": "patch", "as_of": AT.isoformat(),
                   "owners": [{"id": "self"}, {"id": "partner"}], "records": [r for r in RECORDS if r["kind"] != "goal"]}
            ledger.apply_import(conn, parse_import(json.dumps(doc)), recorded_at=AT)
            data = build_report(conn, as_of=AT, known_at=AT, baseline=None, kind="markets", household=HOUSEHOLD)
        order, trim = data["advice"]["sale_order"], self.proposal(data, "concentration-trim")
        gap, part = data["advice"]["reserve_swap"]["gap"], order["positions"]["005930"]
        self.assertIsNone(data["advice"]["glide"])
        # Only the reserve's 27.44M leaves the stocks: 47.5M + 25% of it brings the share to the limit exactly.
        self.assertEqual((part["sale"], part["reserve"], part["to_goal"], part["to_core"], order["goal"]),
                         (Decimal(54_360_000), gap, Decimal(0), Decimal(26_920_000), None))
        self.assertEqual((Decimal(90_000_000) - part["sale"]) / (Decimal(170_000_000) - gap), Decimal("0.25"))
        self.assertIn("이 가운데 2,744만 원은 이번 달 비상금으로 먼저 정리하고, 남는 약 2,692만 원을 4분기에 걸쳐 분기마다 약 673만 원씩 "
                      "정리해 넓은 지수펀드(코어)로 옮기시길 권합니다.", trim.title)
        self.assertIn("받는 즉시 전부 지수펀드로 분산", trim.effect)
        self.assertEqual(trim.figures["per_quarter"], Decimal(6_730_000))      # What the picks table buys each quarter.
        self.assertIn("넓은 지수펀드(코어)로 옮기고", narrative.code_opinion(data, data["holdings"]["positions"][0])["alternative"])

    def test_the_sale_order_gives_each_holding_its_own_part(self):
        """Codex review 2026-11-22: the totals were reused as one holding's amounts, an excess wholly spent on the
        reserve was still sent to the core, money leaving the stocks was not taken off their total, a household gap
        larger than the reader's stocks sold more than was held, and goal money was spread past the goal's date."""
        def order(positions, gap, free, end=date(2029, 4, 1), steps=None):
            plan = {"positions": [{"key": k, "name": k, "excess": Decimal(e)} for k, e in positions], "quarters": 4,
                    "excess_total": sum((Decimal(e) for _, e in positions), Decimal(0)), "limit": Decimal("0.25"),
                    "unknown": False}
            steps = steps or [{"label": "주택 이전", "end": end, "from_stocks": Decimal(10**12)}]
            return proposals.sale_order({
                "today": AT.date(), "concentration": plan,
                "reserve_swap": {"gap": Decimal(gap), "one_step": True} if gap else None,
                "glide": None if free is None else {"steps": steps, "free": Decimal(free)}})
        # Two holdings above the limit (60M and 30M of 100M), 20M of stocks free of the goal, no reserve gap.
        two = order([("A", 35_000_000), ("B", 5_000_000)], 0, 20_000_000)
        a, b = two["positions"]["A"], two["positions"]["B"]
        self.assertEqual((two["to_goal"], two["to_core"]), (Decimal(40_000_000), Decimal(20_000_000)))
        self.assertEqual((a["sale"], a["to_goal"], a["to_core"]), (Decimal(45_000_000), Decimal(40_000_000), Decimal(5_000_000)))
        self.assertEqual((b["sale"], b["to_goal"], b["to_core"]), (Decimal(15_000_000), Decimal(0), Decimal(15_000_000)))
        self.assertEqual((Decimal(60_000_000) - a["sale"]) / (Decimal(100_000_000) - two["to_goal"]), Decimal("0.25"))
        self.assertEqual((Decimal(30_000_000) - b["sale"]) / (Decimal(100_000_000) - two["to_goal"]), Decimal("0.25"))
        self.assertIn("약 4,000만 원까지는 주택 이전 자금을 두는 예금·단기채 같은 안전 자산으로, 그 뒤 약 500만 원은 넓은 지수펀드(코어)로",
                      proposals.trim_destination(a, two["goal"]))
        self.assertEqual(proposals.trim_destination(b, two["goal"]), "넓은 지수펀드(코어)로")
        # A household gap far above what these stocks can give (90M of 170M held, a 230M gap that the spouse's assets
        # make a one-step swap): the trim pays what it releases when all of it leaves, never more than is held.
        for gap in (80_000_000, 230_000_000):
            with self.subTest(gap=gap):
                spent = order([("A", 47_500_000)], gap, 0)
                part = spent["positions"]["A"]
                self.assertEqual((part["sale"], part["reserve"], part["left"], spent["to_goal"], spent["to_core"]),
                                 (Decimal(63_333_333), Decimal(63_333_333), Decimal(0), Decimal(0), Decimal(0)))
                self.assertLess(part["sale"], Decimal(90_000_000))
                self.assertEqual(proposals.trim_destination(part, spent["goal"]), "")
                self.assertIn("이 금액은 이번 달 비상금을 채우는 매도에 모두 들어가, 따로 더 정리할 금액은 없습니다.",
                              proposals.trim_schedule(part, Decimal(47_500_000), "정리해 옮기시길 권합니다."))
        # Nothing leaves the stocks: the sale is today's excess, in the words the card always used.
        plain = order([("A", 47_500_000)], 0, None)["positions"]["A"]
        self.assertEqual(proposals.trim_schedule(plain, Decimal(47_500_000), "정리해 넓은 지수펀드(코어)로 옮기시길 권합니다."),
                         "초과분 약 4,750만 원을 4분기에 걸쳐 분기마다 약 1,188만 원씩 정리해 넓은 지수펀드(코어)로 옮기시길 권합니다.")
        # Goal money is sold inside the goal's own window: two quarters left to it, or this quarter when it ends now.
        soon = order([("A", 47_500_000)], 0, 0, end=date(2027, 4, 1))["positions"]["A"]     # Five months from 2026-10-17.
        self.assertEqual((soon["quarters"], soon["per_quarter"]), (2, soon["left"] / 2))
        now = order([("A", 47_500_000)], 0, 0, end=AT.date())["positions"]["A"]
        self.assertEqual(now["quarters"], 1)
        self.assertIn("이 금액을 이번 분기에 정리해", proposals.trim_schedule(now, Decimal(47_500_000), "정리해 옮기시길 권합니다."))
        # Two dated needs: the goal's money is named for each need it reaches, nearest first.
        needs = [{"label": "전세보증금 반환", "end": date(2028, 2, 1), "from_stocks": Decimal(20_000_000)},
                 {"label": "주택 이전", "end": date(2029, 4, 1), "from_stocks": Decimal(100_000_000)}]
        self.assertEqual(order([("A", 47_500_000)], 0, 0, steps=needs)["goal"], "전세보증금 반환·주택 이전")
        self.assertEqual(order([("A", 9_000_000)], 0, 0, steps=needs)["goal"], "전세보증금 반환")    # 12M, within the first.

    def test_a_failed_narrative_still_gives_the_employer_stock_the_code_opinion(self):
        from smith import headless
        data = self.report("markets")
        narrative.attach(data, None, None, {"outcome": "failure", "error_code": "timeout"})
        self.assertEqual(data["narrative"]["holdings"]["005930"]["by_code"], True)
        page = render(data)[1]
        self.assertIn("집중도 기준에 따라 계산으로 작성", page)
        self.assertIn("종목별 의견을 만들지 못해", page)                        # Still honest about the model's failure.
        # Runaway output is clipped to the schema's bounds before validation instead of losing the whole call.
        schema = {"type": "object", "additionalProperties": False, "required": ["refs", "text"],
                  "properties": {"refs": {"type": "array", "maxItems": 2, "items": {"type": "string"}},
                                 "text": {"type": "string", "maxLength": 30}}}
        pruned = headless.prune({"refs": ["R1", "R2", "R3"], "text": "첫 문장입니다. 둘째 문장입니다. 셋째 문장이 길게 이어집니다.",
                                 "extra": 1}, schema)
        self.assertEqual(pruned, {"refs": ["R1", "R2"], "text": "첫 문장입니다. 둘째 문장입니다."})
        self.assertEqual(headless.validate(pruned, schema, "output"), [])
        self.assertEqual(headless.clip_text("가나다라마바사", 4), "가나다라")        # No boundary: a plain cut.
        # One long sentence is cut at a clause break with an ellipsis, never inside a word (2026-10-18).
        self.assertEqual(headless.clip_text("첫째 절이 길게 이어지고, 둘째 절이 이어집니다", 20), "첫째 절이 길게 이어지고…")

    def test_insurance_premiums_above_the_limit_or_past_the_home_date_are_a_proposal(self):
        data = self.report("tax")
        review = data["advice"]["insurance_review"]
        self.assertEqual(review["monthly_premiums"], Decimal(1_240_000))
        self.assertEqual(review["share_of_income"].quantize(Decimal("0.001")), Decimal("0.138"))   # 1.24M / 9M.
        self.assertTrue(review["over_limit"] and review["mismatch"])
        self.assertEqual([s["maturity_year"] for s in review["savings_type"]], [2034])               # 2024 + 10 > 2029.
        proposal = self.proposal(data, "insurance-review")
        self.assertIn("감액완납", proposal.title)
        self.assertIn("기간 불일치", proposal.why)
        self.assertIn("1,200만 원", proposal.effect)                                 # 1.0M x 12 a year back in cash flow.
        self.assertIn("insurance-review", {p.key for p in self.report("monday")["advice"]["proposals"]})
        self.assertNotIn("insurance-review", {p.key for p in self.report("life")["advice"]["proposals"]})
        self.assertIn("감액완납", render(data)[1])


class NarrativeRuleTests(Upgrade):
    def test_the_repair_merge_matches_rejected_items_by_identity(self):
        # The incident (BUG-2026-002): the first call's opinion on the largest holding (index 0) failed, QQQ (2)
        # and INTC (3) failed too; the repair fixed QQQ only. The old merge gave slot 0 to QQQ and slot 2 to
        # another holding, so the largest holding silently lost its opinion and read "의견 없음".
        def opinion(symbol, stance):
            return {"symbol": symbol, "stance": stance, "reason": "r", "alternative": "", "reconsider": "c", "refs": [],
                    "principles": []}
        raw = {"holdings": [opinion("005930", "trim"), opinion("VOO", "add"), opinion("QQQ", "hold"), opinion("INTC", "exit")]}
        first = {"holdings": [opinion("VOO", "add")], "proposal_notes": [], "insights": [], "watch": [],
                 "situation": {"text": "s", "refs": []}, "direction": {"text": "", "refs": []},
                 "portfolio": {"text": "", "refs": [], "principles": []}, "order": []}
        dropped = ["holdings[0]:unknown-ref", "holdings[2]:ungrounded-number:2.5%", "holdings[3]:unknown-ref"]
        repaired = {**first, "holdings": [opinion("VOO", "add"), opinion("QQQ", "hold"), opinion("086900", "exit")]}
        merged, remaining = narrative.merge(first, dropped, repaired, raw)
        self.assertEqual([h["symbol"] for h in merged["holdings"]], ["VOO", "QQQ"])
        self.assertEqual(remaining, ["holdings[0]:unknown-ref", "holdings[3]:unknown-ref"])
        restored, memos = narrative.restore(merged, remaining, raw)                   # The failing ones come back ...
        self.assertEqual([h["symbol"] for h in restored["holdings"]], ["VOO", "QQQ", "005930", "INTC"])
        self.assertEqual(restored["holdings"][2]["memo"], narrative.MEMOS["unknown-ref"])  # ... with a footer note.
        # A missing opinion written in the repair is merged by its symbol.
        merged, remaining = narrative.merge(first, ["holdings[missing]:missing-opinion:005930"],
                                            {**first, "holdings": [opinion("005930", "trim")]}, raw)
        self.assertEqual(([h["symbol"] for h in merged["holdings"]], remaining), (["VOO", "005930"], []))

    def test_rounded_amounts_pass_the_number_check_and_precise_ones_are_polished(self):
        data = self.report("overview")
        payload = narrative.build_payload(data["view"], data, None)
        net_worth = Decimal(payload["household"]["balance_sheet"]["net_worth"])      # 2,780M of assets less the 336M deposit.
        self.assertEqual(net_worth, Decimal(2_444_000_000))
        payload["household"]["balance_sheet"]["net_worth"] = "2725395264"             # The incident's figure.
        for text, ok in (("순자산은 약 27억 2,500만 원입니다.", True), ("순자산은 약 27.3억 원입니다.", True),
                         ("순자산은 27억 2,539만 5,264원입니다.", True), ("순자산은 약 27억 2,600만 원입니다.", False),
                         ("순자산은 약 29억 원입니다.", False)):          # 28억 would match the 27.8억 of assets.
            with self.subTest(text=text):
                self.assertEqual(narrative.check_block([text], [], payload) is None, ok)
        self.assertEqual(narrative.polish("순자산은 27억 2,539만 5,264원이고(전망) 월 660,016원이 남습니다. 325만 7,091원과 1,662만 원."),
                         "순자산은 약 27.3억 원이고 월 약 66만 원이 남습니다. 약 326만 원과 1,662만 원.")
        self.assertEqual(narrative.polish("약 85,000원과 약 3.4억 원은 그대로입니다."), "약 85,000원과 약 3.4억 원은 그대로입니다.")
        # Natural Korean (report design §34): a double passive and a dash are fixed in the same pass.
        self.assertEqual(narrative.polish("월 660,016원이 남는다고 판단되어집니다 — 참고하십시오."),
                         "월 약 66만 원이 남는다고 판단됩니다, 참고하십시오.")

    def test_internal_vocabulary_is_unusable_and_parentheses_are_limited(self):
        self.assertEqual(narrative.style_problem(["JSON 입력에서 owner_id를 partner로 한 레코드가 필요합니다."]), "internal-term")
        self.assertEqual(narrative.style_problem(["변동금리(설명) 대출과 LTV(비율)를 함께 봅니다."]), "parentheses")
        self.assertIsNone(narrative.style_problem(["변동금리(설명) 대출을 봅니다. LTV(비율)도 봅니다."]))
        # A category instead of the event is rewritten (user review 2026-10-18); the named event passes.
        self.assertEqual(narrative.style_problem(["나쁜 일이 겹치는 한 해를 현금으로 버티지 못합니다."]), "vague-term")
        # A principle is a sourced view, not law (user feedback 2026-10-20): a sentence calling a principle, standard
        # or limit violated is rewritten once, then removed; "계약 위반" and "계획과 어긋난 지출" are not that (review).
        self.assertEqual(narrative.style_problem(["삼성전자 비중은 한 종목 한도 원칙을 위반하고 있습니다."]), "law-tone")
        self.assertEqual(narrative.style_problem(["지금 비중은 우리 집 기준에 어긋나 있습니다."]), "law-tone")
        self.assertIsNone(narrative.style_problem(["임대인의 계약 위반이 있으면 보증금 반환을 청구할 수 있습니다."]))
        self.assertIsNone(narrative.style_problem(["계획과 어긋난 지출이 지난달 120만 원이었습니다."]))
        self.assertIsNone(narrative.style_problem(["버핏은 비전문가에게 지수펀드를 권하며, 지금 고객님의 여건에서는 "
                                                   "비중을 줄이는 판단이 합리적이라 봅니다."]))
        self.assertEqual(narrative.neutralize_law_tone("비중은 39%입니다. 이는 한 종목 한도 원칙을 위반합니다. 분기마다 줄이시길 권합니다."),
                         "비중은 39%입니다. 분기마다 줄이시길 권합니다.")
        self.assertEqual(narrative.neutralize_law_tone("한도 원칙에 어긋납니다."), "")
        from smith import adviser
        advice = {"recommendation": {"summary": "비중을 줄이십시오. 한 종목 한도 원칙을 위반하고 있습니다.", "rationale": "r"},
                  "alternatives": [{"name": "a", "pros": ["투자 기준에 어긋나는 상태를 고칩니다."], "cons": []}], "data_limitations": []}
        cleaned = adviser.without_law_tone(advice)
        self.assertEqual(cleaned["recommendation"]["summary"], "비중을 줄이십시오.")
        self.assertEqual(cleaned["alternatives"][0]["pros"], [])
        self.assertIn("원칙을 어겼다고 쓴 문장은 뺐습니다", cleaned["data_limitations"][0])
        self.assertEqual(adviser.without_law_tone({"data_limitations": [], "x": "그대로"})["data_limitations"], [])
        self.assertIsNone(narrative.style_problem(["금리 1.5%p 상승과 소득 12개월 중단이 함께 오면 2.7개월을 버팁니다."]))
        data = self.report("overview")
        payload = narrative.build_payload(data["view"], data, None)
        output = {"situation": {"text": "JSON 입력을 더 주십시오.", "refs": []}, "direction": {"text": "", "refs": []},
                  "portfolio": {"text": "", "refs": [], "principles": []}, "order": [], "proposal_notes": [],
                  "holdings": [], "insights": [], "watch": []}
        verified, dropped = narrative.verify(output, payload)
        self.assertEqual(dropped, ["situation:internal-term"])
        restored, memos = narrative.restore(verified, dropped, output)
        self.assertEqual((restored["situation"]["text"], memos), ("", {}))            # Never shown to the client.
        self.assertIn("자동 점검 메모", narrative.INTERNAL_TERMS)
        # Korean that reads as translated (report design §34) is checked after the numbers, rewritten once, and when
        # it stays, put back without a memo: readable, merely not as natural as it could be.
        output["situation"] = {"text": "현금 여유를 확보하기 위해서는 매도가 필요합니다.", "refs": []}
        output["watch"] = [{"item": "보증금 반환 일정", "why": "이 일정에 대해 준비가 필요합니다.", "refs": []}]
        verified, dropped = narrative.verify(output, payload)
        self.assertEqual(dropped, ["situation:unnatural-korean:기 위해서는", "watch[0]:unnatural-korean:에 대해"])
        self.assertEqual(narrative.describe(dropped[0].split(":", 1)[1])[:19], "reads as translated")
        restored, memos = narrative.restore(verified, dropped, output)
        self.assertEqual(restored["situation"]["text"], "현금 여유를 확보하기 위해서는 매도가 필요합니다.")
        self.assertEqual(memos, {})
        self.assertNotIn("memo", restored["watch"][0])
        output["situation"] = {"text": "현금 여유를 확보하기 위해서는 9.99억 원이 필요합니다.", "refs": []}
        self.assertEqual(narrative.verify(output, payload)[1][0][:36], "situation:ungrounded-number:9.99억 원"[:36])
        self.assertIn("No internal vocabulary", narrative.SYSTEM_PROMPT)
        self.assertIn("executive headline", narrative.SYSTEM_PROMPT)
        self.assertIn("reserve_swap", narrative.SYSTEM_PROMPT)
        self.assertNotIn("강윤석", narrative.SYSTEM_PROMPT)                            # No identifiers in a prompt.


class RenderingTests(Upgrade):
    def test_the_mail_leads_with_a_headline_and_keeps_system_notes_in_the_footer(self):
        data = self.report("overview")
        data["narrative"] = {"status": {"outcome": "success", "dropped": ["direction:no-source"]},
                             "situation": "주식의 쏠림을 풀면 비상금과 집중이 함께 해결됩니다. 지난주 시장은 조용했습니다. "
                                          "가계의 강점은 두 집의 순자산이고 병목은 한 종목입니다.",
                             "direction": "장기 방향은 그대로입니다.", "direction_memo": "출처가 확인되지 않은 외부 사실이 들어 있습니다.",
                             "situation_memo": "", "portfolio": "", "holdings": {}, "insights": [], "watch": []}
        page = render(data)[1]
        self.assertIn("주식의 쏠림을 풀면 비상금과 집중이 함께 해결됩니다.", page)
        self.assertLess(page.index("주식의 쏠림을 풀면"), page.index("지난주 시장은 조용했습니다"))
        # v3.0 (report design §18.1): caveats, input hints and the badge's reasons are not in the mail at all;
        # they are the report's system notes, kept for the e-mail answers.
        for text in ("자동 점검 메모", "입력: ", "owner_id", "상태 판정: ", "판정 사유는 맨 아래", "데이터 상태 및 시스템 노트",
                     " — 지금 실행을 권하는 제안이"):
            self.assertNotIn(text, page, text)
        notes = report_html.system_notes(data)
        self.assertTrue(any(n.startswith("자동 점검 메모 · 전략 방향: 출처가 확인되지 않은") for n in notes))
        self.assertTrue(any(n.startswith("입력 안내 · ") for n in notes))
        self.assertTrue(any(n.startswith("상태 판정: ") for n in notes))

    def test_themed_days_do_not_repeat_the_overview_tables(self):
        overview, markets, property_, life, rates = (render(self.report(k))[1]
                                                     for k in ("overview", "markets", "property", "life", "rates"))
        for text in ("목표와 일정", "앞으로 들어올 돈", "자산의 구성"):  # The composition is the hero bar.
            self.assertIn(text, overview, text)
        self.assertNotIn("목표와 일정", property_)
        self.assertIn("보증금 반환: 실제로 준비할 돈", property_)
        self.assertNotIn("앞으로 들어올 돈", life)
        self.assertIn("목표까지의 준비", life)
        self.assertIn("가구 통합", life)
        self.assertIn("시장 금리와 환율", markets)                                    # The compact macro view ...
        self.assertNotIn("금리·환율 변화에 노출된", markets)                           # ... without the exposures table,
        self.assertIn("거시 환경", rates)                                             # which stays on the rates day.
        self.assertTrue(all(len(page) < len(render(self.report("monday"))[1]) for page in (markets, property_, life, rates)))


if __name__ == "__main__":
    unittest.main()
