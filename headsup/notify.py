"""Send alerts by ntfy push and/or email."""

from __future__ import annotations

import json
import logging
import re
import smtplib
import time
import urllib.error
import urllib.request
from email.message import EmailMessage

from .cards import Action, icon_url
from .config import Config, Person

log = logging.getLogger("headsup.notify")

PRIORITY = {"low": 2, "default": 3, "high": 4, "urgent": 5}


class Notifier:
    retry_wait = 3  # seconds before trying ntfy once more after a network hiccup

    def __init__(self, cfg: Config, on_sent=None):
        self.cfg = cfg
        self.on_sent = on_sent  # called with (person, title, message, priority, ok, kind) for the sent log

    def send(self, person: Person, title: str, message: str, priority: str = "default",
             tags: list[str] | None = None, kind: str = "alert",
             click: str = "", actions: list[Action] | None = None, icon: str = "", sequence: str = "") -> bool:
        ok = False
        if person.ntfy_topic:
            ok |= self._ntfy(person.ntfy_topic, title, message, priority, tags or [], click, actions or [], icon, sequence)
        if person.email and self.cfg.email.enabled:
            links = [f"{a.label}: {a.url}" for a in actions or [] if not a.background]  # never a link that changes things
            ok |= self._email(person.email, title, message + ("\n\n" + "\n".join(links) if links else ""))
        if not ok:
            log.error("Could not deliver to %s: %s", person.name, title)
        if self.on_sent:
            try:
                self.on_sent(person.name, title, message, priority, ok, kind)
            except Exception:
                log.exception("Couldn't record a sent notification")
        return ok

    def _ntfy(self, topic, title, message, priority, tags, click: str = "", actions: list[Action] | None = None,
              icon: str = "", sequence: str = "") -> bool:
        msg = {"topic": topic, "title": title, "message": message,
               "priority": PRIORITY.get(priority, 3), "icon": icon_url(icon)}
        if tags:  # emoji go in the title itself; tags would add a second copy
            msg["tags"] = tags
        if click:
            msg["click"] = click
        if actions:
            msg["actions"] = [{"action": "http", "label": a.label, "url": a.url, "method": "POST",
                               "headers": {"X-Headsup": "1"}, "clear": True} if a.background else
                              {"action": "view", "label": a.label, "url": a.url} for a in actions[:3]]
        if sequence:  # ntfy 2.16+: a later message with the same id replaces this one on the phone
            msg["sequence_id"] = re.sub(r"[^A-Za-z0-9_-]", "-", sequence)[:64]
        tries = 2
        while True:
            code, error = self._post(msg)
            if not error:
                return True
            if code == 400 and msg.pop("sequence_id", None):  # an older ntfy server: send it the plain way
                continue
            tries -= 1
            if not tries or 400 <= code < 500 and code != 429:  # a wrong topic or token won't fix itself
                log.error("ntfy send failed: %s", error)
                return False
            log.warning("ntfy send failed (%s); trying again", error)
            time.sleep(self.retry_wait)

    def _post(self, msg: dict) -> tuple[int, str]:
        """POST one message to ntfy. Returns (HTTP status or 0, error text or "")."""
        headers = {"Content-Type": "application/json"}
        if self.cfg.ntfy.token:
            headers["Authorization"] = f"Bearer {self.cfg.ntfy.token}"
        req = urllib.request.Request(self.cfg.ntfy.server + "/", data=json.dumps(msg).encode(),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, ""
        except urllib.error.HTTPError as e:
            return e.code, f"HTTP {e.code} {e.read()[:200].decode(errors='replace').strip()}"
        except Exception as e:
            return 0, str(getattr(e, "reason", e))

    def _email(self, to, title, message) -> bool:
        e = self.cfg.email
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = e.sender or e.username
        msg["To"] = to
        msg.set_content(message)
        try:
            if e.smtp_port == 465:
                server = smtplib.SMTP_SSL(e.smtp_host, e.smtp_port, timeout=20)
            else:
                server = smtplib.SMTP(e.smtp_host, e.smtp_port, timeout=20)
                server.starttls()
            with server:
                if e.username:
                    server.login(e.username, e.password)
                server.send_message(msg)
            return True
        except Exception as ex:
            log.error("email send failed: %s", ex)
            return False
