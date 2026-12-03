---
name: import-traffic-incidents
description: Import live road incidents (accidents, road closures, roadworks, flooding) into GlubDD from TomTom Traffic via the server's admin endpoint. Use when the user asks to pull, scrape or sync incidents from Google Maps, Waze, TomTom or "traffic data" into the app.
---

# Import traffic incidents

## Why TomTom, not Google Maps

Google Maps' user incident reports (crashes, police, closures) have no public API, and Google's
Maps Platform terms forbid scraping or storing Maps content. Waze's feed is only for government
partners. So GlubDD imports from **TomTom Traffic Incident Details**, which the app already pays
nothing for: same `TOMTOM_KEY`, same daily quota (one call per import).

If the user asks for Google Maps scraping, explain this and use this skill instead.

## What it does

`POST /api/admin/import/tomtom-incidents` (admin token required) — server-side, using the key on Render:
- Fetches incidents happening **now** in a bounding box (default Greater Bangkok).
- Keeps: accident (TomTom icon 1) → `accident`, road closed (8) → `blocked`, roadworks (9) →
  `roadwork`, flooding (11) → `flood`. Jams/weather are skipped.
- Saves each as a team report, source `TomTom Traffic`, labelled `road · description` (Thai).
- Each TomTom incident is imported at most once per Bangkok day (table `imports`), so re-running is safe.
  A nearby existing report of the same category is merged instead (counts as a confirmation).
- `?dry=1` previews without saving. `?bbox=minLng,minLat,maxLng,maxLat` for other areas (max 10,000 km²).

## Run it

The owner runs it (Claude never sees the token):

```bash
# preview
curl -s -X POST "https://glubdd.com/api/admin/import/tomtom-incidents?dry=1&token=$STATS_TOKEN" | python3 -m json.tool
# import
curl -s -X POST "https://glubdd.com/api/admin/import/tomtom-incidents?token=$STATS_TOKEN" | python3 -m json.tool
# another area, e.g. Chiang Mai
curl -s -X POST "https://glubdd.com/api/admin/import/tomtom-incidents?bbox=98.85,18.70,99.10,18.90&token=$STATS_TOKEN"
```

Response: `found`, `added`, `merged`, `already`, `skipped`, and `items` (type, lat, lng, label).
`429 {"error":"quota"}` = TomTom daily quota used up (resets 07:00 Bangkok).

## When changing it

- Code: `admin_import_tomtom_incidents` and `_tomtom_incidents` in `app.py`; type map `TOMTOM_INCIDENT_TYPES`.
- Running it on a schedule (e.g. every 30 min) costs ~48 calls/day of the 2,400 limit. Ask before adding a scheduler.
- TomTom's terms limit storing their content. Reports expire from the map after 12 h; check TomTom's
  current terms before keeping imported data longer or going beyond the free tier.
