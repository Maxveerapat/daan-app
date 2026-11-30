# glubDD — Record of processing activities (PDPA s.39)

Controller: glubDD · contact glubDD.admin@gmail.com · last reviewed 2026-11-30
Keep this file up to date whenever the app starts collecting something new. The public version is `/privacy`.

The PDPC small-business exemption from keeping this record does **not** apply: it excludes service providers that must keep
computer traffic data under the Computer Crime Act, and processing that is not occasional (Notification of 20 Jun 2565, clause 3).

| # | Activity | Personal data | Data subjects | Purpose | Legal basis (PDPA) | Where stored | Retention | Recipients |
|---|---|---|---|---|---|---|---|---|
| 1 | Reports | report location, type, road name, heading, time, reporter device ID (`checkpoints`) | app users who report | show road info; merge duplicates | s.24(5) legitimate interests | Neon Postgres (outside TH) | 365 days after last confirmation (`REPORT_KEEP_DAYS`) | public (without device ID); Render, Neon |
| 2 | Reporter position check | reporter GPS at time of report | reporters | verify they are within 1 km | s.24(5) | not stored (checked in request only) | none | — |
| 3 | Votes and road-side fixes | device ID, still-there/gone, time (`votes`) | users who vote | keep status current; one vote per device | s.24(5) | Neon | with the report (365 days) | Render, Neon |
| 4 | Complaints | device ID, reason, free-text note, time (`flags`) | users who flag | notice-and-takedown review (CCA s.15) | s.24(5) | Neon | 365 days after resolution (`FLAG_KEEP_DAYS`) | admin |
| 5 | Submission log | IP, user agent, device ID, action, report ID, time (`submission_log`) | users who submit anything | CCA s.26 traffic data; abuse handling | s.24(6) legal obligation | Neon | 95 days (`LOG_KEEP_DAYS`), auto-deleted | admin; authorities on lawful request |
| 6 | Usage analytics | device ID, event kind, platform, language, theme, source, rounded report area (`events`) | all visitors | improve the app | s.24(5) | Neon | 395 days (`EVENT_KEEP_DAYS`) | admin (`/stats`) |
| 7 | Place and route search | search text, start/end coordinates | users who search | find places and routes | s.24(5) | not stored; passed to providers | none | TomTom, OpenRouteService, OSRM, Photon, Nominatim |
| 8 | Browser storage | device ID, language, theme, saved places | all visitors | app settings | s.24(5) | user's browser only | until the user clears it | — |
| 9 | Hosting logs | IP, request path, time | all visitors | operate the service | s.24(5) | Render | Render's log retention | Render |

Not collected: names, phone numbers, email (except people who email us), accounts, photos (photo check off: `REPORT_PHOTO=0`), sensitive data (s.26).

Security (s.37(1)): HTTPS only; database credentials only in Render env vars; admin endpoints require `STATS_TOKEN`;
retention purge runs at startup and hourly (`purge_old` in `app.py`).

Processors (s.40): Render (hosting), Neon (database). Accept their data-processing terms in each dashboard.

Cross-border (s.28): servers outside Thailand. Confirm with counsel whether this counts as a transfer.
