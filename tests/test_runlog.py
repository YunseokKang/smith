import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from smith import gmail, ledger, ops_alert, runlog

NOW = datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc)
CONFIG = {"app": {"timezone": "Asia/Seoul"}}


def at(days: float, message: str) -> tuple[datetime, str]:
    return NOW - timedelta(days=days), message


class FailingJobTests(unittest.TestCase):
    def test_a_streak_runs_back_to_the_last_success_and_alerts_after_three_days(self):
        lines = [at(6, "evernote sync: synced, 3 notes stored"), at(5, "evernote sync: error (not-signed-in); the stored copy"),
                 at(4, "evernote sync failed (PermissionError)"), at(3, "evernote sync: error (aside-failed)"),
                 at(1.8, "evernote sync: error (aside-failed)"), at(0.5, "evernote sync: partial, 3 notes stored"),
                 at(0.2, "fitbit sync: partial 30 day(s) (partial-exercise)")]
        found = {f["stream"]: f for f in runlog.failing(lines, now=NOW)}
        self.assertEqual((found["evernote"]["since"], found["evernote"]["count"], found["evernote"]["alert"]),
                         (NOW - timedelta(days=5), 5, True))
        self.assertFalse(found["fitbit"]["alert"])                       # Failing, but only since today.

    def test_not_failing(self):
        cases = {
            "recovered": [at(2, "evernote sync: error (aside-failed)"), at(1, "evernote sync: synced, 3 notes stored")],
            "old trouble, quiet since": [at(5, "keep sync: error (http-500)"), at(4, "keep sync: error (http-500)")],
            "a count of zero failures": [at(0.1, "Law watch: 10 read, 0 failed, 0 amendment(s) not yet reflected")],
            "a standing gap, not a failure": [at(0.1, "Dividend sync: 12 new point(s); SEC 배당 기간 불완전")],
            "mail answers are not a stream": [at(0.1, "Answering questions failed (network-error).")],
        }
        for name, lines in cases.items():
            with self.subTest(name):
                self.assertEqual(runlog.failing(lines, now=NOW), [])

    def test_a_preparation_that_succeeds_does_not_end_the_streak_of_a_send_that_fails(self):
        lines = [line for day in (4, 3, 2, 1, 0) for line in
                 (at(day + 0.2, "evening netflix picks prepared for 2026-12-01: success, 3 item(s)"),
                  at(day + 0.1, "evening 2026-12-01#evening: failed (http-400)"))]
        self.assertEqual([(f["stream"], f["count"], f["alert"]) for f in runlog.failing(lines, now=NOW)],
                         [("evening mail", 5, True)])

    def test_a_break_longer_than_the_gap_starts_a_new_streak(self):
        lines = [at(9, "Law watch: 0 read, 10 failed, 0 amendment(s) not yet reflected"), at(0.1, "Law watch crashed: OSError")]
        self.assertEqual([(f["count"], f["alert"]) for f in runlog.failing(lines, now=NOW)], [(1, False)])

    def test_reads_the_stamped_lines_and_counts_one_off_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "report-runs.log"
            log.write_text("2026-12-02T22:30:43Z Answering questions failed (http-400).\nnot a log line\n"
                           "2026-12-02T21:10:26Z Law watch: 10 read, 0 failed, 0 amendment(s) not yet reflected\n"
                           "2026-09-01T00:00:00Z run-due crashed: OSError\n", encoding="utf-8")
            lines = runlog.read(log, now=NOW)
        self.assertEqual(len(lines), 2)                                  # The malformed and the 3-month-old line are out.
        self.assertEqual(runlog.recent_errors(lines, now=NOW), ["Answering questions failed (http-400)."])


class OperatorNoteTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "smith.db"
        self.log = runlog.path(self.db)
        self.sent: list[dict] = []

    def write(self, *lines: tuple[datetime, str]) -> None:
        self.log.write_text("".join(f"{when:%Y-%m-%dT%H:%M:%SZ} {message}\n" for when, message in lines), encoding="utf-8")

    def publish(self, now: datetime = NOW, fail: gmail.MailError | None = None):
        def sender(credentials, **mail):
            if fail is not None:
                raise fail
            self.sent.append(mail)
            return "m1"
        return ops_alert.publish(self.db, CONFIG, now=now, recipient="client@example.com", credentials=("i", "s", "t"),
                                 sender=sender)

    def test_one_note_per_streak_and_week_and_none_for_a_short_streak(self):
        self.write(at(1, "evernote sync: error (not-signed-in)"), at(0.1, "evernote sync: error (not-signed-in)"))
        self.assertIsNone(self.publish())                                # One day: doctor warns, nobody is mailed.
        self.write(at(4, "evernote sync: error (not-signed-in)"), at(3, "evernote sync: error (not-signed-in)"),
                   at(2, "evernote sync: error (not-signed-in)"), at(1, "evernote sync: error (not-signed-in)"),
                   at(0.1, "evernote sync: error (not-signed-in)"))
        self.assertEqual(self.publish()["status"], "sent")
        self.assertIsNone(self.publish())                                # The next 15-minute run says nothing more.
        self.assertEqual(len(self.sent), 1)
        mail = self.sent[0]
        self.assertEqual(mail["recipient"], "client@example.com")
        self.assertIn("Evernote 노트 동기화", mail["subject"])
        self.assertIn("4일째", mail["text"])
        with closing(ledger.connect_read_only(self.db)) as conn:
            self.assertEqual([r["status"] for r in ledger.daily_runs(conn, product=ops_alert.PRODUCT)], ["sent"])
            self.assertEqual(ledger.daily_runs(conn), [])                # Never counted as a daily mail.

    def test_a_failure_older_than_the_log_window_is_still_one_note_a_week(self):
        # The streak's start moves a day every day once it is older than the window: the key must not follow it.
        days = [d + 0.1 for d in range(50)]
        self.write(*(at(d, "keep sync: error (http-500)") for d in reversed(days)))
        self.assertEqual(self.publish()["status"], "sent")
        later = NOW + timedelta(days=1)                                  # Thursday 3 to Friday 4 December: one ISO week.
        self.write(*((later - timedelta(days=d), "keep sync: error (http-500)") for d in reversed(days)))
        self.assertIsNone(self.publish(now=later))
        self.assertEqual(len(self.sent), 1)

    def test_a_refused_send_is_tried_again_and_no_log_means_no_note(self):
        self.assertIsNone(self.publish())                                # No log yet.
        self.write(*(at(d, "keep sync: error (http-500)") for d in (4, 3, 2, 1, 0.1)))
        failed = self.publish(fail=gmail.MailError("http-500"))
        self.assertEqual((failed["status"], failed["error_code"]), ("failed", "http-500"))
        self.assertEqual(self.publish()["status"], "sent")


if __name__ == "__main__":
    unittest.main()
