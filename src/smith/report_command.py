"""`smith report`: preview (saves HTML, never sends), scheduled and manual publication (run-due, send-now),
delivery status and schedule activation."""
import argparse
import io
import sqlite3
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from smith import editions, ledger
from smith.config import DEFAULT_TIMEZONE, partner_recipient
from smith.narrative import PIPELINES
from smith.report_data import build_report
from smith import report_html
from smith.report_html import render


def add_parser(sub: Any, default_db: Path) -> None:
    report = sub.add_parser("report", help="Report preview (never sends) and publication (run-due, send-now)")
    report.add_argument("action", choices=("preview", "compare", "run-due", "send-now", "status", "activate", "korean"),
                        help="preview: save HTML only; compare: save the single and team narratives of one "
                             "snapshot side by side (never sends); run-due: send the due scheduled report (for "
                             "the task scheduler); send-now: publish immediately; status: list recent runs; "
                             "korean: the Korean corrections of the sent reports, newest first, with totals")
    report.add_argument("--limit", type=int, default=30, help="korean: how many sent reports to list (default 30)")
    report.add_argument("--kind", choices=editions.KINDS,
                        help="Edition: overview (Mon), markets (Tue), property (Wed), rates (Thu), tax (Fri), "
                             "life (Sat), or the original full 'monday' / short 'thursday' report "
                             "(default: today's edition from [reports.editions])")
    report.add_argument("--since", type=_aware_datetime,
                        help="preview/send-now: compare against the ledger as known at this time (default: preview none, "
                             "send-now the last report on the same theme)")
    report.add_argument("--out", type=Path, help="Output HTML path (default: reports/preview-<time>.html); "
                                                 "compare: output folder (default: reports/compare-<time>)")
    report.add_argument("--narrative", action="store_true",
                        help="preview: add the AI narrative (uses the latest research brief; run-due and "
                             "send-now always research and narrate)")
    report.add_argument("--research", action="store_true",
                        help="preview/compare: research the web first (implies --narrative)")
    report.add_argument("--pipeline", choices=PIPELINES,
                        help="preview: how the narrative is written (default: single; team is the compare experiment)")
    report.add_argument("--audience", choices=("both", "self", "partner"), default="both",
                        help="whose letter: the client's (self), the spouse's own (partner), or both (default). "
                             "preview: both writes the spouse's letter beside the client's as <out>-partner.html for a "
                             "split edition, each narrated by a call of its own; send-now: the spouse's goes only for a "
                             "split edition with [mail] partner_recipient")
    report.add_argument("--db", type=Path, default=default_db)
    report.add_argument("--config", type=Path, default=Path("config/smith.local.toml"),
                        help="run-due/send-now: local config with schedule and [mail] recipient")


def run(args: argparse.Namespace) -> int:
    if args.action == "status":
        return _status(args)
    if args.action == "korean":
        return _korean(args)
    if args.action == "activate":
        return _activate(args)
    if args.action in ("run-due", "send-now"):
        return _publish(args)
    if not args.db.exists():
        print(f"No ledger at {args.db}.")
        return 1
    config, problem = _optional_config(args.config)
    if problem:
        print(problem)
        return 2
    tz = config["app"]["timezone"] if config else DEFAULT_TIMEZONE
    now = datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo(tz))
    kind = args.kind or editions.for_day(config, local.date())
    if args.since is not None and args.since >= now:
        print("Invalid --since: it must be in the past.")
        return 2
    try:
        brief_id = None
        if args.research:
            researched = _research(args.db, now, reuse_fresh=False, kind=kind, regions=target_regions(config))
            brief_id = researched["brief_id"] if researched["outcome"] == "success" else None
        if args.action == "compare":
            return _compare(args, now=now, kind=kind, tz=tz, config=config, brief_id=brief_id)
        # Whose letters: the client's, and the spouse's for a per-person edition (report design §42), each narrated
        # by a call of its own on its reader's side (user decision 2026-11-08: one call per person).
        narrate = bool(args.narrative or args.research or args.pipeline)
        shown = (["self"] if args.audience == "self" or not editions.personalized(kind) else
                 ["partner"] if args.audience == "partner" else ["self", "partner"])
        with closing(ledger.connect_read_only(args.db)) as conn:
            letters = {audience: build_report(conn, as_of=now, known_at=now, baseline=args.since, kind=kind, tz=tz,
                                              household=profile(config) if config else None,
                                              schedule=(config or {}).get("reports"), audience=audience)
                       for audience in shown}
    except (sqlite3.Error, ledger.LedgerError) as error:
        print(f"Ledger error ({type(error).__name__}): not a readable Smith ledger.")
        return 1
    if not narrate and "self" in letters:
        from smith import spending_letter
        spending_letter.attach(args.db, letters["self"], now=now)   # The card without a new note (no model call).
    if narrate:
        narrator = _narrator(args.db, now, brief_id, args.pipeline or "single")
        for audience in shown:
            narrator(letters[audience])
            status = letters[audience]["narrative"]["status"]
            print(f"Narrative ({status['pipeline']}{'' if audience == 'self' else ', the spouse'}): {status['outcome']}")
    out = args.out or Path("reports") / f"preview-{local:%Y%m%d-%H%M%S}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    for audience in shown:
        data = letters[audience]
        path = out if audience == shown[0] else out.with_name(f"{out.stem}-partner{out.suffix}")
        subject, html = render(data)
        path.write_text(html, encoding="utf-8")
        print(f"Preview saved (not sent): {path}" + ("" if audience == "self" else " (the spouse's letter)"))
        print(f"Subject: {subject}")
    data = letters[shown[0]]
    # The mail no longer prints its reasons and data status (report design §18.1); the preview does.
    notes = report_html.system_notes(data)
    print(f"System notes ({len(notes)}, not in the mail; the e-mail answers use them):")
    for line in notes:
        print(f"  · {line}")
    return 0


def _compare(args: argparse.Namespace, *, now: datetime, kind: str, tz: str, config: dict[str, Any] | None,
             brief_id: str | None) -> int:
    from smith import compare, credentials

    out_dir = args.out or Path("reports") / f"compare-{now.astimezone(ZoneInfo(tz)):%Y%m%d-%H%M%S}"
    print("Writing both narratives from one snapshot (single and team, at the same time). Nothing is sent.")
    page = compare.run(args.db, now=now, kind=kind, tz=tz, baseline=args.since,
                       household=profile(config) if config else None, brief_id=brief_id,
                       secrets=credentials.all_secrets(), out_dir=out_dir)
    print(f"Comparison saved (not sent): {page}")
    return 0


def profile(config: dict[str, Any]) -> dict[str, Any] | None:
    """The household profile plus the local property map (acquisition data) and the stated risk
    preference ([advice]), for reports, tax and the narrative."""
    household = config.get("household")
    risk = config.get("advice", {}).get("risk_preference")
    # Properties and move targets count on their own: a config with only [targets] still plans the move.
    if household is None and risk is None and not config.get("properties") and not config.get("targets"):
        return None
    return {**(household or {}), "properties": config.get("properties") or {}, "targets": config.get("targets") or {},
            "risk_preference": risk}


def _optional_config(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """(config, problem) for preview: a missing file means defaults, but a broken one is an error, so a
    preview never silently differs from what the scheduled run would send."""
    from smith.config import load_config

    if not path.exists():
        return None, None
    try:
        return load_config(path), None
    except (OSError, ValueError, UnicodeDecodeError) as error:
        return None, f"Local config is invalid ({error}): {path}. Fix it or pass --config to another file."


def lineage(config_path: Path) -> dict[str, str | None]:
    """Config hash and code version for a report run's lineage. The code version is the checked-out
    commit read from .git (no subprocess: the scheduler runs without a console); None outside a checkout."""
    import hashlib

    try:
        config_sha256 = hashlib.sha256(config_path.read_bytes()).hexdigest()
    except OSError:
        config_sha256 = None
    root = Path(__file__).resolve().parents[2]
    commit, source = _git_commit(root), _source_digest(root)
    # The commit alone read the same for four reports sent from an uncommitted tree (review 2026-10-18).
    return {"config_sha256": config_sha256,
            "code_version": None if commit is None and source is None else f"{commit or 'nogit'}+src:{source or 'unknown'}"}


def _source_digest(root: Path) -> str | None:
    """A short digest of the package source as it runs (paths and bytes of src/smith/**/*.py); None when unreadable."""
    import hashlib

    digest = hashlib.sha256()
    try:
        package = root / "src" / "smith"
        for path in sorted(package.rglob("*.py")):
            digest.update(path.relative_to(package).as_posix().encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    except OSError:
        return None
    return digest.hexdigest()[:12]


def _git_commit(root: Path) -> str | None:
    git = root / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="ascii").strip()
        if not head.startswith("ref: "):
            return head[:40] or None
        ref = head[5:]
        loose = git / ref
        if loose.exists():
            return loose.read_text(encoding="ascii").strip()[:40]
        for line in (git / "packed-refs").read_text(encoding="ascii").splitlines():
            if line.endswith(f" {ref}"):
                return line.split(" ", 1)[0][:40]
    except OSError:
        return None
    return None


def _aware_datetime(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("include a UTC offset, e.g. 2026-10-01T06:00:00+09:00")
    return parsed


def _status(args: argparse.Namespace) -> int:
    if not args.db.exists():
        print(f"No ledger at {args.db}.")
        return 1
    now = datetime.now(timezone.utc)
    with closing(ledger.connect_read_only(args.db)) as conn:
        runs = ledger.report_runs(conn)
    for run_ in runs:
        started = run_["send_started_at"] if run_["status"] == "sending" else run_["created_at"]
        stale = run_["status"] in ("building", "sending") and \
            datetime.fromisoformat(started) < now - ledger.REPORT_LEASE
        print(f"{run_['created_at'][:16]}  slot={run_['slot'] or 'manual':<32} {run_['status']:<8} "
              f"attempts={run_['attempts']} {run_['error_code'] or ''}"
              + ("  ! interrupted: resolved on the next run-due" if stale else "")
              + ("  ! check the inbox: delivery not confirmed" if run_["status"] == "unknown" else ""))
    log = _log_path(args.db)
    if log.exists():
        print(f"Unattended run log: {log}")
    return 0


def _korean(args: argparse.Namespace) -> int:
    """`smith report korean`: what the Korean check did to each sent report (fixed in place, sent back for a rewrite,
    left as written, marked by the first reader) and the totals, so the corrections can be set against the reports
    themselves (report design §34)."""
    from smith import korean, narrative

    if not args.db.exists():
        print(f"No ledger at {args.db}.")
        return 1
    with closing(ledger.connect_read_only(args.db)) as conn:
        history = narrative.korean_history(conn, limit=args.limit)
    totals: dict[str, list[Any]] = {"tidied": [], "flagged": [], "remaining": [], "reader_notes": []}
    counted = 0
    for entry in history:
        stats = entry["korean"]
        print(f"{entry['created_at'][:16]}  {entry['kind']:<10} {korean.summary(stats) or '한국어 교정 기록 없음'}")
        if stats:
            counted += 1
            for key in totals:
                totals[key] += stats.get(key) or []
    print(f"합계({counted}회 보고): {korean.summary(totals)}" if counted else "교정 기록이 있는 보고서가 없습니다.")
    return 0


def _activate(args: argparse.Namespace) -> int:
    """Mark the slot that already passed so enabling the schedule does not send it late."""
    from smith import delivery
    from smith.config import load_config

    try:
        config = load_config(args.config)
    except (OSError, ValueError, UnicodeDecodeError):
        print(f"Local config missing or invalid: {args.config}")
        return 2
    with closing(ledger.connect(args.db)) as conn:
        slot = delivery.activate(conn, config, datetime.now(timezone.utc))
    print(f"Scheduled delivery starts now; past slot {slot:%Y-%m-%d %H:%M} will not be sent." if slot
          else "Scheduled delivery starts now.")
    return 0


# A brief researched this recently for the same topic set is reused (for example one prepared before
# the scheduled time) instead of researching again.
FRESH_BRIEF = timedelta(hours=3)
PREPARE_AHEAD = timedelta(hours=1)
# The product review team (smith.picks, about 20 minutes and a dozen model calls) runs in its own window well ahead
# of a slot, never in the prepare hour or the send path, so a report is never delayed by it (review 2026-10-20).
REVIEW_AHEAD = timedelta(hours=4)
REVIEW_LEAD = timedelta(hours=2)
# The spouse's letter of a scheduled report is retried on later runs this long after its slot (report design §42).
PARTNER_RETRY_WINDOW = timedelta(hours=6)


def target_regions(config: dict[str, Any] | None) -> tuple[str, ...]:
    """The districts of the configured move-target complexes: the only part of a target a research question
    may carry (never a complex name)."""
    targets = (config or {}).get("targets") or {}
    return tuple(sorted({spec["region"] for spec in targets.values() if spec.get("region")}))


def _research(db: Path, now: datetime, *, reuse_fresh: bool = True, kind: str | None = None,
              regions: tuple[str, ...] = ()) -> dict[str, Any]:
    """Research generalized topics on the web (no amounts, accounts or direct identifiers; only the
    approved city/district, asset and debt types, and holdings' public names on the markets day) and store
    the brief. Only the topics of the edition `kind` are researched. Returns the outcome with the brief_id
    the report must use ("skipped" with no brief for a day without research topics)."""
    from smith import credentials, research
    from smith.config import local_time
    from smith.payload import load_view

    with closing(ledger.connect_read_only(db)) as conn:
        view = load_view(conn, as_of=local_time(now), known_at=now)
        topics = [{"ref": t.ref, "title": t.title, "question": t.question}
                  for t in research.topics(view, kind, regions)]
        fresh = ledger.latest_research(conn, since=now - FRESH_BRIEF, topics=topics) if reuse_fresh and topics else None
    if fresh is not None:
        return {"brief_id": fresh["brief_id"], "outcome": "success", "items": len(fresh["brief"]["items"]),
                "reused": True}
    return research.research_and_store(db, view, now=now, today=local_time(now).date(),
                                       secrets=credentials.all_secrets(), kind=kind, target_regions=regions)


def review_slot(reports: dict[str, Any], tz: str, now: datetime) -> datetime | None:
    """The scheduled slot whose product reviews should run now: the next slot between REVIEW_LEAD and
    REVIEW_AHEAD away. None inside the last REVIEW_LEAD (the prepare step and the report itself own that time)."""
    from smith import delivery

    ahead = delivery.slots_between(reports, tz, now, now + REVIEW_AHEAD)
    return ahead[0] if ahead and ahead[0] - now >= REVIEW_LEAD else None


def _review_products(db: Path, config: dict[str, Any], now: datetime, kind: str | None) -> None:
    """The product reviews a report of `kind` needs (smith.picks: the review team), run when none is fresh.
    A failure is logged and recorded; the report shows the proposal without the picks table."""
    from smith import credentials, picks
    from smith.config import local_time
    from smith.payload import load_view

    try:
        with closing(ledger.connect_read_only(db)) as conn:
            view = load_view(conn, as_of=local_time(now), known_at=now)
            specs = picks.due(view, kind, conn, now)
        for spec in specs:
            outcome = picks.review_and_store(db, view, spec, profile(config), now=now, today=local_time(now).date(),
                                             secrets=credentials.all_secrets())
            detail = (f"picks {outcome['picks']}, verified {outcome['verified']}" if outcome["outcome"] == "success"
                      else outcome.get("error_code", ""))
            _say(db, f"Product review ({spec.key}): {outcome['outcome']} {detail}".rstrip())
    except Exception as error:  # noqa: BLE001 - a product review must never block a report.
        _say(db, f"Product review crashed: {type(error).__name__}")


def _narrator(db: Path, now: datetime, brief_id: str | None = None, pipeline: str = "single") -> Any:
    """The narrative stage as a callback on report data (6c/6d), pinned to `brief_id` when research
    succeeded; failures leave deterministic content."""
    from smith import credentials, narrative, reader

    secrets = credentials.all_secrets()
    # Codex with a Claude fallback; `missing` says why Codex is not used (the reader is then Claude, or none).
    first_reader, missing = reader.installed()

    def narrate(data: dict[str, Any]) -> None:
        # The life letter's card-spending note is a call of its own (FR-60); it never stops the letter.
        from smith import spending_letter
        problem = spending_letter.attach(db, data, now=now, secrets=secrets)
        if problem:
            _say(db, problem)
        narrative.narrate(db, data["view"], data, now=now, secrets=secrets, brief_id=brief_id, pipeline=pipeline,
                          first_reader=first_reader)
        status = data["narrative"]["status"]
        # The spouse's letter is narrated by a call of its own (report design §42): its log lines say so.
        which = data["kind"] if data.get("audience", "self") == "self" else f"{data['kind']}, partner"
        if status["outcome"] != "success":  # A report without its prose is worth a log line (BUG-2026-003).
            _say(db, f"Narrative ({which}) {status['outcome']}: {status.get('error_code') or ''}")
            return
        if first_reader is None:
            status["reader"] = {"outcome": "unavailable", "error_code": missing}
        reading = status["reader"]
        if reading["outcome"] not in ("rewritten", "clear") or "fallback_from" in reading:
            why = reading.get("error_code") or (f"read by {reading['model']}, Codex {reading['fallback_from']}"
                                                if "fallback_from" in reading else "")
            _say(db, f"First reader ({which}) {reading['outcome']}: {why}".rstrip())
    return narrate


def _log_path(db: Path) -> Path:
    return db.parent / "report-runs.log"


def _say(db: Path, message: str, *, log: bool = True) -> None:
    """Print, and append to a log next to the ledger: the scheduler runs pythonw, which has no console."""
    print(message)
    if not log:
        return
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
        with _log_path(db).open("a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {message}\n")
    except OSError:
        pass  # The ledger row (when there is one) still records the outcome.


def _publish(args: argparse.Namespace) -> int:
    try:
        code = _publish_once(args)
    except Exception as error:  # noqa: BLE001 - an unattended run must leave a trace of any crash.
        _say(args.db, f"{args.action} crashed: {type(error).__name__}")
        raise
    if args.action == "run-due":
        _run_daily(args)   # After the reports (review 2026-10-25): a due report never waits behind the daily mail.
        if getattr(args, "events_after_report", False):
            _events_after_report(args)   # After the daily mail: a filing's reading takes minutes (FR-44).
        _run_health(args)  # And the weekly health letter after the daily mail (health design §9).
        _run_memory_review(args)  # The monthly memory check (FR-52), after the letters.
        _run_letter_review(args)  # The review of Smith's own letters (FR-63); its Sunday slot has no report.
        _run_evening(args)  # The evening 내일 준비 mail (daily design §16); its slot never meets the others'.
    return code


def _sync_dividends(db: Path, config: dict[str, Any], now: datetime) -> None:
    """The holdings' dividend evidence once it is a week old (a DART read and one web call); never raises."""
    from smith import dividends, dividends_command
    from smith.config import local_time
    from smith.payload import load_view

    try:
        if not dividends.stale(db, now):
            return
        local = local_time(now, config["app"]["timezone"])
        with closing(ledger.connect_read_only(db)) as conn:
            view = load_view(conn, as_of=local, known_at=now)
        result = dividends_command.sync_now(db, view, now=now, today=local.date(),
                                            contact=config.get("mail", {}).get("recipient"))
        _say(db, f"Dividend sync: {result['stored']} new point(s)" + "".join(f"; {f}" for f in result["failures"]))
    except Exception as error:  # noqa: BLE001 - the weekly refresh must never block the scheduled task.
        _say(db, f"Dividend sync crashed: {type(error).__name__}")


def _sync_fundamentals(db: Path, config: dict[str, Any], now: datetime) -> None:
    """The holdings' official quarterly figures and insiders' dealings once a week old (DART, SEC); never raises."""
    from smith import credentials, fundamentals, insiders
    from smith.config import local_time
    from smith.payload import load_view

    for module, label in ((fundamentals, "Fundamentals"), (insiders, "Insiders")):   # Each on its own cadence.
        try:
            if not module.stale(db, now):
                continue
            local = local_time(now, config["app"]["timezone"])
            with closing(ledger.connect_read_only(db)) as conn:
                view = load_view(conn, as_of=local, known_at=now)
            result = module.sync(db, view, now=now, today=local.date(), dart_key=credentials.load_api_key("dart"),
                                 contact=config.get("mail", {}).get("recipient"))
            _say(db, f"{label} sync: {result['stored']} new point(s)" + "".join(f"; {f}" for f in result["failures"]))
        except Exception as error:  # noqa: BLE001 - the weekly refresh must never block the scheduled task.
            _say(db, f"{label} sync crashed: {type(error).__name__}")


def _sync_official_prices(db: Path, config: dict[str, Any], now: datetime) -> None:
    """The year's official apartment prices of the homes and move targets (FR-53), read once they are announced
    (user decision 2026-11-15: "5월부터 자동으로"); never raises. Without the V-World key the attempt is kept, so it is
    asked again a week later."""
    from smith import credentials, official_price, realestate
    from smith.config import local_time

    try:
        folder = Path(db).parent
        today = local_time(now, config["app"]["timezone"]).date()
        specs = {**(config.get("properties") or {}),
                 **{realestate.target_ref(k): v for k, v in (config.get("targets") or {}).items()}}
        if not specs or not official_price.due(folder, specs, today=today, now=now):
            return
        key = credentials.load_api_key("vworld")
        if key is None:
            official_price.record_no_key(folder, year=today.year, now=now)
            _say(db, f"Official prices {today.year}: skipped, no V-World key")
            return
        outcomes = official_price.sync(folder, specs, key, year=today.year, now=now)
        failed = sorted(f"{ref} {o}" for ref, o in outcomes.items() if o not in ("ok", "no-lot"))
        _say(db, f"Official prices {today.year}: {sum(o == 'ok' for o in outcomes.values())} read"
                 + (f"; {', '.join(failed)}" if failed else ""))
    except Exception as error:  # noqa: BLE001 - the yearly refresh must never block the scheduled task.
        _say(db, f"Official prices crashed: {type(error).__name__}")


def _sync_spending(db: Path, config: dict[str, Any], now: datetime) -> None:
    """The month's card statement, once a day while one may be waiting in the mail (FR-60); never raises."""
    from smith import spending, spending_command
    from smith.config import local_time

    try:
        today, where = local_time(now, config["app"]["timezone"]).date(), spending_command.folder(db)
        if spending_command.sync_due(where, today):
            result = spending_command.sync(where, today=today)   # payment days and error codes only
            if result["stored"] or not result["ok"]:
                _say(db, f"Spending sync: {result['message']}")
        counted = spending_command.classify_scheduled(where, today) if spending.stored_days(where) else None
        if counted:
            _say(db, f"Spending classify: {counted}")   # counts, never merchant names
    except Exception as error:  # noqa: BLE001 - a statement read must never block the scheduled task.
        _say(db, f"Spending sync crashed: {type(error).__name__}")


def _sync_law(db: Path, now: datetime) -> None:
    """The weekly tax-law watch (FR-54): the watched laws' versions from the 법제처 API; never raises. Without the OC key
    the attempt is still kept (as "no-key"), so it is retried a day later rather than on every run."""
    from smith import credentials, law_watch

    try:
        folder = Path(db).parent
        if not law_watch.stale(folder, now):
            return
        result = law_watch.check(credentials.load_api_key("law"), now=now, previous=law_watch.load(folder))
        law_watch.save(folder, result)
        failed = [name for name, entry in result["laws"].items() if entry["error"]]
        found = law_watch.pending(result)
        _say(db, f"Law watch: {len(result['laws']) - len(failed)} read, {len(failed)} failed, "
                 f"{len(found)} amendment(s) not yet reflected")
    except Exception as error:  # noqa: BLE001 - the weekly refresh must never block the scheduled task.
        _say(db, f"Law watch crashed: {type(error).__name__}")


def _events_after_report(args: argparse.Namespace) -> None:
    """The event check that follows a sent report, run once the daily mail has gone; never raises."""
    from smith.config import load_config

    try:
        config = load_config(args.config)
    except (OSError, ValueError, UnicodeDecodeError) as error:
        _say(args.db, f"Event check (after-report) skipped: config unreadable ({type(error).__name__})")
        return
    _check_events(args.db, config, datetime.now(timezone.utc), reason="after-report", sync=False)


def _run_daily(args: argparse.Namespace) -> None:
    """The daily-routine mail (daily design §7) on the same scheduled task, apart from the reports; never raises."""
    from smith import daily_command
    from smith.config import load_config

    try:
        config = load_config(args.config)
        if not config.get("daily", {}).get("enabled"):
            return
        for line in daily_command.run_due(args.db, config, now=datetime.now(timezone.utc)):
            _say(args.db, line)
    except Exception as error:  # noqa: BLE001 - the daily mail must never block or fail the scheduled task.
        _say(args.db, f"Daily mail crashed: {type(error).__name__}")


def _run_evening(args: argparse.Namespace) -> None:
    """The evening 내일 준비 mail (daily design §16) on the same scheduled task; never raises."""
    from smith import evening_command
    from smith.config import load_config

    try:
        config = load_config(args.config)
        if not config.get("evening", {}).get("enabled"):
            return
        for line in evening_command.run_due(args.db, config, now=datetime.now(timezone.utc)):
            _say(args.db, line)
    except Exception as error:  # noqa: BLE001 - the evening mail must never block or fail the scheduled task.
        _say(args.db, f"Evening mail crashed: {type(error).__name__}")


def _run_health(args: argparse.Namespace) -> None:
    """The weekly health letter (health design §9) on the same scheduled task; never raises."""
    from smith import health_command
    from smith.config import load_config

    try:
        config = load_config(args.config)
        if not config.get("health", {}).get("enabled"):
            return
        for line in health_command.run_due(args.db, config, now=datetime.now(timezone.utc)):
            _say(args.db, line)
    except Exception as error:  # noqa: BLE001 - the health letter must never block or fail the scheduled task.
        _say(args.db, f"Health letter crashed: {type(error).__name__}")


def _run_memory_review(args: argparse.Namespace) -> None:
    """The monthly memory check (FR-52) on the same scheduled task; never raises."""
    from smith import credentials, memory_review
    from smith.config import load_config

    try:
        config = load_config(args.config)
        if not memory_review.settings(config)["enabled"]:
            return
        for line in memory_review.run_due(args.db, config, now=datetime.now(timezone.utc),
                                          recipient=config.get("mail", {}).get("recipient"), credentials=credentials.load_gmail()):
            _say(args.db, line)
    except Exception as error:  # noqa: BLE001 - the memory check must never block or fail the scheduled task.
        _say(args.db, f"Memory check crashed: {type(error).__name__}")


def _run_letter_review(args: argparse.Namespace) -> None:
    """The letter review (FR-63) on the same scheduled task; never raises."""
    from smith import credentials, letter_review
    from smith.config import load_config

    try:
        config = load_config(args.config)
        if not letter_review.settings(config)["enabled"]:
            return
        for line in letter_review.run_due(args.db, config, now=datetime.now(timezone.utc),
                                          recipient=config.get("mail", {}).get("recipient"), credentials_=credentials.load_gmail()):
            _say(args.db, line)
    except Exception as error:  # noqa: BLE001 - the letter review must never block or fail the scheduled task.
        _say(args.db, f"Letter review crashed: {type(error).__name__}")


def _run_trades(args: argparse.Namespace, config: dict[str, Any]) -> None:
    """Approved trades (docs/trading-design.md §5): read approval replies, place and follow orders. Never raises.
    A finished plan changed the holdings, so the Toss snapshot is refreshed right after."""
    from smith import trade_command, trade_store
    from smith.cli import main as cli_main

    if not (config.get("trading") or {}).get("enabled"):
        return
    try:
        with closing(trade_store.connect(trade_command.store_path(args.db))) as conn:
            lines = trade_command.run_pass(conn, config, trade_command.store_path(args.db))
        for line in lines:
            _say(args.db, line)
        if any(line.endswith((": done", ": halted")) or ": done (" in line or ": halted (" in line for line in lines):
            cli_main(["toss", "sync", "--close-missing", "--db", str(args.db)])
    except (Exception, SystemExit) as error:  # noqa: BLE001 - a trade pass must never block or fail a report run.
        _say(args.db, f"Trade run crashed: {type(error).__name__}")


def _publish_once(args: argparse.Namespace) -> int:
    from smith import credentials, delivery
    from smith.cli import main as cli_main
    from smith.config import load_config

    try:
        config = load_config(args.config)
    except (OSError, ValueError, UnicodeDecodeError):
        _say(args.db, f"{args.action}: local config missing or invalid: {args.config}")
        return 2
    tz = config["app"]["timezone"]
    now = datetime.now(timezone.utc)
    slot, missed = None, []
    kind = args.kind or editions.for_day(config, now.astimezone(ZoneInfo(tz)).date())
    if args.since is not None and args.since >= now:
        print("Invalid --since: it must be in the past.")
        return 2
    if args.action == "run-due":
        if not config["reports"]["enabled"]:
            print("Scheduled reports are disabled (reports.enabled = false).")
            return 0
        with closing(ledger.connect(args.db)) as conn:
            for run_ in delivery.recover(conn, now):
                _say(args.db, f"Interrupted run {run_['report_id']} ({run_['slot'] or 'manual'}, was {run_['was']}) closed.")
            changed, marked = delivery.reconcile_schedule(conn, config, now)
            if changed:
                _say(args.db, "Schedule changed; it applies from now" + (
                    f" (passed slot {marked.astimezone(ZoneInfo(tz)):%m-%d %H:%M} will not be sent late)." if marked else "."))
            found = delivery.due(conn, config, now)
        if config.get("mail", {}).get("answer_replies"):
            # Replies to report e-mails: a few Gmail reads every run, a model call only for a real question.
            from smith import mail_command
            try:
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    code = mail_command.answer(args.db, args.config)
                for line in buffer.getvalue().splitlines():
                    _say(args.db, line)              # Answered questions and failures (e.g. an expired grant).
                if code != 0 and not buffer.getvalue():
                    _say(args.db, f"Answering questions failed (exit {code}).")
            except Exception as error:  # noqa: BLE001 - answering questions must never block a report.
                _say(args.db, f"Answering questions crashed: {type(error).__name__}")
        _run_trades(args, config)
        if found is None:
            # The spouse's letter of the last report, if it failed or was cut off after the client's went out (§42).
            _retry_partner_letter(args.db, config, now)
            # Same-day event notes (report design §29): once a day after the check time, apart from the reports.
            _check_events(args.db, config, now, reason="slot", sync=True)
            _sync_dividends(args.db, config, now)   # Weekly, never while a report is due (FR-45).
            _sync_fundamentals(args.db, config, now)   # The holdings' official quarters, weekly as well.
            _sync_law(args.db, now)   # The tax-law watch (FR-54), weekly.
            _sync_spending(args.db, config, now)   # The month's card statement mail (FR-60), around its arrival.
            _sync_official_prices(args.db, config, now)   # The year's official prices (FR-53), from 1 May.
            _alert_operator(args.db, config, now)   # A job failing for days: one note, apart from every letter.
            upcoming = delivery.slots_between(config["reports"], tz, now, now + PREPARE_AHEAD)
            if upcoming:
                # Prepare: research ahead of the scheduled time so the report itself is not delayed.
                upcoming_kind = editions.for_day(config, upcoming[0].date())
                prepared = _research(args.db, now, kind=upcoming_kind, regions=target_regions(config))
                if not prepared.get("reused") and prepared["outcome"] != "skipped":
                    _say(args.db, f"Prepared research for {upcoming[0]:%m-%d %H:%M} ({upcoming_kind}): "
                                  f"{prepared['outcome']}")
                return 0
            review_for = review_slot(config["reports"], tz, now)
            if review_for is not None:
                _review_products(args.db, config, now, editions.for_day(config, review_for.date()))
                return 0
            _say(args.db, "No report due.", log=False)  # Every 15 minutes: not worth a log line.
            return 0
        slot, missed = found
        kind = editions.for_day(config, slot.astimezone(ZoneInfo(tz)).date())
    recipient = config.get("mail", {}).get("recipient")
    stored = credentials.load_gmail()
    if recipient is None or stored is None:
        code = "setup-no-recipient" if recipient is None else "setup-no-gmail-grant"
        _say(args.db, f"{args.action}: missing setup ({code}): [mail] recipient and `smith mail login` are required.")
        if slot is not None:
            delivery.record_failure(args.db, now=now, slot=slot, missed=missed, kind=kind, code=code)
        return 2
    # Refresh data first. Failures are recorded in sync_runs and named in the report's delivery note.
    sync_failures = []
    # A successful snapshot is complete (any failed or malformed response aborts it), so a position it no
    # longer reports was sold and is closed. Without this one sale would block every later sync.
    if cli_main(["toss", "sync", "--close-missing", "--db", str(args.db)]) != 0:
        sync_failures.append("토스증권 보유 내역")
    if cli_main(["evidence", "sync", "--db", str(args.db)]) != 0:
        sync_failures.append("금리·공식 발표")
    if config.get("properties") or config.get("targets"):
        from smith import realestate_command
        if realestate_command.sync(args.db, args.config) != 0:
            sync_failures.append(delivery.DEALS_FEED)
    # Research before claiming the slot (it needs no lease), unless a fresh prepared brief exists.
    researched = _research(args.db, datetime.now(timezone.utc), kind=kind, regions=target_regions(config))
    _say(args.db, f"Research ({kind}) {researched['outcome']}{' (prepared)' if researched.get('reused') else ''}: "
                  f"{researched.get('items', researched.get('error_code'))}")
    brief_id = researched["brief_id"] if researched["outcome"] == "success" else None
    publish_at = datetime.now(timezone.utc)
    only_partner = args.action == "send-now" and args.audience == "partner"
    result = {"status": "skipped", "report_id": None} if only_partner else delivery.publish(
        args.db, recipient=recipient, credentials=stored, now=publish_at, slot=slot, missed=missed, kind=kind, tz=tz,
        sync_failures=sync_failures, narrator=_narrator(args.db, publish_at, brief_id), household=profile(config),
        lineage=lineage(args.config), schedule=config["reports"], since=args.since if args.action == "send-now" else None)
    if not only_partner:
        # The subject can carry an amount (net-worth change); the plain-text log gets only the run id and outcome.
        _say(args.db, f"Report {result['status']}: run {(result.get('report_id') or '-')[:8]} "
                      f"{result.get('error_code') or ''}".rstrip())
        if result.get("subject"):
            print(f"Subject: {result['subject']}")
    partner = _send_partner_letter(args, config, kind=kind, slot=slot, credentials=stored, explicit=only_partner,
                                   snapshot_at=result.get("snapshot_at"), baseline=result.get("baseline"),
                                   brief_id=brief_id)
    if only_partner:
        # The spouse's letter alone (Codex review 2026-11-08): its own outcome is the command's.
        return 0 if partner is not None and partner["status"] == "sent" else 1
    if result["status"] == "sent" and (config.get("backup") or {}).get("dir"):
        _backup_after_send(args.db, config["backup"])
    # The holdings and the evidence were just refreshed: look for events (the US session overnight) without syncing,
    # once the daily mail is out (`_publish`): reading the filings takes minutes and must not delay that mail.
    if args.action == "run-due":
        args.events_after_report = True
    return 0 if result["status"] in ("sent", "skipped") else 1


def _send_partner_letter(args: argparse.Namespace, config: dict[str, Any], *, kind: str, slot: datetime | None,
                         credentials: tuple[str, str, str] | None, explicit: bool,
                         snapshot_at: datetime | None = None, baseline: datetime | None = None,
                         brief_id: str | None = None) -> dict[str, Any] | None:
    """The spouse's own letter of the same edition (report design §42), right after the client's; never raises.
    Only an edition already split goes, and only with `[mail] partner_recipient`; a manual send-now sends it with
    the client's unless `--audience self` (or alone with `--audience partner`). `snapshot_at` is the ledger time the
    client's report was built on, `baseline` what it was compared with and `brief_id` its research. Returns its
    outcome, None when it does not apply or crashed."""
    if args.action == "send-now" and args.audience == "self":
        return None
    if not partner_recipient(config) or not editions.personalized(kind):
        if explicit:
            print("Partner letter not sent: [mail] partner_recipient is not set, or this edition is not split yet.")
        return None
    tz = config["app"]["timezone"]
    return _partner_publish(args.db, config, kind=kind, trigger="manual" if slot is None else "scheduled",
                            day=None if slot is None else slot.astimezone(ZoneInfo(tz)).date(), credentials=credentials,
                            snapshot_at=snapshot_at, baseline=baseline, brief_id=brief_id)


def _partner_publish(db: Path, config: dict[str, Any], *, kind: str, trigger: str, day: Any,
                     credentials: tuple[str, str, str] | None, snapshot_at: datetime | None = None,
                     baseline: datetime | None = None, brief_id: str | None = None) -> dict[str, Any] | None:
    """One partner_letter.publish with its own narrative call (user decision 2026-11-08: one per person), logged;
    never raises (the spouse's letter never blocks the client's report). A retry has no `brief_id`: the narrative then
    takes the newest brief on the same topics (narrative.pinned_brief)."""
    from smith import partner_letter

    now = datetime.now(timezone.utc)

    def narrate(data: dict[str, Any]) -> None:
        # Made only once the letter is claimed and built: the retry check runs every tick and is mostly a no-op.
        _narrator(db, now, brief_id)(data)
    try:
        outcome = partner_letter.publish(db, config, now=now, kind=kind, trigger=trigger, credentials=credentials,
                                         household=profile(config), day=day, narrator=narrate, snapshot_at=snapshot_at,
                                         baseline=baseline)
    except Exception as error:  # noqa: BLE001 - the spouse's letter must never block or fail the client's report.
        _say(db, f"Partner letter crashed: {type(error).__name__}")
        return None
    if not str(outcome["error_code"] or "").startswith("already-"):
        _say(db, f"Partner letter {outcome['status']}: {outcome['run_key'] or '-'} {outcome['error_code'] or ''}".rstrip())
    return outcome


def _retry_partner_letter(db: Path, config: dict[str, Any], now: datetime) -> None:
    """The spouse's letter of the last scheduled report that went out or may have (sent or unknown), when the
    letter failed or never ran (Codex review 2026-11-08: its retries must not hang on the client's slot, which is
    settled once delivered or possibly delivered; the client's mail is never sent again here). Only within
    PARTNER_RETRY_WINDOW of that slot; its claim refuses a letter already sent or possibly sent, and one out of
    attempts."""
    from smith import credentials

    if not partner_recipient(config):
        return
    with closing(ledger.connect_read_only(db)) as conn:
        runs = [r for r in ledger.report_runs(conn, limit=50)
                if r["trigger"] == "scheduled" and r["status"] in ("sent", "unknown") and r.get("slot")]
    last = max(runs, key=lambda r: r["slot"], default=None)
    if last is None or not editions.personalized(last["kind"]):
        return
    slot = datetime.fromisoformat(last["slot"])
    if now - slot > PARTNER_RETRY_WINDOW:
        return
    _partner_publish(db, config, kind=last["kind"], trigger="scheduled",
                     day=slot.astimezone(ZoneInfo(config["app"]["timezone"])).date(), credentials=credentials.load_gmail())


def _check_events(db: Path, config: dict[str, Any], now: datetime, *, reason: str, sync: bool) -> None:
    """The same-day event notes (smith.events, report design §29): at the daily check time (`reason` "slot", once a
    day) or right after a report ("after-report"). Research runs in the headless sandbox; a failure is logged and
    the event retried at a later check. Never blocks the reports."""
    from smith import credentials, disclosure_insight, events

    if not (config.get("events") or {}).get("enabled"):
        return
    try:
        if reason == "slot":
            with closing(ledger.connect(db)) as conn:
                if events.slot_due(conn, config, now) is None:
                    return
        outcomes = events.check(db, config, now=now, reason=reason, sync=sync, researcher=events.research_event,
                                recipient=config.get("mail", {}).get("recipient"), credentials=credentials.load_gmail(),
                                secrets=credentials.all_secrets(), say=lambda message: _say(db, message),
                                dart_key=credentials.load_api_key("dart"),
                                # The SEC asks for a contact in the User-Agent: the client's own address (user decision 2026-10-29).
                                sec_contact=config.get("mail", {}).get("recipient"),
                                interpreter=disclosure_insight.interpret,
                                also_to=[partner_recipient(config)] if partner_recipient(config) else None)
        for outcome in outcomes:
            # The detail can be the subject (an amount): the log gets the key and the status only.
            _say(db, f"Event {outcome['key']}: {outcome['status']}"
                     + (f" ({outcome['detail']})" if outcome["status"] != "sent" and outcome.get("detail") else "")
                     + (f" without the reading: {outcome['research_error']}" if outcome.get("research_error") else ""))
        if not outcomes:
            _say(db, f"Event check ({reason}): nothing", log=reason != "slot")
    except Exception as error:  # noqa: BLE001 - an event check must never block or fail a report run.
        _say(db, f"Event check crashed: {type(error).__name__}")


def _alert_operator(db: Path, config: dict[str, Any], now: datetime) -> None:
    """Mail the operator once when the run log shows a job failing for days (`ops_alert`). Never raises."""
    from smith import credentials, ops_alert
    try:
        outcome = ops_alert.publish(db, config, now=now, recipient=config.get("mail", {}).get("recipient"),
                                    credentials=credentials.load_gmail())
    except Exception as error:  # noqa: BLE001 - the note must never block the run that follows.
        # "note" keeps this line out of the failing-job streams: the note must not report on itself.
        _say(db, f"Operator note crashed: {type(error).__name__}")
        return
    if outcome is not None:
        _say(db, f"Operator note {outcome['status']}: {outcome['run_key']} {outcome['error_code'] or ''}".rstrip())


def _backup_after_send(db: Path, settings: dict[str, Any]) -> None:
    """A verified ledger copy after each sent report; a failed copy is logged and never fails the run."""
    from smith import backup_command

    try:
        path, _, _ = backup_command.backup(db, Path(settings["dir"]), now=datetime.now(timezone.utc),
                                           keep=settings.get("keep", backup_command.DEFAULT_KEEP))
    except (backup_command.BackupError, OSError) as error:
        _say(db, f"Backup failed: {type(error).__name__}: {error}")
        return
    _say(db, f"Backup written: {path.name}")
