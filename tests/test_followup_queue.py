"""Due follow-ups must be handed out once, to one worker, and stop once handled.

Before: nothing could mark a follow-up done, and GET /followups/due returned every not-done
follow-up to every worker on every poll, so a 09:00 follow-up was acted on from 08:00 onwards,
by every worker, every minute, forever.

Now: POST /followups/claim leases due follow-ups to one caller (atomically, like lead claims),
POST /followups/{id}/done retires them, and an expired lease (crashed worker) is handed out again.
"""
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

import app as crm

UTC = timezone.utc
AGENT = {"X-Tenant-Id": "1", "X-User-Id": "3"}
ZENITH_AGENT = {"X-Tenant-Id": "2", "X-User-Id": "6"}
DEMO_CALL_ID = 1                                            # seeded: lead 3, due 03:30 UTC (09:00 IST)
DEMO_CALL_DUE = datetime(2026, 12, 15, 3, 30, tzinfo=UTC)


def _claim(client, headers=AGENT, **params):
    r = client.post("/followups/claim", params=params, headers=headers)
    assert r.status_code == 200, r.text
    return [f["id"] for f in r.json()]


def _done(client, fid, headers=AGENT):
    return client.post(f"/followups/{fid}/done", headers=headers)


def _due_ids(client, headers=AGENT):
    return [f["id"] for f in client.get("/followups/due", params={"within_minutes": 0}, headers=headers).json()]


def test_not_claimable_before_it_is_due(client, freeze_time):
    freeze_time(DEMO_CALL_DUE - timedelta(minutes=1))
    assert DEMO_CALL_ID not in _claim(client)


def test_due_follow_up_is_handed_out_once_and_stops_after_done(client, freeze_time):
    freeze_time(DEMO_CALL_DUE)
    assert _claim(client) == [DEMO_CALL_ID]                 # worker A takes it
    freeze_time(DEMO_CALL_DUE + timedelta(minutes=1))
    assert _claim(client) == []                             # next poll / worker B: already taken

    r = _done(client, DEMO_CALL_ID)
    assert r.status_code == 200 and r.json()["done"] is True, r.text

    freeze_time(DEMO_CALL_DUE + timedelta(days=1))          # long after any lease would expire
    assert _claim(client) == []
    assert DEMO_CALL_ID not in _due_ids(client)


def test_expired_lease_is_handed_out_again(client, freeze_time):
    freeze_time(DEMO_CALL_DUE)
    assert _claim(client, lease_seconds=300) == [DEMO_CALL_ID]   # worker A crashes, never calls done
    freeze_time(DEMO_CALL_DUE + timedelta(seconds=299))
    assert _claim(client) == []                                  # lease still held
    freeze_time(DEMO_CALL_DUE + timedelta(seconds=300))
    assert _claim(client) == [DEMO_CALL_ID]                      # recovered by another worker


def test_done_is_repeatable_and_tenant_scoped(client, freeze_time):
    freeze_time(DEMO_CALL_DUE)
    assert _done(client, DEMO_CALL_ID, headers=ZENITH_AGENT).status_code == 404   # Acme's follow-up
    assert _done(client, DEMO_CALL_ID).status_code == 200
    assert _done(client, DEMO_CALL_ID).status_code == 200                         # retry is harmless
    assert _claim(client, headers=ZENITH_AGENT) == []        # Zenith never sees Acme's follow-ups


@pytest.fixture
def hold_followup_writes(db_sessionmaker):
    """arm(n): hold the first n writes to `followups` until all n arrive, so n claims race."""
    listeners = []

    def arm(n):
        barrier, lock, reached = threading.Barrier(n, timeout=5), threading.Lock(), []

        def before_execute(conn, cursor, statement, params, context, executemany):
            if not statement.lstrip().upper().startswith("UPDATE FOLLOWUPS"):
                return
            with lock:
                if len(reached) >= n:
                    return
                reached.append(threading.get_ident())
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass

        event.listen(crm.engine, "before_cursor_execute", before_execute)
        listeners.append(before_execute)
        return reached

    yield arm
    for fn in listeners:
        event.remove(crm.engine, "before_cursor_execute", fn)


def test_parallel_workers_never_get_the_same_follow_up(client, freeze_time, hold_followup_writes):
    # Eight more follow-ups on Acme leads, all due by 09:00 IST, plus the seeded Demo call.
    for i, lead in enumerate([1, 2, 4, 5, 6, 8, 9, 10]):
        r = client.post(f"/leads/{lead}/followups", headers=AGENT,
                        json={"due_local": f"2026-12-15T08:{10 + i:02d}:00", "note": f"fu {i}"})
        assert r.status_code == 200, r.text
    freeze_time(DEMO_CALL_DUE)

    workers = 4
    reached = hold_followup_writes(workers)
    results, errors = [None] * workers, []

    def worker(i):
        try:
            results[i] = _claim(client, limit=3)
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert not errors, errors
    assert len(reached) == workers, f"race not reproduced: only {len(reached)} claims reached the write"
    handed_out = [fid for r in results for fid in r]
    assert len(handed_out) == len(set(handed_out)), f"same follow-up given to two workers: {results}"
    assert len(handed_out) == 9, f"every due follow-up should go to exactly one worker: {results}"
