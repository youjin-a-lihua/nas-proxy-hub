"""Unified notification delivery (SMTP SSL / STARTTLS and ServerChan)."""
from __future__ import annotations

import json
import smtplib
import ssl
import urllib.parse
import urllib.request
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

from manager.config_loader import HubConfig


def send_notifications(cfg: HubConfig, title: str, body: str) -> list[str]:
    """Send notifications to all enabled channels and return channel names that succeeded."""
    sent: list[str] = []

    if cfg.serverchan_enabled and cfg.serverchan_sendkey:
        url = f"https://sctapi.ftqq.com/{cfg.serverchan_sendkey}.send"
        for payload in (
            {"title": title[:32], "desp": body[:900]},
            {"title": title[:20], "desp": body[:300]},
        ):
            try:
                data = urllib.parse.urlencode(payload).encode("utf-8")
                req = urllib.request.Request(url, data=data)
                with urllib.request.urlopen(req, timeout=15) as r:
                    res = json.loads(r.read() or b"{}")
                if res.get("code", 0) == 0:
                    sent.append("serverchan")
                    break
            except Exception:
                continue

    if cfg.smtp_enabled and cfg.smtp_host and cfg.smtp_user and cfg.smtp_password:
        try:
            sender = cfg.smtp_from or cfg.smtp_user
            to_list = cfg.smtp_to or [cfg.smtp_user]
            msg = MIMEText(body, "plain", "utf-8")
            msg["Subject"] = Header(title, "utf-8")
            msg["From"] = formataddr(("NAS Proxy Hub", sender))
            msg["To"] = ", ".join(to_list)
            ctx = ssl.create_default_context()
            if cfg.smtp_ssl:
                with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, context=ctx, timeout=20) as s:
                    s.login(cfg.smtp_user, cfg.smtp_password)
                    s.sendmail(sender, to_list, msg.as_string())
            else:
                with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20) as s:
                    s.starttls(context=ctx)
                    s.login(cfg.smtp_user, cfg.smtp_password)
                    s.sendmail(sender, to_list, msg.as_string())
            sent.append("smtp")
        except Exception as e:
            print(f"[notify] smtp failed: {str(e)[:120]}", flush=True)

    return sent
