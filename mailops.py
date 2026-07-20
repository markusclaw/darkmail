"""IMAP write actions for DarkMail: move, delete, junk, archive, flags,
create folder, and append (Sent/Drafts). Reflects changes on the server
and keeps the local DB in sync.
"""

import os
import logging
from imapclient import IMAPClient

logger = logging.getLogger("markus-mail.mailops")

# Fallback folder names if the server didn't advertise a special-use folder.
ROLE_FALLBACK = {
    "trash": ["Trash", "Deleted", "Deleted Items", "Deleted Messages", "INBOX.Trash"],
    "junk": ["Junk", "Spam", "Junk E-mail", "INBOX.Junk"],
    "archive": ["Archive", "Archives", "All Mail", "INBOX.Archive"],
    "sent": ["Sent", "Sent Items", "Sent Mail", "INBOX.Sent"],
    "drafts": ["Drafts", "INBOX.Drafts"],
    "inbox": ["INBOX"],
}


class MailboxActions:
    def __init__(self, db, config):
        self.db = db
        self.config = config

    def _account(self, account_id):
        for a in self.config.get("accounts", []):
            if a["id"] == account_id:
                return a
        return None

    def _connect(self, account):
        password = os.environ.get(account["password_env"], "")
        if not password:
            raise RuntimeError("No password for account")
        imap = account["imap"]
        client = IMAPClient(imap["host"], port=imap["port"], ssl=imap.get("ssl", True))
        client.login(account["email"], password)
        return client

    def _resolve_role_folder(self, client, account_id, role):
        """Find the actual server folder name for a role, creating it if needed."""
        name = self.db.get_folder_by_role(account_id, role)
        if name:
            return name
        # try known fallbacks that already exist
        existing = {n for _, _, n in client.list_folders()}
        for cand in ROLE_FALLBACK.get(role, []):
            if cand in existing:
                return cand
        # create the first fallback
        cand = ROLE_FALLBACK.get(role, [role.title()])[0]
        try:
            client.create_folder(cand)
        except Exception:
            pass
        self.db.upsert_folder(account_id, cand, cand.split("/")[-1], role)
        return cand

    # --- actions by email_id ---

    def set_read(self, email_id, read=True):
        em = self.db.get_email(email_id)
        if not em:
            return False
        self.db.set_read(email_id, read)  # local first (instant UI)
        acct = self._account(em["account_id"])
        if not acct:
            return True
        try:
            with self._connect(acct) as client:
                client.select_folder(em["folder"])
                if read:
                    client.add_flags([em["uid"]], [b"\\Seen"])
                else:
                    client.remove_flags([em["uid"]], [b"\\Seen"])
        except Exception as e:
            logger.warning(f"set_read server sync failed: {e}")
        return True

    def move_to_role(self, email_id, role):
        em = self.db.get_email(email_id)
        if not em:
            return False, "not found"
        acct = self._account(em["account_id"])
        if not acct:
            return False, "no account"
        try:
            with self._connect(acct) as client:
                target = self._resolve_role_folder(client, em["account_id"], role)
                if target == em["folder"]:
                    return True, target
                client.select_folder(em["folder"])
                client.move([em["uid"]], target)
                # local: the moved copy gets a new UID on the server; drop the old
                # row (next sync of the target folder re-ingests it).
                self.db.delete_email_row(email_id)
            return True, target
        except Exception as e:
            logger.error(f"move_to_role({role}) failed: {e}")
            return False, str(e)

    def archive(self, email_id):
        return self.move_to_role(email_id, "archive")

    def junk(self, email_id):
        return self.move_to_role(email_id, "junk")

    def delete(self, email_id):
        """Move to Trash; if already in Trash, permanently expunge."""
        em = self.db.get_email(email_id)
        if not em:
            return False, "not found"
        trash = self.db.get_folder_by_role(em["account_id"], "trash")
        if em["folder"] == trash:
            acct = self._account(em["account_id"])
            try:
                with self._connect(acct) as client:
                    client.select_folder(em["folder"])
                    client.delete_messages([em["uid"]])
                    client.expunge()
                self.db.delete_email_row(email_id)
                return True, "expunged"
            except Exception as e:
                return False, str(e)
        return self.move_to_role(email_id, "trash")

    def set_flag(self, email_id, flag=True):
        em = self.db.get_email(email_id)
        if not em:
            return False
        self.db.set_flag(email_id, flag)  # local first
        acct = self._account(em["account_id"])
        if not acct:
            return True
        try:
            with self._connect(acct) as client:
                client.select_folder(em["folder"])
                if flag:
                    client.add_flags([em["uid"]], [b"\\Flagged"])
                else:
                    client.remove_flags([em["uid"]], [b"\\Flagged"])
        except Exception as e:
            logger.warning(f"set_flag server sync failed: {e}")
        return True

    def empty_folder(self, account_id, role):
        """Permanently delete everything in a role folder (Trash/Junk)."""
        acct = self._account(account_id)
        if not acct:
            return False, "no account"
        target = self.db.get_folder_by_role(account_id, role)
        if not target:
            return False, f"no {role} folder"
        try:
            with self._connect(acct) as client:
                client.select_folder(target)
                uids = client.search(["ALL"]) or []
                if uids:
                    client.delete_messages(uids)
                    client.expunge()
            # clear local rows
            for em in self.db.emails_in_folder(account_id, target):
                self.db.delete_email_row(em["id"])
            return True, f"emptied {len(uids)}"
        except Exception as e:
            return False, str(e)

    def create_folder(self, account_id, name):
        acct = self._account(account_id)
        if not acct:
            return False, "no account"
        try:
            with self._connect(acct) as client:
                client.create_folder(name)
            self.db.upsert_folder(account_id, name, name.split("/")[-1], "custom")
            return True, name
        except Exception as e:
            return False, str(e)

    def append_message(self, account_id, role, raw_bytes, seen=True):
        """Append a raw RFC822 message into a role folder (Sent/Drafts)."""
        acct = self._account(account_id)
        if not acct:
            return False
        try:
            with self._connect(acct) as client:
                target = self._resolve_role_folder(client, account_id, role)
                flags = [b"\\Seen"] if seen else []
                client.append(target, raw_bytes, flags=flags)
            return True
        except Exception as e:
            logger.warning(f"append to {role} failed: {e}")
            return False
