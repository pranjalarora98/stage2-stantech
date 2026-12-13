"""#4127 - follow-ups must fire at the local wall-clock time the rep picked.

A follow-up scheduled for 09:00 in the tenant's timezone must not be reported by
GET /followups/due one minute before 09:00 local, and must be reported at 09:00
local. Checked for the ticket's tenant (Asia/Kolkata, fixed +05:30) and for a
DST zone, so a fix that hard-codes +05:30 does not pass.
"""
from datetime import datetime, timedelta, timezone

import pytest

import app as crm

UTC = timezone.utc


def _as_utc(value: str) -> datetime:
    """Parse an API timestamp; naive values are UTC by the API's convention."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _set_tenant_timezone(Session, tenant_id: int, tz: str):
    with Session() as db:
        db.get(crm.Tenant, tenant_id).timezone = tz
        db.commit()


def _due_ids(client, headers):
    r = client.get("/followups/due", params={"within_minutes": 0}, headers=headers)
    assert r.status_code == 200, r.text
    return {f["id"]: f for f in r.json()}


@pytest.mark.parametrize(
    "tenant, lead, tz, due_local, expected_utc, expected_label",
    [
        # The ticket: Acme rep picks 09:00 IST -> must fire at 03:30 UTC, not 09:00 UTC.
        (1, 3, "Asia/Kolkata", "2026-12-15T09:00:00",
         datetime(2026, 12, 15, 3, 30, tzinfo=UTC), "2026-12-15 09:00 IST"),
        # Same wall-clock time sent with an explicit offset must mean the same instant.
        (1, 3, "Asia/Kolkata", "2026-12-15T09:00:00+05:30",
         datetime(2026, 12, 15, 3, 30, tzinfo=UTC), "2026-12-15 09:00 IST"),
        # A client sending UTC explicitly: the offset wins over the tenant timezone.
        (1, 3, "Asia/Kolkata", "2026-12-15T03:30:00Z",
         datetime(2026, 12, 15, 3, 30, tzinfo=UTC), "2026-12-15 09:00 IST"),
        # DST zone: summer (EDT, UTC-4) and winter (EST, UTC-5) offsets differ.
        (2, 45, "America/New_York", "2026-07-01T09:00:00",
         datetime(2026, 7, 1, 13, 0, tzinfo=UTC), "2026-07-01 09:00 EDT"),
        (2, 45, "America/New_York", "2026-12-15T09:00:00",
         datetime(2026, 12, 15, 14, 0, tzinfo=UTC), "2026-12-15 09:00 EST"),
    ],
    ids=["ist-naive", "ist-with-offset", "utc-z", "new-york-summer", "new-york-winter"],
)
def test_followup_is_due_at_the_local_time_it_was_scheduled_for(
        client, db_sessionmaker, freeze_time,
        tenant, lead, tz, due_local, expected_utc, expected_label):
    _set_tenant_timezone(db_sessionmaker, tenant, tz)
    headers = {"X-Tenant-Id": str(tenant), "X-User-Id": str(1 if tenant == 1 else 4)}

    r = client.post(f"/leads/{lead}/followups", headers=headers,
                    json={"due_local": due_local, "note": "call back"})
    assert r.status_code == 200, r.text
    created = r.json()

    # One minute before the scheduled moment: not due yet.
    freeze_time(expected_utc - timedelta(minutes=1))
    assert created["id"] not in _due_ids(client, headers)

    # At the scheduled moment: due, and reported at the time the rep picked.
    freeze_time(expected_utc)
    due = _due_ids(client, headers)
    assert created["id"] in due, (
        f"follow-up for {due_local} ({tz}) not due at {expected_utc:%H:%M} UTC; "
        f"stored as {created['due_at_utc']} -> {created['due_local']}")
    assert due[created["id"]]["due_local"] == expected_label

    # The create response itself should already report the right instant.
    assert _as_utc(created["due_at_utc"]) == expected_utc
    assert created["due_local"] == expected_label
