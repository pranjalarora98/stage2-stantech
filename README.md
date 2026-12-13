# Stantech - Backend Working Task

Thanks for taking the time to do this. Budget **60-90 minutes**. We are not
looking for a polished production system - we are looking at what you notice,
what you decide to do about it, and how you work with your tools.

## The service

`app.py` is a small **multi-tenant CRM "agent tools" API** (FastAPI +
SQLAlchemy + SQLite). It is called by two kinds of clients:

- **human sales reps** through our web app, and
- **our AI sales agent**, which runs autonomously: it claims new leads, writes
  notes, schedules follow-ups and sends WhatsApp messages through this API.

Several customer companies ("tenants") share one database. Every request
carries `X-Tenant-Id`, and writes also carry `X-User-Id` (the rep, or the
tenant's agent service user).

Run it:

```bash
pip install -r requirements.txt
python app.py
```

Open http://localhost:8000/docs. Running `app.py` reseeds the database with two
tenants (Acme Motors = tenant 1, users 1-3; Zenith Pharma = tenant 2, users
4-6), 60 leads, notes, and a few follow-ups.

Things worth knowing about how the agent uses this API:

- It **retries any call that times out**, sending the same request again.
- It polls `GET /followups/due` every minute and acts on what comes back.
- Several agent workers run in parallel, so two of them can hit the same lead at
  the same moment.

## Part 1 - three tickets from support

These are open bugs. Please fix them.

**#4127 - Follow-ups fire at the wrong time.**
A rep at Acme scheduled a follow-up for 9:00 AM. The agent called the customer
at 2:30 PM. Every follow-up is off by the same amount.

**#4131 - Searching for a lead with an apostrophe crashes.**
`GET /leads?q=O'Brien` returns a 500. Names like O'Brien and D'Souza exist in
the seed data.

**#4140 - Lead list pagination repeats a record.**
Paging through `GET /leads` with `page_size=10`, the last lead on page 1 shows
up again as the first lead on page 2, and the pages are the wrong length.

## Part 2 - treat the rest as production code you own

This service is live and we are on call for it. Review `app.py` the way you
would review a teammate's pull request before it ships, and fix what you think
genuinely needs fixing. You do not have to fix everything - use your judgement
about what matters most, and tell us what you deliberately left alone.

Two more things support has mentioned, with no ticket yet because nobody has
been able to pin them down:

- A customer complained that a lead **received the same WhatsApp message twice**.
- Reps at one tenant say they **sometimes end up both working the same lead**.

The product rules in the code comments (for example who is allowed to add a
note to a lead) are intentional - please keep them.

## Using AI tools

**Please use AI tools** (Claude, ChatGPT, Cursor, Copilot, whatever you normally
use). This is how we work and we want to see how you work with them.

## What to send back

1. **Your code** - the modified `app.py` plus anything you added (tests welcome).
2. **Your complete, unedited AI transcript(s).** Export the whole session, not a
   summary or screenshots. If you used more than one tool, send all of them. If
   your tool cannot export, copy and paste the full conversation into a text
   file.
3. **A short note** (a few lines) covering: what you fixed for each ticket,
   what else you found and changed, and what you chose not to touch and why.

Send these as a zip, or a link to a **private** repository.

A note on the transcript: we read it as carefully as the code. We are not
checking whether you used AI - we expect you to. We are interested in how you
direct it, what you question, and what you verify before you accept it.

Polish matters less than judgement.
