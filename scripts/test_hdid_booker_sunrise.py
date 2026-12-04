import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)


def install_dependency_stubs() -> None:
    # Reuse any stub already registered by a sibling test module (test
    # discovery imports all test files into the same process), adding
    # only the attributes this module needs rather than clobbering or
    # being blocked by another module's stub.
    config = sys.modules.get("config") or types.ModuleType("config")
    config.__dict__.setdefault("HDID_EMAIL", "test@example.com")
    config.__dict__.setdefault("HDID_PASSWORD", "unused")
    config.__dict__.setdefault("HDID_COURSE_ID", "0000")
    config.__dict__.setdefault("GOLF_CLUB_LATITUDE", 54.320663)
    config.__dict__.setdefault("GOLF_CLUB_LONGITUDE", -4.387301)
    config.__dict__.setdefault("GOLF_CLUB_TZID", "Europe/Isle_of_Man")
    config.__dict__.setdefault("SMTP_HOST", "smtp.example.com")
    config.__dict__.setdefault("SMTP_PORT", 587)
    config.__dict__.setdefault("SMTP_USER", "alerts@example.com")
    config.__dict__.setdefault("SMTP_PASSWORD", "unused")
    config.__dict__.setdefault("EMAIL_FROM", "alerts@example.com")
    config.__dict__.setdefault("EMAIL_TO", "you@example.com")
    sys.modules["config"] = config

    class RequestException(Exception):
        pass

    requests = sys.modules.get("requests") or types.ModuleType("requests")
    requests.__dict__.setdefault("Session", object)
    requests.__dict__.setdefault("RequestException", RequestException)
    requests.__dict__.setdefault("get", lambda *args, **kwargs: None)
    sys.modules["requests"] = requests

    bs4 = sys.modules.get("bs4") or types.ModuleType("bs4")
    bs4.__dict__.setdefault("BeautifulSoup", object)
    sys.modules["bs4"] = bs4


install_dependency_stubs()

import hdid_booker
from hdid_booker import fetch_sunrise_time, resolve_target_time, round_up_to_slot, send_failure_email


class FakeResponse:
    def __init__(self, json_data, status_code=200):
        self._json_data = json_data
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")

    def json(self):
        return self._json_data


class RoundUpToSlotTests(unittest.TestCase):
    def test_sunrise_exactly_on_slot_boundary_returns_that_slot(self) -> None:
        self.assertEqual(round_up_to_slot(8, 32), 8 * 60 + 32)

    def test_sunrise_between_slots_rounds_up_to_next_slot(self) -> None:
        # 08:33 is one minute past the 08:32 slot, so it must round up to 08:40,
        # never down to 08:32 (which would be before sunrise).
        self.assertEqual(round_up_to_slot(8, 33), 8 * 60 + 40)

    def test_sunrise_before_booking_window_returns_opening_slot(self) -> None:
        # Summer sunrise (e.g. 05:15) is before the 08:00 booking window opens,
        # so the earliest slot of the day is returned.
        self.assertEqual(round_up_to_slot(5, 15), 8 * 60)

    def test_sunrise_just_after_an_hour_rounds_up_to_next_slot(self) -> None:
        # 09:01 is 61 minutes past 08:00, which is not an exact multiple of 8,
        # so it must round up to the next slot (09:04), never down to 08:56.
        self.assertEqual(round_up_to_slot(9, 1), 9 * 60 + 4)


class ResolveTargetTimeTests(unittest.TestCase):
    def test_winter_sunrise_pushes_booking_later_than_default(self) -> None:
        with patch(
            "hdid_booker.requests.get",
            return_value=FakeResponse(
                {"status": "OK", "results": {"sunrise": "2026-12-15T08:32:02+00:00"}}
            ),
        ):
            self.assertEqual(resolve_target_time("2026-12-15", "08:00"), "08:32")

    def test_summer_sunrise_never_moves_booking_earlier_than_default(self) -> None:
        with patch(
            "hdid_booker.requests.get",
            return_value=FakeResponse(
                {"status": "OK", "results": {"sunrise": "2026-06-15T05:12:00+01:00"}}
            ),
        ):
            self.assertEqual(resolve_target_time("2026-06-15", "08:32"), "08:32")

    def test_api_failure_falls_back_to_default_time(self) -> None:
        import requests as requests_module

        with patch(
            "hdid_booker.requests.get",
            side_effect=requests_module.RequestException("network down"),
        ):
            self.assertEqual(resolve_target_time("2026-12-15", "08:00"), "08:00")

    def test_bad_api_status_falls_back_to_default_time(self) -> None:
        with patch(
            "hdid_booker.requests.get",
            return_value=FakeResponse({"status": "INVALID_DATE"}),
        ):
            self.assertEqual(resolve_target_time("2026-12-15", "08:00"), "08:00")


class FetchSunriseTimeTests(unittest.TestCase):
    def test_parses_sunrise_from_successful_response(self) -> None:
        with patch(
            "hdid_booker.requests.get",
            return_value=FakeResponse(
                {"status": "OK", "results": {"sunrise": "2026-12-15T08:32:02+00:00"}}
            ),
        ):
            self.assertEqual(fetch_sunrise_time("2026-12-15"), (8, 32))

    def test_missing_sunrise_field_returns_none(self) -> None:
        with patch(
            "hdid_booker.requests.get",
            return_value=FakeResponse({"status": "OK", "results": {}}),
        ):
            self.assertIsNone(fetch_sunrise_time("2026-12-15"))


class SendFailureEmailTests(unittest.TestCase):
    def test_sends_via_smtp_with_configured_credentials(self) -> None:
        fake_smtp = MagicMock()
        fake_smtp.__enter__.return_value = fake_smtp

        with patch("hdid_booker.smtplib.SMTP", return_value=fake_smtp) as smtp_ctor:
            send_failure_email("Booking failed", "All attempts failed.")

        smtp_ctor.assert_called_once_with("smtp.example.com", 587, timeout=15)
        fake_smtp.login.assert_called_once_with("alerts@example.com", "unused")
        fake_smtp.sendmail.assert_called_once()
        sender, recipients, raw_message = fake_smtp.sendmail.call_args[0]
        self.assertEqual(sender, "alerts@example.com")
        self.assertEqual(recipients, ["you@example.com"])
        self.assertIn("All attempts failed.", raw_message)

    def test_smtp_failure_is_swallowed_not_raised(self) -> None:
        with patch("hdid_booker.smtplib.SMTP", side_effect=OSError("connection refused")):
            try:
                send_failure_email("Booking failed", "All attempts failed.")
            except Exception as exc:  # pragma: no cover - failure path under test
                self.fail(f"send_failure_email raised unexpectedly: {exc}")


class MainCrashHandlingTests(unittest.TestCase):
    """
    Exercises main() with hdid_login/book_tee_time/resolve_target_time
    fully mocked -- these tests must never perform a real network
    request against the live HowDidIDo/ClubV1 booking site.
    """

    def test_crash_before_login_still_sends_failure_email(self) -> None:
        # Reproduces the production incident: an unhandled exception while
        # resolving the target time (e.g. the Python 3.6 fromisoformat bug)
        # used to crash with no email sent at all.
        with patch.object(hdid_booker, "resolve_target_time", side_effect=RuntimeError("boom")), \
             patch.object(hdid_booker, "hdid_login") as mock_login, \
             patch.object(hdid_booker, "send_failure_email") as mock_email:
            with self.assertRaises(SystemExit) as ctx:
                hdid_booker.main(["--friday"])

        self.assertEqual(ctx.exception.code, 1)
        mock_login.assert_not_called()
        mock_email.assert_called_once()
        subject, body = mock_email.call_args[0]
        self.assertIn("FAILED to book", subject)
        self.assertIn("boom", body)

    def test_crash_during_test_mode_does_not_email(self) -> None:
        with patch.object(hdid_booker, "hdid_login", side_effect=RuntimeError("boom")), \
             patch.object(hdid_booker, "send_failure_email") as mock_email:
            with self.assertRaises(SystemExit) as ctx:
                hdid_booker.main(["--test"])

        self.assertEqual(ctx.exception.code, 1)
        mock_email.assert_not_called()

    def test_exhausted_attempts_sends_failure_email(self) -> None:
        with patch.object(hdid_booker, "resolve_target_time", return_value="08:00"), \
             patch.object(hdid_booker, "hdid_login", return_value=(MagicMock(), "http://example.com")), \
             patch.object(hdid_booker, "book_tee_time", return_value=hdid_booker.BOOKING_ERROR), \
             patch.object(hdid_booker, "time") as mock_time, \
             patch.object(hdid_booker, "send_failure_email") as mock_email:
            with self.assertRaises(SystemExit) as ctx:
                hdid_booker.main(["--friday"])

        self.assertEqual(ctx.exception.code, 1)
        mock_email.assert_called_once()
        subject, body = mock_email.call_args[0]
        self.assertIn("FAILED to book", subject)
        self.assertIn("60 booking attempts failed", body)

    def test_successful_booking_exits_zero_without_emailing(self) -> None:
        with patch.object(hdid_booker, "resolve_target_time", return_value="08:00"), \
             patch.object(hdid_booker, "hdid_login", return_value=(MagicMock(), "http://example.com")), \
             patch.object(hdid_booker, "book_tee_time", return_value=hdid_booker.BOOKING_SUCCESS), \
             patch.object(hdid_booker, "send_failure_email") as mock_email:
            with self.assertRaises(SystemExit) as ctx:
                hdid_booker.main(["--friday"])

        self.assertEqual(ctx.exception.code, 0)
        mock_email.assert_not_called()

    def test_falls_back_to_next_nearest_slot_when_taken(self) -> None:
        # The exact target slot (08:00) is taken, so it should move to the
        # next-nearest candidate (08:08) and succeed there without ever
        # going earlier than the 08:00 floor.
        booking_calls = []

        def fake_book_tee_time(session, bridge_url, target_date, target_time):
            booking_calls.append(target_time)
            if target_time == "08:00":
                return hdid_booker.BOOKING_SLOT_TAKEN
            return hdid_booker.BOOKING_SUCCESS

        with patch.object(hdid_booker, "resolve_target_time", return_value="08:00"), \
             patch.object(hdid_booker, "hdid_login", return_value=(MagicMock(), "http://example.com")), \
             patch.object(hdid_booker, "book_tee_time", side_effect=fake_book_tee_time), \
             patch.object(hdid_booker, "time"), \
             patch.object(hdid_booker, "send_failure_email") as mock_email:
            with self.assertRaises(SystemExit) as ctx:
                hdid_booker.main(["--friday"])

        self.assertEqual(ctx.exception.code, 0)
        mock_email.assert_not_called()
        self.assertEqual(booking_calls[0], "08:00")
        self.assertEqual(booking_calls[1], "08:08")

    def test_not_released_keeps_retrying_same_slot(self) -> None:
        # A "not yet released" result is a timing issue, not unavailability,
        # so it must keep retrying the SAME slot rather than advancing to
        # a fallback candidate.
        booking_calls = []

        def fake_book_tee_time(session, bridge_url, target_date, target_time):
            booking_calls.append(target_time)
            if len(booking_calls) < 3:
                return hdid_booker.BOOKING_NOT_RELEASED
            return hdid_booker.BOOKING_SUCCESS

        with patch.object(hdid_booker, "resolve_target_time", return_value="08:00"), \
             patch.object(hdid_booker, "hdid_login", return_value=(MagicMock(), "http://example.com")), \
             patch.object(hdid_booker, "book_tee_time", side_effect=fake_book_tee_time), \
             patch.object(hdid_booker, "time"), \
             patch.object(hdid_booker, "send_failure_email") as mock_email:
            with self.assertRaises(SystemExit) as ctx:
                hdid_booker.main(["--friday"])

        self.assertEqual(ctx.exception.code, 0)
        mock_email.assert_not_called()
        self.assertEqual(booking_calls, ["08:00", "08:00", "08:00"])

    def test_all_candidates_taken_keeps_retrying_furthest_then_emails(self) -> None:
        with patch.object(hdid_booker, "resolve_target_time", return_value="08:00"), \
             patch.object(hdid_booker, "hdid_login", return_value=(MagicMock(), "http://example.com")), \
             patch.object(hdid_booker, "book_tee_time", return_value=hdid_booker.BOOKING_SLOT_TAKEN), \
             patch.object(hdid_booker, "time"), \
             patch.object(hdid_booker, "send_failure_email") as mock_email:
            with self.assertRaises(SystemExit) as ctx:
                hdid_booker.main(["--friday"])

        self.assertEqual(ctx.exception.code, 1)
        mock_email.assert_called_once()
        subject, body = mock_email.call_args[0]
        self.assertIn("FAILED to book", subject)
        # Fallback floor is 08:00 (Friday default), so no candidate should
        # ever go below it even though SLOT_TAKEN keeps advancing the index.
        self.assertNotIn("07:", body)


class GenerateCandidateSlotsTests(unittest.TestCase):
    def test_orders_target_first_then_closest_neighbours_both_directions(self) -> None:
        candidates = hdid_booker.generate_candidate_slots("08:40", "08:00", max_extra_slots=2)
        self.assertEqual(candidates, ["08:40", "08:48", "08:32", "08:56", "08:24"])

    def test_never_produces_a_slot_earlier_than_the_floor(self) -> None:
        candidates = hdid_booker.generate_candidate_slots("08:08", "08:00", max_extra_slots=3)
        self.assertNotIn("07:56", candidates)
        self.assertNotIn("07:48", candidates)
        for candidate in candidates:
            hour, minute = (int(part) for part in candidate.split(":"))
            self.assertGreaterEqual(hour * 60 + minute, 8 * 60)


if __name__ == "__main__":
    unittest.main()
