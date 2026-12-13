"""#4140 - paging through GET /leads must visit every lead exactly once.

Before the fix the unfiltered listing fetched page_size + 1 rows per page, so
each page was one too long and its last row reappeared at the top of the next.
"""
import pytest

import app as crm


def _expected_ids(Session, tenant, q):
    with Session() as db:
        leads = db.query(crm.Lead).filter(crm.Lead.tenant_id == tenant).all()
    if q:
        leads = [l for l in leads if q.lower() in l.name.lower() or q.lower() in (l.company or "").lower()]
    return {l.id for l in leads}


def _get_page(client, tenant, page, page_size, q):
    params = {"page": page, "page_size": page_size}
    if q:
        params["q"] = q
    r = client.get("/leads", params=params, headers={"X-Tenant-Id": str(tenant)})
    assert r.status_code == 200, r.text
    return [l["id"] for l in r.json()]


@pytest.mark.parametrize("q", [None, "a"], ids=["list", "search"])
@pytest.mark.parametrize("page_size", [1, 7, 10, 21, 42, 100])
@pytest.mark.parametrize("tenant", [1, 2])     # 42 and 18 leads
def test_paging_visits_every_lead_exactly_once(client, db_sessionmaker, tenant, page_size, q):
    expected = _expected_ids(db_sessionmaker, tenant, q)
    assert expected, "fixture should give this case something to page through"

    pages = []
    for page in range(1, len(expected) + 3):    # hard stop: a broken pager can't loop forever
        ids = _get_page(client, tenant, page, page_size, q)
        if not ids:
            break
        pages.append(ids)
    else:
        pytest.fail("never reached an empty page")

    seen = [i for p in pages for i in p]
    dups = sorted({i for i in seen if seen.count(i) > 1})
    assert not dups, f"duplicated across pages: {dups}; page sizes {[len(p) for p in pages]}"
    assert not expected - set(seen), f"missing: {sorted(expected - set(seen))}"
    assert not set(seen) - expected, f"unexpected: {sorted(set(seen) - expected)}"
    assert [len(p) for p in pages[:-1]] == [page_size] * (len(pages) - 1), \
        f"page sizes {[len(p) for p in pages]} with page_size={page_size}"
    assert 1 <= len(pages[-1]) <= page_size
    assert seen == sorted(seen, reverse=True), "not newest-first across page boundaries"


@pytest.mark.parametrize("params", [
    {"page": 0}, {"page": -1}, {"page_size": 0}, {"page_size": -5}, {"page_size": 101},
    {"page": 10**18},   # used to reach SQLite and overflow its 64-bit OFFSET -> 500
])
def test_out_of_range_paging_params_are_rejected(client, params):
    r = client.get("/leads", params=params, headers={"X-Tenant-Id": "1"})
    assert r.status_code == 422, r.text
