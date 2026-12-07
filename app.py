import io, os, re, ast, hmac, json, time, queue, asyncio, base64
import sqlite3, datetime, threading, urllib.parse, urllib.request
from functools import wraps
from xml.sax.saxutils import escape as xml_escape
from flask import Flask, request, jsonify, Response, session

TRIPLE_TICK = chr(96) * 3
DATA_DIR = os.path.abspath("cloud_data")
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
DB_PATH = os.path.join(DATA_DIR, "memory.db")

DEFAULT_CONFIG = {
    "access_password": os.environ.get("ACCESS_PASSWORD", "6241"),
    "groq_key": "",
    "gemini_key": "",
    "openrouter_key": "",
    "openai_key": "",
    "grok_key": "",
    "city": os.environ.get("CITY", "Dhaka"),
    "my_phone": os.environ.get("MY_PHONE", "+8801777115747"),
    "ntfy_topic": os.environ.get("NTFY_TOPIC", ""),
    "call_provider": "vonage",
    "prov_id": "", "prov_secret": "", "prov_from": "",
    "vonage_app_id": "", "vonage_key_path": "",
    "tg_username": "@nafiur249",
    "telegram_token": os.environ.get("TELEGRAM_TOKEN", ""),
    "telegram_chat_id": os.environ.get("TELEGRAM_CHAT_ID", ""),
    "active_brain": "auto",
}

app = Flask(__name__)
app.secret_key = os.environ.get("SESSION_SECRET", "aria_cloud_secret_6241_v2")
app_state = {"lang": "en", "auth_epoch": 1}
tts_streams, tts_counter, tts_lock = {}, 0, threading.Lock()
pending_alerts = []
access_logs = []


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            for k, v in saved.items():
                if v != "" or not cfg.get(k):
                    cfg[k] = v
        except Exception:
            pass
    for ek, ck in [("GROQ_API_KEY", "groq_key"), ("GEMINI_API_KEY", "gemini_key"), ("OPENROUTER_API_KEY", "openrouter_key"), ("OPENAI_API_KEY", "openai_key"), ("XAI_API_KEY", "grok_key"), ("ACCESS_PASSWORD", "access_password")]:
        if os.environ.get(ek):
            cfg[ck] = os.environ[ek].strip()
    return cfg


def save_config(new_cfg: dict):
    cfg = load_config()
    cfg.update(new_cfg)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    return cfg


def get_client_ip():
    xff = request.headers.get("X-Forwarded-For", "")
    return xff.split(",")[0].strip() if xff else (request.remote_addr or "unknown")


def log_access(status: str):
    ua = request.headers.get("User-Agent", "Unknown")
    dev = "Mobile (Android)" if "Android" in ua else ("Mobile (iPhone)" if "iPhone" in ua else ("Windows PC" if "Windows" in ua else "Browser"))
    bd_now = (datetime.datetime.utcnow() + datetime.timedelta(hours=6)).strftime("%I:%M:%S %p")
    access_logs.insert(0, {"time": bd_now, "ip": get_client_ip(), "device": dev, "status": status})
    if len(access_logs) > 40:
        access_logs.pop()


def auth_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("auth") or session.get("epoch") != app_state["auth_epoch"]:
            return jsonify({"error": "Unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS memories (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT, content TEXT, ts DATETIME DEFAULT CURRENT_TIMESTAMP)")
        conn.execute("CREATE TABLE IF NOT EXISTS schedules (id INTEGER PRIMARY KEY AUTOINCREMENT, run_at TEXT, task_detail TEXT, status TEXT DEFAULT 'pending')")
        conn.commit()


def add_memory(role: str, content: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT INTO memories (role, content) VALUES (?, ?)", (role, content))
        conn.commit()


def get_recent_memories(limit=10):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT role, content FROM memories ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [{"role": r[0], "content": r[1]} for r in reversed(rows)]


def clear_all_memories():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM memories")
        conn.commit()


class OmniCloudBrain:
    def __init__(self):
        init_db()
        self.groq_models_cache = []

    def _discover_groq_models(self, key: str):
        if self.groq_models_cache:
            return self.groq_models_cache
        try:
            req = urllib.request.Request("https://api.groq.com/openai/v1/models", headers={"Authorization": f"Bearer {key}", "User-Agent": "ARIA-Cloud/4.0"})
            with urllib.request.urlopen(req, timeout=5) as r:
                items = json.loads(r.read().decode("utf-8")).get("data", [])
            bad = ("whisper", "guard", "tts", "playai", "distil-whisper", "orpheus")
            ids = [x["id"] for x in items if x.get("id") and not any(b in x["id"].lower() for b in bad)]
            pref = ["openai/gpt-oss-120b", "qwen/qwen3-32b", "meta-llama/llama-4-scout-17b-16e-instruct", "openai/gpt-oss-20b", "llama-3.3-70b-versatile"]
            ordered = [p for p in pref if p in ids] + [i for i in ids if i not in pref]
            if ordered:
                self.groq_models_cache = ordered
                return ordered
        except Exception:
            pass
        return ["openai/gpt-oss-120b", "qwen/qwen3-32b", "meta-llama/llama-4-scout-17b-16e-instruct", "openai/gpt-oss-20b"]

    def _sys_prompt(self, lang: str, is_coding: bool):
        tone = "Reply warmly and clearly in natural Bengali (বাংলা)." if lang == "bn" else "Reply warmly and clearly in natural English."
        if is_coding:
            return f"You are A.R.I.A., an elite senior software engineer & AI architect. {tone} Write clean, complete working code inside {TRIPLE_TICK}language code blocks with a brief explanation."
        return f"You are A.R.I.A., a smart 24/7 cloud voice & mobile AI assistant. {tone} Keep spoken replies concise (2-5 sentences) unless detailed explanation is asked."

    def _call_oai(self, url, model, key, prompt, lang, is_coding, extra_headers=None):
        msgs = [{"role": "system", "content": self._sys_prompt(lang, is_coding)}] + get_recent_memories() + [{"role": "user", "content": prompt}]
        hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "ARIA-Cloud/4.0"}
        if extra_headers:
            hdrs.update(extra_headers)
        body = {"model": model, "messages": msgs, "temperature": 0.35 if is_coding else 0.7, "max_tokens": 2200 if is_coding else 750}
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=hdrs)
        with urllib.request.urlopen(req, timeout=24) as r:
            txt = json.loads(r.read().decode("utf-8"))["choices"][0]["message"]["content"].strip()
            return re.sub(r"<think>[\s\S]*?</think>\s*", "", txt).strip()

    def _call_gemini(self, prompt, model, key, lang, is_coding):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        hist = [{"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["content"]}]} for m in get_recent_memories()]
        hist.append({"role": "user", "parts": [{"text": prompt}]})
        payload = {"systemInstruction": {"parts": [{"text": self._sys_prompt(lang, is_coding)}]}, "contents": hist,
                   "generationConfig": {"temperature": 0.35 if is_coding else 0.7, "maxOutputTokens": 2200 if is_coding else 750}}
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=24) as r:
            return "".join(p.get("text", "") for p in json.loads(r.read().decode("utf-8"))["candidates"][0]["content"]["parts"]).strip()

    def think(self, prompt, lang="en"):
        cfg = load_config()
        mode = cfg.get("active_brain", "auto")
        is_coding = any(w in prompt.lower() for w in ["code", "python", "html", "css", "js", "javascript", "react", "script", "program", "debug", "error", "function", "api", "sql", "c++", "java", "app", "কোড", "প্রোগ্রাম", "অ্যাপ"])

        if mode.startswith("groq:") and cfg["groq_key"]:
            m = mode.split(":", 1)[1]
            try: return self._call_oai("https://api.groq.com/openai/v1/chat/completions", m, cfg["groq_key"], prompt, lang, is_coding), mode
            except Exception: pass
        elif mode.startswith("or:") and cfg["openrouter_key"]:
            m = mode.split(":", 1)[1]
            try: return self._call_oai("https://openrouter.ai/api/v1/chat/completions", m, cfg["openrouter_key"], prompt, lang, is_coding), mode
            except Exception: pass
        elif mode.startswith("gemini") and cfg["gemini_key"]:
            try: return self._call_gemini(prompt, mode, cfg["gemini_key"], lang, is_coding), f"gemini:{mode}"
            except Exception: pass

        if cfg["groq_key"]:
            for m in self._discover_groq_models(cfg["groq_key"])[:4]:
                try: return self._call_oai("https://api.groq.com/openai/v1/chat/completions", m, cfg["groq_key"], prompt, lang, is_coding), f"groq:{m}"
                except Exception: pass
        if cfg["gemini_key"]:
            for m in ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]:
                try: return self._call_gemini(prompt, m, cfg["gemini_key"], lang, is_coding), f"gemini:{m}"
                except Exception: pass
        if cfg["openrouter_key"]:
            for m in ["qwen/qwen3-coder:free", "deepseek/deepseek-r1:free", "meta-llama/llama-3.3-70b-instruct:free"]:
                try: return self._call_oai("https://openrouter.ai/api/v1/chat/completions", m, cfg["openrouter_key"], prompt, lang, is_coding, {"HTTP-Referer": "https://render.com", "X-Title": "ARIA"}), f"or:{m}"
                except Exception: pass
        if cfg["openai_key"]:
            for m in ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.2-astra"]:
                try: return self._call_oai("https://api.openai.com/v1/chat/completions", m, cfg["openai_key"], prompt, lang, is_coding), f"oai:{m}"
                except Exception: pass
        if cfg["grok_key"]:
            try: return self._call_oai("https://api.x.ai/v1/chat/completions", "grok-4.7", cfg["grok_key"], prompt, lang, is_coding), "xai:grok-4.7"
            except Exception: pass
        return None, "cloud:free_wiki"


brain = OmniCloudBrain()


def transcribe_groq_whisper(wav_bytes: bytes, groq_key: str, lang_hint: str):
    if not groq_key or len(wav_bytes) < 500:
        return None
    boundary = b"----ARIAWhisperCloud2026"
    lang_code = "bn" if "bn" in lang_hint.lower() else "en"
    for model_name in ["whisper-large-v3-turbo", "whisper-large-v3"]:
        try:
            body = (
                b"--" + boundary + b"\r\n"
                b'Content-Disposition: form-data; name="model"\r\n\r\n' + model_name.encode() + b"\r\n"
                b"--" + boundary + b"\r\n"
                b'Content-Disposition: form-data; name="language"\r\n\r\n' + lang_code.encode() + b"\r\n"
                b"--" + boundary + b"\r\n"
                b'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
                b"Content-Type: audio/wav\r\n\r\n" + wav_bytes + b"\r\n"
                b"--" + boundary + b"--\r\n"
            )
            req = urllib.request.Request("https://api.groq.com/openai/v1/audio/transcriptions", data=body,
                                         headers={"Authorization": f"Bearer {groq_key}", "Content-Type": f"multipart/form-data; boundary={boundary.decode()}", "User-Agent": "ARIA/4.0"})
            with urllib.request.urlopen(req, timeout=9) as r:
                txt = json.loads(r.read().decode("utf-8")).get("text", "").strip()
                if txt:
                    return txt
        except Exception:
            pass
    return None


def safe_math_eval(expr: str):
    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Num, ast.Constant,
               ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.FloorDiv, ast.USub, ast.UAdd)
    node = ast.parse(expr, mode="eval")
    for sub in ast.walk(node):
        if not isinstance(sub, allowed):
            raise ValueError("Unsupported")
    return eval(compile(node, "<math>", "eval"), {"__builtins__": {}}, {})


def get_weather_text(city: str):
    try:
        req = urllib.request.Request(f"https://wttr.in/{urllib.parse.quote(city)}?format=%l:+%C,+%t,+Humidity+%h,+Wind+%w", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as r:
            return r.read().decode("utf-8").strip()
    except Exception:
        return None


def search_free_knowledge(query: str, lang: str = "en"):
    try:
        req = urllib.request.Request(f"https://api.duckduckgo.com/?q={urllib.parse.quote(query)}&format=json&no_html=1&skip_disambig=1", headers={"User-Agent": "ARIA/4.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            d = json.loads(r.read().decode("utf-8"))
            ans = (d.get("AbstractText") or d.get("Answer") or "").strip()
            if ans:
                return ". ".join(ans.split(". ")[:2]).strip()
    except Exception:
        pass
    clean_q = re.sub(r"^(who is|what is|tell me about|about|explain)\s+", "", query, flags=re.I).strip()
    wl = "bn" if (lang == "bn" or re.search(r"[\u0980-\u09FF]", query)) else "en"
    for code in ([wl, "en"] if wl == "bn" else ["en"]):
        try:
            u1 = f"https://{code}.wikipedia.org/w/api.php?action=opensearch&search={urllib.parse.quote(clean_q)}&limit=1&format=json"
            with urllib.request.urlopen(urllib.request.Request(u1, headers={"User-Agent": "ARIA/4.0"}), timeout=5) as r:
                titles = json.loads(r.read().decode("utf-8"))[1]
            if titles:
                u2 = f"https://{code}.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(titles[0].replace(' ', '_'))}"
                with urllib.request.urlopen(urllib.request.Request(u2, headers={"User-Agent": "ARIA/4.0"}), timeout=5) as r2:
                    ext = json.loads(r2.read().decode("utf-8")).get("extract", "").strip()
                    if ext:
                        return "। ".join(ext.split("। ")[:2]).strip() if code == "bn" else ". ".join(ext.split(". ")[:2]).strip()
        except Exception:
            pass
    return None


def notify_mobile(title: str, message: str, make_call: bool = False):
    cfg, logs = load_config(), []
    phone = cfg.get("my_phone", "").strip()
    clean_num = re.sub(r"[^0-9]", "", phone)
    pub_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")

    ntfy_topic = cfg.get("ntfy_topic", "").strip()
    if ntfy_topic:
        try:
            safe_title = title.encode("ascii", "ignore").decode() or "JARVIS ALERT"
            hdrs = {"Title": safe_title, "Priority": "urgent" if make_call else "high", "Tags": "telephone_receiver,rotating_light"}
            if pub_url:
                hdrs["Click"] = pub_url
                hdrs["Actions"] = f"view, Answer Live Call, {pub_url}"
            urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{urllib.parse.quote(ntfy_topic)}", data=message.encode("utf-8"), headers=hdrs), timeout=7)
            logs.append("ntfy Ring Sent")
        except Exception as e:
            logs.append(f"ntfy Err: {e}")

    prov = cfg.get("call_provider", "vonage").strip().lower()
    pid, psec, pfrom = cfg.get("prov_id", "").strip(), cfg.get("prov_secret", "").strip(), cfg.get("prov_from", "").strip()
    if pid and psec and phone:
        if prov == "vonage":
            try:
                sms_data = urllib.parse.urlencode({"api_key": pid, "api_secret": psec, "from": pfrom or "ARIA", "to": clean_num, "text": f"{title}: {message}"}).encode("utf-8")
                with urllib.request.urlopen(urllib.request.Request("https://rest.nexmo.com/sms/json", data=sms_data), timeout=8) as r:
                    st = json.loads(r.read().decode("utf-8")).get("messages", [{}])[0].get("status", "")
                    logs.append("Vonage SMS Sent" if st == "0" else f"Vonage Status: {st}")
            except Exception as e:
                logs.append(f"Vonage Err: {e}")
        elif prov == "plivo":
            auth_b64 = base64.b64encode(f"{pid}:{psec}".encode()).decode()
            hdrs = {"Authorization": f"Basic {auth_b64}", "Content-Type": "application/json"}
            try:
                urllib.request.urlopen(urllib.request.Request(f"https://api.plivo.com/v1/Account/{pid}/Message/",
                    data=json.dumps({"src": pfrom or "ARIA", "dst": phone, "text": f"{title}: {message}"}).encode("utf-8"), headers=hdrs), timeout=8)
                logs.append("Plivo SMS Sent")
            except Exception as e:
                logs.append(f"Plivo Err: {e}")
            if make_call:
                try:
                    ans_url = f"{pub_url}/api/plivo_voice?prompt={urllib.parse.quote(message)}" if pub_url else "https://s3.amazonaws.com/static.plivo.com/answer.xml"
                    urllib.request.urlopen(urllib.request.Request(f"https://api.plivo.com/v1/Account/{pid}/Call/",
                        data=json.dumps({"from": pfrom or phone, "to": phone, "answer_url": ans_url, "answer_method": "GET"}).encode("utf-8"), headers=hdrs), timeout=8)
                    logs.append("Plivo Call Dialed")
                except Exception as e:
                    logs.append(f"Plivo Call Err: {e}")

    if cfg.get("telegram_token") and cfg.get("telegram_chat_id"):
        try:
            payload = {"chat_id": cfg["telegram_chat_id"], "text": f"🔔 {title}\n{message}"}
            if pub_url:
                payload["reply_markup"] = {"inline_keyboard": [[{"text": "📞 Answer Live Call", "url": pub_url}]]}
            urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage",
                data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}), timeout=7)
            logs.append("Telegram Sent")
        except Exception as e:
            logs.append(f"TG Err: {e}")
    return ", ".join(logs) if logs else "Cloud Ring Alert Triggered"


def parse_schedule_time(text: str):
    low, now = text.lower(), datetime.datetime.utcnow()
    mr = re.search(r"in\s+(\d+)\s+(second|sec|minute|min|hour|hr)", low)
    if mr:
        v, u = int(mr.group(1)), mr.group(2)
        return now + datetime.timedelta(seconds=v if "sec" in u else (v * 60 if "min" in u else v * 3600))
    return None


def scheduler_loop():
    while True:
        try:
            now_s = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            with sqlite3.connect(DB_PATH) as conn:
                for tid, dt in conn.execute("SELECT id, task_detail FROM schedules WHERE status='pending' AND run_at <= ?", (now_s,)).fetchall():
                    conn.execute("UPDATE schedules SET status='done' WHERE id=?", (tid,)); conn.commit()
                    msg = f"Reminder: {dt}"
                    notify_mobile("JARVIS REMINDER", msg, make_call=True)
                    pending_alerts.append({"id": tid, "message": msg})
        except Exception:
            pass
        time.sleep(2)


threading.Thread(target=scheduler_loop, daemon=True).start()


def make_spoken_text(reply: str, lang: str) -> str:
    if TRIPLE_TICK in reply:
        without_code = re.sub(TRIPLE_TICK + r"[\s\S]*?" + TRIPLE_TICK, "", reply).strip()
        if len(without_code) > 15:
            return without_code[:280]
        return "আমি কোডটি লিখে দিয়েছি। আপনি কপি বা ডাউনলোড করতে পারেন।" if lang == "bn" else "I have written the code for you on screen. You can copy or download it."
    return reply[:480]


def start_tts_stream(text: str, lang: str = "en") -> str:
    global tts_counter
    clean = text.replace("*", "").replace("#", "").replace(chr(96), "").strip().replace("!", ".").replace("—", ", ")
    if not clean:
        return ""
    has_bn = bool(re.search(r"[\u0980-\u09FF]", clean))
    vn, rt, pt = ("bn-BD-NabanitaNeural", "-4%", "-1Hz") if (lang == "bn" or has_bn) else ("en-US-AvaMultilingualNeural", "-4%", "-1Hz")
    with tts_lock:
        tts_counter += 1
        tid = str(tts_counter)
        if len(tts_streams) > 15:
            tts_streams.pop(next(iter(tts_streams)), None)
        q = queue.Queue()
        tts_streams[tid] = q

    def _w():
        try:
            import edge_tts
            async def _r():
                async for ch in edge_tts.Communicate(clean, vn, rate=rt, pitch=pt).stream():
                    if ch["type"] == "audio":
                        q.put(ch["data"])
            asyncio.run(_r())
        except Exception:
            pass
        finally:
            q.put(None)

    threading.Thread(target=_w, daemon=True).start()
    return tid
CLOUD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>A.R.I.A. // 24/7 CLOUD PRO</title>
  <link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700&family=Rajdhani:wght@500;600;700&display=swap" rel="stylesheet">
  <style>
    :root{--bg:#030712;--panel:rgba(7,16,34,0.95);--bd:rgba(0,229,255,0.28);--cyan:#00e5ff;--blue:#2979ff;--green:#00e676;--red:#ff3d57;--amber:#ffab00;--txt:#d8f3ff;}
    *{box-sizing:border-box;margin:0;padding:0;}
    body{background:radial-gradient(circle at 50% 20%,#0b1e3d 0%,var(--bg) 80%);color:var(--txt);font-family:'Rajdhani','Segoe UI',sans-serif;min-height:100vh;display:flex;flex-direction:column;}
    #loginOverlay{position:fixed;inset:0;z-index:999;background:radial-gradient(circle,#081833,#02060f);display:flex;align-items:center;justify-content:center;padding:18px;}
    .login-card{width:100%;max-width:380px;background:var(--panel);border:2px solid var(--cyan);border-radius:14px;padding:24px;display:flex;flex-direction:column;gap:14px;box-shadow:0 0 35px rgba(0,229,255,0.25);text-align:center;}
    .login-card h2{font-family:'Orbitron',sans-serif;font-size:18px;color:var(--cyan);}
    .login-card input{padding:12px;border-radius:8px;border:1px solid var(--bd);background:#020610;color:#fff;font-size:17px;text-align:center;outline:none;}
    .topbar{padding:10px 12px;background:rgba(4,10,22,0.96);border-bottom:1px solid var(--bd);display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px;}
    .brand{font-family:'Orbitron',sans-serif;font-size:13px;color:var(--cyan);display:flex;align-items:center;gap:8px;}
    .pill{font-size:10px;padding:3px 8px;border-radius:20px;background:rgba(0,230,118,0.15);border:1px solid var(--green);color:var(--green);}
    .btn,select.btn{background:rgba(0,229,255,0.08);border:1px solid var(--bd);color:var(--cyan);padding:6px 10px;border-radius:6px;cursor:pointer;font-family:'Rajdhani',sans-serif;font-weight:700;font-size:12px;outline:none;}
    .btn.on{background:rgba(0,230,118,0.2);border-color:var(--green);color:var(--green);}.btn.red{background:rgba(255,61,87,0.22);border-color:var(--red);color:#ff8a80;}
    .wrap{flex:1;max-width:860px;width:100%;margin:0 auto;padding:10px;display:flex;flex-direction:column;gap:8px;}
    .quick-row{display:flex;gap:6px;flex-wrap:wrap;}
    .panel{flex:1;background:var(--panel);border:1px solid var(--bd);border-radius:12px;display:flex;flex-direction:column;overflow:hidden;min-height:73vh;}
    .stream{flex:1;padding:12px;overflow-y:auto;display:flex;flex-direction:column;gap:10px;max-height:63vh;}
    .msg{max-width:93%;padding:9px 12px;border-radius:10px;font-size:15px;line-height:1.45;white-space:pre-wrap;}
    .msg.user{align-self:flex-end;background:rgba(41,121,255,0.24);border:1px solid rgba(41,121,255,0.45);}
    .msg.ai{align-self:flex-start;background:rgba(0,229,255,0.08);border:1px solid rgba(0,229,255,0.25);}
    .msg.sys{align-self:center;background:rgba(255,171,0,0.12);border:1px solid rgba(255,171,0,0.4);color:var(--amber);font-size:12px;text-align:center;}
    .code-wrap{margin:8px 0;background:#02060f;border:1px solid rgba(0,229,255,0.4);border-radius:8px;overflow:hidden;}
    .code-head{display:flex;justify-content:space-between;align-items:center;padding:5px 10px;background:rgba(0,229,255,0.12);font-family:'Orbitron',sans-serif;font-size:10px;color:var(--cyan);}
    .code-wrap pre{padding:10px;overflow-x:auto;font-family:Consolas,monospace;font-size:12px;color:#b8f3ff;white-space:pre;}
    .meta{font-size:10px;font-family:'Orbitron',sans-serif;color:var(--cyan);margin-bottom:3px;}
    .badge{display:inline-block;margin-top:4px;margin-right:4px;padding:2px 6px;font-size:10px;border-radius:4px;background:rgba(0,229,255,0.12);border:1px solid rgba(0,229,255,0.3);color:var(--cyan);font-family:monospace;}
    .inbar{padding:10px;border-top:1px solid rgba(0,229,255,0.2);background:rgba(4,10,22,0.92);display:flex;gap:7px;}
    .inbar input{flex:1;background:rgba(12,28,52,0.85);border:1px solid rgba(0,229,255,0.3);border-radius:8px;padding:10px;color:#fff;font-size:15px;outline:none;}
    .ibtn{min-width:44px;height:42px;border-radius:8px;border:1px solid rgba(0,229,255,0.35);background:rgba(0,229,255,0.12);color:var(--cyan);font-size:16px;cursor:pointer;}
    .ibtn.rec{background:rgba(255,61,87,0.35);border-color:var(--red);color:var(--red);}
    #callOverlay{position:fixed;inset:0;z-index:900;background:radial-gradient(circle at 50% 35%,#09254a 0%,#020610 85%);display:none;flex-direction:column;align-items:center;justify-content:center;gap:18px;padding:20px;}
    .call-ring{width:150px;height:150px;border-radius:50%;border:3px solid var(--cyan);display:flex;align-items:center;justify-content:center;font-size:40px;color:var(--cyan);box-shadow:0 0 40px rgba(0,229,255,0.45);}
    .call-ring.speaking{border-color:var(--green);color:var(--green);}.call-ring.listening{border-color:var(--red);color:var(--red);}
    .modal{position:fixed;inset:0;background:rgba(0,0,0,0.82);z-index:500;display:none;align-items:center;justify-content:center;}
    .mcard{width:94vw;max-width:470px;background:#071326;border:1px solid var(--cyan);border-radius:12px;padding:16px;display:flex;flex-direction:column;gap:8px;max-height:88vh;overflow-y:auto;}
    .mcard input,.mcard select{padding:8px;background:#030914;border:1px solid var(--bd);color:#fff;border-radius:6px;outline:none;width:100%;}
    .log-item{padding:7px 9px;background:rgba(0,229,255,0.06);border:1px solid rgba(0,229,255,0.2);border-radius:6px;font-size:13px;}
    .alert-pop{position:fixed;top:60px;left:50%;transform:translateX(-50%);z-index:850;background:#0a1c38;border:2px solid var(--amber);padding:12px 16px;border-radius:10px;display:none;gap:10px;align-items:center;}
  </style>
</head>
<body>
  <div id="loginOverlay">
    <div class="login-card">
      <h2>🔒 A.R.I.A. 24/7 CLOUD</h2>
      <div style="font-size:14px;color:#9cc2e6;">ল্যাপটপ ছাড়াই ২৪ ঘণ্টা অনলাইন! ঢুকতে পাসওয়ার্ড লিখুন:</div>
      <input id="pinIn" type="password" placeholder="Password (6241)..." onkeydown="if(event.key==='Enter') doLogin()" />
      <div id="loginErr" style="color:var(--red);font-size:13px;min-height:18px;"></div>
      <button class="btn on" style="padding:11px;font-size:15px;" onclick="doLogin()">🔓 UNLOCK & ENTER</button>
    </div>
  </div>

  <div id="callOverlay">
    <div style="font-family:'Orbitron',sans-serif;color:var(--cyan);font-size:14px;">📞 24/7 CLOUD 2-WAY LIVE CALL</div>
    <div class="call-ring" id="callRing">🎙</div>
    <div id="callTimer" style="font-family:'Orbitron',sans-serif;font-size:24px;color:#fff;">00:00</div>
    <div id="callStateTxt" style="font-size:15px;color:var(--green);">Connecting...</div>
    <div id="callLastLine" style="max-width:90vw;text-align:center;font-size:14px;color:#b8dfff;padding:8px 14px;background:rgba(0,229,255,0.08);border:1px solid var(--bd);border-radius:10px;">Say anything in English or বাংলা...</div>
    <div style="display:flex;gap:12px;">
      <button class="btn on" onclick="if(!recOn) startRec()">🎙 SPEAK NOW</button>
      <button class="btn red" style="padding:10px 22px;" onclick="stopLiveCall()">📵 END CALL</button>
    </div>
  </div>

  <div class="alert-pop" id="schedBanner">
    <span id="schedMsg" style="font-weight:700;color:var(--amber);">🔔 REMINDER!</span>
    <button class="btn on" onclick="dismissAlert()">✔ OK</button>
  </div>

  <header class="topbar">
    <div class="brand">⬡ A.R.I.A. <span class="pill">24/7 CLOUD</span></div>
    <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center;">
      <select class="btn" id="brainSelect" onchange="changeBrain()">
        <option value="auto">🧠 OMNI AUTO</option>
        <option value="groq:openai/gpt-oss-120b">Groq GPT-OSS 120B</option>
        <option value="groq:qwen/qwen3-32b">Groq Qwen3 32B</option>
        <option value="groq:meta-llama/llama-4-scout-17b-16e-instruct">Groq Llama 4 Scout</option>
        <option value="gemini-4-hydrogen">Gemini 4 Hydrogen</option>
        <option value="or:qwen/qwen3-coder:free">OpenRouter Qwen3 Coder</option>
      </select>
      <button class="btn on" onclick="startLiveCall()">📞 LIVE CALL</button>
      <button class="btn" id="accessBtn" onclick="openAccessModal()">👥 ACCESS (0)</button>
      <button class="btn" onclick="openSettings()">⚙ SETTINGS</button>
      <button class="btn" id="bargeBtn" onclick="toggleBarge()">✋ BARGE: OFF</button>
      <button class="btn" id="langBtn" onclick="toggleLang()">🌐 EN</button>
      <button class="btn" onclick="clearMem()">🧹</button>
      <button class="btn red" onclick="doLogout()">🔒</button>
    </div>
  </header>

  <div class="wrap">
    <div class="quick-row">
      <button class="btn" onclick="sendMsg('Write Python code for a calculator app')">💻 Smart Coding</button>
      <button class="btn" onclick="sendMsg('Weather in Dhaka')">☁ Weather</button>
      <button class="btn" onclick="sendMsg('In 10 seconds remind me to drink water')">🔔 Ring Alert (10s)</button>
      <button class="btn" onclick="sendMsg('Who is Albert Einstein')">📚 Wiki Answer</button>
    </div>
    <div class="panel">
      <div class="stream" id="chatStream">
        <div class="msg ai"><div class="meta">A.R.I.A. // 24/7 CLOUD</div>ল্যাপটপ ছাড়াই আমি ২৪ ঘণ্টা অনলাইনে আছি! কথা বলতে <b>📞 LIVE CALL</b> চাপুন অথবা নিচে লিখুন।</div>
      </div>
      <div class="inbar">
        <input id="msgIn" placeholder="Ask coding, speak 🎙 or type..." onkeydown="if(event.key==='Enter') sendMsg()" />
        <button class="ibtn" id="micBtn" onclick="toggleMic()">🎙</button>
        <button class="ibtn" onclick="sendMsg()">➤</button>
      </div>
    </div>
  </div>

  <div class="modal" id="accessModal">
    <div class="mcard">
      <h3 style="font-family:Orbitron;color:var(--cyan);">👥 ACCESS MONITOR (কে ঢুকেছে)</h3>
      <div id="accessList" style="display:flex;flex-direction:column;gap:6px;max-height:50vh;overflow-y:auto;">Loading...</div>
      <div style="display:flex;gap:8px;justify-content:space-between;margin-top:8px;">
        <button class="btn red" onclick="kickAllUsers()">🚫 KICK ALL OTHERS</button>
        <button class="btn" onclick="document.getElementById('accessModal').style.display='none'">CLOSE</button>
      </div>
    </div>
  </div>

  <div class="modal" id="setModal">
    <div class="mcard">
      <h3 style="font-family:Orbitron;color:var(--cyan);">⚙ CLOUD AI, PASSWORD & ALERTS</h3>
      <input id="kPwd" placeholder="Change Password (Default: 6241)" />
      <input id="kNtfy" placeholder="ntfy Secret Topic (Free Phone Ring e.g. nafiur_jarvis)" />
      <input id="kPhone" placeholder="Mobile Number (e.g. +8801777115747)" />
      <select id="kProv"><option value="vonage">Vonage</option><option value="plivo">Plivo</option></select>
      <input id="kPid" placeholder="Vonage API Key / Plivo Auth ID" />
      <input id="kPsec" type="password" placeholder="Vonage Secret / Plivo Auth Token" />
      <input id="kPfrom" placeholder="From Name / Number" />
      <input id="kTgTok" placeholder="Telegram Bot Token (Optional)" />
      <div style="display:flex;gap:6px;">
        <input id="kTgId" placeholder="Telegram Chat ID" />
        <button class="btn on" onclick="autoFindChatId()" style="white-space:nowrap;">🔍 FIND ID</button>
      </div>
      <input id="kGroq" type="password" placeholder="Groq API Key (gsk_...)" />
      <input id="kGem" type="password" placeholder="Gemini API Key (Optional)" />
      <input id="kOr" type="password" placeholder="OpenRouter Key (Optional)" />
      <input id="kCity" placeholder="City (e.g. Dhaka)" />
      <div style="display:flex;gap:8px;justify-content:space-between;margin-top:6px;">
        <button class="btn" onclick="testAlert()">🔔 TEST ALERT</button>
        <div style="display:flex;gap:8px;">
          <button class="btn" onclick="closeSettings()">CANCEL</button>
          <button class="btn on" onclick="saveSettings()">SAVE</button>
        </div>
      </div>
    </div>
  </div>
  <audio id="voiceAudio" playsinline style="display:none;"></audio>

  <script>
    const BT = String.fromCharCode(96, 96, 96);
    const CODE_RE = new RegExp(BT + "([a-zA-Z0-9_+-]*)\\n?([\\s\\S]*?)" + BT, "g");
    let lang="en", unlocked=false, callMode=false, bargeEnabled=false, isThinking=false, playing=false;
    let recOn=false, recCtx=null, recStream=null, recProc=null, recSrc=null, recChunks=[], recStart=0, spoke=false, silStart=0, noiseFloor=0.025;
    let bargeStream=null, bargeCtx=null, bargeAn=null, bargeData=null, bargeTimer=null, callSeconds=0, callTimerInt=null, audioPrimed=false, ringInt=null;

    async function checkAuth(){
      try{
        const d=await (await fetch("/api/status_init")).json();
        if(d.active_brain) document.getElementById("brainSelect").value=d.active_brain;
        if(d.auth){ unlocked=true; document.getElementById("loginOverlay").style.display="none"; }
      }catch(e){}
    }
    async function doLogin(){
      primeAudio();
      const pin=document.getElementById("pinIn").value.trim();
      const res=await fetch("/api/unlock",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pin})});
      const d=await res.json();
      if(d.ok){ unlocked=true; document.getElementById("loginErr").textContent=""; document.getElementById("pinIn").value=""; document.getElementById("loginOverlay").style.display="none"; }
      else document.getElementById("loginErr").textContent="❌ ভুল পাসওয়ার্ড!";
    }
    async function doLogout(){
      if(callMode) stopLiveCall();
      unlocked=false;
      await fetch("/api/unlock",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({lock:true})});
      document.getElementById("loginOverlay").style.display="flex";
    }

    function primeAudio(){
      if(audioPrimed) return; audioPrimed=true;
      try{ const au=document.getElementById("voiceAudio"); au.src="data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA"; au.play().catch(()=>{}); }catch(e){}
    }
    function playRingtone(start=true){
      if(ringInt){ clearInterval(ringInt); ringInt=null; }
      if(!start) return;
      const beep=()=>{
        try{
          const ctx=new (window.AudioContext||window.webkitAudioContext)();
          const o1=ctx.createOscillator(), o2=ctx.createOscillator(), g=ctx.createGain();
          o1.frequency.value=440; o2.frequency.value=480; g.gain.value=0.18;
          o1.connect(g); o2.connect(g); g.connect(ctx.destination);
          o1.start(); o2.start(); setTimeout(()=>{ o1.stop(); o2.stop(); ctx.close(); }, 650);
        }catch(e){}
      };
      beep(); ringInt=setInterval(beep, 1400);
    }
    function dismissAlert(){ playRingtone(false); document.getElementById("schedBanner").style.display="none"; }

    function toggleBarge(){
      bargeEnabled=!bargeEnabled;
      const b=document.getElementById("bargeBtn");
      b.textContent=bargeEnabled?"✋ BARGE: ON":"✋ BARGE: OFF"; b.classList.toggle("on",bargeEnabled);
      if(!bargeEnabled) stopBargeMonitor();
    }
    function interruptSpeechNow(){
      const au=document.getElementById("voiceAudio"); au.pause(); au.removeAttribute("src"); au.load();
      if("speechSynthesis" in window) speechSynthesis.cancel();
      stopBargeMonitor(); playing=false;
    }
    async function startBargeMonitor(){
      if(!bargeEnabled) return;
      const startAt=Date.now();
      try{
        bargeStream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true}});
        bargeCtx=new (window.AudioContext||window.webkitAudioContext)();
        const src=bargeCtx.createMediaStreamSource(bargeStream); bargeAn=bargeCtx.createAnalyser(); bargeAn.fftSize=512;
        src.connect(bargeAn); bargeData=new Uint8Array(bargeAn.fftSize);
        let loud=0;
        bargeTimer=setInterval(()=>{
          if(!playing||!bargeEnabled){ stopBargeMonitor(); return; }
          if(Date.now()-startAt<900) return;
          bargeAn.getByteTimeDomainData(bargeData);
          let s=0; for(let i=0;i<bargeData.length;i++){ const v=(bargeData[i]-128)/128; s+=v*v; }
          if(Math.sqrt(s/bargeData.length)>0.14) loud++; else loud=0;
          if(loud>=4){ interruptSpeechNow(); if(callMode)setCallVisual("listening","Listening..."); if(!recOn) startRec(); }
        },70);
      }catch(e){}
    }
    function stopBargeMonitor(){
      if(bargeTimer){ clearInterval(bargeTimer); bargeTimer=null; }
      try{ if(bargeStream) bargeStream.getTracks().forEach(t=>t.stop()); if(bargeCtx) bargeCtx.close(); }catch(e){}
      bargeStream=null; bargeCtx=null;
    }
    async function playVoiceStream(ttsId, txt){
      if(!txt) return;
      playing=true; if(callMode) setCallVisual("speaking","A.R.I.A. Speaking...");
      if(bargeEnabled) startBargeMonitor();
      const au=document.getElementById("voiceAudio");
      const url=ttsId?`/api/tts_stream/${ttsId}`:`/api/tts_direct?text=${encodeURIComponent(txt)}&lang=${lang}`;
      await new Promise(r=>{
        let done=false; const finish=()=>{ if(!done){ done=true; stopBargeMonitor(); r(); } };
        au.onended=finish;
        au.onerror=()=>{ if("speechSynthesis" in window){ const u=new SpeechSynthesisUtterance(txt.replace(/[*#]/g,"")); u.lang=lang==="bn"?"bn-BD":"en-US"; u.onend=finish; u.onerror=finish; speechSynthesis.speak(u); } else finish(); };
        au.src=url; au.play().catch(()=>au.onerror());
      });
      playing=false;
    }
    function setCallVisual(s,t){
      const r=document.getElementById("callRing"); r.classList.remove("speaking","listening");
      if(s==="speaking") r.classList.add("speaking"); if(s==="listening") r.classList.add("listening");
      document.getElementById("callStateTxt").textContent=t;
    }
    async function startLiveCall(){
      primeAudio(); callMode=true; document.getElementById("callOverlay").style.display="flex";
      callSeconds=0; document.getElementById("callTimer").textContent="00:00";
      if(callTimerInt) clearInterval(callTimerInt);
      callTimerInt=setInterval(()=>{ callSeconds++; document.getElementById("callTimer").textContent=`${String(Math.floor(callSeconds/60)).padStart(2,"0")}:${String(callSeconds%60).padStart(2,"0")}`; },1000);
      await playVoiceStream("", lang==="bn"?"হ্যালো, আমি শুনছি। বলুন!":"Hello, 24/7 cloud call connected. I am listening.");
      if(callMode && !recOn && !isThinking) startRec();
    }
    function stopLiveCall(){
      callMode=false; if(callTimerInt){ clearInterval(callTimerInt); callTimerInt=null; }
      interruptSpeechNow(); if(recOn) stopSendRec(true);
      document.getElementById("callOverlay").style.display="none";
    }

    setInterval(async()=>{
      if(!unlocked) return;
      try{
        const res=await fetch("/api/poll");
        if(res.status===401){ doLogout(); return; }
        const d=await res.json();
        document.getElementById("accessBtn").textContent=`👥 ACCESS (${d.log_count||0})`;
        if(d.alert){
          document.getElementById("schedMsg").textContent="🔔 "+d.alert.message;
          document.getElementById("schedBanner").style.display="flex";
          addMsg("sys","🔔 "+d.alert.message);
          playRingtone(true);
        }
      }catch(e){}
    }, 3000);

    async function openAccessModal(){
      document.getElementById("accessModal").style.display="flex";
      const d=await (await fetch("/api/access_logs")).json();
      const box=document.getElementById("accessList"); box.innerHTML="";
      if(!d.logs.length){ box.innerHTML='<div class="log-item">এখনো কেউ লগইন করেনি।</div>'; return; }
      d.logs.forEach(l=>{
        const el=document.createElement("div"); el.className="log-item";
        el.textContent=`[${l.time}] ${l.status} — ${l.device} (IP: ${l.ip})`;
        box.appendChild(el);
      });
    }
    async function kickAllUsers(){
      await fetch("/api/kick_all",{method:"POST"});
      addMsg("sys","🚫 অন্য সব ইউজারকে সাথে সাথে বের (Logout) করে দেওয়া হয়েছে!");
      document.getElementById("accessModal").style.display="none";
    }

    function appendFormatted(container, text){
      const parts=text.split(CODE_RE);
      for(let i=0; i<parts.length; i++){
        if(i%3===0){ if(parts[i].trim()){ const d=document.createElement("div"); d.textContent=parts[i].trim(); container.appendChild(d); } }
        else if(i%3===1){
          const langTag=(parts[i]||"code").trim()||"code", codeBody=(parts[i+1]||"").trim();
          const wrap=document.createElement("div"); wrap.className="code-wrap";
          const head=document.createElement("div"); head.className="code-head";
          const lbl=document.createElement("span"); lbl.textContent=langTag.toUpperCase();
          const btns=document.createElement("div"); btns.style.display="flex"; btns.style.gap="5px";
          const cp=document.createElement("button"); cp.className="btn"; cp.textContent="COPY";
          cp.onclick=()=>{ navigator.clipboard.writeText(codeBody); cp.textContent="COPIED!"; setTimeout(()=>cp.textContent="COPY",1500); };
          const dl=document.createElement("button"); dl.className="btn on"; dl.textContent="DOWNLOAD";
          dl.onclick=()=>{
            const ext=langTag.includes("py")?"py":(langTag.includes("html")?"html":(langTag.includes("js")?"js":"txt"));
            const a=document.createElement("a"); a.href=URL.createObjectURL(new Blob([codeBody],{type:"text/plain"}));
            a.download=`ARIA_Code.${ext}`; a.click();
          };
          btns.appendChild(cp); btns.appendChild(dl); head.appendChild(lbl); head.appendChild(btns);
          const pre=document.createElement("pre"); const codeEl=document.createElement("code"); codeEl.textContent=codeBody;
          pre.appendChild(codeEl); wrap.appendChild(head); wrap.appendChild(pre); container.appendChild(wrap); i++;
        }
      }
    }

    function addMsg(s,t,tools=[]){
      const st=document.getElementById("chatStream"), b=document.createElement("div"); b.className=`msg ${s}`;
      if(s!=="sys"){ const m=document.createElement("div"); m.className="meta"; m.textContent=s==="user"?"YOU":"A.R.I.A."; b.appendChild(m); }
      if(s==="ai" && t.includes(BT)) appendFormatted(b, t);
      else{ const c=document.createElement("div"); c.textContent=t; b.appendChild(c); }
      (tools||[]).forEach(x=>{const bg=document.createElement("span");bg.className="badge";bg.textContent="⚡ "+x;b.appendChild(bg);});
      st.appendChild(b); st.scrollTop=st.scrollHeight;
    }

    async function toggleLang(){ lang=lang==="en"?"bn":"en"; document.getElementById("langBtn").textContent=lang==="bn"?"🌐 বাংলা":"🌐 EN"; await fetch("/api/set_lang",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({lang})}); }
    async function changeBrain(){ await fetch("/api/save_config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({active_brain:document.getElementById("brainSelect").value})}); }
    async function clearMem(){ await fetch("/api/clear_memory",{method:"POST"}); document.getElementById("chatStream").innerHTML=""; addMsg("sys","🧹 Cleared!"); }
    function openSettings(){ document.getElementById("setModal").style.display="flex"; }
    function closeSettings(){ document.getElementById("setModal").style.display="none"; }
    async function autoFindChatId(){
      const tok=document.getElementById("kTgTok").value.trim();
      const d=await (await fetch("/api/find_tg_chat",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({token:tok})})).json();
      if(d.ok){ document.getElementById("kTgId").value=d.chat_id; addMsg("sys","✅ Found Telegram ID: "+d.chat_id); }
      else addMsg("sys","❌ "+d.error);
    }
    async function testAlert(){
      playRingtone(true); setTimeout(()=>playRingtone(false), 2500);
      const d=await (await fetch("/api/test_mobile",{method:"POST"})).json();
      addMsg("sys","🔔 "+d.status);
    }
    async function saveSettings(){
      const g=id=>document.getElementById(id).value;
      const p={access_password:g("kPwd"),ntfy_topic:g("kNtfy"),my_phone:g("kPhone"),call_provider:g("kProv"),prov_id:g("kPid"),prov_secret:g("kPsec"),prov_from:g("kPfrom"),telegram_token:g("kTgTok"),telegram_chat_id:g("kTgId"),groq_key:g("kGroq"),gemini_key:g("kGem"),openrouter_key:g("kOr"),city:g("kCity")};
      Object.keys(p).forEach(k=>{if(!p[k])delete p[k];});
      await fetch("/api/save_config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(p)});
      closeSettings(); addMsg("sys","✅ Saved!");
    }

    async function sendMsg(ov=null){
      primeAudio(); const inp=document.getElementById("msgIn"), txt=(ov||inp.value).trim(); if(!txt||isThinking)return;
      if(!ov)inp.value=""; if(playing) interruptSpeechNow();
      isThinking=true; addMsg("user",txt);
      if(callMode){ setCallVisual("idle","Thinking..."); document.getElementById("callLastLine").textContent="You: "+txt; }
      try{
        const res=await fetch("/api/chat",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({message:txt})});
        if(res.status===401){ isThinking=false; doLogout(); return; }
        const d=await res.json();
        if(d.lang){ lang=d.lang; document.getElementById("langBtn").textContent=lang==="bn"?"🌐 বাংলা":"🌐 EN"; }
        addMsg("ai",d.reply,d.tools||[]);
        if(callMode) document.getElementById("callLastLine").textContent="A.R.I.A.: "+d.spoken_reply;
        await playVoiceStream(d.tts_id, d.spoken_reply);
        if(callMode && !recOn) setTimeout(()=>{ if(callMode) startRec(); }, 250);
      }catch(e){ addMsg("sys","❌ Connection error."); }
      finally{ isThinking=false; }
    }
    function toggleMic(){ primeAudio(); if(recOn) stopSendRec(false); else startRec(); }
    async function startRec(){
      if(recOn||isThinking) return; if(playing) interruptSpeechNow();
      const btn=document.getElementById("micBtn");
      try{
        recStream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true}});
        recCtx=new (window.AudioContext||window.webkitAudioContext)();
        recSrc=recCtx.createMediaStreamSource(recStream); recProc=recCtx.createScriptProcessor(2048,1,1);
        recChunks=[]; recStart=Date.now(); spoke=false; silStart=0; recOn=true; noiseFloor=0.025;
        btn.classList.add("rec"); if(callMode) setCallVisual("listening","Listening... Speak now");
        recProc.onaudioprocess=e=>{
          if(!recOn)return; const inp=e.inputBuffer.getChannelData(0); recChunks.push(new Float32Array(inp));
          let s=0;for(let i=0;i<inp.length;i++)s+=inp[i]*inp[i]; const rms=Math.sqrt(s/inp.length),now=Date.now();
          if(now-recStart<220){noiseFloor=Math.max(0.024,rms*1.8);return;}
          if(rms>noiseFloor){spoke=true;silStart=0;} else if(spoke){if(!silStart)silStart=now;else if(now-silStart>800)stopSendRec(false);}
          if(now-recStart>8000) stopSendRec(false);
        };
        recSrc.connect(recProc); recProc.connect(recCtx.destination);
      }catch(e){ recOn=false; btn.classList.remove("rec"); addMsg("sys","❌ Allow Microphone permission."); }
    }
    async function stopSendRec(cancelOnly=false){
      if(!recOn)return; recOn=false; document.getElementById("micBtn").classList.remove("rec");
      const sr=recCtx?recCtx.sampleRate:44100;
      try{if(recProc)recProc.disconnect();if(recSrc)recSrc.disconnect();if(recStream)recStream.getTracks().forEach(t=>t.stop());if(recCtx)await recCtx.close();}catch(e){}
      if(cancelOnly) return;
      if(!spoke||recChunks.length===0){ if(callMode) setTimeout(()=>{ if(callMode&&!isThinking&&!playing) startRec(); },400); return; }
      const f=new FormData(); f.append("audio",encWAV(recChunks,sr),"v.wav"); f.append("lang",lang==="bn"?"bn-BD":"en-IN");
      const res=await fetch("/api/listen",{method:"POST",body:f});
      if(res.status===401){ doLogout(); return; }
      const d=await res.json();
      if(d.ok&&d.text) await sendMsg(d.text);
      else if(callMode) setTimeout(()=>{ if(callMode&&!isThinking&&!playing) startRec(); },400);
    }
    function encWAV(chunks,sr){
      let len=0; chunks.forEach(c=>len+=c.length); const buf=new ArrayBuffer(44+len*2),v=new DataView(buf);
      const ws=(o,s)=>{for(let i=0;i<s.length;i++)v.setUint8(o+i,s.charCodeAt(i));};
      ws(0,"RIFF");v.setUint32(4,36+len*2,true);ws(8,"WAVE");ws(12,"fmt ");v.setUint32(16,16,true);v.setUint16(20,1,true);v.setUint16(22,1,true);
      v.setUint32(24,sr,true);v.setUint32(28,sr*2,true);v.setUint16(32,2,true);v.setUint16(34,16,true);ws(36,"data");v.setUint32(40,len*2,true);
      let off=44; for(const ch of chunks)for(let i=0;i<ch.length;i++){const s=Math.max(-1,Math.min(1,ch[i]));v.setInt16(off,s<0?s*0x8000:s*0x7FFF,true);off+=2;}
      return new Blob([v],{type:"audio/wav"});
    }
    window.addEventListener("load", checkAuth);
  </script>
</body>
</html>"""


def process_command(msg: str):
    low = msg.lower().strip()
    if any(k in low for k in ["bangla", "বাংলা"]) and any(k in low for k in ["bolo", "kotha", "speak", "বলো"]):
        app_state["lang"] = "bn"; return "ঠিক আছে, এখন থেকে বাংলায় কথা বলবো।", ["lang:বাংলা"]
    if any(k in low for k in ["english", "ইংরেজি"]) and any(k in low for k in ["bolo", "kotha", "speak", "বলো"]):
        app_state["lang"] = "en"; return "Sure, let us speak in English now.", ["lang:EN"]
    if re.search(r"[\u0980-\u09FF]", msg): app_state["lang"] = "bn"
    lang = app_state["lang"]

    if any(k in low for k in ["weather", "abohawa", "আবহাওয়া"]):
        m_c = re.search(r"(?:weather in|weather of|weather at)\s+([a-zA-Z\s]+)", msg, flags=re.I)
        city = m_c.group(1).strip() if m_c else load_config().get("city", "Dhaka")
        w = get_weather_text(city)
        if w: return w, ["weather"]

    m_calc = re.search(r"(?:calculate|calc|hisab)\s+([0-9+\-*/().%\s]+)", msg, flags=re.I)
    if m_calc or re.fullmatch(r"[0-9+\-*/().\s]{3,}", msg.strip()):
        expr = m_calc.group(1).strip() if m_calc else msg.strip()
        try: return f"The answer is {safe_math_eval(expr)}.", ["calculator"]
        except Exception: pass

    if any(k in low for k in ["what time", "current time", "koyta baje", "সময় কয়টা"]):
        bd = datetime.datetime.utcnow() + datetime.timedelta(hours=6)
        return f"Bangladesh time is {bd.strftime('%I:%M %p')}.", ["clock"]

    sched_dt = parse_schedule_time(msg)
    if sched_dt:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("INSERT INTO schedules (run_at, task_detail, status) VALUES (?, ?, 'pending')", (sched_dt.strftime("%Y-%m-%d %H:%M:%S"), msg))
            conn.commit()
        return "Reminder set! I will ring your phone & alert you on time.", ["reminder"]

    if any(k in low for k in ["send telegram", "call my phone", "ring phone", "send alert"]):
        return f"Alert: {notify_mobile('JARVIS ALERT', msg, make_call=True)}", ["alert"]

    add_memory("user", msg)
    rep, tag = brain.think(msg, lang)
    if rep:
        add_memory("assistant", rep)
        return rep, [tag]

    wk = search_free_knowledge(msg, lang)
    if wk:
        add_memory("assistant", wk)
        return wk, ["wiki:free"]

    fb = "সার্ভারে Groq বা Gemini API Key বসান অথবা আবহাওয়া/অঙ্ক/উইকিপিডিয়া জিজ্ঞাসা করুন!" if lang == "bn" else "Add a Groq or Gemini API key in Render/Settings for full AI chat, or ask Weather, Math, or Wiki!"
    add_memory("assistant", fb)
    return fb, [tag]


@app.route("/")
def home(): return CLOUD_HTML

@app.route("/health")
def health(): return jsonify({"ok": True})

@app.route("/api/status_init")
def api_init():
    ok = bool(session.get("auth") and session.get("epoch") == app_state["auth_epoch"])
    return jsonify({"auth": ok, "active_brain": load_config().get("active_brain", "auto")})

@app.route("/api/unlock", methods=["POST"])
def api_unlock():
    d = request.get_json(silent=True) or {}
    if d.get("lock"):
        session.clear()
        return jsonify({"ok": True})
    real_pwd = str(load_config().get("access_password") or "6241")
    pin = str(d.get("pin", "")).strip()
    if pin and hmac.compare_digest(pin, real_pwd):
        session["auth"] = True
        session["epoch"] = app_state["auth_epoch"]
        log_access("✅ UNLOCKED")
        return jsonify({"ok": True})
    log_access("❌ WRONG PASSWORD")
    return jsonify({"ok": False}), 401

@app.route("/api/access_logs")
@auth_required
def api_access_logs():
    return jsonify({"logs": access_logs})

@app.route("/api/kick_all", methods=["POST"])
@auth_required
def api_kick_all():
    app_state["auth_epoch"] += 1
    session["epoch"] = app_state["auth_epoch"]
    log_access("🚫 KICKED ALL OTHERS")
    return jsonify({"ok": True})

@app.route("/api/set_lang", methods=["POST"])
@auth_required
def api_lang():
    l = (request.get_json(silent=True) or {}).get("lang")
    if l in ("en", "bn"): app_state["lang"] = l
    return jsonify({"lang": app_state["lang"]})

@app.route("/api/save_config", methods=["POST"])
@auth_required
def api_save_cfg(): save_config(request.get_json(silent=True) or {}); return jsonify({"ok": True})

@app.route("/api/find_tg_chat", methods=["POST"])
@auth_required
def api_find_tg_chat():
    tok = ((request.get_json(silent=True) or {}).get("token") or load_config().get("telegram_token", "")).strip()
    if not tok: return jsonify({"ok": False, "error": "Bot Token দিন!"})
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/getUpdates", timeout=8) as r:
            res = json.loads(r.read().decode("utf-8")).get("result", [])
        for item in reversed(res):
            cid = (item.get("message") or item.get("edited_message") or {}).get("chat", {}).get("id")
            if cid:
                save_config({"telegram_token": tok, "telegram_chat_id": str(cid)})
                return jsonify({"ok": True, "chat_id": str(cid)})
        return jsonify({"ok": False, "error": "বটে গিয়ে 'Hi' লিখে আবার চাপুন!"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/test_mobile", methods=["POST"])
@auth_required
def api_test_mobile(): return jsonify({"status": notify_mobile("A.R.I.A. CLOUD TEST", "Test Cloud Alert!", make_call=True)})

@app.route("/api/clear_memory", methods=["POST"])
@auth_required
def api_clear(): clear_all_memories(); return jsonify({"ok": True})

@app.route("/api/poll")
@auth_required
def api_poll():
    return jsonify({"log_count": sum(1 for x in access_logs if "UNLOCKED" in x["status"]), "alert": pending_alerts.pop(0) if pending_alerts else None})

@app.route("/api/chat", methods=["POST"])
@auth_required
def api_chat():
    m = (request.get_json(silent=True) or {}).get("message", "").strip()
    if not m: return jsonify({"error": "Empty"}), 400
    rep, tls = process_command(m)
    spoken = make_spoken_text(rep, app_state["lang"])
    return jsonify({"reply": rep, "spoken_reply": spoken, "tools": tls, "lang": app_state["lang"], "tts_id": start_tts_stream(spoken, app_state["lang"])})

@app.route("/api/tts_stream/<tid>")
@auth_required
def api_tts_stream(tid):
    q = tts_streams.get(tid)
    if not q: return Response(status=404)
    first = q.get()
    if first is None: tts_streams.pop(tid, None); return Response(status=404)
    def gen():
        yield first
        try:
            while True:
                c = q.get()
                if c is None: break
                yield c
        finally: tts_streams.pop(tid, None)
    return Response(gen(), mimetype="audio/mpeg", headers={"Cache-Control": "no-cache"})

@app.route("/api/tts_direct")
@auth_required
def api_tts_direct(): return api_tts_stream(start_tts_stream(request.args.get("text", "").strip(), request.args.get("lang", app_state["lang"])))

@app.route("/api/listen", methods=["POST"])
@auth_required
def api_listen():
    af = request.files.get("audio")
    lang = request.form.get("lang", "en-IN")
    if not af: return jsonify({"ok": False})
    wav = af.read()
    txt = transcribe_groq_whisper(wav, load_config().get("groq_key", "").strip(), lang)
    if txt: return jsonify({"ok": True, "text": txt})
    try:
        import speech_recognition as sr
        r = sr.Recognizer()
        with sr.AudioFile(io.BytesIO(wav)) as src: audio = r.record(src)
        return jsonify({"ok": True, "text": r.recognize_google(audio, language=lang)})
    except Exception:
        return jsonify({"ok": False})

@app.route("/api/plivo_voice", methods=["GET", "POST"])
def api_plivo_voice():
    prompt = request.values.get("prompt", "Hello, this is Aria calling you.")
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response><Speak>{xml_escape(prompt)}</Speak></Response>', mimetype="text/xml")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5055)))
    