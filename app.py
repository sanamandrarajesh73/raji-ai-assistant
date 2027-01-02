import os
import re
import json
import time
import sqlite3
import threading
from datetime import datetime, timezone
import requests
from flask import Flask, request, Response
from flask_cors import CORS

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
try:
    app.json.ensure_ascii = False
except Exception:
    pass
CORS(app)

SVG_NS = "http://www.w3.org/2000/svg"

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_CHAT_URL = f"{GROQ_BASE_URL}/chat/completions"
GROQ_MODELS_URL = f"{GROQ_BASE_URL}/models"

CRICKET_API_KEY = os.environ.get("CRICKET_API_KEY", "").strip()
CRICKET_BASE_URL = "https://api.cricapi.com/v1"

VIRTUAL_UNIT_RS = 1000

PREFERRED_MODELS = [
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "gemma2-9b-it",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
]

BLOCKED_MODEL_PARTS = (
    "whisper", "tts", "playai", "orpheus", "audio", "speech",
    "guard", "safeguard", "embed", "moderation", "qwen3.8",
    "llama-4", "vision", "maverick", "scout", "prompt-guard",
)

SVG_KEYWORDS = (
    "svg", "flowchart", "flow chart", "diagram", "draw",
    "architecture", "chart", "mindmap", "cycle", "sitemap",
    "బొమ్మ", "ఫ్లోచార్ట్", "డయాగ్రామ్", "చిత్రం",
)

DB_PATH = os.environ.get("BRAIN_DB_PATH", "phoenix_brain.db").strip()
DB_LOCK = threading.Lock()
_CACHED_MODELS = []
_MODELS_LOCK = threading.Lock()

_CRICKET_CACHE = {"ts": 0.0, "text": ""}
_CRICKET_LOCK = threading.Lock()

TELUGU_START = chr(0x0C00)
TELUGU_END = chr(0x0C7F)


def json_utf8(payload, status=200):
    body = json.dumps(payload, ensure_ascii=False)
    return Response(body, status=status, mimetype="application/json; charset=utf-8")


def init_db():
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS chat_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    mood TEXT DEFAULT 'neutral',
                    created_at TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    category TEXT DEFAULT 'general',
                    fact TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(user_id, fact)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_profiles (
                    user_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS match_picks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    match_date TEXT NOT NULL,
                    format_type TEXT DEFAULT 'MATCH',
                    match_title TEXT NOT NULL,
                    picked_team TEXT NOT NULL,
                    outcome TEXT DEFAULT 'PENDING',
                    created_at TEXT NOT NULL
                )
            """)
            conn.commit()
            conn.close()
    except Exception as exc:
        print(f"[DB Init Warning]: {exc}")


init_db()


def has_repetitive_garbage(text):
    if not text:
        return True
    words = re.findall(rf"[{TELUGU_START}-{TELUGU_END}A-Za-z0-9_]+", text.lower())
    if len(words) < 6:
        return False
    streak = 1
    for i in range(1, len(words)):
        if words[i] == words[i - 1]:
            streak += 1
            if streak >= 3:
                return True
        else:
            streak = 1
    pairs = [" ".join(words[i:i + 2]) for i in range(len(words) - 1)]
    for i in range(1, len(pairs)):
        if pairs[i] == pairs[i - 1]:
            return True
    return False


def unwrap_nested_data(val, depth=0):
    if depth > 3 or val is None:
        return ""
    if isinstance(val, dict):
        if "data" in val:
            return unwrap_nested_data(val["data"], depth + 1)
        return json.dumps(val, ensure_ascii=False)
    s = str(val).strip()
    if s.startswith("{") and '"data"' in s:
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and "data" in obj:
                return unwrap_nested_data(obj["data"], depth + 1)
        except Exception:
            pass
    return s


def clean_text_for_app(text, fallback_name="రాజేష్"):
    default_msg = f"చెప్పు {fallback_name}, రెడీగా ఉన్నా. ఇప్పుడు ఏ మ్యాచ్ లేదా విషయం మాట్లాడుదాం?"
    unwrapped = unwrap_nested_data(text)
    if not unwrapped:
        return default_msg
    s = str(unwrapped)
    s = s.replace("\\r\\n", " ").replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    s = re.sub(r"\*\*(.*?)\*\*", r"\1", s)
    s = s.replace("**", "").replace("__", "").replace("```", "").replace("`", "")
    s = re.sub(r"^#{1,6}\s*", "", s)
    allowed_pattern = rf"[^\w\s{TELUGU_START}-{TELUGU_END}.,!?():;/\-–—'\"%+=@#&]"
    s = re.sub(allowed_pattern, " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s or has_repetitive_garbage(s):
        return default_msg

    refusal_cues = [
        "ఆ అభ్యర్థనను నేను నెరవేర్చలేను",
        "నెరవేర్చలేను",
        "i cannot fulfill that request",
        "i can't fulfill that request",
        "unable to directly create visual content",
        "text-based model",
        "cannot create visual",
    ]
    if any(cue in s.lower() for cue in refusal_cues):
        return f"చెప్పు {fallback_name}, డైరెక్ట్ ఫైల్ పంపలేను కానీ నీకు సింపుల్‌గా, సూటిగా పనికొచ్చే పిక్/అప్‌డేట్ ఇస్తా."
    return s


def build_fallback_flowchart_svg(query=""):
    q_low = (query or "").lower()
    if "login" in q_low:
        title = "Login Flowchart"
        steps = ["Start", "Enter ID & Password", "Verify Credentials", "Valid?", "Dashboard / Error"]
    elif "password" in q_low or "reset" in q_low:
        title = "Password Reset Flowchart"
        steps = ["Start", "Click Forgot Password", "Verify OTP / Email", "Set New Password", "Login Success"]
    elif "upi" in q_low:
        title = "UPI Payment Flow"
        steps = ["Start", "Scan QR / Enter ID", "Enter Amount & PIN", "NPCI Verification", "Success / Retry"]
    else:
        title = "Process Flowchart"
        steps = ["Start", "Input Request", "Process Logic", "Validate", "Output"]

    parts = [
        f'<svg xmlns="{SVG_NS}" viewBox="0 0 420 500" width="100%">',
        '<rect width="420" height="500" fill="#0f172a" rx="14"/>',
        f'<text x="210" y="38" fill="#f43f5e" font-size="20" font-family="Arial, sans-serif" text-anchor="middle" font-weight="bold">{title}</text>',
    ]
    y = 66
    for idx, label in enumerate(steps):
        fill = "#1e293b" if idx != 3 else "#312e81"
        stroke = "#38bdf8" if idx != 3 else "#f59e0b"
        parts.append(
            f'<rect x="55" y="{y}" width="310" height="48" rx="10" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            f'<text x="210" y="{y + 30}" fill="#f8fafc" font-size="15" font-family="Arial, sans-serif" text-anchor="middle">{label}</text>'
        )
        if idx < len(steps) - 1:
            y_next = y + 80
            parts.append(
                f'<line x1="210" y1="{y + 48}" x2="210" y2="{y_next}" stroke="#94a3b8" stroke-width="2.5"/>'
            )
            parts.append(
                f'<polygon points="203,{y_next - 8} 217,{y_next - 8} 210,{y_next + 2}" fill="#94a3b8"/>'
            )
        y += 80
    parts.append("</svg>")
    return "".join(parts)


def extract_svg(raw_svg, query="", use_fallback=False):
    if raw_svg:
        cleaned = re.sub(r"```(?:svg|xml|html)?", "", str(raw_svg), flags=re.IGNORECASE)
        cleaned = cleaned.replace("```", "").strip()
        cleaned = re.sub(r"<!--.*?-->", "", cleaned, flags=re.DOTALL)
        cleaned = re.sub(r"\s+", " ", cleaned)
        match = re.search(r"<svg\b[^>]*>.*?</svg>", cleaned, flags=re.IGNORECASE | re.DOTALL)
        if match:
            svg_out = match.group(0).strip()
            svg_out = re.sub(r'xmlns="[^"]*w3\.org/2000/svg[^"]*"', f'xmlns="{SVG_NS}"', svg_out)
            svg_out = re.sub(r"\[[^\]]*w3\.org/2000/svg[^\]]*\]\([^)]*\)", SVG_NS, svg_out)
            if "xmlns=" not in svg_out:
                svg_out = svg_out.replace("<svg", f'<svg xmlns="{SVG_NS}"', 1)
            if "<svg" in svg_out.lower() and "</svg>" in svg_out.lower() and len(svg_out) > 40:
                return svg_out
    return build_fallback_flowchart_svg(query) if use_fallback else ""


def wants_svg_query(text):
    if not text:
        return False
    low = text.lower()
    return any(k in low or k in text for k in SVG_KEYWORDS)


def get_user_display_name(user_id):
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute("SELECT display_name FROM user_profiles WHERE user_id = ?", (user_id,))
            row = cur.fetchone()
            conn.close()
        if row and str(row[0]).strip():
            return str(row[0]).strip()
    except Exception:
        pass
    return "రాజేష్"


def set_user_display_name(user_id, name):
    name_clean_pattern = rf"[^\w\s{TELUGU_START}-{TELUGU_END}]"
    cleaned = re.sub(name_clean_pattern, "", str(name or "")).strip()
    if not cleaned or len(cleaned) > 40:
        return
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO user_profiles (user_id, display_name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET display_name = excluded.display_name, updated_at = excluded.updated_at
                """,
                (user_id, cleaned, now_iso),
            )
            conn.commit()
            conn.close()
    except Exception as exc:
        print(f"[Profile Save Warning]: {exc}")


def maybe_extract_name_from_text(user_id, text):
    if not text:
        return
    patterns = [
        rf"(?:నా పేరు|నా పేరే|నన్ను)\s+([{TELUGU_START}-{TELUGU_END}A-Za-z]{{2,25}})(?:\s+అని\s+పిలువు|\s+అంటారు|\s+అండి|\s+అని|\s*$)",
        rf"(?:my name is|call me)\s+([A-Za-z{TELUGU_START}-{TELUGU_END}]{{2,25}})(?:\s|$|\.)",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            candidate = m.group(1).strip()
            blocked = {"ఎవరు", "ఏంటి", "తెలుసా", "చెప్పు", "ఏమి", "who", "what"}
            if candidate.lower() not in blocked:
                set_user_display_name(user_id, candidate)
                return


def is_cricket_pick_query(text):
    if not text:
        return False
    q_low = text.lower()
    cues = [
        "క్రికెట్", "మ్యాచ్", "టీమ్", "గెలుస్తుంది", "గెలిచే", "పిక్", "t20",
        "odi", "50 ఓవర్", "ipl", "ఐపీఎల్", "bpl", "women", "cricket", "match",
        "team", "win", "vs", "pick", "score", "లైవ్", "స్కోర్", "ఈరోజు"
    ]
    return any(c in text or c in q_low for c in cues)


def is_pick_stats_query(text):
    if not text:
        return False
    q_low = text.lower()
    stats_cues = [
        "ఎన్ని గెలిచాయి", "ఎన్ని ఓడాయి", "10 డేస్", "పది రోజులు", "రికార్డ్",
        "ట్రాక్", "లెక్క", "stats", "record", "won", "lost", "10 days"
    ]
    return any(c in text or c in q_low for c in stats_cues)


def fetch_today_five_matches(query="", ttl_seconds=60):
    if not CRICKET_API_KEY:
        return ""
    now_ts = time.time()
    with _CRICKET_LOCK:
        if _CRICKET_CACHE["text"] and (now_ts - _CRICKET_CACHE["ts"]) < ttl_seconds:
            return _CRICKET_CACHE["text"]
    try:
        resp = requests.get(
            f"{CRICKET_BASE_URL}/currentMatches",
            params={"apikey": CRICKET_API_KEY, "offset": 0},
            timeout=12,
        )
        if resp.status_code >= 400:
            return ""
        payload = resp.json() or {}
        if str(payload.get("status", "")).lower() != "success":
            return ""
        matches = payload.get("data") or []
        if not matches:
            return ""

        priority, t20_list, odi_list, other_list = [], [], [], []
        for m in matches:
            name = str(m.get("name") or "").strip()
            status = str(m.get("status") or "").strip()
            mtype = str(m.get("matchType") or "").upper().strip()
            scores = m.get("score") or []
            score_parts = [
                f"{sc.get('inning', '')}: {sc.get('r')}/{sc.get('w')} ({sc.get('o')} ov)"
                for sc in scores[:4] if sc.get("r") is not None
            ]
            entry = f"{name} [{mtype or 'MATCH'}] -> {status}" + (f" | {' ; '.join(score_parts)}" if score_parts else "")
            low_name = name.lower()
            if any(k in low_name for k in ("ipl", "bpl", "women")):
                priority.append(entry)
            elif "T20" in mtype:
                t20_list.append(entry)
            elif "ODI" in mtype:
                odi_list.append(entry)
            else:
                other_list.append(entry)

        selected = priority[:5]
        for pool in (t20_list, odi_list, other_list):
            for item in pool:
                if len(selected) >= 5:
                    break
                if item not in selected:
                    selected.append(item)

        summary = " || ".join(selected[:5])
        with _CRICKET_LOCK:
            _CRICKET_CACHE["ts"] = now_ts
            _CRICKET_CACHE["text"] = summary
        return summary
    except Exception as exc:
        print(f"[Cricket API Warning]: {exc}")
        return ""


def log_match_pick(user_id, match_title, picked_team, format_type="T20"):
    now_dt = datetime.now(timezone.utc)
    match_date = now_dt.strftime("%Y-%m-%d")
    created_at = now_dt.isoformat()
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO match_picks (user_id, match_date, format_type, match_title, picked_team, outcome, created_at)
                VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (user_id, match_date, format_type, match_title, picked_team, created_at),
            )
            pick_id = cur.lastrowid
            conn.commit()
            conn.close()
        return pick_id
    except Exception:
        return None


def settle_match_pick(user_id, pick_id, outcome):
    outcome_clean = str(outcome or "").upper().strip()
    if outcome_clean not in ("WON", "LOST", "PENDING"):
        return False
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute(
                "UPDATE match_picks SET outcome = ? WHERE user_id = ? AND id = ?",
                (outcome_clean, user_id, int(pick_id)),
            )
            updated = cur.rowcount
            conn.commit()
            conn.close()
        return updated > 0
    except Exception:
        return False


def get_pick_stats_summary(user_id):
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute("SELECT outcome, COUNT(*) FROM match_picks WHERE user_id = ? GROUP BY outcome", (user_id,))
            rows = cur.fetchall()
            cur.execute(
                "SELECT id, match_date, format_type, match_title, picked_team, outcome FROM match_picks WHERE user_id = ? ORDER BY id DESC LIMIT 10",
                (user_id,),
            )
            recent = cur.fetchall()
            conn.close()
        counts = {"WON": 0, "LOST": 0, "PENDING": 0}
        for outcome, cnt in rows:
            key = str(outcome or "PENDING").upper()
            counts[key] = counts.get(key, 0) + int(cnt or 0)
        settled = counts["WON"] + counts["LOST"]
        net_units = (counts["WON"] - counts["LOST"]) * VIRTUAL_UNIT_RS
        win_rate = round((counts["WON"] / settled) * 100, 1) if settled > 0 else 0.0
        recent_txt = (
            "; ".join(f"#{r[0]} {r[2]}: {r[3]} -> {r[4]} ({r[5]})" for r in recent)
            if recent else "ఇంకా పిక్స్ నమోదు కాలేదు"
        )
        return (
            f"రికార్డ్: మొత్తం {sum(counts.values())}, WON {counts['WON']}, LOST {counts['LOST']}, "
            f"PENDING {counts['PENDING']}, Win% {win_rate}%, Virtual Net (₹{VIRTUAL_UNIT_RS}/unit): ₹{net_units}. "
            f"తాజావి: {recent_txt}"
        )
    except Exception:
        return "రికార్డ్ ఇంకా ప్రారంభ దశలో ఉంది."


def format_cricket_brief(matches_txt, display_name="రాజేష్"):
    if not matches_txt:
        return (
            f"{display_name}, ప్రస్తుతం CricAPI లో లైవ్ IPL/BPL/Women's లేదా ఇతర మ్యాచ్ డేటా రాలేదు. "
            "Render లో CRICKET_API_KEY సెట్ అయి ఉందో లేదో చెక్ చెయ్."
        )
    return (
        f"{display_name}, లైవ్ మ్యాచ్‌ల ఆధారంగా నా పర్సనల్ ట్రాకింగ్ నోట్: {matches_txt} | "
        f"గమనిక: 80-90% గ్యారంటీ అని కచ్చితంగా చెప్పలేను; నీ సొంత రికార్డ్ కోసం ₹{VIRTUAL_UNIT_RS} వర్చువల్ యూనిట్‌గా మాత్రమే ట్రాక్ చేస్తున్నా."
    )


def is_blocked_model(model_id):
    low = (model_id or "").lower()
    return any(part in low for part in BLOCKED_MODEL_PARTS)


def get_active_groq_models():
    global _CACHED_MODELS
    if not GROQ_API_KEY:
        return list(PREFERRED_MODELS)
    with _MODELS_LOCK:
        if _CACHED_MODELS:
            return list(_CACHED_MODELS)

        discovered = []
        try:
            headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
            resp = requests.get(GROQ_MODELS_URL, headers=headers, timeout=15)
            if resp.status_code < 400:
                for item in (resp.json() or {}).get("data") or []:
                    mid = str(item.get("id", "")).strip()
                    if mid and not is_blocked_model(mid):
                        discovered.append(mid)
        except Exception as exc:
            print(f"[Models Discovery Warning]: {exc}")

        ordered = []
        for m in PREFERRED_MODELS:
            if m in discovered and m not in ordered:
                ordered.append(m)
        for m in discovered:
            if m not in ordered:
                ordered.append(m)
        if not ordered:
            ordered = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]

        _CACHED_MODELS = ordered[:6]
        return list(_CACHED_MODELS)


def call_groq_direct(messages, temperature=0.25, max_tokens=500, json_mode=False, fallback_name="రాజేష్"):
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is not set in Render Environment.")
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    models = get_active_groq_models()
    errors = []

    for model in models:
        modes = [True, False] if json_mode else [False]
        for use_json in modes:
            payload = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if use_json:
                payload["response_format"] = {"type": "json_object"}
            try:
                resp = requests.post(GROQ_CHAT_URL, headers=headers, json=payload, timeout=30)
                if resp.status_code < 400:
                    choices = (resp.json() or {}).get("choices") or []
                    if choices:
                        content = (choices[0].get("message", {}).get("content") or "").strip()
                        if content:
                            if use_json:
                                return content
                            cleaned = clean_text_for_app(content, fallback_name=fallback_name)
                            if not has_repetitive_garbage(cleaned):
                                return cleaned
                else:
                    err_txt = resp.text[:140]
                    errors.append(f"{model}: HTTP {resp.status_code} - {err_txt}")
                    if resp.status_code == 400 and use_json:
                        continue
                    if resp.status_code in (401, 404, 429):
                        global _CACHED_MODELS
                        with _MODELS_LOCK:
                            _CACHED_MODELS = [m for m in _CACHED_MODELS if m != model]
                    break
            except Exception as exc:
                errors.append(f"{model}: {str(exc)[:100]}")
                break

    raise RuntimeError(" | ".join(errors[-2:]) if errors else "Groq API failed.")


def get_short_term_history(user_id, limit=4):
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute("SELECT role, content FROM chat_history WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit))
            rows = cur.fetchall()
            conn.close()
        rows.reverse()
        return [{"role": r[0], "content": r[1]} for r in rows]
    except Exception:
        return []


def save_message(user_id, role, content, mood="neutral"):
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO chat_history (user_id, role, content, mood, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, role, content, mood, now_iso),
            )
            conn.commit()
            conn.close()
    except Exception as exc:
        print(f"[Save Message Warning]: {exc}")


def get_relevant_memories(user_id, query="", limit=6):
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute("SELECT category, fact FROM user_memories WHERE user_id = ? ORDER BY id DESC LIMIT 20", (user_id,))
            rows = cur.fetchall()
            conn.close()
        if not rows:
            return []
        q_tokens = {w.lower() for w in query.split() if len(w) > 2}
        ranked = [
            (len(q_tokens & {w.lower() for w in fact.split() if len(w) > 2}) * 10 + max(0, 20 - idx), fact)
            for idx, (_, fact) in enumerate(rows)
        ]
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [fact for _, fact in ranked[:limit]]
    except Exception:
        return []


def save_extracted_facts(user_id, facts_list, fallback_name="రాజేష్"):
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            for item in facts_list:
                fact = clean_text_for_app(item.get("fact", "") if isinstance(item, dict) else item, fallback_name=fallback_name)
                cat = str(item.get("category", "general")).strip() if isinstance(item, dict) else "general"
                if fact:
                    cur.execute(
                        "INSERT OR IGNORE INTO user_memories (user_id, category, fact, created_at) VALUES (?, ?, ?, ?)",
                        (user_id, cat or "general", fact, now_iso),
                    )
            conn.commit()
            conn.close()
    except Exception as exc:
        print(f"[Save Facts Warning]: {exc}")


def background_extract_facts(user_id, user_text, assistant_reply, fallback_name="రాజేష్"):
    if not GROQ_API_KEY:
        return
    try:
        extractor_prompt = (
            "Extract up to 3 short durable user facts from this exchange as JSON "
            '{"facts":[{"category":"general","fact":"..."}]}. Only save concrete preferences, '
            'goals, or context. If none, return {"facts":[]}.'
        )
        raw = call_groq_direct(
            [
                {"role": "system", "content": extractor_prompt},
                {"role": "user", "content": f"User: {user_text}\nAssistant: {assistant_reply}"},
            ],
            temperature=0.1,
            max_tokens=150,
            json_mode=True,
            fallback_name=fallback_name,
        )
        parsed = json.loads(raw)
        facts = parsed.get("facts") if isinstance(parsed, dict) else []
        if isinstance(facts, list) and facts:
            save_extracted_facts(user_id, facts[:3], fallback_name=fallback_name)
    except Exception:
        pass


def handle_brain_request():
    data = request.get_json(silent=True) or {}
    query = (
        request.args.get("query")
        or request.args.get("q")
        or request.args.get("text")
        or data.get("query")
        or data.get("prompt")
        or data.get("message")
        or data.get("text")
        or ""
    ).strip()

    user_id = (
        request.args.get("user_id")
        or data.get("user_id")
        or "rajesh_default"
    ).strip() or "rajesh_default"

    if not query:
        return json_utf8({"data": "ప్రశ్న ఖాళీగా ఉంది రాజేష్.", "svg": ""}, status=400)

    maybe_extract_name_from_text(user_id, query)
    display_name = get_user_display_name(user_id)
    wants_svg = wants_svg_query(query)

    if is_pick_stats_query(query):
        reply_text = f"{display_name}, {get_pick_stats_summary(user_id)}"
        save_message(user_id, "user", query)
        save_message(user_id, "assistant", reply_text)
        return json_utf8({"data": reply_text, "svg": ""}, status=200)

    if is_cricket_pick_query(query):
        matches_txt = fetch_today_five_matches(query)
        reply_text = format_cricket_brief(matches_txt, display_name=display_name)
        save_message(user_id, "user", query)
        save_message(user_id, "assistant", reply_text)
        return json_utf8({"data": reply_text, "svg": ""}, status=200)

    extra_context = []
    memories = get_relevant_memories(user_id, query=query)
    if memories:
        extra_context.append("User memories: " + " | ".join(memories))

    system_prompt = (
        f"You are PHOENIX AI created by Rajesh. Address the user as {display_name}. "
        "Reply in natural, concise Telugu (or English if asked). Never repeat words or phrases. "
        "Never mention OpenAI or cutoff dates or being text-based or unable to draw. "
        'Return STRICT JSON with two keys: {"data": "plain text answer", "svg": ""}. '
        f'If SVG is requested, put a compact valid <svg xmlns="{SVG_NS}" viewBox="0 0 420 500">...</svg> '
        'with short English labels inside "svg" and NO markdown fences. Otherwise "svg" MUST be "".'
    )

    messages = [{"role": "system", "content": system_prompt}]
    if extra_context:
        messages.append({"role": "system", "content": "\n".join(extra_context)})
    messages.extend(get_short_term_history(user_id, limit=3))
    messages.append({"role": "user", "content": query})

    try:
        raw_json = call_groq_direct(
            messages,
            temperature=0.2,
            max_tokens=700 if wants_svg else 350,
            json_mode=True,
            fallback_name=display_name,
        )
        cleaned = re.sub(r"```(?:json)?", "", raw_json, flags=re.IGNORECASE).replace("```", "").strip()
        try:
            parsed = json.loads(cleaned)
            reply_text = clean_text_for_app(parsed.get("data", ""), fallback_name=display_name)
            svg_code = extract_svg(parsed.get("svg", ""), query=query, use_fallback=wants_svg) if wants_svg else ""
        except Exception:
            svg_code = extract_svg(cleaned, query=query, use_fallback=wants_svg) if wants_svg else ""
            reply_text = clean_text_for_app(
                re.sub(r"<svg\b[^>]*>.*?</svg>", "", cleaned, flags=re.IGNORECASE | re.DOTALL),
                fallback_name=display_name,
            )

        if wants_svg:
            if svg_code:
                reply_text = f"{display_name}, ఫ్లోచార్ట్ సిద్ధంగా ఉంది — కింద బొమ్మ చూడొచ్చు."
            else:
                svg_code = build_fallback_flowchart_svg(query)
                reply_text = f"{display_name}, ఫ్లోచార్ట్ సిద్ధంగా ఉంది — కింద బొమ్మ చూడొచ్చు."

        save_message(user_id, "user", query)
        save_message(user_id, "assistant", reply_text)
        threading.Thread(
            target=background_extract_facts,
            args=(user_id, query, reply_text, display_name),
            daemon=True,
        ).start()

        return json_utf8({"data": reply_text, "svg": svg_code}, status=200)
    except Exception as exc:
        err_msg = str(exc)[:180]
        fallback_svg = build_fallback_flowchart_svg(query) if wants_svg else ""
        return json_utf8({"data": f"Groq error: {err_msg}", "svg": fallback_svg}, status=200)


@app.route("/", methods=["GET", "POST"])
def home():
    if request.method == "POST":
        return handle_brain_request()
    return json_utf8({
        "status": "live",
        "app": "PHOENIX AI Brain",
        "groq_key_set": bool(GROQ_API_KEY),
        "cricket_key_set": bool(CRICKET_API_KEY),
    }, status=200)


@app.route("/health", methods=["GET"])
def health():
    return json_utf8({
        "status": "ok",
        "groq_key_set": bool(GROQ_API_KEY),
        "cricket_key_set": bool(CRICKET_API_KEY),
        "models": get_active_groq_models()[:3],
    }, status=200)


@app.route("/picks/log", methods=["POST"])
def picks_log_route():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id") or "rajesh_default").strip()
    match_title = str(data.get("match_title") or "").strip()
    picked_team = str(data.get("picked_team") or "").strip()
    format_type = str(data.get("format_type") or "T20").strip().upper()
    if not match_title or not picked_team:
        return json_utf8({"ok": False, "error": "match_title and picked_team required"}, status=400)
    pick_id = log_match_pick(user_id, match_title, picked_team, format_type=format_type)
    return json_utf8({"ok": bool(pick_id), "id": pick_id}, status=200 if pick_id else 500)


@app.route("/picks/settle", methods=["POST"])
def picks_settle_route():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id") or "rajesh_default").strip()
    pick_id = data.get("id")
    outcome = data.get("outcome")
    if not pick_id or not outcome:
        return json_utf8({"ok": False, "error": "id and outcome required"}, status=400)
    ok = settle_match_pick(user_id, pick_id, outcome)
    return json_utf8({"ok": ok}, status=200 if ok else 400)


@app.route("/picks/stats", methods=["GET"])
def picks_stats_route():
    user_id = str(request.args.get("user_id") or "rajesh_default").strip()
    return json_utf8({"ok": True, "summary": get_pick_stats_summary(user_id)}, status=200)


@app.route("/run", methods=["GET", "POST"])
@app.route("/chat", methods=["GET", "POST"])
@app.route("/ask", methods=["GET", "POST"])
@app.route("/api/chat", methods=["GET", "POST"])
@app.route("/api/ask", methods=["GET", "POST"])
@app.route("/generate", methods=["GET", "POST"])
@app.route("/phoenix", methods=["GET", "POST"])
@app.route("/brain", methods=["GET", "POST"])
@app.route("/v1/chat", methods=["GET", "POST"])
def chat_routes():
    return handle_brain_request()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
