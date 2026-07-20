"""FastAPI web app for DarkMail — email for humans and their bots."""

import json
import os
import asyncio
import threading
import logging
import re
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request, Query, Form, HTTPException, Header, Depends, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from database import MailDB
from fetcher import EmailFetcher
from triager import EmailTriager
from sender import EmailSender
from mailops import MailboxActions

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s"
)
logger = logging.getLogger("darkmail")

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
SETUP_FLAG = BASE_DIR / ".setup_complete"


def load_config():
    with open(CONFIG_PATH) as f:
        config = json.load(f)
    # Expand paths (handle ~ and relative paths)
    if "storage" in config:
        for key in ["data_dir", "db_path", "attachments_dir"]:
            if key in config["storage"]:
                config["storage"][key] = os.path.expanduser(config["storage"][key])
    return config


def save_config(config):
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)


API_KEY_FILE = None  # set lazily to app data dir


def get_api_key():
    """Return the agent API key, generating + persisting one on first use.
    Stored in the app data dir alongside config so it survives restarts."""
    global API_KEY_FILE
    if API_KEY_FILE is None:
        API_KEY_FILE = CONFIG_PATH.parent / "api_key.txt"
    if API_KEY_FILE.exists():
        k = API_KEY_FILE.read_text().strip()
        if k:
            return k
    import secrets
    k = "dm_" + secrets.token_urlsafe(24)
    try:
        API_KEY_FILE.write_text(k)
        API_KEY_FILE.chmod(0o600)
    except Exception:
        pass
    return k


DEFAULT_PREFS = {"sync_interval_minutes": 5, "notifications": True, "mark_read_on_open": True,
                "sound": True, "unread_scope": "inbox", "notif_scope": "inbox",
                "hide_avatars": False, "theme": "light"}


def get_identity():
    cfg = load_config()
    return cfg.get("identity", {"handle": "", "display_name": "", "signature": ""})


def get_directory():
    cfg = load_config()
    return cfg.get("directory", [])


def get_prefs():
    cfg = load_config()
    p = dict(DEFAULT_PREFS)
    p.update(cfg.get("prefs", {}))
    return p


def resolve_handle(token):
    """Turn '@markus' or 'markus' into an email address if in the directory."""
    if not token:
        return token
    h = token.strip().lstrip("@").lower()
    for e in get_directory():
        if e.get("handle", "").lower() == h:
            return e.get("email")
    return token  # not a handle — assume it's already an address


def is_setup_complete():
    """Check if first-run setup has been completed."""
    if SETUP_FLAG.exists():
        return True
    config = load_config()
    return len(config.get("accounts", [])) > 0 and any(
        a.get("email") for a in config["accounts"]
    )


# Load config
CONFIG = load_config()

# Initialize components (may be re-initialized after setup)
db = None
fetcher = None
triager = None
sender_instance = None
mailbox = None
new_mail_event = None
main_loop = None
idle_threads = []


def init_components():
    global db, fetcher, triager, sender_instance, mailbox, CONFIG
    CONFIG = load_config()
    storage = CONFIG["storage"]
    os.makedirs(os.path.dirname(storage["db_path"]), exist_ok=True)
    os.makedirs(storage.get("attachments_dir", ""), exist_ok=True)
    db = MailDB(storage["db_path"])
    fetcher = EmailFetcher(db, CONFIG)
    triager = EmailTriager(db, CONFIG)
    sender_instance = EmailSender(CONFIG)
    mailbox = MailboxActions(db, CONFIG)


if is_setup_complete():
    init_components()

app = FastAPI(title="DarkMail", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["get_identity"] = get_identity
templates.env.globals["get_directory"] = get_directory


def ui_classes():
    p = get_prefs()
    cls = []
    if p.get("theme") == "dark":
        cls.append("theme-dark")
    if p.get("hide_avatars"):
        cls.append("hide-avatars")
    return " ".join(cls)


templates.env.globals["ui_classes"] = ui_classes

sync_task = None


# --- Background sync task ---

def _poke_new_mail():
    """Called from an IDLE thread when the server signals new mail."""
    try:
        if main_loop is not None and new_mail_event is not None:
            main_loop.call_soon_threadsafe(new_mail_event.set)
    except Exception:
        pass


def _idle_watch(account):
    """Persistent IMAP IDLE connection: push-notify on new mail (like Mail)."""
    import time as _t
    from imapclient import IMAPClient
    while True:
        password = os.environ.get(account.get("password_env", ""), "")
        if not password:
            _t.sleep(60)
            continue
        imap = account.get("imap", {})
        try:
            with IMAPClient(imap.get("host"), port=imap.get("port", 993),
                            ssl=imap.get("ssl", True)) as client:
                client.login(account["email"], password)
                client.select_folder("INBOX")
                logger.info(f"IDLE watching {account['email']}")
                while True:
                    client.idle()
                    try:
                        responses = client.idle_check(timeout=280)  # refresh < server drop
                    finally:
                        client.idle_done()
                    if responses:
                        logger.info(f"IDLE push for {account['email']} -> sync")
                        _poke_new_mail()
        except Exception as e:
            logger.warning(f"IDLE watch for {account.get('email')} dropped ({e}); retrying")
            _t.sleep(15)


def _start_idle_watchers():
    global idle_threads
    for th in idle_threads:
        pass  # existing threads are daemon; leave them
    idle_threads = []
    for account in CONFIG.get("accounts", []):
        if account.get("enabled"):
            th = threading.Thread(target=_idle_watch, args=(account,), daemon=True)
            th.start()
            idle_threads.append(th)


async def sync_loop():
    """Background loop: fetch new mail and triage it."""
    if not CONFIG.get("accounts"):
        return
    while True:
        interval = get_prefs().get("sync_interval_minutes", 5)
        try:
            results = fetcher.fetch_all(days_back=60)
            total_new = sum(results.values())
            if total_new > 0:
                logger.info(f"Fetched {total_new} new emails, running triage...")
                await triager.triage_pending(limit=50)
        except Exception as e:
            logger.error(f"Sync error: {e}")
        # Wait for the next poll interval OR an IMAP IDLE push (near-instant).
        try:
            if new_mail_event is not None:
                if interval > 0:
                    await asyncio.wait_for(new_mail_event.wait(), timeout=interval * 60)
                else:
                    await new_mail_event.wait()   # manual: only push-driven
                new_mail_event.clear()
            else:
                await asyncio.sleep(max(interval, 1) * 60)
        except asyncio.TimeoutError:
            pass


@app.on_event("startup")
async def startup():
    global sync_task
    if is_setup_complete() and db:
        for account in CONFIG["accounts"]:
            if account.get("enabled"):
                db.upsert_account(account["id"], account["name"],
                                  account["email"], account)
        global new_mail_event, main_loop
        new_mail_event = asyncio.Event()
        main_loop = asyncio.get_event_loop()
        sync_task = asyncio.create_task(sync_loop())
        _start_idle_watchers()


# --- Setup endpoints ---

@app.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    return templates.TemplateResponse("setup.html", {"request": request})


@app.post("/api/setup/test")
async def setup_test(request: Request):
    """Test IMAP connection during setup."""
    data = await request.json()
    try:
        from imapclient import IMAPClient
        imap_host = data.get("imap_host", "")
        email_addr = data.get("email", "")
        password = data.get("password", "")

        with IMAPClient(imap_host, port=993, ssl=True) as client:
            client.login(email_addr, password)
            client.select_folder("INBOX")
            msgs = client.search(["ALL"])
            return {"ok": True, "message_count": len(msgs)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/setup/test_ollama")
async def setup_test_ollama(request: Request):
    """Check that Ollama is reachable and the chosen model is pulled."""
    data = await request.json()
    host = (data.get("host") or "http://localhost:11434").rstrip("/")
    model = data.get("model") or ""
    try:
        import aiohttp
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{host}/api/tags") as resp:
                tags = await resp.json()
        models = [m.get("name", "") for m in tags.get("models", [])]
        base = model.split(":")[0]
        if model and model not in models and base not in [m.split(":")[0] for m in models]:
            return {"ok": True,
                    "warning": (f"Ollama is reachable, but '{model}' isn't pulled. "
                                f"Available: {', '.join(models[:5]) or 'none'}. "
                                f"Run: ollama pull {model}")}
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/setup/complete")
async def setup_complete(request: Request):
    """Save setup configuration and start DarkMail."""
    global sync_task
    data = await request.json()

    try:
        provider = data.get("provider", "custom")
        email_addr = data.get("email", "")
        password = data.get("password", "")
        imap_host = data.get("imap_host", "")
        smtp_host = data.get("smtp_host", "")
        ollama_host = data.get("ollama_host", "http://localhost:11434")
        ollama_model = data.get("ollama_model", "qwen2.5:14b-instruct-q4_K_M")
        bot_level = data.get("bot_level", "assistant")

        # Generate account ID from email
        account_id = re.sub(r'[^a-z0-9]', '-', email_addr.lower().split('@')[0])
        account_name = email_addr.split('@')[1].split('.')[0].title()

        # Set password as environment variable
        env_var = f"EMAIL_PASS_{account_id.upper().replace('-', '_')}"
        os.environ[env_var] = password

        # Also save to credentials file for persistence
        creds_dir = BASE_DIR / "credentials"
        creds_dir.mkdir(exist_ok=True)
        creds_file = creds_dir / f"{account_id}.txt"
        creds_file.write_text(password)
        creds_file.chmod(0o600)

        # Build config
        data_dir = str(BASE_DIR / "data")
        config = {
            "accounts": [
                {
                    "id": account_id,
                    "name": f"{account_name} - {email_addr}",
                    "email": email_addr,
                    "imap": {"host": imap_host, "port": 993, "ssl": True},
                    "smtp": {"host": smtp_host, "port": 465, "ssl": True},
                    "password_env": env_var,
                    "check_interval_minutes": 5,
                    "enabled": True
                }
            ],
            "ollama": {
                "host": ollama_host,
                "model": ollama_model,
                "timeout": 120
            },
            "storage": {
                "data_dir": data_dir,
                "db_path": os.path.join(data_dir, "mail.db"),
                "attachments_dir": os.path.join(data_dir, "attachments")
            },
            "server": {"host": "127.0.0.1", "port": 8025},
            "triage": {
                "auto_trash_threshold": 2,
                "important_threshold": 7,
                "categories": ["urgent", "actionable", "fyi", "newsletter",
                                "spam", "receipt", "notification"],
                "bot_level": bot_level
            }
        }

        save_config(config)
        SETUP_FLAG.write_text(datetime.now().isoformat())

        # Initialize and start
        init_components()
        for account in CONFIG["accounts"]:
            if account.get("enabled"):
                db.upsert_account(account["id"], account["name"],
                                  account["email"], account)

        if sync_task:
            sync_task.cancel()
        global new_mail_event, main_loop
        new_mail_event = asyncio.Event()
        main_loop = asyncio.get_event_loop()
        sync_task = asyncio.create_task(sync_loop())
        _start_idle_watchers()

        return {"ok": True}

    except Exception as e:
        logger.error(f"Setup failed: {e}")
        return {"ok": False, "error": str(e)}


# --- Reading pane + AI assistant (seamless inbox) ---

def _email_to_json(em):
    return {
        "id": em["id"],
        "from_name": em.get("from_name") or em.get("from_addr") or "Unknown",
        "from_addr": em.get("from_addr") or "",
        "to_addr": em.get("to_addr") or "",
        "cc_addr": em.get("cc_addr") or "",
        "is_flagged": bool(em.get("is_flagged")),
        "subject": em.get("subject") or "(no subject)",
        "date": em.get("date") or "",
        "body_text": em.get("body_text") or "",
        "body_html": em.get("body_html") or "",
        "summary": em.get("summary") or "",
        "suggested_action": em.get("suggested_action") or "",
        "category": em.get("category") or "",
        "importance_score": em.get("importance_score"),
        "account_id": em.get("account_id"),
        "message_id": em.get("message_id"),
        "auto_trashed": bool(em.get("auto_trashed")),
        "attachments": [
            {"id": at.get("id"), "filename": at.get("filename"),
             "size_kb": round((at.get("size_bytes") or 0) / 1024, 1)}
            for at in em.get("attachments", [])
        ],
    }


@app.get("/api/email/{email_id}")
async def api_email(email_id: int):
    if not db:
        raise HTTPException(400, "Not configured")
    em = db.get_email(email_id)
    if not em:
        raise HTTPException(404, "Email not found")
    return _email_to_json(em)


@app.post("/api/assistant/compose")
async def api_assistant_compose(request: Request):
    """Draft a brand-new email body from a short brief (for Compose)."""
    data = await request.json()
    to = data.get("to", "")
    subject = data.get("subject", "")
    brief = (data.get("brief") or "").strip()
    if not brief:
        return {"ok": False, "error": "Tell the assistant what to say."}
    if not triager:
        return {"ok": False, "error": "AI not connected. Add an Ollama host in Settings."}
    prompt = (
        "Write a complete email body based on the user's brief. Output ONLY the "
        "email body — no subject line, no 'Here is', no placeholders like [Name] "
        "unless necessary. Warm, concise, professional.\n\n"
        f"Recipient: {to or 'the recipient'}\n"
        f"Subject: {subject or '(none given)'}\n"
        f"Brief: {brief}\n\nEmail body:"
    )
    try:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{triager.ollama_host}/api/generate",
                              json={"model": triager.model, "prompt": prompt,
                                    "stream": False, "options": {"temperature": 0.5, "num_predict": 500}},
                              timeout=aiohttp.ClientTimeout(total=triager.timeout)) as r:
                if r.status != 200:
                    return {"ok": False, "error": f"Ollama returned {r.status}"}
                result = await r.json()
        return {"ok": True, "text": (result.get("response") or "").strip()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/assistant/draft")
async def api_assistant_draft(request: Request):
    """Free-form AI assistant over one email: drafts replies, answers questions."""
    data = await request.json()
    email_id = data.get("email_id")
    instruction = (data.get("instruction") or "Draft a short reply.").strip()

    if not db:
        return {"ok": False, "error": "Not configured yet"}
    em = db.get_email(email_id) if email_id else None
    if not em:
        return {"ok": False, "error": "Email not found"}

    if not triager:
        return {"ok": False,
                "error": "AI is not connected. Add an Ollama host in setup to enable the assistant."}

    body = (em.get("body_text") or "")[:3000]
    prompt = (
        "You are an email assistant helping the user handle the email below. "
        "Follow the user's instruction. If drafting a reply, write only the reply body "
        "(no subject line, no preamble like 'Here is a draft'). Keep the user's voice: "
        "concise, warm, professional.\n\n"
        f"--- EMAIL ---\nFrom: {em.get('from_name')} <{em.get('from_addr')}>\n"
        f"Subject: {em.get('subject')}\n\n{body}\n--- END EMAIL ---\n\n"
        f"Instruction: {instruction}\n\nResponse:"
    )
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{triager.ollama_host}/api/generate",
                json={"model": triager.model, "prompt": prompt, "stream": False,
                      "options": {"temperature": 0.4, "num_predict": 400}},
                timeout=aiohttp.ClientTimeout(total=triager.timeout),
            ) as resp:
                if resp.status != 200:
                    return {"ok": False, "error": f"Ollama returned {resp.status}"}
                result = await resp.json()
        return {"ok": True, "text": (result.get("response") or "").strip()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --- Standard mail-client actions + folders ---

def _finalize_body(body):
    sig = (get_identity() or {}).get("signature", "")
    if sig and sig.strip():
        return (body or "").rstrip() + "\n\n" + sig
    return body


def _record_sent(account_id, msg):
    """Append a just-sent message to the Sent folder so it shows like a normal client."""
    if mailbox is None or msg is None:
        return
    try:
        raw = msg.as_bytes()
        mailbox.append_message(account_id, "sent", raw, seen=True)
    except Exception as e:
        logger.warning(f"record sent failed: {e}")


@app.get("/api/folders")
async def api_folders(account: str = None):
    if not db:
        return {"folders": [], "counts": {}}
    return {"folders": db.get_folders(account), "counts": db.get_folder_counts(account)}


@app.post("/api/folders/create")
async def api_create_folder(payload: dict):
    name = (payload.get("name") or "").strip()
    account_id = payload.get("account_id")
    if not name:
        return {"ok": False, "error": "Folder name required"}
    if not account_id:
        accts = db.get_accounts()
        account_id = accts[0]["id"] if accts else None
    if not account_id or not mailbox:
        return {"ok": False, "error": "No account"}
    ok, info = mailbox.create_folder(account_id, name)
    return {"ok": ok, "info": info}


@app.post("/api/email/{email_id}/read")
async def api_mark_read(email_id: int, payload: dict = None):
    read = True if payload is None else bool(payload.get("read", True))
    if mailbox:
        mailbox.set_read(email_id, read)
    elif db:
        db.set_read(email_id, read)
    return {"ok": True}


@app.post("/api/email/{email_id}/archive")
async def api_archive(email_id: int):
    if not mailbox:
        return {"ok": False, "error": "Not configured"}
    ok, info = mailbox.archive(email_id)
    return {"ok": ok, "info": info}


@app.post("/api/email/{email_id}/junk")
async def api_junk(email_id: int):
    if not mailbox:
        return {"ok": False, "error": "Not configured"}
    ok, info = mailbox.junk(email_id)
    return {"ok": ok, "info": info}


@app.post("/api/email/{email_id}/delete")
async def api_delete(email_id: int):
    if not mailbox:
        return {"ok": False, "error": "Not configured"}
    ok, info = mailbox.delete(email_id)
    return {"ok": ok, "info": info}


@app.post("/api/email/{email_id}/move")
async def api_move(email_id: int, payload: dict):
    role = payload.get("role")
    if not role or not mailbox:
        return {"ok": False, "error": "role required"}
    ok, info = mailbox.move_to_role(email_id, role)
    return {"ok": ok, "info": info}


@app.post("/api/drafts/save")
async def api_save_draft(payload: dict):
    """Build a draft message and append it to the Drafts folder."""
    if not mailbox or not sender_instance:
        return {"ok": False, "error": "Not configured"}
    accts = db.get_accounts()
    account_id = payload.get("account_id") or (accts[0]["id"] if accts else None)
    if not account_id:
        return {"ok": False, "error": "No account"}
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    acct = next((a for a in accts if a["id"] == account_id), None)
    msg = MIMEMultipart("alternative")
    msg["From"] = acct["email"] if acct else ""
    msg["To"] = payload.get("to", "")
    msg["Subject"] = payload.get("subject", "")
    msg.attach(MIMEText(payload.get("body", ""), "plain"))
    ok = mailbox.append_message(account_id, "drafts", msg.as_bytes(), seen=False)
    return {"ok": bool(ok)}


from fastapi.responses import FileResponse


@app.get("/api/attachments/{att_id}")
async def api_attachment(att_id: int):
    if not db:
        raise HTTPException(400, "Not configured")
    at = db.get_attachment(att_id)
    if not at or not at.get("local_path") or not os.path.exists(at["local_path"]):
        raise HTTPException(404, "Attachment not found")
    return FileResponse(at["local_path"], filename=at.get("filename") or "attachment",
                        media_type=at.get("content_type") or "application/octet-stream")


@app.post("/api/email/{email_id}/flag")
async def api_flag(email_id: int, payload: dict = None):
    flag = True if payload is None else bool(payload.get("flag", True))
    if mailbox:
        mailbox.set_flag(email_id, flag)
    elif db:
        db.set_flag(email_id, flag)
    return {"ok": True, "flagged": flag}


@app.post("/api/folders/empty")
async def api_empty_folder(payload: dict):
    role = payload.get("role")
    if role not in ("trash", "junk") or not mailbox:
        return {"ok": False, "error": "role must be trash or junk"}
    accts = db.get_accounts()
    ok_any = False
    for ac in accts:
        ok, _ = mailbox.empty_folder(ac["id"], role)
        ok_any = ok_any or ok
    return {"ok": ok_any}


@app.post("/api/bulk")
async def api_bulk(payload: dict):
    """Apply an action to many emails: {ids:[...], action: archive|delete|junk|read|unread|flag|unflag}"""
    ids = payload.get("ids") or []
    action = payload.get("action")
    if not ids or not mailbox:
        return {"ok": False, "error": "ids + action required"}
    done = 0
    for eid in ids:
        try:
            if action == "archive": mailbox.archive(eid)
            elif action == "delete": mailbox.delete(eid)
            elif action == "junk": mailbox.junk(eid)
            elif action == "read": mailbox.set_read(eid, True)
            elif action == "unread": mailbox.set_read(eid, False)
            elif action == "flag": mailbox.set_flag(eid, True)
            elif action == "unflag": mailbox.set_flag(eid, False)
            else: continue
            done += 1
        except Exception:
            pass
    return {"ok": True, "done": done}


# --- Agent API (v1): stable JSON surface for bots like Markus ---

async def require_api_key(x_api_key: str = Header(None),
                          authorization: str = Header(None)):
    """Accept key via X-API-Key or 'Authorization: Bearer <key>'."""
    supplied = x_api_key
    if not supplied and authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not supplied or supplied != get_api_key():
        raise HTTPException(401, "Invalid or missing API key")
    return True


def _agent_email(em, full=False):
    d = {
        "id": em["id"],
        "from_name": em.get("from_name") or "",
        "from_addr": em.get("from_addr") or "",
        "subject": em.get("subject") or "(no subject)",
        "date": em.get("date") or "",
        "category": em.get("category") or None,
        "importance": em.get("importance_score"),
        "summary": em.get("summary") or None,
        "bucket": ("auto_trashed" if em.get("auto_trashed")
                   else ("needs_you" if (em.get("importance_score") or 0) >= 7
                         else "pending")),
    }
    if full:
        d["to_addr"] = em.get("to_addr") or ""
        d["body"] = em.get("body_text") or ""
        d["suggested_action"] = em.get("suggested_action") or None
        d["account_id"] = em.get("account_id")
        d["message_id"] = em.get("message_id")
        d["attachments"] = [
            {"filename": at.get("filename"),
             "size_kb": round((at.get("size_bytes") or 0) / 1024, 1)}
            for at in em.get("attachments", [])
        ]
    return d


def _today_str():
    return datetime.now().strftime("%Y-%m-%d")


@app.get("/api/v1/whoami", dependencies=[Depends(require_api_key)])
async def v1_whoami():
    accts = db.get_accounts() if db else []
    return {"app": "DarkMail", "accounts": [a.get("email") for a in accts],
            "configured": is_setup_complete()}


@app.get("/api/v1/summary", dependencies=[Depends(require_api_key)])
async def v1_summary():
    if not db:
        return {"configured": False}
    stats = db.get_stats()
    emails = db.get_emails(limit=500)
    today = _today_str()
    todays = [e for e in emails if (e.get("date") or "")[:10] == today]
    needs = [e for e in emails if (e.get("importance_score") or 0) >= 7]
    return {
        "configured": True,
        "total": stats.get("total") or 0,
        "important": stats.get("important") or 0,
        "auto_trashed": stats.get("trashed") or 0,
        "pending_triage": stats.get("untriaged") or 0,
        "today_count": len(todays),
        "needs_you_count": len(needs),
        "today": [_agent_email(e) for e in todays[:25]],
    }


@app.get("/api/v1/emails", dependencies=[Depends(require_api_key)])
async def v1_emails(since: str = None, unread_only: bool = False,
                    sender: str = None, bucket: str = None,
                    search: str = None, limit: int = 50):
    """List emails. Filters: since=YYYY-MM-DD | today, sender substring,
    bucket=needs_you|pending|auto_trashed, search text."""
    if not db:
        return {"emails": []}
    include_trashed = (bucket == "auto_trashed")
    rows = db.get_emails(search=search, limit=max(1, min(limit, 500)),
                         include_trashed=include_trashed)
    if since == "today":
        since = _today_str()
    out = []
    for e in rows:
        if since and (e.get("date") or "")[:10] < since:
            continue
        if sender and sender.lower() not in ((e.get("from_name") or "") + " " +
                                             (e.get("from_addr") or "")).lower():
            continue
        b = ("auto_trashed" if e.get("auto_trashed")
             else ("needs_you" if (e.get("importance_score") or 0) >= 7 else "pending"))
        if bucket and b != bucket:
            continue
        out.append(_agent_email(e))
    return {"count": len(out), "emails": out}


@app.get("/api/v1/emails/{email_id}", dependencies=[Depends(require_api_key)])
async def v1_email(email_id: int):
    if not db:
        raise HTTPException(400, "Not configured")
    em = db.get_email(email_id)
    if not em:
        raise HTTPException(404, "Email not found")
    return _agent_email(em, full=True)


@app.post("/api/v1/sync", dependencies=[Depends(require_api_key)])
async def v1_sync():
    if not fetcher:
        return {"ok": False, "error": "Not configured"}
    results = fetcher.fetch_all(days_back=60)
    total = sum(results.values())
    triaged = 0
    if total > 0:
        triaged = await triager.triage_pending(limit=50)
    return {"ok": True, "fetched": total, "triaged": triaged,
            "errors": list(getattr(fetcher, "last_errors", {}).values())}


@app.post("/api/v1/send", dependencies=[Depends(require_api_key)])
async def v1_send(payload: dict):
    """Send a new email. Body: {to, subject, body, account_id?}"""
    if not sender_instance:
        return {"ok": False, "error": "Not configured"}
    accts = db.get_accounts()
    account_id = payload.get("account_id") or (accts[0]["id"] if accts else None)
    if not account_id:
        return {"ok": False, "error": "No account configured"}
    ok = sender_instance.send(account_id, resolve_handle(payload.get("to", "")),
                              payload.get("subject", ""),
                              body_text=_finalize_body(payload.get("body", "")))
    if ok:
        _record_sent(account_id, ok)
    return {"ok": bool(ok)}


@app.post("/api/v1/emails/{email_id}/reply", dependencies=[Depends(require_api_key)])
async def v1_reply(email_id: int, payload: dict = None):
    """Reply to an email. Body: {body} to send verbatim, or {instruction}
    to have the AI draft + send (full-control agent)."""
    payload = payload or {}
    em = db.get_email(email_id) if db else None
    if not em:
        return {"ok": False, "error": "Email not found"}
    body = payload.get("body")
    if not body and payload.get("instruction"):
        if not triager:
            return {"ok": False, "error": "AI not connected for drafting"}
        import aiohttp
        prompt = ("Write only the reply body (no subject, no preamble). "
                  f"Instruction: {payload['instruction']}\n\nEmail from "
                  f"{em.get('from_name')}: {(em.get('body_text') or '')[:2000]}\n\nReply:")
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(f"{triager.ollama_host}/api/generate",
                                  json={"model": triager.model, "prompt": prompt,
                                        "stream": False, "options": {"temperature": 0.4}},
                                  timeout=aiohttp.ClientTimeout(total=triager.timeout)) as r:
                    body = (await r.json()).get("response", "").strip()
        except Exception as e:
            return {"ok": False, "error": str(e)}
    if not body:
        return {"ok": False, "error": "Provide body or instruction"}
    ok = sender_instance.send(em.get("account_id"), em.get("from_addr"),
                              "Re: " + (em.get("subject") or ""),
                              body_text=_finalize_body(body),
                              reply_to_message_id=em.get("message_id"))
    if ok:
        _record_sent(em.get("account_id"), ok)
    return {"ok": bool(ok), "sent_body": body}


@app.post("/api/v1/emails/{email_id}/trash", dependencies=[Depends(require_api_key)])
async def v1_trash(email_id: int):
    db.trash_email(email_id)
    return {"ok": True}


@app.post("/api/v1/emails/{email_id}/restore", dependencies=[Depends(require_api_key)])
async def v1_restore(email_id: int):
    db.untrash_email(email_id)
    return {"ok": True}


@app.post("/api/v1/triage", dependencies=[Depends(require_api_key)])
async def v1_triage(payload: dict = None):
    payload = payload or {}
    if not triager:
        return {"ok": False, "error": "AI not connected"}
    n = await triager.triage_pending(limit=int(payload.get("limit", 50)))
    return {"ok": True, "triaged": n}


# --- Main routes ---

@app.get("/", response_class=HTMLResponse)
async def inbox(request: Request, account: str = None, category: str = None,
                search: str = None, page: int = 1):
    if not is_setup_complete():
        return RedirectResponse("/setup")

    limit = 100
    # Triage view is INBOX-only (Sent/Drafts/etc. have their own folders now)
    emails = db.get_emails(
        account_id=account, category=category, folder="INBOX",
        search=search, limit=limit
    )
    stats = db.get_stats(account_id=account)
    accounts = db.get_accounts()
    folders = db.get_folders(account)
    folder_counts = db.get_folder_counts(account)

    important_threshold = 7
    needs_you, pending = [], []
    for em in emails:
        score = em.get("importance_score")
        if score is not None and score >= important_threshold:
            needs_you.append(em)
        else:
            pending.append(em)

    greeting = _greeting_name(accounts)
    return templates.TemplateResponse("triage.html", {
        "request": request,
        "needs_you": needs_you,
        "pending": pending,
        "stats": stats,
        "accounts": accounts,
        "folders": folders,
        "folder_counts": folder_counts,
        "active": "triage",
        "greeting": greeting,
        "total_synced": stats.get("total") or 0,
        "search": search or "",
    })


def _greeting_name(accounts):
    import datetime as _dt
    h = _dt.datetime.now().hour
    part = "morning" if h < 12 else ("afternoon" if h < 18 else "evening")
    name = ""
    if accounts:
        local = accounts[0]["email"].split("@")[0]
        name = local.split(".")[0].split("-")[0].title()
    return f"Good {part}" + (f", {name}" if name else "")


@app.get("/messages", response_class=HTMLResponse)
async def messages_view(request: Request, account: str = None, to: str = None):
    if not is_setup_complete():
        return RedirectResponse("/setup")
    accounts = db.get_accounts()
    my_emails = {a["email"].lower() for a in accounts}
    dms = db.get_dm_emails(account)
    directory = get_directory()
    email_to_handle = {e["email"].lower(): e for e in directory}

    # Group DMs by counterparty email
    convos = {}
    for em in dms:
        frm = (em.get("from_addr") or "").lower()
        to_addr = (em.get("to_addr") or "").lower()
        mine = frm in my_emails
        other = to_addr if mine else frm
        # extract bare address from possible "Name <addr>"
        if "<" in other and ">" in other:
            other = other.split("<")[1].split(">")[0].strip()
        other = other.strip().lower()
        if not other:
            continue
        info = email_to_handle.get(other, {})
        key = info.get("handle") or other
        c = convos.setdefault(key, {"handle": info.get("handle"), "email": other,
                                    "name": info.get("name") or other, "messages": []})
        subj = em.get("subject") or ""
        text = em.get("body_text") or ""
        # strip our [DM] subject noise from body if present
        c["messages"].append({
            "mine": mine, "text": text, "date": em.get("date") or "",
            "from": em.get("from_name") or em.get("from_addr"),
        })

    # Include directory people with no history yet, so you can start a DM
    for e in directory:
        k = e["handle"]
        if k not in convos and e["email"].lower() not in my_emails:
            convos[k] = {"handle": k, "email": e["email"], "name": e.get("name") or k, "messages": []}

    convo_list = sorted(convos.values(),
                        key=lambda c: (c["messages"][-1]["date"] if c["messages"] else ""),
                        reverse=True)
    active_to = to or (convo_list[0]["handle"] or convo_list[0]["email"] if convo_list else None)

    return templates.TemplateResponse("messages.html", {
        "request": request, "accounts": accounts,
        "folders": db.get_folders(account), "folder_counts": db.get_folder_counts(account),
        "stats": db.get_stats(account_id=account), "active": "messages",
        "convos": convo_list, "active_to": active_to, "identity": get_identity(),
    })


@app.post("/api/messages/send")
async def api_messages_send(payload: dict):
    """Send a DarkMail direct message (email tagged X-DarkMail-DM)."""
    if not sender_instance:
        return {"ok": False, "error": "Not configured"}
    accts = db.get_accounts()
    account_id = payload.get("account_id") or (accts[0]["id"] if accts else None)
    if not account_id:
        return {"ok": False, "error": "No account"}
    to_token = payload.get("to", "")
    to_addr = resolve_handle(to_token)
    body = payload.get("body", "")
    if not to_addr or "@" not in to_addr:
        return {"ok": False, "error": f"Unknown handle: {to_token}"}
    ident = get_identity()
    frm_handle = ident.get("handle") or "me"
    subject = f"[DM] message from @{frm_handle}"
    ok = sender_instance.send(account_id, to_addr, subject, body_text=body,
                              extra_headers={"X-DarkMail-DM": "1"})
    if ok:
        _record_sent(account_id, ok)
    return {"ok": bool(ok)}


@app.get("/flagged", response_class=HTMLResponse)
async def flagged_view(request: Request, account: str = None):
    if not is_setup_complete():
        return RedirectResponse("/setup")
    accounts = db.get_accounts()
    emails = db.get_flagged_emails(account)
    return templates.TemplateResponse("folder.html", {
        "request": request, "emails": emails,
        "folder": {"name": "__flagged__", "display": "Flagged", "role": "flagged"},
        "folders": db.get_folders(account), "folder_counts": db.get_folder_counts(account),
        "stats": db.get_stats(account_id=account), "accounts": accounts,
        "active": "flagged", "search": "", "open_id": None,
        "mark_read": get_prefs().get("mark_read_on_open", True),
    })


@app.get("/folder", response_class=HTMLResponse)
async def folder_view(request: Request, name: str = "INBOX", account: str = None,
                      search: str = None, open: int = None):
    if not is_setup_complete():
        return RedirectResponse("/setup")
    accounts = db.get_accounts()
    emails = db.get_folder_emails(account, name, limit=200, search=search)
    folders = db.get_folders(account)
    folder_counts = db.get_folder_counts(account)
    stats = db.get_stats(account_id=account)
    meta = next((f for f in folders if f["name"] == name), {"name": name, "display": name, "role": "custom"})
    return templates.TemplateResponse("folder.html", {
        "request": request,
        "emails": emails,
        "folder": meta,
        "folders": folders,
        "folder_counts": folder_counts,
        "stats": stats,
        "accounts": accounts,
        "active": "folder:" + name,
        "search": search or "",
        "open_id": open,
        "mark_read": get_prefs().get("mark_read_on_open", True),
    })


@app.get("/email/{email_id}")
async def view_email(email_id: int):
    # Emails now open inline in the reading pane; deep-link into the inbox
    # with this message pre-selected instead of the old standalone page.
    if not db:
        return RedirectResponse("/setup")
    return RedirectResponse(f"/?open={email_id}")


@app.get("/trash", response_class=HTMLResponse)
async def trash_view(request: Request, account: str = None, page: int = 1):
    if not db:
        return RedirectResponse("/setup")
    limit = 30
    offset = (page - 1) * limit
    emails = db.get_emails(account_id=account, limit=limit, offset=offset,
                           include_trashed=True)
    trashed = [e for e in emails if e.get("auto_trashed")]
    accounts = db.get_accounts()
    stats = db.get_stats(account_id=account)
    return templates.TemplateResponse("trash.html", {
        "request": request,
        "emails": trashed,
        "accounts": accounts,
        "stats": stats,
        "folders": db.get_folders(account),
        "folder_counts": db.get_folder_counts(account),
        "active": "trash",
        "current_account": account,
        "page": page
    })


@app.post("/api/trash/{email_id}")
async def api_trash(email_id: int):
    db.trash_email(email_id)
    return {"ok": True}


@app.post("/api/untrash/{email_id}")
async def api_untrash(email_id: int):
    db.untrash_email(email_id)
    return {"ok": True}


@app.post("/api/label/{email_id}")
async def api_label(email_id: int, label: str = Form(...)):
    db.add_label(email_id, label)
    return {"ok": True}


@app.post("/api/send")
async def api_send(account_id: str = Form(...), to: str = Form(...),
                   subject: str = Form(...), body: str = Form(...),
                   reply_to: str = Form(None)):
    success = sender_instance.send(account_id, to, subject, body_text=body,
                                   reply_to_message_id=reply_to)
    if success:
        return {"ok": True}
    raise HTTPException(500, "Send failed")


@app.post("/api/sync")
async def api_sync():
    """Manual sync trigger."""
    if not fetcher:
        return {"error": "Not configured yet"}
    results = fetcher.fetch_all(days_back=60)
    total = sum(results.values())
    triaged = 0
    if total > 0:
        triaged = await triager.triage_pending(limit=50)
    errors = list(getattr(fetcher, "last_errors", {}).values())
    return {"fetched": total, "triaged": triaged, "results": results, "errors": errors}


@app.get("/api/notifications/drain")
async def api_notifications_drain():
    """Native shell polls this to post queued notifications (menu-bar agent)."""
    try:
        import notifications as _n
        sound = bool(get_prefs().get("sound", True))
        items = _n.drain()
        for it in items:
            it["sound"] = sound
        return {"items": items}
    except Exception:
        return {"items": []}


@app.get("/health")
async def health():
    """Unauthenticated readiness probe for the native shell to poll."""
    return {"ok": True, "app": "DarkMail", "configured": is_setup_complete()}


@app.get("/api/stats")
async def api_stats(account: str = None):
    if not db:
        return {"stats": {}, "categories": {}}
    stats = db.get_stats(account_id=account)
    categories = db.get_category_counts(account_id=account)
    return {"stats": stats, "categories": categories}


@app.post("/api/retriage/{email_id}")
async def api_retriage(email_id: int):
    em = db.get_email(email_id)
    if not em:
        raise HTTPException(404, "Email not found")
    result = await triager.triage_email(em)
    db.save_triage(
        email_id=email_id,
        importance_score=result["importance_score"],
        category=result["category"],
        summary=result["summary"],
        suggested_action=result["suggested_action"],
        auto_trashed=result["importance_score"] <= triager.auto_trash_threshold,
        model_used=triager.model
    )
    return {"ok": True, "triage": result}


@app.post("/api/accounts/add")
async def api_add_account(request: Request):
    """Add another email account."""
    data = await request.json()
    email_addr = data.get("email", "")
    account_id = re.sub(r'[^a-z0-9]', '-', email_addr.lower().split('@')[0])
    account_name = email_addr.split('@')[1].split('.')[0].title()
    env_var = f"EMAIL_PASS_{account_id.upper().replace('-', '_')}"
    os.environ[env_var] = data.get("password", "")

    creds_dir = BASE_DIR / "credentials"
    creds_dir.mkdir(exist_ok=True)
    creds_file = creds_dir / f"{account_id}.txt"
    creds_file.write_text(data.get("password", ""))
    creds_file.chmod(0o600)

    new_account = {
        "id": account_id,
        "name": f"{account_name} - {email_addr}",
        "email": email_addr,
        "imap": {"host": data.get("imap_host"), "port": 993, "ssl": True},
        "smtp": {"host": data.get("smtp_host"), "port": 465, "ssl": True},
        "password_env": env_var,
        "check_interval_minutes": 5,
        "enabled": True
    }

    CONFIG["accounts"] = [ac for ac in CONFIG.get("accounts", [])
                          if (ac.get("email") or "").lower() != email_addr.lower()]
    CONFIG["accounts"].append(new_account)
    save_config(CONFIG)
    init_components()
    db.upsert_account(account_id, new_account["name"], email_addr, new_account)

    return {"ok": True, "account_id": account_id}


@app.get("/preferences", response_class=HTMLResponse)
async def preferences_page(request: Request):
    cfg = load_config()
    return templates.TemplateResponse("preferences.html", {
        "request": request,
        "accounts": cfg.get("accounts", []),
        "ollama": cfg.get("ollama", {}),
        "prefs": get_prefs(),
        "identity": get_identity(),
        "directory": get_directory(),
        "api_key": get_api_key(),
    })


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    cfg = load_config()
    accounts = cfg.get("accounts", [])
    ollama = cfg.get("ollama", {})
    triage = cfg.get("triage", {})
    stats = db.get_stats() if db else {}
    return templates.TemplateResponse("settings.html", {
        "request": request,
        "accounts": accounts,
        "ollama": ollama,
        "triage": triage,
        "stats": stats,
        "folders": db.get_folders() if db else [],
        "folder_counts": db.get_folder_counts() if db else {},
        "active": "settings",
        "api_key": get_api_key(),
        "identity": get_identity(),
        "prefs": get_prefs(),
        "directory": [e for e in get_directory()],
    })


@app.post("/api/settings/add_account")
async def api_settings_add_account(request: Request):
    """Add an email account from Settings. Handles the very first account
    (writes setup flag, starts sync) as well as additional ones."""
    global sync_task
    data = await request.json()
    email_addr = (data.get("email") or "").strip()
    password = data.get("password") or ""
    imap_host = data.get("imap_host") or ""
    smtp_host = data.get("smtp_host") or ""
    if not email_addr or "@" not in email_addr or not password or not imap_host:
        return {"ok": False, "error": "Email, password and IMAP host are required."}

    try:
        account_id = re.sub(r'[^a-z0-9]', '-', email_addr.lower().split('@')[0])
        account_name = email_addr.split('@')[1].split('.')[0].title()
        env_var = f"EMAIL_PASS_{account_id.upper().replace('-', '_')}"
        os.environ[env_var] = password

        creds_dir = BASE_DIR / "credentials"
        creds_dir.mkdir(exist_ok=True)
        creds_file = creds_dir / f"{account_id}.txt"
        creds_file.write_text(password)
        creds_file.chmod(0o600)

        cfg = load_config()
        cfg.setdefault("accounts", [])
        # replace any existing entry with the same id OR the same email address
        cfg["accounts"] = [ac for ac in cfg["accounts"]
                           if ac.get("id") != account_id
                           and (ac.get("email") or "").lower() != email_addr.lower()]
        cfg["accounts"].append({
            "id": account_id,
            "name": f"{account_name} - {email_addr}",
            "email": email_addr,
            "imap": {"host": imap_host, "port": 993, "ssl": True},
            "smtp": {"host": smtp_host or imap_host.replace("imap", "smtp"), "port": 465, "ssl": True},
            "password_env": env_var,
            "check_interval_minutes": 5,
            "enabled": True,
        })
        cfg.setdefault("storage", {
            "data_dir": str(BASE_DIR / "data"),
            "db_path": str(BASE_DIR / "data" / "mail.db"),
            "attachments_dir": str(BASE_DIR / "data" / "attachments"),
        })
        save_config(cfg)
        SETUP_FLAG.write_text(datetime.now().isoformat())

        init_components()
        for account in CONFIG["accounts"]:
            if account.get("enabled"):
                db.upsert_account(account["id"], account["name"], account["email"], account)

        if sync_task:
            sync_task.cancel()
        global new_mail_event, main_loop
        new_mail_event = asyncio.Event()
        main_loop = asyncio.get_event_loop()
        sync_task = asyncio.create_task(sync_loop())
        _start_idle_watchers()
        return {"ok": True, "account_id": account_id}
    except Exception as e:
        logger.error(f"Add account failed: {e}")
        return {"ok": False, "error": str(e)}


@app.post("/api/settings/remove_account")
async def api_settings_remove_account(request: Request):
    global sync_task
    data = await request.json()
    account_id = data.get("id")
    if not account_id:
        return {"ok": False, "error": "Missing account id"}
    try:
        cfg = load_config()
        cfg["accounts"] = [ac for ac in cfg.get("accounts", []) if ac.get("id") != account_id]
        save_config(cfg)
        creds_file = BASE_DIR / "credentials" / f"{account_id}.txt"
        if creds_file.exists():
            creds_file.unlink()
        if cfg["accounts"]:
            init_components()
            if sync_task:
                sync_task.cancel()
            global new_mail_event, main_loop
        new_mail_event = asyncio.Event()
        main_loop = asyncio.get_event_loop()
        sync_task = asyncio.create_task(sync_loop())
        _start_idle_watchers()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/settings/identity")
async def api_settings_identity(request: Request):
    data = await request.json()
    cfg = load_config()
    ident = cfg.get("identity", {})
    for k in ("handle", "display_name", "signature"):
        if k in data:
            v = data[k]
            if k == "handle":
                v = (v or "").strip().lstrip("@").lower()
            ident[k] = v
    cfg["identity"] = ident
    save_config(cfg)
    return {"ok": True, "identity": ident}


@app.post("/api/settings/prefs")
async def api_settings_prefs(request: Request):
    global sync_task
    data = await request.json()
    cfg = load_config()
    prefs = dict(DEFAULT_PREFS); prefs.update(cfg.get("prefs", {}))
    if "sync_interval_minutes" in data:
        try:
            prefs["sync_interval_minutes"] = max(0, int(data["sync_interval_minutes"]))
        except (TypeError, ValueError):
            pass
    if "notifications" in data:
        prefs["notifications"] = bool(data["notifications"])
        try:
            import notifications as _n; _n.set_enabled(prefs["notifications"])
        except Exception:
            pass
    if "mark_read_on_open" in data:
        prefs["mark_read_on_open"] = bool(data["mark_read_on_open"])
    if "sound" in data:
        prefs["sound"] = bool(data["sound"])
    if "unread_scope" in data and data["unread_scope"] in ("inbox", "all"):
        prefs["unread_scope"] = data["unread_scope"]
    if "notif_scope" in data and data["notif_scope"] in ("inbox", "all", "off"):
        prefs["notif_scope"] = data["notif_scope"]
    if "hide_avatars" in data:
        prefs["hide_avatars"] = bool(data["hide_avatars"])
    if "theme" in data and data["theme"] in ("light", "dark"):
        prefs["theme"] = data["theme"]
    cfg["prefs"] = prefs
    save_config(cfg)
    return {"ok": True, "prefs": prefs}


@app.post("/api/settings/directory/add")
async def api_directory_add(request: Request):
    data = await request.json()
    handle = (data.get("handle") or "").strip().lstrip("@").lower()
    email_addr = (data.get("email") or "").strip()
    name = (data.get("name") or "").strip() or handle.title()
    if not handle or "@" not in email_addr:
        return {"ok": False, "error": "Handle and a valid email are required"}
    cfg = load_config()
    d = [e for e in cfg.get("directory", []) if e.get("handle") != handle]
    d.append({"handle": handle, "email": email_addr, "name": name})
    cfg["directory"] = d
    save_config(cfg)
    return {"ok": True}


@app.post("/api/settings/directory/remove")
async def api_directory_remove(request: Request):
    data = await request.json()
    handle = (data.get("handle") or "").strip().lstrip("@").lower()
    cfg = load_config()
    cfg["directory"] = [e for e in cfg.get("directory", []) if e.get("handle") != handle]
    save_config(cfg)
    return {"ok": True}


@app.post("/api/settings/regenerate_key")
async def api_regenerate_key(_: bool = Depends(require_api_key)):
    """Rotate the agent API key (requires the current key)."""
    import secrets
    global API_KEY_FILE
    if API_KEY_FILE is None:
        API_KEY_FILE = CONFIG_PATH.parent / "api_key.txt"
    k = "dm_" + secrets.token_urlsafe(24)
    API_KEY_FILE.write_text(k)
    API_KEY_FILE.chmod(0o600)
    return {"ok": True, "api_key": k}


@app.post("/api/settings/ai")
async def api_settings_ai(request: Request):
    data = await request.json()
    try:
        cfg = load_config()
        cfg.setdefault("ollama", {})
        if data.get("host"):
            cfg["ollama"]["host"] = data["host"].rstrip("/")
        if data.get("model"):
            cfg["ollama"]["model"] = data["model"]
        save_config(cfg)
        if is_setup_complete():
            init_components()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


if __name__ == "__main__":
    import uvicorn

    # Load passwords from credentials files on startup
    creds_dir = BASE_DIR / "credentials"
    if creds_dir.exists():
        for cred_file in creds_dir.glob("*.txt"):
            account_id = cred_file.stem
            env_var = f"EMAIL_PASS_{account_id.upper().replace('-', '_')}"
            if env_var not in os.environ:
                os.environ[env_var] = cred_file.read_text().strip()

    uvicorn.run(app, host=CONFIG["server"]["host"],
                port=CONFIG["server"]["port"])
