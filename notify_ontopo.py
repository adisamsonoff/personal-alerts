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

API_URL = "https://ontopo.com/api/availability_search"
DATA_FILE = pathlib.Path("ontopo_data.json")
DEVICE_ID = str(uuid.uuid4())
MAX_PROBES_PER_RUN = 30
MAX_RANGE_DAYS = 31

DATE_TOKEN_RE = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?)"
TIME_TOKEN_RE = r"\d{1,2}:?\d{2}"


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


def extract_slug(raw: str) -> str | None:
    s = raw.strip()
    m = re.search(r"ontopo\.com/[^/\s]+/[^/\s]+/page/([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{4,20}", s):
        return s
    return None


def parse_single_date(raw: str, today: datetime.date) -> datetime.date:
    s = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return datetime.date.fromisoformat(s)
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", s)
    if not m:
        raise ValueError(f"פורמט תאריך לא מוכר: {s}")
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


def parse_dates(raw: str, today: datetime.date) -> list[str]:
    result: set[datetime.date] = set()
    for part in [p.strip() for p in raw.split(",") if p.strip()]:
        m_range = re.fullmatch(rf"({DATE_TOKEN_RE})\s*[-–]\s*({DATE_TOKEN_RE})", part)
        if m_range:
            start = parse_single_date(m_range.group(1), today)
            end = parse_single_date(m_range.group(2), today)
            if end < start:
                raise ValueError(f"טווח תאריכים הפוך: {part}")
            if (end - start).days > MAX_RANGE_DAYS:
                raise ValueError(f"טווח גדול מדי (מקסימום {MAX_RANGE_DAYS} ימים): {part}")
            cur = start
            while cur <= end:
                result.add(cur)
                cur += datetime.timedelta(days=1)
        else:
            result.add(parse_single_date(part, today))
    if not result:
        raise ValueError("לא הוזנו תאריכים.")
    return sorted(d.isoformat() for d in result)


def parse_single_time(raw: str) -> int:
    s = raw.strip().replace(":", "")
    if not re.fullmatch(r"\d{3,4}", s):
        raise ValueError(f"פורמט שעה לא מוכר: {raw}")
    s = s.zfill(4)
    hh, mm = int(s[:2]), int(s[2:])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"שעה לא תקינה: {raw}")
    return hh * 60 + mm


def fmt_minutes(mins: int) -> str:
    return f"{mins // 60:02d}:{mins % 60:02d}"


def parse_times(raw: str) -> list[dict]:
    specs = []
    for part in [p.strip() for p in raw.split(",") if p.strip()]:
        m_range = re.fullmatch(rf"({TIME_TOKEN_RE})\s*[-–]\s*({TIME_TOKEN_RE})", part)
        if m_range:
            start = parse_single_time(m_range.group(1))
            end = parse_single_time(m_range.group(2))
            if end < start:
                raise ValueError(f"טווח שעות הפוך: {part}")
            specs.append({"start": start, "end": end})
        else:
            t = parse_single_time(part)
            specs.append({"start": t, "end": t})
    if not specs:
        raise ValueError("לא הוזנו שעות.")
    return specs


def build_probe_times(time_specs: list[dict]) -> list[str]:
    probes: list[int] = []
    for spec in time_specs:
        s, e = spec["start"], spec["end"]
        if e - s <= 60:
            probes.append((s + e) // 2)
        else:
            cur = s + 30
            while cur <= e:
                probes.append(cur)
                cur += 60
            if e - probes[-1] > 45:
                probes.append(e - 15)
    # Deduplicate while preserving order
    unique = []
    for p in probes:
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
        "locale": "he",
        "criteria": {
            "date": date_iso.replace("-", ""),
            "time": time_hhmm,
            "size": str(size),
        },
        "data": {
            "analytics": {
                "market_id": "",
                "venue_id": "",  # אם חוזר HTTP 400 מהשרת, ייתכן שנדרש כאן venue_id ספציפי לכל מסעדה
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
        "Accept-Language": "he-IL,he;q=0.9,en-US;q=0.8,en;q=0.7",
        "Content-Type": "application/json",
        "Origin": "https://ontopo.com",
        "Referer": f"https://ontopo.com/he/il/page/{slug}",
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


def format_watch_line(w: dict) -> str:
    dates_txt = ", ".join(datetime.date.fromisoformat(d).strftime("%d/%m/%Y") for d in w["dates"][:4])
    if len(w["dates"]) > 4:
        dates_txt += f" (+{len(w['dates']) - 4})"
    times_txt = ", ".join(
        fmt_minutes(t["start"]) if t["start"] == t["end"] else f"{fmt_minutes(t['start'])}-{fmt_minutes(t['end'])}"
        for t in w["times"]
    )
    area_txt = f" | אזור: {w['area']}" if w.get("area") else ""
    return f"#{w['id']} | slug: {w['slug']} | {dates_txt} | {times_txt} | {w['size']} סועדים{area_txt}"


HELP_TEXT = (
    "🍽️ פקודות לניהול התראות Ontopo:\n\n"
    "➕ הוספה (תומך בקישור או slug, רשימות עם פסיק וטווחים עם מקף):\n"
    "/add <קישור או slug> | <תאריכים> | <שעות> | <סועדים> [| אזור]\n\n"
    "דוגמאות:\n"
    "/add 99180045 | 04/01 | 18:00-21:00 | 2\n"
    "/add https://ontopo.com/he/il/page/99180045 | 04/01-07/01 | 19:00,20:30 | 2 | בר\n"
    "/add 99180045,12345678 | 04/01,06/01 | 18:30-22:00 | 4\n\n"
    "📋 /list — הצגת ההתראות הפעילות\n"
    "🗑️ /del <מספר> — מחיקת התראה (למשל /del 1)\n"
    "🧹 /clear — מחיקת כל ההתראות\n"
    "ℹ️ /help — הצגת ההוראות האלה\n\n"
    "שימי לב: הפקודות מעובדות בריצה הבאה של GitHub Actions."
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
                send_telegram("אין כרגע התראות Ontopo פעילות.")
            else:
                lines = [format_watch_line(w) for w in watches]
                send_telegram("📋 התראות Ontopo פעילות:\n\n" + "\n".join(lines))

        elif cmd == "/clear":
            data["watches"] = []
            data["last_seen"] = {}
            send_telegram("🧹 כל התראות Ontopo נמחקו.")

        elif cmd == "/del":
            if not arg.isdigit():
                send_telegram("למחיקה שלחי: /del <מספר ההתראה> (למשל /del 1)")
                continue
            target_id = int(arg)
            before = len(data["watches"])
            data["watches"] = [w for w in data["watches"] if w["id"] != target_id]
            data["last_seen"].pop(str(target_id), None)
            if len(data["watches"]) < before:
                send_telegram(f"🗑️ התראה #{target_id} נמחקה.")
            else:
                send_telegram(f"לא נמצאה התראה עם המספר #{target_id}.")

        elif cmd == "/add":
            fields = [f.strip() for f in arg.split("|")]
            if len(fields) < 4:
                send_telegram(
                    "פורמט לא תקין. דוגמה:\n"
                    "/add 99180045 | 04/01-07/01 | 18:00-21:00 | 2"
                )
                continue
            try:
                raw_slugs, raw_dates, raw_times, raw_size = fields[:4]
                area_filter = fields[4].strip() if len(fields) >= 5 else ""

                slugs = []
                for item in raw_slugs.split(","):
                    slug = extract_slug(item)
                    if not slug:
                        raise ValueError(
                            f"כרגע יש להזין קישור Ontopo או slug מספרי (לא '{item.strip()}')."
                        )
                    if slug not in slugs:
                        slugs.append(slug)

                dates = parse_dates(raw_dates, today)
                times = parse_times(raw_times)
                size = int(raw_size)
                if size < 1:
                    raise ValueError("מספר סועדים חייב להיות 1 ומעלה.")

                next_id = max((w["id"] for w in data["watches"]), default=0) + 1
                added_lines = []
                for slug in slugs:
                    watch = {
                        "id": next_id,
                        "slug": slug,
                        "dates": dates,
                        "times": times,
                        "size": size,
                        "area": area_filter,
                    }
                    data["watches"].append(watch)
                    added_lines.append(format_watch_line(watch))
                    next_id += 1

                send_telegram("✅ ההתראות נוספו וייבדקו כעת:\n\n" + "\n".join(added_lines))
            except ValueError as e:
                send_telegram(f"⚠️ שגיאה בהוספת התראה: {e}")


def check_watches(data: dict, today: datetime.date) -> None:
    # Drop past dates automatically
    active_watches = []
    today_iso = today.isoformat()
    for w in data["watches"]:
        future_dates = [d for d in w["dates"] if d >= today_iso]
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
        size = w["size"]
        time_specs = w["times"]
        area_filter = (w.get("area") or "").strip().lower()
        probe_times = build_probe_times(time_specs)

        previous_keys = set(data["last_seen"].get(wid, []))
        current_keys: set[str] = set()
        new_hits_for_watch: dict[str, list[str]] = {}
        any_success = False

        for d_iso in w["dates"]:
            for probe_hhmm in probe_times:
                if probes_used >= MAX_PROBES_PER_RUN:
                    print("Reached MAX_PROBES_PER_RUN limit.")
                    break
                probes_used += 1
                resp = search_ontopo(slug, d_iso, probe_hhmm, size, token)
                time.sleep(0.5)

                if not isinstance(resp, dict) or "areas" not in resp:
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
                            continue

                        slot_label = f"{t_hhmm[:2]}:{t_hhmm[2:]}"
                        area_label = area_name or area_text or area_id or "כללי"
                        key = f"{d_iso}|{t_hhmm}|{area_label}"
                        current_keys.add(key)
                        if key not in previous_keys:
                            new_hits_for_watch.setdefault(d_iso, []).append(
                                f"{slot_label} ({area_label})"
                            )

        if not any_success:
            print(f"[Watch #{wid}] No valid API responses (check token/WAF logs above).")
            continue

        data["last_seen"][wid] = sorted(current_keys)

        if new_hits_for_watch:
            lines = []
            for d_iso in sorted(new_hits_for_watch.keys()):
                d_label = datetime.date.fromisoformat(d_iso).strftime("%d/%m/%Y")
                slots = ", ".join(sorted(set(new_hits_for_watch[d_iso])))
                lines.append(f"• {d_label}: {slots}")
            link = f"https://ontopo.com/he/il/page/{slug}"
            new_alerts.append(
                f"🍽️ התפנו מקומות ב-Ontopo (התראה #{wid}, {size} סועדים):\n"
                + "\n".join(lines)
                + f"\nלהזמנה: {link}"
            )

    if new_alerts:
        send_telegram("\n\n".join(new_alerts))
        print("Sent Ontopo Telegram alerts.")
    else:
        print("No new Ontopo seat slots found.")


def main() -> None:
    today = datetime.datetime.now(IL_TZ).date()
    data = load_data()
    process_telegram_commands(data, today)
    check_watches(data, today)
    save_data(data)


if __name__ == "__main__":
    main()
