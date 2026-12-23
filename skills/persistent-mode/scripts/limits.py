"""Decide why a `claude -p` run ended, and when a usage limit resets.

Only error channels are inspected: the result event when is_error is true, assistant
messages that carry an `error` field, rejected rate_limit_event entries, and stderr when no
result arrived. Claude's ordinary prose is never scanned, so a run that merely talks about
"usage limits" is not mistaken for one that hit them.
"""
from __future__ import annotations

import datetime as dt
import re

OK = "ok"
LIMIT = "limit"                 # .window says which one: session, weekly, model, unknown
AUTH = "auth"
BILLING = "billing"
TRANSIENT = "transient"         # overload, 5xx, network, short-lived throttling
CONTEXT = "context"             # conversation too long to continue
NO_SESSION = "no_session"       # the session id cannot be resumed
CONFIG = "config"               # bad flag, unknown model: retrying cannot help
CAPPED = "capped"               # our own --max-turns / --max-budget-usd ended the run
CRASH = "crash"

SESSION_MAX = 5 * 3600 + 900
WEEK_MAX = 7 * 86400 + 3600


class Outcome:
    def __init__(self, kind, message="", window="", reset_at=None, source=""):
        self.kind, self.message, self.window = kind, message, window
        self.reset_at, self.source = reset_at, source

    def __repr__(self):
        return f"Outcome({self.kind}, window={self.window!r}, reset_at={self.reset_at}, source={self.source!r})"


BILLING_RE = re.compile(
    r"credit balance|usage credits (?:required|ran out)|out of (?:usage )?credits|spend limit"
    r"|shared budget|exceeds your group'?s budget|usage is paused for your organization"
    r"|individual usage limit|billing|payment required", re.I)
AUTH_RE = re.compile(
    r"not logged in|please run /login|login expired|authentication (?:required|_?failed)"
    r"|invalid (?:api key|authentication)|oauth token|has disabled (?:api key|claude subscription)"
    r"|\b401\b|permission_error|account_on_hold|oauth_org_not_allowed", re.I)
THROTTLE_RE = re.compile(r"temporarily limiting requests|request rejected \(429\)", re.I)
LIMIT_RE = re.compile(
    r"hit your (?P<a>[\w -]{0,30}?)\s*limit|(?P<b>\d+-hour|weekly|session|opus|sonnet|usage)\s+limit reached"
    r"|usage limit|limit (?:will )?resets?", re.I)
TRANSIENT_RE = re.compile(
    r"overloaded|\b(?:429|500|502|503|504|529)\b|internal server error|high load|timed? ?out"
    r"|no response from api|server error|econn|enotfound|etimedout|eai_again|unable to connect"
    r"|connection (?:error|reset|refused)|fetch failed|socket hang up|network|rate.?limit", re.I)
CONTEXT_RE = re.compile(r"prompt is too long|input is too long|context limit reached|could not compact"
                        r"|conversation cannot be compacted", re.I)
NO_SESSION_RE = re.compile(r"no conversation found|session .{0,60}not found|no session", re.I)
CONFIG_RE = re.compile(r"unknown option|unknown argument|invalid (?:value|argument)|model_not_found"
                       r"|issue with the selected model|model .{0,60}(?:not exist|not found|not available)", re.I)

ERROR_FIELD = {
    "authentication_failed": AUTH, "oauth_org_not_allowed": AUTH, "account_on_hold": AUTH,
    "cloud_credential_error": AUTH, "billing_error": BILLING, "model_not_found": CONFIG,
    "overloaded": TRANSIENT, "server_error": TRANSIENT,
}


def _window_from_type(name):
    name = (name or "").lower()
    if name == "five_hour":
        return "session"
    if name == "seven_day":
        return "weekly"
    if name.startswith("seven_day_"):
        return "model"
    return "unknown"


def _window_from_text(text):
    match = LIMIT_RE.search(text)
    label = ((match and (match.group("a") or match.group("b"))) or "").lower()
    if "week" in label:
        return "weekly"
    if "session" in label or "hour" in label:
        return "session"
    if any(model in label for model in ("opus", "sonnet", "haiku", "fable")):
        return "model"
    return "unknown"


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


# ---------------------------------------------------------------- reset time in text

MONTHS = {m: n for n, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
DAYS = {d: n for n, d in enumerate("mon tue wed thu fri sat sun".split())}
CLOCK = r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)?"
ZONE = r"(?:\s*\((?P<zone>[A-Za-z0-9_+\-/ ]+)\))?"
RESET = r"resets?(?:\s+at|\s+on)?\s+"
DURATION_RE = re.compile(
    r"resets?\s+in\s+(?:(?P<d>\d+)\s*d(?:ays?)?)?[\s,]*(?:(?P<h>\d+)\s*h(?:(?:ou)?rs?)?)?[\s,]*"
    r"(?:(?P<m>\d+)\s*m(?:in(?:ute)?s?)?)?", re.I)
ISO_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?")
EPOCH_RE = re.compile(r"limit reached\s*\|\s*(\d{10})(\d{3})?\b", re.I)
DATE_RE = re.compile(RESET + r"(?P<mon>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?"
                     r"(?:,|\s+at)?\s+" + CLOCK + ZONE, re.I)
WEEKDAY_RE = re.compile(RESET + r"(?P<dow>mon|tue|wed|thu|fri|sat|sun)[a-z]*(?:,|\s+at)?\s+" + CLOCK + ZONE, re.I)
TIME_RE = re.compile(RESET + CLOCK + ZONE, re.I)


def _zone(name, local_tz):
    """Return (tzinfo or None for system local, resolved?)."""
    if not name:
        return local_tz, True
    name = name.strip()
    if name.upper() in ("UTC", "GMT", "Z"):
        return dt.timezone.utc, True
    offset = re.fullmatch(r"(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?", name, re.I)
    if offset:
        delta = dt.timedelta(hours=int(offset.group(2)), minutes=int(offset.group(3) or 0))
        if delta < dt.timedelta(hours=24):
            return dt.timezone(-delta if offset.group(1) == "-" else delta), True
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name), True
    except Exception:       # unknown name, or Windows without the tzdata package
        return local_tz, False


def _hour(match):
    hour, minute = int(match.group("h")), int(match.group("m") or 0)
    half = (match.group("ap") or "").lower().replace(".", "")
    if not half and match.group("m") is None:
        return None                              # "resets 3" is too vague to trust
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "pm" else 0)
    return (hour, minute) if hour < 24 and minute < 60 else None


def parse_reset(text, now, local_tz=None):
    """Return (unix seconds or None, how it was found). `local_tz=None` means system local."""
    text = re.sub(r"[\u00a0\u202f\u2009]", " ", text or "")
    match = EPOCH_RE.search(text)
    if match:
        return float(match.group(1)), "text-epoch"
    match = ISO_RE.search(text)
    if match and re.search(r"reset", text, re.I):
        stamp = f"{match.group(1)}T{match.group(2)}"
        suffix = (match.group(3) or "").replace("Z", "+00:00")
        if re.fullmatch(r"[+-]\d{4}", suffix):
            suffix = suffix[:3] + ":" + suffix[3:]
        try:
            value = dt.datetime.fromisoformat(stamp + suffix)
            if value.tzinfo is None and local_tz is not None:
                value = value.replace(tzinfo=local_tz)
            return value.timestamp(), "text-iso"
        except ValueError:
            pass
    match = DURATION_RE.search(text)
    if match and any(match.group(k) for k in "dhm"):
        days, hours, minutes = (int(match.group(k) or 0) for k in "dhm")
        return now + days * 86400 + hours * 3600 + minutes * 60, "text-duration"

    for pattern in (DATE_RE, WEEKDAY_RE, TIME_RE):
        match = pattern.search(text)
        if not match:
            continue
        clock = _hour(match)
        if not clock:
            continue
        zone, resolved = _zone(match.group("zone"), local_tz)
        source = "text-clock" if resolved else "text-clock-assumed-local"
        here = dt.datetime.fromtimestamp(now, zone)

        def at(day, zone=zone, clock=clock):
            value = dt.datetime(day.year, day.month, day.day, *clock, tzinfo=zone)
            return value.timestamp()             # naive means system local; DST handled by tzinfo

        if pattern is DATE_RE:
            month = MONTHS.get(match.group("mon").lower())
            if not month:
                continue
            try:
                year = int(match.group("year") or here.year)
                when = at(dt.date(year, month, int(match.group("day"))))
                if not match.group("year") and when < now - 180 * 86400:
                    when = at(dt.date(year + 1, month, int(match.group("day"))))
            except ValueError:
                continue
            return when, source
        day = here.date()
        if pattern is WEEKDAY_RE:
            day += dt.timedelta(days=(DAYS[match.group("dow").lower()[:3]] - day.weekday()) % 7)
            step = 7
        else:
            step = 1
        when = at(day)
        # A time a few minutes ago means "just reset", not "same time tomorrow".
        if when < now - 900:
            when = at(day + dt.timedelta(days=step))
        return when, source
    return None, ""


def _plausible(window, reset_at, now):
    """Reject a time the window cannot have, so a misparse costs a cheap probe, not a day."""
    if reset_at is None:
        return False
    ahead = reset_at - now
    return ahead <= (SESSION_MAX if window == "session" else WEEK_MAX)


# ---------------------------------------------------------------- classification

def classify(events, exit_code, stderr, now, local_tz=None):
    result, rejected, watchdog, assistant_error, assistant_text = None, None, None, "", ""
    for event in events:
        kind = event.get("type")
        if kind == "result":
            result = event
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info")
            info = info if isinstance(info, dict) else {}
            if info.get("status") == "rejected":
                rejected = info
            elif info.get("status"):
                rejected = None                  # a later accepted request clears it
        elif kind == "system" and event.get("subtype") == "api_retry":
            if isinstance(event.get("usage_limit"), dict):
                watchdog = event["usage_limit"]
        elif kind == "assistant":
            if event.get("error"):
                assistant_error = str(event["error"])
                content = (event.get("message") or {}).get("content")
                assistant_text = " ".join(str(b.get("text", "")) for b in content
                                          if isinstance(b, dict)) if isinstance(content, list) else ""
            elif not event.get("parent_tool_use_id"):
                assistant_error = assistant_text = ""

    if result is not None and not result.get("is_error"):
        return Outcome(OK, str(result.get("result") or ""))
    subtype = str((result or {}).get("subtype") or "")
    if subtype.startswith("error_max_"):
        return Outcome(CAPPED, subtype)

    errors = (result or {}).get("errors")
    parts = [str((result or {}).get("result") or ""), assistant_text,
             " ".join(map(str, errors)) if isinstance(errors, list) else ""]
    if result is None or not any(parts):
        parts.append((stderr or "")[-4000:])
    text = " ".join(p for p in parts if p).strip()

    if (rejected or {}).get("errorCode") == "credits_required":
        return Outcome(BILLING, text or "usage credits required")
    limit_text = LIMIT_RE.search(text) and not BILLING_RE.search(text)
    if assistant_error in ("billing_error",) or (
            BILLING_RE.search(text) and _window_from_type((rejected or {}).get("rateLimitType")) == "unknown"):
        return Outcome(BILLING, text)
    if rejected or watchdog or limit_text:
        info = rejected or watchdog or {}
        window = _window_from_type(info.get("rateLimitType") or info.get("rate_limit_type"))
        if window == "unknown":
            window = _window_from_text(text)
        reset_at = _number(info.get("resetsAt") or info.get("resets_at"))
        if _plausible(window, reset_at, now):
            return Outcome(LIMIT, text, window, reset_at, "structured")
        reset_at, source = parse_reset(text, now, local_tz)
        if _plausible(window, reset_at, now):
            return Outcome(LIMIT, text, window, reset_at, source)
        return Outcome(LIMIT, text, window, None, "")
    if CONTEXT_RE.search(text):
        return Outcome(CONTEXT, text)
    if NO_SESSION_RE.search(text):
        return Outcome(NO_SESSION, text)
    if assistant_error in ERROR_FIELD:
        return Outcome(ERROR_FIELD[assistant_error], text or assistant_error)
    if THROTTLE_RE.search(text):
        return Outcome(TRANSIENT, text)
    if AUTH_RE.search(text):
        return Outcome(AUTH, text)
    if CONFIG_RE.search(text):
        return Outcome(CONFIG, text)
    if TRANSIENT_RE.search(text) or assistant_error == "rate_limit":
        return Outcome(TRANSIENT, text or assistant_error)
    if exit_code == 0 and result is None:
        return Outcome(CRASH, text or "claude exited without a result")
    return Outcome(CRASH, text or f"claude exited with code {exit_code}")
