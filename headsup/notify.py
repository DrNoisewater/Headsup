"""Send alerts by ntfy push and/or email."""

from __future__ import annotations

import json
import logging
import smtplib
import urllib.request
from email.message import EmailMessage

from .config import Config, Person

log = logging.getLogger("headsup.notify")

PRIORITY = {"low": 2, "default": 3, "high": 4, "urgent": 5}


class Notifier:
    def __init__(self, cfg: Config, on_sent=None):
        self.cfg = cfg
        self.on_sent = on_sent  # called with (person, title, message, priority, ok, kind) for the sent log

    def send(self, person: Person, title: str, message: str, priority: str = "default",
             tags: list[str] | None = None, kind: str = "alert") -> bool:
        ok = False
        if person.ntfy_topic:
            ok |= self._ntfy(person.ntfy_topic, title, message, priority, tags or [])
        if person.email and self.cfg.email.enabled:
            ok |= self._email(person.email, title, message)
        if not ok:
            log.error("Could not deliver to %s: %s", person.name, title)
        if self.on_sent:
            try:
                self.on_sent(person.name, title, message, priority, ok, kind)
            except Exception:
                log.exception("Couldn't record a sent notification")
        return ok

    def _ntfy(self, topic, title, message, priority, tags) -> bool:
        body = json.dumps({"topic": topic, "title": title, "message": message,
                           "priority": PRIORITY.get(priority, 3), "tags": tags}).encode()
        headers = {"Content-Type": "application/json"}
        if self.cfg.ntfy.token:
            headers["Authorization"] = f"Bearer {self.cfg.ntfy.token}"
        req = urllib.request.Request(self.cfg.ntfy.server + "/", data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return 200 <= r.status < 300
        except Exception as e:
            log.error("ntfy send failed: %s", e)
            return False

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
