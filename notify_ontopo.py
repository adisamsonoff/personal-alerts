import datetime
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.request
import uuid

try:
    from zoneinfo import ZoneInfo
    IL_TZ = ZoneInfo("Asia/Jerusalem")
except Exception:
    IL_TZ = datetime.timezone(datetime.timedelta(hours=2))

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = str(os.environ["TELEGRAM_CHAT_ID"])
# Optional: set via GitHub Secret/Env if an anonymous token endpoint is needed later
ONTOPO_TOKEN_URL = os.environ.get("ONTOPO_TOKEN_URL", "")
# Verified with "he"; you can test "en" if you want Ontopo to return English area labels
ONTOPO_LOCALE = "he"

API_URL = "https://ontopo.com/api/availability_search"
DATA_FILE = pathlib.Path("ontopo_data.json")
DEVICE_ID = str(uuid.uuid4())
MAX_PROBES_PER_RUN = 80
MAX_RANGE_DAYS = 90
DEFAULT_ANY_DAYS = 14
DEFAULT_WEEKDAY_WINDOW_DAYS = 60
STRICT_15_MIN_SLOTS = True

URL_SLUG_RE = re.compile(
    r"(?:https?://)?(?:www\.)?ontopo\.com/[^/\s]+/[^/\s]+/page/([A-Za-z0-9_-]+)/?(?:\?[^\s]*)?(?:#[^\s]*)?",
    re.IGNORECASE,
)
LONG_NUMERIC_SLUG_RE = re.compile(r"(?<![A-Za-z0-9_])(\d{5,20})(?![A-Za-z0-9_])")
ALNUM_SLUG_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]{4,20})(?![A-Za-z0-9_-])")

DATE_TOKEN_RE = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?)"
DATE_RANGE_RE = re.compile(rf"(?<![\d./-])({DATE_TOKEN_RE})\s*[-–]\s*({DATE_TOKEN_RE})(?![\d./-])")
SINGLE_DATE_RE = re.compile(rf"(?<![\d./-])({DATE_TOKEN_RE})(?![\d./-])")
DURATION_RE = re.compile(
    r"(?:^|[\s,])(\d+)\s*(d|day|days|w|week|weeks|m|mo|month|months)(?=[\s,/]|$)",
    re.IGNORECASE,
)
TIME_TOKEN_RE = r"\d{1,2}:?\d{2}"

SIZE_NUMBER_RE = re.compile(
    r"^(?:for\s+)?(\d+)\s*(?:person|people|persons|guest|guests|diner|diners|seat|seats|pax)?$",
    re.IGNORECASE,
)

# Python weekday(): Monday=0 ... Saturday=5, Sunday=6
WEEKDAY_NAME_MAP = {
    "sun": 6, "sunday": 6,
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
}
WEEKDAY_ORDER = [6, 0, 1, 2, 3, 4, 5]
WEEKDAY_LABELS = {6: "Sun", 0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri", 5: "Sat"}

RELATIVE_PHRASES = {
    "month": 30,
    "week": 7,
}

FILLER_WORDS = {
    "ahead", "next", "for", "on", "or", "and", "every", "in", "the", "of",
    "from", "now", "today", "starting", "rolling", "within", "forward",
    "date", "dates", "day", "days",
}


def load_data() -> dict:
    if DATA_FILE.exists():
        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("last_update_id", 0)
                data.setdefault("watches", [])
                data.setdefault("last_seen", {})
                return data
        except Exception:
            pass
    return {"last_update_id": 0, "watches": [], "last_seen": {}}


def save_data(data: dict) -> None:
    DATA_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def tg_call(method: str, payload: dict | None = None) -> dict | None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    headers = {}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as e:
        print(f"[Telegram] {method} error: {e}")
        return None


def send_telegram(text: str) -> None:
    tg_call("sendMessage", {
        "chat_id": CHAT_ID,
        "text": text[:4000],
        "disable_web_page_preview": True,
    })


def clean_restaurant_name(raw_name: str) -> str:
    cleaned = re.sub(r"\(\s*\)", "", raw_name)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip(" \t\r\n-–—:,")


def parse_restaurant_item(raw: str) -> tuple[str, str]:
    s = raw.strip()
    if not s:
        raise ValueError("Restaurant field is empty.")

    # 1. Ontopo URL anywhere in the item (e.g. "Asa https://ontopo.com/he/il/page/99180045")
    m_url = URL_SLUG_RE.search(s)
    if m_url:
        slug = m_url.group(1)
        name = clean_restaurant_name(s[:m_url.start()] + " " + s[m_url.end():])
        return slug, name

    # 2. Prefer numeric slug of 5+ digits (avoids confusing "Bar 51" with the slug)
    num_matches = list(LONG_NUMERIC_SLUG_RE.finditer(s))
    if num_matches:
        m = num_matches[-1]
        slug = m.group(1)
        name = clean_restaurant_name(s[:m.start()] + " " + s[m.end():])
        return slug, name

    # 3. Fallback: alphanumeric token containing at least one digit (length 4-20)
    alnum_matches = [m for m in ALNUM_SLUG_RE.finditer(s) if any(ch.isdigit() for ch in m.group(1))]
    if alnum_matches:
        m = alnum_matches[-1]
        slug = m.group(1)
        name = clean_restaurant_name(s[:m.start()] + " " + s[m.end():])
        return slug, name

    # 4. Single ASCII slug token with no spaces
    if len(s.split()) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{4,20}", s):
        return s, ""

    raise ValueError(
        f"No Ontopo slug or URL found in '{s}'. "
        "Example: 'Asa 99180045' or 'Asa https://ontopo.com/he/il/page/99180045'."
    )


def parse_size(raw: str) -> int:
    s_clean = raw.strip().lower().replace("'", "")
    if s_clean in ("couple", "a couple", "pair"):
        return 2
    if s_clean in ("solo", "single", "one", "one person"):
        return 1

    m = SIZE_NUMBER_RE.fullmatch(s_clean)
    if not m:
        raise ValueError(f"Invalid party size: '{raw}'. Examples: '2 person', '2 people', '4'.")
    size = int(m.group(1))
    if size < 1:
        raise ValueError("Party size must be 1 or more.")
    return size


def format_size(size: int) -> str:
    return "1 person" if size == 1 else f"{size} people"


def parse_single_date(raw: str, today: datetime.date) -> datetime.date:
    s = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return datetime.date.fromisoformat(s)
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", s)
    if not m:
        raise ValueError(f"Unrecognized date format: {s} (use DD/MM, DD/MM/YYYY, or YYYY-MM-DD).")
    day, month = int(m.group(1)), int(m.group(2))
    year_str = m.group(3)
    if year_str:
        year = int(year_str)
        if year < 100:
            year += 2000
        return datetime.date(year, month, day)
    # No year specified: pick current year, or next year if date already passed
    try:
        candidate = datetime.date(today.year, month, day)
    except ValueError:
        candidate = datetime.date(today.year + 1, month, day)
    if candidate < today:
        candidate = datetime.date(today.year + 1, month, day)
    return candidate


def parse_single_weekday(tok: str) -> int | None:
    t = tok.strip().lower().replace("'", "").replace('"', "")
    return WEEKDAY_NAME_MAP.get(t)


def parse_date_spec(raw: str, today: datetime.date) -> dict:
    explicit_dates: set[datetime.date] = set()
    rolling_days: int | None = None
    weekdays: set[int] = set()
    has_any = False

    def handle_range(match: re.Match) -> str:
        start = parse_single_date(match.group(1), today)
        end = parse_single_date(match.group(2), today)
        if end < start:
            raise ValueError(f"Reversed date range: {match.group(0)}")
        if (end - start).days > MAX_RANGE_DAYS:
            raise ValueError(f"Date range is too large (max {MAX_RANGE_DAYS} days): {match.group(0)}")
        cur = start
        while cur <= end:
            explicit_dates.add(cur)
            cur += datetime.timedelta(days=1)
        return " "

    def handle_single(match: re.Match) -> str:
        explicit_dates.add(parse_single_date(match.group(1), today))
        return " "

    remainder = DATE_RANGE_RE.sub(handle_range, raw)
    remainder = SINGLE_DATE_RE.sub(handle_single, remainder)

    # Extract numeric durations such as "2 months", "2m", "60d", "3 weeks"
    def handle_duration(match: re.Match) -> str:
        nonlocal rolling_days
        n = int(match.group(1))
        unit = match.group(2).lower()
        if n < 1:
            raise ValueError(f"Invalid duration: {match.group(0).strip()}")
        if unit in ("d", "day", "days"):
            days = n
        elif unit in ("w", "week", "weeks"):
            days = n * 7
        else:
            days = n * 30
        if rolling_days is not None:
            raise ValueError("Two different rolling durations were provided in the same command.")
        rolling_days = days
        return " "

    remainder = DURATION_RE.sub(handle_duration, remainder)

    # Replace "/" after date tokens are already stripped, so "wed/thu" parses cleanly
    for raw_tok in remainder.replace(",", " ").replace("/", " ").split():
        tok = raw_tok.strip().lower().replace("'", "").replace('"', "")
        if not tok:
            continue
        if tok in ("any", "anydate"):
            has_any = True
        elif tok in RELATIVE_PHRASES:
            if rolling_days is not None:
                raise ValueError("Two different rolling durations were provided in the same command.")
            rolling_days = RELATIVE_PHRASES[tok]
        elif tok in FILLER_WORDS:
            continue
        elif "-" in tok or "–" in tok:
            parts = re.split(r"[-–]", tok)
            if len(parts) != 2:
                raise ValueError(f"Invalid weekday range: {raw_tok}")
            w_start = parse_single_weekday(parts[0])
            w_end = parse_single_weekday(parts[1])
            if w_start is None or w_end is None:
                raise ValueError(f"Unrecognized range in date field: {raw_tok}")
            cur = w_start
            while True:
                weekdays.add(cur)
                if cur == w_end:
                    break
                cur = (cur + 1) % 7
        else:
            w = parse_single_weekday(tok)
            if w is None:
                raise ValueError(f"Unrecognized term in date field: '{raw_tok}'")
            weekdays.add(w)

    if explicit_dates and (rolling_days is not None or has_any):
        raise ValueError("Cannot mix explicit dates with a rolling window (like '2 months ahead' or 'any') in one command.")

    ordered_weekdays = [w for w in WEEKDAY_ORDER if w in weekdays] if weekdays else None

    if explicit_dates:
        if ordered_weekdays is not None:
            filtered = sorted(d for d in explicit_dates if d.weekday() in weekdays)
            if not filtered:
                raise ValueError("None of the dates in your range fall on the selected weekdays.")
            return {
                "dates": [d.isoformat() for d in filtered],
                "rolling_days": None,
                "weekdays": ordered_weekdays,
            }
        return {
            "dates": sorted(d.isoformat() for d in explicit_dates),
            "rolling_days": None,
            "weekdays": None,
        }

    if rolling_days is not None:
        if rolling_days > MAX_RANGE_DAYS:
            raise ValueError(f"Rolling window is too large (max {MAX_RANGE_DAYS} days).")
        return {
            "dates": [],
            "rolling_days": rolling_days,
            "weekdays": ordered_weekdays,
        }

    if ordered_weekdays is not None:
        return {
            "dates": [],
            "rolling_days": DEFAULT_WEEKDAY_WINDOW_DAYS,
            "weekdays": ordered_weekdays,
        }

    if has_any:
        return {
            "dates": [],
            "rolling_days": DEFAULT_ANY_DAYS,
            "weekdays": None,
        }

    raise ValueError("No dates provided.")


def resolve_watch_dates(w: dict, today: datetime.date) -> list[str]:
    rolling_days = w.get("rolling_days")
    weekdays = set(w["weekdays"]) if w.get("weekdays") else None
    if rolling_days:
        dates = []
        for offset in range(int(rolling_days)):
            d = today + datetime.timedelta(days=offset)
            if weekdays is None or d.weekday() in weekdays:
                dates.append(d.isoformat())
        return dates

    today_iso = today.isoformat()
    dates = [d for d in w.get("dates", []) if d >= today_iso]
    if weekdays is not None:
        dates = [d for d in dates if datetime.date.fromisoformat(d).weekday() in weekdays]
    return dates


def parse_single_time(raw: str) -> int:
    s = raw.strip().replace(":", "")
    if not re.fullmatch(r"\d{3,4}", s):
        raise ValueError(f"Unrecognized time format: {raw} (use HH:MM, e.g. 18:30).")
    s = s.zfill(4)
    hh, mm = int(s[:2]), int(s[2:])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Invalid time: {raw}")
    return hh * 60 + mm


def fmt_minutes(mins: int) -> str:
    return f"{mins // 60:02d}:{mins % 60:02d}"


def parse_times(raw: str) -> list[dict]:
    if raw.strip().lower() in ("any", "any time", "anytime", "all day"):
        return [{"start": 12 * 60, "end": 23 * 60}]
    specs = []
    for part in [p.strip() for p in raw.split(",") if p.strip()]:
        m_range = re.fullmatch(rf"({TIME_TOKEN_RE})\s*[-–]\s*({TIME_TOKEN_RE})", part)
        if m_range:
            start = parse_single_time(m_range.group(1))
            end = parse_single_time(m_range.group(2))
            if end < start:
                raise ValueError(f"Reversed time range: {part}")
            specs.append({"start": start, "end": end})
        else:
            t = parse_single_time(part)
            specs.append({"start": t, "end": t})
    if not specs:
        raise ValueError("No times provided.")
    return specs


def snap_to_15(mins: int, mode: str = "nearest") -> int:
    if mode == "floor":
        snapped = (mins // 15) * 15
    elif mode == "ceil":
        snapped = ((mins + 14) // 15) * 15
    else:
        snapped = ((mins + 7) // 15) * 15
    return max(0, min(snapped, 23 * 60 + 45))


def build_probe_times(time_specs: list[dict]) -> list[str]:
    probes: list[int] = []
    for spec in time_specs:
        s_grid = snap_to_15(spec["start"], "floor")
        e_grid = snap_to_15(spec["end"], "ceil")
        if e_grid - s_grid <= 60:
            probes.append(min(e_grid, s_grid + 30))
        else:
            cur = s_grid + 30
            while cur <= e_grid:
                probes.append(cur)
                cur += 60
            if e_grid - probes[-1] > 45:
                probes.append(snap_to_15(e_grid - 15, "floor"))
    # Deduplicate while preserving order
    unique = []
    for p in probes:
        p = snap_to_15(p, "nearest")
        hhmm = f"{p // 60:02d}{p % 60:02d}"
        if hhmm not in unique:
            unique.append(hhmm)
    return unique


def time_in_specs(hhmm: str, time_specs: list[dict]) -> bool:
    if not re.fullmatch(r"\d{4}", hhmm):
        return False
    mins = int(hhmm[:2]) * 60 + int(hhmm[2:])
    return any(spec["start"] <= mins <= spec["end"] for spec in time_specs)


def fetch_anonymous_token() -> str | None:
    if not ONTOPO_TOKEN_URL:
        return None
    req = urllib.request.Request(
        ONTOPO_TOKEN_URL,
        data=b"{}",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://ontopo.com",
            "Referer": "https://ontopo.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            return payload.get("jwt_token") or payload.get("token")
    except Exception as e:
        print(f"[Ontopo] Failed to fetch anonymous token: {e}")
        return None


def search_ontopo(slug: str, date_iso: str, time_hhmm: str, size: int, token: str | None) -> dict | None:
    body = {
        "slug": slug,
        "locale": ONTOPO_LOCALE,
        "criteria": {
            "date": date_iso.replace("-", ""),
            "time": time_hhmm,
            "size": str(size),
        },
        "data": {
            "analytics": {
                "market_id": "",
                "venue_id": "",
                "referrer_domain": None,
                "device_id": DEVICE_ID,
                "platform": "web",
                "distributor_id": "il",
                "origin": "venue_page",
                "sub_origin": None,
            }
        },
    }
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9,he;q=0.8",
        "Content-Type": "application/json",
        "Origin": "https://ontopo.com",
        "Referer": f"https://ontopo.com/{ONTOPO_LOCALE}/il/page/{slug}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }
    if token:
        headers["token"] = token

    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        err_text = e.read().decode("utf-8", errors="replace")[:500]
        print(f"[Ontopo {slug} {date_iso} {time_hhmm}] HTTP {e.code}: {err_text}")
        return None
    except Exception as e:
        print(f"[Ontopo {slug} {date_iso} {time_hhmm}] Error: {e}")
        return None


def format_weekdays(weekdays: list[int] | None) -> str:
    if not weekdays:
        return ""
    ordered = [w for w in WEEKDAY_ORDER if w in weekdays]
    return ", ".join(WEEKDAY_LABELS[w] for w in ordered)


def format_watch_line(w: dict) -> str:
    venue_name = (w.get("name") or "").strip()
    venue_txt = f"{venue_name} ({w['slug']})" if venue_name else w["slug"]
    size_txt = format_size(w["size"])

    wd_txt = format_weekdays(w.get("weekdays"))
    if w.get("rolling_days"):
        dates_txt = f"next {w['rolling_days']} days"
        if wd_txt:
            dates_txt += f" ({wd_txt})"
    else:
        dates_txt = ", ".join(
            datetime.date.fromisoformat(d).strftime("%d/%m/%Y") for d in w.get("dates", [])[:4]
        )
        if len(w.get("dates", [])) > 4:
            dates_txt += f" (+{len(w['dates']) - 4})"
        if wd_txt:
            dates_txt += f" [{wd_txt}]"

    times_txt = ", ".join(
        fmt_minutes(t["start"]) if t["start"] == t["end"] else f"{fmt_minutes(t['start'])}-{fmt_minutes(t['end'])}"
        for t in w["times"]
    )
    area_txt = f" | area: {w['area']}" if w.get("area") else ""
    return f"#{w['id']} | {venue_txt} | {size_txt} | {dates_txt} | {times_txt}{area_txt}"


HELP_TEXT = (
    "🍽️ Ontopo Alert Commands:\n\n"
    "➕ Add watch:\n"
    "/add <Name Slug/URL> | <Party Size> | <Dates / Weekdays> | <Times> [| Area]\n\n"
    "Examples:\n"
    "/add Asa 99180045 | 2 person | 2 months ahead, wed/thu | 18:00-21:00\n"
    "/add Asa 99180045 | 2 people | 2 months ahead, wed/thu | 18:00-21:00 | bar\n"
    "/add Asa https://ontopo.com/he/il/page/99180045 | 4 people | 04/01 | any time\n"
    "/add Asa 99180045, Bar 51 12345678 | 2 person | 25/12-25/02 wed/thu | 19:00-22:00\n\n"
    "💡 Tips & limits:\n"
    "• Relative windows (e.g. '2 months ahead') roll forward every day until deleted\n"
    "• Fixed ranges (e.g. '25/12-25/02') stop after the end date\n"
    "• 'any' in dates = next 14 days (or 60 days when combined with weekdays)\n"
    "• 'any time' = 12:00-23:00\n"
    "• Max window: 90 days | Cap: 80 API checks per run (shared across watches)\n\n"
    "✏️ /rename <id> <name> — Set or update a watch's restaurant name\n"
    "📋 /list — Show active watches\n"
    "🗑️ /del <id> — Delete a watch (e.g. /del 1)\n"
    "🧹 /clear — Delete all watches\n"
    "ℹ️ /help — Show this help\n\n"
    "Note: Commands are processed on the next GitHub Actions run."
)


def process_telegram_commands(data: dict, today: datetime.date) -> None:
    offset = int(data.get("last_update_id", 0)) + 1
    resp = tg_call(f"getUpdates?offset={offset}&timeout=0")
    if not resp or not resp.get("ok"):
        return

    updates = resp.get("result") or []
    for upd in updates:
        upd_id = int(upd.get("update_id", 0))
        if upd_id > data["last_update_id"]:
            data["last_update_id"] = upd_id

        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != CHAT_ID:
            continue

        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue

        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/help", "/start"):
            send_telegram(HELP_TEXT)

        elif cmd == "/list":
            watches = data["watches"]
            if not watches:
                send_telegram("No active Ontopo watches.")
            else:
                lines = [format_watch_line(w) for w in watches]
                send_telegram("📋 Active Ontopo watches:\n\n" + "\n".join(lines))

        elif cmd == "/clear":
            data["watches"] = []
            data["last_seen"] = {}
            send_telegram("🧹 All Ontopo watches cleared.")

        elif cmd == "/del":
            if not arg.isdigit():
                send_telegram("Usage: /del <watch id> (e.g. /del 1)")
                continue
            target_id = int(arg)
            before = len(data["watches"])
            data["watches"] = [w for w in data["watches"] if w["id"] != target_id]
            data["last_seen"].pop(str(target_id), None)
            if len(data["watches"]) < before:
                send_telegram(f"🗑️ Watch #{target_id} deleted.")
            else:
                send_telegram(f"No watch found with id #{target_id}.")

        elif cmd == "/rename":
            rename_parts = arg.split(maxsplit=1)
            if len(rename_parts) < 2 or not rename_parts[0].isdigit():
                send_telegram("Usage: /rename <watch id> <new name> (e.g. /rename 1 Asa)")
                continue
            target_id = int(rename_parts[0])
            new_name = clean_restaurant_name(rename_parts[1])
            target = next((w for w in data["watches"] if w["id"] == target_id), None)
            if not target:
                send_telegram(f"No watch found with id #{target_id}.")
                continue
            target["name"] = new_name
            send_telegram(f"✏️ Restaurant name updated:\n{format_watch_line(target)}")

        elif cmd == "/add":
            fields = [f.strip() for f in arg.split("|")]
            if len(fields) < 4:
                send_telegram(
                    "Invalid format. Expected:\n"
                    "/add <Name Slug/URL> | <Party Size> | <Dates / Weekdays> | <Times> [| Area]\n\n"
                    "Example:\n"
                    "/add Asa 99180045 | 2 person | 2 months ahead, wed/thu | 18:00-21:00"
                )
                continue
            try:
                raw_restaurants, raw_size, raw_dates, raw_times = fields[:4]
                area_filter = fields[4].strip() if len(fields) >= 5 else ""

                restaurants: list[tuple[str, str]] = []
                seen_slugs: set[str] = set()
                for item in raw_restaurants.split(","):
                    if not item.strip():
                        continue
                    slug, name = parse_restaurant_item(item)
                    if slug not in seen_slugs:
                        seen_slugs.add(slug)
                        restaurants.append((slug, name))
                if not restaurants:
                    raise ValueError("No restaurants provided.")

                size = parse_size(raw_size)
                date_spec = parse_date_spec(raw_dates, today)
                times = parse_times(raw_times)

                next_id = max((w["id"] for w in data["watches"]), default=0) + 1
                added_lines = []
                probe_estimate = 0
                for slug, name in restaurants:
                    watch = {
                        "id": next_id,
                        "name": name,
                        "slug": slug,
                        "dates": date_spec["dates"],
                        "rolling_days": date_spec["rolling_days"],
                        "weekdays": date_spec["weekdays"],
                        "times": times,
                        "size": size,
                        "area": area_filter,
                    }
                    data["watches"].append(watch)
                    added_lines.append(format_watch_line(watch))
                    probe_estimate += len(resolve_watch_dates(watch, today)) * len(build_probe_times(times))
                    next_id += 1

                confirm = "✅ Watch added (checking now):\n\n" + "\n".join(added_lines)
                if probe_estimate > MAX_PROBES_PER_RUN:
                    confirm += (
                        f"\n\n⚠️ Note: This watch needs ~{probe_estimate} API checks, "
                        f"above the cap of {MAX_PROBES_PER_RUN} per run — some dates will be skipped. "
                        "Consider narrowing the date range or time window."
                    )
                send_telegram(confirm)
            except ValueError as e:
                send_telegram(f"⚠️ Error adding watch: {e}")


def check_watches(data: dict, today: datetime.date) -> None:
    # Keep rolling watches alive; drop static watches once all dates pass
    active_watches = []
    today_iso = today.isoformat()
    for w in data["watches"]:
        if w.get("rolling_days"):
            active_watches.append(w)
        else:
            future_dates = [d for d in w.get("dates", []) if d >= today_iso]
            if future_dates:
                w["dates"] = future_dates
                active_watches.append(w)
            else:
                data["last_seen"].pop(str(w["id"]), None)
    data["watches"] = active_watches

    if not active_watches:
        print("No active Ontopo watches.")
        return

    token = fetch_anonymous_token()
    probes_used = 0
    new_alerts = []

    for w in active_watches:
        wid = str(w["id"])
        slug = w["slug"]
        venue_name = (w.get("name") or "").strip()
        venue_label = venue_name if venue_name else f"Ontopo ({slug})"
        size = w["size"]
        time_specs = w["times"]
        area_filter = (w.get("area") or "").strip().lower()
        probe_times = build_probe_times(time_specs)
        target_dates = resolve_watch_dates(w, today)
        target_dates_set = set(target_dates)

        if not target_dates:
            print(f"[Watch #{wid}] No matching upcoming dates.")
            continue

        previous_keys = set(data["last_seen"].get(wid, []))
        current_keys: set[str] = set()
        fully_probed_dates: set[str] = set()
        new_hits_for_watch: dict[str, list[str]] = {}
        any_success = False

        for d_iso in target_dates:
            if probes_used + len(probe_times) > MAX_PROBES_PER_RUN and probes_used > 0:
                print(
                    f"[Watch #{wid}] Reached MAX_PROBES_PER_RUN ({MAX_PROBES_PER_RUN}); "
                    f"remaining dates skipped from {d_iso}."
                )
                break

            all_probes_ok = True
            for probe_hhmm in probe_times:
                if probes_used >= MAX_PROBES_PER_RUN:
                    all_probes_ok = False
                    break
                probes_used += 1
                resp = search_ontopo(slug, d_iso, probe_hhmm, size, token)
                time.sleep(0.4)

                if not isinstance(resp, dict) or "areas" not in resp:
                    all_probes_ok = False
                    continue
                any_success = True

                for area in resp.get("areas") or []:
                    area_name = (area.get("name") or "").strip()
                    area_text = (area.get("text") or "").strip()
                    area_id = (area.get("id") or "").strip()

                    if area_filter:
                        haystack = f"{area_name} {area_text} {area_id}".lower()
                        if area_filter not in haystack:
                            continue

                    for opt in area.get("options") or []:
                        if opt.get("method") != "seat":
                            continue
                        t_hhmm = str(opt.get("time") or "")
                        if not time_in_specs(t_hhmm, time_specs):
                            if STRICT_15_MIN_SLOTS and int(t_hhmm[2:]) % 15 != 0:
                                continue

                        slot_label = f"{t_hhmm[:2]}:{t_hhmm[2:]}"
                        area_label = area_name or area_text or area_id or "General"
                        key = f"{d_iso}|{t_hhmm}|{area_label}"
                        current_keys.add(key)
                        if key not in previous_keys:
                            new_hits_for_watch.setdefault(d_iso, []).append(
                                f"{slot_label} ({area_label})"
                            )

            if all_probes_ok:
                fully_probed_dates.add(d_iso)

        if not any_success:
            print(f"[Watch #{wid}] No valid API responses (check token/WAF logs above).")
            continue

        # Preserve prior state for dates that were skipped or only partially probed
        merged_keys = {
            k for k in previous_keys
            if (k_date := k.split("|", 1)[0]) >= today_iso
            and k_date in target_dates_set
            and k_date not in fully_probed_dates
        }
        merged_keys.update(current_keys)
        data["last_seen"][wid] = sorted(merged_keys)

        if new_hits_for_watch:
            lines = []
            for d_iso in sorted(new_hits_for_watch.keys()):
                dt = datetime.date.fromisoformat(d_iso)
                d_label = f"{WEEKDAY_LABELS[dt.weekday()]} {dt.strftime('%d/%m/%Y')}"
                slots = ", ".join(sorted(set(new_hits_for_watch[d_iso])))
                lines.append(f"• {d_label}: {slots}")
            link = f"https://ontopo.com/he/il/page/{slug}"
            new_alerts.append(
                f"🍽️ Seats available at {venue_label} — Watch #{wid} ({format_size(size)}):\n"
                + "\n".join(lines)
                + f"\nBook: {link}"
            )

    if new_alerts:
        send_telegram("\n\n".join(new_alerts))
        print(f"Sent Ontopo Telegram alerts (probes used: {probes_used}).")
    else:
        print(f"No new Ontopo seat slots found (probes used: {probes_used}).")


def main() -> None:
    today = datetime.datetime.now(IL_TZ).date()
    data = load_data()
    process_telegram_commands(data, today)
    check_watches(data, today)
    save_data(data)


if __name__ == "__main__":
    main()
