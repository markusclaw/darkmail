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


class EmailFetcher:
    def __init__(self, db: MailDB, config: dict):
        self.db = db
        self.config = config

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
            logger.error(f"No password found for {account_id} "
                         f"(env: {account_config['password_env']})")
            return 0

        logger.info(f"Connecting to {imap_cfg['host']}:{imap_cfg['port']} "
                     f"for {account_config['email']}...")

        new_count = 0
        try:
            with IMAPClient(imap_cfg["host"], port=imap_cfg["port"],
                            ssl=imap_cfg.get("ssl", True)) as client:
                client.login(account_config["email"], password)
                client.select_folder("INBOX")

                since_date = (datetime.now() - timedelta(days=days_back)).strftime("%d-%b-%Y")
                uids = client.search(["SINCE", since_date])
                logger.info(f"Found {len(uids)} messages since {since_date}")

                for uid in uids:
                    if self.db.email_exists(account_id, uid):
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

                        email_id = self.db.insert_email(
                            account_id=account_id,
                            uid=uid,
                            message_id=message_id,
                            folder="INBOX",
                            from_addr=from_addr,
                            from_name=from_name,
                            to_addr=to_addr,
                            subject=subject,
                            date=parsed_date.isoformat() if parsed_date else "",
                            body_text=text_body[:100000],
                            body_html=html_body[:200000],
                            has_attachments=int(has_attachments),
                            size_bytes=msg_size,
                            raw_headers=str(msg.items())[:5000]
                        )

                        self._extract_attachments(msg, email_id, account_id)
                        new_count += 1
                        logger.info(f"  [{new_count}] {subject[:60]} (from {from_addr})")

                    except Exception as e:
                        logger.warning(f"  Failed to fetch UID {uid}: {e}")
                        continue

                self.db.update_last_sync(account_id)
                logger.info(f"Sync complete for {account_id}: {new_count} new messages")

        except Exception as e:
            logger.error(f"IMAP connection failed for {account_id}: {e}")

        return new_count

    def fetch_all(self, days_back: int = 30) -> dict:
        results = {}
        for account in self.config["accounts"]:
            if not account.get("enabled", True):
                continue
            self.db.upsert_account(
                account["id"], account["name"],
                account["email"], account
            )
            results[account["id"]] = self.fetch_account(account, days_back)
        return results
