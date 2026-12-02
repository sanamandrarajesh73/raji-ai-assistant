import os
import re
import json
import time
import sqlite3
import threading
from datetime import datetime, timezone
import requests
from flask import Flask, request, jsonify, Response
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_CHAT_URL = f"{GROQ_BASE_URL}/chat/completions"
GROQ_MODELS_URL = f"{GROQ_BASE_URL}/models"

CRICKET_API_KEY = os.environ.get("CRICKET_API_KEY", "").strip()
CRICKET_BASE_URL = "https://api.cricapi.com/v1"

PREFERRED_MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3-32b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
]

DB_PATH = os.environ.get("BRAIN_DB_PATH", "phoenix_brain.db").strip()
DB_LOCK = threading.Lock()
_CACHED_MODELS = []
_MODELS_LOCK = threading.Lock()

_CRICKET_CACHE = {"ts": 0.0, "text": ""}
_CRICKET_LOCK = threading.Lock()

TELUGU_START = chr(0x0C00)
TELUGU_END = chr(0x0C7F)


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


def clean_text_for_app(text, fallback_name="రాజేష్"):
    default_msg = f"చెప్పు {fallback_name}, రెడీగా ఉన్నా. ఇప్పుడు ఏ మ్యాచ్ లేదా విషయం మాట్లాడుదాం?"
    if not text:
        return default_msg
    s = str(text)
    s = s.replace("\\r\\n", " ").replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    s = re.sub(r"\*\*(.*?)\*\*", r"\1", s)
    s = s.replace("**", "").replace("__", "").replace("```", "").replace("`", "")
    s = re.sub(r"^#{1,6}\s*", "", s)
    allowed_pattern = rf"[^\w\s{TELUGU_START}-{TELUGU_END}.,!?():;/\-–—'\"%+=@#&]"
    s = re.sub(allowed_pattern, " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return default_msg

    refusal_cues = [
        "ఆ అభ్యర్థనను నేను నెరవేర్చలేను",
        "నెరవేర్చలేను",
        "i cannot fulfill that request",
        "i can't fulfill that request",
    ]
    if any(cue in s.lower() for cue in refusal_cues):
        return (
            f"చెప్పు {fallback_name}, డైరెక్ట్ ఫైల్ పంపలేను కానీ నీకు సింపుల్‌గా, సూటిగా పనికొచ్చే పిక్/అప్‌డేట్ ఇస్తా."
        )
    return s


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
        "odi", "50 ఓవర్", "ipl", "ఐపీఎల్", "cricket", "match", "team",
        "win", "vs", "pick", "score", "లైవ్", "స్కోర్", "ఈరోజు"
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
    """Backend లోని CRICKET_API_KEY ద్వారా ఈరోజు మ్యాచ్‌లు చూసి గరిష్టంగా 5 (3 T20 + 2 ODI) మాత్రమే తీసుకుంటుంది."""
    if not CRICKET_API_KEY:
        return ""

    now_ts = time.time()
    with _CRICKET_LOCK:
        if _CRICKET_CACHE["text"] and (now_ts - _CRICKET_CACHE["ts"]) < ttl_seconds:
            cached_txt = _CRICKET_CACHE["text"]
        else:
            cached_txt = ""

    if cached_txt:
        return cached_txt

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

        t20_list = []
        odi_list = []
        other_list = []

        for m in matches:
            name = str(m.get("name") or "").strip()
            status = str(m.get("status") or "").strip()
            mtype = str(m.get("matchType") or "").upper().strip()
            scores = m.get("score") or []
            score_parts = []
            for sc in scores[:4]:
                inn = str(sc.get("inning") or "").strip()
                r = sc.get("r")
                w = sc.get("w")
                o = sc.get("o")
                if r is not None:
                    score_parts.append(f"{inn}: {r}/{w} ({o} ov)")
            entry = f"{name} [{mtype or 'MATCH'}] -> {status}" + (f" | {' ; '.join(score_parts)}" if score_parts else "")
            if "T20" in mtype:
                t20_list.append(entry)
            elif "ODI" in mtype:
                odi_list.append(entry)
            else:
                other_list.append(entry)

        # గరిష్టంగా 5 మ్యాచ్‌లు: 3 T20 + 2 ODI (తక్కువ ఉంటే మిగిలిన వాటితో 5 పూర్తి చేస్తాం)
        selected = (t20_list[:3] + odi_list[:2])
        if len(selected) < 5:
            leftovers = [x for x in (t20_list[3:] + odi_list[2:] + other_list) if x not in selected]
            selected.extend(leftovers[: 5 - len(selected)])

        summary = " || ".join(selected[:5])

        with _CRICKET_LOCK:
            _CRICKET_CACHE["ts"] = now_ts
            _CRICKET_CACHE["text"] = summary

        return summary
    except Exception as exc:
        print(f"[Cricket API Warning]: {exc}")
        return ""


def get_pick_stats_summary(user_id, days=10):
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute(
                """
                SELECT outcome, COUNT(*) FROM match_picks
                WHERE user_id = ?
                GROUP BY outcome
                """,
                (user_id,),
            )
            rows = cur.fetchall()
            cur.execute(
                """
                SELECT match_date, format_type, match_title, picked_team, outcome
                FROM match_picks
                WHERE user_id = ?
                ORDER BY id DESC LIMIT 15
                """,
                (user_id,),
            )
            recent = cur.fetchall()
            conn.close()

        counts = {"WON": 0, "LOST": 0, "PENDING": 0}
        for outcome, cnt in rows:
            key = str(outcome or "PENDING").upper()
            counts[key] = counts.get(key, 0) + int(cnt or 0)

        recent_txt = "; ".join(
            f"{r[1]}: {r[2]} -> పిక్ {r[3]} ({r[4]})" for r in recent
        ) if recent else "ఇంకా పిక్స్ నమోదు కాలేదు"

        return (
            f"రికార్డ్: మొత్తం {sum(counts.values())}, గెలిచినవి {counts['WON']}, "
            f"ఓడినవి {counts['LOST']}, పెండింగ్ {counts['PENDING']}. తాజావి: {recent_txt}"
        )
    except Exception:
        return "రికార్డ్ ఇంకా ప్రారంభ దశలో ఉంది."


def log_match_pick(user_id, match_title, picked_team, format_type="MATCH"):
    try:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        now_iso = datetime.now(timezone.utc).isoformat()
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute(
                """
                SELECT COUNT(*) FROM match_picks
                WHERE user_id = ? AND match_date = ?
                """,
                (user_id, today_str),
            )
            day_count = int((cur.fetchone() or [0])[0])
            if day_count >= 5:
                conn.close()
                return False

            cur.execute(
                """
                INSERT INTO match_picks (user_id, match_date, format_type, match_title, picked_team, outcome, created_at)
                VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    user_id,
                    today_str,
                    (format_type or "MATCH")[:20],
                    str(match_title)[:120],
                    str(picked_team)[:80],
                    now_iso,
                ),
            )
            conn.commit()
            conn.close()
            return True
    except Exception as exc:
        print(f"[Log Pick Warning]: {exc}")
        return False


def is_multi_choice_decision(text):
    if not text:
        return False
    q_low = text.lower()
    choice_cues = [
        "ఏది మంచిది", "ఏది ఎంచుకోవాలి", "ఏది తీసుకోవాలి", "ఎలా నిర్ణయించాలి",
        "గందరగోళం", "కన్ఫ్యూజన్", "రెండు", "ఎంపిక", "ఆప్షన్", "కోర్సు",
        "పెట్టుబడి", "వ్యాపారం", "టీమ్", "నిర్ణయం", "లేదా", "గెలుస్తుందా",
        "అంచనా", " vs ", " or ", "which one", "choose", "decision",
        "confused", "invest", "course", "team", "win"
    ]
    return any(cue in text or cue in q_low for cue in choice_cues)


def is_study_or_exam_query(text):
    if not text:
        return False
    q_low = text.lower()
    study_cues = [
        "ecg", "qrs", "p wave", "t wave", "cath lab", "cardiology", "anatomy",
        "physiology", "10th", "tenth", "inter", "ఇంటర్", "పరీక్ష", "ఎగ్జామ్",
        "పాఠం", "లెసన్", "సిలబస్", "కోర్సు", "క్వశ్చన్", "ప్రశ్న", "diagram",
        "lead placement", "technician", "diploma", "exam", "study", "lesson",
        "question", "answer", "syllabus"
    ]
    return any(cue in text or cue in q_low for cue in study_cues)


def get_active_groq_models():
    global _CACHED_MODELS
    if not GROQ_API_KEY:
        return PREFERRED_MODELS

    with _MODELS_LOCK:
        if _CACHED_MODELS:
            return list(_CACHED_MODELS)

        discovered = []
        try:
            headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
            resp = requests.get(GROQ_MODELS_URL, headers=headers, timeout=15)
            if resp.status_code < 400:
                items = (resp.json() or {}).get("data") or []
                for item in items:
                    mid = str(item.get("id", "")).strip()
                    if not mid:
                        continue
                    low = mid.lower()
                    if any(skip in low for skip in ("whisper", "tts", "playai", "guard", "embed", "moderation")):
                        continue
                    discovered.append(mid)
        except Exception as exc:
            print(f"[Models Discovery Warning]: {exc}")

        ordered = []
        for pref in PREFERRED_MODELS:
            if not discovered or pref in discovered:
                if pref not in ordered:
                    ordered.append(pref)
        for mid in discovered:
            if mid not in ordered:
                ordered.append(mid)

        _CACHED_MODELS = ordered if ordered else list(PREFERRED_MODELS)
        return list(_CACHED_MODELS)


def call_groq_direct(messages, temperature=0.45, max_tokens=220, json_mode=False, fallback_name="రాజేష్"):
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is not set in Render Environment.")

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    models = get_active_groq_models()
    errors = []

    for model in models:
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        try:
            resp = requests.post(GROQ_CHAT_URL, headers=headers, json=payload, timeout=35)
            if resp.status_code < 400:
                data = resp.json()
                choices = data.get("choices") or []
                if choices:
                    content = (choices[0].get("message", {}).get("content") or "").strip()
                    if content:
                        return content if json_mode else clean_text_for_app(content, fallback_name=fallback_name)
            else:
                err_txt = resp.text[:160]
                errors.append(f"{model}: HTTP {resp.status_code} - {err_txt}")
                if resp.status_code == 404 or "does not exist" in err_txt.lower():
                    global _CACHED_MODELS
                    with _MODELS_LOCK:
                        _CACHED_MODELS = [m for m in _CACHED_MODELS if m != model]
        except Exception as exc:
            errors.append(f"{model}: {str(exc)[:150]}")

    raise RuntimeError(" | ".join(errors[-2:]) if errors else "Groq API failed.")


def get_short_term_history(user_id, limit=6):
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute(
                """
                SELECT role, content FROM chat_history
                WHERE user_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (user_id, limit),
            )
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
                """
                INSERT INTO chat_history (user_id, role, content, mood, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, role, content, mood, now_iso),
            )
            conn.commit()
            conn.close()
    except Exception as exc:
        print(f"[Save Message Warning]: {exc}")


def get_relevant_memories(user_id, query="", limit=8):
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            cur.execute(
                """
                SELECT category, fact FROM user_memories
                WHERE user_id = ?
                ORDER BY id DESC LIMIT 30
                """,
                (user_id,),
            )
            rows = cur.fetchall()
            conn.close()

        if not rows:
            return []

        query_tokens = {w.lower() for w in query.split() if len(w) > 2}
        ranked = []
        for idx, (cat, fact) in enumerate(rows):
            fact_tokens = {w.lower() for w in fact.split() if len(w) > 2}
            overlap = len(query_tokens & fact_tokens)
            score = overlap * 10 + max(0, 20 - idx)
            ranked.append((score, cat, fact))

        ranked.sort(key=lambda item: item[0], reverse=True)
        return [f"{fact}" for _, _, fact in ranked[:limit]]
    except Exception:
        return []


def save_extracted_facts(user_id, facts_list, fallback_name="రాజేష్"):
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        with DB_LOCK:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cur = conn.cursor()
            for item in facts_list:
                if isinstance(item, dict):
                    fact = clean_text_for_app(str(item.get("fact", "")), fallback_name=fallback_name)
                    category = str(item.get("category", "general")).strip() or "general"
                else:
                    fact = clean_text_for_app(str(item), fallback_name=fallback_name)
                    category = "general"

                if fact:
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO user_memories (user_id, category, fact, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (user_id, category, fact, now_iso),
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
            "యూజర్ సంభాషణ నుండి భవిష్యత్తులో గుర్తుంచుకోవాల్సిన ముఖ్యమైన విషయాలు మాత్రమే తీయండి. "
            'JSON మాత్రమే ఇవ్వండి: {"memories": [{"category": "preference|goal|project|habit|key_fact", "fact": "చిన్న వాక్యం"}]}'
        )
        raw_json = call_groq_direct(
            messages=[
                {"role": "system", "content": extractor_prompt},
                {"role": "user", "content": f"User: {user_text}\nAssistant: {assistant_reply}"},
            ],
            temperature=0.1,
            max_tokens=180,
            json_mode=True,
            fallback_name=fallback_name,
        )
        parsed = json.loads(raw_json)
        memories = parsed.get("memories")
        if isinstance(memories, list) and memories:
            save_extracted_facts(user_id, memories, fallback_name=fallback_name)
    except Exception as exc:
        print(f"[Background Extractor Warning]: {exc}")


def run_phoenix_brain(user_id, user_text, mood="neutral", current_time=None, explicit_name=""):
    if not current_time:
        current_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    if explicit_name:
        set_user_display_name(user_id, explicit_name)
    maybe_extract_name_from_text(user_id, user_text)
    user_name = get_user_display_name(user_id)

    q_low = user_text.lower()
    is_heart_query = any(k in user_text for k in ("హాట్", "హార్ట్", "గుండె")) or ("heart" in q_low)
    is_draw_query = any(k in user_text for k in ("సింబల్", "బొమ్మ", "గీయ", "చూపి", "డ్రాయింగ్", "వేసే")) or any(
        k in q_low for k in ("draw", "drawing", "sketch", "picture")
    )
    if is_heart_query and is_draw_query:
        reply = clean_text_for_app(
            f"దోస్తు {user_name}, పైన రెండు చిన్న ఆర్చ్‌లు, మధ్యలో చిన్న మలుపు, కింద ఒక బిందువు కలిసేలా గీస్తే నీట్ హార్ట్ రెడీ.",
            fallback_name=user_name,
        )
        save_message(user_id, "user", user_text, mood=mood)
        save_message(user_id, "assistant", reply, mood="helpful")
        return reply

    memories = get_relevant_memories(user_id, query=user_text)
    history = get_short_term_history(user_id, limit=6)
    memory_text = "\n".join(f"- {m}" for m in memories) if memories else "- ఇంకా ప్రత్యేక జ్ఞాపకాలు లేవు."

    cricket_mode = is_cricket_pick_query(user_text)
    today_five_matches = ""
    if cricket_mode:
        today_five_matches = fetch_today_five_matches(query=user_text, ttl_seconds=60)

    matches_context = ""
    if today_five_matches:
        matches_context = f"\n[ఈరోజు 5 మ్యాచ్‌లు (Backend Cricket API)]\n{today_five_matches}"

    stats_context = ""
    if is_pick_stats_query(user_text):
        stats_context = "\n[పిక్ రికార్డ్]\n" + get_pick_stats_summary(user_id, days=10)

    cricket_instructions = """
[క్రికెట్ 5-మ్యాచ్ అప్‌డేట్ నియమాలు]
1. ఈరోజు జరుగుతున్న మ్యాచ్‌లలో గరిష్టంగా 5 మ్యాచ్‌లు (3 T20 + 2 ODI) మాత్రమే చూసి సూటిగా చెప్పు; పెద్ద కథలు వద్దు.
2. [ఈరోజు 5 మ్యాచ్‌లు] డేటా ఉంటే ఆ మ్యాచ్‌ల నుండే మంచి/స్పష్టమైన టీమ్ పిక్ చెప్పండి; డేటా లేకపోతే ఉన్న సమాచారం ఆధారంగా మాత్రమే చెప్పండి, కల్పించవద్దు.
3. 100% గ్యారంటీ అని చెప్పకుండా, రిస్క్ ఉంటుందని దోస్తులా నిజాయితీగా కూడా చెప్పు.
""".strip() if cricket_mode else ""

    study_mode = is_study_or_exam_query(user_text)
    study_instructions = """
[స్టూడెంట్ అప్‌డేట్]
పెద్ద కథలు లేకుండా ఎగ్జామ్‌కు పనికొచ్చే ముఖ్యమైన పాయింట్లు సూటిగా, కట్ అవ్వకుండా చెప్పు.
""".strip() if study_mode else ""

    decision_mode = is_multi_choice_decision(user_text)
    decision_instructions = """
[నిర్ణయ అప్‌డేట్]
పెద్ద కథలు లేకుండా ప్రతి ఆప్షన్ ముఖ్యాంశం, రిస్క్, మరియు 100% గ్యారంటీ లేదనే నిజాయితీ ఫ్రెండ్లీగా చెప్పు.
""".strip() if decision_mode else ""

    system_prompt = f"""
నీవు PHOENIX యాప్‌లోని జార్విస్ (JARVIS) — {user_name} కి మంచి ఫ్రెండ్ / దోస్తు లాంటి సహాయకుడివి.
బయటి API కీలు యాప్‌లో ఉండవు; సర్వర్ బ్యాకెండ్ నుండే సమాచారం వస్తుంది. నువ్వు {user_name} తోటి ఫ్రెండ్లీగా, పెద్ద కథలు లేకుండా సూటిగా మాట్లాడాలి.

[జ్ఞాపకాలు]
{memory_text}
{matches_context}
{stats_context}

[సందర్భం]
- సమయం: {current_time}
- ఫ్రెండ్ పేరు: {user_name}

[ఫ్రెండ్లీ జార్విస్ నియమాలు]
1. {user_name} తోటి ఫ్రెండ్లీగా, దోస్తులా మాట్లాడు; పెద్ద కథలు అస్సలు వద్దు.
2. 3 నుండి 5 చిన్న పాయింట్లు లేదా వాక్యాల్లో సూటిగా అప్‌డేట్ ఇవ్వు.
3. స్టార్ గుర్తులు (**), హ్యాష్‌లు (#), ASCII బొమ్మలు వాడకు.
4. ఏ విషయంలోనూ 100% గెలుపు లేదా లాభం వస్తుందని హామీ ఇవ్వకు.

{cricket_instructions}

{study_instructions}

{decision_instructions}
""".strip()

    messages = [{"role": "system", "content": system_prompt}]
    for turn in history:
        messages.append({"role": turn["role"], "content": turn["content"]})
    messages.append({"role": "user", "content": user_text})

    reply = call_groq_direct(
        messages=messages,
        temperature=0.4,
        max_tokens=240 if (cricket_mode or study_mode) else 190,
        json_mode=False,
        fallback_name=user_name,
    )

    if cricket_mode:
        fmt = "T20" if ("t20" in q_low or "టి20" in user_text) else ("ODI" if ("odi" in q_low or "50 ఓవర్" in user_text) else "MATCH")
        picked_label = "జార్విస్ పిక్"
        for team_candidate in ("ఇంగ్లాండ్", "ఆస్ట్రేలియా", "England", "Australia", "India", "భారత్", "Pakistan", "South Africa"):
            if team_candidate.lower() in reply.lower() or team_candidate in reply:
                picked_label = team_candidate
                break
        log_match_pick(user_id, user_text[:100], picked_label, format_type=fmt)

    save_message(user_id, "user", user_text, mood=mood)
    save_message(user_id, "assistant", reply, mood="helpful")

    threading.Thread(
        target=background_extract_facts,
        args=(user_id, user_text, reply, user_name),
        daemon=True,
    ).start()

    return reply


def extract_incoming_data():
    if request.method == "GET":
        src = request.args
    else:
        src = request.get_json(silent=True)
        if not isinstance(src, dict) or not src:
            src = request.form.to_dict() if request.form else {}

    user_text = str(
        src.get("query")
        or src.get("message")
        or src.get("prompt")
        or src.get("text")
        or src.get("q")
        or src.get("input")
        or ""
    ).strip()

    user_id = str(src.get("user_id") or src.get("userId") or "phoenix_user").strip() or "phoenix_user"
    explicit_name = str(src.get("user_name") or src.get("userName") or src.get("name") or "").strip()
    mood = str(src.get("mood") or src.get("voice_emotion") or src.get("emotion") or "neutral").strip() or "neutral"
    current_time = src.get("current_time") or src.get("time")
    return user_text, user_id, mood, current_time, explicit_name


def build_response(reply_text, fallback_name="రాజేష్"):
    clean_reply = clean_text_for_app(reply_text, fallback_name=fallback_name)
    wants_plain = str(request.args.get("format", "")).strip().lower() in ("text", "plain", "raw")
    accept_header = str(request.headers.get("Accept", "")).lower()
    if wants_plain or ("text/plain" in accept_header and "application/json" not in accept_header):
        return Response(clean_reply, status=200, mimetype="text/plain; charset=utf-8")

    return jsonify({
        "status": "success",
        "reply": clean_reply,
        "response": clean_reply,
        "answer": clean_reply,
        "message": clean_reply,
        "text": clean_reply,
        "result": clean_reply,
        "output": clean_reply,
        "content": clean_reply,
        "data": clean_reply,
    }), 200


def handle_brain_request():
    user_text, user_id, mood, current_time, explicit_name = extract_incoming_data()
    if not user_text:
        user_text = "నమస్తే"

    user_name = explicit_name or get_user_display_name(user_id)

    try:
        reply = run_phoenix_brain(
            user_id=user_id,
            user_text=user_text,
            mood=mood,
            current_time=current_time,
            explicit_name=explicit_name,
        )
        return build_response(reply, fallback_name=user_name)
    except Exception as exc:
        err_reply = clean_text_for_app(
            f"చెప్పు {user_name}, చిన్న ఇబ్బంది వచ్చింది: {str(exc)[:140]}",
            fallback_name=user_name,
        )
        return build_response(err_reply, fallback_name=user_name)


@app.route("/", methods=["GET", "POST"])
def home():
    if request.method == "POST":
        return handle_brain_request()
    return jsonify({
        "status": "live",
        "app": "PHOENIX AI Brain",
        "groq_key_set": bool(GROQ_API_KEY),
        "cricket_key_set": bool(CRICKET_API_KEY),
    }), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "groq_key_set": bool(GROQ_API_KEY),
        "cricket_key_set": bool(CRICKET_API_KEY),
        "models": get_active_groq_models()[:3],
    }), 200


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
