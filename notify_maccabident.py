import html
import json
import os
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request

# סניפים למעקב
CLINICS = [
    {"name": "שוק בצלאל", "id": "1"},
    {"name": "רמת השרון", "id": "10"},
    {"name": "תל אביב ויצמן", "id": "63"},
]

# רשימת שינניות מועדפות (ניתן לרשום שם חלקי או מלא, למשל "נטליה").
# אם משאירים רשימה ריקה [] — הבוט יתריע על כל שיננית פנויה.
PREFERRED_HYGIENISTS = [
    "מירי",
    "רנה",
]

# שינניות לפסילה — כל שם ברשימה הזו יסונן החוצה תמיד
EXCLUDED_HYGIENISTS = [
    "אירנה",
]

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
FORCE_NOTIFY = os.environ.get("FORCE_NOTIFY", "0") == "1"

API_URL = "https://maccabi-dent.com/wp-admin/admin-ajax.php"
STATE_FILE = pathlib.Path("last_seen.json")
BOOKING_PAGE = "https://maccabi-dent.com/%D7%94%D7%90%D7%96%D7%95%D7%A8-%D7%94%D7%90%D7%99%D7%A9%D7%99/"


def send_telegram(message: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": CHAT_ID,
        "text": message[:4000],
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data)
    urllib.request.urlopen(req, timeout=15)


def normalize_name(name: str) -> str:
    # מנקה תווים מיוחדים/גרשיים (כמו ד"ר) ומקיף ברווחים להתאמת מילים שלמות
    cleaned = re.sub(r"[^א-תa-zA-Z0-9]+", " ", html.unescape(name)).strip()
    return f" {cleaned} "


def matches_any(normalized_doc: str, names_list: list[str]) -> bool:
    for item in names_list:
        cleaned_item = re.sub(r"[^א-תa-zA-Z0-9]+", " ", item).strip()
        if cleaned_item and f" {cleaned_item} " in normalized_doc:
            return True
    return False


def is_allowed_hygienist(doctor_name: str) -> bool:
    normalized_doc = normalize_name(doctor_name)

    # 1. פסילה קודמת לכל
    if EXCLUDED_HYGIENISTS and matches_any(normalized_doc, EXCLUDED_HYGIENISTS):
        return False

    # 2. אם אין רשימת מועדפות, כל מי שלא נפסלה מאושרת
    if not PREFERRED_HYGIENISTS:
        return True

    # 3. בדיקת התאמה לרשימת המועדפות
    return matches_any(normalized_doc, PREFERRED_HYGIENISTS)


def fetch_page(clinic_id: str, page_num: int) -> dict | None:
    payload = urllib.parse.urlencode({
        "action": "get_lines",
        "data[macabi_id]": clinic_id,
        "data[service_type]": "hygenist",
        "data[age]": "A",
        "paged": str(page_num),
        "selecteddoc": "",
        "getnearby": "false",
        "updateminicalander": "true",
        "specificdate": "",
        "bday": "1990-01-01",
        "show_video": "",
    }).encode("utf-8")

    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "he-IL,he;q=0.9,en-US;q=0.8,en;q=0.7",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": "https://maccabi-dent.com",
        "Referer": "https://maccabi-dent.com/",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "X-Requested-With": "XMLHttpRequest",
    }

    req = urllib.request.Request(API_URL, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        print(f"[Clinic {clinic_id}] HTTP Error {e.code}: {e.reason}")
        print(e.read().decode("utf-8", errors="replace")[:1000])
        return None
    except Exception as e:
        print(f"[Clinic {clinic_id}] Request failed: {e}")
        return None

    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        print(f"[Clinic {clinic_id}] Non-JSON response (possible WAF block): {raw[:300]}")
        return None


def get_all_clinic_slots(clinic_id: str) -> list[str] | None:
    first_page = fetch_page(clinic_id, 1)
    if not first_page or first_page.get("status") != "success":
        return None

    merged_lines = {}
    if isinstance(first_page.get("lines"), dict):
        merged_lines.update(first_page["lines"])

    total_pages = min(int(first_page.get("pages") or 1), 5)
    for page_num in range(2, total_pages + 1):
        page_data = fetch_page(clinic_id, page_num)
        if page_data and isinstance(page_data.get("lines"), dict):
            merged_lines.update(page_data["lines"])

    formatted_days = []
    for epoch in sorted(merged_lines.keys(), key=lambda x: int(x) if str(x).isdigit() else 0):
        day_slots = merged_lines[epoch]
        if not isinstance(day_slots, dict):
            continue

        date_header = ""
        slot_strings = []

        for time_key in sorted(day_slots.keys()):
            slot_obj = day_slots[time_key]
            if not isinstance(slot_obj, dict):
                continue

            if not date_header:
                d = str(slot_obj.get("day", "")).zfill(2)
                m = str(slot_obj.get("month", "")).zfill(2)
                y = str(slot_obj.get("year", ""))
                dayname = html.unescape(str(slot_obj.get("dayname", "")))
                date_header = f"{d}/{m}/{y} (יום {dayname}')" if dayname else f"{d}/{m}/{y}"

            t = slot_obj.get("time", time_key)
            inner = slot_obj.get("lines") or []

            matching_docs = []
            for entry in inner:
                if not isinstance(entry, dict):
                    continue
                doc = html.unescape(str(entry.get("doctor_name", ""))).strip()
                if is_allowed_hygienist(doc):
                    matching_docs.append(doc)

            if matching_docs:
                docs_label = ", ".join(dict.fromkeys(matching_docs))
                slot_strings.append(f"{t} ({docs_label})" if docs_label else t)

        if date_header and slot_strings:
            formatted_days.append(f"• {date_header}: {', '.join(slot_strings)}")

    return formatted_days


def main() -> None:
    previous_state = {}
    if STATE_FILE.exists():
        try:
            previous_state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            previous_state = {}

    current_state = {}
    report_sections = []
    any_success = False

    for clinic in CLINICS:
        cid = clinic["id"]
        cname = clinic["name"]
        slots = get_all_clinic_slots(cid)

        if slots is None:
            print(f"[{cname}] Failed to fetch slots.")
            continue

        any_success = True
        current_state[cid] = slots
        print(f"[{cname}] Found {len(slots)} matching available days.")

        if slots:
            report_sections.append(f"📍 {cname} ({len(slots)} ימים פנויים):\n" + "\n".join(slots))

    if not any_success:
        print("All clinic requests failed (check if GitHub IP is blocked by WAF).")
        return

    STATE_FILE.write_text(json.dumps(current_state, ensure_ascii=False, indent=2), encoding="utf-8")

    if report_sections and (FORCE_NOTIFY or current_state != previous_state):
        msg = (
            "🦷 תורים פנויים לשיננית במכבידנט:\n\n"
            + "\n\n".join(report_sections)
            + f"\n\nלזימון תור:\n{BOOKING_PAGE}"
        )
        send_telegram(msg)
        print("Telegram alert sent!")
    else:
        print("No changes in matching available slots since last check.")


if __name__ == "__main__":
    main()
