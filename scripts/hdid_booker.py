import sys
import argparse
import io
import time
import smtplib
import traceback
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import requests
from bs4 import BeautifulSoup
from datetime import datetime, timedelta
import re

try:
    import config
except ImportError:
    print("CRITICAL: config.py not found. Ensure it is uploaded to the server.")
    sys.exit(1)

EMAIL           = config.HDID_EMAIL
PASSWORD        = config.HDID_PASSWORD
COURSE_ID       = config.HDID_COURSE_ID
DAYS_IN_ADVANCE = 14

CLUB_BASE = "https://howdidido-whs.clubv1.com"
PASSPORT  = "https://passport.howdidido.com"
HDID_BASE = "https://www.howdidido.com"

# Tee sheet booking grid: slots start at 08:00 and recur every 8 minutes
# (08:00, 08:08, 08:16, ...). Winter tee times are nudged forward to the
# first slot at/after sunrise, but are never moved earlier than the
# existing default times below.
SUNRISE_API_URL              = "https://api.sunrise-sunset.org/json"
BOOKING_SLOT_START_MINUTES   = 8 * 60  # 08:00
BOOKING_SLOT_INTERVAL_MINUTES = 8


class _TeeStream:
    """
    Writes to multiple streams at once, so stdout keeps printing normally
    (and still lands in the cron log via `>> ... 2>&1`) while a second
    in-memory copy is captured to include in a failure email.
    """

    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for stream in self._streams:
            stream.write(data)

    def flush(self):
        for stream in self._streams:
            stream.flush()


def send_failure_email(subject: str, body: str) -> None:
    """
    Emails a booking-failure alert using the same SMTP settings already
    configured for golf_checker.py. Never raises: a broken mail send
    must not mask the original booking failure.
    """
    try:
        msg = MIMEMultipart()
        msg["From"]    = config.EMAIL_FROM
        msg["To"]      = config.EMAIL_TO
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))

        recipients = [addr.strip() for addr in config.EMAIL_TO.split(",")]

        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=15) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
            smtp.sendmail(config.EMAIL_FROM, recipients, msg.as_string())

        print(f" -> Failure alert emailed to {config.EMAIL_TO}.")

    except Exception as exc:
        print(f" -> WARNING: Failed to send failure alert email: {exc}")

def _follow_redirects_verbose(session, url, method="GET", data=None, headers=None, max_hops=10):
    extra_headers = headers or {}
    for hop in range(max_hops):
        if method == "POST" and hop == 0:
            r = session.post(url, data=data, allow_redirects=False,
                             headers=extra_headers, timeout=15)
        else:
            r = session.get(url, allow_redirects=False,
                            headers=extra_headers, timeout=15)
        if r.status_code in (301, 302, 303, 307, 308):
            location = r.headers.get("Location", "")
            if location.startswith("/"):
                from urllib.parse import urlparse
                parsed = urlparse(url)
                location = f"{parsed.scheme}://{parsed.netloc}{location}"
            url = location
            method = "GET"
        else:
            return r
    return r

def fetch_sunrise_time(target_date: str) -> "tuple[int, int] | None":
    """
    Looks up the sunrise time for the golf club's coordinates on
    `target_date` using the free third-party sunrise-sunset.org API
    (no local astronomical calculation is performed).

    Returns (hour, minute) in the club's local time, or None if the
    lookup fails for any reason, so callers can safely fall back to a
    default booking time.
    """
    params = {
        "lat":       config.GOLF_CLUB_LATITUDE,
        "lng":       config.GOLF_CLUB_LONGITUDE,
        "date":      target_date,
        "formatted": 0,
        "tzid":      config.GOLF_CLUB_TZID,
    }

    try:
        response = requests.get(SUNRISE_API_URL, params=params, timeout=10)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        print(f" -> WARNING: Sunrise lookup failed ({exc}). Using default time.")
        return None

    if payload.get("status") != "OK":
        print(f" -> WARNING: Sunrise API returned status '{payload.get('status')}'. Using default time.")
        return None

    sunrise_raw = payload.get("results", {}).get("sunrise")
    if not sunrise_raw:
        print(" -> WARNING: Sunrise API response missing 'sunrise' field. Using default time.")
        return None

    # Parsed with a regex rather than datetime.fromisoformat(), which is
    # unavailable on the server's Python 3.6 (fromisoformat was added in
    # 3.7, and its %z strptime fallback can't parse colon-separated
    # offsets like "+00:00" on 3.6 either). The API already localizes the
    # sunrise time to GOLF_CLUB_TZID, so the hour/minute here are already
    # the correct local wall-clock values -- no timezone math is needed.
    match = re.match(r"^\d{4}-\d{2}-\d{2}T(\d{2}):(\d{2}):\d{2}", sunrise_raw)
    if not match:
        print(f" -> WARNING: Could not parse sunrise time '{sunrise_raw}'. Using default time.")
        return None

    return int(match.group(1)), int(match.group(2))


def round_up_to_slot(hour: int, minute: int) -> int:
    """
    Rounds a time of day up to the next bookable tee-sheet slot,
    returning the slot as minutes-since-midnight. Slots start at
    08:00 and recur every BOOKING_SLOT_INTERVAL_MINUTES minutes.
    """
    total_minutes = hour * 60 + minute
    if total_minutes <= BOOKING_SLOT_START_MINUTES:
        return BOOKING_SLOT_START_MINUTES

    minutes_past_start = total_minutes - BOOKING_SLOT_START_MINUTES
    slots_needed = -(-minutes_past_start // BOOKING_SLOT_INTERVAL_MINUTES)  # ceiling division
    return BOOKING_SLOT_START_MINUTES + slots_needed * BOOKING_SLOT_INTERVAL_MINUTES


def resolve_target_time(target_date: str, default_time: str) -> str:
    """
    Determines the tee time to request for `target_date`: the later of
    (a) the default slot already configured for the day, and (b) the
    first bookable slot at/after that day's sunrise. This only ever
    moves the booking later than `default_time`, never earlier.
    """
    default_hour, default_minute = (int(part) for part in default_time.split(":"))
    default_total_minutes = default_hour * 60 + default_minute

    sunrise = fetch_sunrise_time(target_date)
    if sunrise is None:
        return default_time

    sunrise_hour, sunrise_minute = sunrise
    sunrise_slot_minutes = round_up_to_slot(sunrise_hour, sunrise_minute)

    print(f" -> Sunrise on {target_date} is {sunrise_hour:02d}:{sunrise_minute:02d} "
          f"-> nearest slot {sunrise_slot_minutes // 60:02d}:{sunrise_slot_minutes % 60:02d}.")

    final_minutes = max(default_total_minutes, sunrise_slot_minutes)
    return f"{final_minutes // 60:02d}:{final_minutes % 60:02d}"


def hdid_login(target_date):
    session = requests.Session()
    session.headers.update({
        "User-Agent":      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "en-GB,en;q=0.9",
        "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })

    print("[*] Accessing Passport Gate...")
    r = session.get(f"{PASSPORT}/Account/Login", timeout=15)
    soup = BeautifulSoup(r.text, "html.parser")
    
    hidden_fields = {inp.get("name"): inp.get("value", "") for inp in soup.find_all("input", {"type": "hidden"}) if inp.get("name")}
    
    post_data = {
        **hidden_fields,
        "Username":     EMAIL,
        "Password":     PASSWORD,
        "RememberMe":   "true"
    }

    print("[*] Authenticating...")
    r2 = _follow_redirects_verbose(session, r.url, method="POST", data=post_data, headers={"Referer": r.url})

    print("[*] Securing Cross-Domain Handover Token...")
    r_booking = _follow_redirects_verbose(session, f"{HDID_BASE}/Booking", headers={"Referer": HDID_BASE})
    
    token_match = re.search(r'token=([A-Za-z0-9]+)', r_booking.text)
    
    if not token_match:
        raise Exception("CRITICAL: No handover token found on the booking portal.")
        
    extracted_token = token_match.group(1)
    
    handover_url = f"{CLUB_BASE}/HDIDBooking/TeeSheet?courseId={COURSE_ID}&token={extracted_token}&dt={target_date}"
    print(f"[*] Activating Bridge to ClubV1...")
    
    r_bridge = _follow_redirects_verbose(session, handover_url)
    
    if r_bridge.status_code != 200:
        raise Exception(f"Bridge failed with HTTP {r_bridge.status_code}")
        
    print(f" -> Access Granted.")
    time.sleep(0.5)
    
    return session, r_bridge.url

def book_tee_time(session, bridge_url, target_date, target_time):
    datetime_str = f"{target_date}T{target_time}"
    LOCK_URL     = f"{CLUB_BASE}/HDIDBooking/BookingAdd"

    params = {
        "dateTime":            datetime_str,
        "courseId":            COURSE_ID,
        "startPoint":          "1",
        "crossOverStartPoint": "0",
        "crossOverMinutes":    "0",
        "releasedReservation": "False"
    }

    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] Attempting to LOCK {target_date} at {target_time}...")
    
    r_lock = session.get(LOCK_URL, params=params, headers={"Referer": bridge_url}, timeout=10)

    if r_lock.status_code == 500:
        print(" -> FAILED: Server returned HTTP 500.")
        return False

    soup = BeautifulSoup(r_lock.text, "html.parser")
    
    form = None
    for f in soup.find_all("form"):
        if f.find("input", {"name": "BookingLockId"}):
            form = f
            break

    if not form:
        text_lower = r_lock.text.lower()
        if "already been booked" in text_lower:
            print(" -> FAILED: That slot is already taken.")
        elif "locked" in text_lower or "available at 07:00" in text_lower:
            print(" -> FAILED: Timesheet locked / not yet released.")
        else:
            print(" -> FAILED: Form not found (Permission Denied or Unknown error).")
        return False

    payload = {inp.get("name"): inp.get("value", "") for inp in form.find_all("input") if inp.get("name")}
    print(f" -> Time LOCKED. BookingLockId: {payload.get('BookingLockId')}")

    print(" -> Injecting 828ers Roster...")
    payload["Players[0].PersonID"]         = "2512799"
    payload["Players[0].Forename"]         = "Phil"
    payload["Players[0].Surname"]          = "Bentham"
    payload["Players[0].TeeSheetPosition"] = "2"
    payload["Players[0].Amount"]           = "0"
    payload["Players[0].GreenFeeRateID"]   = "0"

    payload["Players[1].PersonID"]         = "1446025"
    payload["Players[1].Forename"]         = "Jason"
    payload["Players[1].Surname"]          = "Corkill"
    payload["Players[1].TeeSheetPosition"] = "3"
    payload["Players[1].Amount"]           = "0"
    payload["Players[1].GreenFeeRateID"]   = "0"

    time.sleep(1.5)

    action_path = form.get("action", "HDIDBooking/bookingConfirmAndPay")
    if action_path.startswith("/"):
        action_path = action_path[1:]
    CONFIRM_URL = f"{CLUB_BASE}/{action_path}"

    print(f"[{datetime.now().strftime('%H:%M:%S')}] Firing final confirmation...")
    r_confirm = session.post(CONFIRM_URL, data=payload, headers={"Referer": r_lock.url}, timeout=10)

    # RECOGNIZES THE JSON SUCCESS RESPONSE
    text_lower = r_confirm.text.lower()
    if '"response":"ok"' in text_lower or "bookingaddcomplete" in text_lower or "booking confirmed" in text_lower:
        print(" -> SUCCESS! Tee time officially booked.")
        return True
    else:
        print(" -> FAILED during final confirmation step.")
        return False

def main(argv=None):
    log_buffer = io.StringIO()
    sys.stdout = _TeeStream(sys.stdout, log_buffer)

    parser = argparse.ArgumentParser(description="828ers HDID Auto Booker")
    parser.add_argument("--tuesday", action="store_true")
    parser.add_argument("--friday",  action="store_true")
    parser.add_argument("--test",    action="store_true")
    args = parser.parse_args(argv)

    if not any([args.tuesday, args.friday, args.test]):
        print("Error: Use --tuesday, --friday, or --test")
        sys.exit(1)

    is_test     = args.test
    booking_day = "Tuesday" if args.tuesday else ("Friday" if args.friday else "Test")
    target_date = None
    target_time = None

    # Everything from here on is wrapped in one handler so that ANY
    # unexpected crash (sunrise lookup, login, booking attempts, etc.)
    # still reaches send_failure_email() -- not just the two specific
    # failure points this used to check individually. An earlier crash
    # inside resolve_target_time() slipped through uncaught and sent no
    # alert at all, which is exactly the gap this closes.
    try:
        if args.test:
            target_date_obj = datetime.today() + timedelta(days=14)
            target_date     = target_date_obj.strftime("%Y-%m-%d")
            target_time     = "17:52"
        else:
            target_date_obj = datetime.today() + timedelta(days=DAYS_IN_ADVANCE)
            target_date     = target_date_obj.strftime("%Y-%m-%d")
            if args.tuesday:
                default_time, expected_weekday = "08:32", 1
            else:
                default_time, expected_weekday = "08:00", 4

            if target_date_obj.weekday() != expected_weekday:
                print(f"CRITICAL: Target date {target_date} is not the correct weekday. Aborting.")
                sys.exit(1)

            target_time = resolve_target_time(target_date, default_time)

        print(f"=== 828ers Auto-Booker {'[TEST MODE]' if is_test else ''} ===")
        print(f"Targeting: {target_date} @ {target_time}\n")

        my_session, secure_referer = hdid_login(target_date)

        MAX_ATTEMPTS = 1 if is_test else 60
        booked = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if not is_test:
                print(f"--- Attempt {attempt} of {MAX_ATTEMPTS} ---")

            try:
                if book_tee_time(my_session, secure_referer, target_date, target_time):
                    booked = True
                    break
            except Exception as e:
                print(f" -> Error during attempt: {e}")

            if attempt < MAX_ATTEMPTS:
                time.sleep(2)

        if booked:
            sys.exit(0)

        print("\n[!] Finished all attempts.")
        if not is_test:
            send_failure_email(
                f"828ers HDID Booker - FAILED to book {target_date} ({booking_day})",
                f"All {MAX_ATTEMPTS} booking attempts failed.\n\n"
                f"Target: {target_date} @ {target_time}\n\n"
                f"=== RUN LOG ===\n{log_buffer.getvalue()}"
            )
        sys.exit(1)

    except SystemExit:
        raise
    except Exception as exc:
        print(f"CRITICAL: Unhandled error: {exc}")
        if not is_test:
            send_failure_email(
                f"828ers HDID Booker - FAILED to book {target_date or '(date not resolved)'} ({booking_day})",
                f"An unexpected error crashed the run before it could finish.\n\n"
                f"Target: {target_date or '(not resolved)'} @ {target_time or '(not resolved)'}\n\n"
                f"=== RUN LOG ===\n{log_buffer.getvalue()}\n\n"
                f"=== EXCEPTION ===\n{traceback.format_exc()}"
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
