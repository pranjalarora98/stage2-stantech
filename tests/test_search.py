"""#4131 - GET /leads?q=... must treat q as text, never as SQL.

Before the fix q was pasted into the SQL string: an apostrophe crashed the query
(500), and a crafted q could drop the tenant filter and read other tenants' data.
"""
import pytest

import app as crm

ACME, ZENITH = 1, 2


def _search(client, q, tenant=ACME):
    return client.get("/leads", params={"q": q, "page_size": 100},
                      headers={"X-Tenant-Id": str(tenant)})


def _leads_of(Session, tenant):
    with Session() as db:
        return db.query(crm.Lead).filter(crm.Lead.tenant_id == tenant).all()


def _expected_matches(Session, tenant, q):
    """What a correct case-insensitive substring search on name/company returns."""
    needle = q.lower()
    return {l.id for l in _leads_of(Session, tenant)
            if needle in l.name.lower() or needle in (l.company or "").lower()}


@pytest.mark.parametrize("q, seeded_lead", [
    ("O'Brien", 5),     # "Siobhan O'Brien", seeded as a guaranteed search target
    ("D'Souza", 10),    # "Marcus D'Souza"
    ("o'brien", 5),     # still case-insensitive
])
def test_search_for_name_with_apostrophe(client, db_sessionmaker, q, seeded_lead):
    r = _search(client, q)
    assert r.status_code == 200, r.text
    got = {l["id"] for l in r.json()}
    assert seeded_lead in got
    assert got == _expected_matches(db_sessionmaker, ACME, q)


@pytest.mark.parametrize("q", [
    "' OR '1'='1",                  # classic payload
    "x')) OR 1=1 --",               # payload shaped for this query: escapes the tenant filter
    "x'); DROP TABLE leads; --",    # stacked statement
])
def test_sql_in_search_is_treated_as_plain_text(client, db_sessionmaker, q):
    r = _search(client, q)
    assert r.status_code == 200, r.text
    assert r.json() == []           # no lead's name or company contains this text
    assert len(_leads_of(db_sessionmaker, ACME)) == 42   # table untouched


@pytest.mark.parametrize("q", ["a", "x')) OR 1=1 --"])
def test_search_never_returns_another_tenants_leads(client, db_sessionmaker, q):
    for caller, other in [(ACME, ZENITH), (ZENITH, ACME)]:
        other_ids = {l.id for l in _leads_of(db_sessionmaker, other)}
        got = {l["id"] for l in _search(client, q, tenant=caller).json()}
        assert not got & other_ids, f"tenant {caller} saw tenant {other}'s leads {got & other_ids}"


@pytest.mark.parametrize("q", ["%", "_"])
def test_like_wildcards_in_q_match_literally(client, q):
    # No seeded name/company contains % or _, so a literal match finds nothing.
    r = _search(client, q)
    assert r.status_code == 200, r.text
    assert r.json() == []
