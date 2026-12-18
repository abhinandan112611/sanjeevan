"""Emails to the patient, sent through Resend's web API.

Only messages that are already in the patient's inbox are emailed. Those come from tools
the safety guard allows (test instructions, the doctor-approved plan, check-in replies,
the fixed escalation notice), so the doctor-approval gate covers email too. Check-in replies are written by the doctor. The email
links to the patient's private portal page.

Settings (.env / Render):
    RESEND_API_KEY   re_... key from resend.com (no key = emails are skipped and logged)
    EMAIL_FROM       default "Sanjeevan <onboarding@resend.dev>". Resend's test sender
                     only delivers to the address you signed up with; verify a domain to
                     send to anyone.
    PUBLIC_BASE_URL  the site's address for links, e.g. https://care-pathway-agent.onrender.com
"""

import html
import logging
import os

import httpx

logger = logging.getLogger("care_pathway.email")

SUBJECTS = {
    "instructions": "Your tests have been requested",
    "doctor_approved_plan": "A message from your doctor",
    "follow_up": "Thanks for your check-in",
    "doctor_reply": "A reply from your doctor",
    "escalation_notice": "Your care team has been alerted",
}


def configured() -> bool:
    return bool(os.getenv("RESEND_API_KEY"))


def portal_link(session_id: str, token: str) -> str:
    base = os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/patient/{session_id}?t={token}"


def build_email(first_name: str, message: dict, link: str) -> tuple[str, str, str]:
    """Returns (subject, plain text, html)."""
    subject = SUBJECTS.get(message.get("kind", ""), "An update from your clinic")
    greeting = f"Dear {first_name}," if first_name else "Hello,"
    body = message.get("text", "")
    text = (f"{greeting}\n\n{body}\n\nSee all your messages and check in here:\n{link}\n\n"
            "City Clinic care team\n\nSent by Sanjeevan, a research prototype. In an emergency, go to the "
            "nearest hospital or call 108.")
    page = f"""<div style="font-family:Arial,sans-serif;max-width:560px;margin:auto;color:#1f2a30">
  <p style="font-size:13px;color:#56636a;margin:0 0 16px">City Clinic</p>
  <p>{html.escape(greeting)}</p>
  <p style="font-size:16px;line-height:1.5;background:#f4f7f5;border-radius:8px;padding:14px 16px">{html.escape(body)}</p>
  <p><a href="{html.escape(link)}" style="display:inline-block;background:#1f2a30;color:#fff;text-decoration:none;padding:10px 18px;border-radius:6px">Open your care page</a></p>
  <p style="font-size:12px;color:#85918f">City Clinic care team. Sent by Sanjeevan, a research prototype, not a medical service.
  In an emergency, go to the nearest hospital or call 108.</p>
</div>"""
    return subject, text, page


async def send_email(to: str, subject: str, text: str, page: str) -> tuple[bool, str]:
    """Sends one email. Never raises: returns (ok, detail) so a failed email cannot break a case."""
    key = os.getenv("RESEND_API_KEY", "")
    if not key:
        return False, "email is not set up (no RESEND_API_KEY)"
    sender = os.getenv("EMAIL_FROM", "Sanjeevan <onboarding@resend.dev>")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {key}"},
                json={"from": sender, "to": [to], "subject": subject, "text": text, "html": page},
            )
        if resp.status_code >= 300:
            detail = resp.text[:200]
            if resp.status_code == 403:
                detail = ("Resend refused the recipient. Its test sender only delivers to the email "
                          "you signed up with; use that address or verify a domain.")
            return False, f"HTTP {resp.status_code}: {detail}"
        return True, "sent"
    except httpx.HTTPError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _simple_email(greeting: str, lines: list[str], link: str = "", button: str = "") -> tuple[str, str]:
    """Plain text + HTML for a short notice. Every value is escaped for the HTML part."""
    text = greeting + "\n\n" + "\n\n".join(lines) + (f"\n\n{link}" if link else "") + (
        "\n\nCity Clinic care team\n\nSent by Sanjeevan, a research prototype. In an emergency, go to the "
        "nearest hospital or call 108.")
    paras = "".join(f'<p style="font-size:15px;line-height:1.5">{html.escape(x)}</p>' for x in lines)
    btn = (f'<p><a href="{html.escape(link)}" style="display:inline-block;background:#1f2a30;color:#fff;'
           f'text-decoration:none;padding:10px 18px;border-radius:6px">{html.escape(button)}</a></p>') if link else ""
    page = f"""<div style="font-family:Arial,sans-serif;max-width:560px;margin:auto;color:#1f2a30">
  <p style="font-size:13px;color:#56636a;margin:0 0 16px">City Clinic</p>
  <p>{html.escape(greeting)}</p>{paras}{btn}
  <p style="font-size:12px;color:#85918f">City Clinic care team. Sent by Sanjeevan, a research prototype, not a medical service.
  In an emergency, go to the nearest hospital or call 108.</p>
</div>"""
    return text, page


def _base() -> str:
    return os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def build_registration_email(first_name: str, approved: bool, reason: str = "") -> tuple[str, str, str]:
    greeting = f"Dear {first_name}," if first_name else "Hello,"
    if approved:
        subject = "Your City Clinic registration is approved"
        text, page = _simple_email(greeting, ["The clinic has approved your registration. You can now log in to see "
                                              "your care page and message your doctor."], _base() + "/", "Log in")
    else:
        subject = "About your City Clinic registration"
        text, page = _simple_email(greeting, ["The clinic could not approve your registration.",
                                              f"Reason: {reason}", "Please contact the clinic desk."])
    return subject, text, page


def build_new_message_email(first_name: str, session_id: str) -> tuple[str, str, str]:
    """Never contains the message itself: only that there is one, and a link (login needed)."""
    greeting = f"Dear {first_name}," if first_name else "Hello,"
    text, page = _simple_email(greeting, ["You have a new message from your doctor. Log in to read it."],
                               f"{_base()}/patient/{session_id}", "Read the message")
    return "You have a new message from your doctor", text, page


async def send_quietly(to: str, built: tuple[str, str, str]) -> tuple[bool, str]:
    """Sends if email is set up; otherwise does nothing. Never raises."""
    if not to or not configured():
        return False, "skipped (email not set up)"
    subject, text, page = built
    ok, detail = await send_email(to, subject, text, page)
    if not ok:
        logger.warning("Email %r not sent: %s", subject, detail)
    return ok, detail
