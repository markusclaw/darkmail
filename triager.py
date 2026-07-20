"""Ollama-powered email triage. Scores importance and categorizes emails."""

import json
import logging
import aiohttp
import asyncio
from database import MailDB
try:
    import notifications as _notify
except Exception:
    _notify = None

logger = logging.getLogger("markus-mail.triager")

TRIAGE_PROMPT = """You are an AI email assistant. Analyze this email and provide a triage assessment.

From: {from_name} <{from_addr}>
To: {to_addr}
Subject: {subject}
Date: {date}

Body:
{body}

---

Respond with ONLY valid JSON (no markdown, no explanation):
{{
    "importance_score": <1-10 float, where 10 is critical/urgent and 1 is total spam>,
    "category": "<one of: urgent, actionable, fyi, newsletter, spam, receipt, notification>",
    "summary": "<1-2 sentence summary of what this email is about>",
    "suggested_action": "<what the recipient should do: reply, read, archive, delete, or a specific action>"
}}

Scoring guide:
- 9-10: Urgent personal/business communication requiring immediate action
- 7-8: Important email that needs attention today (client emails, bills due, meetings)
- 5-6: Useful but not urgent (newsletters worth reading, non-urgent updates)
- 3-4: Low value (marketing, social media notifications, automated alerts)
- 1-2: Spam, phishing, or completely irrelevant noise
"""


class EmailTriager:
    def __init__(self, db: MailDB, config: dict):
        self.db = db
        self.ollama_host = config["ollama"]["host"]
        self.model = config["ollama"]["model"]
        self.timeout = config["ollama"].get("timeout", 120)
        self.auto_trash_threshold = config["triage"].get("auto_trash_threshold", 2)

    async def triage_email(self, email_data: dict) -> dict:
        body = email_data.get("body_text", "")
        if len(body) > 3000:
            body = body[:3000] + "\n... [truncated]"

        prompt = TRIAGE_PROMPT.format(
            from_name=email_data.get("from_name", ""),
            from_addr=email_data.get("from_addr", ""),
            to_addr=email_data.get("to_addr", ""),
            subject=email_data.get("subject", ""),
            date=email_data.get("date", ""),
            body=body
        )

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{self.ollama_host}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "stream": False,
                        "options": {"temperature": 0.1, "num_predict": 300}
                    },
                    timeout=aiohttp.ClientTimeout(total=self.timeout)
                ) as resp:
                    if resp.status != 200:
                        logger.error(f"Ollama returned {resp.status} — using offline heuristic")
                        return self._heuristic_triage(email_data)

                    result = await resp.json()
                    response_text = result.get("response", "")
                    return self._parse_response(response_text)

        except aiohttp.ClientError as e:
            logger.warning(f"Ollama unreachable ({e}) — using offline heuristic")
            return self._heuristic_triage(email_data)
        except asyncio.TimeoutError:
            logger.warning("Ollama timed out — using offline heuristic")
            return self._heuristic_triage(email_data)

    def _parse_response(self, text: str) -> dict:
        text = text.strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        try:
            data = json.loads(text)
            score = float(data.get("importance_score", 5.0))
            score = max(1.0, min(10.0, score))
            return {
                "importance_score": round(score, 1),
                "category": data.get("category", "fyi"),
                "summary": data.get("summary", "")[:500],
                "suggested_action": data.get("suggested_action", "read")[:200]
            }
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning(f"Failed to parse triage response: {e}\nRaw: {text[:200]}")
            return self._default_triage()

    def _default_triage(self):
        return {
            "importance_score": 5.0,
            "category": "fyi",
            "summary": "Could not analyze — LLM unavailable",
            "suggested_action": "read",
        }

    # --- Offline fallback: header/heuristic triage when the LLM is unreachable ---

    NOREPLY_HINTS = ("noreply", "no-reply", "no_reply", "donotreply", "do-not-reply",
                     "notifications", "notification", "mailer-daemon", "postmaster",
                     "bounce", "updates", "newsletter", "news@", "info@", "hello@",
                     "team@", "support@", "mailer", "automated", "notify")
    SOCIAL_DOMAINS = ("instagram.com", "facebook.com", "facebookmail.com", "linkedin.com",
                      "twitter.com", "x.com", "tiktok.com", "reddit.com", "pinterest.com",
                      "youtube.com", "snapchat.com", "discord.com", "medium.com",
                      "substack.com", "quora.com")
    RECEIPT_WORDS = ("receipt", "invoice", "order", "payment", "payout", "billed",
                     "your bill", "subscription", "renewal", "transaction", "refund",
                     "confirmation number", "has shipped", "shipped", "delivery")
    URGENT_WORDS = ("urgent", "asap", "immediately", "action required", "action needed",
                    "past due", "overdue", "final notice", "suspended", "verify your",
                    "reply needed", "response needed", "deadline", "expires today")

    def _heuristic_triage(self, email_data: dict) -> dict:
        """Rule-based triage using headers + sender + subject. Used when the LLM
        is offline so mail is still bucketed sensibly instead of a flat 5.0."""
        headers = (email_data.get("raw_headers") or "").lower()
        from_addr = (email_data.get("from_addr") or "").lower()
        from_name = (email_data.get("from_name") or "")
        subject = (email_data.get("subject") or "")
        subj_l = subject.lower()
        to_addr = (email_data.get("to_addr") or "").lower()

        is_bulk = ("list-unsubscribe" in headers
                   or "precedence: bulk" in headers
                   or "precedence: list" in headers
                   or "auto-submitted" in headers
                   or "'precedence', 'bulk'" in headers)
        is_noreply = any(h in from_addr for h in self.NOREPLY_HINTS)
        is_social = any(d in from_addr for d in self.SOCIAL_DOMAINS)
        is_receipt = any(w in subj_l for w in self.RECEIPT_WORDS)
        is_urgent_word = any(w in subj_l for w in self.URGENT_WORDS)
        # "human-looking": has a real display name, not bulk, not noreply
        looks_human = (bool(from_name) and " " in from_name.strip()
                       and not is_bulk and not is_noreply and not is_social)

        note = "auto-sorted (offline heuristic; no AI summary yet)"

        if is_receipt and (is_bulk or is_noreply or is_social or True):
            score, cat = 5.0, "receipt"
            summary = f"Receipt/transaction: {subject[:80]}. {note}"
            action = "read"
        elif is_social:
            score, cat = 3.0, "notification"
            summary = f"Social notification from {from_name or from_addr}. {note}"
            action = "archive"
        elif is_bulk:
            score, cat = 3.5, "newsletter"
            summary = f"Newsletter/marketing: {subject[:80]}. {note}"
            action = "read"
        elif is_noreply:
            score, cat = 4.0, "notification"
            summary = f"Automated notification from {from_addr}. {note}"
            action = "read"
        elif looks_human:
            score, cat = 7.5, "actionable"
            summary = f"Direct message from {from_name}. {note}"
            action = "reply"
        else:
            score, cat = 5.0, "fyi"
            summary = f"{subject[:80] or 'Email'}. {note}"
            action = "read"

        if is_urgent_word:
            score = min(9.0, score + 2.0)
            if cat in ("fyi", "notification"):
                cat = "actionable"

        return {
            "importance_score": round(score, 1),
            "category": cat,
            "summary": summary[:500],
            "suggested_action": action,
            "_source": "heuristic",
        }

    async def triage_batch(self, emails: list) -> list:
        processed = []
        for em in emails:
            logger.info(f"Triaging: {em.get('subject', '?')[:50]}...")
            result = await self.triage_email(em)
            auto_trashed = result["importance_score"] <= self.auto_trash_threshold

            self.db.save_triage(
                email_id=em["id"],
                importance_score=result["importance_score"],
                category=result["category"],
                summary=result["summary"],
                suggested_action=result["suggested_action"],
                auto_trashed=auto_trashed,
                model_used=result.get("_source", self.model)
            )

            action = "AUTO-TRASHED" if auto_trashed else f"score={result['importance_score']}"
            logger.info(f"  -> {result['category']} | {action} | {result['summary'][:60]}")
            processed.append({
                "sender": em.get("from_name") or em.get("from_addr") or "Unknown",
                "subject": em.get("subject") or "(no subject)",
                "category": result["category"],
                "score": result["importance_score"],
                "auto_trashed": auto_trashed,
            })
        return processed

    def _emit_notifications(self, processed):
        """Post subtle notifications for a batch of NEWLY-arrived emails."""
        if not _notify or not processed:
            return
        needs = [p for p in processed if p["score"] >= 7 and not p["auto_trashed"]]
        trashed = [p for p in processed if p["auto_trashed"]]
        n = len(processed)

        # Big bulk (first import / large sync): one summary line, not a flood
        if n > 12:
            bits = [f"{n} new"]
            if needs:
                bits.append(f"{len(needs)} need you")
            if trashed:
                bits.append(f"{len(trashed)} auto-cleaned")
            _notify.notify("DarkMail synced", "", " · ".join(bits))
            return

        # Incremental: individual, subtle
        for p in needs:
            _notify.notify("New message", p["sender"], p["subject"][:120])
        if len(trashed) == 1:
            p = trashed[0]
            _notify.notify("Auto-trashed", p["category"], p["sender"])
        elif len(trashed) > 1:
            _notify.notify("Cleaned inbox", "", f"Auto-trashed {len(trashed)} notifications")

    async def _llm_reachable(self) -> bool:
        """Fast health check so we only try to upgrade heuristic triage when the
        model is actually available."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{self.ollama_host}/api/tags",
                                       timeout=aiohttp.ClientTimeout(total=3)) as resp:
                    return resp.status == 200
        except Exception:
            return False

    async def triage_pending(self, limit: int = 20) -> int:
        total = 0
        pending = self.db.get_untriaged_emails(limit=limit)
        if pending:
            logger.info(f"Triaging {len(pending)} new emails...")
            new_batch = await self.triage_batch(pending)
            total += len(new_batch)
            self._emit_notifications(new_batch)   # notify for NEW mail only

        # Always fix old 'LLM unavailable' placeholders — the heuristic sorts
        # them offline; a real model refines them when it's up.
        placeholders = self.db.get_placeholder_emails(limit=max(limit, 100))
        if placeholders:
            logger.info(f"Re-sorting {len(placeholders)} placeholder-triaged emails...")
            total += len(await self.triage_batch(placeholders))

        # If the model is back online, upgrade emails sorted offline by the
        # heuristic so they get real AI summaries + scores.
        if await self._llm_reachable():
            stale = self.db.get_heuristic_emails(limit=limit)
            if stale:
                logger.info(f"LLM online — upgrading {len(stale)} heuristic-triaged emails...")
                total += len(await self.triage_batch(stale))
        elif not pending and not placeholders:
            logger.info("No emails pending triage (LLM offline)")

        return total
