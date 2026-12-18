"""Doctor <-> patient messages for one case.

Stored in their own SQL table (case_messages) in the same database as cases and users, NOT in
the ADK session state, so a message never wakes the AI agent and the AI never replies to one.

Message text is stored and returned exactly as written. Pages show it with textContent
(see server/static/assets/thread.js), never as HTML.
"""

from datetime import datetime, timedelta

from sqlalchemy import DateTime, Integer, String, Text, func, select, update
from sqlalchemy.orm import Mapped, mapped_column

from server import auth
from server.auth import DOCTOR, PATIENT, Base, _utcnow

MAX_LENGTH = 2000
PATIENT_DAILY_LIMIT = 30          # messages per patient in any 24 hours

KIND_MESSAGE = "message"
KIND_CHECK_IN_REPLY = "check_in_reply"   # the doctor's reply to a check-in (also in the patient inbox)


class CaseMessage(Base):
    __tablename__ = "case_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(String(64), index=True)
    sender_user_id: Mapped[int] = mapped_column(Integer, index=True)
    sender_role: Mapped[str] = mapped_column(String(20))
    sender_name: Mapped[str] = mapped_column(String(100))
    body: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20), default=KIND_MESSAGE)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    read_by_patient_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    read_by_doctor_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat(timespec="milliseconds") + "Z" if ts else None


def public(m: CaseMessage) -> dict:
    return {"id": m.id, "from_role": m.sender_role, "from": m.sender_name, "body": m.body, "kind": m.kind,
            "ts": _iso(m.created_at), "read_by_patient": bool(m.read_by_patient_at),
            "read_by_doctor": bool(m.read_by_doctor_at)}


async def add(case_id: str, sender: auth.Account, body: str, kind: str = KIND_MESSAGE,
              created_at: datetime | None = None) -> dict:
    now = created_at or _utcnow()
    async with await auth.db() as s:
        m = CaseMessage(case_id=case_id, sender_user_id=sender.id, sender_role=sender.role,
                        sender_name=sender.full_name, body=body, kind=kind, created_at=now,
                        # the sender has obviously read their own message
                        read_by_patient_at=now if sender.role == PATIENT else None,
                        read_by_doctor_at=now if sender.role != PATIENT else None)
        s.add(m)
        await s.commit()
        return public(m)


async def thread(case_id: str) -> list[dict]:
    async with await auth.db() as s:
        rows = (await s.execute(select(CaseMessage).where(CaseMessage.case_id == case_id)
                                .order_by(CaseMessage.created_at, CaseMessage.id))).scalars().all()
    return [public(m) for m in rows]


async def mark_read(case_id: str, reader_role: str) -> int:
    """Marks the other side's messages on this case as read. Returns how many changed."""
    now = _utcnow()
    async with await auth.db() as s:
        if reader_role == PATIENT:
            stmt = (update(CaseMessage).where(CaseMessage.case_id == case_id, CaseMessage.sender_role != PATIENT,
                                              CaseMessage.read_by_patient_at.is_(None))
                    .values(read_by_patient_at=now))
        else:
            stmt = (update(CaseMessage).where(CaseMessage.case_id == case_id, CaseMessage.sender_role == PATIENT,
                                              CaseMessage.read_by_doctor_at.is_(None))
                    .values(read_by_doctor_at=now))
        n = (await s.execute(stmt)).rowcount or 0
        await s.commit()
        return n


async def sent_by_patient_last_day(user_id: int) -> int:
    since = _utcnow() - timedelta(hours=24)
    async with await auth.db() as s:
        return (await s.execute(select(func.count()).select_from(CaseMessage).where(
            CaseMessage.sender_user_id == user_id, CaseMessage.sender_role == PATIENT,
            CaseMessage.created_at >= since))).scalar_one()


async def unread_for_patient(case_ids: list[str]) -> dict[str, int]:
    if not case_ids:
        return {}
    async with await auth.db() as s:
        rows = (await s.execute(select(CaseMessage.case_id, func.count()).where(
            CaseMessage.case_id.in_(case_ids), CaseMessage.sender_role != PATIENT,
            CaseMessage.read_by_patient_at.is_(None)).group_by(CaseMessage.case_id))).all()
    return {cid: n for cid, n in rows}


async def doctor_overview() -> list[dict]:
    """One row per case that has messages: newest message first, with the doctors' unread count."""
    async with await auth.db() as s:
        latest = (await s.execute(select(CaseMessage.case_id, func.max(CaseMessage.created_at))
                                  .group_by(CaseMessage.case_id))).all()
        unread = dict((await s.execute(select(CaseMessage.case_id, func.count()).where(
            CaseMessage.sender_role == PATIENT, CaseMessage.read_by_doctor_at.is_(None))
            .group_by(CaseMessage.case_id))).all())
        out = []
        for cid, ts in latest:
            last = (await s.execute(select(CaseMessage).where(CaseMessage.case_id == cid)
                                    .order_by(CaseMessage.created_at.desc(), CaseMessage.id.desc()).limit(1))).scalar_one()
            out.append({"case_id": cid, "last_ts": _iso(ts), "last_from": last.sender_name,
                        "last_from_role": last.sender_role, "unread": unread.get(cid, 0)})
    out.sort(key=lambda r: r["last_ts"] or "", reverse=True)
    return out


__all__ = ["CaseMessage", "MAX_LENGTH", "PATIENT_DAILY_LIMIT", "KIND_MESSAGE", "KIND_CHECK_IN_REPLY",
           "add", "thread", "mark_read", "sent_by_patient_last_day", "unread_for_patient", "doctor_overview",
           "DOCTOR", "PATIENT"]
