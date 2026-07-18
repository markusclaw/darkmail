"""Ollama-powered email triage. Scores importance and categorizes emails."""

import json
import logging
import aiohttp
import asyncio
from database import MailDB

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
                        logger.error(f"Ollama returned {resp.status}")
                        return self._default_triage()

                    result = await resp.json()
                    response_text = result.get("response", "")
                    return self._parse_response(response_text)

        except aiohttp.ClientError as e:
            logger.error(f"Ollama connection failed: {e}")
            return self._default_triage()
        except asyncio.TimeoutError:
            logger.error("Ollama triage timed out")
            return self._default_triage()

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
            "suggested_action": "read"
        }

    async def triage_batch(self, emails: list) -> int:
        triaged = 0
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
                model_used=self.model
            )

            action = "AUTO-TRASHED" if auto_trashed else f"score={result['importance_score']}"
            logger.info(f"  -> {result['category']} | {action} | {result['summary'][:60]}")
            triaged += 1

        return triaged

    async def triage_pending(self, limit: int = 20) -> int:
        pending = self.db.get_untriaged_emails(limit=limit)
        if not pending:
            logger.info("No emails pending triage")
            return 0
        logger.info(f"Triaging {len(pending)} emails...")
        return await self.triage_batch(pending)
