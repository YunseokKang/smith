"""The operator's note: one short mail when an unattended job has been failing for days (`runlog.ALERT_AFTER`).

It is apart from every client letter: it reports nothing about money or health, only that a job stopped and what to do.
The same set of failing jobs is mailed once, then once more each ISO week while it lasts; a set with another job in
it is a new note. Sent only to the configured recipient, never to the spouse.
"""
import hashlib
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any

from smith import gmail, ledger, runlog
from smith.config import local_time

PRODUCT = "ops"
LEASE, MAX_ATTEMPTS = timedelta(minutes=10), 3
PREFIX = "[Smith][운영]"
Sender = Callable[..., str]
# What the client calls the job, and the first thing to try. No hint: `smith doctor` shows the latest error.
NAMES = {
    "evernote": ("Evernote 노트 동기화", "Aside 브라우저에서 Evernote에 로그인돼 있는지 확인하고, 마지막 기록에 other-tab-open이 보이면 Aside에 열려 있는 "
                 "Evernote 탭을 모두 닫아 주세요. 다음 새벽 동기화부터 다시 읽습니다."),
    "keep": ("Keep 노트 동기화", "Google 테이크아웃 보관 파일이 Drive에 올라오는지 확인한 뒤 `smith keep sync`를 실행해 보세요."),
    "contacts": ("주소록 동기화", "`smith contacts sync`를 실행해 보세요."),
    "fitbit": ("Fitbit 활동 기록 동기화", "`smith health fitbit status`로 연결 상태를 확인해 보세요."),
    "dividends": ("배당 자료 수집", ""),
    "law watch": ("세법 개정 확인", ""),
    "event check": ("공시·금리 당일 안내 점검", ""),
    "spending": ("카드 명세서 읽기", ""),
    "official prices": ("공시가격 수집", ""),
    "daily news": ("아침 메일 뉴스 준비", ""),
    "daily mail": ("아침 메일", ""),
    "evening mail": ("저녁 메일", ""),
    "evening talk": ("저녁 메일 이야깃거리 준비", ""),
    "evening picks": ("저녁 메일 넷플릭스 추천 준비", ""),
    "spending classify": ("카드 지출 분류", ""),
    "research": ("리포트 조사", ""),
    "research ahead": ("리포트 사전 조사", ""),
    "narrative": ("리포트 서술", ""),
    "backup": ("원장 백업", ""),
}


def due(lines: list[tuple[datetime, str]], *, now: datetime) -> list[dict[str, Any]]:
    """The failing jobs old enough to tell the operator about."""
    return [f for f in runlog.failing(lines, now=now) if f["alert"]]


def run_key(failures: list[dict[str, Any]], *, now: datetime, tz: str) -> str:
    """One note per set of failing jobs and ISO week: the same failure is repeated weekly, not every 15 minutes. The
    streak's start is not in the key: the log is read back `runlog.KEEP` only, so a failure older than that would get
    a new start, and a new note, every day (Codex review 2026-12-03)."""
    year, week, _ = local_time(now, tz).isocalendar()
    jobs = "|".join(sorted(f["stream"] for f in failures))
    return f"ops:{hashlib.sha256(jobs.encode('utf-8')).hexdigest()[:10]}:{year}-W{week:02d}"


def render(failures: list[dict[str, Any]], *, now: datetime, tz: str) -> tuple[str, str, str]:
    """(subject, html, text) of the note."""
    names = [NAMES.get(f["stream"], (f["stream"], ""))[0] for f in failures]
    subject = f"{PREFIX} {len(failures)}개 작업이 3일 넘게 멈춰 있습니다: {', '.join(names)}"
    blocks, plain = [], []
    for failure, name in zip(failures, names):
        days = (now - failure["since"]).days
        since = local_time(failure["since"], tz)
        hint = NAMES.get(failure["stream"], ("", ""))[1]
        blocks.append(
            f'<div style="border:1px solid #ddd;border-radius:8px;padding:12px;margin:10px 0">'
            f'<div style="font-weight:700">{escape(name)}</div>'
            f'<div>{since:%m월 %d일}부터 {days}일째 실패하고 있습니다({failure["count"]}번 시도).</div>'
            f'<div style="color:#666;word-break:break-all">마지막 기록: {escape(failure["message"])}</div>'
            + (f'<div style="margin-top:6px">{escape(hint)}</div>' if hint else "") + "</div>")
        plain.append(f"- {name}: {since:%m월 %d일}부터 {days}일째 실패({failure['count']}번 시도). "
                     f"마지막 기록: {failure['message']}" + (f" {hint}" if hint else ""))
    closing_line = "자세한 상태는 PC에서 `smith doctor`로 볼 수 있습니다. 고쳐지면 이 안내는 더 오지 않습니다."
    html = (f'<div style="font-family:sans-serif;font-size:14px;line-height:1.6;max-width:560px">'
            f'<p>Smith가 스스로 고치지 못하는 고장이 있어 알려 드립니다. 편지 내용과는 별개의 운영 안내입니다.</p>'
            f'{"".join(blocks)}<p style="color:#666">{escape(closing_line)}</p></div>')
    text = "Smith가 스스로 고치지 못하는 고장이 있어 알려 드립니다.\n\n" + "\n".join(plain) + f"\n\n{closing_line}"
    return subject, html, text


def publish(db: Path, config: dict[str, Any], *, now: datetime, recipient: str | None,
            credentials: tuple[str, str, str] | None, sender: Sender = gmail.send,
            log: Path | None = None) -> dict[str, Any] | None:
    """Mail the operator about jobs failing for days. Returns None when nothing is due or this week's note went out,
    else {"status", "run_key", "error_code"}. Never raises for a missing log: no log means nothing has run."""
    try:
        lines = runlog.read(log or runlog.path(db), now=now)
    except OSError:
        return None
    failures = due(lines, now=now)
    if not failures:
        return None
    tz = config["app"]["timezone"]
    key = run_key(failures, now=now, tz=tz)
    with closing(ledger.connect(db)) as conn:
        token, outcome = ledger.claim_daily_run(conn, run_key=key, day=local_time(now, tz).date(), run_id=uuid.uuid4().hex,
                                                trigger="scheduled", now=now, lease=LEASE, max_attempts=MAX_ATTEMPTS,
                                                product=PRODUCT)
    if token is None:
        return None if outcome.startswith("already-") or outcome == "in-progress" else _result(outcome, key, outcome)
    if recipient is None or credentials is None:
        return _finish(db, key, token, "building", "failed", error_code="no-mail-setup")
    subject, html, text = render(failures, now=now, tz=tz)
    with closing(ledger.connect(db)) as conn:
        # Committed before the request, as for every mail: a run that dies after Gmail accepted it never sends again.
        held = ledger.advance_daily_run(conn, run_key=key, token=token, from_status="building", status="sending",
                                        subject=subject, html_sha256=hashlib.sha256(html.encode("utf-8")).hexdigest())
    if not held:
        return _result("skipped", key, "claim-lost")
    try:
        message_id = sender(credentials, recipient=recipient, subject=subject, html=html, text=text)
    except gmail.MailError as error:
        return _finish(db, key, token, "sending", "unknown" if error.uncertain else "failed", error_code=error.code)
    return _finish(db, key, token, "sending", "sent", message_id=message_id)


def _finish(db: Path, key: str, token: str, from_status: str, status: str, *, error_code: str | None = None,
            message_id: str | None = None) -> dict[str, Any]:
    with closing(ledger.connect(db)) as conn:
        ledger.advance_daily_run(conn, run_key=key, token=token, from_status=from_status, status=status,
                                 error_code=error_code, message_id=message_id, finished_at=datetime.now(timezone.utc))
    return _result(status, key, error_code)


def _result(status: str, key: str, error_code: str | None) -> dict[str, Any]:
    return {"status": status, "run_key": key, "error_code": error_code}
