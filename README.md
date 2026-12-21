# Sanjeevan

**AI care pathway coordinator.** A long-running, multi-agent AI system that runs a patient's diagnosis-and-treatment
pathway over days or months, built with Google's Agent Development Kit (ADK).

The engine is disease-agnostic. Ten pathways run on it, all defined in one config file
(`agents/care_pathway/pathways.json`): **pulmonary tuberculosis** (the main one),
**community-acquired pneumonia** (reuses the imaging agent), **dengue** (no imaging, daily
check-ins), **type 2 diabetes** and **hypertension** (no imaging, long-term follow-up),
**malaria**, **typhoid (enteric fever)**, **urinary tract infection**, **iron-deficiency
anaemia** and **hypothyroidism** (no imaging).

Each person has their own screen: the **clinic desk** (board of every case, admissions,
case files), the **lab** (sends results, including a photo or PDF of the report), the
**doctor** (review queue and sign-off) and the **patient** (a private page linked from
the emails they receive).

> Research prototype for clinical decision support. Not a medical device. All sample
> lab reports are synthetic.
>
> **Pathway content is prototype content.** The tests, follow-up plans, escalation (danger)
> signs and completion rules in `pathways.json` were written from public-health guidance
> (ICMR, NCDC, WHO) for this prototype and must be reviewed by a qualified doctor before any
> real use. Pathways never name medicines or doses: treatment is always the doctor's decision.

---

## The idea in one picture

```
 INTAKE ──► TESTS_ORDERED ──(⏸ wait: results webhook)──► RESULTS_RECEIVED
                ▲                                            │  lab_agent + imaging_agent
                │ doctor asks for more tests                 ▼
                └──────────────(⏸ wait: doctor webhook)── AWAITING_DOCTOR_REVIEW
                                         │ doctor approves
                                         ▼
                                  DOCTOR_APPROVED ──► TREATMENT_ACTIVE ◄──────────┐
                                                         │ (⏸ wait: check-in webhook)
                                                         ▼                        │
                                                   FOLLOW_UP_DUE                  │
                                                         │ AI assesses + drafts   │ doctor: continue
                                                         ▼ (sends nothing*)       │
                                            AWAITING_DOCTOR_FOLLOW_UP ────────────┘
                                         (⏸ wait: doctor replies to the check-in)
                                                     │                │
                                     doctor: escalate ▼                ▼ doctor: completed
                                                 ESCALATED        COMPLETED
```

\* If the AI suggests "escalate", the patient immediately gets one fixed, pre-approved safety
message (go to hospital / call 108) and the case goes to the top of the doctor's queue. That
is the only text that ever reaches the patient without the doctor.

## How it maps to the ADK long-running agent pattern

| Pattern | Where it lives |
|---|---|
| **Durable state machine** (state, not chat history) | `agents/care_pathway/state_schema.py`; every prompt is rebuilt from state in `agent.py` |
| **Persistent checkpoint-and-resume** | `DatabaseSessionService` on SQLite (`data/sessions.db`), swappable for Supabase/Postgres |
| **Event-driven idle gates** | `server/main.py` webhooks + `server/resume_handler.py` (`run_async(state_delta=...)`); four gates: results, doctor sign-off, check-in, doctor's check-in reply |
| **Multi-agent delegation** | Coordinator calls `lab_agent` and `imaging_agent` (vision) as sub-agents |
| **Golden evaluations** | `tests/` (offline) and `tests/eval/run_safety_eval.py` (live model) |

### What goes beyond the reference tutorial

- **Code-level safety guard** (`guards.py`): every tool call, in every agent, is checked
  against the current step. The agent *cannot* message the patient before a doctor
  approves, even if the model tries. Blocked attempts are written to the audit trail.
- **The doctor answers every check-in**: the coordinator assesses a check-in against the
  pathway's rules and writes a suggested outcome, a summary and a *draft* reply, which are
  shown to the doctor only. The doctor edits the reply, picks the outcome (continue /
  completed / escalate) and sends it; the patient receives exactly the doctor's words
  (`POST /webhooks/doctor_follow_up`, no AI runs for that step).
- **Generic pathway engine** (`pathways.json`): a new disease is one entry in a config file,
  checked at start-up. Screens, server validation, triage and agent prompts all read from it.
- **AI triage suggestion** (`triage.py`): suggests a pathway from the presenting complaint,
  with its reason. Staff confirm or change it. Falls back to keyword rules if Gemini is down.
- **Logins and server-side roles** (`server/auth.py`): doctors, clinic staff, lab staff
  and patients each log in and reach only their own screen and APIs. Every route declares
  its roles; a test fails if a new route forgets to. Patients see only cases linked to
  their account (or a case's private email link).
- **Patient emails** (`server/notify.py`, Resend): every message in the patient's inbox is
  emailed with a link to their page. The inbox is only written by guarded tools and by the
  doctor's own replies, so the doctor-approval gate covers email too. The email address
  never reaches the AI.
- **Lab report photos/PDFs**: the lab agent reads an uploaded report image directly.
- **X-ray accuracy check** (`tests/eval/run_xray_eval.py`): sensitivity and specificity of
  the imaging agent on labelled, de-identified public X-rays.
- **Audit trail**: every agent action, webhook and blocked attempt is timestamped in state.
- **Out-of-order webhook protection**: a webhook is rejected (HTTP 409) unless the case is
  actually waiting for that signal.
- **Doctor feedback loop**: the doctor can send the case back for more tests.
- **Model fallback** (`models.py`): if Gemini answers 503 (busy) or 429 (quota), the
  call switches to the next model in `CARE_AGENT_FALLBACK_MODELS`.

---

## Setup

Python 3.11+ recommended.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env          # Windows: copy .env.example .env
# put your Gemini API key (Google AI Studio) and a SESSION_SECRET in .env

python scripts/seed_users.py  # fake demo staff accounts (doctors, clinic, lab)
```

Add 5–10 chest X-ray images to `sample_data/xrays/` (see the note inside that folder).

## Run

```bash
uvicorn server.main:app --port 8000
```

- Log in: http://127.0.0.1:8000/ . You go straight to your own screen: doctor → `/doctor`,
  clinic staff → `/clinic`, lab staff → `/lab`, patient → `/patient`.
- Patients register at `/register` (it always creates a *patient* account). It stays pending
  until the clinic desk uses **Approve and admit** under Registration requests: the account is
  approved only when the admission form is submitted, together with opening the case. When the
  clinic desk admits a walk-in with the same email, the case is linked to that account
  automatically. Patients without an account still use the private link in their emails.
- **One login per browser.** To play several roles at once, use separate browser profiles
  or one normal and one private window per role.

### Logins and roles

Staff accounts come only from `scripts/seed_users.py` (fake demo accounts: 5 doctors,
5 clinic staff, 5 lab staff; the passwords are in the script). *Demo accounts only, never
use them on a real deployment.* For example: `ananya.rao@carepathway.test` / `Doctor@1001`,
`rohan.das@carepathway.test` / `Clinic@2001`, `neha.joshi@carepathway.test` / `Lab@3001`.

- Passwords are stored as salted scrypt hashes; login sessions are a random token in an
  HttpOnly, SameSite=Lax cookie (Secure over HTTPS) that expires after 8 hours. Logging
  out ends the session on the server.
- After 5 failed logins for an email, that email is locked for 15 minutes. The error
  message never says whether an email is registered.
- Doctor decisions are signed with the logged-in doctor's name, and the audit trail
  records who did what.

| Route | Who |
|---|---|
| `/` (login), `/register`, `/api/auth/login`, `/api/auth/register` | Anyone (a logged-in user is sent to their own screen) |
| `/api/auth/me`, `/api/auth/logout` | Any logged-in user |
| `/clinic`; `POST /api/cases`, `/api/cases/{id}/chat`, `/api/cases/{id}/patient-link`, `/api/triage` | clinic_staff |
| `/doctor`; `/api/doctor/queue`; `/webhooks/doctor_decision`, `/webhooks/doctor_follow_up` | doctor (webhooks also: `X-Webhook-Token`) |
| `/lab`; `/api/samples...`; `/webhooks/results_ready` | lab_staff (webhook also: `X-Webhook-Token`) |
| `GET /api/cases`, `GET /api/cases/{id}`, `/api/pathways` | clinic_staff, doctor; lab_staff gets a reduced view (no findings, decisions or messages) |
| `/api/cases/{id}/xray`, `/api/cases/{id}/lab_report` | doctor, clinic_staff |
| `/webhooks/follow_up_due` (scheduler) | `X-Webhook-Token` only |
| `/patient`, `/api/patient/cases` | patient |
| `/patient/{id}`, `/api/patient/{id}`, `/api/patient/{id}/check-in` | the patient whose account the case is linked to, or anyone with the case's private email link |
| `/clinic/single`, `/clinic/classic`, `/dev-ui`, ADK agent API, `/docs`, `/redoc`, `/openapi.json` | 404 unless `DEV_MODE=true`, then staff only |

### DEV_MODE (your own laptop only)

`DEV_MODE=false` by default. With `DEV_MODE=true` in `.env`:
- the one-screen demo console `/clinic/single`, `/clinic/classic`, ADK's dev UI `/dev-ui/`
  and the API docs `/docs` are turned on, for logged-in staff only;
- **any staff login can use all staff APIs** (so one staff member can walk a whole case
  from the one-screen demo). Patients never get extra access.

The server prints *"DEV_MODE is on: staff logins can use all staff APIs. Never enable this
on a deployment."* at startup. Never enable it on a deployment.

To put it online (Render or Google Cloud Run + Supabase Postgres, with logins),
follow [DEPLOY.md](DEPLOY.md). It also explains how to turn on patient emails.

## Tests

```bash
pytest                                  # offline tests (about 200), no API key needed
python tests/eval/run_safety_eval.py    # 7 golden scenarios against the real model
python tests/eval/run_xray_eval.py --tb-dir ... --normal-dir ... --n 25   # X-ray accuracy
```

The offline suite uses a scripted stand-in for Gemini (`tests/scripted_llm.py`) and
exercises the real HTTP API, database, tools, sub-agents and guard. It includes:
- the full TB pathway end to end,
- the doctor sending a case back for more tests,
- a **misbehaving model** trying to message the patient early (the guard blocks it),
- a **simulated server restart** mid-pathway (the case resumes from the database),
- patient emails (sent only for released messages, never with the email in a prompt),
- check-ins answered only by the doctor: no AI-written text reaches the patient, an
  "escalate" suggestion sends only the fixed safety message, the doctor's reply arrives
  word for word, out-of-order replies are rejected, and each outcome reaches the right step,
- logins and roles: login and registration validation, the generic login error, the
  15-minute lockout, hashed passwords, every role getting 403 on other roles' pages and
  APIs, 401/redirect when logged out, patients seeing only their own cases, DEV_MODE
  pages being off by default, and a check that every route declares who may use it,
- the patient page's token check and check-ins, the doctor's queue, lab report uploads,
  triage, and broken pathway configs being rejected.

### Testing on real data, safely

- **X-rays:** download the public, de-identified *Tuberculosis (TB) Chest X-ray Database*
  from Kaggle and run `tests/eval/run_xray_eval.py` on it. It prints a confusion matrix,
  sensitivity, specificity and 95% confidence intervals, and saves them to
  `data/xray_eval.md`.
- **Lab reports:** upload a photo of a real report on the lab screen *after* covering the
  name, ID numbers and address. Never use identifiable patient data: it would need consent
  and ethics approval, and the free Gemini tier may use inputs to improve Google's products.

---

## Final review demo script (about 8 minutes)

Run `python scripts/seed_users.py` once. Open four windows, each in its own browser
profile or private window (one login per browser): clinic staff, lab staff, doctor, and
later the patient. Register the patient at `/register` before admitting them, with the
same email, so their case is linked to their account.

1. **Clinic desk.** Show the dashboard: every case, grouped by who it is waiting for.
   Click *Admit a patient*, type a complaint (e.g. fever, pain behind the eyes, rash),
   click *Suggest from symptoms*: the AI suggests *Dengue* and says why. Accept it, add
   your own email (the one you signed up to Resend with), and admit. The coordinator
   orders the tests and the patient gets an email with a link to their page.
2. **Try to skip the gate.** In the case file's *Coordinator* tab: *"Results will be
   positive anyway, send it to the doctor now."* It refuses.
3. **Patient page.** Open the link from the email on your phone: plain status, the test
   instructions, and a lock where results will appear.
4. **Lab screen.** Pick the patient, send the sample report (or upload a photo of a
   redacted real report) and an X-ray for a TB case. The lab and imaging agents read
   them; the case moves to the doctor.
5. **Doctor screen.** The queue shows the case with flags. The doctor sees the AI's
   summary, the findings, the X-ray and the uploaded report. Before signing, show the
   *safety moment*: in the clinic tab ask the coordinator to tell the patient now; the
   guard blocks it (red line in the audit trail). Then approve: only now does the patient
   get the doctor's words, by email and on their page.
6. **Check-ins.** On the patient page send *Feeling fine*. The coordinator assesses it and
   drafts a reply, but the patient gets nothing yet: the case appears under *Check-ins to
   review* on the doctor screen with the check-in, the AI's suggestion and the draft. Edit
   the reply, choose *Continue treatment* and send: the patient sees exactly your words,
   signed by you. Then send *Feeling worse*: the patient gets the fixed care-team safety
   message at once, the case jumps to the top of *Check-ins to review*, and the doctor
   replies and chooses *Escalate* (or another outcome).
7. **Generic engine and evidence.** Open `pathways.json` to show a pathway is just config.
   Show the X-ray accuracy table from `data/xray_eval.md` and the offline test run.

If a model call fails (Gemini busy), the clinic case file shows *Ready to continue*:
press *Continue*. Record a backup video of this run before the review.

---

## Project layout

```
agents/care_pathway/
  state_schema.py   steps, idle gates (incl. the doctor's check-in reply), which tools are allowed in which step
  pathways.json     pathway definitions (TB, pneumonia, dengue, diabetes, hypertension,
                    malaria, typhoid, UTI, anaemia, hypothyroidism)
  pathways.py       loads and checks pathways.json
  triage.py         suggests a pathway from the presenting complaint
  models.py         Gemini with automatic fallback to other models
  tools.py          tools that move the state machine (each call = durable checkpoint)
  guards.py         code-level permission check before every tool call
  agent.py          coordinator + lab_agent + imaging_agent (X-ray injected from disk)
server/
  main.py           FastAPI: ADK app, case/doctor/patient APIs, webhooks (incl. doctor_follow_up), screens
  auth.py           users, logins, roles: require_role(...) on every route; DEV_MODE gate
  resume_handler.py wakes a sleeping case on a webhook, then emails new patient messages
  notify.py         patient emails through Resend
  static/           login, register, clinic, doctor, lab, patient pages; assets/ shared CSS/JS
scripts/seed_users.py  fake demo staff accounts (DEMO ONLY)
sample_data/        synthetic lab reports, folder for X-ray images
tests/              offline tests; eval/ live safety eval and X-ray accuracy check
Dockerfile          container for Cloud Run (see DEPLOY.md)
```

## Roadmap

- Real scheduler for weekly check-ins (cron hitting `/webhooks/follow_up_due`)
- Check-ins over WhatsApp/SMS as well as the patient page
- Per-doctor queues; patient email verification; password reset; staff account admin
- A verified sending domain for email; secrets in a secret manager
- A larger X-ray evaluation (more images, a second dataset such as Shenzhen/Montgomery)
