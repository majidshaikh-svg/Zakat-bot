import os, json, logging, tempfile, base64, urllib.request, time, re, io, threading
import requests
try:
    from PIL import Image
    PIL_AVAILABLE = True
except:
    PIL_AVAILABLE = False
import anthropic
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters, ContextTypes

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN  = os.environ.get("TELEGRAM_TOKEN")  # optional — Telegram bot service is no longer used; app runs fine without it
CLAUDE_API_KEY  = os.environ.get("CLAUDE_API_KEY")  # optional at startup — missing key fails only when an AI feature is actually used, not at container start
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0"))
SCRIPT_URL         = "https://script.google.com/macros/s/AKfycbyTmnzrtla5mJ9raKbFETWq58yz25mwLQwsW0BFbmBuSg3Qrvb27MHW3gn1F38dBYAS/exec"
LEDGER_SCRIPT_URL  = os.environ.get("LEDGER_SCRIPT_URL", SCRIPT_URL)
CATEGORIES      = ["Zakat", "Khair", "Asanee"]

CAT_ICON = {
    "Zakat":  "🕌",
    "Khair":  "🤲",
    "Asanee": "👨‍👩‍👧",
}

DIVIDER = "━━━━━━━━━━━━━━━━━━━━"

CONFIRM_PROMPT = (
    "\nReply:\n"
    "  ✅ YES to confirm\n"
    "  ✏️ EDIT to correct\n"
    "  ❌ NO to cancel"
)

EDIT_HELP = (
    "✏️ What to fix? Tell me e.g.:\n"
    "  - 1 is not a transaction\n"
    "  - remove 2\n"
    "  - 3 is 50000\n"
    "  - date is 23 Apr 2026\n"
    "  - 1 date is 23 Apr 2026\n"
    "  - details are Bhabhi Naseem through Rafay - covers Jan 2026\n"
    "  - 1 details are Bhabhi Naseem"
)

# Period keywords — if none found in details, warn user
PERIOD_KEYWORDS = [
    "jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec",
    "ramadan","eid","monthly","quarter","annual","yearly","last month",
    "this month","2024","2025","2026","covers","period","from","to"
]

def has_period(text):
    """Check if text contains a period/coverage reference."""
    if not text:
        return False
    tl = text.lower()
    return any(kw in tl for kw in PERIOD_KEYWORDS)

def compress_image(img_bytes, max_kb=500):
    if not PIL_AVAILABLE:
        return img_bytes
    try:
        img = Image.open(io.BytesIO(img_bytes))
        max_dim = 1200
        if img.width > max_dim or img.height > max_dim:
            img.thumbnail((max_dim, max_dim), Image.LANCZOS)
        output = io.BytesIO()
        quality = 85
        while quality >= 30:
            output.seek(0)
            output.truncate()
            img.save(output, format="JPEG", quality=quality, optimize=True)
            if output.tell() <= max_kb * 1024:
                break
            quality -= 10
        return output.getvalue()
    except Exception as e:
        logger.error(f"Compress error: {e}")
        return img_bytes

def upload_to_drive(img_bytes, filename):
    try:
        img_b64 = base64.b64encode(img_bytes).decode()
        size_kb = len(img_b64) / 1024
        logger.info(f"Drive upload: {filename}, size={size_kb:.0f}KB")
        payload = {"action": "upload_image", "filename": filename, "image_b64": img_b64}
        data = json.dumps(payload).encode()
        req = urllib.request.Request(SCRIPT_URL, data=data, method="POST")
        req.add_header("Content-Type", "text/plain")
        with urllib.request.urlopen(req, timeout=60) as r:
            response_text = r.read().decode()
            result = json.loads(response_text)
        link = result.get("drive_link", "")
        return link
    except Exception as e:
        logger.error(f"Drive upload error: {type(e).__name__}: {e}")
        return ""

def rename_drive_file(drive_link, new_name):
    try:
        if not drive_link:
            return
        file_id = drive_link.split("/d/")[1].split("/")[0]
        payload = {"action": "rename_file", "file_id": file_id, "new_name": new_name}
        data = json.dumps(payload).encode()
        req = urllib.request.Request(SCRIPT_URL, data=data, method="POST")
        req.add_header("Content-Type", "text/plain")
        with urllib.request.urlopen(req, timeout=15) as r:
            pass
    except Exception as e:
        logger.error(f"Drive rename error: {e}")

def get_balances():
    """Read the Charity dashboard figures directly from the summary cells in
    the 'Zakat & Khairat' sheet returned by Apps Script.

    Summary layout (0-based indexes in the returned row array):
      Khair:   total due M1=index 12, total paid M3, remaining M5
      Zakat:   total due R1=index 17, total paid R3, remaining R5
      Asanee:  total due W1=index 22, total paid W3, remaining W5

    The legacy top-level numeric values remain for backward compatibility.
    """
    rows = get_rows()

    def num(row_i, col_i):
        try:
            return float(str(rows[row_i][col_i]).replace(",", "").replace(" ", ""))
        except:
            return 0.0

    mapping = {
        "Khair": 12,
        "Zakat": 17,
        "Asanee": 22,
    }
    bal, dashboard = {}, {}
    for name, col in mapping.items():
        total_due = num(0, col)
        total_paid = num(2, col)
        remaining = num(4, col)
        # Remaining is the single source of truth for LEFT/AHEAD.
        ahead = remaining < 0
        progress = 100.0 if ahead else ((total_paid / total_due) * 100.0 if total_due > 0 else 0.0)
        bal[name] = remaining
        dashboard[name] = {
            "remaining": remaining,
            "status": "ahead" if ahead else "left",
            "amount": abs(remaining),
            "paid_pct": round(max(0.0, min(progress, 100.0)), 1),
            "total_due": total_due,
            "total_paid": total_paid,
        }

    bal["dashboard"] = dashboard
    bal["currency"] = "PKR"
    return bal

def get_rows():
    """Fetch sheet data from the Apps Script web app. Retries with backoff because
    the Charity page fires balances/transactions/insights requests to this same
    SCRIPT_URL concurrently on load, and Apps Script web apps can return an empty
    or non-JSON body under simultaneous hits — which surfaces as a confusing
    'Expecting value: line 1 column 1' JSON error with no other context."""
    url = SCRIPT_URL + "?t=" + str(int(time.time()))
    last_err = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=15) as r:
                raw = r.read().decode()
            return json.loads(raw)
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"Sheet fetch failed after 3 attempts: {last_err}")

def append_entry(date, amount, category, details, drive_link="", raw_message="", input_type="text"):
    payload = {
        "action": "append", "date": date, "amount": amount,
        "category": category, "details": details, "drive_link": drive_link,
        "log_ref": "", "input_type": input_type, "raw_message": raw_message
    }
    data = json.dumps(payload).encode()
    req = urllib.request.Request(SCRIPT_URL, data=data, method="POST")
    req.add_header("Content-Type", "text/plain")
    with urllib.request.urlopen(req, timeout=15) as r:
        result = json.loads(r.read().decode())
    return result.get("txn_id", ""), result.get("row", 0)

def update_entry(txn_id, date=None, amount=None, category=None, details=None):
    """Edit an existing saved entry by txn_id. Requires the Apps Script web app
    to support an 'update' action — see /api/transaction/<id> PUT for details."""
    payload = {"action": "update", "txn_id": txn_id}
    if date is not None:     payload["date"] = date
    if amount is not None:   payload["amount"] = amount
    if category is not None: payload["category"] = category
    if details is not None:  payload["details"] = details
    data = json.dumps(payload).encode()
    req = urllib.request.Request(SCRIPT_URL, data=data, method="POST")
    req.add_header("Content-Type", "text/plain")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode()
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"success": False, "error": "Apps Script did not return JSON — the 'update' action likely isn't implemented in Code.gs yet"}
    except Exception as e:
        return {"success": False, "error": str(e)}

client = anthropic.Anthropic(api_key=CLAUDE_API_KEY)

# ══════════════════════════════════════════════════════
# INSIGHT CACHE — event-driven, not time-driven
# Claude only runs when data actually changes
# ══════════════════════════════════════════════════════
_insight_cache = {
    "charity":  {"insights": [], "generated": None, "generated_ts": None, "row_count": 0, "error": None},
    "pulse":    {"insights": [], "generated": None, "action_count": 0},
    "cards":    {"insights": [], "generated": None, "txn_count": 0},
}
INSIGHTS_MAX_AGE_SECONDS = 24 * 60 * 60  # auto-regenerate after 24h even with no other trigger
_cache_lock = threading.Lock()

def _get_sheet_row_count():
    try:
        rows = get_rows()
        return len([r for r in rows[1:] if len(r) >= 5 and str(r[0]).startswith("TXN-")])
    except:
        return 0

def _generate_charity_insights():
    """Generate charity insights and update cache. Only called on data change."""
    try:
        rows = get_rows()
        data_rows = []
        for row in rows[1:]:
            if len(row) < 5: continue
            if str(row[0]).startswith("TXN-"):
                date=str(row[1]).strip(); amount=str(row[2]).strip()
                head=str(row[3]).strip(); cat=str(row[4]).strip()
                details=str(row[5]).strip() if len(row)>5 else ""
            else:
                date=str(row[1]).strip(); amount=str(row[2]).strip()
                head=str(row[3]).strip(); cat=str(row[4]).strip()
                details=str(row[5]).strip() if len(row)>5 else ""
            if cat not in CATEGORIES: continue
            try: float(str(amount).replace(",",""))
            except: continue
            data_rows.append(f"{date} | {head} | PKR {amount} | {cat} | {details}")

        last_100 = data_rows[-100:] if len(data_rows) > 100 else data_rows
        if not last_100:
            return []

        today = time.strftime("%d-%B-%Y")
        current_month = time.strftime("%B %Y")
        prompt = f"""You are analysing Zakat and charity transaction history for Majid.
Today's date is {today}. Current month is {current_month}.

Here are the last {len(last_100)} transactions (oldest to newest):
Format: TXN_DATE | HEAD/CHANNEL | AMOUNT | CATEGORY | DETAILS
Note: TXN_DATE is when entry was recorded. DETAILS contains the actual coverage period.
{chr(10).join(last_100)}

═══ CRITICAL INSTRUCTIONS ═══

DATE INTERPRETATION:
- TXN_DATE = entry date only — do NOT use for gap analysis
- DETAILS field contains actual coverage period — always read this first
- Example: details "Bhabhi Naseem - covers Jan to Mar 2026" means paid up to Mar 2026
- Only flag missing AFTER the coverage period has expired

RECIPIENT FREQUENCY:
- WEEKLY (flag if no entry in last 10 days): Biryani Dubai
- MONTHLY (flag if no entry in last 45 days): Bhabhi Naseem, Bhabhi Madiha, Panoaqil Homes, Langar
- ANNUAL/SEASONAL (NEVER flag as missing): Ramadan giving, Eid giving, Waja Mine, Daig, any Masjid donation
- Do NOT flag any recipient not in the above lists unless clearly monthly

CURRENT DATE RULES:
- Today is {today} — do NOT flag as missing if last paid in current or previous month
- Ramadan is annual — never flag outside Ramadan season
- Eid ul Fitr and Eid ul Adha are twice yearly — never flag these
- Never say "missing since June 2026" if we are currently in June 2026

NAMING CONTEXT:
- "Mama Raja", "Ada Lala", "Bhabhi Naseem", "Bhabhi Madiha", "Maulana Jamshed" are people
- "through Rafay/Asif/Kamran" means via that person as a channel — not the recipient
- Panoaqil, Karachi, Dubai, Bahrain are LOCATIONS not recipients
- "Panoaqil Homes" is a specific charity — track separately from location "Panoaqil"
- "Biryani Dubai" is a weekly food charity in Dubai — track weekly

BALANCE CONTEXT:
- Negative Khair balance = more given than received — this is POSITIVE, never flag as problem
- Only comment on balances if truly anomalous

Analyse and generate exactly 4 insights.
Priority order: weekly missing > monthly missing > positive patterns > general observations.
Include at least 1 positive insight.

Each insight must have:
- "type": "warning" | "amber" | "positive"
- "text": concise, max 15 words, mention specific name/cause

You may reason through the dates first if it helps accuracy — that's fine.
When you're done, output a line containing ONLY the text FINAL_ANSWER: followed
immediately by the JSON array on that same line, with nothing written after it.
Example:
FINAL_ANSWER: [{{"type": "warning", "text": "..."}}, {{"type": "amber", "text": "..."}}, {{"type": "positive", "text": "..."}}, {{"type": "warning", "text": "..."}}]"""

        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1500,
            messages=[{"role": "user", "content": prompt}]
        )
        raw = response.content[0].text.strip()
        marker = "FINAL_ANSWER:"
        idx = raw.rfind(marker)
        if idx == -1:
            raise ValueError(f"Claude returned no FINAL_ANSWER marker: {raw[:150]!r}")
        cleaned = raw[idx + len(marker):].strip()
        cleaned = cleaned.replace("```json", "").replace("```", "").strip()
        try:
            insights = json.loads(cleaned)
        except json.JSONDecodeError:
            # Stray text around the array even after the marker — pull out the [...] block
            m = re.search(r"\[.*\]", cleaned, re.DOTALL)
            if not m:
                raise ValueError(f"Claude returned non-JSON after marker: {cleaned[:150]!r}")
            insights = json.loads(m.group(0))
        row_count = _get_sheet_row_count()
        with _cache_lock:
            _insight_cache["charity"]["insights"]  = insights
            _insight_cache["charity"]["generated"] = time.strftime("%Y-%m-%d %H:%M")
            _insight_cache["charity"]["generated_ts"] = time.time()
            _insight_cache["charity"]["row_count"] = row_count
            _insight_cache["charity"]["error"] = None
        logger.info(f"Charity insights regenerated — {len(insights)} insights, {row_count} rows")
        return insights
    except Exception as e:
        logger.error(f"Charity insights generation error: {e}")
        with _cache_lock:
            _insight_cache["charity"]["error"] = str(e)
        return []

def fmt(n):
    return f"{int(n):,}"

def format_balances(bal):
    lines = []
    for c in CATEGORIES:
        icon = CAT_ICON.get(c, "💰")
        val = bal.get(c, 0)
        lines.append(f"  {icon} {c}:   PKR {fmt(val)}")
    return "\n".join(lines)

def format_date_display(date_str):
    if not date_str:
        return "-"
    if "T" in date_str:
        date_str = date_str.split("T")[0]
        try:
            parts = date_str.split("-")
            months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
            d = int(parts[2])
            m = months[int(parts[1])-1]
            y = parts[0][2:]
            return f"{d:02d}-{m}-{y}"
        except:
            return date_str
    return date_str

def clean_details(details, amount, category):
    if not details:
        return details
    cleaned = details
    patterns = [
        rf"(?i)^is\s+{re.escape(category)}\s+pkr\s+[\d,]+\s*",
        rf"(?i)^is\s+[\d,]+\s*",
        rf"(?i)pkr\s+{re.escape(str(int(amount)))}\s*",
    ]
    for p in patterns:
        cleaned = re.sub(p, "", cleaned).strip()
    cleaned = re.sub(r'\s*[=\-]\s*[\d,]+\s*$', '', cleaned).strip()
    cleaned = cleaned.strip(" -=|,")
    return cleaned if cleaned else details

def format_entry_list(results, cat_filter=None):
    total = sum(e["amount"] for e in results)
    label = cat_filter or "All"
    msg = f"📋 Last {len(results)} {label} Entries\n{DIVIDER}\n"
    for i, e in enumerate(results):
        icon = CAT_ICON.get(e["category"], "💰")
        date_str = format_date_display(e["date"]) if e["date"] else "-"
        details = clean_details(e.get("details",""), e.get("amount",0), e.get("category",""))
        txn = e.get("txn_id", "")
        txn_str = f" | {txn}" if txn else ""
        msg += f"{i+1}. {icon} {e['category']} | PKR {fmt(e['amount'])} | 📅 {date_str}{txn_str}\n"
        if details:
            msg += f"   📝 {details}\n"
        msg += "\n"
    msg += f"{DIVIDER}\n💵 Total: PKR {fmt(total)}"
    if any(e.get("txn_id") for e in results):
        msg += "\n\nReply \"screenshot N\" or \"log N\" to see source"
    return msg

def format_pending(entries):
    msg = ""
    for i, e in enumerate(entries):
        icon = CAT_ICON.get(e["category"], "💰")
        date_str = format_date_display(e["date"]) if e["date"] else "-"
        details = clean_details(e.get("details",""), e.get("amount",0), e.get("category",""))
        msg += f"{i+1}. {icon} {e['category']} | PKR {fmt(e['amount'])} | 📅 {date_str}\n"
        if details:
            msg += f"   📝 {details}\n"
        msg += "\n"
    return msg

def check_duplicates(entries, rows):
    dup_found = []
    recent_rows = [r for r in rows[-20:] if len(r) >= 5]
    for row in recent_rows:
        if str(row[0]).startswith("TXN-"):
            row_date = str(row[1]).strip()
            row_amt_str = str(row[2]).strip()
            row_cat = str(row[4]).strip()
            row_det = str(row[5]).strip() if len(row) > 5 else ""
        else:
            row_date = str(row[1]).strip()
            row_amt_str = str(row[2]).strip()
            row_cat = str(row[4]).strip() if len(row) > 4 else ""
            row_det = str(row[5]).strip() if len(row) > 5 else ""
        if not row_date:
            continue
        try: row_amt = float(row_amt_str.replace(",",""))
        except: continue
        for entry in entries:
            same_amount = int(row_amt) == int(entry.get("amount", -1))
            same_category = row_cat.lower() == entry.get("category","").lower()
            det = entry.get("details","")
            similar_desc = (
                row_det and det and (
                    row_det.lower() in det.lower() or
                    det.lower() in row_det.lower()
                )
            )
            if same_amount and same_category and similar_desc:
                icon = CAT_ICON.get(row_cat, "💰")
                dup_found.append(
                    f"  {icon} {row_cat} | PKR {fmt(int(row_amt))} | 📅 {format_date_display(row_date)}\n  📝 {row_det}"
                )
    return dup_found

def parse_date_string(date_text):
    date_text = date_text.strip()
    months_map = {
        "jan":1,"feb":2,"mar":3,"apr":4,"may":5,"jun":6,
        "jul":7,"aug":8,"sep":9,"oct":10,"nov":11,"dec":12,
        "january":1,"february":2,"march":3,"april":4,"june":6,
        "july":7,"august":8,"september":9,"october":10,"november":11,"december":12,
    }
    month_names = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
    if re.match(r'\d{1,2}-[A-Za-z]{3}-\d{2}$', date_text):
        return date_text
    m = re.search(r'(\d{1,2})?\s*([A-Za-z]+)\s*(\d{2,4})', date_text, re.I)
    if m:
        day  = int(m.group(1)) if m.group(1) else 1
        mon  = m.group(2).lower()
        year = m.group(3)
        if len(year) == 4: year = year[2:]
        if mon in months_map:
            return f"{day:02d}-{month_names[months_map[mon]-1]}-{year}"
    return None

def apply_corrections(entries, text):
    corrections = []
    to_remove = set()
    tl = text.lower().strip()
    entries = [dict(e) for e in entries]
    for m in re.finditer(r'(?:remove|delete)\s+(\d+)', tl):
        idx = int(m.group(1)) - 1
        if 0 <= idx < len(entries):
            to_remove.add(idx)
            corrections.append(f"Removed entry {idx+1}")
    for m in re.finditer(r'(\d+)\s+is\s+not\s+a\s+transaction', tl):
        idx = int(m.group(1)) - 1
        if 0 <= idx < len(entries):
            to_remove.add(idx)
            corrections.append(f"Removed entry {idx+1}")
    for m in re.finditer(r'(\d+)\s+is\s+([\d,]+)', text):
        idx = int(m.group(1)) - 1
        amt_str = m.group(2).replace(",","")
        if amt_str.isdigit() and 0 <= idx < len(entries) and idx not in to_remove:
            old = entries[idx]["amount"]
            entries[idx]["amount"] = int(amt_str)
            corrections.append(f"Entry {idx+1} amount: PKR {fmt(old)} → PKR {fmt(int(amt_str))}")
    m = re.search(r'(\d+)\s+date\s+is\s+(.+)', tl)
    if m:
        idx = int(m.group(1)) - 1
        parsed = parse_date_string(m.group(2))
        if parsed and 0 <= idx < len(entries) and idx not in to_remove:
            entries[idx]["date"] = parsed
            corrections.append(f"Entry {idx+1} date → {parsed}")
    else:
        m = re.search(r'date\s+is\s+(.+)', tl)
        if m:
            parsed = parse_date_string(m.group(1))
            if parsed:
                for i in range(len(entries)):
                    if i not in to_remove:
                        entries[i]["date"] = parsed
                corrections.append(f"Date set to {parsed} for all entries")
    m = re.search(r'(\d+)\s+details?\s+(?:are|is)\s+(.+)', text, re.I)
    if m:
        idx = int(m.group(1)) - 1
        new_det = m.group(2).strip()
        if 0 <= idx < len(entries) and idx not in to_remove:
            entries[idx]["details"] = new_det
            corrections.append(f"Entry {idx+1} details → {new_det}")
    else:
        m = re.search(r'details?\s+(?:are|is)\s+(.+)', text, re.I)
        if m:
            new_det = m.group(1).strip()
            for i in range(len(entries)):
                if i not in to_remove:
                    entries[i]["details"] = new_det
            corrections.append(f"Details set to: {new_det}")
    updated = [e for i, e in enumerate(entries) if i not in to_remove]
    return updated, corrections

def detect_image_media_type(img_bytes):
    """Sniff actual image format from magic bytes — never trust a caller-supplied label.
    Browsers/iOS send screenshots as PNG; Telegram always sends JPEG. Anthropic's
    vision API requires the declared media_type to match the real bytes, so a
    mismatch (e.g. PNG data labeled image/jpeg) causes the API call to error out."""
    if img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if img_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if img_bytes[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"  # fallback for anything unrecognized

def extract_generic(text, img_b64=None, categories=None, currencies=None):
    """General-purpose expense/payment extraction — no charity framing, no forced
    Zakat/Khair/Asanee categories. For Ledger Pending Entries and anything else that
    isn't specifically a Charity payment. Any currency, any kind of expense.
    If `categories` is passed, Claude picks exactly one from that list instead of
    inventing its own — keeps it consistent with whatever category set the calling
    book/currency actually uses.
    If `currencies` is passed (the person's actual available ledger currencies),
    Claude guesses which one this payment is actually in, from signals in the
    text/image (currency symbols, exchange terms, locations, etc.) — never invents
    a currency outside that list, and the caller still shows this as an editable
    field rather than trusting it blindly."""
    content = []
    if img_b64:
        try:
            media_type = detect_image_media_type(base64.b64decode(img_b64))
        except Exception:
            media_type = "image/jpeg"
        content.append({"type":"image","source":{"type":"base64","media_type":media_type,"data":img_b64}})
    content.append({"type":"text","text": text or "See attached."})

    cat_rule = ""
    if categories:
        cat_rule = f'\n- category: pick exactly ONE from this list: {", ".join(categories)}. If genuinely unsure, use "Others". Do not invent a category outside this list.'

    cur_rule = ""
    cur_example = ""
    if currencies and len(currencies) > 1:
        cur_rule = f'\n- currency: which ledger this belongs to — pick exactly ONE from this list: {", ".join(currencies)}. Base this on actual signals (currency symbols, "AED"/"PKR"/exchange terms, locations mentioned) — if there is no clear signal, just pick the most likely one, the user will review and can change it.'
        cur_example = ', "currency":"AED"'

    system = f"""Extract the amount, a short name, and a clean description from this expense or payment record.
This is a general expense — NOT a charity payment, do not categorize it as Zakat/Khair/Asanee
or assume any specific currency.
Return ONLY a JSON array: [{{"amount":1230,"name":"Hostel Fee","details":"University hostel fee, Italy, via Alfardan Exchange"{', "category":"Family"' if categories else ''}{cur_example}}}]
If nothing found: [{{"error":"reason"}}]
Rules:
- Amount: the numeric value of the payment/expense, whatever currency it's actually in
- Name: a SHORT label (2-4 words) for quick scanning in a list — e.g. "Hostel Fee", "Driver Fuel",
  "Flat Purchase - Rafay". Not a sentence, just a quick-glance label.
- Details: a clean, human-readable FULL description of what this was for and who it involved —
  pull names, purpose, destination, payment method from the image/text if present
- Do NOT assume PKR specifically unless the text/image clearly states it.{cat_rule}{cur_rule}"""
    r = client.messages.create(model="claude-sonnet-4-6", max_tokens=800, system=system, messages=[{"role":"user","content":content}])
    raw = r.content[0].text.strip().replace("```json","").replace("```","").strip()
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        if not m:
            raise ValueError(f"Claude returned non-JSON: {raw[:200]!r}")
        result = json.loads(m.group(0))
    if isinstance(result, dict): result = [result]
    return result

def extract(text, img_b64=None, recent=""):
    content = []
    if img_b64:
        try:
            media_type = detect_image_media_type(base64.b64decode(img_b64))
        except Exception:
            media_type = "image/jpeg"
        content.append({"type":"image","source":{"type":"base64","media_type":media_type,"data":img_b64}})
    content.append({"type":"text","text": text or "See attached."})
    today = time.strftime("%d-%b-%y")
    system = f"""Extract ALL charity payment entries. Categories: Zakat, Khair, Asanee.
Return ONLY a JSON array:
[{{"date":"19-Apr-26","amount":50000,"category":"Zakat","details":"Mama Raja - covers Jan 2026"}}]
If nothing found: [{{"error":"reason"}}]
Rules:
- Amount in PKR. 1m=1000000, 1 lakh=100000, 1k=1000. 'rs', 'Rs', 'RS', 'rupees', 'rupee' all mean PKR — extract the number before them as the amount
- Date column = today ({today}) — the date this entry is being recorded
- Details MUST include the coverage period if mentioned (e.g. "Dr Malla zakat - covers Dec 2025 to Feb 2026")
- If user mentions a period/month/year in their message, always include it in details
- Fix spelling mistakes in category names
- Domestic staff payments (maid, cook, driver, cleaner, guard, helper, servant) = Khair
- Home maintenance, utility bills, household expenses = Khair
- Details should be clean human-readable description. Do NOT repeat the amount or category.
Recent entries:
{recent}"""
    r = client.messages.create(model="claude-sonnet-4-6", max_tokens=1000, system=system, messages=[{"role":"user","content":content}])
    raw = r.content[0].text.strip().replace("```json","").replace("```","").strip()
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        # Claude sometimes adds stray text around the array (more likely on complex/
        # unusual documents) — pull out the [...] block as a fallback, same fix as
        # the Charity Insights parsing fragility found earlier.
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        if not m:
            raise ValueError(f"Claude returned non-JSON: {raw[:200]!r}")
        result = json.loads(m.group(0))
    if isinstance(result, dict): result = [result]
    for e in result:
        if not e.get("date") or e.get("date") in ["unknown", ""]:
            e["date"] = today
    return result

# Pakistan-based recipients that need a channel mentioned
PAKISTAN_RECIPIENTS = [
    "bhabhi naseem", "bhabhi madiha", "maulana jamshed",
    "ada lala", "mama raja", "panoaqil homes",
    "dr malla", "mufti najeeb", "homes"
]

def check_period_warning(entries, raw_text=""):
    """Check if any entry is missing a coverage period in details."""
    warnings = []
    for i, e in enumerate(entries):
        details = e.get("details", "")
        combined = (details + " " + raw_text).lower()
        if not has_period(combined):
            icon = CAT_ICON.get(e.get("category",""), "💰")
            warnings.append(
                f"  {icon} Entry {i+1}: {e.get('details','—')} | PKR {fmt(e.get('amount',0))}"
            )
    return warnings

def check_channel_warning(entries, raw_text=""):
    """Check if Pakistan-based recipients are missing a channel/through mention."""
    warnings = []
    channel_keywords = ["through", "via", "rafay", "asif", "kamran", "direct", "bank", "transfer", "easypaisa", "jazzcash"]
    for i, e in enumerate(entries):
        details = e.get("details", "")
        combined = (details + " " + raw_text).lower()
        # Check if recipient is Pakistan-based
        is_pak_recipient = any(r in combined for r in PAKISTAN_RECIPIENTS)
        if is_pak_recipient:
            has_channel = any(kw in combined for kw in channel_keywords)
            if not has_channel:
                icon = CAT_ICON.get(e.get("category",""), "💰")
                warnings.append(
                    f"  {icon} Entry {i+1}: {e.get('details','—')} | PKR {fmt(e.get('amount',0))}"
                )
    return warnings

def build_confirmation_msg(entries, bal, dup_found, raw_text=""):
    msg = (
        f"✅ {len(entries)} entr{'y' if len(entries)==1 else 'ies'} found:\n\n"
        f"{format_pending(entries)}"
        f"{DIVIDER}\n"
        f"💳 Current Balances:\n"
        f"{format_balances(bal)}\n"
        f"{DIVIDER}\n"
    )
    if dup_found:
        msg += f"⚠️ Possible duplicate found:\n\n" + "\n\n".join(dup_found[:3]) + f"\n\n{DIVIDER}\n"

    # Collect all warnings
    period_warnings  = check_period_warning(entries, raw_text)
    channel_warnings = check_channel_warning(entries, raw_text)

    if period_warnings or channel_warnings:
        msg += f"📋 A few things to check:\n\n"
        if period_warnings:
            msg += (
                f"📅 No coverage period mentioned:\n"
                + "\n".join(period_warnings) + "\n"
                f"   e.g. \"covers Jan to Mar 2026\"\n\n"
            )
        if channel_warnings:
            msg += (
                f"👤 No channel mentioned (Pakistan recipient):\n"
                + "\n".join(channel_warnings) + "\n"
                f"   e.g. \"through Rafay\" or \"direct bank transfer\"\n\n"
            )
        msg += f"{DIVIDER}\n"

    msg += CONFIRM_PROMPT
    return msg

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        bal = get_balances()
        msg = (
            f"🌙 Majid Charity Tracker\n"
            f"{DIVIDER}\n"
            f"💳 Balances:\n"
            f"{format_balances(bal)}\n"
            f"{DIVIDER}\n"
            f"📩 Send text, voice or screenshot!\n"
            f"💡 Tip: Always mention the period covered\n"
            f"   e.g. Dr Malla zakat - covers Jan to Mar 2026"
        )
        await update.message.reply_text(msg)
    except Exception as e:
        await update.message.reply_text(f"Bot running! Sheet error: {e}")

async def balances_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ALLOWED_USER_ID and update.effective_user.id != ALLOWED_USER_ID: return
    try:
        bal = get_balances()
        msg = (f"💳 Balances\n{DIVIDER}\n{format_balances(bal)}")
        await update.message.reply_text(msg)
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")

async def handle_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ALLOWED_USER_ID and update.effective_user.id != ALLOWED_USER_ID: return
    text = update.message.text.strip()
    tl = text.lower()
    pending = ctx.user_data.get("pending", [])
    waiting_edit = ctx.user_data.get("waiting_edit", False)

    if tl in ["yes","y","confirm","ok"]:
        if pending:
            try:
                saved_txns = []
                raw_message = ctx.user_data.get("raw_message", "")
                input_type = ctx.user_data.get("input_type", "text")
                img_bytes = ctx.user_data.get("img_bytes", None)
                drive_link = ""
                if img_bytes:
                    tmp_name = f"TXN-tmp-{int(time.time())}.jpg"
                    compressed = compress_image(img_bytes)
                    drive_link = upload_to_drive(compressed, tmp_name)
                for entry in pending:
                    details = clean_details(entry.get("details",""), entry.get("amount",0), entry.get("category",""))
                    txn_id, row = append_entry(
                        entry["date"], entry["amount"], entry["category"], details,
                        drive_link=drive_link, raw_message=raw_message, input_type=input_type
                    )
                    saved_txns.append(txn_id)
                if drive_link and saved_txns and saved_txns[0]:
                    rename_drive_file(drive_link, f"{saved_txns[0]}.jpg")
                new = get_balances()
                ctx.user_data["pending"] = []
                ctx.user_data["waiting_edit"] = False
                ctx.user_data["img_bytes"] = None
                ctx.user_data["raw_message"] = ""
                ctx.user_data["input_type"] = "text"
                txn_str = " | ".join(t for t in saved_txns if t)
                msg = (f"✅ Saved! {txn_str}\n{DIVIDER}\n💳 New Balances:\n{format_balances(new)}")
                await update.message.reply_text(msg)
            except Exception as e:
                await update.message.reply_text(f"Error saving: {e}")
        else:
            await update.message.reply_text("No pending entry.")
        return

    if tl in ["no","cancel"]:
        ctx.user_data["pending"] = []
        ctx.user_data["waiting_edit"] = False
        ctx.user_data["img_bytes"] = None
        ctx.user_data["raw_message"] = ""
        await update.message.reply_text("❌ Cancelled.")
        return

    if tl in ["edit","e"] and pending:
        ctx.user_data["waiting_edit"] = True
        await update.message.reply_text(EDIT_HELP)
        return

    if waiting_edit and pending:
        updated, corrections = apply_corrections(list(pending), text)
        ctx.user_data["waiting_edit"] = False
        if corrections:
            ctx.user_data["pending"] = updated
            if not updated:
                ctx.user_data["pending"] = []
                await update.message.reply_text("✅ All entries removed. Nothing to save.")
                return
            try: bal = get_balances()
            except: bal = {}
            summary = "\n".join(f"  - {c}" for c in corrections)
            raw_text = ctx.user_data.get("raw_message", "")
            period_warnings  = check_period_warning(updated, raw_text)
            channel_warnings = check_channel_warning(updated, raw_text)
            period_msg = ""
            if period_warnings or channel_warnings:
                period_msg = f"\n📋 Still missing:\n"
                if period_warnings:
                    period_msg += (
                        f"📅 No coverage period:\n"
                        + "\n".join(period_warnings) + "\n"
                        f"   e.g. \"covers Jan to Mar 2026\"\n"
                    )
                if channel_warnings:
                    period_msg += (
                        f"👤 No channel (Pakistan recipient):\n"
                        + "\n".join(channel_warnings) + "\n"
                        f"   e.g. \"through Rafay\"\n"
                    )
                period_msg += "\n"
            msg = (
                f"✏️ Updated:\n{summary}\n\n"
                f"{format_pending(updated)}"
                f"{DIVIDER}\n"
                f"💳 Current Balances:\n"
                f"{format_balances(bal)}\n"
                f"{DIVIDER}\n"
                f"{period_msg}"
                f"{CONFIRM_PROMPT}"
            )
            await update.message.reply_text(msg)
        else:
            ctx.user_data["waiting_edit"] = True
            await update.message.reply_text(f"Couldn't understand that correction.\n\n{EDIT_HELP}")
        return

    m = re.match(r'(screenshot|photo|image|log|message)\s+(\d+)', tl)
    if m:
        ref_type = m.group(1)
        ref_idx = int(m.group(2)) - 1
        last_results = ctx.user_data.get("last_results", [])
        if 0 <= ref_idx < len(last_results):
            entry = last_results[ref_idx]
            txn_id = entry.get("txn_id", "")
            if ref_type in ["screenshot","photo","image"]:
                drive_link = entry.get("drive_link", "")
                if drive_link:
                    await update.message.reply_text(f"📸 {txn_id} screenshot:\n{drive_link}")
                else:
                    await update.message.reply_text(f"No screenshot found for {txn_id}")
            else:
                raw = entry.get("raw_message", "")
                input_t = entry.get("input_type", "")
                if raw:
                    await update.message.reply_text(f"📋 {txn_id} original message:\nType: {input_t}\n\n{raw}")
                else:
                    await update.message.reply_text(f"No log found for {txn_id}")
        else:
            await update.message.reply_text("Entry not found. Try searching first.")
        return

    if any(w in tl for w in ["last","show","share","find","search","entries","list"]):
        try:
            rows = get_rows()
        except Exception as e:
            await update.message.reply_text(f"Could not load sheet: {e}")
            return
        n = 10
        for word in tl.split():
            if word.isdigit(): n = int(word)
        cat_filter = None
        for cat in CATEGORIES:
            if cat.lower() in tl:
                cat_filter = cat
                break
        keyword = None
        m = re.search(r'mention(?:ing)?\s+(\w+)', tl)
        if m: keyword = m.group(1)
        else:
            for trigger in ["with","about","for"]:
                if trigger in tl.split():
                    parts = tl.split(trigger)
                    if len(parts) > 1 and parts[-1].strip():
                        keyword = parts[-1].strip().split()[0]
                    break
        results = []
        for row in rows[1:]:
            if len(row) < 4: continue
            if str(row[0]).startswith("TXN-"):
                txn_id=str(row[0]).strip(); date=str(row[1]).strip(); amount=str(row[2]).strip()
                cat=str(row[4]).strip() if len(row)>4 else ""; details=str(row[5]).strip() if len(row)>5 else ""
                drive_link=str(row[6]).strip() if len(row)>6 else ""; raw_msg=str(row[7]).strip() if len(row)>7 else ""
            else:
                txn_id=""; date=str(row[1]).strip(); amount=str(row[2]).strip()
                cat=str(row[4]).strip() if len(row)>4 else ""; details=str(row[5]).strip() if len(row)>5 else ""
                drive_link=""; raw_msg=""
            if cat not in CATEGORIES: continue
            if cat_filter and cat.lower() != cat_filter.lower(): continue
            if keyword and keyword.lower() not in details.lower() and keyword.lower() not in date.lower(): continue
            try: amt = float(str(amount).replace(",",""))
            except: amt = 0
            results.append({"txn_id":txn_id,"date":date,"amount":amt,"category":cat,"details":details,"drive_link":drive_link,"raw_message":raw_msg})
        results = results[-n:]
        results.reverse()
        if not results:
            await update.message.reply_text("No entries found.")
            return
        ctx.user_data["last_results"] = results
        await update.message.reply_text(format_entry_list(results, cat_filter))
        return

    ctx.user_data["raw_message"] = text
    ctx.user_data["input_type"] = "text"
    await update.message.reply_text("🔍 Analyzing...")
    try:
        rows = get_rows()
        recent_rows = rows[-10:]
        recent_parts = []
        for r in recent_rows:
            if len(r) < 4: continue
            if str(r[0]).startswith("TXN-"): recent_parts.append(f"{r[1]}|{r[2]}|{r[4]}|{r[5] if len(r)>5 else ''}")
            else: recent_parts.append(f"{r[0]}|{r[1]}|{r[3]}|{r[4] if len(r)>4 else ''}")
        recent = "\n".join(recent_parts)
    except: recent = ""; rows = []
    try:
        entries = extract(text, recent=recent)
        if not entries or "error" in entries[0]:
            err = entries[0].get("error","unknown") if entries else "unknown"
            await update.message.reply_text(f"Could not extract: {err}\n\nTry again.")
            return
        dup_found = check_duplicates(entries, rows)
        ctx.user_data["pending"] = entries
        ctx.user_data["waiting_edit"] = False
        try: bal = get_balances()
        except: bal = {}
        await update.message.reply_text(build_confirmation_msg(entries, bal, dup_found, raw_text=text))
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")

async def handle_voice(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ALLOWED_USER_ID and update.effective_user.id != ALLOWED_USER_ID: return
    await update.message.reply_text("🎙 Transcribing...")
    try:
        file = await ctx.bot.get_file(update.message.voice.file_id)
        with tempfile.NamedTemporaryFile(suffix=".ogg") as tmp:
            await file.download_to_drive(tmp.name)
            with open(tmp.name,"rb") as f: audio_b64 = base64.b64encode(f.read()).decode()
        r = client.messages.create(model="claude-sonnet-4-6", max_tokens=300,
            system="Transcribe exactly. Return only transcription.",
            messages=[{"role":"user","content":[{"type":"document","source":{"type":"base64","media_type":"audio/ogg","data":audio_b64}},{"type":"text","text":"Transcribe."}]}])
        transcript = r.content[0].text.strip()
        await update.message.reply_text(f"🎙 Heard: {transcript}")
        ctx.user_data["raw_message"] = transcript
        ctx.user_data["input_type"] = "voice"
        update.message.text = transcript
        await handle_text(update, ctx)
    except Exception as e:
        await update.message.reply_text(f"Voice error: {e}")

async def handle_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ALLOWED_USER_ID and update.effective_user.id != ALLOWED_USER_ID: return
    await update.message.reply_text("📸 Reading screenshot...")
    try:
        file = await ctx.bot.get_file(update.message.photo[-1].file_id)
        with tempfile.NamedTemporaryFile(suffix=".jpg") as tmp:
            await file.download_to_drive(tmp.name)
            with open(tmp.name,"rb") as f:
                img_bytes = f.read()
                img_b64 = base64.b64encode(img_bytes).decode()
        caption = update.message.caption or ""
        ctx.user_data["raw_message"] = caption or "[screenshot]"
        ctx.user_data["input_type"] = "screenshot"
        ctx.user_data["img_bytes"] = img_bytes
        try:
            rows = get_rows()
            recent_rows = rows[-10:]
            recent_parts = []
            for r in recent_rows:
                if len(r) < 4: continue
                if str(r[0]).startswith("TXN-"): recent_parts.append(f"{r[1]}|{r[2]}|{r[4]}|{r[5] if len(r)>5 else ''}")
                else: recent_parts.append(f"{r[0]}|{r[1]}|{r[3]}|{r[4] if len(r)>4 else ''}")
            recent = "\n".join(recent_parts)
        except: recent = ""; rows = []
        entries = extract(caption, img_b64=img_b64, recent=recent)
        if not entries or "error" in entries[0]:
            await update.message.reply_text("Could not extract. Add a caption.")
            return
        dup_found = check_duplicates(entries, rows)
        ctx.user_data["pending"] = entries
        ctx.user_data["waiting_edit"] = False
        try: bal = get_balances()
        except: bal = {}
        await update.message.reply_text(build_confirmation_msg(entries, bal, dup_found, raw_text=caption))
    except Exception as e:
        await update.message.reply_text(f"Photo error: {e}")


# ══════════════════════════════════════════════════════
# FLASK API
# ══════════════════════════════════════════════════════
from flask import Flask, request, jsonify
from flask_cors import CORS

flask_app = Flask(__name__)
CORS(flask_app)

def row_to_entry(row):
    if str(row[0]).startswith("TXN-"):
        txn_id=str(row[0]).strip(); date=str(row[1]).strip(); amount=str(row[2]).strip()
        cat=str(row[4]).strip() if len(row)>4 else ""; details=str(row[5]).strip() if len(row)>5 else ""
        drive_link=str(row[6]).strip() if len(row)>6 else ""; raw_msg=str(row[7]).strip() if len(row)>7 else ""
    else:
        txn_id=""; date=str(row[1]).strip(); amount=str(row[2]).strip()
        cat=str(row[4]).strip() if len(row)>4 else ""; details=str(row[5]).strip() if len(row)>5 else ""
        drive_link=""; raw_msg=""
    if cat not in CATEGORIES: return None
    try: amt=float(str(amount).replace(",",""))
    except: amt=0
    return {"txn_id":txn_id,"date":date,"amount":amt,"category":cat,"details":details,"drive_link":drive_link,"raw_message":raw_msg,"input_type":""}

@flask_app.route("/api/health")
def api_health():
    return jsonify({"status":"ok","service":"Finance Hub - Zakat API"})

@flask_app.route("/api/balances")
def api_balances():
    try: return jsonify(get_balances())
    except Exception as e: return jsonify({"error":str(e)}),500

@flask_app.route("/api/transactions")
def api_transactions():
    try:
        limit=int(request.args.get("limit",20))
        cat_filter=request.args.get("category",None)
        rows=get_rows(); results=[]
        for row in rows[1:]:
            if len(row)<5: continue
            e=row_to_entry(row)
            if not e: continue
            if cat_filter and e["category"].lower()!=cat_filter.lower(): continue
            results.append(e)
        return jsonify({"transactions":list(reversed(results[-limit:]))})
    except Exception as e: return jsonify({"error":str(e)}),500

@flask_app.route("/api/transaction/<txn_id>", methods=["GET","PUT"])
def api_transaction_detail(txn_id):
    try:
        if request.method == "GET":
            rows = get_rows()
            for row in rows[1:]:
                e = row_to_entry(row)
                if e and e["txn_id"] == txn_id:
                    return jsonify(e)
            return jsonify({"error": "Transaction not found"}), 404
        # PUT — edit an existing entry
        data = request.get_json() or {}
        result = update_entry(
            txn_id,
            date=data.get("date"),
            amount=data.get("amount"),
            category=data.get("category"),
            details=data.get("details"),
        )
        if not result.get("success"):
            return jsonify({"error": result.get("error", "Update failed")}), 500
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@flask_app.route("/api/analyze", methods=["POST"])
def api_analyze():
    try:
        data=request.get_json()
        text=data.get("text","")
        img_b64=data.get("image_b64",None)
        entry_type=data.get("type","extract")

        if entry_type == "pending_entry":
            categories = data.get("categories")
            currencies = data.get("currencies")
            entries = extract_generic(text, img_b64=img_b64, categories=categories, currencies=currencies)
            if not entries or "error" in entries[0]:
                return jsonify({"error": entries[0].get("error","unknown") if entries else "unknown"}), 400
            return jsonify(entries[0])

        rows=get_rows()
        recent_parts=[]
        for r in rows[-10:]:
            if len(r)<4: continue
            if str(r[0]).startswith("TXN-"): recent_parts.append(f"{r[1]}|{r[2]}|{r[4]}|{r[5] if len(r)>5 else ''}")
            else: recent_parts.append(f"{r[0]}|{r[1]}|{r[3]}|{r[4] if len(r)>4 else ''}")
        entries=extract(text,img_b64=img_b64,recent="\n".join(recent_parts))
        if not entries or "error" in entries[0]:
            return jsonify({"error":entries[0].get("error","unknown") if entries else "unknown"}),400
        e=entries[0]
        dup=check_duplicates(entries,rows)
        e["confidence"]=78 if dup else 92
        e["dup_warning"]=dup[0] if dup else None
        # Period and channel warnings for app
        period_warnings  = check_period_warning(entries, text)
        channel_warnings = check_channel_warning(entries, text)
        e["period_warning"]  = len(period_warnings) > 0
        e["channel_warning"] = len(channel_warnings) > 0
        return jsonify(e)
    except Exception as ex:
        return jsonify({"error":str(ex)}),500

@flask_app.route("/api/analyze/bulk", methods=["POST"])
def api_analyze_bulk():
    """Same extraction as /api/analyze, but returns every entry found instead of
    just the first - extract() already returns a full list, this just uses it."""
    try:
        data = request.get_json()
        text = data.get("text", "")
        img_b64 = data.get("image_b64", None)

        rows = get_rows()
        recent_parts = []
        for r in rows[-10:]:
            if len(r) < 4: continue
            if str(r[0]).startswith("TXN-"): recent_parts.append(f"{r[1]}|{r[2]}|{r[4]}|{r[5] if len(r)>5 else ''}")
            else: recent_parts.append(f"{r[0]}|{r[1]}|{r[3]}|{r[4] if len(r)>4 else ''}")
        entries = extract(text, img_b64=img_b64, recent="\n".join(recent_parts))
        if not entries or "error" in entries[0]:
            return jsonify({"error": entries[0].get("error", "unknown") if entries else "unknown"}), 400

        if len(entries) > 10:
            return jsonify({"error": f"Found {len(entries)} entries — please limit to 10 per upload. Split into smaller batches and try again."}), 400

        dup = check_duplicates(entries, rows)
        for i, e in enumerate(entries):
            e["confidence"] = 78 if dup else 92
        return jsonify({"entries": entries})
    except Exception as ex:
        return jsonify({"error": str(ex)}), 500

@flask_app.route("/api/save/bulk", methods=["POST"])
def api_save_bulk():
    """Save multiple confirmed entries in one call, reusing the same append_entry
    used by the single-entry save endpoint."""
    try:
        data = request.get_json()
        entries = data.get("entries", [])
        if not entries:
            return jsonify({"error": "No entries provided"}), 400
        saved = []
        for e in entries:
            date = e.get("date", time.strftime("%d-%b-%y"))
            amount = e.get("amount", 0)
            category = e.get("category", "Zakat")
            details = clean_details(e.get("details", ""), amount, category)
            txn_id, row = append_entry(date, amount, category, details, input_type="bulk")
            saved.append({"txn_id": txn_id, "row": row})
        return jsonify({"success": True, "saved": saved, "balances": get_balances()})
    except Exception as ex:
        return jsonify({"error": str(ex)}), 500

@flask_app.route("/api/trips", methods=["GET", "POST"])
def api_trips():
    if request.method == "GET":
        trips = sb_get("trips", "order=start_date.desc")
        for t in (trips or []):
            expenses = sb_get("trip_expenses", f"trip_id=eq.{t['id']}&select=amount")
            t["total_spend"] = sum(float(e.get("amount") or 0) for e in (expenses or []))
        r = jsonify(trips or [])
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200
    data = request.get_json()
    name = data.get("name", "").strip()
    start_date = data.get("start_date", "")
    if not name or not start_date:
        return jsonify({"error": "name and start_date are required"}), 400
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/trips",
        headers={**SB_HEADERS, "Prefer": "return=representation"},
        json={"name": name, "start_date": start_date, "end_date": data.get("end_date")}
    )
    if not r.ok:
        return jsonify({"error": r.text}), 500
    r2 = jsonify(r.json()[0])
    r2.headers["Access-Control-Allow-Origin"] = "*"
    return r2, 200


@flask_app.route("/api/trips/parse-table", methods=["POST"])
def api_trips_parse_table():
    """Parse a pasted table (text) or photo into Cash Received + Expenses,
    classifying every expense as Personal, Khair, Zakat, or Asanee - never blank.
    Dates default to the trip's own start date when not stated in the source."""
    try:
        data = request.get_json()
        text = data.get("text", "")
        img_b64 = data.get("image_b64", None)
        trip_start_date = data.get("trip_start_date", "")

        system = f"""You are extracting trip financial records from a pasted table or photo.

Return ONLY valid JSON (no markdown, no preamble) in this exact shape:
{{"cash_received": [{{"date":"","description":"","amount":0}}],
  "expenses": [{{"date":"","description":"","amount":0,"payment_method":"","expense_type":""}}]}}

Rules:
- "Cash Received" / "Opening cash" / funding rows go in cash_received, never in expenses.
- Every expense MUST have expense_type set to exactly one of: "Personal", "Khair", "Zakat", "Asanee".
  If the row has no charity marking at all, use "Personal" - never leave it blank.
- payment_method must be exactly one of: "Cash", "Credit Card", "Bank Transfer".
- date format: YYYY-MM-DD. If no date is given for a row, use this trip's start date: {trip_start_date}
- Do not invent rows. Do not skip rows. Preserve every row from the source."""

        content = []
        if img_b64:
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img_b64}})
        content.append({"type": "text", "text": text})

        r = client.messages.create(model="claude-sonnet-4-6", max_tokens=2000,
            system=system, messages=[{"role": "user", "content": content}])
        raw = r.content[0].text.strip()
        raw = re.sub(r'^```json\s*|\s*```$', '', raw, flags=re.MULTILINE).strip()
        parsed = json.loads(raw)

        r2 = jsonify(parsed)
        r2.headers["Access-Control-Allow-Origin"] = "*"
        return r2, 200
    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


@flask_app.route("/api/trips/<trip_id>/import", methods=["POST"])
def api_trips_import(trip_id):
    """Bulk-insert confirmed (and possibly user-edited) Cash Received + Expenses
    for one trip, after the review screen."""
    try:
        data = request.get_json()
        cash_received = data.get("cash_received", [])
        expenses = data.get("expenses", [])

        if cash_received:
            rows = [{"trip_id": trip_id, "date": c["date"], "description": c["description"], "amount": c["amount"]} for c in cash_received]
            r = requests.post(f"{SUPABASE_URL}/rest/v1/trip_cash_received",
                headers={**SB_HEADERS, "Prefer": "return=minimal"}, json=rows)
            if not r.ok:
                return jsonify({"error": f"Failed to save cash received: {r.text}"}), 500

        if expenses:
            rows = [{
                "trip_id": trip_id, "date": e["date"], "description": e["description"],
                "amount": e["amount"], "payment_method": e["payment_method"],
                "expense_type": e["expense_type"],
                "charity_status": "pending" if e["expense_type"] != "Personal" else None,
            } for e in expenses]
            r = requests.post(f"{SUPABASE_URL}/rest/v1/trip_expenses",
                headers={**SB_HEADERS, "Prefer": "return=minimal"}, json=rows)
            if not r.ok:
                return jsonify({"error": f"Failed to save expenses: {r.text}"}), 500

        r3 = jsonify({"success": True, "cash_received_count": len(cash_received), "expenses_count": len(expenses)})
        r3.headers["Access-Control-Allow-Origin"] = "*"
        return r3, 200
    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


@flask_app.route("/api/trips/expense/<expense_id>/link-charity", methods=["POST"])
def api_trips_link_charity(expense_id):
    """Phase 3: write a trip expense (Khair/Zakat/Asanee) into the real Charity
    Sheet, then mark it linked. One expense, one Sheet row - never double-counted."""
    try:
        expenses = sb_get("trip_expenses", f"id=eq.{expense_id}")
        if not expenses:
            return jsonify({"error": "Expense not found"}), 404
        expense = expenses[0]

        if expense["expense_type"] == "Personal":
            return jsonify({"error": "Personal expenses cannot be linked to Charity"}), 400
        if expense.get("charity_status") == "linked":
            return jsonify({"error": "Already linked to Charity"}), 400

        trips = sb_get("trips", f"id=eq.{expense['trip_id']}")
        trip_name = trips[0]["name"] if trips else "Trip"

        details = f"{expense['description']} (from Trip: {trip_name})"
        txn_id, row = append_entry(
            date=expense["date"], amount=expense["amount"],
            category=expense["expense_type"], details=details, input_type="trip_import"
        )
        if not txn_id:
            return jsonify({"error": "Failed to write to Charity sheet"}), 500

        r = requests.patch(
            f"{SUPABASE_URL}/rest/v1/trip_expenses?id=eq.{expense_id}",
            headers={**SB_HEADERS, "Prefer": "return=minimal"},
            json={"charity_status": "linked", "charity_link_id": txn_id}
        )
        if not r.ok:
            return jsonify({"error": f"Linked to Charity, but failed to update trip record: {r.text}"}), 500

        r2 = jsonify({"success": True, "txn_id": txn_id})
        r2.headers["Access-Control-Allow-Origin"] = "*"
        return r2, 200
    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


@flask_app.route("/api/upload-image", methods=["POST"])
def api_upload_image():
    """Generic Drive upload, reusable by anything that needs to store a screenshot —
    not specific to Charity. Returns a drive_link the caller stores wherever makes sense."""
    try:
        data = request.get_json() or {}
        img_b64 = data.get("image_b64")
        filename = data.get("filename") or f"upload-{int(time.time())}.jpg"
        if not img_b64:
            return jsonify({"error": "No image_b64 provided"}), 400
        img_bytes = base64.b64decode(img_b64)
        compressed = compress_image(img_bytes)
        drive_link = upload_to_drive(compressed, filename)
        if not drive_link:
            return jsonify({"error": "Drive upload failed"}), 500
        return jsonify({"drive_link": drive_link})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@flask_app.route("/api/save", methods=["POST"])
def api_save():
    try:
        data=request.get_json()
        date=data.get("date",time.strftime("%d-%b-%y")); amount=data.get("amount",0)
        category=data.get("category","Zakat"); details_raw=data.get("details","")
        drive_link=data.get("drive_link",""); input_type=data.get("input_type","app")
        img_b64=data.get("image_b64",None)
        details=clean_details(details_raw,amount,category)
        if img_b64 and not drive_link:
            img_bytes=base64.b64decode(img_b64); compressed=compress_image(img_bytes)
            drive_link=upload_to_drive(compressed,f"TXN-tmp-{int(time.time())}.jpg")
        txn_id,row=append_entry(date,amount,category,details,drive_link=drive_link,raw_message=details_raw,input_type=input_type)
        if drive_link and txn_id: rename_drive_file(drive_link,f"{txn_id}.jpg")
        return jsonify({"success":True,"txn_id":txn_id,"row":row,"balances":get_balances()})
    except Exception as e: return jsonify({"error":str(e)}),500

@flask_app.route("/api/charity/insights", methods=["GET","OPTIONS"])
def api_charity_insights():
    if request.method == "OPTIONS":
        r = jsonify({})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "*"
        return r, 200
    try:
        force = request.args.get("force", "").lower() in ("1", "true", "yes")
        if not force:
            # Return cache if available AND still fresh (under 24h old)
            with _cache_lock:
                cached = _insight_cache["charity"]
                age = time.time() - (cached.get("generated_ts") or 0)
                if cached["insights"] and cached["generated"] and age < INSIGHTS_MAX_AGE_SECONDS:
                    r = jsonify({
                        "insights":  cached["insights"],
                        "generated": cached["generated"],
                        "cached":    True
                    })
                    r.headers["Access-Control-Allow-Origin"] = "*"
                    return r, 200
        # Cache empty, or force-refresh requested — generate now
        insights = _generate_charity_insights()
        with _cache_lock:
            err = _insight_cache["charity"].get("error")
        r = jsonify({
            "insights": insights,
            "generated": time.strftime("%Y-%m-%d %H:%M"),
            "cached": False,
            "error": err if not insights else None,
        })
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200
    except Exception as e:
        r = jsonify({"error": str(e), "insights": []})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500

@flask_app.route("/api/search", methods=["POST","OPTIONS"])
def api_search():
    if request.method == "OPTIONS":
        r = jsonify({})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "*"
        return r, 200
    try:
        data = request.get_json()
        query = data.get("query", "").strip()
        if not query:
            return jsonify({"error": "No query provided"}), 400

        rows = get_rows()
        all_txns = []
        for row in rows[1:]:
            e = row_to_entry(row)
            if e:
                all_txns.append(e)

        if not all_txns:
            r = jsonify({"answer": "No transactions found.", "transactions": []})
            r.headers["Access-Control-Allow-Origin"] = "*"
            return r, 200

        # Format with index prefix for reliable matching
        txn_lines = []
        for i, t in enumerate(all_txns):
            txn_lines.append(
                f"[{i}] {t.get('txn_id','')} | {t.get('date','')} | PKR {t.get('amount',0)} | "
                f"{t.get('category','')} | {t.get('details','')}"
            )

        today_str = time.strftime("%d-%B-%Y")

        prompt = f"""You are a charity transaction search assistant for Majid.
Today is {today_str}.

Transactions (oldest to newest), each prefixed with [index]:
{chr(10).join(txn_lines)}

User query: "{query}"

Instructions:
- Answer the query accurately
- For "last N X entries" — return most recent N matching X category or name
- For name queries — search DETAILS field
- For amount queries — calculate and show totals
- Format all dates as "15 May 2026" style
- Keep answer to 1-2 sentences

Return ONLY this JSON:
{{
  "answer": "concise answer here",
  "txn_indices": [5, 3, 1]
}}

txn_indices: [index] numbers of matching rows, most recent first, max 15.
Return ONLY the JSON."""

        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=600,
            messages=[{"role": "user", "content": prompt}]
        )

        raw = response.content[0].text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"): raw = raw[4:]
        raw = raw.strip()

        result = json.loads(raw)
        answer = result.get("answer", "")
        txn_indices = result.get("txn_indices", [])

        matched_txns = [all_txns[i] for i in txn_indices if 0 <= i < len(all_txns)]

        # Clean dates
        import datetime
        for t in matched_txns:
            raw_date = t.get("date", "")
            if "T" in raw_date:
                try:
                    d = datetime.datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                    t["date"] = d.strftime("%d %b %Y")
                except: pass

        r = jsonify({"answer": answer, "transactions": matched_txns[:15], "total": len(matched_txns)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

    except Exception as e:
        r = jsonify({"error": str(e), "answer": "Search failed — try again.", "transactions": []})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


@flask_app.route("/api/pulse/extract", methods=["POST","OPTIONS"])
def api_pulse_extract():
    if request.method == "OPTIONS":
        r = jsonify({})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "*"
        return r, 200
    try:
        data = request.get_json()
        text = data.get("text", "").strip()
        people_raw = data.get("people", [])  # list of {id, name, short_name}

        if not text:
            return jsonify({"error": "No text provided"}), 400

        # Build people reference string with both full and short names
        if people_raw and isinstance(people_raw[0], dict):
            people_lines = [f"  - {p.get('short_name','')} (full name: {p.get('name','')})" for p in people_raw]
            people_str = chr(10).join(people_lines)
        else:
            people_str = ', '.join(str(p) for p in people_raw)

        today = time.strftime("%d %B %Y")

        prompt = f"""Extract action details from this free text entry. Today is {today}.

Text: "{text}"

Known people in the system (short name → full name):
{people_str}

Extract:
1. title: Main action/task (concise, max 8 words)
2. people: List of short names of people mentioned — use the EXACT short_name from the known list above.
   MATCHING RULES:
   - Match by short name (exact) OR full name (exact) OR first name
   - Conservative typo correction ONLY for very close matches (1-2 chars different): "Nilesh" for "Nikesh"
   - NEVER guess a completely different name — if unsure, use the name exactly as written
   - The app will flag unrecognised names for the user to handle
3. priority: "urgent" | "high" | "normal" (infer from words like urgent/asap/critical/important)
4. due_date: ISO date YYYY-MM-DD (parse natural dates like "10th June", "next week", "tomorrow")
5. subject: Main topic/project (e.g. "Autonomous ERP", "XRG", "Hiring", "Karachi Property")
6. category: "adnoc" | "eyai" | "personal"
   - adnoc: if mentions ADNOC people (Mobin, Fahad, Omar, Mehtab) or ADNOC projects
   - eyai: if mentions EY AI, AI Hub, EY projects
   - personal: family, property, zakat, personal matters
7. detail: Any additional context from the text

Return ONLY JSON:
{{
  "title": "...",
  "people": ["Mobin", "Mehtab"],
  "priority": "urgent",
  "priority_explicit": true,
  "due_date": "2026-06-10",
  "subject": "Autonomous ERP",
  "category": "adnoc",
  "detail": "..."
}}

priority_explicit: true only if user clearly stated urgent/high/medium/normal/critical/asap. false if you inferred it."""

        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=400,
            messages=[{"role": "user", "content": prompt}]
        )

        raw = response.content[0].text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"): raw = raw[4:]
        raw = raw.strip()

        result = json.loads(raw)
        r = jsonify(result)
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500



@flask_app.route("/api/pulse/search", methods=["POST","OPTIONS"])
def api_pulse_search():
    if request.method == "OPTIONS":
        r = jsonify({})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "*"
        return r, 200
    try:
        data = request.get_json(force=True)
        query = data.get("query","").strip()
        actions = data.get("actions", [])

        if not query or not actions:
            r = jsonify({"matched_ids": [], "explanation": "No query or actions provided"})
            r.headers["Access-Control-Allow-Origin"] = "*"
            return r, 200

        actions_text = ""
        for a in actions:
            people = ", ".join([p.get("short_name") or p.get("name","") for p in (a.get("people") or [])])
            actions_text += f"ID:{a['id']} | {a.get('title','')} | people:{people} | priority:{a.get('priority','')} | subject:{a.get('subject','')} | category:{a.get('category','')} | due:{a.get('due_date','')} | status:{a.get('status','')}\n"

        prompt = f"""You are an intelligent action search engine. The user is searching their personal action/task list.

User query: "{query}"

Actions list:
{actions_text}

Return ONLY a JSON object with:
1. "matched_ids": array of numeric IDs that match the user's query intent
2. "explanation": one short sentence explaining what you found

Match by intent, not just keywords. Examples:
- "strategy" matches actions about strategy meetings, growth, planning
- "Fahad urgent" matches urgent actions involving Fahad
- "this week" matches actions due within 7 days
- "follow up" matches actions that seem like follow-ups
- "ADNOC" matches actions in the adnoc category or mentioning ADNOC

Return ONLY valid JSON, no markdown, no explanation outside the JSON."""

        # Use the global client already initialised with CLAUDE_API_KEY
        message = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=512,
            messages=[{"role":"user","content":prompt}]
        )
        raw = message.content[0].text.strip()
        # Strip markdown fences if present
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        import json as _json
        result = _json.loads(raw.strip())
        r = jsonify(result)
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200
    except Exception as e:
        logger.error(f"Pulse search error: {e}")
        r = jsonify({"matched_ids": [], "explanation": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500

@flask_app.route("/api/transcribe", methods=["POST","OPTIONS"])
def api_transcribe():
    if request.method == "OPTIONS":
        r = jsonify({})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "*"
        return r, 200
    try:
        if 'audio' not in request.files:
            return jsonify({"error": "No audio file"}), 400

        audio_file = request.files['audio']
        audio_data = audio_file.read()

        # Use Claude to transcribe via base64
        import base64 as b64
        audio_b64 = b64.b64encode(audio_data).decode()

        # Use Anthropic API with audio input
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=500,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Transcribe this audio recording exactly. Return only the transcribed text, nothing else."
                    },
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": audio_file.content_type or "audio/webm",
                            "data": audio_b64
                        }
                    }
                ]
            }]
        )

        transcript = response.content[0].text.strip()
        r = jsonify({"transcript": transcript})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

    except Exception as e:
        # Fallback: return empty transcript
        r = jsonify({"transcript": "", "error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

# ══════════════════════════════════════════════════════
# EVENT-DRIVEN REFRESH ENDPOINTS
# Called by: Google Apps Script (Sheets) + Supabase webhook
# ══════════════════════════════════════════════════════

@flask_app.route("/api/insights/refresh/charity", methods=["POST", "GET"])
def refresh_charity_insights():
    """
    Called by Google Apps Script onEdit trigger when a new row is added to the Sheet.
    Regenerates charity insights and updates cache.
    """
    try:
        current_count = _get_sheet_row_count()
        with _cache_lock:
            cached_count = _insight_cache["charity"]["row_count"]

        # Only regenerate if row count changed
        if current_count <= cached_count and _insight_cache["charity"]["insights"]:
            return jsonify({
                "status": "skipped",
                "reason": "no new data",
                "row_count": current_count
            }), 200

        # New data — regenerate
        insights = _generate_charity_insights()
        return jsonify({
            "status": "refreshed",
            "insights_count": len(insights),
            "row_count": current_count,
            "generated": time.strftime("%Y-%m-%d %H:%M")
        }), 200

    except Exception as e:
        logger.error(f"Charity refresh error: {e}")
        return jsonify({"status": "error", "error": str(e)}), 500


@flask_app.route("/api/insights/refresh/pulse", methods=["POST"])
def refresh_pulse_insights():
    """
    Called by Supabase webhook when actions table changes.
    Payload: Supabase sends {type: 'INSERT'|'UPDATE'|'DELETE', record: {...}}
    """
    try:
        payload = request.get_json(silent=True) or {}
        event_type = payload.get("type", "unknown")
        logger.info(f"Pulse refresh triggered — event: {event_type}")

        # Update action count in cache
        with _cache_lock:
            prev_count = _insight_cache["pulse"]["action_count"]
            _insight_cache["pulse"]["action_count"] = prev_count + 1
            _insight_cache["pulse"]["generated"] = time.strftime("%Y-%m-%d %H:%M")
            # Clear pulse insights so next request regenerates
            _insight_cache["pulse"]["insights"] = []

        return jsonify({
            "status": "acknowledged",
            "event": event_type,
            "message": "Pulse insights will regenerate on next request"
        }), 200

    except Exception as e:
        logger.error(f"Pulse refresh error: {e}")
        return jsonify({"status": "error", "error": str(e)}), 500


@flask_app.route("/api/insights/refresh/cards", methods=["POST"])
def refresh_cards_insights():
    """
    Called by Supabase webhook when statements/transactions are uploaded.
    """
    try:
        payload = request.get_json(silent=True) or {}
        event_type = payload.get("type", "unknown")
        logger.info(f"Cards refresh triggered — event: {event_type}")

        with _cache_lock:
            _insight_cache["cards"]["insights"] = []
            _insight_cache["cards"]["generated"] = None

        return jsonify({
            "status": "acknowledged",
            "event": event_type,
            "message": "Cards insights cache cleared — will regenerate on next request"
        }), 200

    except Exception as e:
        logger.error(f"Cards refresh error: {e}")
        return jsonify({"status": "error", "error": str(e)}), 500


@flask_app.route("/api/insights/status", methods=["GET"])
def insights_status():
    """Debug endpoint — shows cache state for all modules."""
    with _cache_lock:
        status = {
            "charity": {
                "has_cache": len(_insight_cache["charity"]["insights"]) > 0,
                "generated": _insight_cache["charity"]["generated"],
                "row_count": _insight_cache["charity"]["row_count"],
            },
            "pulse": {
                "has_cache": len(_insight_cache["pulse"]["insights"]) > 0,
                "generated": _insight_cache["pulse"]["generated"],
            },
            "cards": {
                "has_cache": len(_insight_cache["cards"]["insights"]) > 0,
                "generated": _insight_cache["cards"]["generated"],
            },
        }
    r = jsonify(status)
    r.headers["Access-Control-Allow-Origin"] = "*"
    return r, 200


# ══════════════════════════════════════════════════════
# SUPABASE CONFIG — for Cards module
# ══════════════════════════════════════════════════════
SUPABASE_URL     = "https://flpzqovnyrlgnahnlimh.supabase.co"
SUPABASE_SERVICE = os.environ.get("SUPABASE_SERVICE_KEY", "")
SB_HEADERS = {
    "apikey": SUPABASE_SERVICE,
    "Authorization": f"Bearer {SUPABASE_SERVICE}",
    "Content-Type": "application/json",
    "Prefer": "return=representation"
}

def sb_get(table, params=""):
    r = requests.get(f"{SUPABASE_URL}/rest/v1/{table}?{params}", headers=SB_HEADERS)
    return r.json() if r.ok else []

def sb_post(table, data):
    r = requests.post(f"{SUPABASE_URL}/rest/v1/{table}", headers=SB_HEADERS, json=data)
    return r.json() if r.ok else None

def sb_patch(table, match, data):
    r = requests.patch(f"{SUPABASE_URL}/rest/v1/{table}?{match}", headers=SB_HEADERS, json=data)
    return r.ok

# ══════════════════════════════════════════════════════
# CARDS API — Supabase-backed
# ══════════════════════════════════════════════════════

@flask_app.route("/api/cards/statements", methods=["GET"])
def api_cards_statements():
    """Return all statements, latest first — camelCase for React app."""
    try:
        stmts = sb_get("card_statements", "order=created_at.desc")
        if not isinstance(stmts, list):
            stmts = []
        # Map snake_case → camelCase to match existing React field names
        mapped = [{
            "id":              s.get("id"),
            "bank":            s.get("bank"),
            "last4":           s.get("last4"),
            "cardName":        s.get("card_name"),
            "statementMonth":  s.get("statement_month"),
            "closingBalance":  float(s.get("closing_balance") or 0),
            "paymentDueDate":  s.get("payment_due_date"),
            "minimumDue":      float(s.get("minimum_due") or 0),
            "totalSpend":      float(s.get("total_spend") or 0),
            "totalCredits":    float(s.get("total_credits") or 0),
        } for s in stmts]
        r = jsonify(mapped)
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200
    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500

@flask_app.route("/api/cards/transactions", methods=["GET"])
def api_cards_transactions():
    """Return transactions with optional filters — camelCase for React app."""
    try:
        month    = request.args.get("month", "")
        bank     = request.args.get("bank", "")
        category = request.args.get("category", "")
        limit    = request.args.get("limit", "200")
        ey_only  = request.args.get("ey_only", "false")

        params = ["order=date.desc", f"limit={limit}"]
        if month:
            # Derive statement_id(s) from card_statements (the source of truth for
            # month) instead of trusting card_transactions.statement_month, which
            # is a copy made at insert time and can go stale if a statement's
            # month is corrected later without also updating its transactions.
            stmt_params = [f"statement_month=eq.{month}", "select=id"]
            if bank: stmt_params.append(f"bank=eq.{bank}")
            matching_stmts = sb_get("card_statements", "&".join(stmt_params))
            stmt_ids = [s["id"] for s in matching_stmts] if isinstance(matching_stmts, list) else []
            if not stmt_ids:
                r = jsonify([])
                r.headers["Access-Control-Allow-Origin"] = "*"
                return r, 200
            params.append(f"statement_id=in.({','.join(stmt_ids)})")
        if bank:     params.append(f"bank=eq.{bank}")
        if category: params.append(f"category=eq.{category}")
        if ey_only == "true": params.append("is_ey_reimbursable=eq.true")

        txns = sb_get("card_transactions", "&".join(params))
        if not isinstance(txns, list):
            txns = []
        # Map snake_case → camelCase to match existing React field names
        mapped = [{
            "id":              t.get("id"),
            "statementId":     t.get("statement_id"),
            "bank":            t.get("bank"),
            "card":            t.get("last4"),
            "statementMonth":  t.get("statement_month"),
            "date":            t.get("date"),
            "description":     t.get("description"),
            "amount":          float(t.get("amount") or 0),
            "category":        t.get("category", "Others"),
            "isEyReimbursable":t.get("is_ey_reimbursable", False),
        } for t in txns]
        r = jsonify(mapped)
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200
    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500

@flask_app.route("/api/cards/upload", methods=["POST", "OPTIONS"])
def api_cards_upload():
    """
    Receive parsed statement data from the app after PDF processing.
    Saves statement + transactions to Supabase.
    Trigger then fires AI analysis automatically.
    """
    if request.method == "OPTIONS":
        r = jsonify({})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "*"
        return r, 200
    try:
        data          = request.get_json()
        bank          = data.get("bank", "")
        last4         = data.get("last4", "")
        card_name     = data.get("card_name", "")
        month         = data.get("statement_month", "")
        closing_bal   = data.get("closing_balance", 0)
        due_date      = data.get("payment_due_date", "")
        min_due       = data.get("minimum_due", 0)
        total_spend   = data.get("total_spend", 0)
        total_credits = data.get("total_credits", 0)
        transactions  = data.get("transactions", [])

        # Upsert statement
        stmt_data = {
            "bank": bank, "last4": last4, "card_name": card_name,
            "statement_month": month, "closing_balance": closing_bal,
            "payment_due_date": due_date, "minimum_due": min_due,
            "total_spend": total_spend, "total_credits": total_credits
        }
        # Real statement dates (C2) — ISO "YYYY-MM-DD"; only sent by newer
        # app versions, so add them only when present.
        for k in ("statement_date", "period_start", "period_end"):
            if data.get(k):
                stmt_data[k] = data.get(k)

        # Month already saved? (C3) The upsert below would overwrite the
        # statement row and APPEND the new transactions to the old ones —
        # how EIB Nov-2026 merged into Oct-2026 on 4 Dec. Ask the app first;
        # only replace (old transactions deleted) when it sends replace=true.
        ex = requests.get(f"{SUPABASE_URL}/rest/v1/card_statements",
            headers=SB_HEADERS,
            params={"bank": f"eq.{bank}", "statement_month": f"eq.{month}",
                    "select": "id,closing_balance,created_at"})
        existing = ex.json()[0] if ex.ok and ex.json() else None
        if existing and not data.get("replace"):
            txr = requests.get(f"{SUPABASE_URL}/rest/v1/card_transactions",
                headers=SB_HEADERS,
                params={"statement_id": f"eq.{existing['id']}", "select": "id"})
            tx_count = len(txr.json()) if txr.ok else 0
            r = jsonify({
                "conflict": True,
                "error": f"{bank} {month} is already saved.",
                "existing": {
                    "closing_balance": existing.get("closing_balance"),
                    "created_at": existing.get("created_at"),
                    "transactions": tx_count,
                },
            })
            r.headers["Access-Control-Allow-Origin"] = "*"
            return r, 409
        if existing and data.get("replace"):
            dr = requests.delete(f"{SUPABASE_URL}/rest/v1/card_transactions",
                headers=SB_HEADERS, params={"statement_id": f"eq.{existing['id']}"})
            if not dr.ok:
                r = jsonify({"error": f"Could not clear old transactions: {dr.text}"})
                r.headers["Access-Control-Allow-Origin"] = "*"
                return r, 500
        # Use upsert - on_conflict must match the real unique constraint
        # (card_statements_bank_statement_month_key) or PostgREST falls back
        # to a plain insert and fails on duplicates instead of updating.
        headers_upsert = {**SB_HEADERS, "Prefer": "resolution=merge-duplicates,return=representation"}
        sr = requests.post(f"{SUPABASE_URL}/rest/v1/card_statements?on_conflict=bank,statement_month",
            headers=headers_upsert, json=stmt_data)
        if not sr.ok:
            return jsonify({"error": f"Statement save failed: {sr.text}"}), 500

        stmt_list = sr.json()
        stmt_id   = stmt_list[0]["id"] if isinstance(stmt_list, list) and stmt_list else None

        # Insert transactions in batch
        txn_rows = []
        for t in transactions:
            txn_rows.append({
                "statement_id":       stmt_id,
                "bank":               bank,
                "last4":              last4,
                "statement_month":    month,
                "date":               t.get("date"),
                "description":        t.get("description", ""),
                "amount":             t.get("amount", 0),
                "category":           t.get("category", "Others"),
                "is_ey_reimbursable": t.get("is_ey_reimbursable", False),
            })

        if txn_rows:
            tr = requests.post(f"{SUPABASE_URL}/rest/v1/card_transactions",
                headers={**SB_HEADERS, "Prefer": "return=minimal"},
                json=txn_rows)
            if not tr.ok:
                logger.error(f"Transactions save error: {tr.text}")
                r = jsonify({
                    "error": f"Statement saved, but transactions failed to save: {tr.text}",
                    "statement_id": stmt_id,
                    "transactions_saved": 0,
                })
                r.headers["Access-Control-Allow-Origin"] = "*"
                return r, 500

        r = jsonify({
            "success": True,
            "statement_id": stmt_id,
            "transactions_saved": len(txn_rows),
            "message": "Statement saved. AI analysis triggered automatically."
        })
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


@flask_app.route("/api/cards/analyse", methods=["POST", "OPTIONS"])
def api_cards_analyse():
    """
    Called automatically by Supabase trigger when a statement is uploaded.
    Runs Claude AI analysis and creates Pulse actions for:
    - Payment due alerts
    - EY reimbursable tracking
    - Spend spikes
    - Unusual transactions
    """
    if request.method == "OPTIONS":
        r = jsonify({})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "*"
        return r, 200
    try:
        data         = request.get_json(silent=True) or {}
        statement_id = data.get("statement_id")
        bank         = data.get("bank", "")
        month        = data.get("month", "")

        if not statement_id:
            return jsonify({"error": "No statement_id"}), 400

        logger.info(f"Cards AI analysis triggered — {bank} {month}")

        # Fetch statement
        stmts = sb_get("card_statements", f"id=eq.{statement_id}")
        if not stmts:
            return jsonify({"error": "Statement not found"}), 404
        stmt = stmts[0]
        # Supabase returns numeric columns as JSON strings - cast before any
        # arithmetic/formatting, or every operation below raises a TypeError.
        for _k in ("closing_balance", "total_spend", "minimum_due", "total_credits"):
            stmt[_k] = float(stmt.get(_k) or 0)

        # Fetch transactions for this statement
        txns = sb_get("card_transactions",
            f"statement_id=eq.{statement_id}&order=amount.desc")
        for t in txns:
            t["amount"] = float(t.get("amount") or 0)

        # Fetch previous month for comparison
        prev_txns = sb_get("card_transactions",
            f"bank=eq.{bank}&order=date.desc&limit=200")
        for t in prev_txns:
            t["amount"] = float(t.get("amount") or 0)

        # Format for Claude
        today_str = time.strftime("%d %B %Y")
        txn_summary = []
        for t in txns[:50]:
            ey = " [EY]" if t.get("is_ey_reimbursable") else ""
            txn_summary.append(
                f"{t['date']} | {t['description'][:40]} | AED {t['amount']:.0f} | {t['category']}{ey}"
            )

        # Category totals
        cat_totals = {}
        for t in txns:
            if t["amount"] > 0:
                cat = t.get("category", "Others")
                cat_totals[cat] = cat_totals.get(cat, 0) + t["amount"]

        ey_total = sum(t["amount"] for t in txns if t.get("is_ey_reimbursable"))
        ey_count = sum(1 for t in txns if t.get("is_ey_reimbursable"))

        prompt = f"""You are a financial AI for Majid's Al Khalique app.
Today: {today_str}

Statement: {bank} ({stmt.get("last4","")}) — {month}
Closing Balance: AED {stmt.get("closing_balance",0):.0f}
Payment Due: {stmt.get("payment_due_date","N/A")}
Total Spend: AED {stmt.get("total_spend",0):.0f}

Category breakdown:
{chr(10).join(f"  {k}: AED {v:.0f}" for k,v in sorted(cat_totals.items(), key=lambda x:-x[1]))}

EY Reimbursable: AED {ey_total:.0f} across {ey_count} transactions

Top transactions:
{chr(10).join(txn_summary[:20])}

Generate Pulse ACTIONS for Majid. Each action should be something he needs to DO.

Rules:
- Payment due within 7 days → urgent action
- Payment due 8-14 days → high priority action
- EY reimbursable > AED 5,000 → high priority action to submit claim
- Any single transaction > AED 10,000 → action to verify/note
- Spend spike > 20% in any category vs typical → amber action

Return ONLY a JSON array of actions to create in Pulse:
[
  {{
    "title": "Pay Mashreq Solitaire AED 94.8K",
    "detail": "Payment due 4 Jun 2026. Closing balance AED 94,800. Avoid late fees.",
    "priority": "urgent",
    "category": "personal",
    "due_date": "2026-06-04",
    "action_type": "payment_due",
    "amount": 94800
  }}
]

Only include actions that are genuinely actionable. Max 5 actions. Empty array [] if nothing urgent."""

        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=800,
            messages=[{"role": "user", "content": prompt}]
        )
        raw = response.content[0].text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"): raw = raw[4:]
        actions_to_create = json.loads(raw.strip())

        created = []
        for action in actions_to_create:
            # Create in Pulse actions table
            pulse_action = {
                "title":    action.get("title", ""),
                "detail":   action.get("detail", ""),
                "priority": action.get("priority", "high"),
                "category": action.get("category", "personal"),
                "due_date": action.get("due_date"),
                "status":   "open",
                "source":   "cards_ai",
                "subject":  f"Cards — {bank} {month}"
            }
            result = sb_post("actions", pulse_action)
            if result and isinstance(result, list) and result[0].get("id"):
                action_id = result[0]["id"]
                # Log in card_ai_actions
                sb_post("card_ai_actions", {
                    "statement_id": statement_id,
                    "action_id":    action_id,
                    "action_type":  action.get("action_type", "general"),
                    "title":        action.get("title", ""),
                    "detail":       action.get("detail", ""),
                    "amount":       action.get("amount")
                })
                created.append(action_id)

        logger.info(f"Cards AI: {len(created)} Pulse actions created for {bank} {month}")

        # Update insight cache
        with _cache_lock:
            _insight_cache["cards"]["insights"] = []
            _insight_cache["cards"]["generated"] = None

        r = jsonify({
            "status":          "analysed",
            "actions_created": len(created),
            "bank":            bank,
            "month":           month
        })
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

    except Exception as e:
        logger.error(f"Cards analyse error: {e}")
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


@flask_app.route("/api/cards/search", methods=["POST", "OPTIONS"])
def api_cards_search():
    """AI search over card transactions in Supabase."""
    if request.method == "OPTIONS":
        r = jsonify({})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "*"
        return r, 200
    try:
        data  = request.get_json()
        query = data.get("query", "").strip()
        month = data.get("month", "")
        bank  = data.get("bank", "")

        if not query:
            return jsonify({"error": "No query"}), 400

        # Fetch relevant transactions
        params = ["order=date.desc", "limit=200"]
        if month:
            # Same fix as /api/cards/transactions - derive from card_statements
            # (source of truth), not the potentially-stale copy on each row.
            stmt_params = [f"statement_month=eq.{month}", "select=id"]
            if bank: stmt_params.append(f"bank=eq.{bank}")
            matching_stmts = sb_get("card_statements", "&".join(stmt_params))
            stmt_ids = [s["id"] for s in matching_stmts] if isinstance(matching_stmts, list) else []
            if not stmt_ids:
                r = jsonify({"answer": "No transactions found.", "transactions": []})
                r.headers["Access-Control-Allow-Origin"] = "*"
                return r, 200
            params.append(f"statement_id=in.({','.join(stmt_ids)})")
        if bank:  params.append(f"bank=eq.{bank}")
        txns = sb_get("card_transactions", "&".join(params))

        if not txns:
            r = jsonify({"answer": "No transactions found.", "transactions": []})
            r.headers["Access-Control-Allow-Origin"] = "*"
            return r, 200

        # Supabase returns numeric columns as JSON strings - cast before formatting
        for t in txns:
            t["amount"] = float(t.get("amount") or 0)

        txn_lines = [
            f"[{i}] {t['date']} | {t['description']} | AED {t['amount']:.0f} | {t['category']} | {t['bank']} {t['last4']}"
            for i, t in enumerate(txns)
        ]

        prompt = f"""You are a card transaction search assistant for Majid.
Today: {time.strftime("%d %B %Y")}

Transactions (newest first):
{chr(10).join(txn_lines[:100])}

Query: "{query}"

Return ONLY JSON:
{{
  "answer": "1-2 sentence answer",
  "txn_indices": [0, 3, 7]
}}

txn_indices = [index] numbers matching the query, max 15, most relevant first."""

        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=600,
            messages=[{"role": "user", "content": prompt}]
        )
        raw = response.content[0].text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"): raw = raw[4:]
        result       = json.loads(raw.strip())
        answer       = result.get("answer", "")
        txn_indices  = result.get("txn_indices", [])
        matched_txns = [txns[i] for i in txn_indices if 0 <= i < len(txns)]

        r = jsonify({"answer": answer, "transactions": matched_txns})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

    except Exception as e:
        r = jsonify({"error": str(e), "answer": "Search failed.", "transactions": []})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500



@flask_app.route("/api/cards/migrate", methods=["POST", "GET"])
def api_cards_migrate():
    """
    One-time migration from Google Sheets (via Node API) to Supabase.
    Reads /api/statements and /api/transactions from the Node server.
    """
    try:
        import urllib.request as ureq

        NODE_BASE = "https://ams-finance-production.up.railway.app"

        # ── Fetch statements ──
        try:
            req = ureq.Request(f"{NODE_BASE}/api/statements")
            with ureq.urlopen(req, timeout=20) as resp:
                statements = json.loads(resp.read().decode())
        except Exception as e:
            return jsonify({"error": f"Cannot fetch statements: {e}"}), 500

        if not isinstance(statements, list):
            return jsonify({"error": "Statements not a list", "data": str(statements)[:200]}), 500

        # ── Fetch all transactions ──
        try:
            req = ureq.Request(f"{NODE_BASE}/api/transactions")
            with ureq.urlopen(req, timeout=30) as resp:
                all_txns = json.loads(resp.read().decode())
        except Exception as e:
            all_txns = []
            logger.warning(f"Could not fetch transactions: {e}")

        # Index transactions by statementId
        txns_by_stmt = {}
        for t in (all_txns if isinstance(all_txns, list) else []):
            sid = t.get("statementId", "")
            if sid not in txns_by_stmt:
                txns_by_stmt[sid] = []
            txns_by_stmt[sid].append(t)

        migrated_stmts = 0
        migrated_txns  = 0
        errors         = []

        upsert_headers = {**SB_HEADERS, "Prefer": "resolution=merge-duplicates,return=representation"}

        for stmt in statements:
            try:
                bank         = stmt.get("bank", "")
                stmt_id_node = stmt.get("statementId", "")
                month        = stmt.get("statementMonth", "")
                due_date     = stmt.get("paymentDueDate", "")
                closing_bal  = float(stmt.get("closingBalance", 0) or 0)

                # Derive last4 from bank
                last4 = "7844" if "Mashreq" in bank else "6971" if "EIB" in bank else ""
                card_name = "Solitaire" if "Mashreq" in bank else "Skywards" if "EIB" in bank else ""

                if not bank or not month:
                    errors.append(f"Skipped: missing bank/month — {stmt}")
                    continue

                stmt_data = {
                    "bank":             bank,
                    "last4":            last4,
                    "card_name":        card_name,
                    "statement_month":  month,
                    "closing_balance":  closing_bal,
                    "payment_due_date": due_date,
                    "minimum_due":      0,
                    "total_spend":      closing_bal,
                    "total_credits":    0,
                }

                sr = requests.post(f"{SUPABASE_URL}/rest/v1/card_statements",
                    headers=upsert_headers, json=stmt_data)

                if not sr.ok:
                    errors.append(f"Statement failed {bank} {month}: {sr.text[:100]}")
                    continue

                result  = sr.json()
                sb_stmt_id = result[0]["id"] if isinstance(result, list) and result else None
                migrated_stmts += 1

                # Insert transactions for this statement
                stmt_txns = txns_by_stmt.get(stmt_id_node, [])
                txn_rows  = []

                for t in stmt_txns:
                    try:
                        date_val = t.get("date", "")
                        # Convert "15 May 2026" → "2026-05-15"
                        if date_val:
                            import datetime
                            month_map = {"Jan":"01","Feb":"02","Mar":"03","Apr":"04","May":"05","Jun":"06",
                                        "Jul":"07","Aug":"08","Sep":"09","Oct":"10","Nov":"11","Dec":"12"}
                            parts = str(date_val).split(" ")
                            if len(parts) == 3:
                                date_val = f"{parts[2]}-{month_map.get(parts[1],'01')}-{parts[0].zfill(2)}"

                        desc = t.get("description", "")
                        amt  = float(t.get("amount", 0) or 0)
                        cat  = t.get("category", "Others") or "Others"
                        is_ey = "EY" in cat or "reimburse" in cat.lower()

                        txn_rows.append({
                            "statement_id":       sb_stmt_id,
                            "bank":               t.get("bank", bank),
                            "last4":              last4,
                            "statement_month":    t.get("statementMonth", month),
                            "date":               str(date_val)[:10] if date_val else None,
                            "description":        desc,
                            "amount":             amt,
                            "category":           cat,
                            "is_ey_reimbursable": is_ey,
                        })
                    except Exception as te:
                        errors.append(f"Txn error: {te}")

                if txn_rows:
                    tr = requests.post(f"{SUPABASE_URL}/rest/v1/card_transactions",
                        headers={**SB_HEADERS, "Prefer": "return=minimal"},
                        json=txn_rows)
                    if tr.ok:
                        migrated_txns += len(txn_rows)
                    else:
                        errors.append(f"Txns failed {bank} {month}: {tr.text[:100]}")

            except Exception as se:
                errors.append(f"Statement error: {se}")

        r = jsonify({
            "status":           "migration_complete",
            "statements":       migrated_stmts,
            "transactions":     migrated_txns,
            "errors":           errors[:10],
            "total_statements": len(statements),
            "total_txns_found": len(all_txns) if isinstance(all_txns, list) else 0,
        })
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500

@flask_app.route("/api/cards/migrate_OLD", methods=["POST", "GET"])
def api_cards_migrate_old():
    """
    One-time migration: reads existing statements from Node API
    and writes them to Supabase card_statements + card_transactions.
    Call once via: GET /api/cards/migrate
    """
    try:
        import urllib.request as ureq

        NODE_BASE = "http://localhost:3001"  # Node API running alongside

        # Try to read existing statements from Node server
        try:
            with ureq.urlopen(f"{NODE_BASE}/api/statements", timeout=10) as resp:
                statements = json.loads(resp.read().decode())
        except Exception as e:
            # Try the Railway app URL as fallback
            try:
                req = ureq.Request("https://ams-finance-production.up.railway.app/api/statements")
                with ureq.urlopen(req, timeout=15) as resp:
                    statements = json.loads(resp.read().decode())
            except Exception as e2:
                return jsonify({"error": f"Cannot reach statements API: {e} / {e2}"}), 500

        if not isinstance(statements, list):
            return jsonify({"error": "Statements not a list", "data": str(statements)[:200]}), 500

        migrated_stmts = 0
        migrated_txns  = 0
        errors         = []

        for stmt in statements:
            try:
                bank  = stmt.get("bank", "")
                last4 = stmt.get("last4", "") or stmt.get("cardLast4", "")
                month = stmt.get("statementMonth", "") or stmt.get("statement_month", "")

                if not bank or not month:
                    errors.append(f"Skipped: missing bank/month in {stmt}")
                    continue

                stmt_data = {
                    "bank":              bank,
                    "last4":             last4,
                    "card_name":         stmt.get("cardName", "") or stmt.get("card_name", ""),
                    "statement_month":   month,
                    "closing_balance":   float(stmt.get("closingBalance", 0) or stmt.get("closing_balance", 0) or 0),
                    "payment_due_date":  stmt.get("paymentDueDate", "") or stmt.get("payment_due_date", ""),
                    "minimum_due":       float(stmt.get("minimumDue", 0) or stmt.get("minimum_due", 0) or 0),
                    "total_spend":       float(stmt.get("totalSpend", 0) or stmt.get("total_spend", 0) or 0),
                    "total_credits":     float(stmt.get("totalCredits", 0) or stmt.get("total_credits", 0) or 0),
                }

                # Upsert statement
                upsert_headers = {**SB_HEADERS, "Prefer": "resolution=merge-duplicates,return=representation"}
                sr = requests.post(f"{SUPABASE_URL}/rest/v1/card_statements",
                    headers=upsert_headers, json=stmt_data)

                if not sr.ok:
                    errors.append(f"Statement upsert failed {bank} {month}: {sr.text[:100]}")
                    continue

                stmt_result = sr.json()
                stmt_id = stmt_result[0]["id"] if isinstance(stmt_result, list) and stmt_result else None
                migrated_stmts += 1

                # Get transactions for this statement
                transactions = stmt.get("transactions", [])
                if not transactions:
                    # Try fetching from transactions endpoint
                    try:
                        tx_url = f"https://ams-finance-production.up.railway.app/api/transactions?month={month}&bank={bank}"
                        req = ureq.Request(tx_url)
                        with ureq.urlopen(req, timeout=15) as resp:
                            tx_data = json.loads(resp.read().decode())
                            transactions = tx_data if isinstance(tx_data, list) else tx_data.get("transactions", [])
                    except:
                        transactions = []

                txn_rows = []
                for t in transactions:
                    try:
                        date_val = t.get("date", "") or t.get("txnDate", "")
                        # Normalise date to YYYY-MM-DD
                        if date_val and "/" in str(date_val):
                            parts = str(date_val).split("/")
                            if len(parts) == 3:
                                date_val = f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"

                        amount = float(str(t.get("amount", 0) or t.get("debit", 0) or 0).replace(",",""))

                        txn_rows.append({
                            "statement_id":       stmt_id,
                            "bank":               bank,
                            "last4":              last4,
                            "statement_month":    month,
                            "date":               str(date_val)[:10] if date_val else None,
                            "description":        str(t.get("description", t.get("narration", t.get("details", "")))),
                            "amount":             amount,
                            "category":           t.get("category", "Others") or "Others",
                            "is_ey_reimbursable": bool(t.get("isEyReimbursable", t.get("is_ey_reimbursable", False))),
                        })
                    except Exception as te:
                        errors.append(f"Txn parse error: {te}")

                if txn_rows:
                    tr = requests.post(f"{SUPABASE_URL}/rest/v1/card_transactions",
                        headers={**SB_HEADERS, "Prefer": "return=minimal"},
                        json=txn_rows)
                    if tr.ok:
                        migrated_txns += len(txn_rows)
                    else:
                        errors.append(f"Txns insert failed {bank} {month}: {tr.text[:100]}")

            except Exception as se:
                errors.append(f"Statement error: {se}")

        r = jsonify({
            "status":           "migration_complete",
            "statements":       migrated_stmts,
            "transactions":     migrated_txns,
            "errors":           errors[:10],
            "total_statements": len(statements)
        })
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200

    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


# ── LEDGER SHEET SYNC ────────────────────────────────────────────────────────
# Syncs Mama Shakeel's PKR ledger from Google Sheet into Supabase ledger_entries.
# Designed to be called by Railway cron every 5 days, and also manually via POST.
# New/changed rows are marked is_new=true so the UI can flag them.
# Sheet format: col A=Date, B=Debit desc, C=Debit amt, D=Credit desc, E=Credit amt, F=Balance
# (or whatever the actual column order is — adjust COLS below if needed)


def _fetch_ledger_sheet(sheet_id, sheet_tab):
    """Fetch ledger sheet rows via Google Sheets API using service account."""
    import urllib.parse
    # Use Apps Script URL if configured, else fall back to Sheets API
    if LEDGER_SCRIPT_URL:
        url = f"{LEDGER_SCRIPT_URL}?action=ledger&sheet_id={urllib.parse.quote(sheet_id)}&tab={urllib.parse.quote(sheet_tab)}&t={int(time.time())}"
        with urllib.request.urlopen(url, timeout=20) as r:
            return json.loads(r.read().decode())
    raise RuntimeError("LEDGER_SCRIPT_URL not configured — set this env var in Railway")

def _sync_ledger_book(person_id, book_id, sheet_id, sheet_tab, currency):
    """Sync one ledger book from Google Sheet to Supabase.
    NEW behaviour: new sheet rows go into ledger_pending_entries (source='sync')
    not directly into ledger_entries. Majid reviews and approves each one.
    Existing rows in ledger_entries are left unchanged (already approved history).
    Returns (added_to_pending, already_known, errors, sync_log_id).
    """
    import datetime

    rows = _fetch_ledger_sheet(sheet_id, sheet_tab)
    if not rows or len(rows) < 2:
        return 0, 0, 0, None

    now = datetime.datetime.utcnow().isoformat() + "Z"

    # 1. What row_indexes are already in ledger_entries (approved history)?
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/ledger_entries?person_id=eq.{person_id}&book_id=eq.{book_id}&select=row_index",
        headers=SB_HEADERS
    )
    approved_rows = {e["row_index"] for e in (r.json() if r.ok else [])}

    # 2. What row_indexes are already in ledger_pending_entries (awaiting review)?
    r2 = requests.get(
        f"{SUPABASE_URL}/rest/v1/ledger_pending_entries?person_id=eq.{person_id}&book_id=eq.{book_id}&source=eq.sync&select=id,sheet_row_index,amount,status",
        headers=SB_HEADERS
    )
    pending_sync_rows = {e.get("sheet_row_index"): e for e in (r2.json() if r2.ok else [])}

    # 3. Load manual pending entries for auto-match suggestions
    r3 = requests.get(
        f"{SUPABASE_URL}/rest/v1/ledger_pending_entries?person_id=eq.{person_id}&book_id=eq.{book_id}&source=eq.manual&status=eq.pending&select=id,amount,name,description",
        headers=SB_HEADERS
    )
    manual_pending = r3.json() if r3.ok else []

    # 4. Create sync log first to get the batch ID
    log_r = requests.post(
        f"{SUPABASE_URL}/rest/v1/ledger_sync_log",
        headers={**SB_HEADERS, "Prefer": "return=representation"},
        json={
            "person_id":        person_id,
            "synced_at":        now,
            "added_count":      0,
            "changed_count":    0,
            "deleted_count":    0,
            "math_error_count": 0,
        }
    )
    sync_log_id = (log_r.json() or [{}])[0].get("id") if log_r.ok else None

    added = already_known = errors = 0
    error_samples = []  # capture real diagnostic detail instead of just a count

    for i, row in enumerate(rows[1:], start=2):
        try:
            def cell(idx, default=""):
                return str(row[idx]).strip() if len(row) > idx and row[idx] not in (None, "") else default

            if currency == 'PKR':
                # PKR sheet layout: A=Profits(CR desc), B=CR amt, C=Payments(DR desc), D=DR amt, E=Balance
                credit_desc = cell(0)
                credit_amt  = float((cell(1, "0").replace(",", "") or "0"))
                debit_desc  = cell(2)
                debit_amt   = float((cell(3, "0").replace(",", "") or "0"))
                balance     = float((cell(4, "0").replace(",", "") or "0"))
            elif currency == 'AED':
                # AED sheet layout: A=description, B=signed amount (+ = money in, - = money out), C=sparse notes (ignored)
                desc_raw = cell(0)
                amt_raw  = float((cell(1, "0").replace(",", "") or "0"))

                # Skip annotation/section-header rows (blank amount) and the sheet's own "Balance" summary row
                if amt_raw == 0 or desc_raw.strip().lower() == "balance":
                    continue

                if amt_raw >= 0:
                    credit_desc, credit_amt = desc_raw, amt_raw
                    debit_desc,  debit_amt  = "", 0.0
                else:
                    debit_desc,  debit_amt  = desc_raw, abs(amt_raw)
                    credit_desc, credit_amt = "", 0.0
                balance = 0.0  # no real per-row balance in this sheet
            else:
                # Any other non-PKR/non-AED book — unchanged fallback, not currently used
                debit_desc  = cell(0)
                debit_amt   = float((cell(1, "0").replace(",", "") or "0"))
                credit_desc = cell(2)
                credit_amt  = float((cell(3, "0").replace(",", "") or "0"))
                balance     = float((cell(4, "0").replace(",", "") or "0"))

            # Skip empty rows
            if debit_amt == 0 and credit_amt == 0 and not debit_desc and not credit_desc:
                continue

            # Already approved or already in pending — skip
            if i in approved_rows:
                already_known += 1
                continue
            if i in pending_sync_rows:
                already_known += 1
                continue

            # Determine main side (credit = money in, debit = money out)
            is_credit  = credit_amt > 0
            desc       = credit_desc if is_credit else debit_desc
            amount     = credit_amt  if is_credit else debit_amt
            # Try to detect date from description
            import re
            detected_date = None
            iso_match = re.search(r'\b(\d{4})-(\d{2})-(\d{2})\b', desc or "")
            dmy_match = re.search(r'\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b', desc or "")
            try:
                if iso_match:
                    y, m, d = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
                    detected_date = datetime.date(y, m, d).isoformat()
                elif dmy_match:
                    d, m, y = int(dmy_match.group(1)), int(dmy_match.group(2)), int(dmy_match.group(3))
                    if y < 100:
                        y += 2000
                    detected_date = datetime.date(y, m, d).isoformat()
            except ValueError:
                detected_date = None  # invalid/out-of-range date in text - safer to omit than send garbage

            # Auto-match: look for a manual pending entry with the same amount
            suggested_match_id = None
            for mp in manual_pending:
                try:
                    if abs(float(mp.get("amount") or 0) - amount) < 0.01:
                        suggested_match_id = mp["id"]
                        break
                except: pass

            pending_entry = {
                "person_id":       person_id,
                "book_id":         book_id,
                "source":          "sync",
                "status":          "pending",
                "sheet_row_index": i,
                "name":            desc[:200] if desc else None,
                "description":     f"{'Credit' if is_credit else 'Debit'} · Row {i} · {debit_desc or ''} / {credit_desc or ''}".strip(" ·/"),
                "amount":          amount,
                "date_performed":  detected_date,
                "sync_batch_id":   sync_log_id,
                "notes":           f"debit_desc={debit_desc}|credit_desc={credit_desc}|debit_amt={debit_amt}|credit_amt={credit_amt}|balance={balance}",
            }
            if suggested_match_id:
                pending_entry["suggested_manual_id"] = suggested_match_id

            pr = requests.post(
                f"{SUPABASE_URL}/rest/v1/ledger_pending_entries",
                headers={**SB_HEADERS, "Prefer": "return=minimal"},
                json=pending_entry
            )
            if pr.ok:
                added += 1
            else:
                logger.warning(f"Pending insert failed row {i}: {pr.text}")
                errors += 1
                if len(error_samples) < 10:
                    error_samples.append({"row": i, "raw_row": row, "error": f"insert failed: {pr.text}"})

        except Exception as e:
            logger.warning(f"Ledger sync row {i} error: {e}")
            errors += 1
            if len(error_samples) < 10:
                error_samples.append({"row": i, "raw_row": row, "error": str(e)})

    # Update the sync log with final counts
    if sync_log_id:
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/ledger_sync_log?id=eq.{sync_log_id}",
            headers={**SB_HEADERS, "Prefer": "return=minimal"},
            json={
                "added_count": added,
                "math_error_count": errors,
                "details_json": {"error_samples": error_samples} if error_samples else None,
            }
        )

    return added, already_known, errors, sync_log_id



@flask_app.route("/api/ledger/charity-audit/<int:book_id>", methods=["GET"])
def api_ledger_charity_audit(book_id):
    """Read-only audit of the latest 20 PKR expenses against the Charity Google Sheet."""
    try:
        import re
        from difflib import SequenceMatcher

        books = sb_get("ledger_books", f"id=eq.{book_id}")
        if not books:
            return jsonify({"error": "Book not found"}), 404
        if (books[0].get("currency") or "").upper() != "PKR":
            return jsonify({"error": "Charity audit is currently available for PKR only"}), 400

        ledger = sb_get("ledger_entries", f"book_id=eq.{book_id}&debit_amount=gt.0&order=row_index.desc&limit=20&select=id,row_index,debit_date,debit_desc,debit_amount,debit_category,debit_sub_type,charity_status,charity_txn_id")
        rows = get_rows()

        def parse_charity_row(row, sheet_row):
            if len(row) < 6:
                return None
            txn_id = str(row[0]).strip() if len(row) > 0 and str(row[0]).strip().startswith("TXN-") else ""
            date = str(row[1]).strip() if len(row) > 1 else ""
            try:
                amount = float(str(row[2]).replace(",", "").replace(" ", ""))
            except:
                return None
            category = str(row[4]).strip() if len(row) > 4 else ""
            details = str(row[5]).strip() if len(row) > 5 else ""
            if not category or not details or amount <= 0:
                return None
            return {"txn_id": txn_id, "date": date, "amount": amount, "category": category, "details": details, "sheet_row": sheet_row, "reference": txn_id or f"ROW-{sheet_row}"}

        charity = []
        for sheet_row, row in enumerate(rows[1:], start=2):
            x = parse_charity_row(row, sheet_row)
            if x:
                charity.append(x)

        def norm(s):
            s = re.sub(r"[^A-Z0-9]+", " ", str(s or "").upper())
            return " ".join(s.split())

        def score_match(desc, candidate):
            a, b = norm(desc), norm(candidate.get("details"))
            ratio = SequenceMatcher(None, a, b).ratio()
            ta, tb = set(a.split()), set(b.split())
            overlap = len(ta & tb) / max(1, len(ta | tb))
            # Exact/contained wording is very strong for historical ledger descriptions.
            if a == b:
                return 1.0
            if a and b and (a in b or b in a):
                return max(ratio, 0.94)
            return max(ratio, overlap)

        audit = []
        for e in ledger:
            amount = float(e.get("debit_amount") or 0)
            base = {"ledger_entry_id": e["id"], "row_index": e.get("row_index"), "description": e.get("debit_desc") or "", "amount": amount, "category": e.get("debit_category"), "sub_category": e.get("debit_sub_type"), "reference": None, "match": None}
            existing_ref = e.get("charity_txn_id")
            status = e.get("charity_status") or "none"
            if existing_ref:
                audit.append({**base, "state": "linked", "reference": existing_ref})
                continue
            # Historical dismissed flags pre-date this audit and must not silently count as Excluded.
            # Only an explicit decision from this audit should become excluded/mismatch.
            if status == "mismatch":
                audit.append({**base, "state": "mismatch"})
                continue

            candidates = [x for x in charity if abs(float(x["amount"]) - amount) < 0.01]
            ranked = sorted([(score_match(e.get("debit_desc"), x), x) for x in candidates], key=lambda z: z[0], reverse=True)
            if ranked and ranked[0][0] >= 0.58:
                sc, x = ranked[0]
                audit.append({**base, "state": "match_found", "reference": x["reference"], "match": {**x, "confidence": "high" if sc >= 0.82 else "medium", "reason": "Exact amount with matching description/purpose"}})
            else:
                audit.append({**base, "state": "no_match"})

        summary = {"total": len(audit)}
        for state in ["match_found", "no_match", "linked", "excluded", "mismatch"]:
            summary[state] = sum(1 for x in audit if x["state"] == state)
        r = jsonify({"items": audit, "summary": summary})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200
    except Exception as e:
        logger.exception("Ledger Charity audit failed")
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


@flask_app.route("/api/ledger/charity-audit/<int:entry_id>/decision", methods=["POST", "OPTIONS"])
def api_ledger_charity_audit_decision(entry_id):
    """Persist an explicit human audit decision."""
    if request.method == "OPTIONS":
        r = jsonify({"ok": True})
        r.headers["Access-Control-Allow-Origin"] = "*"
        r.headers["Access-Control-Allow-Headers"] = "Content-Type"
        r.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return r, 200
    try:
        data = request.get_json() or {}
        decision = data.get("decision")
        reference = (data.get("reference") or "").strip() or None
        if decision == "confirm":
            if not reference:
                return jsonify({"error": "Reference is required to confirm a match"}), 400
            patch = {"charity_status": "added", "charity_txn_id": reference}
        elif decision == "exclude":
            patch = {"charity_status": "dismissed", "charity_txn_id": None}
        elif decision == "mismatch":
            patch = {"charity_status": "mismatch", "charity_txn_id": None}
        else:
            return jsonify({"error": "Invalid decision"}), 400
        import datetime
        patch["charity_decided_at"] = datetime.datetime.utcnow().isoformat() + "Z"
        ok = sb_patch("ledger_entries", f"id=eq.{entry_id}", patch)
        if not ok:
            return jsonify({"error": "Could not save audit decision"}), 500
        r = jsonify({"status": "ok", **patch})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200
    except Exception as e:
        r = jsonify({"error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 500


@flask_app.route("/api/ledger/verify-balance/<int:book_id>", methods=["GET"])
def api_ledger_verify_balance(book_id):
    """Read-only check: does our stored balance match the live sheet's own stated
    balance? PKR reads the per-row running balance (column E). AED has no per-row
    balance, but does have a labeled 'Balance' summary row at the end of the sheet -
    we sum our own entries and compare against that stated value instead."""
    try:
        books = sb_get("ledger_books", f"id=eq.{book_id}")
        if not books:
            return jsonify({"error": "Book not found"}), 404
        book = books[0]
        currency = book.get("currency")

        people = sb_get("ledger_people", f"id=eq.{book['person_id']}")
        if not people:
            return jsonify({"error": "Person not found"}), 404
        sheet_id = people[0].get("sheet_id")

        rows = _fetch_ledger_sheet(sheet_id, book["sheet_tab"])
        if not rows or len(rows) < 2:
            return jsonify({"checked": False, "reason": "Could not read sheet"})

        def cell(row, idx, default=""):
            return str(row[idx]).strip() if len(row) > idx and row[idx] not in (None, "") else default

        sheet_balance = None

        if currency == "PKR":
            for row in reversed(rows[1:]):
                raw = cell(row, 4, "")
                if raw:
                    try:
                        sheet_balance = float(raw.replace(",", ""))
                        break
                    except ValueError:
                        continue
        elif currency == "AED":
            for row in reversed(rows[1:]):
                if cell(row, 0, "").strip().lower() == "balance":
                    raw = cell(row, 1, "")
                    try:
                        sheet_balance = float(raw.replace(",", ""))
                    except ValueError:
                        sheet_balance = None
                    break
        else:
            return jsonify({"checked": False, "reason": f"Verification not supported for currency: {currency}"})

        if sheet_balance is None:
            return jsonify({"checked": False, "reason": "No stated balance found in sheet"})

        if currency == "PKR":
            app_entries = sb_get("ledger_entries", f"book_id=eq.{book_id}&order=row_index.desc&limit=1&select=balance")
            app_balance = float(app_entries[0]["balance"]) if app_entries else 0.0
        else:
            # AED has no per-row balance - sum every approved entry ourselves
            all_entries = sb_get("ledger_entries", f"book_id=eq.{book_id}&select=credit_amount,debit_amount")
            app_balance = sum(float(e.get("credit_amount") or 0) - float(e.get("debit_amount") or 0) for e in (all_entries or []))

        r = jsonify({
            "checked": True,
            "matches": abs(app_balance - sheet_balance) < 1,
            "app_balance": app_balance,
            "sheet_balance": sheet_balance,
        })
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200
    except Exception as e:
        r = jsonify({"checked": False, "error": str(e)})
        r.headers["Access-Control-Allow-Origin"] = "*"
        return r, 200


@flask_app.route("/api/ledger/pending/<int:pending_id>/approve", methods=["POST"])
def api_ledger_pending_approve(pending_id):
    """Approve a sync entry. Charity entries are duplicate-checked before any Charity write."""
    import datetime, re
    from difflib import SequenceMatcher
    try:
        now = datetime.datetime.utcnow().isoformat() + "Z"
        body = request.get_json(silent=True) or {}
        confirm_charity_ref = body.get("confirm_charity_ref")

        r = requests.get(f"{SUPABASE_URL}/rest/v1/ledger_pending_entries?id=eq.{pending_id}", headers=SB_HEADERS)
        entries = r.json()
        if not entries:
            return jsonify({"error": "Pending entry not found"}), 404
        p = entries[0]

        notes, raw = p.get("notes", ""), {}
        for part in notes.split("|"):
            if "=" in part:
                k, v = part.split("=", 1); raw[k.strip()] = v.strip()
        debit_desc = raw.get("debit_desc") or None
        credit_desc = raw.get("credit_desc") or None
        debit_amount = float(raw.get("debit_amt", 0) or 0)
        credit_amt = float(raw.get("credit_amt", 0) or 0)
        balance = float(raw.get("balance", 0) or 0)
        sheet_row = p.get("sheet_row_index")
        category = p.get("category")
        sub_category = body.get("sub_category") or p.get("sub_category")
        is_charity = category == "Charity"
        desc = debit_desc or credit_desc or p.get("name") or p.get("description") or ""
        amount = debit_amount or credit_amt or float(p.get("amount") or 0)

        def norm(s):
            return " ".join(re.sub(r"[^A-Z0-9]+", " ", str(s or "").upper()).split())

        def charity_candidates():
            out = []
            for sr, row in enumerate(get_rows()[1:], start=2):
                if len(row) < 6: continue
                try: amt = float(str(row[2]).replace(",", "").replace(" ", ""))
                except: continue
                if abs(amt - amount) >= 0.01: continue
                txn = str(row[0]).strip() if str(row[0]).strip().startswith("TXN-") else ""
                cat = str(row[4]).strip()
                details = str(row[5]).strip()
                if sub_category and cat.lower() != str(sub_category).lower(): continue
                a, b = norm(desc), norm(details)
                ratio = SequenceMatcher(None, a, b).ratio()
                ta, tb = set(a.split()), set(b.split())
                overlap = len(ta & tb) / max(1, len(ta | tb))
                score = 1.0 if a == b else max(ratio, overlap, 0.94 if a and b and (a in b or b in a) else 0)
                if score >= 0.58:
                    out.append((score, {"reference": txn or f"ROW-{sr}", "txn_id": txn, "sheet_row": sr, "date": str(row[1]).strip(), "amount": amt, "category": cat, "details": details}))
            return sorted(out, key=lambda x: x[0], reverse=True)

        # Duplicate protection happens before Ledger approval. A credible existing
        # Charity record requires explicit confirmation; nothing new is created.
        if is_charity and not confirm_charity_ref:
            matches = charity_candidates()
            if matches:
                score, m = matches[0]
                return jsonify({"status": "charity_match_found", "requires_confirmation": True, "match": {**m, "confidence": "high" if score >= .82 else "medium"}}), 409

        charity_ref = confirm_charity_ref if is_charity else None
        charity_created = False
        if is_charity and not charity_ref:
            if not sub_category:
                return jsonify({"error": "Charity sub category is required"}), 400
            charity_date = p.get("date_performed") or datetime.date.today().isoformat()
            txn_id, new_row = append_entry(charity_date, amount, sub_category, desc, raw_message=f"Ledger approval #{pending_id}", input_type="ledger")
            charity_ref = txn_id or (f"ROW-{new_row}" if new_row else None)
            if not charity_ref:
                return jsonify({"error": "Charity transaction saved but no transaction reference was returned"}), 500
            charity_created = True

        entry_payload = {
            "person_id": p["person_id"], "book_id": p["book_id"], "row_index": sheet_row,
            "debit_desc": debit_desc, "debit_amount": debit_amount, "credit_desc": credit_desc,
            "credit_amount": credit_amt, "balance": balance, "first_synced_at": now, "last_synced_at": now,
            "credit_category": category if credit_desc else None, "debit_category": category if debit_desc else None,
            "credit_sub_type": sub_category if credit_desc and is_charity else None,
            "debit_sub_type": sub_category if debit_desc and is_charity else None,
            "charity_status": "added" if is_charity else "none",
            "charity_txn_id": charity_ref if is_charity else None,
            "charity_decided_at": now if is_charity else None,
        }
        entry_r = requests.post(f"{SUPABASE_URL}/rest/v1/ledger_entries", headers={**SB_HEADERS, "Prefer": "return=representation"}, json=entry_payload)
        if not entry_r.ok:
            return jsonify({"error": f"Failed to create ledger entry: {entry_r.text}"}), 500
        new_entry_id = (entry_r.json() or [{}])[0].get("id")

        requests.patch(f"{SUPABASE_URL}/rest/v1/ledger_pending_entries?id=eq.{pending_id}", headers={**SB_HEADERS, "Prefer": "return=minimal"}, json={"status":"matched","matched_at":now,"matched_entry_id":new_entry_id,"matched_sheet_row":sheet_row,"matched_by":"manual"})
        suggested_manual_id = p.get("suggested_manual_id")
        if suggested_manual_id:
            requests.patch(f"{SUPABASE_URL}/rest/v1/ledger_pending_entries?id=eq.{suggested_manual_id}", headers={**SB_HEADERS, "Prefer": "return=minimal"}, json={"status":"matched","matched_at":now,"matched_entry_id":new_entry_id,"matched_sheet_row":sheet_row,"matched_by":"auto"})

        return jsonify({"status":"ok","ledger_entry_id":new_entry_id,"charity": ({"reference":charity_ref,"txn_id":charity_ref if str(charity_ref).startswith("TXN-") else None,"created":charity_created} if is_charity else None)})
    except Exception as e:
        logger.exception("Ledger pending approval failed")
        return jsonify({"error": str(e)}), 500


@flask_app.route("/api/ledger/pending/<int:pending_id>/dismiss", methods=["POST"])
def api_ledger_pending_dismiss(pending_id):
    """Dismiss a sync pending entry — won't appear again."""
    import datetime
    try:
        now = datetime.datetime.utcnow().isoformat() + "Z"
        r = requests.patch(
            f"{SUPABASE_URL}/rest/v1/ledger_pending_entries?id=eq.{pending_id}",
            headers={**SB_HEADERS, "Prefer": "return=minimal"},
            json={"status": "dismissed", "dismissed_at": now}
        )
        if r.ok:
            return jsonify({"status": "ok"}), 200
        return jsonify({"error": r.text}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@flask_app.route("/api/ledger/pending/<int:pending_id>/match/<int:entry_id>", methods=["POST"])
def api_ledger_pending_match(pending_id, entry_id):
    """Manually match a manual pending entry to an existing ledger_entries row."""
    import datetime
    try:
        now = datetime.datetime.utcnow().isoformat() + "Z"
        # Fetch the ledger entry to get its row_index
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/ledger_entries?id=eq.{entry_id}&select=row_index",
            headers=SB_HEADERS
        )
        entry = (r.json() or [{}])[0]
        sheet_row = entry.get("row_index")
        r2 = requests.patch(
            f"{SUPABASE_URL}/rest/v1/ledger_pending_entries?id=eq.{pending_id}",
            headers={**SB_HEADERS, "Prefer": "return=minimal"},
            json={
                "status":            "matched",
                "matched_at":        now,
                "matched_entry_id":  entry_id,
                "matched_sheet_row": sheet_row,
                "matched_by":        "manual",
            }
        )
        if r2.ok:
            return jsonify({"status": "ok"}), 200
        return jsonify({"error": r2.text}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@flask_app.route("/api/ledger/pending/<int:pending_id>/delete", methods=["POST", "DELETE"])
def api_ledger_pending_delete(pending_id):
    """Delete a manual pending entry added by mistake."""
    try:
        r = requests.delete(
            f"{SUPABASE_URL}/rest/v1/ledger_pending_entries?id=eq.{pending_id}",
            headers={**SB_HEADERS, "Prefer": "return=minimal"}
        )
        if r.ok:
            return jsonify({"status": "ok"}), 200
        return jsonify({"error": r.text}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@flask_app.route("/api/ledger/sync", methods=["POST", "GET"])
def api_ledger_sync():
    """Sync all active PKR ledger books from Google Sheets.
    Called by Railway cron every 5 days: POST /api/ledger/sync
    Can also be triggered manually from the app or via GET for testing.
    """
    try:
        # Fetch all active people with a sheet_id
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/ledger_people?active=eq.true&sheet_id=not.is.null",
            headers=SB_HEADERS
        )
        people = r.json() if r.ok else []

        total_added = total_changed = total_errors = 0
        results = []

        for person in people:
            # Fetch their books
            rb = requests.get(
                f"{SUPABASE_URL}/rest/v1/ledger_books?person_id=eq.{person['id']}&order=sort_order",
                headers=SB_HEADERS
            )
            books = rb.json() if rb.ok else []

            for book in books:
                # Sync all books — both PKR and AED
                try:
                    added, already_known, errors, sync_log_id = _sync_ledger_book(
                        person_id=person["id"],
                        book_id=book["id"],
                        sheet_id=person["sheet_id"],
                        sheet_tab=book.get("sheet_tab", "Sheet1"),
                        currency=book.get("currency", "PKR")
                    )
                    total_added += added
                    total_changed += already_known
                    total_errors += errors
                    results.append({
                        "person": person["display_name"],
                        "book": book["label"],
                        "added_to_pending": added,
                        "already_known": already_known,
                        "errors": errors,
                        "sync_log_id": sync_log_id,
                    })
                except Exception as e:
                    logger.error(f"Ledger sync failed for {person['display_name']}: {e}")
                    results.append({
                        "person": person["display_name"],
                        "book": book.get("label"),
                        "error": str(e)
                    })

        return jsonify({
            "status": "ok",
            "total_added": total_added,
            "total_changed": total_changed,
            "total_errors": total_errors,
            "results": results
        })

    except Exception as e:
        logger.error(f"Ledger sync error: {e}")
        return jsonify({"error": str(e)}), 500


@flask_app.route("/api/ledger/clear-new/<int:person_id>", methods=["POST"])
def api_ledger_clear_new(person_id):
    """Mark all is_new=true entries for a person as seen (is_new=false).
    Called by the frontend after the user has viewed the new entries.
    """
    try:
        r = requests.patch(
            f"{SUPABASE_URL}/rest/v1/ledger_entries?person_id=eq.{person_id}&is_new=eq.true",
            headers={**SB_HEADERS, "Prefer": "return=minimal"},
            json={"is_new": False}
        )
        if r.ok:
            return jsonify({"status": "ok"})
        return jsonify({"error": r.text}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def run_flask():
    port=int(os.environ.get("PORT",8080))
    flask_app.run(host="0.0.0.0",port=port,debug=False,use_reloader=False)

def _run_ledger_sync_job():
    """Background job — runs ledger sync every 5 days automatically."""
    logger.info("Scheduled ledger sync starting...")
    try:
        with flask_app.app_context() if hasattr(flask_app, 'app_context') else __import__('contextlib').nullcontext():
            r = requests.get(f"http://localhost:{int(os.environ.get('PORT', 8080))}/api/ledger/sync", timeout=60)
            logger.info(f"Scheduled ledger sync complete: {r.text[:200]}")
    except Exception as e:
        logger.error(f"Scheduled ledger sync failed: {e}")


def main():
    # ── Ledger auto-sync every 5 days ──────────────────────────────────────────
    # Runs inside the app — no Railway cron or manual triggers needed.
    # Waits 60s after startup for Flask to be ready, then syncs every 5 days.
    try:
        import datetime
        from apscheduler.schedulers.background import BackgroundScheduler
        scheduler = BackgroundScheduler()
        scheduler.add_job(
            _run_ledger_sync_job,
            trigger='interval',
            days=1,
            id='ledger_sync',
            replace_existing=True,
            next_run_time=datetime.datetime.now() + datetime.timedelta(seconds=60),
        )
        scheduler.start()
        logger.info("Ledger auto-sync scheduler started — first run in 60s, then every 1 day")
    except ImportError:
        logger.warning("APScheduler not installed — ledger auto-sync disabled. Add apscheduler to requirements.txt")

    # Telegram bot service is no longer used — hidden/disabled by default.
    # Only starts if TELEGRAM_TOKEN is explicitly set in the environment.
    if TELEGRAM_TOKEN:
        flask_thread = threading.Thread(target=run_flask, daemon=True)
        flask_thread.start()
        logger.info("Flask API started")

        app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
        app.add_handler(CommandHandler("start", start))
        app.add_handler(CommandHandler("balances", balances_cmd))
        app.add_handler(MessageHandler(filters.VOICE, handle_voice))
        app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
        logger.info("Telegram bot started...")
        app.run_polling()
    else:
        logger.info("TELEGRAM_TOKEN not set — Telegram bot disabled, running Flask API + scheduler only")
        run_flask()  # blocking — keeps the process alive; scheduler already running in its own background thread

if __name__ == "__main__":
    main()



