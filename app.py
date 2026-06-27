import asyncio
import json
import os
import re
import sqlite3
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("SIGNALGPT_DATA", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "signalgpt_web.db"

DEFAULT_SIGNAL_PATTERNS = [
    # BUY / SELL also supports XAUUSD_SELL, XAUUSD-BUY, GOLD BUY, BUY XAUUSD
    r"(?:\b(?:BUY|SELL)\b|\b(?:XAUUSD|XAU/USD|XAU|GOLD)[_\s\-/]*(?:BUY|SELL)\b|\b(?:BUY|SELL)[_\s\-/]*(?:XAUUSD|XAU/USD|XAU|GOLD)\b)",
    # Any gold-style price
    r"\b\d{3,}(?:\.\d+)?\b",
    # Stop loss, with or without number directly after SL
    r"\b(?:SL|STOP\s*LOSS|STOPLOSS)\s*[:\-]?\s*\d{3,}(?:\.\d+)?",
    # TP, TP1, TP², TAKE PROFIT, TARGET, with number
    r"\b(?:TP\s*\d*|TAKE\s*PROFIT\s*\d*|TARGET\s*\d*)\s*[:\-]?\s*\d{3,}(?:\.\d+)?",
]
DEFAULT_BANNED_WORDS = ["hit", "secure"]
DEFAULT_FORWARD_TARGET_GROUP = "Signal GPT"

# ---------------- Database ----------------
class DB:
    def __init__(self, path: Path):
        self.path = path
        self._init()

    def conn(self):
        c = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _init(self):
        with self.conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            c.execute("""
                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL
                )
            """)
            c.execute("""
                CREATE TABLE IF NOT EXISTS forwarded_signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    source_group TEXT NOT NULL,
                    target_group TEXT NOT NULL,
                    direction TEXT,
                    raw_text TEXT NOT NULL,
                    forwarded_text TEXT NOT NULL
                )
            """)
            defaults = {
                "api_id": "",
                "api_hash": "",
                "phone": "",
                "session_string": "",
                "phone_code_hash": "",
                "forward_enabled": "0",
                "target_group": DEFAULT_FORWARD_TARGET_GROUP,
                "trusted_groups": "[]",
                "signal_patterns": json.dumps(DEFAULT_SIGNAL_PATTERNS),
                "banned_words": json.dumps(DEFAULT_BANNED_WORDS),
                "max_signal_words": "2",
                "require_xau_or_gold": "0",
                "log_all_messages": "1",
            }
            for k, v in defaults.items():
                c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))

            # Upgrade old strict web patterns to bot-compatible patterns automatically.
            old_patterns = [
                r"\b(BUY|SELL)\b",
                r"\b\d{3,}(?:\.\d+)?\b",
                r"\b(?:SL|STOP\s*LOSS)\b",
                r"\b(?:TP|TAKE\s*PROFIT|TARGET)\b",
            ]
            row = c.execute("SELECT value FROM settings WHERE key='signal_patterns'").fetchone()
            if row:
                try:
                    saved = json.loads(row["value"])
                    if saved == old_patterns:
                        c.execute("UPDATE settings SET value=? WHERE key='signal_patterns'", (json.dumps(DEFAULT_SIGNAL_PATTERNS),))
                except Exception:
                    pass

    def get(self, key: str, default: str = "") -> str:
        with self.conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default

    def set(self, key: str, value: str):
        with self.conn() as c:
            c.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def set_many(self, data: dict):
        with self.conn() as c:
            for k, v in data.items():
                c.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, str(v)),
                )

    def add_log(self, level: str, message: str):
        with self.conn() as c:
            c.execute(
                "INSERT INTO logs(created_at,level,message) VALUES(?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), level, message),
            )

    def logs(self, limit: int = 100):
        with self.conn() as c:
            return c.execute("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def save_forward(self, source: str, target: str, direction: str, raw: str, forwarded: str):
        with self.conn() as c:
            c.execute(
                """
                INSERT INTO forwarded_signals(created_at,source_group,target_group,direction,raw_text,forwarded_text)
                VALUES(?,?,?,?,?,?)
                """,
                (datetime.now().isoformat(timespec="seconds"), source, target, direction, raw, forwarded),
            )

    def forwarded(self, limit: int = 100):
        with self.conn() as c:
            return c.execute("SELECT * FROM forwarded_signals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def clear_logs(self):
        with self.conn() as c:
            c.execute("DELETE FROM logs")

    def clear_forwards(self):
        with self.conn() as c:
            c.execute("DELETE FROM forwarded_signals")


db = DB(DB_PATH)

# ---------------- Text + Signal Parser ----------------
def _build_unicode_normalise_map() -> dict:
    # Same idea as desktop bot: convert styled letters/numbers to normal ASCII.
    ranges = [
        (0x1D400, 'A', 26), (0x1D41A, 'a', 26),
        (0x1D434, 'A', 26), (0x1D44E, 'a', 26),
        (0x1D468, 'A', 26), (0x1D482, 'a', 26),
        (0x1D49C, 'A', 26), (0x1D4B6, 'a', 26),
        (0x1D4D0, 'A', 26), (0x1D4EA, 'a', 26),
        (0x1D504, 'A', 26), (0x1D51E, 'a', 26),
        (0x1D538, 'A', 26), (0x1D552, 'a', 26),
        (0x1D56C, 'A', 26), (0x1D586, 'a', 26),
        (0x1D5A0, 'A', 26), (0x1D5BA, 'a', 26),
        (0x1D5D4, 'A', 26), (0x1D5EE, 'a', 26),
        (0x1D608, 'A', 26), (0x1D622, 'a', 26),
        (0x1D63C, 'A', 26), (0x1D656, 'a', 26),
        (0x1D670, 'A', 26), (0x1D68A, 'a', 26),
        (0x1D7CE, '0', 10), (0x1D7D8, '0', 10),
        (0x1D7E2, '0', 10), (0x1D7EC, '0', 10),
        (0x1D7F6, '0', 10),
        (0xFF21, 'A', 26), (0xFF41, 'a', 26), (0xFF10, '0', 10),
        (0x1F150, 'A', 26), (0x1F1E6, 'A', 26),
    ]
    table = {}
    for start, base, length in ranges:
        for i in range(length):
            table[start + i] = ord(base) + i
    table.update({
        0x00B9: ord('1'), 0x00B2: ord('2'), 0x00B3: ord('3'),
        0x2070: ord('0'), 0x2074: ord('4'), 0x2075: ord('5'), 0x2076: ord('6'),
        0x2077: ord('7'), 0x2078: ord('8'), 0x2079: ord('9'),
        0x2080: ord('0'), 0x2081: ord('1'), 0x2082: ord('2'), 0x2083: ord('3'),
        0x2084: ord('4'), 0x2085: ord('5'), 0x2086: ord('6'), 0x2087: ord('7'),
        0x2088: ord('8'), 0x2089: ord('9'),
    })
    return table

_UNICODE_NORM_MAP = _build_unicode_normalise_map()
_SYMBOL_STRIP_RE = re.compile(r"[^\w\s.\-/]", re.UNICODE)

def normalise_styled_letters(text: str) -> str:
    return "".join(chr(_UNICODE_NORM_MAP.get(ord(ch), ord(ch))) for ch in text)

def clean_text_for_signal(text: str) -> str:
    text = unicodedata.normalize("NFKC", normalise_styled_letters(text or ""))
    text = re.sub(r"[\u200b\u200c\u200d\u2060\uFEFF\uFE0E\uFE0F]", "", text)
    text = re.sub(r"[\U00010000-\U0010ffff]", " ", text)
    text = text.replace("_", " ")
    text = _SYMBOL_STRIP_RE.sub(" ", text)
    # XAUUSDSELL / XAUUSDBUY / GOLDSELL -> XAUUSD SELL / GOLD SELL
    text = re.sub(r"\b(XAUUSD|XAU|GOLD)(BUY|SELL)\b", r"\1 \2", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(BUY|SELL)(XAUUSD|XAU|GOLD)\b", r"\1 \2", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<=\d)(?=(?:TP|SL)\b)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(?:TP|SL)(?=\d)", lambda m: m.group(0) + " ", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()

def _fmt(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")

def extract_clean_xauusd_signal(text: str, direction: Optional[str] = None) -> Optional[dict]:
    cleaned = clean_text_for_signal(text)
    direction = (direction or "").upper().strip()
    if direction not in ("BUY", "SELL"):
        direction = extract_direction(cleaned)
        if not direction:
            return None

    labels = list(re.finditer(
        r"\b(?:TP\d*|TAKE\s*PROFIT\d*|TARGET\d*|SL|STOP\s*LOSS|BUY|SELL)\b",
        cleaned,
        re.IGNORECASE,
    ))
    sl = None
    tps: list[float] = []
    for i, label in enumerate(labels):
        name = label.group(0).upper().replace(" ", "")
        end = labels[i + 1].start() if i + 1 < len(labels) else len(cleaned)
        segment = cleaned[label.end():end]
        values = [float(x) for x in re.findall(r"\b\d{3,}(?:\.\d+)?\b", segment)]
        if name in ("SL", "STOPLOSS") and values:
            sl = values[0]
        elif name.startswith("TP") or name.startswith("TAKEPROFIT") or name.startswith("TARGET"):
            for value in values:
                if value not in tps:
                    tps.append(value)

    prices = [float(x) for x in re.findall(r"\b\d{3,}(?:\.\d+)?\b", cleaned)]
    labelled = set(tps)
    if sl is not None:
        labelled.add(sl)
    entry = next((p for p in prices if p not in labelled), None)
    if sl is None or not tps:
        return None
    return {"symbol": "XAUUSD", "direction": direction, "entry": entry, "sl": sl, "tps": tps}

def format_clean_xauusd_signal(signal: dict) -> str:
    lines = [f"{signal['symbol']} {signal['direction']}"]
    if signal.get("entry") is not None:
        lines.append(f"ENTRY: {_fmt(float(signal['entry']))}")
    lines.append(f"SL: {_fmt(float(signal['sl']))}")
    for i, tp in enumerate(signal.get("tps") or [], start=1):
        lines.append(f"TP{i}: {_fmt(float(tp))}")
    return "\n".join(lines)

_DIRECTION_RE = re.compile(
    r"(?:\b(BUY|SELL)\b|\b(?:XAUUSD|XAU/USD|XAU|GOLD)[_\s\-/]*(BUY|SELL)\b|\b(BUY|SELL)[_\s\-/]*(?:XAUUSD|XAU/USD|XAU|GOLD)\b)",
    re.IGNORECASE,
)

def extract_direction(text: str) -> Optional[str]:
    cleaned = clean_text_for_signal(text)
    m = _DIRECTION_RE.search(cleaned)
    if not m:
        return None
    return next((g.upper() for g in m.groups() if g), None)

class OfflineSignalClassifier:
    def __init__(self):
        self.reload()

    def reload(self):
        try:
            patterns = json.loads(db.get("signal_patterns", "[]"))
        except Exception:
            patterns = DEFAULT_SIGNAL_PATTERNS
        self.patterns = []
        for p in patterns:
            try:
                self.patterns.append(re.compile(p, re.IGNORECASE))
            except re.error:
                db.add_log("WARN", f"Invalid regex skipped: {p}")

    def has_banned_content(self, text: str) -> bool:
        lower = text.lower()
        try:
            banned = json.loads(db.get("banned_words", "[]"))
        except Exception:
            banned = DEFAULT_BANNED_WORDS
        if any(w and w.lower() in lower for w in banned):
            return True
        try:
            max_words = int(db.get("max_signal_words", "2"))
        except Exception:
            max_words = 2
        buy_sell_count = len(re.findall(r"\bbuy\b", lower)) + len(re.findall(r"\bsell\b", lower))
        return buy_sell_count > max_words

    def classify(self, text: str) -> tuple[bool, str, Optional[str]]:
        cleaned = clean_text_for_signal(text)
        if not cleaned:
            return False, "empty message", None

        if self.has_banned_content(cleaned):
            return False, "banned word / too many BUY SELL words", None

        direction = extract_direction(cleaned)
        if not direction:
            return False, "no BUY/SELL direction found", None

        if db.get("require_xau_or_gold", "0") == "1" and not re.search(r"\b(GOLD|XAU|XAUUSD|XAU/USD)\b", cleaned, re.I):
            return False, "missing XAU/GOLD", direction

        # Same as desktop bot: ALL configured regex patterns must match.
        # But now patterns are bot-compatible and support TP1 / TP¹ / XAUUSD_SELL.
        for pat in self.patterns:
            if not pat.search(cleaned):
                return False, f"missing pattern: {pat.pattern} | cleaned: {cleaned[:180]}", direction

        signal = extract_clean_xauusd_signal(cleaned, direction)
        if not signal:
            return False, f"direction found but SL/TP could not be parsed | cleaned: {cleaned[:180]}", direction

        return True, "matched bot-compatible signal filter", direction

classifier = OfflineSignalClassifier()

# ---------------- Telegram Worker ----------------
class TelegramWorker:
    def __init__(self):
        self.client: Optional[TelegramClient] = None
        self.running = False
        self.dialog_cache = []
        self._lock = asyncio.Lock()

    def _api(self):
        api_id = db.get("api_id")
        api_hash = db.get("api_hash")
        if not api_id or not api_hash:
            return None, None
        return int(api_id), api_hash

    async def start_from_session(self):
        async with self._lock:
            if self.running:
                return True
            api_id, api_hash = self._api()
            session_string = db.get("session_string")
            if not api_id or not api_hash or not session_string:
                return False
            self.client = TelegramClient(StringSession(session_string), api_id, api_hash)
            await self.client.connect()
            if not await self.client.is_user_authorized():
                db.add_log("ERROR", "Telegram session is not authorized. Login again.")
                return False
            self.client.add_event_handler(self.on_new_message, events.NewMessage())
            self.running = True
            db.add_log("OK", "Telegram listener started.")
            return True

    async def stop(self):
        async with self._lock:
            if self.client:
                await self.client.disconnect()
            self.client = None
            self.running = False
            db.add_log("INFO", "Telegram listener stopped.")

    async def send_code(self, api_id: str, api_hash: str, phone: str):
        db.set_many({"api_id": api_id, "api_hash": api_hash, "phone": phone})
        client = TelegramClient(StringSession(), int(api_id), api_hash)
        await client.connect()
        sent = await client.send_code_request(phone)
        db.set("phone_code_hash", sent.phone_code_hash)
        self.client = client
        db.add_log("INFO", f"Login code sent to {phone}.")

    async def sign_in(self, code: str, password: str = ""):
        api_id, api_hash = self._api()
        phone = db.get("phone")
        if not self.client:
            self.client = TelegramClient(StringSession(), api_id, api_hash)
            await self.client.connect()
        try:
            await self.client.sign_in(phone=phone, code=code, phone_code_hash=db.get("phone_code_hash"))
        except SessionPasswordNeededError:
            if not password:
                raise RuntimeError("2FA password required")
            await self.client.sign_in(password=password)
        session = self.client.session.save()
        db.set("session_string", session)
        db.add_log("OK", "Telegram login completed and session saved.")
        await self.stop()
        await self.start_from_session()

    async def refresh_dialogs(self):
        if not self.running:
            await self.start_from_session()
        if not self.client:
            return []
        dialogs = []
        async for d in self.client.iter_dialogs():
            title = (getattr(d.entity, "title", None) or getattr(d.entity, "first_name", None) or "").strip()
            username = (getattr(d.entity, "username", None) or "").strip()
            if title:
                dialogs.append({"id": str(d.id), "title": title, "username": username})
        self.dialog_cache = dialogs
        db.add_log("INFO", f"Loaded {len(dialogs)} Telegram chats/groups.")
        return dialogs

    async def resolve_target(self, target_name: str):
        if not self.client:
            return None
        target_name = target_name.strip()
        if not target_name:
            return None
        try:
            return await self.client.get_entity(target_name)
        except Exception:
            pass
        wanted = target_name.lower().lstrip("@")
        async for dialog in self.client.iter_dialogs():
            entity = dialog.entity
            title = (getattr(entity, "title", None) or getattr(entity, "first_name", None) or "").strip()
            username = (getattr(entity, "username", None) or "").strip()
            if title.lower() == wanted or username.lower().lstrip("@") == wanted:
                return entity
        return None

    async def on_new_message(self, event):
        """Log every incoming Telegram text message and forward only executable signals.

        Important: logging is intentionally done BEFORE the forwarding checks so you can
        confirm the listener is receiving Telegram updates even when forwarding is OFF,
        the group is not selected, or the message is rejected by the signal filter.
        """
        try:
            raw_text = event.raw_text or ""
            chat = await event.get_chat()
            source_group = (
                getattr(chat, "title", None)
                or getattr(chat, "first_name", None)
                or getattr(chat, "username", None)
                or "Unknown"
            ).strip()
            chat_id = str(getattr(event, "chat_id", ""))
            short_text = clean_text_for_signal(raw_text)[:250] or "<non-text / empty message>"

            if db.get("log_all_messages", "1") == "1":
                db.add_log("MSG", f"[{source_group} | {chat_id}] {short_text}")

            if db.get("forward_enabled", "0") != "1":
                db.add_log("INFO", f"Skipped from {source_group}: forwarding is OFF.")
                return

            try:
                trusted = json.loads(db.get("trusted_groups", "[]"))
            except Exception:
                trusted = []

            # Backward compatible: selected groups may be saved as titles. Newer UI saves chat IDs.
            if trusted and source_group not in trusted and chat_id not in trusted:
                db.add_log("INFO", f"Skipped from {source_group}: source group not selected.")
                return

            ok, reason, direction = classifier.classify(raw_text)
            if not ok:
                db.add_log("INFO", f"Rejected from {source_group}: {reason}.")
                return

            signal = extract_clean_xauusd_signal(raw_text, direction)
            if not signal:
                db.add_log("WARN", f"Signal-like message skipped from {source_group}: cannot find valid SL/TP levels.")
                return

            target_name = db.get("target_group", DEFAULT_FORWARD_TARGET_GROUP).strip()
            if not target_name:
                db.add_log("ERROR", "Target group is empty. Add target group/channel name or @username.")
                return

            if source_group.lower() == target_name.lower().lstrip("@"):
                db.add_log("INFO", f"Skipped from {source_group}: source and target are same.")
                return

            target = await self.resolve_target(target_name)
            if target is None:
                db.add_log("ERROR", f"Target group not found: {target_name}")
                return

            forwarded = format_clean_xauusd_signal(signal)
            await self.client.send_message(target, forwarded)
            db.save_forward(source_group, target_name, signal["direction"], raw_text, forwarded)
            db.add_log("OK", f"Forwarded {signal['direction']} signal from {source_group} to {target_name}.")
        except Exception as exc:
            db.add_log("ERROR", f"Message handler error: {type(exc).__name__}: {exc}")

worker = TelegramWorker()

@asynccontextmanager
async def lifespan(app: FastAPI):
    await worker.start_from_session()
    yield
    await worker.stop()

app = FastAPI(title="SignalGPT Web Forwarder", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    try:
        trusted = json.loads(db.get("trusted_groups", "[]"))
    except Exception:
        trusted = []
    return templates.TemplateResponse("index.html", {
        "request": request,
        "settings": {k: db.get(k) for k in ["api_id","api_hash","phone","forward_enabled","target_group","signal_patterns","banned_words","max_signal_words","require_xau_or_gold","log_all_messages"]},
        "logged_in": bool(db.get("session_string")),
        "running": worker.running,
        "dialogs": worker.dialog_cache,
        "trusted": trusted,
        "logs": db.logs(120),
        "signals": db.forwarded(50),
    })

@app.post("/send-code")
async def send_code(api_id: str = Form(...), api_hash: str = Form(...), phone: str = Form(...)):
    try:
        await worker.send_code(api_id.strip(), api_hash.strip(), phone.strip())
    except Exception as exc:
        db.add_log("ERROR", f"Send code failed: {exc}")
    return RedirectResponse("/", status_code=303)

@app.post("/verify-code")
async def verify_code(code: str = Form(...), password: str = Form("")):
    try:
        await worker.sign_in(code.strip(), password.strip())
    except Exception as exc:
        db.add_log("ERROR", f"Login failed: {exc}")
    return RedirectResponse("/", status_code=303)

@app.post("/settings")
async def save_settings(
    forward_enabled: str = Form("0"),
    target_group: str = Form(...),
    signal_patterns: str = Form(...),
    banned_words: str = Form(...),
    max_signal_words: str = Form("2"),
    require_xau_or_gold: str = Form("0"),
    log_all_messages: str = Form("0"),
):
    try:
        patterns = [line.strip() for line in signal_patterns.splitlines() if line.strip()]
        banned = [line.strip() for line in banned_words.splitlines() if line.strip()]
        db.set_many({
            "forward_enabled": "1" if forward_enabled == "1" else "0",
            "target_group": target_group.strip(),
            "signal_patterns": json.dumps(patterns),
            "banned_words": json.dumps(banned),
            "max_signal_words": max_signal_words.strip() or "2",
            "require_xau_or_gold": "1" if require_xau_or_gold == "1" else "0",
            "log_all_messages": "1" if log_all_messages == "1" else "0",
        })
        classifier.reload()
        db.add_log("OK", "Settings saved.")
    except Exception as exc:
        db.add_log("ERROR", f"Settings save failed: {exc}")
    return RedirectResponse("/", status_code=303)

@app.post("/refresh-dialogs")
async def refresh_dialogs():
    try:
        await worker.refresh_dialogs()
    except Exception as exc:
        db.add_log("ERROR", f"Refresh groups failed: {exc}")
    return RedirectResponse("/", status_code=303)

@app.post("/save-groups")
async def save_groups(request: Request):
    form = await request.form()
    selected = form.getlist("trusted_groups")
    db.set("trusted_groups", json.dumps(selected, ensure_ascii=False))
    db.add_log("OK", f"Source groups saved: {len(selected)} selected.")
    return RedirectResponse("/", status_code=303)

@app.post("/start")
async def start():
    ok = await worker.start_from_session()
    if not ok:
        db.add_log("ERROR", "Listener did not start. Check API ID/API Hash/session login.")
    return RedirectResponse("/", status_code=303)

@app.post("/stop")
async def stop():
    await worker.stop()
    return RedirectResponse("/", status_code=303)


@app.get("/api/logs")
async def api_logs():
    rows = db.logs(120)
    return JSONResponse([dict(r) for r in rows])

@app.get("/api/forwarded")
async def api_forwarded():
    rows = db.forwarded(50)
    return JSONResponse([dict(r) for r in rows])

@app.post("/clear-logs")
async def clear_logs():
    db.clear_logs()
    db.add_log("OK", "Logs cleared.")
    return RedirectResponse("/", status_code=303)

@app.post("/clear-forwarded")
async def clear_forwarded():
    db.clear_forwards()
    db.add_log("OK", "Forwarded signal history cleared.")
    return RedirectResponse("/", status_code=303)

@app.post("/test-signal")
async def test_signal(text: str = Form(...)):
    ok, reason, direction = classifier.classify(text)
    signal = extract_clean_xauusd_signal(text, direction) if ok else None
    if ok and signal:
        db.add_log("OK", "TEST PASSED:\n" + format_clean_xauusd_signal(signal))
    else:
        db.add_log("WARN", f"TEST FAILED: {reason}")
    return RedirectResponse("/", status_code=303)
