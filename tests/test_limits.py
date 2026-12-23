import datetime as dt
import unittest

import common  # noqa: F401
import limits as L

UTC = dt.timezone.utc
EST = dt.timezone(dt.timedelta(hours=-5))
NOW = dt.datetime(2026, 12, 23, 18, 0, tzinfo=UTC).timestamp()        # Wed 13:00 in EST


def ts(*args, tz=UTC):
    return dt.datetime(*args, tzinfo=tz).timestamp()


def have_zone(name):
    return L._zone(name, UTC)[1]


def error(text, **extra):
    return [{"type": "result", "subtype": "success", "is_error": True, "result": text, **extra}]


class ResetText(unittest.TestCase):
    def check(self, text, expected, tz=EST, now=NOW):
        got, source = L.parse_reset(text, now, tz)
        self.assertIsNotNone(got, text)
        self.assertEqual(dt.datetime.fromtimestamp(got, UTC), dt.datetime.fromtimestamp(expected, UTC), text)
        return source

    def test_local_clock_forms(self):
        self.check("You've hit your session limit · resets 3:45pm", ts(2026, 12, 23, 15, 45, tz=EST))
        self.check("5-hour limit reached ∙ resets 12:30am", ts(2026, 12, 24, 0, 30, tz=EST))
        self.check("You've hit your limit · resets 5pm", ts(2026, 12, 23, 17, 0, tz=EST))
        self.check("limit reached, resets at 17:30", ts(2026, 12, 23, 17, 30, tz=EST))
        self.check("session limit · resets 3:45\u202fp.m.", ts(2026, 12, 23, 15, 45, tz=EST))
        self.check("resets 12pm", ts(2026, 12, 24, 12, 0, tz=EST))

    def test_weekday_and_date(self):
        self.check("You've hit your weekly limit · resets Mon 12:00am", ts(2026, 12, 28, 0, 0, tz=EST))
        self.check("weekly limit · resets Wed 9am", ts(2026, 12, 30, 9, 0, tz=EST))
        self.check("weekly limit · resets Dec 26, 3pm", ts(2026, 12, 26, 15, 0, tz=EST))
        self.check("weekly limit · resets Dec 26 at 3:30pm", ts(2026, 12, 26, 15, 30, tz=EST))
        self.check("weekly limit · resets Jan 2, 3pm", ts(2027, 1, 2, 15, 0, tz=EST))

    def test_named_zones(self):
        for name, day, hour, minute in (("Asia/Tokyo", 24, 7, 0), ("Asia/Calcutta", 24, 5, 30),
                                        ("America/New_York", 23, 20, 0), ("Asia/Jerusalem", 24, 1, 5)):
            if not have_zone(name):
                self.skipTest("no tz database")
            from zoneinfo import ZoneInfo
            half = "am" if hour < 12 else "pm"
            text = f"Your limit will reset at {(hour - 1) % 12 + 1}:{minute:02d}{half} ({name})."
            self.check(text, ts(2026, 12, day, hour, minute, tz=ZoneInfo(name)))
        self.check("resets 11pm (UTC)", ts(2026, 12, 23, 23, 0))
        self.check("resets 11pm (GMT+2)", ts(2026, 12, 23, 21, 0))

    def test_unknown_zone_falls_back_to_local_and_says_so(self):
        source = self.check("resets 3:45pm (Mars/Olympus)", ts(2026, 12, 23, 15, 45, tz=EST))
        self.assertEqual(source, "text-clock-assumed-local")

    def test_daylight_saving(self):
        if not have_zone("America/New_York"):
            self.skipTest("no tz database")
        from zoneinfo import ZoneInfo
        now = ts(2026, 11, 1, 3, 0)                     # 23:00 EDT, clocks go back that night
        self.check("resets 4am (America/New_York)", ts(2026, 11, 1, 9, 0), ZoneInfo("America/New_York"), now)

    def test_machine_forms(self):
        self.check("Claude AI usage limit reached|1798059000", 1798059000)
        self.check("limit resets 2026-12-23T20:00:00Z", ts(2026, 12, 23, 20))
        self.check("limit resets 2026-12-23T20:00:00+0200", ts(2026, 12, 23, 18))
        self.check("limit resets in 2h 15m", NOW + 8100)
        self.check("resets in 45 minutes", NOW + 2700)

    def test_just_passed_is_now_not_tomorrow(self):
        self.check("resets 12:58pm", ts(2026, 12, 23, 12, 58, tz=EST))
        self.check("resets 11am", ts(2026, 12, 24, 11, 0, tz=EST))

    def test_garbage(self):
        for text in ("", "resets soon", "resets 3", "resets 25:99", "resets 13pm", "resets Feb 31, 3pm"):
            self.assertIsNone(L.parse_reset(text, NOW, EST)[0], text)


class Classify(unittest.TestCase):
    def kind(self, events, code=1, stderr=""):
        return L.classify(events, code, stderr, NOW, EST)

    def test_structured_beats_text(self):
        info = {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": NOW + 600}
        got = self.kind([{"type": "rate_limit_event", "rate_limit_info": info},
                         *error("You've hit your session limit · resets 5pm")])
        self.assertEqual((got.kind, got.window, got.reset_at, got.source), ("limit", "session", NOW + 600, "structured"))

    def test_windows(self):
        for text, window in (("You've hit your session limit · resets 3:45pm", "session"),
                             ("5-hour limit reached ∙ resets 3pm", "session"),
                             ("You've hit your weekly limit · resets Mon 12:00am", "weekly"),
                             ("You've hit your Opus limit · resets 3:45pm", "model"),
                             ("You've hit your limit · resets 3:45pm", "unknown")):
            got = self.kind(error(text))
            self.assertEqual((got.kind, got.window), ("limit", window), text)
            self.assertIsNotNone(got.reset_at, text)

    def test_implausible_session_reset_is_rejected(self):
        got = self.kind(error("You've hit your session limit · resets 11am"))     # 22 h ahead
        self.assertEqual((got.kind, got.reset_at), ("limit", None))

    def test_watchdog_retry_event(self):
        got = self.kind([{"type": "system", "subtype": "api_retry", "error": "rate_limit",
                          "usage_limit": {"resets_at": NOW + 99999, "rate_limit_type": "seven_day"}}], None)
        self.assertEqual((got.kind, got.window, got.reset_at), ("limit", "weekly", NOW + 99999))

    def test_prose_about_limits_is_not_a_limit(self):
        talk = "The API returns 'usage limit reached, resets 3pm' and 401 when not logged in."
        got = self.kind([{"type": "assistant", "message": {"content": [{"type": "text", "text": talk}]}},
                         {"type": "result", "is_error": False, "result": talk}], 0)
        self.assertEqual(got.kind, "ok")
        got = self.kind([{"type": "assistant", "message": {"content": [{"type": "text", "text": talk}]}}], 1)
        self.assertEqual(got.kind, "crash")

    def test_other_errors(self):
        for text, kind in (("Not logged in · Please run /login", "auth"), ("OAuth token revoked", "auth"),
                           ("API Error: 401 Invalid authentication credentials", "auth"),
                           ("Credit balance is too low", "billing"), ("You've hit your monthly spend limit", "billing"),
                           ("Usage credits required for 1M context", "billing"),
                           ("API Error: Repeated 529 Overloaded errors", "transient"),
                           ("API Error: 500 Internal server error", "transient"),
                           ("Server is temporarily limiting requests", "transient"),
                           ("Request rejected (429)", "transient"), ("Request timed out", "transient"),
                           ("Prompt is too long", "context"), ("something odd", "crash")):
            self.assertEqual(self.kind(error(text)).kind, kind, text)

    def test_error_fields_and_stderr(self):
        event = {"type": "assistant", "error": "authentication_failed", "message": {"content": []}}
        self.assertEqual(self.kind([event]).kind, "auth")
        self.assertEqual(self.kind([], 1, "No conversation found with session ID: x").kind, "no_session")
        self.assertEqual(self.kind([], 1, "error: unknown option '--zap'").kind, "config")
        self.assertEqual(self.kind([], -9, "").kind, "crash")
        self.assertEqual(self.kind([{"type": "result", "is_error": True, "subtype": "error_max_turns"}]).kind, "capped")

    def test_credits_required(self):
        info = {"status": "rejected", "errorCode": "credits_required", "resetsAt": NOW + 60}
        self.assertEqual(self.kind([{"type": "rate_limit_event", "rate_limit_info": info}, *error("x")]).kind, "billing")

    def test_event_shape_recorded_from_a_real_run(self):
        # Claude Code 2.1.357, identifiers removed.
        window = {"utilization": 0.06, "resetsAt": 1798059000, "status": "allowed"}
        events = [{"type": "system", "subtype": "init", "permissionMode": "default"},
                  {"type": "rate_limit_event", "rate_limit_info": {
                      "status": "allowed", "resetsAt": 1798059000, "rateLimitType": "five_hour",
                      "overageStatus": "rejected", "overageDisabledReason": "out_of_credits", "isUsingOverage": False,
                      "unifiedWindows": {"five_hour": window, "seven_day": window}}},
                  {"type": "result", "subtype": "success", "is_error": False, "api_error_status": None,
                   "result": "ok", "total_cost_usd": 0.0029, "permission_denials": []}]
        self.assertEqual(self.kind(events, 0).kind, "ok")

    def test_missing_session_shape_recorded_from_a_real_run(self):
        got = self.kind([{"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": "new",
                          "errors": ["No conversation found with session ID: 1111"], "total_cost_usd": 0}])
        self.assertEqual(got.kind, "no_session")

    def test_malformed_events(self):
        got = self.kind([{"type": "rate_limit_event", "rate_limit_info": None}, {"type": "assistant", "message": None},
                         {"type": "result", "is_error": True, "result": None, "errors": "x"}])
        self.assertEqual(got.kind, "crash")


if __name__ == "__main__":
    unittest.main()
