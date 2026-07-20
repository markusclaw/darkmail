"""SMTP email sender. Supports multi-account sending."""

import smtplib
import os
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders

logger = logging.getLogger("markus-mail.sender")


class EmailSender:
    def __init__(self, config: dict):
        self.accounts = {a["id"]: a for a in config["accounts"]}

    def send(self, account_id: str, to: str, subject: str,
             body_text: str = "", body_html: str = "",
             reply_to_message_id: str = None,
             attachments: list = None, extra_headers: dict = None,
             cc: str = "", bcc: str = ""):

        account = self.accounts.get(account_id)
        if not account:
            logger.error(f"Unknown account: {account_id}")
            return False

        smtp_cfg = account["smtp"]
        password = os.environ.get(account["password_env"], "")
        if not password:
            logger.error(f"No password for {account_id}")
            return False

        msg = MIMEMultipart("alternative")
        msg["From"] = account["email"]
        msg["To"] = to
        if cc:
            msg["Cc"] = cc
        if bcc:
            msg["Bcc"] = bcc   # smtplib.send_message routes + strips this header
        msg["Subject"] = subject

        if reply_to_message_id:
            msg["In-Reply-To"] = reply_to_message_id
            msg["References"] = reply_to_message_id

        for hk, hv in (extra_headers or {}).items():
            msg[hk] = hv

        if body_text:
            msg.attach(MIMEText(body_text, "plain"))
        if body_html:
            msg.attach(MIMEText(body_html, "html"))
        elif body_text:
            msg.attach(MIMEText(body_text, "plain"))

        if attachments:
            for filepath in attachments:
                if not os.path.exists(filepath):
                    logger.warning(f"Attachment not found: {filepath}")
                    continue
                filename = os.path.basename(filepath)
                with open(filepath, "rb") as f:
                    part = MIMEBase("application", "octet-stream")
                    part.set_payload(f.read())
                    encoders.encode_base64(part)
                    part.add_header("Content-Disposition",
                                    f"attachment; filename={filename}")
                    msg.attach(part)

        try:
            if smtp_cfg.get("ssl", True):
                with smtplib.SMTP_SSL(smtp_cfg["host"], smtp_cfg["port"]) as server:
                    server.login(account["email"], password)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"]) as server:
                    server.starttls()
                    server.login(account["email"], password)
                    server.send_message(msg)

            logger.info(f"Sent from {account['email']} to {to}: {subject}")
            return msg  # truthy on success; lets caller append to Sent

        except Exception as e:
            logger.error(f"Send failed: {e}")
            return None
