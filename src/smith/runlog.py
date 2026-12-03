"""The run log read as health: which unattended job keeps failing, and since when.

Every scheduled job reports one line to `data/report-runs.log`. The personal-source syncs (Evernote, Keep, contacts,
Fitbit), the dividend sync and the law watch keep no ledger row, so that line is their only record: before this module
a sync could fail for weeks while `smith doctor` reported nothing (review 2026-12-03: Evernote, 27 days).

A job is failing when its latest line reports trouble, that line is recent, and the lines before it were trouble as well.
A job that reports nothing on a quiet success (Keep with no new archive) falls out of "failing" by itself once its last
trouble line is older than `GAP`, because a job that is still failing says so again at its next daily run.
"""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# (stream, the prefixes its lines start with). Mail answers are left out on purpose: they report failures only, so a
# streak cannot be told from a few transient errors, and a broken Gmail grant could not be mailed about anyway.
STREAMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("evernote", ("evernote sync",)),
    ("keep", ("keep sync",)),
    ("contacts", ("contacts sync",)),
    ("fitbit", ("fitbit sync",)),
    ("dividends", ("Dividend sync",)),
    ("law watch", ("Law watch",)),
    ("event check", ("Event check",)),
    ("spending", ("Spending sync",)),
    ("spending classify", ("Spending classify",)),
    ("official prices", ("Official prices",)),
    ("daily news", ("daily news",)),
    ("daily mail", ("daily 2", "Daily mail")),
    # One stream per job: a preparation that succeeds every evening must not end the streak of a send that fails
    # (Codex review 2026-12-03).
    ("evening mail", ("evening 2", "Evening mail")),
    ("evening talk", ("evening talk",)),
    ("evening picks", ("evening netflix",)),
    ("research", ("Research (",)),
    ("research ahead", ("Prepared research",)),
    ("narrative", ("Narrative (",)),
    ("backup", ("Backup ",)),
)
# "0 failed" is a count, not a failure (the law watch reports "10 read, 0 failed").
TROUBLE = re.compile(r"\b(?:error|failure|crashed|partial|skipped)\b|(?<!\b0 )\bfailed\b|실패")
GAP = timedelta(hours=36)            # A daily job that is still failing reports again within this.
ALERT_AFTER = timedelta(days=3)      # A streak this long needs the operator: `smith doctor` fails and one mail goes out.
KEEP = timedelta(days=45)            # Lines older than this are not read.
_STAMP = "%Y-%m-%dT%H:%M:%SZ"


def path(db: Path) -> Path:
    return db.parent / "report-runs.log"


def read(file: Path, *, now: datetime) -> list[tuple[datetime, str]]:
    """The log's (time, message) lines of the last `KEEP`, oldest first. Raises OSError when there is no log."""
    since, lines = now - KEEP, []
    for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            at = datetime.strptime(line[:20], _STAMP).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if at >= since:
            lines.append((at, line[21:]))
    return lines


def is_trouble(message: str) -> bool:
    return TROUBLE.search(message) is not None


def failing(lines: list[tuple[datetime, str]], *, now: datetime) -> list[dict[str, Any]]:
    """The jobs failing now, longest streak first: {"stream", "since", "latest_at", "count", "message", "alert"}.
    `since` is the first line of the unbroken run of trouble lines that ends at the job's latest line; `alert` says the
    run spans at least `ALERT_AFTER` (first to latest line, so one old line never alerts)."""
    found = []
    for stream, prefixes in STREAMS:
        own = [(at, message) for at, message in lines if message.startswith(prefixes)]
        if not own or not is_trouble(own[-1][1]) or now - own[-1][0] > GAP:
            continue
        first = len(own) - 1
        while first > 0 and is_trouble(own[first - 1][1]) and own[first][0] - own[first - 1][0] <= GAP:
            first -= 1
        since, (latest_at, message) = own[first][0], own[-1]
        found.append({"stream": stream, "since": since, "latest_at": latest_at, "count": len(own) - first,
                      "message": message[:160], "alert": latest_at - since >= ALERT_AFTER})
    return sorted(found, key=lambda f: f["since"])


def recent_errors(lines: list[tuple[datetime, str]], *, now: datetime, days: int = 3) -> list[str]:
    """Crash and failure lines of the last `days`, whatever job wrote them (the one-off errors no streak shows)."""
    since = now - timedelta(days=days)
    return [message for at, message in lines if at >= since and re.search(r"\bcrashed\b|(?<!\b0 )\bfailed\b", message)]
