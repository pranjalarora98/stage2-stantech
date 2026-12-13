"""
Stantech - Agent Tools API (CRM)

A small multi-tenant service that our AI sales agent and our human sales reps
both call. Tenants are separate customer companies sharing one database; every
request carries X-Tenant-Id (and X-User-Id for the acting rep or agent).

Run:  python app.py      (reseeds crm.db every time)
Docs: http://localhost:8000/docs
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Index, Integer, String,
                        Text, case, create_engine, or_, select, update)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, declarative_base, relationship, sessionmaker
from zoneinfo import ZoneInfo

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm.db")
engine = create_engine(f"sqlite:///{DB_PATH}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


# --------------------------------------------------------------------------- models
class Tenant(Base):
    __tablename__ = "tenants"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    timezone = Column(String, nullable=False, default="Asia/Kolkata")


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    name = Column(String, nullable=False)
    is_agent = Column(Boolean, default=False)   # True for the AI agent's service user


class Lead(Base):
    __tablename__ = "leads"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    name = Column(String, nullable=False)
    company = Column(String)
    phone = Column(String)
    stage = Column(String, default="new")       # new / contacted / qualified / won / lost
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    owner = relationship("User")
    notes = relationship("Note", back_populates="lead")


class Note(Base):
    __tablename__ = "notes"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    author_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    lead = relationship("Lead", back_populates="notes")
    author = relationship("User")


class FollowUp(Base):
    __tablename__ = "followups"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    due_at_utc = Column(DateTime, nullable=False)   # always stored in UTC
    note = Column(String)
    done = Column(Boolean, default=False)
    # Work-queue lease (POST /followups/claim): while leased_until is in the future the follow-up
    # belongs to the claim that set lease_token. If that worker never marks it done (e.g. it
    # crashed), the lease runs out and the follow-up is handed out again.
    lease_token = Column(String, nullable=True)
    leased_until = Column(DateTime, nullable=True)  # naive UTC, like due_at_utc


class OutboundMessage(Base):
    __tablename__ = "outbound_messages"
    __table_args__ = (
        # At most one message per (tenant, Idempotency-Key), enforced by the database so that
        # concurrent retries cannot both insert. A unique index rather than a table constraint so it
        # can be added to an existing SQLite table (CREATE UNIQUE INDEX). NULL keys never collide.
        Index("uq_outbound_messages_tenant_key", "tenant_id", "idempotency_key", unique=True),
    )
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    channel = Column(String, default="whatsapp")
    body = Column(Text, nullable=False)
    idempotency_key = Column(String, nullable=True)
    request_hash = Column(String, nullable=True)    # fingerprint of a keyed request, to detect key reuse
    status = Column(String, default="queued")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# --------------------------------------------------------------------------- app
app = FastAPI(title="Stantech Agent Tools API", version="0.4.1")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def tenant_id(x_tenant_id: int = Header(...)) -> int:
    return x_tenant_id


def current_user(x_user_id: int = Header(...), tenant: int = Depends(tenant_id),
                 db: Session = Depends(get_db)) -> User:
    user = db.query(User).filter(User.id == x_user_id, User.tenant_id == tenant).first()
    if not user:
        raise HTTPException(401, "unknown user for tenant")
    return user


# --------------------------------------------------------------------------- schemas
class LeadIn(BaseModel):
    name: str
    company: Optional[str] = None
    phone: Optional[str] = None


class LeadOut(BaseModel):
    id: int
    name: str
    company: Optional[str]
    phone: Optional[str]
    stage: str
    owner_id: Optional[int]
    owner_name: Optional[str]


class NoteIn(BaseModel):
    body: str


class NoteOut(BaseModel):
    id: int
    lead_id: int
    author: str
    body: str
    created_at: datetime


class FollowUpIn(BaseModel):
    due_local: datetime = Field(..., description=(
        "Wall-clock time in the tenant's timezone, e.g. 2026-12-15T09:00:00. "
        "If an explicit offset is given (e.g. +05:30 or Z) that exact instant is used instead."))
    note: Optional[str] = None


class FollowUpOut(BaseModel):
    id: int
    lead_id: int
    due_at_utc: datetime
    due_local: str
    note: Optional[str]
    done: bool


class MessageIn(BaseModel):
    lead_id: int
    body: str
    channel: str = "whatsapp"


class MessageOut(BaseModel):
    id: int
    lead_id: int
    channel: str
    status: str


# --------------------------------------------------------------------------- helpers
def lead_out(l: Lead) -> LeadOut:
    return LeadOut(id=l.id, name=l.name, company=l.company, phone=l.phone, stage=l.stage,
                   owner_id=l.owner_id, owner_name=l.owner.name if l.owner else None)


def to_local(dt_utc: datetime, tz: str) -> str:
    return dt_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M %Z")


def escape_like(s: str) -> str:
    """Make LIKE wildcards in user text literal; pair with escape='\\' on the LIKE."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def to_utc_naive(dt: datetime, tz: str) -> datetime:
    """Convert a client-supplied time to naive UTC for storage.

    A naive value is a wall-clock time in the tenant's timezone `tz`; a value with an
    explicit offset is honoured as given. DST edge cases follow zoneinfo's fold=0 rule:
    a time in a spring-forward gap lands just after it, an ambiguous fall-back time
    resolves to its first occurrence.
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- leads
@app.post("/leads", response_model=LeadOut)
def create_lead(payload: LeadIn, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    lead = Lead(tenant_id=tenant, name=payload.name, company=payload.company, phone=payload.phone)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead_out(lead)


@app.get("/leads", response_model=list[LeadOut])
def list_leads(q: Optional[str] = None,
               # upper bound keeps OFFSET inside SQLite's 64-bit integer (page=10**18 used to 500)
               page: int = Query(1, ge=1, le=1_000_000), page_size: int = Query(20, ge=1, le=100),
               tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    """List leads for the tenant, newest first. `q` does a case-insensitive match on name or company."""
    qry = db.query(Lead).filter(Lead.tenant_id == tenant)
    if q:
        # q is untrusted input: it goes to the database as a bound parameter, never as SQL text,
        # and the tenant filter lives in the same query that loads the rows (#4131).
        # On SQLite, ilike compiles to the same lower(col) LIKE lower(?) the hand-built SQL used.
        pattern = f"%{escape_like(q)}%"
        qry = qry.filter(or_(Lead.name.ilike(pattern, escape="\\"),
                             Lead.company.ilike(pattern, escape="\\")))
    # One pagination path for list and search (#4140). id is the primary key, so the order is
    # total: no ties, and a page boundary always falls in the same place for the same data.
    rows = qry.order_by(Lead.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return [lead_out(l) for l in rows]


@app.get("/leads/{lead_id}", response_model=LeadOut)
def get_lead(lead_id: int, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    return lead_out(lead)


@app.post("/leads/{lead_id}/claim", response_model=LeadOut)
def claim_lead(lead_id: int, user: User = Depends(current_user), tenant: int = Depends(tenant_id),
               db: Session = Depends(get_db)):
    """A rep (or the agent on a rep's behalf) takes ownership of an unowned lead.

    Exactly one of any number of concurrent claims wins; the others get 409. That includes a
    second claim by the current owner: agent workers share one user id, so a repeat cannot be
    told apart from a second worker, and only one of them may go on to work the lead.
    """
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    # Check-and-set in ONE statement. The database evaluates "owner_id IS NULL" against the row as
    # it is at write time, so of two concurrent claims only one matches. The read above is only
    # for the 404; it may already be stale and must never decide ownership.
    won = db.execute(
        update(Lead)
        .where(Lead.id == lead.id, Lead.tenant_id == tenant, Lead.owner_id.is_(None))
        .values(owner_id=user.id, stage=case((Lead.stage == "new", "contacted"), else_=Lead.stage))
        .execution_options(synchronize_session=False)
    ).rowcount == 1
    db.commit()
    db.refresh(lead)        # current owner: us if we won, otherwise whoever beat us
    if not won:
        raise HTTPException(409, f"lead already owned by user {lead.owner_id}")
    return lead_out(lead)


# --------------------------------------------------------------------------- notes
@app.get("/leads/{lead_id}/notes", response_model=list[NoteOut])
def list_notes(lead_id: int, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    # Notes have no tenant_id; they belong to a tenant through their lead, so check the lead first.
    # Another tenant's lead gets the same 404 as a missing one, so ids in other tenants stay hidden.
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    notes = db.query(Note).filter(Note.lead_id == lead.id).order_by(Note.created_at.desc()).all()
    return [NoteOut(id=n.id, lead_id=n.lead_id, author=n.author.name, body=n.body, created_at=n.created_at)
            for n in notes]


@app.post("/leads/{lead_id}/notes", response_model=NoteOut)
def add_note(lead_id: int, payload: NoteIn, user: User = Depends(current_user),
             tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    # Product rule: only the lead's owner (or the agent) may write notes on an owned lead.
    if lead.owner_id is not None and lead.owner_id != user.id and not user.is_agent:
        raise HTTPException(403, "only the lead owner can add notes")
    note = Note(lead_id=lead.id, author_id=user.id, body=payload.body)
    db.add(note)
    db.commit()
    db.refresh(note)
    return NoteOut(id=note.id, lead_id=note.lead_id, author=user.name, body=note.body, created_at=note.created_at)


# --------------------------------------------------------------------------- follow-ups
@app.post("/leads/{lead_id}/followups", response_model=FollowUpOut)
def schedule_followup(lead_id: int, payload: FollowUpIn, tenant: int = Depends(tenant_id),
                      db: Session = Depends(get_db)):
    """Schedule a follow-up at a local wall-clock time in the tenant's timezone."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    t = db.query(Tenant).get(tenant)
    due_utc = to_utc_naive(payload.due_local, t.timezone)   # tenant-local wall clock -> naive UTC
    fu = FollowUp(tenant_id=tenant, lead_id=lead.id, due_at_utc=due_utc, note=payload.note)
    db.add(fu)
    db.commit()
    db.refresh(fu)
    return followup_out(fu, t.timezone)


def followup_out(f: FollowUp, tz: str) -> FollowUpOut:
    return FollowUpOut(id=f.id, lead_id=f.lead_id, due_at_utc=f.due_at_utc,
                       due_local=to_local(f.due_at_utc, tz), note=f.note, done=f.done)


@app.get("/followups/due", response_model=list[FollowUpOut])
def due_followups(within_minutes: int = 60, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    """Read-only view: follow-ups not yet done that are due within the next `within_minutes`.

    Every caller sees every such follow-up on every call, including ones another worker is already
    handling. A worker that is going to ACT on follow-ups must take them with POST /followups/claim.
    """
    t = db.query(Tenant).get(tenant)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    horizon = now + timedelta(minutes=within_minutes)
    rows = (db.query(FollowUp).filter(FollowUp.tenant_id == tenant, FollowUp.done == False,
                                      FollowUp.due_at_utc <= horizon).order_by(FollowUp.due_at_utc).all())
    return [followup_out(f, t.timezone) for f in rows]


def _claimable_followups(f, tenant: int, now: datetime):
    """Conditions for a follow-up a worker may take now: due, not done, not leased (or lease ran out)."""
    return (f.tenant_id == tenant, f.done == False, f.due_at_utc <= now,
            or_(f.leased_until.is_(None), f.leased_until <= now))


@app.post("/followups/claim", response_model=list[FollowUpOut])
def claim_due_followups(limit: int = Query(10, ge=1, le=100), lease_seconds: int = Query(300, ge=10, le=3600),
                        user: User = Depends(current_user), tenant: int = Depends(tenant_id),
                        db: Session = Depends(get_db)):
    """Take up to `limit` follow-ups that are due now, for this caller alone.

    Each returned follow-up is leased for `lease_seconds`; no other claim gets it during that time.
    Act on it, then POST /followups/{id}/done. If the lease runs out first (the worker crashed or was
    too slow), the follow-up is handed out again: delivery is at-least-once, so keep the lease longer
    than acting takes.
    """
    t = db.get(Tenant, tenant)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    token = uuid.uuid4().hex
    pick = aliased(FollowUp)
    oldest_claimable = (select(pick.id).where(*_claimable_followups(pick, tenant, now))
                        .order_by(pick.due_at_utc).limit(limit))
    # One UPDATE both picks and leases the rows, and re-checks the conditions on each row as it
    # writes, so two concurrent claims can never lease the same follow-up. Then read back ours.
    db.execute(update(FollowUp)
               .where(FollowUp.id.in_(oldest_claimable), *_claimable_followups(FollowUp, tenant, now))
               .values(lease_token=token, leased_until=now + timedelta(seconds=lease_seconds))
               .execution_options(synchronize_session=False))
    db.commit()
    rows = db.query(FollowUp).filter(FollowUp.lease_token == token).order_by(FollowUp.due_at_utc).all()
    return [followup_out(f, t.timezone) for f in rows]


@app.post("/followups/{followup_id}/done", response_model=FollowUpOut)
def mark_followup_done(followup_id: int, user: User = Depends(current_user), tenant: int = Depends(tenant_id),
                       db: Session = Depends(get_db)):
    """Mark a follow-up handled: it is never claimed or listed as due again. Safe to repeat."""
    fu = db.query(FollowUp).filter(FollowUp.id == followup_id, FollowUp.tenant_id == tenant).first()
    if not fu:
        raise HTTPException(404, "follow-up not found")
    fu.done = True
    db.commit()
    db.refresh(fu)
    return followup_out(fu, db.get(Tenant, tenant).timezone)


# --------------------------------------------------------------------------- messages
def message_out(m: OutboundMessage) -> MessageOut:
    return MessageOut(id=m.id, lead_id=m.lead_id, channel=m.channel, status=m.status)


def message_fingerprint(payload: MessageIn) -> str:
    return hashlib.sha256(json.dumps(payload.model_dump(), sort_keys=True).encode()).hexdigest()


def find_message_by_key(db: Session, tenant: int, key: str) -> Optional[OutboundMessage]:
    return (db.query(OutboundMessage)
            .filter(OutboundMessage.tenant_id == tenant, OutboundMessage.idempotency_key == key)
            .first())


def replay_message(existing: OutboundMessage, fingerprint: str) -> MessageOut:
    """Answer a repeated keyed request with the message it already created."""
    # request_hash is NULL only on rows written before fingerprints existed; accept those.
    if existing.request_hash is not None and existing.request_hash != fingerprint:
        raise HTTPException(409, "Idempotency-Key was already used for a different message")
    return message_out(existing)


@app.post("/messages", response_model=MessageOut)
def send_message(payload: MessageIn, idempotency_key: Optional[str] = Header(None, max_length=255),
                 user: User = Depends(current_user), tenant: int = Depends(tenant_id),
                 db: Session = Depends(get_db)):
    """Queue an outbound message to a lead.

    Callers that may retry should send an Idempotency-Key header: repeating a request with the
    same key (per tenant) returns the original message instead of queueing it again, and reusing
    a key for a different message is a 409. Requests without a key are never deduplicated.
    """
    lead = db.query(Lead).filter(Lead.id == payload.lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    key = idempotency_key or None                      # an empty header counts as no key
    fingerprint = message_fingerprint(payload) if key else None
    if key:                                            # fast path: a retry after the first finished
        existing = find_message_by_key(db, tenant, key)
        if existing:
            return replay_message(existing, fingerprint)
    msg = OutboundMessage(tenant_id=tenant, lead_id=lead.id, channel=payload.channel,
                          body=payload.body, idempotency_key=key, request_hash=fingerprint)
    db.add(msg)
    try:
        db.commit()
    except IntegrityError:
        # A concurrent request with the same key committed first; the unique index stopped this one.
        db.rollback()
        existing = find_message_by_key(db, tenant, key) if key else None
        if existing is None:
            raise
        return replay_message(existing, fingerprint)
    db.refresh(msg)
    return message_out(msg)


@app.get("/messages", response_model=list[MessageOut])
def list_messages(lead_id: Optional[int] = None, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    qry = db.query(OutboundMessage).filter(OutboundMessage.tenant_id == tenant)
    if lead_id is not None:
        qry = qry.filter(OutboundMessage.lead_id == lead_id)
    return [message_out(m) for m in qry.order_by(OutboundMessage.id).all()]


# --------------------------------------------------------------------------- seed
FIRST = ["Aarav", "Diya", "Kabir", "Meera", "Rohan", "Sana", "Vihaan", "Zara", "Ishaan", "Nisha",
         "Arjun", "Priya", "Dev", "Anaya", "Kian", "Riya", "Neil", "Tara", "Yash", "Mira"]
LAST = ["Sharma", "Mehta", "O'Brien", "Kapoor", "Iyer", "D'Souza", "Bose", "Nair", "Gill", "Rao",
        "Khan", "Malhotra", "Reddy", "Joshi", "Sethi", "Pillai", "Chawla", "Dutta", "Verma", "Bhatia"]
COMPANIES = ["Northwind Traders", "Ridgeline Logistics", "Bluegrass Foods", "Harbor Textiles", "Pinecrest Pharma",
             "Summit Realty", "Oakwood Motors", "Lumen Energy", "Copperline Metals", "Vantage Retail"]


def seed():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    rnd = random.Random(42)
    db = SessionLocal()
    acme = Tenant(id=1, name="Acme Motors", timezone="Asia/Kolkata")
    zen = Tenant(id=2, name="Zenith Pharma", timezone="Asia/Kolkata")
    db.add_all([acme, zen])
    users = [User(id=1, tenant_id=1, name="Ravi (rep)"), User(id=2, tenant_id=1, name="Pooja (rep)"),
             User(id=3, tenant_id=1, name="acme-agent", is_agent=True),
             User(id=4, tenant_id=2, name="Karan (rep)"), User(id=5, tenant_id=2, name="Sneha (rep)"),
             User(id=6, tenant_id=2, name="zenith-agent", is_agent=True)]
    db.add_all(users)
    db.flush()
    leads = []
    for i in range(1, 61):
        t = 1 if i <= 42 else 2
        owner = None
        if rnd.random() < 0.5:
            owner = rnd.choice([1, 2] if t == 1 else [4, 5])
        leads.append(Lead(id=i, tenant_id=t, name=f"{rnd.choice(FIRST)} {rnd.choice(LAST)}",
                          company=rnd.choice(COMPANIES), phone=f"9{rnd.randint(100000000, 999999999)}",
                          stage=rnd.choice(["new", "new", "contacted", "qualified", "won", "lost"]) if owner else "new",
                          owner_id=owner, created_at=datetime(2026, 11, 1) + timedelta(hours=i * 7)))
    # a few guaranteed search targets
    leads[4].name = "Siobhan O'Brien"; leads[4].company = "Harbor Textiles"
    leads[9].name = "Marcus D'Souza"; leads[9].company = "Ridgeline Logistics"
    db.add_all(leads)
    db.flush()
    notes = []
    for i in range(1, 61):
        t = 1 if i <= 42 else 2
        for _ in range(rnd.randint(0, 2)):
            notes.append(Note(lead_id=i, author_id=rnd.choice([1, 2] if t == 1 else [4, 5]),
                              body=rnd.choice(["Called, no answer.", "Interested, wants a demo next week.",
                                               "Asked for pricing sheet.", "Decision maker is the CFO.",
                                               "Follow up after their board meeting."]),
                              created_at=datetime(2026, 11, 20) + timedelta(hours=rnd.randint(1, 300))))
    # Zenith Pharma's lead 50 carries a sensitive note
    notes.append(Note(lead_id=50, author_id=4, created_at=datetime(2026, 12, 1, 10, 0),
                      body="CONFIDENTIAL - Zenith internal: offered 38% off list to win against Acme Motors. Do not share."))
    db.add_all(notes)
    db.add_all([FollowUp(tenant_id=1, lead_id=3, due_at_utc=datetime(2026, 12, 15, 3, 30), note="Demo call"),
                FollowUp(tenant_id=1, lead_id=7, due_at_utc=datetime(2026, 12, 16, 5, 0), note="Send proposal"),
                FollowUp(tenant_id=2, lead_id=47, due_at_utc=datetime(2026, 12, 15, 4, 0), note="Pricing discussion")])
    db.commit()
    db.close()


if __name__ == "__main__":
    import uvicorn
    seed()
    print(f"seeded {DB_PATH}")
    uvicorn.run(app, host="0.0.0.0", port=8000)
