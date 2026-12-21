"""Screenshots of every screen, logged in as each role, for a visual check.

DEMO DATA ONLY. Needs the server running (uvicorn server.main:app --port 8000) and the
demo staff accounts (scripts/seed_users.py). It creates two made-up patients if missing:
    shot.patient@example.com   approved, with a case and a message thread
    shot.pending@example.com   left pending (for the waiting-for-approval page; if someone
                               approves it, the next free shot.pendingN@example.com is used)
Admitting the first patient runs the coordinator once (a Gemini call) the first time only.

    .venv\\Scripts\\python.exe -m pip install playwright
    .venv\\Scripts\\python.exe -m playwright install chromium
    .venv\\Scripts\\python.exe scripts\\screenshot_pages.py [--base http://127.0.0.1:8000] [--no-dark]

Saves PNGs at 1280px and 360px wide (plus dark mode at 1280px) to data/screenshots/ and prints
automatic checks: Log out visible and inside the viewport, its colours, and sideways scrolling.
"""

import argparse
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "data" / "screenshots"

from scripts.seed_users import DEMO_ACCOUNTS  # noqa: E402

STAFF = {role: (email, pw) for _, email, pw, role, _ in DEMO_ACCOUNTS
         if email in ("rohan.das@carepathway.test", "ananya.rao@carepathway.test", "neha.joshi@carepathway.test")}
PATIENT_PW = "Shot@Pass1"           # made-up account, demo only
PATIENT = {"full_name": "Shreya Demo", "email": "shot.patient@example.com", "phone": "9876500011",
           "date_of_birth": "1991-07-14", "sex": "Female"}
PENDING = {"full_name": "Pranav Demo", "email": "shot.pending@example.com", "phone": "9876500022",
           "date_of_birth": "1979-02-03", "sex": "Male"}
WIDTHS = {1280: 860, 360: 760}

CHECK_JS = """() => {
  const b = document.querySelector('.logout-btn');
  const doc = document.documentElement;
  const out = {sideways: doc.scrollWidth > doc.clientWidth, scrollWidth: doc.scrollWidth, clientWidth: doc.clientWidth};
  if (!b) return {...out, logout: 'MISSING'};
  const r = b.getBoundingClientRect(), cs = getComputedStyle(b);
  let bg = 'rgba(0, 0, 0, 0)', el = b.parentElement;
  while (el && /rgba\\(0, 0, 0, 0\\)|transparent/.test(bg)) { bg = getComputedStyle(el).backgroundColor; el = el.parentElement; }
  const bodyBg = getComputedStyle(document.body).backgroundImage;
  return {...out, logout: (r.width > 0 && r.height > 0 && r.right <= doc.clientWidth + 1 && r.left >= 0) ? 'visible' : 'NOT VISIBLE',
          box: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
          color: cs.color, border: cs.borderTopColor + ' ' + cs.borderTopWidth, padding: cs.padding,
          radius: cs.borderTopLeftRadius, font: cs.fontSize + ' ' + cs.fontWeight, behind: bg,
          gradient: bodyBg !== 'none'};
}"""


def login(ctx, base, email, password):
    r = ctx.request.post(f"{base}/api/auth/login", data={"email": email, "password": password})
    if not r.ok:
        raise SystemExit(f"Login failed for {email}: {r.status} {r.text()}")


def ensure_patient(browser, base, clinic, person):
    """Registers the demo patient if needed and makes sure they are admitted (approve and admit
    when still pending; admit when approved but without a case). Returns their latest case id."""
    ctx = browser.new_context()
    r = ctx.request.post(f"{base}/api/auth/register",
                         data={**person, "password": PATIENT_PW, "confirm_password": PATIENT_PW})
    if r.status not in (200, 409):
        raise SystemExit(f"Register failed: {r.status} {r.text()}")
    ctx.close()
    people = clinic.request.get(f"{base}/api/clinic/patients", params={"q": person["email"]}).json()
    me = next((p for p in people if p["email"] == person["email"] and p["kind"] == "registered"), None)
    if me:
        return me["latest_case"]["session_id"]
    regs = clinic.request.get(f"{base}/api/clinic/registrations").json()
    acc = next(p for p in regs["requests"] + regs["approved_waiting"] if p["email"] == person["email"])
    print("Admitting the demo patient (runs the coordinator once)...")
    r = clinic.request.post(f"{base}/api/cases", timeout=180000, data={
        "name": acc["full_name"], "age": acc["age"], "sex": acc["sex"], "phone": acc["phone"],
        "email": "", "symptoms": "Cough for 3 weeks, evening fever, night sweats", "pathway": "tb",
        "patient_user_id": acc["id"], "approve_registration": acc["status"] == "pending"})
    if not r.ok:
        raise SystemExit(f"Admit failed: {r.status} {r.text()}")
    return r.json()["session_id"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--no-dark", action="store_true")
    args = ap.parse_args()
    base = args.base.rstrip("/")
    OUT.mkdir(parents=True, exist_ok=True)
    report = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        api = {}
        for role in ("clinic_staff", "doctor", "lab_staff"):
            api[role] = browser.new_context()
            login(api[role], base, *STAFF[role])
        clinic, doctor = api["clinic_staff"], api["doctor"]

        # --- demo data
        sid = ensure_patient(browser, base, clinic, PATIENT)
        # The pending demo patient must still be pending. If someone approved it at the clinic desk,
        # use the next free shot.pendingN@example.com instead.
        pending_emails = {p["email"] for p in clinic.request.get(f"{base}/api/clinic/registrations").json()["requests"]}
        reg = browser.new_context()
        for n in range(1, 100):
            email = PENDING["email"] if n == 1 else PENDING["email"].replace("@", f"{n}@")
            if email in pending_emails:
                break                                    # still pending: reuse it
            r = reg.request.post(f"{base}/api/auth/register",
                                 data={**PENDING, "email": email, "password": PATIENT_PW, "confirm_password": PATIENT_PW})
            if r.status == 200:
                break                                    # new account, starts pending
            # 409: taken, and approved or rejected by someone: try the next address
        reg.close()
        PENDING["email"] = email
        pending_id = next(p["id"] for p in clinic.request.get(f"{base}/api/clinic/registrations").json()["requests"]
                          if p["email"] == PENDING["email"])
        # a case waiting for the doctor's sign-off, for the doctor case page (if there is one)
        all_cases = clinic.request.get(f"{base}/api/cases").json()
        review = next((r["session_id"] for r in all_cases if r["current_step"] == "AWAITING_DOCTOR_REVIEW"),
                      next((r["session_id"] for r in all_cases if r["session_id"] != sid), sid))
        def patient_writes():
            """A fresh unread message for the doctor (the angle brackets must show as plain text)."""
            ctx = browser.new_context()
            login(ctx, base, PATIENT["email"], PATIENT_PW)
            ctx.request.post(f"{base}/api/patient/{sid}/messages",
                             data={"body": "Is it all right to take the tablets after food? <b>not bold</b>"})
            ctx.close()

        def shoot(name, who, path, wait_for=None, dark=False, after=None):
            for width, height in ([(1280, 860)] if dark else WIDTHS.items()):
                ctx = browser.new_context(viewport={"width": width, "height": height},
                                          color_scheme="dark" if dark else "light")
                if who:
                    login(ctx, base, *who)
                page = ctx.new_page()
                page.goto(base + path, wait_until="networkidle")
                if wait_for:
                    page.wait_for_selector(wait_for, timeout=15000)
                page.wait_for_timeout(700)
                if after:
                    after(page)
                file = OUT / f"{name}{'-dark' if dark else ''}-{width}.png"
                page.screenshot(path=str(file), full_page=True)
                check = page.evaluate(CHECK_JS)
                report.append((file.name, check))
                ctx.close()

        pages = [
            ("login", None, "/", "#email"),
            ("register", None, "/register", "#full_name"),
            ("waiting-for-approval", (PENDING["email"], PATIENT_PW), "/patient", "#pending:not([hidden])"),
            ("clinic-requests", STAFF["clinic_staff"], "/clinic#requests", "#requests .person"),
            ("clinic-board", STAFF["clinic_staff"], "/clinic", "#board .col"),
            ("clinic-patients", STAFF["clinic_staff"], "/clinic#patients", "#patients .person"),
            ("clinic-approve-admit", STAFF["clinic_staff"], f"/clinic#admit-{pending_id}", "#admit-linked:not([hidden])"),
            ("doctor-unread", STAFF["doctor"], "/doctor", "#q-msgs .ticket .badge"),
            # after doctor-unread: opening the demo patient's own case would mark their message read
            ("doctor-case", STAFF["doctor"], f"/doctor#{review}", "#c-name"),
            ("lab", STAFF["lab_staff"], "/lab", "#q-wait"),
        ]
        for dark in ([False] if args.no_dark else [False, True]):
            patient_writes()
            for name, who, path, sel in pages:
                shoot(name, who, path, sel, dark=dark)
            # doctor with the thread open (this marks the patient's message read), then reply once
            shoot("doctor-thread", STAFF["doctor"], f"/doctor#{sid}", "#thread .tmsg", dark=dark,
                  after=lambda p: p.locator("#msgs-block").scroll_into_view_if_needed())
            thread = doctor.request.get(f"{base}/api/doctor/messages/{sid}").json()["messages"]
            if thread and thread[-1]["from_role"] == "patient":
                doctor.request.post(f"{base}/api/doctor/messages/{sid}",
                                    data={"body": "Yes, after food is fine. Take them at the same time each day."})
            shoot("patient-dashboard", (PATIENT["email"], PATIENT_PW), "/patient", ".casecard", dark=dark)
            shoot("patient-case-thread", (PATIENT["email"], PATIENT_PW), f"/patient/{sid}", "#thread .tmsg", dark=dark)
        browser.close()

    print(f"\nScreenshots in {OUT}\n")
    bad = 0
    for name, c in report:
        flags = []
        logged_out = name.startswith(("login", "register"))
        if c.get("logout") != "visible" and not logged_out:
            flags.append(f"LOG OUT {c.get('logout')}")
        if c["sideways"]:
            flags.append(f"SIDEWAYS SCROLL ({c['scrollWidth']} > {c['clientWidth']})")
        bad += bool(flags)
        detail = (f"logout {c.get('box')} text {c.get('color')} border {c.get('border')} on {c.get('behind')}"
                  if c.get("logout") not in (None, "MISSING") else "no logout button (logged-out page)")
        print(f"{'!!' if flags else 'ok'} {name:38} {'; '.join(flags) or detail}")
    print(f"\n{bad} page(s) with problems." if bad else "\nAutomatic checks passed. Now look at every screenshot.")


if __name__ == "__main__":
    main()
