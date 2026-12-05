"""Validate bootstrap settings; this module has no external side effects."""
import re
from datetime import date, datetime, time
from pathlib import Path
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from smith import editions

# The household's local timezone for commands that run without a config file (preview, advise, summary).
DEFAULT_TIMEZONE = "Asia/Seoul"
WEEKDAYS = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
# The client's stated risk appetite, passed to the narrative (FR-07: growth-oriented by default).
RISK_PREFERENCES = ("conservative", "balanced", "growth", "growth_aggressive")
CONFIG_VERSION = 1
# Every known key: a typo (e.g. `answer_reply`) is an error instead of a silently ignored setting.
KNOWN_KEYS = {
    "app": {"timezone", "financial_access"},
    "advice": {"risk_preference", "include_alternatives", "require_macro_context"},
    "privacy": {"remove_personal_identifiers"},
    "reports": {"enabled", "weekdays", "time", "delivery", "editions"},
    # partner_recipient: the spouse's own financial letters and a copy of the event notes (FR-51, report design §42).
    "mail": {"recipient", "answer_replies", "partner_recipient"},
    "household": {"birth_year", "birth_month", "partner_birth_year", "partner_birth_month", "retirement_monthly_spend",
                  "marriage_registered", "marriage_date", "cohabiting", "partner_annual_gross_salary",
                  "annual_gross_salary", "retirement_age", "emergency_months",
                  "occupational_plan", "occupational_institution", "occupational_average_wage",
                  "occupational_service_start",
                  # The spouse's employer plan, read like the client's for the household pension stack (§42).
                  "partner_occupational_plan", "partner_occupational_institution", "partner_occupational_average_wage",
                  "partner_occupational_service_start",
                  "emergency_months_confirmed"},
    "backup": {"dir", "keep"},
    # Same-day event notes (report design §29): the daily check time and the holdings' move that counts.
    "events": {"enabled", "check_time", "portfolio_move_pct"},
    # The daily-routine mail (daily design §2, §3.1, §7): schedule, news topics, the district for weather and the
    # household's airway sensitivity that moves air-quality and pollen cautions one grade earlier.
    "daily": {"enabled", "time", "weekdays", "news_count", "news_topics", "news_interests", "airways_sensitive", "weather",
              "contact_reminders", "owns_car"},
    # The weekly health letter (health design §3, §9): the Sunday plan, the optional midweek check, the rotation
    # of topics and the client's priority goals shown on the dashboard line.
    "health": {"enabled", "weekday", "time", "topics", "goals", "midweek"},
    # The evening 내일 준비 mail (daily design §16): its time and days, how the reader calls his wife, the talk kinds.
    "evening": {"enabled", "time", "weekdays", "partner", "talk_kinds", "commute_hours", "rest_hours", "netflix", "sleep"},
    # Approval-gated Toss orders (trading design §8). The adviser stays read-only (`app.financial_access`); only the
    # trade executor orders, and only for a plan the client approved with an authenticator code.
    "trading": {"enabled", "account", "max_order_krw", "max_daily_krw", "plan_ttl_minutes", "limit_band_pct",
                "drift_halt_pct"},
    # Evernote through the Aside browser (daily design §13.1): the nightly read and the allowlist of sources.
    "evernote": {"enabled", "time", "notebooks", "spaces"},
    # Personal counsel (FR-49, docs/counsel-design.md): mails the client writes to themselves under `prefix` are
    # answered as a warm senior would; `max_notes` bounds the client's notes one answer may read.
    "counsel": {"enabled", "prefix", "max_notes", "reader"},
    # The monthly memory check (FR-52): the first `weekday` of each month at `time`, `size` facts per mail.
    "memory_review": {"enabled", "weekday", "time", "size"},
    # The letter review (FR-63): every `every_weeks` weeks on `weekday` at `time` the finance letters are read from outside.
    "letter_review": {"enabled", "weekday", "time", "every_weeks"},
    # Restaurant picks (FR-55, daily design §17): picks for tomorrow's places in the evening mail, the Google
    # cross-check when a key is stored, and areas never read (home, the office).
    "dining": {"evening", "google", "skip_areas"},
    # Weekend outings (FR-57, daily design §18): the range read when a question names no 구·시 (whole provinces
    # 서울·경기·인천 or city/district names; local only, it hints at home) and the Thursday evening card switch.
    "outing": {"default_areas", "evening"},
}
COUNSEL_PREFIX = re.compile(r"^\[[0-9A-Za-z가-힣]{1,20}\]$")
HEALTH_MIDWEEK_KEYS = {"enabled", "weekday", "time"}
HEALTH_TOPICS = ("vascular", "uric-weight", "nutrition-gut", "balance", "stomach-habits")
HEALTH_GOALS = ("posture", "body_fat", "ldl", "uric_acid", "vitamin_d", "weight", "blood_pressure", "glucose")
DAILY_WEATHER_KEYS = {"lat", "lon", "air_station", "air_region", "pollen_area_no", "warning_keywords", "label"}
DAILY_WEATHER_OPTIONAL = {"label"}   # The district name the mail shows as the weather's basis ("성남시 분당구").
# `lease_exit`: how the client plans to return a lease deposit on this home ("relet": a new tenant, the default;
# "sell": the home is sold when the lease ends, client e-mail 2026-10-19). `residence_years`: whole years the
# owner's household has lived in the home (client e-mail 2026-10-21): with two or more, and two years held, the
# one-home exemption is the figure the reports lead with.
PROPERTY_KEYS = {"lawd_cd", "dong", "apt_name", "exclusive_area_m2", "acquired_year", "acquired_price", "lease_exit",
                 "residence_years"}
# `[targets."<key>"]`: the complexes the household may move to (report design §18.3). Same official-data
# matching as a property, plus a label for the report, a region (city/district) for research questions, and
# a reference price (an asking or sale-launch price the client enters) for a complex with no recorded trades.
TARGET_KEYS = {"label", "lawd_cd", "dong", "apt_name", "exclusive_area_m2", "region", "reference_price"}


def local_time(moment: datetime, tz_name: str = DEFAULT_TIMEZONE) -> datetime:
    """The same instant in the household timezone. Calculations take calendar dates (cash-flow start
    and end, goal dates) from `as_of.date()`, so `as_of` must be local: 06:00 KST is the previous day
    in UTC. Storage still normalizes every time to UTC."""
    return moment.astimezone(ZoneInfo(tz_name))


def load_config(path: Path) -> dict:
    # Notepad and PowerShell 5.1 write a UTF-8 BOM, which tomllib rejects; accept it for edited files.
    config = tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    _check_keys(config)
    for section in ("app", "advice", "privacy", "reports"):
        if not isinstance(config.get(section), dict):
            raise ValueError(f"Missing section: {section}")
    app, advice, privacy, reports = (config[s] for s in ("app", "advice", "privacy", "reports"))
    if app.get("financial_access") != "read_only":
        raise ValueError("Financial access must remain read_only")
    try:
        ZoneInfo(app.get("timezone", ""))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValueError("Invalid timezone") from None
    if advice.get("risk_preference", "growth_aggressive") not in RISK_PREFERENCES:
        raise ValueError(f"advice.risk_preference must be one of {', '.join(RISK_PREFERENCES)}")
    for section, field in ((privacy, "remove_personal_identifiers"),
                           (advice, "include_alternatives"), (advice, "require_macro_context")):
        if section.get(field) is not True:
            raise ValueError(f"{field} must be true")
    if not isinstance(reports.get("enabled"), bool):
        raise ValueError("reports.enabled must be a boolean")
    days = reports.get("weekdays")
    if (not isinstance(days, list) or not days
            or any(not isinstance(d, str) or d not in WEEKDAYS for d in days)
            or len(set(days)) != len(days)):
        raise ValueError("weekdays must contain unique weekday names")
    clock = reports.get("time")
    if not isinstance(clock, str) or len(clock) != 5 or clock[2] != ":":
        raise ValueError("Report time must be HH:MM")
    try:
        parsed = time.fromisoformat(clock)
        if parsed.tzinfo is not None:
            raise ValueError()
    except ValueError:
        raise ValueError("Report time must be a valid HH:MM") from None
    if reports.get("delivery") != "gmail":
        raise ValueError("Only the planned gmail delivery is supported by this scaffold")
    plan = reports.get("editions", {})
    if not isinstance(plan, dict):
        raise ValueError("reports.editions must be a table of weekday = edition")
    for day, edition in plan.items():
        # A plan may name days that are not scheduled now (a day paused in `weekdays` keeps its theme).
        if day not in WEEKDAYS:
            raise ValueError(f"reports.editions.{day}: not a weekday name")
        if edition not in editions.KINDS:
            raise ValueError(f"reports.editions.{day} must be one of {', '.join(editions.KINDS)}")
    mail = config.get("mail", {})
    if not isinstance(mail, dict) or ("recipient" in mail and not _is_email(mail["recipient"])):
        raise ValueError("mail.recipient must be one email address")
    if not isinstance(mail.get("answer_replies", False), bool):
        raise ValueError("mail.answer_replies must be a boolean")
    spouse = mail.get("partner_recipient")
    if spouse is not None and (not _is_email(spouse) or not _is_email(mail.get("recipient"))
                               or spouse.lower() == mail["recipient"].lower()):
        raise ValueError("mail.partner_recipient must be one address other than mail.recipient (which must be set)")
    _check_household(config.get("household", {}))
    _check_backup(config.get("backup", {}))
    _check_events(config.get("events", {}))
    _check_daily(config.get("daily", {}))
    _check_health(config.get("health", {}))
    _check_evening(config.get("evening", {}))
    _check_trading(config.get("trading", {}))
    _check_evernote(config.get("evernote", {}))
    _check_counsel(config.get("counsel", {}))
    _check_memory_review(config.get("memory_review", {}))
    _check_letter_review(config.get("letter_review", {}))
    _check_dining(config.get("dining", {}))
    _check_outing(config.get("outing", {}))
    if "properties" in config or "targets" in config:
        from smith.realestate import RealEstateError, validate_properties, validate_targets
        try:
            validate_properties(config.get("properties") or {})
            validate_targets(config.get("targets") or {})
        except RealEstateError as error:
            raise ValueError(f"Invalid property setting ({error.code})") from None
    return config


def _check_keys(config: dict) -> None:
    if config.get("config_version", CONFIG_VERSION) != CONFIG_VERSION:
        raise ValueError(f"config_version must be {CONFIG_VERSION}")
    unknown = sorted(set(config) - set(KNOWN_KEYS) - {"properties", "targets", "config_version"})
    for section, keys in KNOWN_KEYS.items():
        if isinstance(config.get(section), dict):
            unknown += [f"{section}.{key}" for key in sorted(set(config[section]) - keys)]
    properties = config.get("properties")
    if isinstance(properties, dict):
        unknown += [f"properties.{ref}.{key}" for ref, spec in sorted(properties.items()) if isinstance(spec, dict)
                    for key in sorted(set(spec) - PROPERTY_KEYS)]
    targets = config.get("targets")
    if isinstance(targets, dict):
        unknown += [f"targets.{ref}.{key}" for ref, spec in sorted(targets.items()) if isinstance(spec, dict)
                    for key in sorted(set(spec) - TARGET_KEYS)]
    if unknown:
        raise ValueError(f"Unknown setting(s): {', '.join(unknown)}")


def _check_household(household: object) -> None:
    """Optional `[household]` facts: wrong types would silently change tax and retirement figures."""
    if not isinstance(household, dict):
        raise ValueError("household must be a table")
    for field in ("birth_year", "partner_birth_year"):
        value = household.get(field)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or not 1900 <= value <= 2100):
            raise ValueError(f"household.{field} must be a year")
    for field in ("birth_month", "partner_birth_month"):
        month = household.get(field)
        if month is not None and (not isinstance(month, int) or isinstance(month, bool) or not 1 <= month <= 12):
            raise ValueError(f"household.{field} must be a month from 1 to 12")
    for prefix in ("", "partner_"):
        plan = household.get(f"{prefix}occupational_plan")
        if plan is not None and plan not in ("db", "dc"):
            raise ValueError(f'household.{prefix}occupational_plan must be "db" or "dc"')
        institution = household.get(f"{prefix}occupational_institution")
        if institution is not None and (not isinstance(institution, str) or not institution.strip()):
            raise ValueError(f"household.{prefix}occupational_institution must be non-empty text")
        start = household.get(f"{prefix}occupational_service_start")
        if start is not None and not isinstance(start, date):
            try:
                date.fromisoformat(start)
            except (TypeError, ValueError):
                raise ValueError(f"household.{prefix}occupational_service_start must be a date (YYYY-MM-DD)") from None
    for field in ("retirement_monthly_spend", "annual_gross_salary", "partner_annual_gross_salary", "occupational_average_wage",
                  "partner_occupational_average_wage"):
        amount = household.get(field)
        if amount is not None and (not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0):
            raise ValueError(f"household.{field} must be a positive whole number of won")
    for field in ("marriage_registered", "cohabiting", "emergency_months_confirmed"):
        if not isinstance(household.get(field, False), bool):
            raise ValueError(f"household.{field} must be a boolean")
    # The wedding day (FR-53): the comprehensive tax treats each spouse as their own household for ten years after it.
    wedding = household.get("marriage_date")
    if wedding is not None and not isinstance(wedding, date):
        try:
            date.fromisoformat(wedding)
        except (TypeError, ValueError):
            raise ValueError("household.marriage_date must be a date (YYYY-MM-DD)") from None
    age = household.get("retirement_age")
    if age is not None and (not isinstance(age, int) or isinstance(age, bool) or not 40 <= age <= 90):
        raise ValueError("household.retirement_age must be an age from 40 to 90")
    months = household.get("emergency_months")
    if months is not None and (not isinstance(months, int) or isinstance(months, bool) or not 1 <= months <= 12):
        raise ValueError("household.emergency_months must be a whole number of months from 1 to 12")


def _check_backup(backup: object) -> None:
    """Optional `[backup]`: where `run-due` copies the ledger after each sent report, and how many to keep."""
    if not isinstance(backup, dict):
        raise ValueError("backup must be a table")
    if "dir" in backup and (not isinstance(backup["dir"], str) or not backup["dir"].strip()):
        raise ValueError("backup.dir must be a folder path")
    keep = backup.get("keep", 1)
    if not isinstance(keep, int) or isinstance(keep, bool) or not 1 <= keep <= 1000:
        raise ValueError("backup.keep must be a whole number from 1 to 1000")


def _check_trading(trading: object) -> None:
    """Optional `[trading]` (trading design §8): limits that neither mail nor a model can change."""
    if not isinstance(trading, dict):
        raise ValueError("trading must be a table")
    if not isinstance(trading.get("enabled", False), bool):
        raise ValueError("trading.enabled must be a boolean")
    account = trading.get("account")
    if account is not None and not (isinstance(account, str) and re.fullmatch(r"toss-[0-9a-f]{8}", account)):
        raise ValueError("trading.account must be an account key like toss-0123abcd")
    for key, low, high, default in (("max_order_krw", 10_000, 99_000_000, 5_000_000),
                                    ("max_daily_krw", 10_000, 99_000_000, 10_000_000),
                                    ("plan_ttl_minutes", 10, 720, 60), ("limit_band_pct", 0, 3, 1.0),
                                    ("drift_halt_pct", 0.5, 10, 3.0)):
        value = trading.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"trading.{key} must be a number from {low} to {high}")
    if trading.get("max_daily_krw", 10_000_000) < trading.get("max_order_krw", 5_000_000):
        raise ValueError("trading.max_daily_krw must not be below trading.max_order_krw")


def _check_evernote(evernote: object) -> None:
    """Optional `[evernote]` (daily design §13.1): whether `run-due` reads Evernote nightly, the local time, and the
    notebooks and spaces it may read (by their names in Evernote; anything else stays unread)."""
    if not isinstance(evernote, dict):
        raise ValueError("evernote must be a table")
    if not isinstance(evernote.get("enabled", False), bool):
        raise ValueError("evernote.enabled must be a boolean")
    clock = evernote.get("time", "03:00")
    try:
        if not isinstance(clock, str) or len(clock) != 5 or time.fromisoformat(clock).tzinfo is not None:
            raise ValueError()
    except ValueError:
        raise ValueError("evernote.time must be HH:MM") from None
    for key in ("notebooks", "spaces"):
        names = evernote.get(key, [])
        if (not isinstance(names, list) or len(names) > 20 or len(set(names)) != len(names)
                or any(not isinstance(n, str) or not n.strip() or len(n) > 100 for n in names)):
            raise ValueError(f"evernote.{key} must list up to 20 distinct names")
    if evernote.get("enabled") and not (evernote.get("notebooks") or evernote.get("spaces")):
        raise ValueError("evernote.enabled needs at least one notebook or space")


def _check_counsel(counsel: object) -> None:
    """Optional `[counsel]` (FR-49): whether self-addressed mails are answered, the subject prefix that marks one
    (one bracketed word, `[상담]` by default) and how many of the client's notes an answer may read (1~20)."""
    if not isinstance(counsel, dict):
        raise ValueError("counsel must be a table")
    if not isinstance(counsel.get("enabled", False), bool):
        raise ValueError("counsel.enabled must be a boolean")
    prefix = counsel.get("prefix", "[상담]")
    if not isinstance(prefix, str) or not COUNSEL_PREFIX.fullmatch(prefix):
        raise ValueError("counsel.prefix must be one bracketed word of letters or digits, for example [상담]")
    notes = counsel.get("max_notes", 8)
    if isinstance(notes, bool) or not isinstance(notes, int) or not 1 <= notes <= 20:
        raise ValueError("counsel.max_notes must be a whole number from 1 to 20")
    if not isinstance(counsel.get("reader", False), bool):   # The first reader adds minutes; off unless asked (2026-11-01).
        raise ValueError("counsel.reader must be a boolean")


def _check_events(events: object) -> None:
    """Optional `[events]` (report design §29): whether same-day event notes go out, the local time of the daily
    check, and the day's move of the listed holdings (percent) that counts as an event."""
    if not isinstance(events, dict):
        raise ValueError("events must be a table")
    if not isinstance(events.get("enabled", False), bool):
        raise ValueError("events.enabled must be a boolean")
    clock = events.get("check_time", "16:10")
    try:
        if not isinstance(clock, str) or len(clock) != 5 or time.fromisoformat(clock).tzinfo is not None:
            raise ValueError()
    except ValueError:
        raise ValueError("events.check_time must be HH:MM") from None
    pct = events.get("portfolio_move_pct", 2.0)
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0.5 <= pct <= 20:
        raise ValueError("events.portfolio_move_pct must be a number from 0.5 to 20")


def _check_evening(evening: object) -> None:
    """Optional `[evening]` (daily design §16): whether the 내일 준비 mail goes out, its local time and days, the word
    the mail uses for the reader's wife, and which talk kinds rotate (default all six)."""
    from smith.talk import KINDS

    if not isinstance(evening, dict):
        raise ValueError("evening must be a table")
    for key in ("enabled", "netflix", "sleep"):
        if not isinstance(evening.get(key, False), bool):
            raise ValueError(f"evening.{key} must be a boolean")
    clock = evening.get("time", "21:00")
    try:
        if not isinstance(clock, str) or len(clock) != 5 or time.fromisoformat(clock).tzinfo is not None:
            raise ValueError()
    except ValueError:
        raise ValueError("evening.time must be HH:MM") from None
    days = evening.get("weekdays", sorted(WEEKDAYS))
    if not isinstance(days, list) or not days or any(d not in WEEKDAYS for d in days):
        raise ValueError("evening.weekdays must list weekday names")
    partner = evening.get("partner", "아내")
    if not isinstance(partner, str) or not partner.strip() or len(partner) > 10:
        raise ValueError("evening.partner must be a short word such as 아내")
    kinds = evening.get("talk_kinds", list(KINDS))
    if not isinstance(kinds, list) or not kinds or any(k not in KINDS for k in kinds):
        raise ValueError(f"evening.talk_kinds must list some of {', '.join(KINDS)}")
    for key in ("commute_hours", "rest_hours"):   # Two [start, end] hour pairs: morning and evening.
        spans = evening.get(key, [[7, 9], [18, 20]])
        if (not isinstance(spans, list) or len(spans) != 2
                or any(not isinstance(s, list) or len(s) != 2 or any(isinstance(h, bool) or not isinstance(h, int) for h in s)
                       or not 0 <= s[0] <= s[1] <= 23 for s in spans)):
            raise ValueError(f"evening.{key} must be two [start, end] hour pairs such as [[7, 9], [18, 20]]")


def _check_dining(dining: object) -> None:
    """Optional `[dining]` (FR-55): `evening` and `google` switches (default on), `skip_areas` a list of short names."""
    if not isinstance(dining, dict):
        raise ValueError("dining must be a table")
    for key in ("evening", "google"):
        if not isinstance(dining.get(key, True), bool):
            raise ValueError(f"dining.{key} must be a boolean")
    skip = dining.get("skip_areas", [])
    if not isinstance(skip, list) or any(not isinstance(a, str) or not a.strip() or len(a) > 20 for a in skip):
        raise ValueError("dining.skip_areas must list short area names such as 판교")


def _check_outing(outing: object) -> None:
    """Optional `[outing]` (FR-57): `default_areas` lists 서울·경기·인천 or 시·군·구 names; `evening` (default on)."""
    if not isinstance(outing, dict):
        raise ValueError("outing must be a table")
    if not isinstance(outing.get("evening", True), bool):
        raise ValueError("outing.evening must be a boolean")
    areas = outing.get("default_areas", ["서울"])
    if (not isinstance(areas, list) or not areas
            or any(not isinstance(a, str) or not (a in ("서울", "경기", "인천") or (2 <= len(a) <= 10 and a[-1] in "시군구"))
                   for a in areas)):
        raise ValueError("outing.default_areas must list 서울, 경기, 인천 or 시·군·구 names such as 과천시")


def _check_daily(daily: object) -> None:
    """Optional `[daily]` (daily design §7): the morning mail's schedule and news topics, plus `[daily.weather]`, the
    district-level location every weather source is asked about (a point for the KMA grid, an AirKorea station, a
    dust-forecast region, a pollen area code, the words that make a warning relevant)."""
    if not isinstance(daily, dict):
        raise ValueError("daily must be a table")
    for key in ("enabled", "airways_sensitive", "owns_car"):
        if not isinstance(daily.get(key, False), bool):
            raise ValueError(f"daily.{key} must be a boolean")
    clock = daily.get("time", "06:00")
    try:
        if not isinstance(clock, str) or len(clock) != 5 or time.fromisoformat(clock).tzinfo is not None:
            raise ValueError()
    except ValueError:
        raise ValueError("daily.time must be HH:MM") from None
    days = daily.get("weekdays", sorted(WEEKDAYS))
    if not isinstance(days, list) or not days or any(d not in WEEKDAYS for d in days):
        raise ValueError("daily.weekdays must list weekday names")
    count = daily.get("news_count", 5)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10:
        raise ValueError("daily.news_count must be a whole number from 1 to 10")
    topics = daily.get("news_topics", [])
    if not isinstance(topics, list) or len(topics) > 10 or any(not isinstance(t, str) or not t.strip() for t in topics):
        raise ValueError("daily.news_topics must be up to 10 short texts")
    interests = daily.get("news_interests", [])
    if not isinstance(interests, list) or len(interests) > 8 or any(
            not isinstance(t, str) or not t.strip() or len(t) > 30 for t in interests):
        raise ValueError("daily.news_interests must be up to 8 short texts of at most 30 characters")
    if daily.get("contact_reminders", "noted") not in ("starred", "noted", "all"):
        raise ValueError("daily.contact_reminders must be starred, noted or all")
    if "weather" not in daily:
        return
    spot = daily["weather"]
    if not isinstance(spot, dict):
        raise ValueError("daily.weather must be a table")
    unknown = sorted(set(spot) - DAILY_WEATHER_KEYS)
    missing = sorted(DAILY_WEATHER_KEYS - DAILY_WEATHER_OPTIONAL - set(spot))
    if unknown or missing:
        raise ValueError("daily.weather: " + "; ".join(p for p in (f"unknown {', '.join(unknown)}" if unknown else "",
                                                                 f"missing {', '.join(missing)}" if missing else "") if p))
    lat, lon = spot["lat"], spot["lon"]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (lat, lon)) or not (33 <= lat <= 39 and 124 <= lon <= 132):
        raise ValueError("daily.weather.lat/lon must be a point in Korea (a district office, not a home address)")
    for key in ("air_station", "air_region", "pollen_area_no", "label"):
        if key in spot and (not isinstance(spot[key], str) or not spot[key].strip()):
            raise ValueError(f"daily.weather.{key} must be text")
    words = spot["warning_keywords"]
    if not isinstance(words, list) or not words or any(not isinstance(w, str) or not w.strip() for w in words):
        raise ValueError("daily.weather.warning_keywords must list the district's names, such as [\"경기\", \"성남\"]")


def _check_health(health: object) -> None:
    """Optional `[health]` (health design §9): the Sunday letter's weekday and time, the optional `[health.midweek]`
    check, the topic rotation and the goals the dashboard line tracks."""
    if not isinstance(health, dict):
        raise ValueError("health must be a table")
    _check_letter_slot("health", health, "sunday", "07:00")
    topics = health.get("topics", list(HEALTH_TOPICS))
    if not isinstance(topics, list) or not topics or any(t not in HEALTH_TOPICS for t in topics) or len(set(topics)) != len(topics):
        raise ValueError(f"health.topics must list distinct topics from {', '.join(HEALTH_TOPICS)}")
    goals = health.get("goals", [])
    if not isinstance(goals, list) or len(goals) > 5 or any(g not in HEALTH_GOALS for g in goals):
        raise ValueError(f"health.goals must list up to 5 of {', '.join(HEALTH_GOALS)}")
    midweek = health.get("midweek", {})
    if not isinstance(midweek, dict):
        raise ValueError("health.midweek must be a table")
    unknown = sorted(set(midweek) - HEALTH_MIDWEEK_KEYS)
    if unknown:
        raise ValueError(f"Unknown setting(s): {', '.join('health.midweek.' + k for k in unknown)}")
    _check_letter_slot("health.midweek", midweek, "wednesday", "18:00")


def _check_memory_review(table: object) -> None:
    """Optional `[memory_review]` (FR-52): the month's first `weekday` at `time`, and how many facts one mail shows."""
    if not isinstance(table, dict):
        raise ValueError("memory_review must be a table")
    _check_letter_slot("memory_review", table, "sunday", "10:00")
    size = table.get("size", 12)
    if not isinstance(size, int) or isinstance(size, bool) or not 3 <= size <= 30:
        raise ValueError("memory_review.size must be a whole number from 3 to 30")


def _check_letter_review(table: object) -> None:
    """Optional `[letter_review]` (FR-63): the review of Smith's own letters, on `weekday` at `time` every
    `every_weeks` weeks (default 2)."""
    if not isinstance(table, dict):
        raise ValueError("letter_review must be a table")
    _check_letter_slot("letter_review", table, "sunday", "09:00")
    weeks = table.get("every_weeks", 2)
    if not isinstance(weeks, int) or isinstance(weeks, bool) or not 1 <= weeks <= 8:
        raise ValueError("letter_review.every_weeks must be a whole number from 1 to 8")


def _check_letter_slot(where: str, table: dict, default_day: str, default_time: str) -> None:
    if not isinstance(table.get("enabled", False), bool):
        raise ValueError(f"{where}.enabled must be a boolean")
    if table.get("weekday", default_day) not in WEEKDAYS:
        raise ValueError(f"{where}.weekday must be a weekday name")
    clock = table.get("time", default_time)
    try:
        if not isinstance(clock, str) or len(clock) != 5 or time.fromisoformat(clock).tzinfo is not None:
            raise ValueError()
    except ValueError:
        raise ValueError(f"{where}.time must be HH:MM") from None


def partner_recipient(config: dict) -> str | None:
    """The spouse's address (FR-51, report design §42, user decisions 2026-11-08): the spouse's own letter of each
    per-person edition and a copy of the same-day event notes. Only those read it: the client's own reports, the
    daily, evening, health, counsel and trade mails and every reply go to `[mail] recipient` alone."""
    return (config.get("mail") or {}).get("partner_recipient")


def _is_email(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}", value) is not None
