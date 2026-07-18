"""FastAPI web app for DarkMail — email for humans and their bots."""

import json
import os
import asyncio
import logging
import re
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request, Query, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from database import MailDB
from fetcher import EmailFetcher
from triager import EmailTriager
from sender import EmailSender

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


def init_components():
    global db, fetcher, triager, sender_instance, CONFIG
    CONFIG = load_config()
    storage = CONFIG["storage"]
    os.makedirs(os.path.dirname(storage["db_path"]), exist_ok=True)
    os.makedirs(storage.get("attachments_dir", ""), exist_ok=True)
    db = MailDB(storage["db_path"])
    fetcher = EmailFetcher(db, CONFIG)
    triager = EmailTriager(db, CONFIG)
    sender_instance = EmailSender(CONFIG)


if is_setup_complete():
    init_components()

app = FastAPI(title="DarkMail", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

sync_task = None


# --- Background sync task ---

async def sync_loop():
    """Background loop: fetch new mail and triage it."""
    if not CONFIG.get("accounts"):
        return
    min_interval = min(
        (a.get("check_interval_minutes", 5)
         for a in CONFIG["accounts"] if a.get("enabled")),
        default=5
    )
    while True:
        try:
            logger.info("Starting email sync...")
            results = fetcher.fetch_all(days_back=60)
            total_new = sum(results.values())
            if total_new > 0:
                logger.info(f"Fetched {total_new} new emails, running triage...")
                await triager.triage_pending(limit=50)
            else:
                logger.info("No new emails")
        except Exception as e:
            logger.error(f"Sync error: {e}")
        await asyncio.sleep(min_interval * 60)


@app.on_event("startup")
async def startup():
    global sync_task
    if is_setup_complete() and db:
        for account in CONFIG["accounts"]:
            if account.get("enabled"):
                db.upsert_account(account["id"], account["name"],
                                  account["email"], account)
        sync_task = asyncio.create_task(sync_loop())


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
        sync_task = asyncio.create_task(sync_loop())

        return {"ok": True}

    except Exception as e:
        logger.error(f"Setup failed: {e}")
        return {"ok": False, "error": str(e)}


# --- Main routes ---

@app.get("/", response_class=HTMLResponse)
async def inbox(request: Request, account: str = None, category: str = None,
                search: str = None, page: int = 1):
    if not is_setup_complete():
        return RedirectResponse("/setup")

    limit = 30
    offset = (page - 1) * limit
    emails = db.get_emails(
        account_id=account, category=category,
        search=search, limit=limit, offset=offset
    )
    stats = db.get_stats(account_id=account)
    categories = db.get_category_counts(account_id=account)
    accounts = db.get_accounts()

    return templates.TemplateResponse("inbox.html", {
        "request": request,
        "emails": emails,
        "stats": stats,
        "categories": categories,
        "accounts": accounts,
        "current_account": account,
        "current_category": category,
        "search": search or "",
        "page": page,
        "has_more": len(emails) >= limit
    })


@app.get("/email/{email_id}", response_class=HTMLResponse)
async def view_email(request: Request, email_id: int):
    if not db:
        return RedirectResponse("/setup")
    em = db.get_email(email_id)
    if not em:
        raise HTTPException(404, "Email not found")
    return templates.TemplateResponse("email_detail.html", {
        "request": request,
        "email": em
    })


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
    return templates.TemplateResponse("trash.html", {
        "request": request,
        "emails": trashed,
        "accounts": accounts,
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
    return {"fetched": total, "triaged": triaged, "results": results}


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

    CONFIG["accounts"].append(new_account)
    save_config(CONFIG)
    init_components()
    db.upsert_account(account_id, new_account["name"], email_addr, new_account)

    return {"ok": True, "account_id": account_id}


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
