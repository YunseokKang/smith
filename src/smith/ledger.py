"""SQLite ledger of append-only record revisions.

The state of a record at time T is chosen from its revisions that no correction has
superseded: the latest `effective_at` not after T wins, and ties go to the higher revision.
Filtering by `recorded_at` reproduces what the ledger knew at an earlier time.
"""
import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Any

from smith.announcements import Announcement
from smith.records import (
    QUOTE_METRIC, REFERENCE_FIELDS, Action, ChangeType, ImportBatch, ImportRejected, ImportResult, Kind, Observation,
    RecordInput, Status, StoredRevision, canonical_decimal,
)

logger = logging.getLogger(__name__)
_END_OF_TIME = datetime.max.replace(tzinfo=timezone.utc)

SCHEMA_VERSION = 24
_V1 = (
    """CREATE TABLE imports (
        import_id TEXT PRIMARY KEY,
        payload_sha256 TEXT NOT NULL,
        source TEXT NOT NULL,
        mode TEXT NOT NULL,
        as_of TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    """CREATE TABLE owners (
        owner_id TEXT PRIMARY KEY,
        first_import_id TEXT NOT NULL REFERENCES imports(import_id)
    )""",
    """CREATE TABLE record_revisions (
        record_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        kind TEXT NOT NULL,
        owner_id TEXT NOT NULL REFERENCES owners(owner_id),
        source TEXT NOT NULL,
        status TEXT NOT NULL,
        change_type TEXT NOT NULL,
        corrects_revision INTEGER,
        reason TEXT,
        effective_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        import_id TEXT NOT NULL REFERENCES imports(import_id),
        fields TEXT NOT NULL,
        PRIMARY KEY (record_id, revision)
    )""",
)
# Reference measurements kept out of net worth, such as broker buying power and FX rates.
_V2 = (
    """CREATE TABLE observations (
        import_id TEXT NOT NULL REFERENCES imports(import_id),
        subject TEXT NOT NULL,
        metric TEXT NOT NULL,
        currency TEXT NOT NULL,
        value TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        PRIMARY KEY (import_id, subject, metric, currency)
    )""",
)
# Every provider sync attempt, so a failed refresh is visible instead of silently leaving old data.
_V3 = (
    """CREATE TABLE sync_runs (
        source TEXT NOT NULL,
        attempted_at TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure')),
        error_code TEXT,
        import_id TEXT,
        PRIMARY KEY (source, attempted_at)
    )""",
)
# Macro evidence such as policy and market rates. A revised value is added as a new row, so an
# earlier report can be reproduced from what was known when it was made.
_V4 = (
    """CREATE TABLE evidence_points (
        provider TEXT NOT NULL,
        series_id TEXT NOT NULL,
        observed_on TEXT NOT NULL,
        value TEXT NOT NULL,
        published_on TEXT,
        retrieved_at TEXT NOT NULL,
        PRIMARY KEY (provider, series_id, observed_on, retrieved_at)
    )""",
)
# Official announcement metadata (untrusted external text). A changed title or publication time is
# added as a new version, so both the current metadata and an earlier view can be read.
_V5 = (
    """CREATE TABLE announcements (
        feed_id TEXT NOT NULL,
        link TEXT NOT NULL,
        title TEXT NOT NULL,
        published_at TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        PRIMARY KEY (feed_id, link, retrieved_at)
    )""",
)
# Each advice run with the exact sanitized payload, prompt version and model, so advice can be traced
# to the data, assumptions and evidence it was based on.
_V6 = (
    """CREATE TABLE advice_runs (
        run_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        use_case TEXT NOT NULL,
        question TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        payload TEXT NOT NULL,
        prompt_version TEXT NOT NULL,
        model TEXT NOT NULL,
        cost_usd TEXT,
        outcome TEXT NOT NULL,
        error_code TEXT,
        advice TEXT
    )""",
)
# Report publication: one row per scheduled slot (unique) or manual send. A slot is claimed before
# sending, so a crash or lost response can never lead to a second automatic send of the same slot.
_V7 = (
    """CREATE TABLE report_runs (
        report_id TEXT PRIMARY KEY,
        slot TEXT,
        kind TEXT NOT NULL,
        trigger TEXT NOT NULL CHECK (trigger IN ('scheduled', 'manual')),
        created_at TEXT NOT NULL,
        as_of TEXT NOT NULL,
        baseline TEXT,
        missed_slots TEXT NOT NULL,
        subject TEXT,
        html_sha256 TEXT,
        status TEXT NOT NULL CHECK (status IN ('sending', 'sent', 'failed', 'unknown', 'merged')),
        attempts INTEGER NOT NULL,
        message_id TEXT,
        error_code TEXT,
        finished_at TEXT
    )""",
    "CREATE UNIQUE INDEX report_runs_slot ON report_runs(slot) WHERE slot IS NOT NULL",
)
# Split the claimed run into `building` (no mail request yet: safe to retry after a lease expires) and
# `sending` (request started: an interrupted run becomes unknown and is never resent automatically).
_REPORT_COLUMNS = ("report_id, slot, kind, trigger, created_at, as_of, baseline, missed_slots, subject, html_sha256, "
                   "status, attempts, message_id, error_code, finished_at")
_V8 = (
    """CREATE TABLE report_runs_v8 (
        report_id TEXT PRIMARY KEY,
        slot TEXT,
        kind TEXT NOT NULL,
        trigger TEXT NOT NULL CHECK (trigger IN ('scheduled', 'manual')),
        created_at TEXT NOT NULL,
        as_of TEXT NOT NULL,
        baseline TEXT,
        missed_slots TEXT NOT NULL,
        subject TEXT,
        html_sha256 TEXT,
        status TEXT NOT NULL CHECK (status IN ('building', 'sending', 'sent', 'failed', 'unknown', 'merged')),
        attempts INTEGER NOT NULL,
        message_id TEXT,
        error_code TEXT,
        finished_at TEXT,
        send_started_at TEXT
    )""",
    f"INSERT INTO report_runs_v8 ({_REPORT_COLUMNS}) SELECT {_REPORT_COLUMNS} FROM report_runs",
    "DROP TABLE report_runs",
    "ALTER TABLE report_runs_v8 RENAME TO report_runs",
    "CREATE UNIQUE INDEX report_runs_slot ON report_runs(slot) WHERE slot IS NOT NULL",
)
# Research briefs (web findings gathered without household data) and the proposal follow-up log.
_V9 = (
    """CREATE TABLE research_briefs (
        brief_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        topics TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure')),
        error_code TEXT,
        model TEXT,
        cost_usd TEXT,
        brief TEXT
    )""",
    """CREATE TABLE proposal_log (
        key TEXT PRIMARY KEY,
        fingerprint TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('open', 'accepted', 'declined', 'done')),
        first_shown_at TEXT NOT NULL,
        last_shown_at TEXT NOT NULL,
        last_report_id TEXT NOT NULL,
        times_shown INTEGER NOT NULL,
        decided_at TEXT,
        note TEXT
    )""",
)
# Proposal history: an instance per (rule, identity) with the figures it was raised on, and an
# append-only event log (shown, decisions, supersession). Replaces the overwrite-in-place proposal_log.
_V10 = (
    """CREATE TABLE proposal_instances (
        instance_id TEXT PRIMARY KEY,
        key TEXT NOT NULL,
        identity TEXT NOT NULL,
        figures TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('open', 'accepted', 'declined', 'done', 'superseded')),
        created_at TEXT NOT NULL,
        status_at TEXT NOT NULL,
        times_shown INTEGER NOT NULL,
        last_shown_at TEXT,
        last_report_id TEXT
    )""",
    """CREATE TABLE proposal_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        instance_id TEXT NOT NULL REFERENCES proposal_instances(instance_id),
        at TEXT NOT NULL,
        event TEXT NOT NULL CHECK (event IN ('shown', 'accepted', 'declined', 'done', 'superseded')),
        report_id TEXT,
        figures TEXT,
        note TEXT
    )""",
    # Earlier rows carry no figures, so the next report raises them again as new instances.
    """INSERT INTO proposal_instances SELECT 'legacy-' || key, key, key, '{}', status, first_shown_at,
        COALESCE(decided_at, last_shown_at), times_shown, last_shown_at, last_report_id FROM proposal_log""",
    """INSERT INTO proposal_events (instance_id, at, event, report_id, figures, note)
        SELECT 'legacy-' || key, last_shown_at, 'shown', last_report_id, NULL, note FROM proposal_log""",
    "DROP TABLE proposal_log",
)
# Official apartment transactions (MOLIT) matched to a property record by complex and floor area.
# Only records of the same complex and size are kept; building and unit numbers are never stored.
_V11 = (
    """CREATE TABLE property_deals (
        property_ref TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('trade', 'rent')),
        deal_date TEXT NOT NULL,
        area TEXT NOT NULL,
        price TEXT NOT NULL,
        monthly_rent TEXT NOT NULL,
        floor TEXT NOT NULL,
        contract_type TEXT,
        cancelled INTEGER NOT NULL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (property_ref, kind, deal_date, area, price, monthly_rent, floor)
    )""",
)
# Questions the client sent as replies to report e-mails (FR-18). A question is claimed before its
# answer is sent, so it is never answered twice; an interrupted or uncertain answer is not retried.
_V12 = (
    """CREATE TABLE mail_questions (
        message_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        report_id TEXT,
        received_at TEXT NOT NULL,
        claimed_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('answering', 'answered', 'failed', 'unknown', 'skipped')),
        answer_message_id TEXT,
        error_code TEXT,
        finished_at TEXT
    )""",
)
# property_deals: identical deals (no building number is kept) are counted instead of merged, and a sync
# replaces whole months so withdrawn or corrected records disappear. mail_questions: a sending state and
# attempts, so clean failures are retried and interrupted runs are recovered like reports.
_V13 = (
    """CREATE TABLE property_deals_v13 (
        property_ref TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('trade', 'rent')),
        month TEXT NOT NULL,
        deal_date TEXT NOT NULL,
        area TEXT NOT NULL,
        price TEXT NOT NULL,
        monthly_rent TEXT NOT NULL,
        floor TEXT NOT NULL,
        contract_type TEXT,
        active_count INTEGER NOT NULL,
        cancelled_count INTEGER NOT NULL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (property_ref, kind, deal_date, area, price, monthly_rent, floor)
    )""",
    """INSERT INTO property_deals_v13 SELECT property_ref, kind, substr(replace(deal_date, '-', ''), 1, 6), deal_date,
        area, price, monthly_rent, floor, contract_type, 1 - cancelled, cancelled, fetched_at FROM property_deals""",
    "DROP TABLE property_deals",
    "ALTER TABLE property_deals_v13 RENAME TO property_deals",
    """CREATE TABLE mail_questions_v13 (
        message_id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        report_id TEXT,
        received_at TEXT NOT NULL,
        claimed_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('answering', 'sending', 'answered', 'failed', 'unknown', 'skipped')),
        attempts INTEGER NOT NULL,
        answer_message_id TEXT,
        error_code TEXT,
        finished_at TEXT,
        sending_at TEXT
    )""",
    """INSERT INTO mail_questions_v13 SELECT message_id, thread_id, report_id, received_at, claimed_at, status, 1,
        answer_message_id, error_code, finished_at, NULL FROM mail_questions""",
    "DROP TABLE mail_questions",
    "ALTER TABLE mail_questions_v13 RENAME TO mail_questions",
)
# Report lineage: the ledger time, research brief, audited model runs, config, code and canonical data
# a report was built from, so "why did Smith say this" can be reconstructed and questions answered
# against the report they reply to.
_LINEAGE_COLUMNS = ("known_at", "brief_id", "advice_run_ids", "config_sha256", "code_version", "data_sha256")
_V14 = tuple(f"ALTER TABLE report_runs ADD COLUMN {column} TEXT" for column in _LINEAGE_COLUMNS)
# The report schedule in force (weekdays, time, timezone), so a schedule edit is noticed and starts from
# the moment it is seen instead of turning slots it never had into missed reports.
_V15 = (
    """CREATE TABLE schedule_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        fingerprint TEXT NOT NULL,
        since TEXT NOT NULL
    )""",
)
# The text of each e-mail question (identifiers masked, as sent to the model) and of the answer Smith sent,
# so a follow-up in the same thread is answered with the conversation so far. Answers sent before this
# version are filled from their audited model runs only when the claim time identifies one question on
# both sides: every question of one poll shares its claim time, a question claimed with an answered one
# may have its own (successful) model run, and a retried question leaves its earlier runs behind at the
# old time. Skipped messages never have a run. The production ledger was checked after the fact
# (2026-10-07): every row it filled met this stricter rule.
_V16 = (
    "ALTER TABLE mail_questions ADD COLUMN question_text TEXT",
    "ALTER TABLE mail_questions ADD COLUMN answer_text TEXT",
    """UPDATE mail_questions SET
        question_text = (SELECT json_extract(a.payload, '$.client_question') FROM advice_runs a
                         WHERE a.use_case = 'mail-answer' AND a.created_at = mail_questions.claimed_at
                         ORDER BY a.rowid DESC LIMIT 1),
        answer_text = (SELECT json_extract(a.advice, '$.answer.text') FROM advice_runs a
                       WHERE a.use_case IN ('mail-answer', 'mail-answer-repair') AND a.outcome = 'success'
                       AND a.created_at = mail_questions.claimed_at ORDER BY a.rowid DESC LIMIT 1)
        WHERE status = 'answered'
        AND (SELECT count(*) FROM mail_questions m
             WHERE m.claimed_at = mail_questions.claimed_at AND m.status != 'skipped') = 1
        AND (SELECT count(DISTINCT json_extract(a.payload, '$.client_question')) FROM advice_runs a
             WHERE a.use_case = 'mail-answer' AND a.created_at = mail_questions.claimed_at) = 1""",
)
# Product reviews (report design §26): the candidates a product scout found, the independent checks, the
# critiques and the picks for a proposal that moves money. No household amounts or identifiers.
_V17 = (
    """CREATE TABLE product_reviews (
        review_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        product_class TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure')),
        error_code TEXT,
        model TEXT,
        cost_usd TEXT,
        review TEXT
    )""",
)
# Event notes (report design §29): one row per event (a rate decision, a day's move of the holdings) with its
# delivery state, and the checks that looked for events (a check's time bounds the next move measurement).
# Details hold the note's figures and research refs, never identifiers.
_V18 = (
    """CREATE TABLE event_notes (
        event_key TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        event_date TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'unknown', 'failed', 'skipped')),
        attempts INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        subject TEXT,
        message_id TEXT,
        error_code TEXT,
        details TEXT
    )""",
    """CREATE TABLE event_checks (
        checked_at TEXT PRIMARY KEY,
        reason TEXT NOT NULL,
        baseline TEXT NOT NULL,
        events TEXT NOT NULL
    )""",
)
# v19: the daily-routine mail (daily design §7): one run per local day (a manual send gets its own key), the same
# building/sending fence as reports and event notes, and the reminders each sent mail carried so a reminder from a
# morning whose mail never went out rides along once and never twice.
_V19 = (
    """CREATE TABLE daily_runs (
        run_key TEXT PRIMARY KEY,
        day TEXT NOT NULL,
        run_id TEXT NOT NULL,
        trigger TEXT NOT NULL CHECK (trigger IN ('scheduled', 'manual')),
        status TEXT NOT NULL CHECK (status IN ('building', 'sending', 'sent', 'failed', 'unknown', 'skipped')),
        attempts INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT,
        subject TEXT,
        html_sha256 TEXT,
        message_id TEXT,
        error_code TEXT
    )""",
    "CREATE INDEX daily_runs_day ON daily_runs (day)",
    """CREATE TABLE daily_reminders (
        reminder_key TEXT PRIMARY KEY,
        shown_on TEXT NOT NULL,
        run_id TEXT NOT NULL
    )""",
)
# v20: what each daily mail contained when it was sent (the model's input and the prose), so a reply to that mail is
# answered from that mail and not from a fresh lookup that may have moved on (user decision 2026-10-25). Kept a year.
_V20 = (
    """CREATE TABLE daily_snapshots (
        run_key TEXT PRIMARY KEY,
        day TEXT NOT NULL,
        created_at TEXT NOT NULL,
        snapshot TEXT NOT NULL
    )""",
)
# v21: the weekly health letter (health design §9) shares the daily-mail run table and snapshots; `product` tells the
# two apart (a reply is routed by it), and the run key of a health letter is "health:<ISO week>".
_V21 = ("ALTER TABLE daily_runs ADD COLUMN product TEXT NOT NULL DEFAULT 'daily'",)
# v22: a counsel thread (FR-49) starts with the client's own mail, not one Smith sent, so the question row carries its
# product: `counsel_threads` finds those threads again for the replies that continue them.
_V22 = ("ALTER TABLE mail_questions ADD COLUMN product TEXT NOT NULL DEFAULT 'report'",)
# v23: which official deals are new since a letter (FR-64). `property_deals` is replaced month by month on every sync
# and keeps no trace of when a deal first appeared, so each sync also writes what it saw for the first time: one row
# per increase in a deal's filings (`reported`) or cancellations (`cancelled`). The sums per deal are the most ever
# seen, so a record that drops out of one answer and comes back is not news twice. `baseline` rows are what was
# already there when a complex was first read (or a month older than any read before): never news.
# `property_deal_coverage` is the oldest month ever read per complex, which tells the two apart even for a complex
# with no deal at all. Deals stored before this version are the baseline.
_V23 = (
    """CREATE TABLE property_deal_sightings (
        id INTEGER PRIMARY KEY,
        seen_at TEXT NOT NULL,
        property_ref TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('trade', 'rent')),
        deal_date TEXT NOT NULL,
        area TEXT NOT NULL,
        price TEXT NOT NULL,
        monthly_rent TEXT NOT NULL,
        floor TEXT NOT NULL,
        contract_type TEXT,
        reported INTEGER NOT NULL,
        cancelled INTEGER NOT NULL,
        baseline INTEGER NOT NULL
    )""",
    "CREATE INDEX property_deal_sightings_seen ON property_deal_sightings (seen_at)",
    """CREATE TABLE property_deal_coverage (
        property_ref TEXT PRIMARY KEY,
        from_month TEXT NOT NULL
    )""",
    """INSERT INTO property_deal_sightings (seen_at, property_ref, kind, deal_date, area, price, monthly_rent, floor,
        contract_type, reported, cancelled, baseline)
        SELECT fetched_at, property_ref, kind, deal_date, area, price, monthly_rent, floor, contract_type,
        active_count + cancelled_count, cancelled_count, 1 FROM property_deals""",
    "INSERT INTO property_deal_coverage SELECT property_ref, min(month) FROM property_deals GROUP BY property_ref",
)
# v24: when each complex's baseline was taken (`since`), before which nothing can be called new: the first letter
# after v23 would have said "no new deal since the last letter" about days it had no way to see. A step of its own
# because the scheduled task (every 15 minutes, on the working tree) had already moved the ledger to v23 the evening
# it was written (2026-11-21). The baseline rows carry the time of the sync they came from.
_V24 = (
    "ALTER TABLE property_deal_coverage ADD COLUMN since TEXT",
    """UPDATE property_deal_coverage SET since = COALESCE(
        (SELECT max(seen_at) FROM property_deal_sightings AS s
         WHERE s.property_ref = property_deal_coverage.property_ref AND s.baseline = 1),
        (SELECT max(seen_at) FROM property_deal_sightings WHERE baseline = 1))""",
)
_MIGRATIONS = {1: _V1, 2: _V2, 3: _V3, 4: _V4, 5: _V5, 6: _V6, 7: _V7, 8: _V8, 9: _V9, 10: _V10, 11: _V11, 12: _V12,
               13: _V13, 14: _V14, 15: _V15, 16: _V16, 17: _V17, 18: _V18, 19: _V19, 20: _V20, 21: _V21, 22: _V22,
               23: _V23, 24: _V24}
_COLUMNS = ("record_id, revision, kind, owner_id, source, status, change_type, corrects_revision, "
            "reason, effective_at, recorded_at, import_id, fields")


class LedgerError(Exception):
    """The ledger file cannot be used by this version of Smith."""


def connect(path: Path | str) -> sqlite3.Connection:
    """Open a ledger in autocommit mode and create or check its schema. The caller closes it."""
    conn = sqlite3.connect(path, isolation_level=None, timeout=5)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        _migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def connect_read_only(path: Path | str) -> sqlite3.Connection:
    """Open an initialized ledger without creating, migrating or writing the file.

    An older schema is read through an in-memory copy migrated to the current version.
    """
    return _read_view(path, empty_ok=False)


def connect_for_planning(path: Path | str) -> sqlite3.Connection:
    """Open a connection for a dry run that never modifies the file at `path`.

    A missing or uninitialized (schema 0) file is planned against an empty in-memory ledger.
    """
    if not Path(path).exists():
        return connect(":memory:")
    return _read_view(path, empty_ok=True)


def _read_view(path: Path | str, *, empty_ok: bool) -> sqlite3.Connection:
    conn, version = _open_read_only(path)
    if version == SCHEMA_VERSION:
        return conn
    try:
        if version > SCHEMA_VERSION or (version == 0 and not empty_ok):
            raise LedgerError(f"ledger schema {version} is not readable by schema {SCHEMA_VERSION}")
        memory = sqlite3.connect(":memory:", isolation_level=None)
        conn.backup(memory)
    finally:
        conn.close()
    try:
        memory.execute("PRAGMA foreign_keys = ON")
        _migrate(memory)
    except BaseException:
        memory.close()
        raise
    return memory


def _open_read_only(path: Path | str) -> tuple[sqlite3.Connection, int]:
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=5)
    try:
        return conn, conn.execute("PRAGMA user_version").fetchone()[0]
    except BaseException:
        conn.close()
        raise


def _migrate(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise LedgerError(f"ledger schema {version} is newer than supported {SCHEMA_VERSION}")
        for step in range(version + 1, SCHEMA_VERSION + 1):
            for statement in _MIGRATIONS[step]:
                conn.execute(statement)
        if version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def apply_import(conn: sqlite3.Connection, batch: ImportBatch, *, recorded_at: datetime,
                 dry_run: bool = False, close_missing: bool = False) -> ImportResult:
    """Apply a batch atomically, or plan it without writing when `dry_run` is set.

    In snapshot mode, active records of the same source and owners that are absent from the
    batch are closed only when `close_missing` is set; otherwise the batch is rejected.

    Raises:
        ImportRejected: the batch conflicts with stored revisions; nothing is written.
    """
    # A dry run only reads, so it must also work on a read-only connection.
    conn.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
    try:
        result = _apply(conn, batch, recorded_at, dry_run, close_missing)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("ROLLBACK" if dry_run else "COMMIT")
    if result.outcome == "applied":
        logger.info("Import applied: import_id=%s revisions=%d", batch.import_id,
                    sum(action is not Action.UNCHANGED for _, _, action in result.actions))
    return result


def _apply(conn: sqlite3.Connection, batch: ImportBatch, recorded_at: datetime,
           dry_run: bool, close_missing: bool) -> ImportResult:
    stored = conn.execute("SELECT payload_sha256 FROM imports WHERE import_id = ?",
                          (batch.import_id,)).fetchone()
    if stored is not None:
        if stored[0] == batch.payload_sha256:
            return ImportResult(batch.import_id, "already_imported", ())
        raise ImportRejected([f"import_id: {batch.import_id} was already imported with different "
                              "content; use a new import_id"])
    problems: list[str] = []
    if batch.as_of > recorded_at:
        problems.append("as_of: must not be in the future")
    snapshot = batch.mode == "snapshot"
    records = _resolve_snapshot(conn, batch, close_missing, problems) if snapshot else list(batch.records)
    planned: list[tuple[RecordInput, Action]] = []
    batch_kinds = {record.record_id: record.kind for record in records}
    for index, record in enumerate(records):
        path = f"records[{index}]"
        action = _plan(record, batch.source, _revisions(conn, record.record_id), path, problems,
                       allow_reopen=snapshot)
        if action is not None:
            planned.append((record, action))
        _check_references(conn, record, batch_kinds, path, problems)
    if problems:
        raise ImportRejected(problems)
    if not dry_run:
        _write(conn, batch, planned, recorded_at)
    actions = tuple((record.record_id, record.revision, action) for record, action in planned)
    return ImportResult(batch.import_id, "dry_run" if dry_run else "applied", actions)


def _resolve_snapshot(conn: sqlite3.Connection, batch: ImportBatch, close_missing: bool,
                      problems: list[str]) -> list[RecordInput]:
    """Number snapshot records against the ledger and add closures for records the source no longer reports.

    A record whose fields match its latest active revision is passed through unchanged, so a
    repeated snapshot adds no revisions.
    """
    records = []
    for record in batch.records:
        history = _revisions(conn, record.record_id)
        latest = history[-1].record if history else None
        if latest is not None and latest.status is Status.ACTIVE and latest.fields == record.fields:
            records.append(latest)
        else:
            records.append(replace(record, revision=latest.revision + 1 if latest else 1))
    reported = {record.record_id for record in batch.records}
    placeholders = ", ".join("?" * len(batch.owner_ids))
    scope = conn.execute(f"SELECT DISTINCT record_id FROM record_revisions WHERE source = ? "
                         f"AND owner_id IN ({placeholders}) ORDER BY record_id",
                         (batch.source, *batch.owner_ids)).fetchall()
    missing = []
    for (record_id,) in scope:
        history = _revisions(conn, record_id)
        if record_id in reported or _state_at(history, _END_OF_TIME).record.status is Status.CLOSED:
            continue
        latest = history[-1].record
        missing.append(RecordInput(record_id, latest.kind, latest.owner_id, batch.as_of, latest.revision + 1,
                                   Status.CLOSED, ChangeType.UPDATE, None, None, {}))
    if missing and not close_missing:
        problems.append(f"snapshot: {len(missing)} active record(s) are missing from this snapshot "
                        f"({', '.join(r.record_id for r in missing)}); close them explicitly to continue")
    return records + missing


def _plan(record: RecordInput, source: str, history: list[StoredRevision], path: str,
          problems: list[str], *, allow_reopen: bool = False) -> Action | None:
    if not history:
        if record.revision != 1:
            problems.append(f"{path}.revision: a new record must start at revision 1")
            return None
        return Action.CREATED
    first, latest = history[0], history[-1].record
    if (record.kind, record.owner_id, source) != (first.record.kind, first.record.owner_id, first.source):
        problems.append(f"{path}: kind, owner_id and source of {record.record_id} cannot change; "
                        "close it and create a new record instead")
        return None
    if record.revision == latest.revision:
        if record == latest:
            return Action.UNCHANGED
        problems.append(f"{path}.revision: revision {latest.revision} of {record.record_id} already exists "
                        f"with different content; use revision {latest.revision + 1}")
        return None
    if record.revision != latest.revision + 1:
        problems.append(f"{path}.revision: expected {latest.revision + 1} for {record.record_id}, "
                        f"got {record.revision}")
        return None
    if record.change_type is ChangeType.CORRECTION:
        return _plan_correction(record, history, path, problems)
    # Real changes move forward in time from the record's current state; past errors are corrections.
    # A provider snapshot may report a closed position again (for example, a stock bought back).
    current = _state_at(history, _END_OF_TIME)
    if current.record.status is Status.CLOSED and not allow_reopen:
        problems.append(f"{path}: {record.record_id} is closed; only corrections are allowed "
                        "(use a new record id to reopen)")
        return None
    if record.effective_at <= current.record.effective_at:
        problems.append(f"{path}.effective_at: must be later than {current.record.effective_at.isoformat()} "
                        f"(revision {current.record.revision}); use a correction to fix past values")
        return None
    return Action.CLOSED if record.status is Status.CLOSED else Action.UPDATED


def _plan_correction(record: RecordInput, history: list[StoredRevision], path: str,
                     problems: list[str]) -> Action | None:
    """A correction replaces its target for the target's own period, so it keeps the target's time."""
    if record.corrects_revision in {r.record.corrects_revision for r in history}:
        problems.append(f"{path}.corrects_revision: revision {record.corrects_revision} was already "
                        "corrected; correct the latest correction instead")
        return None
    target = history[record.corrects_revision - 1].record  # Revisions are contiguous from 1.
    if record.effective_at != target.effective_at:
        problems.append(f"{path}.effective_at: a correction must keep the effective_at of revision "
                        f"{target.revision} ({target.effective_at.isoformat()})")
        return None
    return Action.CORRECTED


def _check_references(conn: sqlite3.Connection, record: RecordInput, batch_kinds: dict[str, Kind],
                      path: str, problems: list[str]) -> None:
    for field, expected in REFERENCE_FIELDS.items():
        target = record.fields.get(field)
        if target is None:
            continue
        row = conn.execute("SELECT kind FROM record_revisions WHERE record_id = ? LIMIT 1", (target,)).fetchone()
        kind = batch_kinds.get(target) or (Kind(row[0]) if row else None)
        if kind is not expected:
            problems.append(f"{path}.{field}: must reference an existing {expected} record")


def _write(conn: sqlite3.Connection, batch: ImportBatch, planned: list[tuple[RecordInput, Action]],
           recorded_at: datetime) -> None:
    now = _db_time(recorded_at)
    conn.execute("INSERT INTO imports VALUES (?, ?, ?, ?, ?, ?)",
                 (batch.import_id, batch.payload_sha256, batch.source, batch.mode, _db_time(batch.as_of), now))
    conn.executemany("INSERT OR IGNORE INTO owners VALUES (?, ?)",
                     [(owner_id, batch.import_id) for owner_id in batch.owner_ids])
    conn.executemany(
        f"INSERT INTO record_revisions ({_COLUMNS}) VALUES ({', '.join('?' * 13)})",
        [(r.record_id, r.revision, r.kind, r.owner_id, batch.source, r.status, r.change_type,
          r.corrects_revision, r.reason, _db_time(r.effective_at), now, batch.import_id,
          json.dumps(r.fields, sort_keys=True, ensure_ascii=False))
         for r, action in planned if action is not Action.UNCHANGED],
    )
    conn.executemany("INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?)",
                     [(batch.import_id, o.subject, o.metric, o.currency, o.value, _db_time(o.observed_at))
                      for o in batch.observations])


def record_sync_run(conn: sqlite3.Connection, *, source: str, attempted_at: datetime, outcome: str,
                    error_code: str | None = None, import_id: str | None = None) -> None:
    """Persist one sync attempt. `error_code` is a short provider or Smith code, never a message."""
    conn.execute("INSERT INTO sync_runs VALUES (?, ?, ?, ?, ?)",
                 (source, _db_time(attempted_at), outcome, error_code, import_id))


def sync_status(conn: sqlite3.Connection, *, known_at: datetime) -> dict[str, dict[str, Any]]:
    """Return, per source, the last successful and last failed attempt recorded by `known_at`."""
    rows = conn.execute("SELECT source, attempted_at, outcome, error_code FROM sync_runs "
                        "WHERE attempted_at <= ? ORDER BY attempted_at", (_db_time(known_at),)).fetchall()
    status: dict[str, dict[str, Any]] = {}
    for source, attempted_at, outcome, error_code in rows:
        entry = status.setdefault(source, {"last_success": None, "last_failure": None, "last_error": None})
        if outcome == "success":
            entry["last_success"] = datetime.fromisoformat(attempted_at)
        else:
            entry["last_failure"], entry["last_error"] = datetime.fromisoformat(attempted_at), error_code
    return status


def store_evidence(conn: sqlite3.Connection, points: list[tuple[str, str, date, str, date | None]], *,
                   retrieved_at: datetime) -> int:
    """Store (provider, series_id, observed_on, value, published_on) points atomically and return how
    many were new. A point whose latest stored value is unchanged is skipped."""
    # Read, compare and insert under one write lock so concurrent syncs cannot both add a value.
    conn.execute("BEGIN IMMEDIATE")
    try:
        known = load_evidence(conn, known_at=_END_OF_TIME)
        rows = [(provider, series_id, observed_on.isoformat(), value,
                 published_on.isoformat() if published_on else None, _db_time(retrieved_at))
                for provider, series_id, observed_on, value, published_on in points
                if known.get((provider, series_id), {}).get(observed_on, (None,))[0] != value]
        conn.executemany("INSERT INTO evidence_points VALUES (?, ?, ?, ?, ?, ?)", rows)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return len(rows)


def load_evidence(conn: sqlite3.Connection, *,
                  known_at: datetime) -> dict[tuple[str, str], dict[date, tuple[str, date | None]]]:
    """Return {(provider, series_id): {observed_on: (value, published_on)}} as known at `known_at`."""
    rows = conn.execute("SELECT provider, series_id, observed_on, value, published_on FROM evidence_points "
                        "WHERE retrieved_at <= ? ORDER BY retrieved_at", (_db_time(known_at),)).fetchall()
    series: dict[tuple[str, str], dict[date, tuple[str, date | None]]] = {}
    for provider, series_id, observed_on, value, published_on in rows:
        series.setdefault((provider, series_id), {})[date.fromisoformat(observed_on)] = (
            value, date.fromisoformat(published_on) if published_on else None)
    return series


def store_announcements(conn: sqlite3.Connection, items: list[Announcement], *, retrieved_at: datetime) -> int:
    """Store new announcements and changed metadata as new versions; return how many were added."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        latest = {(a.feed_id, a.link): a for a in _announcement_versions(conn, _END_OF_TIME)}
        rows = [(a.feed_id, a.link, a.title, _db_time(a.published_at), _db_time(retrieved_at))
                for a in items if latest.get((a.feed_id, a.link)) != a]
        conn.executemany("INSERT INTO announcements VALUES (?, ?, ?, ?, ?)", rows)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return len(rows)


def load_announcements(conn: sqlite3.Connection, *, since: datetime, until: datetime,
                       known_at: datetime) -> list[Announcement]:
    """Latest known version of each announcement published in [since, until], newest first."""
    current = [a for a in _announcement_versions(conn, known_at) if since <= a.published_at <= until]
    return sorted(current, key=lambda a: a.published_at, reverse=True)


def _announcement_versions(conn: sqlite3.Connection, known_at: datetime) -> list[Announcement]:
    rows = conn.execute("SELECT feed_id, link, title, published_at FROM announcements WHERE retrieved_at <= ? "
                        "ORDER BY retrieved_at", (_db_time(known_at),)).fetchall()
    latest = {(feed_id, link): Announcement(feed_id, link, title, datetime.fromisoformat(published_at))
              for feed_id, link, title, published_at in rows}
    return list(latest.values())


@contextmanager
def snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """Hold one read transaction so several queries see the same ledger state. Nested use is a no-op."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.execute("ROLLBACK")


def record_advice_run(conn: sqlite3.Connection, *, run_id: str, created_at: datetime, use_case: str,
                      question: str, payload: str, prompt_version: str, model: str, cost_usd: str | None,
                      outcome: str, error_code: str | None = None, advice: str | None = None) -> None:
    """Persist one advice attempt; the payload is the sanitized text that was (or would have been) sent."""
    conn.execute("INSERT INTO advice_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (run_id, _db_time(created_at), use_case, question,
                  hashlib.sha256(payload.encode("utf-8")).hexdigest(), payload, prompt_version, model, cost_usd,
                  outcome, error_code, advice))


MAX_SEND_ATTEMPTS = 3
# A run still `building` or `sending` after this long was interrupted (crash, power, killed task).
REPORT_LEASE = timedelta(minutes=30)
# Final outcomes that settle the slots a run reported as missed: the message was or may have been delivered.
_DELIVERED = ("sent", "unknown")


def claim_report(conn: sqlite3.Connection, *, report_id: str, slot: datetime | None, kind: str, trigger: str,
                 created_at: datetime, as_of: datetime, baseline: datetime | None,
                 missed_slots: list[datetime]) -> bool:
    """Atomically claim a report run in the `building` state. Returns False when the slot was already
    sent, is in an unknown state, is in progress, or has used all attempts. Missed slots are only
    settled (merged) when this run is finished as sent or unknown."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = None
        if slot is not None:
            row = conn.execute("SELECT report_id, status, attempts FROM report_runs WHERE slot = ?",
                               (_db_time(slot),)).fetchone()
            if row is not None and (row[1] != "failed" or row[2] >= MAX_SEND_ATTEMPTS):
                conn.execute("ROLLBACK")
                return False
        missed = json.dumps([_db_time(m) for m in missed_slots])
        if row is not None:
            conn.execute("UPDATE report_runs SET report_id = ?, status = 'building', attempts = attempts + 1, "
                         "created_at = ?, as_of = ?, baseline = ?, missed_slots = ?, error_code = NULL, "
                         "finished_at = NULL, send_started_at = NULL WHERE slot = ?",
                         (report_id, _db_time(created_at), _db_time(as_of), _optional_time(baseline), missed,
                          _db_time(slot)))
        else:
            conn.execute(f"INSERT INTO report_runs ({_REPORT_COLUMNS}) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'building', 1, NULL, NULL, NULL)",
                         (report_id, _optional_time(slot), kind, trigger, _db_time(created_at), _db_time(as_of),
                          _optional_time(baseline), missed))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return True


def start_sending(conn: sqlite3.Connection, *, report_id: str, now: datetime, subject: str,
                  html_sha256: str) -> bool:
    """Mark the point after which the mail request may have reached Gmail. Committed before the request.

    Returns False when this run no longer holds its claim (its lease expired and it was recovered or
    the slot was claimed again by a newer run); the caller must then not send.
    """
    cursor = conn.execute("UPDATE report_runs SET status = 'sending', send_started_at = ?, subject = ?, "
                          "html_sha256 = ? WHERE report_id = ? AND status = 'building'",
                          (_db_time(now), subject, html_sha256, report_id))
    return cursor.rowcount == 1


def finish_report(conn: sqlite3.Connection, *, report_id: str, status: str, finished_at: datetime,
                  subject: str | None = None, html_sha256: str | None = None, message_id: str | None = None,
                  error_code: str | None = None, shown_proposals: list[dict[str, Any]] | None = None) -> None:
    """Record the final outcome. A delivered (or possibly delivered) run settles its missed slots and
    records the proposals it carried in the same transaction; after a clean failure nothing else changes."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("UPDATE report_runs SET status = ?, finished_at = ?, subject = COALESCE(?, subject), "
                     "html_sha256 = COALESCE(?, html_sha256), message_id = ?, error_code = ? WHERE report_id = ?",
                     (status, _db_time(finished_at), subject, html_sha256, message_id, error_code, report_id))
        if status in _DELIVERED:
            _settle_missed(conn, report_id, finished_at)
            _record_shown(conn, report_id, finished_at, shown_proposals or [])
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def recover_stale_reports(conn: sqlite3.Connection, *, now: datetime) -> list[dict[str, Any]]:
    """Close runs interrupted longer than REPORT_LEASE ago and return them.

    `building` had not contacted Gmail, so it becomes a retryable failure. `sending` may have been
    delivered, so it becomes unknown and is never resent automatically.
    """
    cutoff = _db_time(now - REPORT_LEASE)
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Rows migrated from v7 have no send_started_at; their claim time stands in for it.
        stale = conn.execute("SELECT report_id, slot, status FROM report_runs WHERE (status = 'building' AND "
                             "created_at < ?) OR (status = 'sending' AND COALESCE(send_started_at, created_at) < ?)",
                             (cutoff, cutoff)).fetchall()
        for report_id, _, status in stale:
            outcome, code = (("failed", "interrupted-before-send") if status == "building"
                             else ("unknown", "interrupted-during-send"))
            conn.execute("UPDATE report_runs SET status = ?, error_code = ?, finished_at = ? WHERE report_id = ?",
                         (outcome, code, _db_time(now), report_id))
            if outcome in _DELIVERED:
                _settle_missed(conn, report_id, now)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return [{"report_id": r, "slot": s, "was": status} for r, s, status in stale]


def _settle_missed(conn: sqlite3.Connection, report_id: str, now: datetime) -> None:
    row = conn.execute("SELECT kind, missed_slots FROM report_runs WHERE report_id = ?", (report_id,)).fetchone()
    if row is None:
        return
    kind, missed = row
    for slot in json.loads(missed):
        # A missed slot may be an earlier scheduled run that failed; it is covered by this report now.
        conn.execute("UPDATE report_runs SET status = 'merged', error_code = ?, finished_at = ? "
                     "WHERE slot = ? AND status = 'failed'", (f"merged-into:{report_id}", _db_time(now), slot))
        conn.execute(f"INSERT OR IGNORE INTO report_runs ({_REPORT_COLUMNS}) "
                     "VALUES (?, ?, ?, 'scheduled', ?, ?, NULL, '[]', NULL, NULL, 'merged', 0, NULL, ?, ?)",
                     (f"{report_id}-merged-{slot}", slot, kind, _db_time(now), _db_time(now),
                      f"merged-into:{report_id}", _db_time(now)))


def report_runs(conn: sqlite3.Connection, *, limit: int = 20) -> list[dict[str, Any]]:
    """Most recent report runs first."""
    columns = tuple(_REPORT_COLUMNS.split(", ")) + ("send_started_at",)
    rows = conn.execute(f"SELECT {', '.join(columns)} FROM report_runs ORDER BY created_at DESC, slot DESC LIMIT ?",
                        (limit,)).fetchall()
    return [dict(zip(columns, row)) for row in rows]


def unresolved_runs(conn: sqlite3.Connection, *, since: datetime | None) -> list[dict[str, Any]]:
    """Runs after the last sent report that may have been delivered (unknown), oldest first. Failed
    scheduled slots are not listed here: `delivery.due` reports them as missed and the next delivered
    report settles them."""
    floor = "" if since is None else _db_time(since)
    runs = [r for r in report_runs(conn, limit=1000) if r["created_at"] > floor and r["status"] == "unknown"]
    return sorted(runs, key=lambda r: r["created_at"])


def record_research(conn: sqlite3.Connection, *, brief_id: str, created_at: datetime, topics: list[dict[str, str]],
                    outcome: str, error_code: str | None = None, model: str | None = None, cost_usd: str | None = None,
                    brief: dict[str, Any] | None = None) -> None:
    """Store one research run. Topics and briefs never contain household amounts or identifiers."""
    conn.execute("INSERT INTO research_briefs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (brief_id, _db_time(created_at), json.dumps(topics, ensure_ascii=False), outcome, error_code, model,
                  cost_usd, None if brief is None else json.dumps(brief, ensure_ascii=False)))


def latest_research(conn: sqlite3.Connection, *, since: datetime,
                    topics: list[dict[str, str]] | None = None) -> dict[str, Any] | None:
    """The newest successful brief created at or after `since`; with `topics`, only one researched for
    exactly that topic set."""
    rows = conn.execute("SELECT brief_id, created_at, topics, model, brief FROM research_briefs WHERE outcome = "
                        "'success' AND created_at >= ? ORDER BY created_at DESC", (_db_time(since),)).fetchall()
    for row in rows:
        found = _brief(row)
        if topics is None or found["topics"] == topics:
            return found
    return None


def get_research(conn: sqlite3.Connection, brief_id: str) -> dict[str, Any] | None:
    """One successful brief by id (the brief a report is pinned to)."""
    row = conn.execute("SELECT brief_id, created_at, topics, model, brief FROM research_briefs WHERE brief_id = ? "
                       "AND outcome = 'success'", (brief_id,)).fetchone()
    return None if row is None else _brief(row)


def _brief(row: tuple) -> dict[str, Any]:
    brief_id, created_at, topics, model, brief = row
    return {"brief_id": brief_id, "created_at": datetime.fromisoformat(created_at), "topics": json.loads(topics),
            "model": model, "brief": json.loads(brief)}


def record_product_review(conn: sqlite3.Connection, *, review_id: str, created_at: datetime, product_class: str,
                          outcome: str, error_code: str | None = None, model: str | None = None,
                          cost_usd: str | None = None, review: dict[str, Any] | None = None) -> None:
    """Store one product review run (smith.picks). The review carries public product facts only."""
    conn.execute("INSERT INTO product_reviews VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (review_id, _db_time(created_at), product_class, outcome, error_code, model, cost_usd,
                  None if review is None else json.dumps(review, ensure_ascii=False)))


def last_product_review_failure(conn: sqlite3.Connection, product_class: str) -> datetime | None:
    """When the newest review of a product class failed, its time; None when there is none or it succeeded."""
    row = conn.execute("SELECT outcome, created_at FROM product_reviews WHERE product_class = ? ORDER BY created_at DESC "
                       "LIMIT 1", (product_class,)).fetchone()
    return datetime.fromisoformat(row[1]) if row is not None and row[0] == "failure" else None


def latest_product_review(conn: sqlite3.Connection, product_class: str, *, since: datetime,
                          until: datetime | None = None) -> dict[str, Any] | None:
    """The newest successful review of a product class created at or after `since` and, with `until`, at or
    before it (a report rebuilt as of a past time reads the review it had then)."""
    row = conn.execute("SELECT review_id, created_at, model, review FROM product_reviews WHERE product_class = ? AND "
                       "outcome = 'success' AND created_at >= ? AND created_at <= ? ORDER BY created_at DESC LIMIT 1",
                       (product_class, _db_time(since), _db_time(until) if until is not None else "9999")).fetchone()
    if row is None:
        return None
    review_id, created_at, model, review = row
    return {"review_id": review_id, "created_at": datetime.fromisoformat(created_at), "model": model,
            "review": json.loads(review)}


PROPOSAL_DECISIONS = ("accepted", "declined", "done")
_INSTANCE_COLUMNS = ("instance_id", "key", "identity", "figures", "status", "created_at", "status_at", "times_shown",
                     "last_shown_at", "last_report_id")


def active_proposals(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """The current (not superseded) instance per proposal identity, with its anchor figures."""
    rows = conn.execute(f"SELECT {', '.join(_INSTANCE_COLUMNS)} FROM proposal_instances WHERE status != 'superseded' "
                        "ORDER BY created_at").fetchall()
    found = {}
    for row in rows:
        item = dict(zip(_INSTANCE_COLUMNS, row))
        item["figures"] = json.loads(item["figures"])
        found[item["identity"]] = item
    return found


def proposal_events(conn: sqlite3.Connection, *, limit: int = 50) -> list[dict[str, Any]]:
    columns = ("event_id", "instance_id", "at", "event", "report_id", "note")
    rows = conn.execute(f"SELECT e.{', e.'.join(columns)}, i.key FROM proposal_events e JOIN proposal_instances i "
                        "USING (instance_id) ORDER BY e.event_id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(zip(columns + ("key",), row)) for row in rows]


def record_proposals_shown(conn: sqlite3.Connection, *, report_id: str, at: datetime, shown: list[dict[str, Any]]) -> None:
    """Record the proposals a mail outside report_runs carried (the spouse's letter, report design §42), in one
    transaction, with the same supersession rules as a report's."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        _record_shown(conn, report_id, at, shown)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _record_shown(conn: sqlite3.Connection, report_id: str, at: datetime, shown: list[dict[str, Any]]) -> None:
    """Inside the caller's transaction: a renewed proposal (new identity or materially changed figures)
    supersedes the previous instance and starts a new one; otherwise the instance is shown again."""
    active = active_proposals(conn)
    for proposal in shown:
        current = active.get(proposal["identity"])
        figures = json.dumps(proposal["figures"], ensure_ascii=False, sort_keys=True)
        if current is None or proposal["renewed"]:
            if current is not None:
                conn.execute("UPDATE proposal_instances SET status = 'superseded', status_at = ? WHERE instance_id = ?",
                             (_db_time(at), current["instance_id"]))
                conn.execute("INSERT INTO proposal_events (instance_id, at, event, report_id) VALUES (?, ?, "
                             "'superseded', ?)", (current["instance_id"], _db_time(at), report_id))
            instance_id = f"{report_id}-{proposal['key']}"
            conn.execute(f"INSERT INTO proposal_instances ({', '.join(_INSTANCE_COLUMNS)}) "
                         "VALUES (?, ?, ?, ?, 'open', ?, ?, 1, ?, ?)",
                         (instance_id, proposal["key"], proposal["identity"], figures, _db_time(at), _db_time(at),
                          _db_time(at), report_id))
        else:
            # The report showed the figures of the instance it was built on (`instance`, proposals.snapshot). If
            # another report renewed the proposal while this one was being built, this delivery belongs to that
            # earlier, now superseded instance: its card number stays there (an answer to the card is refused rather
            # than put on figures the client never saw) and the new instance is not counted as shown again (Codex
            # review 2026-11-19).
            built_on = proposal.get("instance")
            late = bool(built_on) and built_on != current["instance_id"] and conn.execute(
                "SELECT 1 FROM proposal_instances WHERE instance_id = ?", (built_on,)).fetchone() is not None
            instance_id = built_on if late else current["instance_id"]
            if not late:
                conn.execute("UPDATE proposal_instances SET times_shown = times_shown + 1, last_shown_at = ?, "
                             "last_report_id = ? WHERE instance_id = ?", (_db_time(at), report_id, instance_id))
        # The number on the proposal's card in that letter and a short label (proposals.snapshot): `asked_proposal`
        # reads them back when the client answers the card by its number (report design §45).
        note = f"{ASK_PREFIX}{int(proposal['ask'])} {str(proposal.get('label') or '')[:80]}" if proposal.get("ask") else None
        conn.execute("INSERT INTO proposal_events (instance_id, at, event, report_id, figures, note) VALUES (?, ?, 'shown', "
                     "?, ?, ?)", (instance_id, _db_time(at), report_id, figures, note))


ASK_PREFIX = "ask:"   # A 'shown' event's note: "ask:<card number> <label>".


def asked_proposal(conn: sqlite3.Connection, *, report_id: str, number: int) -> dict[str, Any] | None:
    """The proposal a delivered report showed as card `number`: its instance, key, current status and the label
    kept at delivery. None when that report had no such card (or was sent before cards were recorded). The instance
    is the one the report was built on, which may be superseded by now (`decide_instance` then refuses)."""
    row = conn.execute("SELECT e.instance_id, e.note, i.key, i.status FROM proposal_events e JOIN proposal_instances i "
                       "USING (instance_id) WHERE e.report_id = ? AND e.event = 'shown' AND e.note LIKE ? "
                       "ORDER BY e.event_id DESC LIMIT 1", (report_id, f"{ASK_PREFIX}{int(number)} %")).fetchone()
    if row is None:
        return None
    return {"instance_id": row[0], "label": row[1].split(" ", 1)[1], "key": row[2], "status": row[3]}


def decide_instance(conn: sqlite3.Connection, *, instance_id: str, status: str, decided_at: datetime,
                    note: str | None = None, source: str | None = None) -> str:
    """Record the client's decision on one delivered instance (the card a reply named). Returns "recorded",
    "unchanged" (the instance already has that decision, or this `source` was applied before), "superseded" (the
    proposal was raised anew since, so the decision would land on figures the client did not see) or "missing".

    `source` names what the decision came from (a reply's message id). A source decides an instance once, whatever
    its first outcome was: its retry after a failed confirmation never puts its decision back over a later one, so
    even a decision that changed nothing is kept as an event (Codex review 2026-11-19)."""
    if status not in PROPOSAL_DECISIONS:
        raise ValueError(f"status must be one of {', '.join(PROPOSAL_DECISIONS)}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT status FROM proposal_instances WHERE instance_id = ?", (instance_id,)).fetchone()
        kept = None if not source else f"{note or ''} {source}".strip()   # The event's note ends with the source.
        applied = kept is not None and conn.execute(
            "SELECT 1 FROM proposal_events WHERE instance_id = ? AND event IN ('accepted', 'declined', 'done') "
            "AND note = ?", (instance_id, kept)).fetchone() is not None
        outcome = ("missing" if row is None else "superseded" if row[0] == "superseded" else
                   "unchanged" if row[0] == status or applied else "recorded")
        if outcome == "recorded":
            conn.execute("UPDATE proposal_instances SET status = ?, status_at = ? WHERE instance_id = ?",
                         (status, _db_time(decided_at), instance_id))
        if outcome == "recorded" or (outcome == "unchanged" and kept is not None and not applied):
            conn.execute("INSERT INTO proposal_events (instance_id, at, event, note) VALUES (?, ?, ?, ?)",
                         (instance_id, _db_time(decided_at), status, kept or note))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return outcome


def decide_proposal(conn: sqlite3.Connection, *, key: str, status: str, decided_at: datetime,
                    note: str | None = None) -> bool:
    """Record the client's decision on the latest current instance of a proposal. The decision is an
    event; nothing earlier is overwritten. Returns False when no such proposal was delivered."""
    if status not in PROPOSAL_DECISIONS:
        raise ValueError(f"status must be one of {', '.join(PROPOSAL_DECISIONS)}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT instance_id FROM proposal_instances WHERE key = ? AND status != 'superseded' "
                           "ORDER BY created_at DESC LIMIT 1", (key,)).fetchone()
        if row is not None:
            conn.execute("UPDATE proposal_instances SET status = ?, status_at = ? WHERE instance_id = ?",
                         (status, _db_time(decided_at), row[0]))
            conn.execute("INSERT INTO proposal_events (instance_id, at, event, note) VALUES (?, ?, ?, ?)",
                         (row[0], _db_time(decided_at), status, note))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return row is not None


_DEAL_COLUMNS = ("property_ref", "kind", "month", "deal_date", "area", "price", "monthly_rent", "floor",
                 "contract_type", "active_count", "cancelled_count")
_DEAL_KEY = ("property_ref", "kind", "deal_date", "area", "price", "monthly_rent", "floor")


def replace_deals(conn: sqlite3.Connection, deals: list[dict[str, Any]], *, months: set[tuple[str, str, str]],
                  properties: set[str], fetched_at: datetime) -> int:
    """Make the stored deals match one sync exactly: every fetched (property, kind, YYYYMM) is replaced
    as a whole, and properties no longer configured are removed. Identical deals are counted (active and
    cancelled separately), so the result does not depend on the order the API lists them in.
    What this sync saw for the first time is kept as sightings (`deal_news` reads them, FR-64).
    Returns the number of stored rows after the sync."""
    grouped: dict[tuple, dict[str, Any]] = {}
    for deal in deals:
        key = tuple(deal[c] for c in _DEAL_KEY)
        row = grouped.setdefault(key, {**{c: deal[c] for c in _DEAL_KEY}, "month": deal["deal_date"][:7].replace("-", ""),
                                       "contract_type": deal.get("contract_type"), "active_count": 0, "cancelled_count": 0})
        row["cancelled_count" if deal["cancelled"] else "active_count"] += 1
        row["contract_type"] = row["contract_type"] or deal.get("contract_type")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for ref, kind, month in months:
            conn.execute("DELETE FROM property_deals WHERE property_ref = ? AND kind = ? AND month = ?", (ref, kind, month))
        placeholders = ", ".join("?" for _ in properties) or "''"
        for table in ("property_deals", "property_deal_sightings", "property_deal_coverage"):
            conn.execute(f"DELETE FROM {table} WHERE property_ref NOT IN ({placeholders})", tuple(properties))
        for row in grouped.values():
            conn.execute(f"INSERT INTO property_deals ({', '.join(_DEAL_COLUMNS)}, fetched_at) VALUES "
                         f"({', '.join('?' for _ in _DEAL_COLUMNS)}, ?)",
                         (*(row[c] for c in _DEAL_COLUMNS), _db_time(fetched_at)))
        _record_sightings(conn, list(grouped.values()), months=months, seen_at=fetched_at)
        stored = conn.execute("SELECT count(*) FROM property_deals").fetchone()[0]
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return stored


def _record_sightings(conn: sqlite3.Connection, rows: list[dict[str, Any]], *, months: set[tuple[str, str, str]],
                      seen_at: datetime) -> None:
    """Write what a sync saw beyond the most ever seen of each deal, inside the sync's transaction. A complex read
    for the first time, and a month older than any read before for it, are the baseline and not news."""
    covered = dict(conn.execute("SELECT property_ref, from_month FROM property_deal_coverage").fetchall())
    width = len(_DEAL_KEY)
    seen = {tuple(row[:width]): (row[width], row[width + 1]) for row in conn.execute(
        f"SELECT {', '.join(_DEAL_KEY)}, sum(reported), sum(cancelled) FROM property_deal_sightings "
        f"GROUP BY {', '.join(_DEAL_KEY)}").fetchall()}
    for row in rows:
        key = tuple(row[c] for c in _DEAL_KEY)
        total, cancelled = seen.get(key, (0, 0))
        reported = max(0, row["active_count"] + row["cancelled_count"] - total)
        newly_cancelled = max(0, row["cancelled_count"] - cancelled)
        if not reported and not newly_cancelled:
            continue
        first = covered.get(row["property_ref"])
        baseline = first is None or row["month"] < first
        conn.execute(f"INSERT INTO property_deal_sightings (seen_at, {', '.join(_DEAL_KEY)}, contract_type, reported, "
                     f"cancelled, baseline) VALUES (?, {', '.join('?' for _ in _DEAL_KEY)}, ?, ?, ?, ?)",
                     (_db_time(seen_at), *key, row["contract_type"], reported, newly_cancelled, int(baseline)))
    oldest: dict[str, str] = {}
    for ref, _, month in months:
        oldest[ref] = min(month, oldest.get(ref, month))
    for ref, month in oldest.items():
        conn.execute("INSERT INTO property_deal_coverage (property_ref, from_month, since) VALUES (?, ?, ?) ON CONFLICT "
                     "(property_ref) DO UPDATE SET from_month = min(from_month, excluded.from_month), "
                     "since = COALESCE(since, excluded.since)", (ref, month, _db_time(seen_at)))


def deal_tracking(conn: sqlite3.Connection) -> dict[str, datetime]:
    """When each complex's baseline was taken: a deal filed before it cannot be told from one already there, so a
    letter whose window starts earlier says from when it can tell (FR-64). A complex never read is absent."""
    return {ref: datetime.fromisoformat(since) for ref, since in conn.execute(
        "SELECT property_ref, since FROM property_deal_coverage WHERE since IS NOT NULL").fetchall()}


def deal_news(conn: sqlite3.Connection, *, after: datetime, until: datetime) -> list[dict[str, Any]]:
    """The official deals first seen, and the cancellations first seen, by a sync after `after` and no later than
    `until` (FR-64): one row per sighting with its `reported` and `cancelled` counts, oldest deal first."""
    columns = (*_DEAL_KEY, "contract_type", "reported", "cancelled", "seen_at")
    rows = conn.execute(f"SELECT {', '.join(columns)} FROM property_deal_sightings WHERE baseline = 0 AND seen_at > ? "
                        "AND seen_at <= ? ORDER BY deal_date, id", (_db_time(after), _db_time(until))).fetchall()
    return [dict(zip(columns, row)) for row in rows]


def load_deals(conn: sqlite3.Connection, *, since: date) -> list[dict[str, Any]]:
    rows = conn.execute(f"SELECT {', '.join(_DEAL_COLUMNS)} FROM property_deals WHERE deal_date >= ? ORDER BY deal_date",
                        (since.isoformat(),)).fetchall()
    return [dict(zip(_DEAL_COLUMNS, row)) for row in rows]


def latest_advice(conn: sqlite3.Connection, *, use_case: str) -> dict[str, Any] | None:
    """The newest successful audited model output for a use case (parsed JSON), or None."""
    row = conn.execute("SELECT created_at, advice FROM advice_runs WHERE use_case = ? AND outcome = 'success' "
                       "AND advice IS NOT NULL ORDER BY created_at DESC, rowid DESC LIMIT 1", (use_case,)).fetchone()
    return None if row is None else {"created_at": datetime.fromisoformat(row[0]), "content": json.loads(row[1])}


MAX_ANSWER_ATTEMPTS = 3
# Longer than the slowest answer: a look-up answer is two answer calls, a repair and a web call of 10 minutes each
# (qa_lookup, FR-43), so a manual run beside the scheduled one never takes a live answer for an interrupted one.
QUESTION_LEASE = timedelta(minutes=60)


def claim_question(conn: sqlite3.Connection, *, message_id: str, thread_id: str, report_id: str | None,
                   received_at: datetime, now: datetime, daily_limit: int | None = None,
                   question_text: str | None = None, product: str = "report") -> bool:
    """Atomically claim a question for answering: a new question, or a clean failure with attempts left.
    With `daily_limit`, the claim is refused once that many answers were claimed in the last 24 hours.
    `question_text` is the question as sent to the model (identifiers masked), kept for later turns; `product`
    names the thread's kind (report, daily, health, counsel)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if daily_limit is not None and _answers_since(conn, now - timedelta(days=1)) >= daily_limit:
            conn.execute("ROLLBACK")
            return False
        row = conn.execute("SELECT status, attempts FROM mail_questions WHERE message_id = ?", (message_id,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO mail_questions (message_id, thread_id, report_id, received_at, claimed_at, status, "
                         "attempts, question_text, product) VALUES (?, ?, ?, ?, ?, 'answering', 1, ?, ?)",
                         (message_id, thread_id, report_id, _db_time(received_at), _db_time(now), question_text, product))
        elif row[0] == "failed" and row[1] < MAX_ANSWER_ATTEMPTS:
            conn.execute("UPDATE mail_questions SET status = 'answering', attempts = attempts + 1, claimed_at = ?, "
                         "error_code = NULL, finished_at = NULL, sending_at = NULL, "
                         "question_text = coalesce(?, question_text) WHERE message_id = ?",
                         (_db_time(now), question_text, message_id))
        else:
            conn.execute("ROLLBACK")
            return False
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return True


def skip_question(conn: sqlite3.Connection, *, message_id: str, thread_id: str, now: datetime, reason: str) -> None:
    conn.execute("INSERT OR IGNORE INTO mail_questions (message_id, thread_id, report_id, received_at, claimed_at, status, "
                 "attempts, error_code, finished_at) VALUES (?, ?, NULL, ?, ?, 'skipped', 0, ?, ?)",
                 (message_id, thread_id, _db_time(now), _db_time(now), reason, _db_time(now)))


def start_answer(conn: sqlite3.Connection, *, message_id: str, now: datetime, answer_text: str | None = None) -> bool:
    """Mark the point after which the reply may have been sent, with the text being sent; False if the
    claim was lost."""
    cursor = conn.execute("UPDATE mail_questions SET status = 'sending', sending_at = ?, answer_text = ? "
                          "WHERE message_id = ? AND status = 'answering'", (_db_time(now), answer_text, message_id))
    return cursor.rowcount == 1


def finish_question(conn: sqlite3.Connection, *, message_id: str, status: str, now: datetime,
                    answer_message_id: str | None = None, error_code: str | None = None) -> None:
    conn.execute("UPDATE mail_questions SET status = ?, answer_message_id = ?, error_code = ?, finished_at = ? "
                 "WHERE message_id = ?", (status, answer_message_id, error_code, _db_time(now), message_id))


def recover_questions(conn: sqlite3.Connection, *, now: datetime) -> list[dict[str, Any]]:
    """Interrupted answers: `answering` (no reply sent yet) becomes a retryable failure; `sending` may have
    been delivered, so it becomes unknown and is never resent."""
    cutoff = _db_time(now - QUESTION_LEASE)
    stale = conn.execute("SELECT message_id, status FROM mail_questions WHERE (status = 'answering' AND claimed_at < ?) "
                         "OR (status = 'sending' AND sending_at < ?)", (cutoff, cutoff)).fetchall()
    for message_id, status in stale:
        outcome, code = ("failed", "interrupted-before-send") if status == "answering" else ("unknown", "interrupted-during-send")
        finish_question(conn, message_id=message_id, status=outcome, now=now, error_code=code)
    return [{"message_id": m, "was": status} for m, status in stale]


def seen_questions(conn: sqlite3.Connection) -> set[str]:
    """Messages not to pick up again: everything except clean failures that still have attempts left."""
    return {row[0] for row in conn.execute("SELECT message_id FROM mail_questions WHERE NOT (status = 'failed' AND "
                                           "attempts < ?)", (MAX_ANSWER_ATTEMPTS,))}


def thread_turns(conn: sqlite3.Connection, *, thread_id: str, before: datetime, limit: int) -> list[dict[str, Any]]:
    """The latest `limit` earlier questions of an e-mail thread, oldest first, as {"client", "smith"}.
    "smith" is the answer only when it was confirmed sent; otherwise None (not answered, or delivery unknown)."""
    rows = conn.execute("SELECT question_text, CASE WHEN status = 'answered' THEN answer_text END FROM mail_questions "
                        "WHERE thread_id = ? AND received_at < ? AND question_text IS NOT NULL "
                        "ORDER BY received_at DESC, rowid DESC LIMIT ?", (thread_id, _db_time(before), limit)).fetchall()
    return [{"client": question, "smith": answer} for question, answer in reversed(rows)]


def answer_message_ids(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT answer_message_id FROM mail_questions WHERE answer_message_id IS NOT NULL")}


def counsel_threads(conn: sqlite3.Connection, *, since: datetime) -> set[str]:
    """Threads the client opened with a counsel mail (FR-49) since `since`: replies in them continue the counsel."""
    return {row[0] for row in conn.execute("SELECT DISTINCT thread_id FROM mail_questions WHERE product = 'counsel' "
                                           "AND received_at >= ? AND status != 'skipped'", (_db_time(since),))}


def _answers_since(conn: sqlite3.Connection, since: datetime) -> int:
    return conn.execute("SELECT count(*) FROM mail_questions WHERE status IN ('answering', 'sending', 'answered', "
                        "'unknown') AND claimed_at >= ?", (_db_time(since),)).fetchone()[0]


def record_lineage(conn: sqlite3.Connection, *, report_id: str, known_at: datetime, brief_id: str | None,
                   advice_run_ids: list[str], config_sha256: str | None, code_version: str | None,
                   data_sha256: str) -> None:
    """Store what a report was built from (before it is sent, so an uncertain send keeps it too)."""
    conn.execute("UPDATE report_runs SET known_at = ?, brief_id = ?, advice_run_ids = ?, config_sha256 = ?, "
                 "code_version = ?, data_sha256 = ? WHERE report_id = ?",
                 (_db_time(known_at), brief_id, json.dumps(advice_run_ids), config_sha256, code_version, data_sha256,
                  report_id))


def get_report(conn: sqlite3.Connection, report_id: str) -> dict[str, Any] | None:
    """One report run with its lineage (lineage fields are None for reports sent before v14)."""
    columns = tuple(_REPORT_COLUMNS.split(", ")) + _LINEAGE_COLUMNS
    row = conn.execute(f"SELECT {', '.join(columns)} FROM report_runs WHERE report_id = ?", (report_id,)).fetchone()
    if row is None:
        return None
    found = dict(zip(columns, row))
    found["advice_run_ids"] = json.loads(found["advice_run_ids"]) if found["advice_run_ids"] else []
    return found


def get_advice(conn: sqlite3.Connection, run_ids: list[str], *, use_case: str,
               created_at: str | None = None) -> dict[str, Any] | None:
    """The last successful audited output among `run_ids` for a use case (a report's own narrative).
    Reports sent before lineage existed (no run ids) match on the report's creation time instead: the
    publish run audits its narrative with that same time."""
    if run_ids:
        where, params = f"run_id IN ({', '.join('?' * len(run_ids))})", tuple(run_ids)
    elif created_at is not None:
        where, params = "created_at = ?", (created_at,)
    else:
        return None
    row = conn.execute(f"SELECT created_at, advice FROM advice_runs WHERE {where} AND use_case = ? "
                       "AND outcome = 'success' AND advice IS NOT NULL ORDER BY created_at DESC, rowid DESC LIMIT 1",
                       (*params, use_case)).fetchone()
    return None if row is None else {"created_at": datetime.fromisoformat(row[0]), "content": json.loads(row[1])}


def changed_since(conn: sqlite3.Connection, known_at: datetime) -> bool:
    """Whether any import was recorded after `known_at` (the ledger moved on since a report)."""
    return conn.execute("SELECT 1 FROM imports WHERE recorded_at > ? LIMIT 1", (_db_time(known_at),)).fetchone() is not None


def last_sent_report(conn: sqlite3.Connection, *, kinds: tuple[str, ...] | None = None,
                     trigger: str | None = None) -> dict[str, Any] | None:
    """The latest successfully sent report (of one of `kinds`, and of `trigger` "scheduled" or "manual" when
    given); its snapshot time is the next report's baseline."""
    sent = [r for r in report_runs(conn, limit=1000) if r["status"] == "sent" and (kinds is None or r["kind"] in kinds)
            and (trigger is None or r["trigger"] == trigger)]
    return max(sent, key=lambda r: r["as_of"], default=None)


def mark_slot(conn: sqlite3.Connection, *, slot: datetime, kind: str, now: datetime, reason: str) -> None:
    """Record a slot that must never be sent (for example one that passed before scheduling was enabled)."""
    conn.execute(f"INSERT OR IGNORE INTO report_runs ({_REPORT_COLUMNS}) "
                 "VALUES (?, ?, ?, 'scheduled', ?, ?, NULL, '[]', NULL, NULL, 'merged', 0, NULL, ?, ?)",
                 (f"marker-{_db_time(slot)}", _db_time(slot), kind, _db_time(now), _db_time(now), reason, _db_time(now)))


def schedule_in_force(conn: sqlite3.Connection) -> str | None:
    """The fingerprint of the report schedule last seen by the scheduler, or None before the first run."""
    row = conn.execute("SELECT fingerprint FROM schedule_state WHERE id = 1").fetchone()
    return None if row is None else row[0]


def set_schedule(conn: sqlite3.Connection, *, fingerprint: str, now: datetime) -> None:
    conn.execute("INSERT INTO schedule_state (id, fingerprint, since) VALUES (1, ?, ?) "
                 "ON CONFLICT(id) DO UPDATE SET fingerprint = excluded.fingerprint, since = excluded.since",
                 (fingerprint, _db_time(now)))


def known_slots(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT slot FROM report_runs WHERE slot IS NOT NULL")}


def _optional_time(value: datetime | None) -> str | None:
    return None if value is None else _db_time(value)


def latest_observations(conn: sqlite3.Connection, *, as_of: datetime,
                        known_at: datetime) -> dict[tuple[str, str, str], tuple[Observation, str]]:
    """Return the latest observation per (subject, metric, currency) observed by `as_of` and recorded
    by `known_at`, together with its source."""
    rows = conn.execute(
        "SELECT o.subject, o.metric, o.currency, o.value, o.observed_at, i.source FROM observations o "
        "JOIN imports i ON i.import_id = o.import_id WHERE o.observed_at <= ? AND i.recorded_at <= ? "
        "ORDER BY o.observed_at", (_db_time(as_of), _db_time(known_at))).fetchall()
    latest = {}
    for subject, metric, currency, value, observed_at, source in rows:
        latest[(subject, metric, currency)] = (
            Observation(subject, metric, currency, value, datetime.fromisoformat(observed_at)), source)
    return latest


def record_history(conn: sqlite3.Connection, record_id: str) -> list[StoredRevision]:
    """Return every stored revision of a record in revision order."""
    return _revisions(conn, record_id)


def record_states(conn: sqlite3.Connection, *, as_of: datetime, known_at: datetime) -> list[StoredRevision]:
    """Return the revision in effect at `as_of` for each record, using only revisions recorded by `known_at`.

    Closed records are included with status closed; records not yet effective are omitted.
    """
    states = (_state_at(history, as_of) for history in record_histories(conn, known_at=known_at))
    return [state for state in states if state is not None]


def record_histories(conn: sqlite3.Connection, *, known_at: datetime) -> list[list[StoredRevision]]:
    """Every record's revisions recorded by `known_at`, in revision order, one list per record."""
    rows = conn.execute(f"SELECT {_COLUMNS} FROM record_revisions WHERE recorded_at <= ? "
                        "ORDER BY record_id, revision", (_db_time(known_at),)).fetchall()
    return [list(group) for _, group in groupby((_from_row(row) for row in rows), key=lambda r: r.record.record_id)]


def first_effective(conn: sqlite3.Connection, *, sources: tuple[str, ...], known_at: datetime) -> datetime | None:
    """The earliest effective time of any revision from `sources` recorded by `known_at`."""
    row = conn.execute(f"SELECT MIN(effective_at) FROM record_revisions WHERE source IN ({','.join('?' * len(sources))}) "
                       "AND recorded_at <= ?", (*sources, _db_time(known_at))).fetchone()
    return None if row[0] is None else datetime.fromisoformat(row[0])


def effective_history(history: list[StoredRevision]) -> list[StoredRevision]:
    """One record's revisions without those a correction replaced, in effective order."""
    superseded = {r.record.corrects_revision for r in history}
    return sorted((r for r in history if r.record.revision not in superseded),
                  key=lambda r: (r.record.effective_at, r.record.revision))


# Sources whose listed prices are market quotes taken at sync time (smith.toss_sync).
MARKET_SOURCES = ("toss",)

Quotes = dict[tuple[Any, ...], tuple[datetime, str]]   # (market, symbol, currency) -> (quote time, price)


def valued_states(conn: sqlite3.Connection, *, as_of: datetime, known_at: datetime) -> list[StoredRevision]:
    """`record_states` with every manually imported listed lot valued at a newer market quote of the same
    instrument (`reprice`); the stored revisions are untouched. The report's readers (summary, view, exposures,
    week-over-week decomposition) use this, so net worth, holdings and changes agree on one price."""
    quotes: Quotes = {}
    for (subject, metric, currency), (observation, source) in latest_observations(
            conn, as_of=as_of, known_at=known_at).items():
        if metric == QUOTE_METRIC and source in MARKET_SOURCES:
            market, _, symbol = subject.partition(":")
            quotes[(market, symbol, currency)] = (observation.observed_at, observation.value)
    return reprice(record_states(conn, as_of=as_of, known_at=known_at), quotes)


def hand_listed(states: list[StoredRevision]) -> set[tuple[str, str, str]]:
    """The instruments (market, symbol, currency) of the active listed lots imported by hand that `reprice` values at
    a market quote: the ones a broker sync quotes for them (smith.toss_sync, report design §37)."""
    return {(state.record.fields["market"], state.record.fields["symbol"], state.record.fields["currency"])
            for state in states if _hand_listed(state) and state.record.fields.get("market")}


def _hand_listed(state: StoredRevision) -> bool:
    record, fields = state.record, state.record.fields
    return (state.source not in MARKET_SOURCES and record.status is Status.ACTIVE and record.kind is Kind.ASSET
            and bool(fields.get("symbol")) and bool(fields.get("quantity")) and bool(fields.get("unit_price")))


def reprice(states: list[StoredRevision], observed: Quotes | None = None) -> list[StoredRevision]:
    """Value each active listed lot imported by hand (a brokerage statement) at the newest market quote of the same
    instrument (market, symbol, currency), when that quote is newer than the lot's own price (report design §37; user
    decision 2026-11-03: the largest holding read a two-week-old price). A quote is the price of an active lot from
    `MARKET_SOURCES` or one of the `observed` quotes (`QUOTE_METRIC`, for stocks no Toss lot holds; 2026-11-17).

    The quantity stays the statement's. The lot keeps its `effective_at` (its quantity is as old as the statement)
    and gains `priced_at` (the quote's time) and `statement_price`; its value becomes quantity x quote, and
    `value_after_costs`, which the statement computed at its own price, is dropped."""
    quotes: Quotes = dict(observed or {})
    for state in states:
        record, fields = state.record, state.record.fields
        if (state.source in MARKET_SOURCES and record.status is Status.ACTIVE and record.kind is Kind.ASSET
                and fields.get("symbol") and fields.get("unit_price")):
            key = (fields.get("market"), fields["symbol"], fields["currency"])
            if key not in quotes or record.effective_at > quotes[key][0]:
                quotes[key] = (record.effective_at, fields["unit_price"])
    valued = []
    for state in states:
        record, fields = state.record, state.record.fields
        quote = quotes.get((fields.get("market"), fields.get("symbol"), fields.get("currency")))
        if quote is None or not _hand_listed(state) or quote[0] <= record.effective_at:
            valued.append(state)
            continue
        value = canonical_decimal(str(Decimal(fields["quantity"]) * Decimal(quote[1])))
        repriced = {**fields, "value": value, "unit_price": quote[1], "value_after_costs": None,
                    "priced_at": quote[0].isoformat(), "statement_price": fields["unit_price"]}
        valued.append(replace(state, record=replace(record, fields=repriced)))
    return valued


def _state_at(history: list[StoredRevision], as_of: datetime) -> StoredRevision | None:
    candidates = [r for r in effective_history(history) if r.record.effective_at <= as_of]
    return candidates[-1] if candidates else None


def _revisions(conn: sqlite3.Connection, record_id: str) -> list[StoredRevision]:
    rows = conn.execute(f"SELECT {_COLUMNS} FROM record_revisions WHERE record_id = ? ORDER BY revision",
                        (record_id,)).fetchall()
    return [_from_row(row) for row in rows]


def _from_row(row: tuple) -> StoredRevision:
    (record_id, revision, kind, owner_id, source, status, change_type, corrects, reason,
     effective_at, recorded_at, import_id, fields) = row
    record = RecordInput(record_id, Kind(kind), owner_id, datetime.fromisoformat(effective_at), revision,
                         Status(status), ChangeType(change_type), corrects, reason, json.loads(fields))
    return StoredRevision(record, source, datetime.fromisoformat(recorded_at), import_id)


def record_event_check(conn: sqlite3.Connection, *, checked_at: datetime, reason: str, baseline: datetime,
                       events: list[str]) -> None:
    """One look for events (smith.events): when, why (the daily slot, after a report, manual), the time the move
    was measured from, and the event keys found."""
    conn.execute("INSERT INTO event_checks VALUES (?, ?, ?, ?)",
                 (_db_time(checked_at), reason, _db_time(baseline), json.dumps(events)))


def last_event_check(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT checked_at FROM event_checks ORDER BY checked_at DESC LIMIT 1").fetchone()
    return None if row is None else datetime.fromisoformat(row[0])


_EVENT_COLUMNS = ("event_key, kind, event_date, status, attempts, created_at, updated_at, subject, message_id, "
                  "error_code, details")


def event_note(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {_EVENT_COLUMNS} FROM event_notes WHERE event_key = ?", (key,)).fetchone()
    return None if row is None else _event_row(row)


def disclosure_claims(conn: sqlite3.Connection, *, limit: int) -> list[tuple[str, str, dict[str, Any] | None]]:
    """(event key, status, details) of the latest disclosure notes in the order they were first claimed (the row was
    inserted): the order a later claim cannot change, unlike the check time a run carries (review 2026-10-30)."""
    rows = conn.execute("SELECT event_key, status, details FROM event_notes WHERE kind = 'disclosure' "
                        "ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
    return [(key, status, None if details is None else json.loads(details)) for key, status, details in reversed(rows)]


def event_notes(conn: sqlite3.Connection, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(f"SELECT {_EVENT_COLUMNS} FROM event_notes ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
    return [_event_row(row) for row in rows]


EVENT_FINAL = ("sent", "unknown", "skipped")   # Never attempted again: delivered, possibly delivered, given up.


def claim_event_note(conn: sqlite3.Connection, *, key: str, kind: str, event_date: date, now: datetime,
                     lease: timedelta, max_attempts: int,
                     details: dict[str, Any] | None = None) -> tuple[str | None, str, dict[str, Any] | None]:
    """Atomically claim one event note for building (review 2026-10-23: two overlapping runs both read "no note"
    and both sent). Returns (token, outcome, stored details): the token is the claim time, which every later
    transition of this attempt must match (`advance_event_note`), so a run whose claim was taken over cannot write
    or send. No token when the note is final, claimed by another run within `lease`, or out of attempts (then
    marked skipped). `details` are stored only on a new note; a retried note keeps what it was claimed with (the
    measurement window of a move)."""
    token = _db_time(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT status, attempts, error_code, updated_at, details FROM event_notes WHERE event_key = ?",
                           (key,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO event_notes VALUES (?, ?, ?, 'pending', 1, ?, ?, NULL, NULL, 'building', ?)",
                         (key, kind, event_date.isoformat(), token, token,
                          None if details is None else json.dumps(details, ensure_ascii=False)))
            conn.execute("COMMIT")
            return token, "claimed", details
        status, attempts, error_code, updated_at, stored = row
        stored = None if stored is None else json.loads(stored)
        if status in EVENT_FINAL:
            conn.execute("ROLLBACK")
            return None, f"already-{status}", stored
        if error_code == "building" and datetime.fromisoformat(updated_at) > now - lease:
            conn.execute("ROLLBACK")
            return None, "in-progress", stored
        if attempts >= max_attempts:
            conn.execute("UPDATE event_notes SET status = 'skipped', error_code = 'attempts-exhausted', updated_at = ? "
                         "WHERE event_key = ?", (token, key))
            conn.execute("COMMIT")
            return None, "skipped", stored
        kept = stored if stored is not None else details
        conn.execute("UPDATE event_notes SET status = 'pending', error_code = 'building', attempts = attempts + 1, "
                     "updated_at = ?, details = ? WHERE event_key = ?",
                     (token, None if kept is None else json.dumps(kept, ensure_ascii=False), key))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return token, "claimed", kept


def event_attempts(conn: sqlite3.Connection, key: str) -> int:
    """How many times the note has been claimed for building (this attempt included)."""
    row = conn.execute("SELECT attempts FROM event_notes WHERE event_key = ?", (key,)).fetchone()
    return 0 if row is None else row[0]


def advance_event_note(conn: sqlite3.Connection, *, key: str, token: str, from_status: str, status: str,
                       error_code: str | None = None, subject: str | None = None, message_id: str | None = None,
                       details: dict[str, Any] | None = None) -> bool:
    """Move a claimed note from `from_status` to `status`, only while this attempt still holds it (its claim time
    `token`). The transition to `unknown`/`sending` is committed before the mail request, so a run that dies after
    Gmail accepted the message never sends it again. Returns False when the claim was lost: the caller must stop."""
    cursor = conn.execute(
        "UPDATE event_notes SET status = ?, error_code = ?, subject = COALESCE(?, subject), message_id = COALESCE(?, message_id), "
        "details = COALESCE(?, details) WHERE event_key = ? AND updated_at = ? AND status = ?",
        (status, error_code, subject, message_id, None if details is None else json.dumps(details, ensure_ascii=False),
         key, token, from_status))
    return cursor.rowcount == 1


def retryable_event_notes(conn: sqlite3.Connection, *, since: date) -> list[dict[str, Any]]:
    """Notes not delivered yet whose event is on or after `since`: pending (unconfirmed, a failed build or a claim
    that outlived its lease) or failed with a definite error. A move is detected only once (the next check measures
    from this one), so these are its only way back (review 2026-10-23)."""
    rows = conn.execute(f"SELECT {_EVENT_COLUMNS} FROM event_notes WHERE status IN ('pending', 'failed') AND event_date >= ? "
                        "ORDER BY event_date", (since.isoformat(),)).fetchall()
    return [_event_row(row) for row in rows]


def _event_row(row: tuple) -> dict[str, Any]:
    (key, kind, event_date, status, attempts, created_at, updated_at, subject, message_id, error_code, details) = row
    return {"event_key": key, "kind": kind, "event_date": date.fromisoformat(event_date), "status": status,
            "attempts": attempts, "created_at": datetime.fromisoformat(created_at),
            "updated_at": datetime.fromisoformat(updated_at), "subject": subject, "message_id": message_id,
            "error_code": error_code, "details": None if details is None else json.loads(details)}


def _db_time(value: datetime) -> str:
    # One fixed UTC format keeps text comparison in SQL chronological.
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


# --- Daily-routine mail runs (daily design §7) ---------------------------------------------------------------------

DAILY_FINAL = ("sent", "unknown", "skipped")   # Never attempted again: delivered, possibly delivered, given up.
_DAILY_COLUMNS = ("run_key, day, run_id, trigger, status, attempts, created_at, updated_at, finished_at, subject, "
                  "html_sha256, message_id, error_code, product")


def claim_daily_run(conn: sqlite3.Connection, *, run_key: str, day: date, run_id: str, trigger: str, now: datetime,
                    lease: timedelta, max_attempts: int, product: str = "daily") -> tuple[str | None, str]:
    """Atomically claim one daily-mail run for building. Returns (token, outcome): the token is the claim time every
    later transition must match (`advance_daily_run`). No token when the run is final ("already-<status>"), held by
    another run within `lease` ("in-progress"), or out of attempts ("skipped"). A `sending` run whose lease ran out
    may have reached Gmail: it becomes unknown and is never sent again."""
    token = _db_time(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT status, attempts, created_at FROM daily_runs WHERE run_key = ?", (run_key,)).fetchone()
        if row is None:
            conn.execute(f"INSERT INTO daily_runs ({_DAILY_COLUMNS}) VALUES (?, ?, ?, ?, 'building', 1, ?, ?, NULL, NULL, "
                         "NULL, NULL, NULL, ?)", (run_key, day.isoformat(), run_id, trigger, token, token, product))
            conn.execute("COMMIT")
            return token, "claimed"
        status, attempts, created_at = row
        if status in DAILY_FINAL:
            conn.execute("ROLLBACK")
            return None, f"already-{status}"
        if status in ("building", "sending") and datetime.fromisoformat(created_at) > now - lease:
            conn.execute("ROLLBACK")
            return None, "in-progress"
        if status == "sending":
            conn.execute("UPDATE daily_runs SET status = 'unknown', error_code = 'interrupted-during-send', updated_at = ?, "
                         "finished_at = ? WHERE run_key = ?", (token, token, run_key))
            conn.execute("COMMIT")
            return None, "already-unknown"
        if attempts >= max_attempts:
            conn.execute("UPDATE daily_runs SET status = 'skipped', error_code = 'attempts-exhausted', updated_at = ?, "
                         "finished_at = ? WHERE run_key = ?", (token, token, run_key))
            conn.execute("COMMIT")
            return None, "skipped"
        conn.execute("UPDATE daily_runs SET status = 'building', run_id = ?, attempts = attempts + 1, created_at = ?, "
                     "updated_at = ?, finished_at = NULL, error_code = NULL, message_id = NULL WHERE run_key = ?",
                     (run_id, token, token, run_key))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return token, "claimed"


def advance_daily_run(conn: sqlite3.Connection, *, run_key: str, token: str, from_status: str, status: str,
                      error_code: str | None = None, subject: str | None = None, html_sha256: str | None = None,
                      message_id: str | None = None, finished_at: datetime | None = None) -> bool:
    """Move a claimed run from `from_status` to `status` while this attempt still holds it (claim time `token`).
    The step to `sending` is committed before the mail request. Returns False when the claim was lost."""
    cursor = conn.execute(
        "UPDATE daily_runs SET status = ?, error_code = ?, subject = COALESCE(?, subject), "
        "html_sha256 = COALESCE(?, html_sha256), message_id = COALESCE(?, message_id), updated_at = ?, "
        "finished_at = COALESCE(?, finished_at) WHERE run_key = ? AND created_at = ? AND status = ?",
        (status, error_code, subject, html_sha256, message_id, _db_time(datetime.now(timezone.utc)),
         _optional_time(finished_at), run_key, token, from_status))
    return cursor.rowcount == 1


def daily_run(conn: sqlite3.Connection, run_key: str) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {_DAILY_COLUMNS} FROM daily_runs WHERE run_key = ?", (run_key,)).fetchone()
    return None if row is None else _daily_row(row)


def daily_runs(conn: sqlite3.Connection, *, limit: int = 20, product: str = "daily") -> list[dict[str, Any]]:
    """Most recent runs of one product (daily mail, health letter) first."""
    rows = conn.execute(f"SELECT {_DAILY_COLUMNS} FROM daily_runs WHERE product = ? ORDER BY created_at DESC LIMIT ?",
                        (product, limit)).fetchall()
    return [_daily_row(row) for row in rows]


def daily_runs_for_day(conn: sqlite3.Connection, day: date, product: str = "daily") -> list[dict[str, Any]]:
    """Every run (scheduled or manual) of one product on one local day."""
    rows = conn.execute(f"SELECT {_DAILY_COLUMNS} FROM daily_runs WHERE day = ? AND product = ? ORDER BY created_at",
                        (day.isoformat(), product)).fetchall()
    return [_daily_row(row) for row in rows]


def sent_daily_runs(conn: sqlite3.Connection, *, since: datetime, product: str = "daily") -> list[dict[str, Any]]:
    """Delivered mails of one product with a Gmail id since `since`: the threads whose replies belong to it."""
    rows = conn.execute(f"SELECT {_DAILY_COLUMNS} FROM daily_runs WHERE status = 'sent' AND message_id IS NOT NULL "
                        "AND created_at >= ? AND product = ? ORDER BY created_at DESC", (_db_time(since), product)).fetchall()
    return [_daily_row(row) for row in rows]


def letter_review_counts(conn: sqlite3.Connection, *, since: datetime, until: datetime, stale_after: int) -> dict[str, Any]:
    """What the weekly letter review (FR-63) counts in [since, until): the client's open proposals (how many, how many
    shown `stale_after` times or more, the most shown), decisions recorded, the pre-send reader's notes by kind on the
    client's own letters, questions asked by reply to a report, and failed syncs by source. The spouse's proposals
    (keys under "partner:") have their own history and stay out."""
    window = (_db_time(since), _db_time(until))
    shown = [row[0] for row in conn.execute(
        "SELECT times_shown FROM proposal_instances WHERE status = 'open' AND key NOT LIKE 'partner:%'")]
    decisions = conn.execute(
        "SELECT COUNT(*) FROM proposal_events e JOIN proposal_instances i USING (instance_id) WHERE e.event IN "
        "('accepted', 'declined', 'done') AND i.key NOT LIKE 'partner:%' AND e.at >= ? AND e.at < ?", window).fetchone()[0]
    notes: dict[str, int] = {}
    for (advice,) in conn.execute("SELECT advice FROM advice_runs WHERE use_case = 'report-reader' AND outcome = 'success' "
                                  "AND advice IS NOT NULL AND created_at >= ? AND created_at < ?", window):
        try:
            found = json.loads(advice).get("notes") or []
        except (ValueError, AttributeError):
            continue   # An unreadable audit row counts no note; the letters themselves are read separately.
        for note in found:
            kind = str(note.get("problem", "")) if isinstance(note, dict) else ""
            if kind:
                notes[kind] = notes.get(kind, 0) + 1
    questions = conn.execute("SELECT COUNT(*) FROM mail_questions WHERE product = 'report' AND received_at >= ? "
                             "AND received_at < ?", window).fetchone()[0]
    failures = dict(conn.execute("SELECT source, COUNT(*) FROM sync_runs WHERE outcome = 'failure' AND attempted_at >= ? "
                                 "AND attempted_at < ? GROUP BY source", window).fetchall())
    return {"proposals_open": len(shown), "proposals_undecided": sum(1 for n in shown if n >= stale_after),
            "proposals_most_shown": max(shown, default=0), "decisions": decisions, "reader_notes": notes,
            "questions": questions, "sync_failures": failures}


def record_field_history(conn: sqlite3.Connection) -> list[tuple[str, dict[str, Any]]]:
    """(source, fields) of every revision ever recorded, whatever its status: what the letter review must be able to
    hide in a letter sent before a record was closed or renamed (FR-63)."""
    found = []
    for source, fields in conn.execute("SELECT DISTINCT source, fields FROM record_revisions"):
        try:
            parsed = json.loads(fields)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            found.append((source, parsed))
    return found


def advice_call_stats(conn: sqlite3.Connection, *, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """Every model call type audited in [since, until), most calls first: how many, how many failed and the average
    size of the input (letter review, FR-63). The spouse's letters ("@partner") stay out."""
    rows = conn.execute(
        "SELECT use_case, COUNT(*), SUM(outcome = 'failure'), CAST(AVG(LENGTH(payload)) AS INTEGER) FROM advice_runs "
        "WHERE created_at >= ? AND created_at < ? AND use_case NOT LIKE '%@partner' GROUP BY use_case "
        "ORDER BY COUNT(*) DESC, use_case", (_db_time(since), _db_time(until))).fetchall()
    return [{"use_case": use_case, "calls": calls, "failures": failures or 0, "avg_chars": chars or 0}
            for use_case, calls, failures, chars in rows]


def latest_advice_input(conn: sqlite3.Connection, use_case: str, *, until: datetime) -> dict[str, str] | None:
    """The input, prompt version and model of the latest successful call of one type before `until`."""
    row = conn.execute("SELECT payload, prompt_version, model FROM advice_runs WHERE use_case = ? AND outcome = 'success' "
                       "AND created_at < ? ORDER BY created_at DESC LIMIT 1", (use_case, _db_time(until))).fetchone()
    return None if row is None else {"payload": row[0], "prompt_version": row[1], "model": row[2]}


def shown_reminder_keys(conn: sqlite3.Connection, keys: list[str]) -> set[str]:
    if not keys:
        return set()
    marks = ",".join("?" for _ in keys)
    return {row[0] for row in conn.execute(f"SELECT reminder_key FROM daily_reminders WHERE reminder_key IN ({marks})", keys)}


def record_reminders_shown(conn: sqlite3.Connection, keys: list[str], *, shown_on: date, run_id: str) -> None:
    conn.executemany("INSERT OR IGNORE INTO daily_reminders VALUES (?, ?, ?)",
                     [(key, shown_on.isoformat(), run_id) for key in keys])


def _daily_row(row: tuple) -> dict[str, Any]:
    (run_key, day, run_id, trigger, status, attempts, created_at, updated_at, finished_at, subject, html_sha256,
     message_id, error_code, product) = row
    return {"run_key": run_key, "day": date.fromisoformat(day), "run_id": run_id, "trigger": trigger, "status": status, "product": product,
            "attempts": attempts, "created_at": datetime.fromisoformat(created_at),
            "updated_at": datetime.fromisoformat(updated_at),
            "finished_at": None if finished_at is None else datetime.fromisoformat(finished_at), "subject": subject,
            "html_sha256": html_sha256, "message_id": message_id, "error_code": error_code}


def recover_daily_runs(conn: sqlite3.Connection, *, now: datetime, lease: timedelta) -> list[dict[str, Any]]:
    """Close daily-mail runs interrupted longer than `lease` ago, whatever their day (review 2026-10-25: a `sending`
    row of a past day would otherwise stay open for ever). `building` had not contacted Gmail and becomes a retryable
    failure; `sending` may have been delivered and becomes unknown, never resent."""
    cutoff = _db_time(now - lease)
    conn.execute("BEGIN IMMEDIATE")
    try:
        stale = conn.execute("SELECT run_key, status FROM daily_runs WHERE status IN ('building', 'sending') AND created_at < ?",
                             (cutoff,)).fetchall()
        for run_key, status in stale:
            outcome, code = (("failed", "interrupted-before-send") if status == "building" else ("unknown", "interrupted-during-send"))
            conn.execute("UPDATE daily_runs SET status = ?, error_code = ?, updated_at = ?, finished_at = ? WHERE run_key = ?",
                         (outcome, code, _db_time(now), _db_time(now), run_key))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return [{"run_key": key, "was": status} for key, status in stale]


SNAPSHOT_KEEP_DAYS = 365


def record_daily_snapshot(conn: sqlite3.Connection, *, run_key: str, day: date, created_at: datetime,
                          snapshot: dict[str, Any]) -> None:
    """Store what a daily mail contained (model input, prose, subject, links) when it was about to be sent."""
    conn.execute("INSERT OR REPLACE INTO daily_snapshots VALUES (?, ?, ?, ?)",
                 (run_key, day.isoformat(), _db_time(created_at), json.dumps(snapshot, ensure_ascii=False, default=str)))


def daily_snapshot(conn: sqlite3.Connection, run_key: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT snapshot FROM daily_snapshots WHERE run_key = ?", (run_key,)).fetchone()
    if row is None:
        return None
    try:
        found = json.loads(row[0])
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def purge_daily_snapshots(conn: sqlite3.Connection, *, before: datetime) -> int:
    """Drop snapshots older than `before` (retention); returns how many went."""
    return conn.execute("DELETE FROM daily_snapshots WHERE created_at < ?", (_db_time(before),)).rowcount
