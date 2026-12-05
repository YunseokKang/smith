import json
import unittest
from datetime import date, datetime, timezone

from smith import daily, daily_html, deadlines, ledger
from smith.importer import parse_import
from smith.payload import load_view

AT = datetime(2026, 10, 5, tzinfo=timezone.utc)


def rec(record_id, kind, owner="self", **fields):
    return {"id": record_id, "kind": kind, "owner_id": owner, "effective_at": AT.isoformat(), "revision": 1,
            "status": "active", **fields}


def loan(record_id, category, maturity, owner="self"):
    return rec(record_id, "liability", owner, category=category, currency="KRW", outstanding_principal="100000000",
               annual_rate="0.04", rate_type="variable", repayment_method="bullet", maturity=maturity)


def pension_account(record_id, owner):
    return rec(record_id, "asset", owner, category="fund", account_type="irp", currency="KRW", value="10000000",
               valuation_method="statement", liquidity="restricted")


def transfer(record_id, owner, target, monthly):
    return rec(record_id, "cashflow", owner, category="internal_transfer", direction="outflow", currency="KRW",
               amount=monthly, frequency="monthly", start_date="2026-01-01", target_record_id=target)


RECORDS = [
    loan("line", "credit_line", "2027-01-05"),
    loan("lease", "lease_deposit_obligation", "2027-08-31", owner="partner"),
    pension_account("irp-self", "self"),
    transfer("to-irp-self", "self", "irp-self", "300000"),        # 3.6M a year: room left under 9M.
    pension_account("irp-partner", "partner"),
    transfer("to-irp-partner", "partner", "irp-partner", "750000"),   # 9M a year: the room is closed.
]


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.conn = ledger.connect(":memory:")
        self.addCleanup(self.conn.close)
        doc = {"schema_version": 1, "import_id": "d1", "source": "manual", "mode": "patch", "as_of": AT.isoformat(),
               "owners": [{"id": "self"}, {"id": "partner"}], "records": RECORDS}
        ledger.apply_import(self.conn, parse_import(json.dumps(doc)), recorded_at=AT)
        self.view = load_view(self.conn, as_of=AT, known_at=AT)

    def lines(self, today):
        return [(d["label"], d["days"]) for d in deadlines.household(self.view, today, daily.AHEAD_DAYS)]

    def test_lines_show_inside_the_window_and_on_heads_up_days_only(self):
        cases = {
            # The year-end pension line runs through December, for the member whose room is open only.
            date(2026, 12, 5): [("연금계좌 세액공제 납입 마감", 26)],
            # 90 days before the credit line's maturity; the pension line is not yet in its window (or a heads-up day).
            date(2026, 10, 7): [("마이너스통장 만기", 90)],
            date(2026, 10, 8): [],
            date(2026, 12, 25): [("연금계좌 세액공제 납입 마감", 6), ("마이너스통장 만기", 11)],
            # The notice deadline is two months before the lease ends, clamped to June's last day.
            date(2027, 6, 20): [("전세 갱신 통지 마감 (배우자)", 10)],
            date(2027, 8, 31): [("전세 만기(보증금 반환) (배우자)", 0)],
            date(2027, 9, 1): [],
        }
        for today, expected in cases.items():
            with self.subTest(today=today):
                self.assertEqual(self.lines(today), expected)

    def test_a_line_says_what_to_decide_and_never_an_amount(self):
        found = deadlines.household(self.view, date(2026, 12, 25), daily.AHEAD_DAYS)
        self.assertEqual([d["note"] for d in found],
                         ["본인: 올해 공제 한도가 남아 있음(원장 기준)", "연장하면 금리·한도가 다시 정해짐"])
        self.assertNotRegex(str([(d["label"], d["note"]) for d in found]), r"\d|원\b")

    def test_unlinked_or_missing_payments_ask_for_a_check_instead_of_claiming_room(self):
        unlinked = dict(transfer("to-irp-x", "self", "irp-self", "750000"))
        del unlinked["target_record_id"]          # Optional in the contract: the payment cannot be counted.
        for records in ([pension_account("irp-self", "self"), unlinked], [pension_account("irp-self", "self")]):
            with self.subTest(records=len(records)):
                conn = ledger.connect(":memory:")
                self.addCleanup(conn.close)
                doc = {"schema_version": 1, "import_id": "d2", "source": "manual", "mode": "patch",
                       "as_of": AT.isoformat(), "owners": [{"id": "self"}], "records": records}
                ledger.apply_import(conn, parse_import(json.dumps(doc)), recorded_at=AT)
                found = deadlines.household(load_view(conn, as_of=AT, known_at=AT), date(2026, 12, 5), 14)
                self.assertEqual([d["note"] for d in found],
                                 ["본인: 올해 납입이 원장에 없거나 계좌와 이어지지 않아 남은 공제 한도를 알 수 없음, 확인 필요"])

    def test_month_arithmetic_clamps_to_the_month_end(self):
        self.assertEqual(deadlines._months_before(date(2027, 5, 31), 3), date(2027, 2, 28))
        self.assertEqual(deadlines._months_before(date(2027, 1, 15), 2), date(2026, 11, 15))


class DailyCardTests(unittest.TestCase):
    def assemble(self, **overrides):
        inputs = daily.Inputs(None, [], [], None, None, [], overrides.pop("failures", {}), **overrides)
        return daily.assemble(inputs, day=date(2026, 6, 20), tz="Asia/Seoul",
                              now=datetime(2026, 6, 19, 21, 0, tzinfo=timezone.utc), airways_sensitive=False)

    def test_ledger_lines_join_the_card_and_the_car_tax_follows_the_setting(self):
        line = {"date": date(2026, 6, 25), "label": "마이너스통장 만기", "days": 5, "note": "연장하면 금리·한도가 다시 정해짐"}
        data = self.assemble(deadlines=[line])
        self.assertEqual([f["label"] for f in data["finance_dates"]], ["마이너스통장 만기", "자동차세 1기분 납부 마감"])
        card = daily_html._finance(data)
        self.assertIn("마이너스통장 만기 · D-5 · 연장하면 금리·한도가 다시 정해짐", card)
        self.assertIn("날짜와 할 일만 적습니다", card)
        self.assertIn("원장에 적힌 날짜", card)
        self.assertNotIn("note", str(daily.payload(data)["finance_dates"]))   # The writer sees labels and dates only.
        self.assertEqual([f["label"] for f in self.assemble(owns_car=False)["finance_dates"]], [])
        self.assertEqual(len(self.assemble(owns_car=None)["finance_dates"]), 1)   # Unknown keeps the line.

    def test_an_unread_ledger_is_said_on_the_card(self):
        data = self.assemble(failures={"deadlines": "OperationalError"}, owns_car=False)
        self.assertEqual(data["finance_dates"], [])   # No other line that day: the card still says it.
        self.assertIn("원장을 읽지 못해", daily_html._finance(data))


if __name__ == "__main__":
    unittest.main()
