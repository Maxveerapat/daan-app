#!/usr/bin/env python3
"""Send an import CSV (same columns as the /stats "Add reports from sources" box) to production.

    STATS_TOKEN=... python3 scripts/post_reports.py imports/2026-12-03-bkk-text.csv

Columns: lat, lng, type, place, when (minutes ago or Bangkok HH:MM), source, direction° (last 3 optional).
Without STATS_TOKEN, paste the file into https://glubdd.com/stats?token=… → "Add reports from sources" instead."""
import json
import os
import sys
import urllib.parse
import urllib.request

APP = os.environ.get("GLUBDD_URL", "https://glubdd.com")


def rows(path):
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or line.lower().startswith("lat"):
            continue
        c = [x.strip() for x in (line.split("\t") if "\t" in line else line.split(","))]
        yield {"lat": c[0], "lng": c[1], "type": c[2], "label": c[3],
               "minutes_ago": c[4] if len(c) > 4 else 0, "source_name": c[5] if len(c) > 5 else "",
               "heading": c[6] if len(c) > 6 else ""}


def main(path):
    tok = os.environ.get("STATS_TOKEN", "").strip()
    if not tok:
        sys.exit("Set STATS_TOKEN, or paste the file into the /stats bulk box.")
    reports = list(rows(path))
    req = urllib.request.Request(APP + "/api/admin/reports?" + urllib.parse.urlencode({"token": tok}),
                                 data=json.dumps({"reports": reports}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    res = json.load(urllib.request.urlopen(req, timeout=30))["results"]
    ok = [r for r in res if r["ok"]]
    print(f"{len(ok)} added ({sum(r['merged'] for r in ok)} merged into existing)")
    for r in res:
        if not r["ok"]:
            print(f"  row {r['row']}: {r['error']}")


if __name__ == "__main__":
    main(sys.argv[1])
