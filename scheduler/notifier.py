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
from email.utils import formataddr

import requests

logger = logging.getLogger(__name__)

RESEND_API_URL = "https://api.resend.com/emails"

# Display name shown as the sender in recipients' inboxes, instead of the
# bare mailbox address (e.g. "dp.decodeup@gmail.com").
FROM_DISPLAY_NAME = "AlphaDecode Cron Update"

# success/no_data_due render green, failed renders red; everything else
# (shouldn't happen, but keep the email useful if it does) renders neutral.
_STATUS_THEME = {
    "success": {"accent": "#1e8e3e", "bg": "#e6f4ea", "label": "SUCCESS"},
    "no_data_due": {"accent": "#1e8e3e", "bg": "#e6f4ea", "label": "SUCCESS"},
    "failed": {"accent": "#d93025", "bg": "#fce8e6", "label": "FAILED"},
}
_DEFAULT_THEME = {"accent": "#5f6368", "bg": "#f1f3f4", "label": None}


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
    message["From"] = formataddr((FROM_DISPLAY_NAME, from_email))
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


def _stat_tile(label: str, value, accent: str) -> str:
    return (
        "<td style='padding:0 8px 0 0'>"
        "<div style='background:#f8f9fa;border-radius:8px;padding:12px 16px;text-align:center;min-width:88px'>"
        f"<div style='font-size:22px;font-weight:700;color:{accent}'>{html.escape(str(value))}</div>"
        f"<div style='font-size:11px;color:#5f6368;text-transform:uppercase;letter-spacing:.04em;margin-top:2px'>{html.escape(label)}</div>"
        "</div></td>"
    )


def _reasons_box(rejected: dict) -> str:
    items = []
    for symbol, reasons in rejected.items():
        reason_text = html.escape("; ".join(str(r) for r in reasons))
        items.append(f"<li style='margin-bottom:4px'><b>{html.escape(str(symbol))}</b>: {reason_text}</li>")
    return (
        "<div style='background:#fce8e6;border-radius:8px;padding:12px 16px;margin-top:12px'>"
        f"<div style='color:#d93025;font-weight:600;margin-bottom:6px'>Failed ({len(rejected)}) — reason</div>"
        f"<ul style='margin:0;padding-left:18px;color:#3c4043;font-size:13px'>{''.join(items)}</ul>"
        "</div>"
    )


def _financials_stats_html(summary: dict, accent: str) -> str:
    """Specialized rendering for the `fetch_financials_*` jobs' summary shape
    (symbols_processed/financials_written/detailed_written/rejected) -- the
    one thing a reader actually wants to know is "how many symbols' financial
    statements landed in the DB today, how many failed, and why"."""
    processed = summary.get("symbols_processed", 0)
    rejected = summary.get("rejected") or {}

    if not processed:
        return (
            "<div style='background:#e6f4ea;border-radius:8px;padding:14px 16px;color:#1e8e3e;font-weight:600'>"
            "No results were published for this run date — 0 symbols affected."
            "</div>"
        )

    failed = len(rejected)
    succeeded = max(processed - failed, 0)
    tiles = (
        _stat_tile("Processed", processed, "#202124")
        + _stat_tile("Succeeded", succeeded, "#1e8e3e")
        + _stat_tile("Failed", failed, "#d93025" if failed else "#202124")
    )
    rows_html = (
        "<table role='presentation' style='border-collapse:collapse;margin-bottom:10px'><tr>" + tiles + "</tr></table>"
        f"<p style='margin:6px 0;color:#3c4043;font-size:13px'>"
        f"<b>{summary.get('financials_written', 0)}</b> financial statement row(s) and "
        f"<b>{summary.get('detailed_written', 0)}</b> detailed (P&amp;L/balance sheet/cash flow) row(s) stored.</p>"
    )
    if rejected:
        rows_html += _reasons_box(rejected)
    return rows_html


def _generic_stats_html(summary: dict) -> str:
    rows = []
    for key, value in summary.items():
        if key == "rejected" and value:
            rows.append(("rejected", f"{len(value)} symbol(s) with unresolved data"))
        elif key == "unmatched" and value:
            rows.append(("unmatched", f"{len(value)} entr{'y' if len(value) == 1 else 'ies'}"))
        elif key in ("rejected", "unmatched"):
            continue
        else:
            rows.append((str(key), str(value)))

    if not rows:
        return ""

    row_html = "".join(
        "<tr>"
        f"<td style='padding:4px 12px 4px 0;color:#5f6368;font-size:13px;white-space:nowrap'>{html.escape(k)}</td>"
        f"<td style='padding:4px 0;color:#202124;font-size:13px'><b>{html.escape(v)}</b></td>"
        "</tr>"
        for k, v in rows
    )
    return f"<table role='presentation' style='border-collapse:collapse'>{row_html}</table>"


def _render_html(
    job_key: str,
    description: str | None,
    status: str,
    summary: dict | None,
    error_detail: str | None,
    run_date: _dt.date,
) -> str:
    summary = summary or {}
    theme = _STATUS_THEME.get(status, _DEFAULT_THEME)
    accent, bg = theme["accent"], theme["bg"]
    badge_label = theme["label"] or status.upper()

    is_financials_job = "symbols_processed" in summary
    stats_html = _financials_stats_html(summary, accent) if is_financials_job else _generic_stats_html(summary)

    error_html = ""
    if error_detail:
        error_html = (
            "<div style='background:#fce8e6;border-radius:8px;padding:12px 16px;margin-top:14px'>"
            "<div style='color:#d93025;font-weight:600;margin-bottom:6px'>Error</div>"
            f"<pre style='white-space:pre-wrap;font-size:12px;color:#3c4043;margin:0'>{html.escape(error_detail)}</pre>"
            "</div>"
        )

    description_html = (
        f"<div style='color:#ffffff;font-size:13px;opacity:.9;margin-top:4px'>{html.escape(description)}</div>"
        if description
        else ""
    )

    return (
        "<div style='font-family:Arial,Helvetica,sans-serif;max-width:560px;margin:0 auto'>"
        f"<div style='background:{accent};border-radius:10px 10px 0 0;padding:16px 20px'>"
        "<div style='color:#ffffff;font-size:13px;opacity:.85;letter-spacing:.04em;text-transform:uppercase'>AlphaDecode Cron Update</div>"
        f"<div style='color:#ffffff;font-size:18px;font-weight:700;margin-top:2px'>{html.escape(job_key)}"
        f"<span style='background:rgba(255,255,255,.25);border-radius:12px;padding:2px 10px;font-size:12px;margin-left:10px;vertical-align:middle'>{badge_label}</span>"
        "</div>"
        f"{description_html}"
        "</div>"
        f"<div style='background:{bg};border-radius:0 0 10px 10px;padding:18px 20px;border:1px solid {accent}22;border-top:none'>"
        f"<p style='margin:0 0 12px;color:#5f6368;font-size:12px'>Run date (IST): <b>{run_date}</b></p>"
        f"{stats_html}"
        f"{error_html}"
        "</div>"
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

    icon = "✅" if status in ("success", "no_data_due") else "❌"
    subject = f"{icon} [AlphaDecode Cron] {job_key} — {status.upper()} — {run_date}"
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
            json={
                "from": formataddr((FROM_DISPLAY_NAME, from_email)),
                "to": recipients,
                "subject": subject,
                "html": body_html,
            },
            timeout=15,
        )
        if response.status_code >= 300:
            logger.error("Resend API error %s for %s: %s", response.status_code, job_key, response.text)
            return False
        return True
    except requests.RequestException:
        logger.exception("failed to send email for %s", job_key)
        return False
