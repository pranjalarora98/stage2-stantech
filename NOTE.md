# Note

Tests are in `tests/`. Run `pip install pytest httpx`, then `python -m pytest` from this folder. All 67 pass.

## Tickets

- **#4127, follow-ups at the wrong time:** the time the rep picked was saved as if it were already UTC, so everything at Acme fired 5.5 hours late. It's now converted from the tenant's timezone, using zoneinfo so daylight-saving zones work too. If the client sends an explicit offset, that offset is used.
- **#4131, apostrophe crash:** the search text was pasted straight into the SQL. Besides crashing on O'Brien, that was SQL injection, and it could be used to read the other tenant's leads. It's a parameterised query now, and `%` and `_` in the search text are matched literally.
- **#4140, pagination repeats:** the plain listing fetched `page_size + 1` rows, so each page was one too long and its last row repeated on the next page. Listing and search now share one query, ordered by id. I also capped `page`, because a huge value was causing a 500.

## Other fixes

- **Duplicate WhatsApp:** the endpoint stored the `Idempotency-Key` header but never checked it, so a retry after a timeout sent the message again. A repeated key now returns the original message, and a unique index on (tenant, key) stops two parallel retries from both getting through. Reusing a key for a different message returns 409.
- **Two reps on one lead:** `claim_lead` checked the owner and then set it in a separate step, so two claims at the same moment could both win. It's now one conditional UPDATE: one claim gets 200 and the other gets 409.
- **Notes visible across tenants:** `GET /leads/{id}/notes` had no tenant check, so Acme could read Zenith's notes, including the confidential one. It now returns 404 for a lead in another tenant.
- **Follow-ups never marked done:** every worker got the same follow-up on every poll, starting an hour early and never stopping. I added `POST /followups/claim`, which hands each due follow-up to one worker, and `POST /followups/{id}/done`. `GET /followups/due` works as before.

## Left alone, on purpose

- **Auth:** `X-Tenant-Id` and `X-User-Id` are trusted as sent. That needs real authentication, probably at the gateway, not in this file.
- **Cursor paging:** offset paging can still repeat a row if a lead is created between two page requests. Fixing that properly changes the API for the web app and the agent.
- **Old follow-up rows:** rows saved before the #4127 fix are 5.5 hours off, and nothing in the table tells them apart from correct rows. Repairing them needs a cutoff someone has to agree on.
- **`tenant_id` on notes:** that would make the leak harder to reintroduce, but it's a schema change with a backfill.

## Before this ships

- The schema changed: new columns on `followups` and `outbound_messages`, plus a unique index. The seed script recreates the tables, but the live database needs a migration.
- The agent has to switch to claim + done. Mark old overdue follow-ups as done first, or the first claim will return weeks of backlog at once.
