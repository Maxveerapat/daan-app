#!/usr/bin/env python3
"""Geocode Thai place names for report imports. Prints up to 3 candidates per query from
OpenStreetMap Nominatim (best for named intersections: "แยกบางนา") and, with --app, from GlubDD's
own /api/search (TomTom; best for shops/landmarks; uses the app's daily TomTom quota).

    python3 scripts/geocode_th.py "แยกบางนา" "เอเชียทีค"
    python3 scripts/geocode_th.py --app "เซ็นทรัลเวิลด์"

Nominatim policy: max 1 request/second, identify the client; fine for a few dozen lookups."""
import json
import sys
import time
import urllib.parse
import urllib.request

APP = "https://glubdd.com"


def nominatim(q):
    u = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": q, "format": "jsonv2", "countrycodes": "th", "limit": 3})
    req = urllib.request.Request(u, headers={"User-Agent": "glubdd-report-import/1.0"})
    r = json.load(urllib.request.urlopen(req, timeout=25))
    time.sleep(1.1)
    return [(float(x["lat"]), float(x["lon"]), x.get("type", ""), x["display_name"]) for x in r]


def app_search(q):
    u = APP + "/api/search?" + urllib.parse.urlencode({"q": q, "lat": 13.75, "lng": 100.55})
    r = json.load(urllib.request.urlopen(u, timeout=25)).get("results", [])
    return [(x["lat"], x["lng"], "tomtom", f'{x["name"]} | {x.get("address", "")}') for x in r[:3]]


def main(args):
    use_app = "--app" in args
    for q in [a for a in args if a != "--app"]:
        print("##", q)
        for name, fn in (("osm", nominatim),) + ((("app", app_search),) if use_app else ()):
            try:
                rows = fn(q)
            except Exception as e:  # noqa: BLE001
                print(f"   [{name}] error: {e}")
                continue
            if not rows:
                print(f"   [{name}] no match")
            for lat, lng, typ, label in rows:
                print(f"   [{name}] {lat:.5f}, {lng:.5f}  {typ:12.12} {label[:95]}")


if __name__ == "__main__":
    main(sys.argv[1:])
