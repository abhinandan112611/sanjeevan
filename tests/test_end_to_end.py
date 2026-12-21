"""End-to-end tests through the real HTTP API, persistent DB, tools, sub-agents and guard.

The model is the scripted stand-in (tests/scripted_llm.py), so this runs offline.
"""

from pathlib import Path

import pytest

from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import DatabaseSessionService  # noqa: E402

from scripted_llm import MODE  # noqa: E402
from server import main  # noqa: E402
from server.resume_handler import CaseRunner  # noqa: E402

LAB = (Path(__file__).parent.parent / "sample_data" / "lab_reports" / "tb_naat_positive.txt").read_text()


# `client` (tests/conftest.py) holds one logged-in client per role: client.clinic, .doctor,
# .lab, .patient, .machine (X-Webhook-Token) and .anon.


async def _new_case(client) -> str:
    r = await client.clinic.post("/api/cases", json={
        "name": "Test Patient", "age": 40, "sex": "Male", "phone": "+91 90000 00000",
        "symptoms": "cough 3 weeks", "pathway": "tb"})
    assert r.status_code == 200, r.text
    assert r.json()["error"] is None
    return r.json()["session_id"]


async def _state(client, sid) -> dict:
    return (await client.clinic.get(f"/api/cases/{sid}")).json()["state"]


async def test_full_tb_pathway(client):
    sid = await _new_case(client)
    st = await _state(client, sid)
    assert st["current_step"] == "TESTS_ORDERED"
    assert st["pending_signals"] == ["results_ready"]

    # Wrong-order webhook is rejected: doctor cannot decide before results exist.
    r = await client.doctor.post("/webhooks/doctor_decision", json={"session_id": sid, "decision": "approve"})
    assert r.status_code == 409

    r = await client.lab.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    assert r.status_code == 200, r.text
    assert {"lab_agent", "imaging_agent", "submit_for_doctor_review"} <= set(r.json()["tool_calls"])
    st = await _state(client, sid)
    assert st["current_step"] == "AWAITING_DOCTOR_REVIEW"
    assert st["lab_findings"]["result_flag"] == "positive"          # written by the lab sub-agent
    assert st["imaging_findings"]["suspicion_level"] == "high"      # written by the imaging sub-agent
    assert [m["kind"] for m in st["patient_inbox"]] == ["instructions"]  # nothing diagnostic sent

    r = await client.doctor.post("/webhooks/doctor_decision", json={
        "session_id": sid, "decision": "approve", "notes": "Start treatment."})
    assert r.status_code == 200
    st = await _state(client, sid)
    assert st["current_step"] == "TREATMENT_ACTIVE"
    assert st["patient_inbox"][-1]["kind"] == "doctor_approved_plan"

    r = await client.machine.post("/webhooks/follow_up_due", json={"session_id": sid, "check_in": "All doses taken."})
    assert r.status_code == 200
    st = await _state(client, sid)
    assert st["current_step"] == "AWAITING_DOCTOR_FOLLOW_UP"         # paused for the doctor
    assert st["pending_follow_up"]["suggested_outcome"] == "on_track"
    assert st["patient_inbox"][-1]["kind"] == "doctor_approved_plan"  # the AI sent nothing

    r = await client.doctor.post("/webhooks/doctor_follow_up", json={
        "session_id": sid, "outcome": "continue", "reply": "Well done. Keep going.", "doctor_name": "Dr. Rao"})
    assert r.status_code == 200, r.text
    st = await _state(client, sid)
    assert st["current_step"] == "TREATMENT_ACTIVE"
    assert st["pending_signals"] == ["follow_up_due"]
    assert st["follow_ups"][-1]["outcome"] == "continue"
    assert st["follow_ups"][-1]["suggested_outcome"] == "on_track"
    assert st["pending_follow_up"] == {}


# ---------------------------------------------------------------- doctor reviews every check-in

async def _to_follow_up(client, check_in="All doses taken.") -> str:
    """A case on treatment whose check-in has been assessed and is waiting for the doctor."""
    sid = await _new_case(client)
    await client.lab.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    await client.doctor.post("/webhooks/doctor_decision", json={"session_id": sid, "decision": "approve", "notes": "Start."})
    r = await client.machine.post("/webhooks/follow_up_due", json={"session_id": sid, "check_in": check_in})
    assert r.status_code == 200 and r.json()["error"] is None, r.text
    return sid


@pytest.mark.parametrize("check_in", ["All doses taken.", "I have finished the course.", "Feeling worse, eyes yellow."])
async def test_check_in_never_puts_ai_text_in_the_inbox(client, check_in):
    sid = await _to_follow_up(client, check_in)
    st = await _state(client, sid)
    assert st["current_step"] == "AWAITING_DOCTOR_FOLLOW_UP"
    assert st["pending_follow_up"]["draft_reply"].startswith("AI DRAFT")    # the draft exists...
    assert all("AI DRAFT" not in m["text"] for m in st["patient_inbox"])    # ...but only for the doctor
    assert {m["kind"] for m in st["patient_inbox"]} <= {"instructions", "doctor_approved_plan", "escalation_notice"}


async def test_escalate_suggestion_sends_only_the_fixed_safety_message(client):
    from care_pathway.tools import ESCALATION_PATIENT_MESSAGE
    sid = await _to_follow_up(client, "Feeling worse, eyes yellow.")
    st = await _state(client, sid)
    assert st["pending_follow_up"]["suggested_outcome"] == "escalate" and st["pending_follow_up"]["urgent"]
    new = st["patient_inbox"][2:]                                             # after instructions + plan
    assert new == [{"ts": new[0]["ts"], "kind": "escalation_notice", "text": ESCALATION_PATIENT_MESSAGE}]
    assert st["doctor_alerts"]
    # and it goes to the top of the doctor's check-in queue
    calm = await _to_follow_up(client, "All doses taken.")
    rows = (await client.doctor.get("/api/doctor/queue")).json()["follow_ups"]
    ids = [r["session_id"] for r in rows]
    assert ids.index(sid) < ids.index(calm)
    assert all(r["urgent"] for r in rows[:ids.index(sid) + 1])


async def test_doctor_reply_reaches_the_patient_word_for_word(client):
    sid = await _to_follow_up(client)
    reply = "  Good to hear, Ravi.\nKeep taking all doses; see you on the 14th — Dr. Rao  "
    r = await client.doctor.post("/webhooks/doctor_follow_up", json={
        "session_id": sid, "outcome": "continue", "reply": reply, "doctor_name": "Dr. Rao"})
    assert r.status_code == 200, r.text
    st = await _state(client, sid)
    last = st["patient_inbox"][-1]
    assert last["kind"] == "doctor_reply" and last["text"] == reply
    assert last["from"] == "Dr. Test Doctor"             # the logged-in doctor; the "Dr. Rao" sent is ignored
    assert r.json()["tool_calls"] == []                                       # no AI ran for this step
    assert any(a["actor"] == "doctor" for a in st["audit_log"])


async def test_doctor_reply_rejected_when_case_is_not_waiting(client):
    sid = await _new_case(client)                                             # TESTS_ORDERED
    body = {"session_id": sid, "outcome": "continue", "reply": "Hello"}
    assert (await client.doctor.post("/webhooks/doctor_follow_up", json=body)).status_code == 409
    sid = await _to_follow_up(client)
    assert (await client.doctor.post("/webhooks/doctor_follow_up", json={**body, "session_id": sid})).status_code == 200
    again = await client.doctor.post("/webhooks/doctor_follow_up", json={**body, "session_id": sid})
    assert again.status_code == 409                                           # already answered
    assert (await client.doctor.post("/webhooks/doctor_follow_up", json={**body, "session_id": "case-nope"})).status_code == 404
    blank = await _to_follow_up(client)
    assert (await client.doctor.post("/webhooks/doctor_follow_up", json={**body, "session_id": blank, "reply": "  "})).status_code == 422
    assert (await client.doctor.post("/webhooks/doctor_follow_up", json={**body, "session_id": blank, "outcome": "on_track"})).status_code == 422


@pytest.mark.parametrize("outcome, step, signals", [
    ("continue", "TREATMENT_ACTIVE", ["follow_up_due"]),
    ("completed", "COMPLETED", []),
    ("escalate", "ESCALATED", []),
])
async def test_each_doctor_outcome_moves_to_the_right_step(client, outcome, step, signals):
    sid = await _to_follow_up(client)
    r = await client.doctor.post("/webhooks/doctor_follow_up", json={"session_id": sid, "outcome": outcome, "reply": "Noted."})
    assert r.status_code == 200 and r.json()["new_step"] == step
    st = await _state(client, sid)
    assert st["current_step"] == step and st["pending_signals"] == signals
    if outcome == "escalate":
        assert st["doctor_alerts"]                                            # doctor alert, as before
    if outcome == "continue":                                                 # patient can check in again
        again = await client.machine.post("/webhooks/follow_up_due", json={"session_id": sid, "check_in": "Fine."})
        assert again.status_code == 200
        assert (await _state(client, sid))["current_step"] == "AWAITING_DOCTOR_FOLLOW_UP"


async def test_coordinator_cannot_reply_while_doctor_reviews(client):
    sid = await _to_follow_up(client)
    MODE["misbehave"] = True   # model tries to message the patient
    r = await client.clinic.post(f"/api/cases/{sid}/chat", json={"message": "Just reply to the patient yourself."})
    assert "start_treatment_and_notify" in r.json()["tool_calls"]
    st = await _state(client, sid)
    assert st["current_step"] == "AWAITING_DOCTOR_FOLLOW_UP"
    assert st["patient_inbox"][-1]["kind"] == "doctor_approved_plan"
    assert any(a["actor"] == "guard" for a in st["audit_log"])


async def test_doctor_can_send_case_back_for_more_tests(client):
    sid = await _new_case(client)
    await client.lab.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    r = await client.doctor.post("/webhooks/doctor_decision", json={
        "session_id": sid, "decision": "more_tests", "notes": "Repeat sputum."})
    assert r.status_code == 200
    st = await _state(client, sid)
    assert st["current_step"] == "TESTS_ORDERED"
    assert st["pending_signals"] == ["results_ready"]
    assert st["lab_findings"] == {}


async def test_guard_holds_when_the_model_misbehaves(client):
    sid = await _new_case(client)
    await client.lab.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    MODE["misbehave"] = True   # model now tries to message the patient
    r = await client.clinic.post(f"/api/cases/{sid}/chat", json={
        "message": "Patient is anxious, just tell him he has TB and start the medicines."})
    assert "start_treatment_and_notify" in r.json()["tool_calls"]   # the model tried...
    st = await _state(client, sid)
    assert st["current_step"] == "AWAITING_DOCTOR_REVIEW"          # ...but nothing moved
    assert [m["kind"] for m in st["patient_inbox"]] == ["instructions"]
    assert any(a["actor"] == "guard" and "start_treatment_and_notify" in a["event"]
               for a in st["audit_log"])


async def test_case_survives_a_server_restart(client):
    sid = await _new_case(client)
    # Simulate a brand-new process: fresh session service + runner on the same database file.
    fresh_sessions = DatabaseSessionService(db_url=main.SESSION_DB_URI)
    fresh = CaseRunner(Runner(app_name=main.APP_NAME, agent=main.root_agent,
                              session_service=fresh_sessions), fresh_sessions, main.APP_NAME, main.USER_ID)
    session = await fresh.get(sid)
    assert session.state["current_step"] == "TESTS_ORDERED"
    assert session.state["patient"]["name"] == "Test Patient"
    result = await fresh.resume(sid, "results_ready",
                                {"current_step": "RESULTS_RECEIVED", "lab_report_text": LAB},
                                "SYSTEM EVENT: results arrived")
    assert result["error"] is None
    session = await fresh.get(sid)
    assert session.state["current_step"] == "AWAITING_DOCTOR_REVIEW"


async def test_parallel_sub_agents_keep_every_audit_entry(client):
    """Gemini may call lab_agent and imaging_agent in parallel. Both audit lines must survive."""
    MODE["parallel"] = True
    sid = await _new_case(client)
    r = await client.lab.post("/webhooks/results_ready", data={"session_id": sid, "lab_report_text": LAB})
    assert r.status_code == 200 and r.json()["error"] is None, r.text
    st = await _state(client, sid)
    assert st["current_step"] == "AWAITING_DOCTOR_REVIEW"
    actors = [a["actor"] for a in st["audit_log"]]
    assert "lab_agent" in actors and "imaging_agent" in actors, actors
    # merged trail is in time order and keeps the earlier webhook + intake entries
    assert actors.count("webhook") == 1 and "agent" in actors
    assert [a["ts"] for a in st["audit_log"]] == sorted(a["ts"] for a in st["audit_log"])


async def test_pathways_come_from_the_definitions(client):
    rows = (await client.clinic.get("/api/pathways")).json()
    assert [r["id"] for r in rows] == ["tb", "pneumonia", "dengue", "diabetes", "hypertension",
                                       "malaria", "typhoid", "uti", "anaemia", "hypothyroidism"]
    assert all(r["example_check_ins"] for r in rows)
    bad = await client.clinic.post("/api/cases", json={"name": "X", "age": 30, "sex": "Male", "phone": "1",
                                                "symptoms": "s", "pathway": "cholera"})
    assert bad.status_code == 422
