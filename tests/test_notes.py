"""GET /leads/{lead_id}/notes must only show notes on the caller's own tenant's leads.

Notes have no tenant_id of their own; they belong to a tenant through their lead. The
endpoint used to query notes by lead_id alone, so any tenant could read any lead's notes,
including Zenith's seeded CONFIDENTIAL pricing note on lead 50.
"""
import pytest

import app as crm

ACME, ZENITH = 1, 2


def _notes(client, tenant, lead_id):
    return client.get(f"/leads/{lead_id}/notes", headers={"X-Tenant-Id": str(tenant)})


def _lead_ids(Session, tenant):
    with Session() as db:
        return [l.id for l in db.query(crm.Lead).filter(crm.Lead.tenant_id == tenant)]


def _note_count(Session, lead_id):
    with Session() as db:
        return db.query(crm.Note).filter(crm.Note.lead_id == lead_id).count()


def test_acme_cannot_read_zeniths_confidential_note(client):
    r = _notes(client, ACME, 50)
    assert r.status_code == 404, f"tenant 1 read tenant 2's lead 50 notes: {r.text}"
    assert "CONFIDENTIAL" not in r.text


def test_owner_tenant_still_reads_its_own_notes(client, db_sessionmaker):
    r = _notes(client, ZENITH, 50)
    assert r.status_code == 200, r.text
    assert any("CONFIDENTIAL" in n["body"] for n in r.json())
    assert len(r.json()) == _note_count(db_sessionmaker, 50)


@pytest.mark.parametrize("caller, owner", [(ACME, ZENITH), (ZENITH, ACME)])
def test_no_cross_tenant_note_reads_on_any_lead(client, db_sessionmaker, caller, owner):
    leaked = {}
    for lead_id in _lead_ids(db_sessionmaker, owner):
        r = _notes(client, caller, lead_id)
        if r.status_code != 404:
            leaked[lead_id] = (r.status_code, len(r.json()) if r.status_code == 200 else r.text)
    assert not leaked, f"tenant {caller} got answers for tenant {owner}'s leads: {leaked}"


def test_unknown_lead_is_404_not_an_empty_list(client):
    # Same answer as another tenant's lead, so the response does not reveal which ids exist.
    assert _notes(client, ACME, 99999).status_code == 404
