"""Claiming a lead must be atomic: of several concurrent claims exactly one wins (200), the rest get 409.

The old handler read owner_id, checked it in Python, then wrote with UPDATE ... WHERE id = ?.
Two claims that both read before either wrote both passed the check, both got 200, and the
last commit silently became the owner. Reps saw this as "we both ended up working the lead".
"""
import threading

import pytest
from sqlalchemy import event

import app as crm

ACME = "1"
RAVI, POOJA, AGENT = 1, 2, 3


def _unowned_lead(Session, tenant=1):
    with Session() as db:
        return (db.query(crm.Lead)
                .filter(crm.Lead.tenant_id == tenant, crm.Lead.owner_id.is_(None))
                .order_by(crm.Lead.id).first().id)


def _owner(Session, lead_id):
    with Session() as db:
        return db.get(crm.Lead, lead_id).owner_id


def _claim(client, lead_id, user, tenant=ACME):
    return client.post(f"/leads/{lead_id}/claim", headers={"X-Tenant-Id": tenant, "X-User-Id": str(user)})


@pytest.fixture
def hold_lead_writes(db_sessionmaker):
    """arm(n): hold each of the first n writes to `leads` until all n have arrived.

    Every claim has done its read by the time it writes, so this recreates the race window:
    n requests all looked at the lead before any of them changed it. Returns the list of
    requests that reached the hold, so a test can prove the race really happened.
    """
    listeners = []

    def arm(n):
        barrier, lock, reached = threading.Barrier(n, timeout=5), threading.Lock(), []

        def before_execute(conn, cursor, statement, params, context, executemany):
            if not statement.lstrip().upper().startswith("UPDATE LEADS"):
                return
            with lock:
                if len(reached) >= n:
                    return
                reached.append(threading.get_ident())
            try:
                barrier.wait()
            except threading.BrokenBarrierError:   # fewer than n writes: let them go, test will say so
                pass

        event.listen(crm.engine, "before_cursor_execute", before_execute)
        listeners.append(before_execute)
        return reached

    yield arm
    for fn in listeners:
        event.remove(crm.engine, "before_cursor_execute", fn)


def _claim_concurrently(client, lead_id, users):
    results = [None] * len(users)

    def worker(i, user):
        try:
            results[i] = _claim(client, lead_id, user)
        except Exception as e:          # surface server errors raised inside the thread
            results[i] = e

    threads = [threading.Thread(target=worker, args=(i, u)) for i, u in enumerate(users)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    for r in results:
        assert r is not None and not isinstance(r, Exception), repr(r)
    return results


@pytest.mark.parametrize("users", [
    (RAVI, POOJA),          # the support report: two reps
    (AGENT, AGENT),         # two agent workers share one service user
    (RAVI, POOJA, AGENT),   # three-way
], ids=["two-reps", "two-agent-workers", "three-way"])
def test_concurrent_claims_exactly_one_wins(client, db_sessionmaker, hold_lead_writes, users):
    lead_id = _unowned_lead(db_sessionmaker)
    reached = hold_lead_writes(len(users))

    results = _claim_concurrently(client, lead_id, users)

    assert len(reached) == len(users), f"race not reproduced: only {len(reached)} claims reached the write"
    codes = sorted(r.status_code for r in results)
    assert codes == [200] + [409] * (len(users) - 1), [(u, r.status_code, r.text) for u, r in zip(users, results)]
    winner_user = next(u for u, r in zip(users, results) if r.status_code == 200)
    winner = next(r for r in results if r.status_code == 200).json()
    assert winner["owner_id"] == winner_user
    assert _owner(db_sessionmaker, lead_id) == winner_user, "the database owner must be the one told it won"
    for r in results:
        if r.status_code == 409:
            assert f"user {winner_user}" in r.json()["detail"], "loser should be told who owns it now"


def test_claim_unowned_lead_moves_new_to_contacted(client, db_sessionmaker):
    lead_id = _unowned_lead(db_sessionmaker)
    r = _claim(client, lead_id, RAVI)
    assert r.status_code == 200, r.text
    assert (r.json()["owner_id"], r.json()["stage"]) == (RAVI, "contacted")


def test_claim_keeps_a_stage_that_is_not_new(client, db_sessionmaker):
    lead_id = _unowned_lead(db_sessionmaker)
    with db_sessionmaker() as db:
        db.get(crm.Lead, lead_id).stage = "qualified"
        db.commit()
    r = _claim(client, lead_id, POOJA)
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "qualified"


def test_claiming_an_owned_lead_is_409_even_for_its_owner(client, db_sessionmaker):
    lead_id = _unowned_lead(db_sessionmaker)
    assert _claim(client, lead_id, RAVI).status_code == 200
    assert _claim(client, lead_id, POOJA).status_code == 409
    # Same user again is also 409: two agent workers share one user id, so the server cannot
    # tell a retry from a second worker, and only one of them may go on to work the lead.
    assert _claim(client, lead_id, RAVI).status_code == 409
    assert _owner(db_sessionmaker, lead_id) == RAVI


def test_cannot_claim_another_tenants_lead(client, db_sessionmaker):
    zenith_lead = _unowned_lead(db_sessionmaker, tenant=2)
    assert _claim(client, zenith_lead, RAVI).status_code == 404
    assert _owner(db_sessionmaker, zenith_lead) is None
