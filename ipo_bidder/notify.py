"""Telegram notifications, and the phone ring for days that need action."""
import logging
import re

import requests

from .net import redact, session

log = logging.getLogger(__name__)
API = "https://api.telegram.org/bot{token}/{method}"


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id) if chat_id else ""

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str, silent: bool = False) -> bool:
        if not self.enabled:
            log.warning("telegram not configured; message:\n%s", text)
            return False
        ok = True
        for chunk in _chunks(text, 3900):
            try:
                r = session.post(API.format(token=self.token, method="sendMessage"),
                                  json={"chat_id": self.chat_id, "text": chunk, "disable_web_page_preview": True,
                                        "disable_notification": silent},
                                  timeout=20)
                if r.status_code != 200:
                    log.error("telegram send failed: %s %s", r.status_code, redact(r.text[:200], self.token))
                    ok = False
            except requests.RequestException as e:
                log.error("telegram send error: %s", redact(str(e), self.token))
                ok = False
        return ok

    def get_chat_ids(self) -> list:
        """Chat ids of everyone who has messaged the bot (for first-time setup)."""
        r = session.get(API.format(token=self.token, method="getUpdates"), timeout=20)
        r.raise_for_status()
        seen = {}
        for u in r.json().get("result", []):
            msg = u.get("message") or u.get("edited_message") or {}
            chat = msg.get("chat") or {}
            if chat.get("id"):
                seen[chat["id"]] = f"{chat.get('first_name', '')} {chat.get('last_name', '')} @{chat.get('username', '')}".strip()
        return [(k, v) for k, v in seen.items()]


def _chunks(text: str, n: int):
    while text:
        if len(text) <= n:
            yield text
            return
        cut = text.rfind("\n", 0, n)
        cut = cut if cut > n // 2 else n
        yield text[:cut]
        text = text[cut:].lstrip("\n")


class Caller:
    """Rings the phone as a Telegram voice call through CallMeBot, a free third-party service.

    One-time setup by the person being called: send /start to @CallMeBot_txtbot in Telegram, and allow calls
    under Settings > Privacy and Security > Calls. CALLMEBOT_USER in .env is their @username (or +91 number).
    Free calls ring for up to 30 seconds and go through a shared queue, so a ring is a nudge, not a guarantee:
    the Telegram message always goes out as well.
    """
    URL = "https://api.callmebot.com/start.php"

    def __init__(self, user: str):
        self.user = (user or "").strip()
        self.last = ""  # what CallMeBot answered last time, for `ring-test`

    @property
    def enabled(self) -> bool:
        return bool(self.user)

    def ring(self, text: str) -> bool:
        if not self.enabled:
            log.info("ring not set up (CALLMEBOT_USER is empty); would have said: %s", text)
            return False
        try:
            # plain requests, not the retrying session: a retry would place a second call
            r = requests.get(self.URL, params={"user": self.user, "text": text[:250], "rpt": 2, "cc": "no"},
                             timeout=(15, 90))
        except requests.Timeout:
            self.last = "no answer from CallMeBot within 90 s (the call may still have rung)"
            log.warning("callmebot: %s", self.last)
            return False
        except requests.RequestException as e:
            self.last = redact(str(e), self.user)
            log.error("callmebot call failed: %s", self.last)
            return False
        body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", r.text, flags=re.S)
        self.last = redact(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).strip()[:300], self.user)
        ok = r.status_code == 200 and not re.search(r"\berror\b", self.last, re.I)
        log.log(logging.INFO if ok else logging.ERROR, "callmebot: http %s %s", r.status_code, self.last)
        return ok
