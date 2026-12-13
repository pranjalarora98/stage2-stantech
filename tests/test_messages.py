"""Duplicate WhatsApp - repeating POST /messages with the same Idempotency-Key queues one message.

The agent retries any call that times out and runs several workers in parallel, so a
repeat can arrive after the first request finished or while it is still in flight.
"""
import itertools
import threading

import pytest

import app as crm

AGENT_ACME = {"X-Tenant-Id": "1", "X-User-Id": "3"}
AGENT_ZENITH = {"X-Tenant-Id": "2", "X-User-Id": "6"}
MSG = {"lead_id": 7, "body": "Hi! Following up on your enquiry."}


def _send(client, headers, key=None, json=MSG):
    h = dict(headers)
    if key is not None:
        h["Idempotency-Key"] = key
    return client.post("/messages", json=json, headers=h)


def _queued(Session, lead_id):
    with Session() as db:
        return db.query(crm.OutboundMessage).filter_by(lead_id=lead_id).all()


def test_retry_after_success_returns_original_and_queues_once(client, db_sessionmaker):
    first = _send(client, AGENT_ACME, key="k-1")    # succeeded, but the agent never saw the response
    retry = _send(client, AGENT_ACME, key="k-1")
    assert first.status_code == retry.status_code == 200, retry.text
    assert retry.json() == first.json()
    assert len(_queued(db_sessionmaker, 7)) == 1


@pytest.fixture
def both_miss_the_key_lookup(monkeypatch):
    """Hold each request right after its 'seen this key?' lookup until the other has looked too.

    Both then find nothing and race to insert - the case only a database constraint can stop.
    (The pre-fix code has no lookup at all, so there is nothing to hold.)
    """
    lookup = getattr(crm, "find_message_by_key", None)
    first_lookups = []               # what each request's first lookup found
    if lookup is None:
        return None
    barrier, calls = threading.Barrier(2, timeout=5), itertools.count()

    def held(*args, **kwargs):
        found = lookup(*args, **kwargs)
        if next(calls) < 2:          # only the first lookup of each request
            first_lookups.append(found)
            barrier.wait()
        return found

    monkeypatch.setattr(crm, "find_message_by_key", held)
    return first_lookups


def test_concurrent_duplicates_queue_once(client, db_sessionmaker, both_miss_the_key_lookup):
    results = [None, None]

    def worker(i):
        try:
            results[i] = _send(client, AGENT_ACME, key="k-race")
        except Exception as e:      # surface server errors from the thread
            results[i] = e

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    for r in results:
        assert not isinstance(r, Exception) and r is not None, repr(r)
        assert r.status_code == 200, r.text
    if both_miss_the_key_lookup is not None:     # prove the race really happened
        assert both_miss_the_key_lookup == [None, None]
    assert results[0].json() == results[1].json(), "both callers should get the same message back"
    assert len(_queued(db_sessionmaker, 7)) == 1


def test_same_key_with_a_different_request_is_rejected(client, db_sessionmaker):
    assert _send(client, AGENT_ACME, key="k-2").status_code == 200
    r = _send(client, AGENT_ACME, key="k-2", json={**MSG, "body": "Something else entirely"})
    assert r.status_code == 409, r.text
    assert len(_queued(db_sessionmaker, 7)) == 1


def test_sends_without_a_key_are_not_deduplicated(client, db_sessionmaker):
    a, b = _send(client, AGENT_ACME), _send(client, AGENT_ACME)
    assert a.status_code == b.status_code == 200
    assert a.json()["id"] != b.json()["id"]
    assert len(_queued(db_sessionmaker, 7)) == 2


def test_idempotency_keys_are_scoped_per_tenant(client, db_sessionmaker):
    acme = _send(client, AGENT_ACME, key="shared-key")
    zenith = _send(client, AGENT_ZENITH, key="shared-key", json={"lead_id": 47, "body": MSG["body"]})
    assert acme.status_code == zenith.status_code == 200, zenith.text
    assert zenith.json()["id"] != acme.json()["id"]
    assert zenith.json()["lead_id"] == 47
