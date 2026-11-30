"""
Sends a per-job-run status email, via Gmail SMTP when SMTP_USERNAME/
SMTP_PASSWORD are set (an app password -- see
https://myaccount.google.com/apppasswords -- not the account's login
password), falling back to Resend's HTTP API
(https://resend.com/docs/api-reference/emails/send-email) otherwise. SMTP is
preferred when both are configured since it needs no verified sending
domain (Resend's own unverified sandbox sender can only deliver to the
Resend account's own signup address).

Reads all of SMTP_HOST/SMTP_PORT/SMTP_USE_SSL/SMTP_USERNAME/SMTP_PASSWORD/
RESEND_API_KEY/NOTIFY_FROM_EMAIL/NOTIFY_RECIPIENTS from the environment
(.env) on every call rather than at import time, so filling these in later
doesn't require restarting anything. Missing config, or any send failure, is
logged and swallowed -- a notification problem must never fail the
underlying job or crash the runner.
"""
from __future__ import annotations

import datetime as _dt
import html
import logging
import os
import smtplib
from email.mime.text import MIMEText

import requests

logger = logging.getLogger(__name__)

RESEND_API_URL = "https://api.resend.com/emails"


def _config() -> tuple[str | None, str | None, list[str]]:
    api_key = os.environ.get("RESEND_API_KEY") or None
    from_email = os.environ.get("NOTIFY_FROM_EMAIL") or None
    recipients = [r.strip() for r in os.environ.get("NOTIFY_RECIPIENTS", "").split(",") if r.strip()]
    return api_key, from_email, recipients


def _smtp_config() -> tuple[str | None, int, bool, str | None, str | None]:
    host = os.environ.get("SMTP_HOST") or None
    port = int(os.environ.get("SMTP_PORT") or 465)
    use_ssl = (os.environ.get("SMTP_USE_SSL") or "true").strip().lower() not in ("false", "0", "no")
    username = os.environ.get("SMTP_USERNAME") or None
    password = os.environ.get("SMTP_PASSWORD") or None
    return host, port, use_ssl, username, password


def _send_via_smtp(from_email: str, recipients: list[str], subject: str, body_html: str) -> bool:
    host, port, use_ssl, username, password = _smtp_config()
    if not host or not username or not password:
        return False

    message = MIMEText(body_html, "html")
    message["Subject"] = subject
    message["From"] = from_email
    message["To"] = ", ".join(recipients)

    try:
        smtp_cls = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
        with smtp_cls(host, port, timeout=15) as server:
            if not use_ssl:
                server.starttls()
            server.login(username, password)
            server.sendmail(from_email, recipients, message.as_string())
        return True
    except (smtplib.SMTPException, OSError):
        logger.exception("failed to send email via SMTP (%s:%s)", host, port)
        return False


def _render_html(
    job_key: str,
    description: str | None,
    status: str,
    summary: dict | None,
    error_detail: str | None,
    run_date: _dt.date,
) -> str:
    summary = summary or {}
    rows = []
    for key, value in summary.items():
        if key == "rejected" and value:
            rows.append(f"<li><b>rejected</b>: {len(value)} symbol(s) with unresolved data</li>")
        elif key == "unmatched" and value:
            rows.append(f"<li><b>unmatched</b>: {len(value)} entr{'y' if len(value) == 1 else 'ies'}</li>")
        elif key in ("rejected", "unmatched"):
            continue
        else:
            rows.append(f"<li><b>{html.escape(str(key))}</b>: {html.escape(str(value))}</li>")

    error_html = ""
    if error_detail:
        error_html = f"<p style='color:#b00020'><b>Error:</b></p><pre>{html.escape(error_detail)}</pre>"

    return (
        "<div>"
        f"<p><b>Job:</b> {html.escape(job_key)}{' — ' + html.escape(description) if description else ''}</p>"
        f"<p><b>Run date (IST):</b> {run_date}</p>"
        f"<p><b>Status:</b> {status.upper()}</p>"
        f"<ul>{''.join(rows)}</ul>"
        f"{error_html}"
        "</div>"
    )


def send_job_notification(
    *,
    job_key: str,
    description: str | None,
    status: str,
    summary: dict | None,
    error_detail: str | None,
    run_date: _dt.date,
) -> bool:
    """Returns True if the email was accepted (by SMTP or Resend), False otherwise (never raises)."""
    api_key, from_email, recipients = _config()
    smtp_host, _, _, smtp_username, smtp_password = _smtp_config()
    smtp_configured = bool(smtp_host and smtp_username and smtp_password)

    if not from_email or not recipients:
        logger.warning(
            "email skipped for %s: set NOTIFY_FROM_EMAIL and NOTIFY_RECIPIENTS in .env "
            "(plus either SMTP_HOST/SMTP_USERNAME/SMTP_PASSWORD or RESEND_API_KEY) to enable notifications",
            job_key,
        )
        return False

    subject = f"[Cron] {job_key} {status} — {run_date}"
    body_html = _render_html(job_key, description, status, summary, error_detail, run_date)

    if smtp_configured:
        if _send_via_smtp(from_email, recipients, subject, body_html):
            return True
        logger.warning("SMTP send failed for %s, falling back to Resend if configured", job_key)

    if not api_key:
        if not smtp_configured:
            logger.warning("email skipped for %s: neither SMTP nor RESEND_API_KEY is configured", job_key)
        return False

    try:
        response = requests.post(
            RESEND_API_URL,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"from": from_email, "to": recipients, "subject": subject, "html": body_html},
            timeout=15,
        )
        if response.status_code >= 300:
            logger.error("Resend API error %s for %s: %s", response.status_code, job_key, response.text)
            return False
        return True
    except requests.RequestException:
        logger.exception("failed to send email for %s", job_key)
        return False
