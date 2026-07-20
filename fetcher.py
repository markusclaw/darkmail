"""IMAP email fetcher. Connects to configured accounts and pulls new messages."""

import email
import email.header
import email.utils
import os
import logging
from datetime import datetime, timedelta
from imapclient import IMAPClient
from bs4 import BeautifulSoup

from database import MailDB

logger = logging.getLogger("markus-mail.fetcher")

# Which special-use flag / name maps to which role + friendly label.
SPECIAL_FLAGS = {
    b"\\Sent": ("sent", "Sent"),
    b"\\Drafts": ("drafts", "Drafts"),
    b"\\Junk": ("junk", "Junk"),
    b"\\Trash": ("trash", "Trash"),
    b"\\Archive": ("archive", "Archive"),
}
NAME_ROLES = {
    "inbox": ("inbox", "Inbox"),
    "sent": ("sent", "Sent"), "sent items": ("sent", "Sent"), "sent mail": ("sent", "Sent"),
    "drafts": ("drafts", "Drafts"),
    "junk": ("junk", "Junk"), "spam": ("junk", "Junk"), "junk e-mail": ("junk", "Junk"),
    "trash": ("trash", "Trash"), "deleted": ("trash", "Trash"), "deleted items": ("trash", "Trash"), "deleted messages": ("trash", "Trash"),
    "archive": ("archive", "Archive"), "all mail": ("archive", "Archive"),
}
# Folders we pull mail from (Trash/Junk included so their views work).
SYNC_ROLES = {"inbox", "sent", "drafts", "junk", "archive", "trash", "custom"}


def classify_folder(flags, name):
    """Return (role, display) for an IMAP folder."""
    for fl in (flags or ()):
        fb = fl if isinstance(fl, bytes) else str(fl).encode()
        if fb in SPECIAL_FLAGS:
            return SPECIAL_FLAGS[fb]
    leaf = name.split("/")[-1].split(".")[-1]
    role_disp = NAME_ROLES.get(leaf.lower())
    if role_disp:
        return role_disp
    if name.lower() == "inbox":
        return ("inbox", "Inbox")
    return ("custom", leaf)


class EmailFetcher:
    def __init__(self, db: MailDB, config: dict):
        self.db = db
        self.config = config
        self.last_errors = {}

    def _decode_header(self, header_value):
        if not header_value:
            return ""
        decoded = email.header.decode_header(header_value)
        parts = []
        for part, charset in decoded:
            if isinstance(part, bytes):
                parts.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                parts.append(part)
        return " ".join(parts)

    def _parse_address(self, addr_str):
        if not addr_str:
            return "", ""
        name, addr = email.utils.parseaddr(addr_str)
        return self._decode_header(name), addr

    def _extract_body(self, msg):
        text_body = ""
        html_body = ""

        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                disposition = str(part.get("Content-Disposition", ""))
                if "attachment" in disposition:
                    continue
                try:
                    payload = part.get_payload(decode=True)
                    if payload is None:
                        continue
                    charset = part.get_content_charset() or "utf-8"
                    decoded = payload.decode(charset, errors="replace")
                    if content_type == "text/plain":
                        text_body = decoded
                    elif content_type == "text/html":
                        html_body = decoded
                except Exception as e:
                    logger.warning(f"Failed to decode part: {e}")
        else:
            try:
                payload = msg.get_payload(decode=True)
                if payload:
                    charset = msg.get_content_charset() or "utf-8"
                    decoded = payload.decode(charset, errors="replace")
                    if msg.get_content_type() == "text/html":
                        html_body = decoded
                    else:
                        text_body = decoded
            except Exception as e:
                logger.warning(f"Failed to decode body: {e}")

        if not text_body and html_body:
            soup = BeautifulSoup(html_body, "html.parser")
            text_body = soup.get_text(separator="\n", strip=True)

        return text_body, html_body

    def _extract_attachments(self, msg, email_id: int, account_id: str):
        attachments_dir = self.config["storage"]["attachments_dir"]
        account_dir = os.path.join(attachments_dir, account_id)
        os.makedirs(account_dir, exist_ok=True)

        if not msg.is_multipart():
            return

        for part in msg.walk():
            disposition = str(part.get("Content-Disposition", ""))
            if "attachment" not in disposition:
                continue

            filename = part.get_filename()
            if not filename:
                continue
            filename = self._decode_header(filename)
            safe_name = f"{email_id}_{filename.replace('/', '_')}"
            local_path = os.path.join(account_dir, safe_name)

            try:
                payload = part.get_payload(decode=True)
                if payload:
                    with open(local_path, "wb") as f:
                        f.write(payload)
                    self.db.insert_attachment(
                        email_id=email_id,
                        filename=filename,
                        content_type=part.get_content_type(),
                        size_bytes=len(payload),
                        local_path=local_path
                    )
                    logger.info(f"  Saved attachment: {filename} ({len(payload)} bytes)")
            except Exception as e:
                logger.warning(f"  Failed to save attachment {filename}: {e}")

    def fetch_account(self, account_config: dict, days_back: int = 30) -> int:
        account_id = account_config["id"]
        imap_cfg = account_config["imap"]
        password = os.environ.get(account_config["password_env"], "")

        if not password:
            msg = (f"No saved password for {account_config.get('email', account_id)}. "
                   f"Re-add the account in Settings to store it.")
            logger.error(msg)
            self.last_errors[account_id] = msg
            return 0

        logger.info(f"Connecting to {imap_cfg['host']}:{imap_cfg['port']} "
                     f"for {account_config['email']}...")

        total_new = 0
        try:
            with IMAPClient(imap_cfg["host"], port=imap_cfg["port"],
                            ssl=imap_cfg.get("ssl", True)) as client:
                client.login(account_config["email"], password)

                # Discover + classify folders, record them for the sidebar.
                try:
                    listing = client.list_folders()
                except Exception as e:
                    logger.warning(f"list_folders failed: {e}")
                    listing = [((), "/", "INBOX")]

                to_sync = []
                for flags, delim, name in listing:
                    role, display = classify_folder(flags, name)
                    self.db.upsert_folder(account_id, name, display, role)
                    if role in SYNC_ROLES:
                        to_sync.append((name, role))

                # Always sync INBOX even if the server didn't flag it.
                if not any(r == "inbox" for _, r in to_sync):
                    self.db.upsert_folder(account_id, "INBOX", "Inbox", "inbox")
                    to_sync.insert(0, ("INBOX", "inbox"))

                # Inbox first, then the rest.
                to_sync.sort(key=lambda x: 0 if x[1] == "inbox" else 1)

                for name, role in to_sync:
                    cap = 400 if role == "inbox" else 150
                    total_new += self._fetch_folder(client, account_id, name,
                                                    days_back, cap=cap)

                self.db.update_last_sync(account_id)
                logger.info(f"Sync complete for {account_id}: {total_new} new messages")

        except Exception as e:
            msg = f"Login failed for {account_config.get('email', account_id)}: {e}"
            logger.error(msg)
            self.last_errors[account_id] = msg

        return total_new

    def _fetch_folder(self, client, account_id, folder_name, days_back, cap=200) -> int:
        try:
            client.select_folder(folder_name, readonly=True)
        except Exception as e:
            logger.warning(f"  Skip folder {folder_name}: {e}")
            return 0
        try:
            since_date = (datetime.now() - timedelta(days=days_back)).strftime("%d-%b-%Y")
            uids = client.search(["SINCE", since_date]) or []
        except Exception as e:
            logger.warning(f"  Search failed in {folder_name}: {e}")
            return 0
        if not uids:
            return 0
        uids = sorted(uids)[-cap:]  # most recent up to cap

        # Sync read/unread flags for everything in range (cheap).
        try:
            flagdata = client.fetch(uids, ["FLAGS"])
        except Exception:
            flagdata = {}

        new_count = 0
        for uid in uids:
            seen = b"\\Seen" in (flagdata.get(uid, {}).get(b"FLAGS", ()) or ())
            if self.db.email_exists(account_id, uid, folder_name):
                self.db.set_read_by_uid(account_id, uid, folder_name, seen)
                flagged = b"\\Flagged" in (flagdata.get(uid, {}).get(b"FLAGS", ()) or ())
                self.db.set_flag_by_uid(account_id, uid, folder_name, flagged)
                continue
            try:
                raw = client.fetch([uid], ["RFC822", "RFC822.SIZE"])
                if uid not in raw:
                    continue
                msg_data = raw[uid]
                raw_bytes = msg_data[b"RFC822"]
                msg_size = msg_data.get(b"RFC822.SIZE", len(raw_bytes))
                msg = email.message_from_bytes(raw_bytes)

                from_name, from_addr = self._parse_address(msg.get("From"))
                to_addr = msg.get("To", "")
                cc_addr = msg.get("Cc", "")
                subject = self._decode_header(msg.get("Subject", "(no subject)"))
                date_str = msg.get("Date", "")
                message_id = msg.get("Message-ID", "")

                parsed_date = None
                if date_str:
                    try:
                        parsed_date = email.utils.parsedate_to_datetime(date_str)
                    except Exception:
                        parsed_date = datetime.utcnow()

                text_body, html_body = self._extract_body(msg)
                has_attachments = any(
                    "attachment" in str(p.get("Content-Disposition", ""))
                    for p in msg.walk() if msg.is_multipart()
                )

                flagged = b"\\Flagged" in (flagdata.get(uid, {}).get(b"FLAGS", ()) or ())
                email_id = self.db.insert_email(
                    account_id=account_id, uid=uid, message_id=message_id,
                    folder=folder_name, from_addr=from_addr, from_name=from_name,
                    to_addr=to_addr, cc_addr=cc_addr, subject=subject,
                    date=parsed_date.isoformat() if parsed_date else "",
                    body_text=text_body[:100000], body_html=html_body[:200000],
                    has_attachments=int(has_attachments), size_bytes=msg_size,
                    raw_headers=str(msg.items())[:5000], is_read=1 if seen else 0,
                    is_flagged=1 if flagged else 0,
                )
                self._extract_attachments(msg, email_id, account_id)
                new_count += 1
            except Exception as e:
                logger.warning(f"  Failed to fetch UID {uid} in {folder_name}: {e}")
                continue
        if new_count:
            logger.info(f"  {folder_name}: {new_count} new")
        return new_count

    def fetch_all(self, days_back: int = 30) -> dict:
        results = {}
        self.last_errors = {}
        for account in self.config["accounts"]:
            if not account.get("enabled", True):
                continue
            self.db.upsert_account(
                account["id"], account["name"],
                account["email"], account
            )
            results[account["id"]] = self.fetch_account(account, days_back)
        return results
