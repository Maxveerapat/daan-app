import hmac
import json
import math
import re
import os
import urllib.error
import urllib.parse
import urllib.request
import threading
import time
from pathlib import Path

from flask import Flask, g, jsonify, redirect, render_template, request

import db as dbmod

APP_DIR = Path(__file__).parent
# Google Maps basemap (official Maps JavaScript API). Browser key — restrict it by HTTP referrer in
# Google Cloud. Without it the app uses OpenFreeMap styled to look like Google Maps.
GOOGLE_MAPS_KEY = os.environ.get("GOOGLE_MAPS_KEY", "").strip()
# Feature toggle: require a live photo (on-device check) when reporting. Off unless REPORT_PHOTO=1.
PHOTO_REQUIRED = os.environ.get("REPORT_PHOTO", "0") == "1"
# Demo reports are only seeded into an empty local (SQLite) DB unless SEED_DEMO=1 is set.
SEED_DEMO = os.environ.get("SEED_DEMO", "" if dbmod.IS_PG else "1") == "1"

ACTIVE_SECONDS = 3 * 3600          # fresh window: last confirmed within 3h
HIDE_AFTER_SECONDS = 12 * 3600     # drop from API entirely after 12h
DEDUP_RADIUS_M = 500               # same category + same direction within this radius -> one report
DEDUP_NODIR_M = 150                # if either report has no direction, only merge this close
DEDUP_MAX_ANGLE = 60               # directions within this many degrees count as "same side"
DISMISS_THRESHOLD = 2              # this many "gone" votes clears a checkpoint

# ---------- report types ----------
# Types are stored as stable codes; display names (TH/EN) live in index.html. Older databases
# stored the Thai display name itself — those rows are migrated to codes on startup.
TYPE_CODES = {"general", "license_helmet", "alcohol", "black_smoke", "motorbike", "speed",
              "tax_insurance", "truck", "accident", "roadwork", "flood", "blocked"}
INCIDENT_TYPES = {"accident", "roadwork", "flood", "blocked"}
RETIRED_TYPES = {"license_helmet", "speed", "tax_insurance"}   # still displayed, no longer reportable   # everything else is a checkpoint


def angle_diff(a, b):
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


def same_spot(lat, lng, heading, row):
    """Same physical checkpoint? Same side of the road when both directions are known."""
    d = haversine_m(lat, lng, row["lat"], row["lng"])
    rh = row["heading"]
    if heading is not None and rh is not None:
        return d <= DEDUP_RADIUS_M and angle_diff(heading, rh) <= DEDUP_MAX_ANGLE, d
    return d <= DEDUP_NODIR_M, d


def type_category(t):
    return "incident" if t in INCIDENT_TYPES else "checkpoint"


LEGACY_TYPES = {
    "ตั้งแล้ว ระวังด้วย": "general", "ใบขับขี่+หมวกกันน็อค": "license_helmet", "เช็คลมปาก": "alcohol",
    "ควันดำ": "black_smoke", "เน้น 2 ล้อ": "motorbike", "ส่องความเร็ว": "speed", "ภาษี พ.ร.บ.": "tax_insurance",
    "รถบรรทุก": "truck", "อุบัติเหตุ": "accident", "ทำถนน/ก่อสร้าง": "roadwork", "น้ำท่วม": "flood",
    "ถนนถูกปิด/สิ่งกีดขวาง": "blocked",
}

# ---------- report anti-spam ----------
REPORT_MAX_DIST_M = 1000           # reporter's live GPS must be within this of the pin
REPORT_RATE = (5, 600)             # max 5 reports per 10 minutes per client
# The live photo is checked ON THE PHONE by a free open model (MobileCLIP, see index.html) and
# never leaves the device. The server only enforces GPS proximity and rate limits.
_recent_reports = {}               # client id -> [timestamps]

# TomTom key (https://developer.tomtom.com → Dashboard → Keys). Free tier ~2,500 requests/day.
# Used for live-traffic routing + place search. Set it in Render → Environment as TOMTOM_KEY.
TOMTOM_KEY = os.environ.get("TOMTOM_KEY", "").strip()
TOMTOM_ROUTE_URL = "https://api.tomtom.com/routing/1/calculateRoute/{o_lat},{o_lng}:{d_lat},{d_lng}/json"
TOMTOM_SEARCH_URL = "https://api.tomtom.com/search/2/search/{q}.json"
# TomTom's free tier allows 2,500 non-tile requests a day (routing + search share it). We stop at
# TOMTOM_DAILY_LIMIT (a margin below 2,500) and keep SEARCH_RESERVE of it for route requests.
TOMTOM_DAILY_LIMIT = int(os.environ.get("TOMTOM_DAILY_LIMIT", "2400"))
SEARCH_RESERVE = int(os.environ.get("TOMTOM_SEARCH_RESERVE", "400"))


app = Flask(__name__, instance_path=str(APP_DIR / "instance"))

# After moving hosts, set REDIRECT_TO on the OLD service (e.g. https://glubdd.onrender.com) so every
# old link, home-screen shortcut and shared report keeps working.
REDIRECT_TO = os.environ.get("REDIRECT_TO", "").strip().rstrip("/")


# One main address: once CANONICAL_HOST is set (e.g. glubdd.com), visits to the onrender.com address or
# www.<domain> are forwarded there. /api/health is left alone so Render's health check keeps working.
CANONICAL_HOST = os.environ.get("CANONICAL_HOST", "").strip().lower()


@app.before_request
def _moved():
    if REDIRECT_TO:
        return redirect(REDIRECT_TO + request.full_path.rstrip("?"), code=301)
    host = (request.host or "").split(":")[0].lower()
    if CANONICAL_HOST and host != CANONICAL_HOST and request.path != "/api/health" and (
            host.endswith(".onrender.com") or host == "www." + CANONICAL_HOST):
        return redirect("https://" + CANONICAL_HOST + request.full_path.rstrip("?"), code=301)
app.config["TEMPLATES_AUTO_RELOAD"] = True


def get_db():
    if "db" not in g:
        g.db = dbmod.DB()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def haversine_m(lat1, lng1, lat2, lng2):
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def init_db():
    db = dbmod.migrate()
    purge_old(db, force=True)
    db.execute("DELETE FROM checkpoints WHERE source = 'official'")  # legacy rows from older DBs
    for old, code in LEGACY_TYPES.items():
        db.execute("UPDATE checkpoints SET type = ? WHERE type = ?", (code, old))
    # Demo reports are tagged source='demo' and replaced with fresh ones on every startup, so they
    # never expire while SEED_DEMO is on and never mix with real reports. Turn SEED_DEMO off to remove them.
    db.execute("DELETE FROM checkpoints WHERE source = 'demo'")
    if SEED_DEMO:
        now = int(time.time())
        # All checkpoints are crowdsourced in-app (source = 'user'). There is no public
        # feed of Thai police checkpoints, so the old 'official' source was removed.
        seed = [
            # lat, lng, label, type, rep_min, conf_min, confirms, reports, source, source_name
            # coordinates snapped to the road network (OSRM /nearest) so pins sit on roads, not buildings
            (13.78062, 100.50344, "ถ.ราชวิถี ใกล้สะพานกรุงธน", "motorbike", 55, 15, 4, 2, "demo", None),
            (13.66041, 100.43404, "ถ.พระราม 2 หน้าโลตัส", "general", 95, 40, 2, 3, "demo", None),
            (13.72203, 100.52311, "ถ.สาทร ใกล้ รพ.เซนต์หลุยส์", "general", 30, 8, 5, 2, "demo", None),
            (13.76474, 100.53874, "วงเวียนอนุสาวรีย์ชัยฯ", "alcohol", 70, 25, 3, 1, "demo", None),
            (13.73052, 100.56972, "ถ.สุขุมวิท ซ.33", "motorbike", 170, 165, 1, 1, "demo", None),
            (13.7097, 100.4601, "ถ.จรัญสนิทวงศ์ ซ.35", "motorbike", 480, 470, 1, 1, "demo", None),
            (13.8037, 100.55419, "ถ.กำแพงเพชร ใกล้ ม.เกษตร", "black_smoke", 60, 35, 6, 4, "demo", None),
            (13.74671, 100.53406, "แยกราชเทวี", "general", 50, 20, 8, 5, "demo", None),
            # more checkpoints across Bangkok (Ratchaphruek to Bang Na), snapped to roads via OSRM /nearest
            (13.78348, 100.44182, "ถ.ราชพฤกษ์ ใกล้แยกตลิ่งชัน", "alcohol", 25, 8, 4, 2, "demo", None),
            (13.73899, 100.44603, "ถ.ราชพฤกษ์ ใกล้ถ.กัลปพฤกษ์", "motorbike", 60, 30, 3, 2, "demo", None),
            (13.70609, 100.45006, "ถ.ราชพฤกษ์ ใกล้แยกท่าพระ", "general", 140, 120, 2, 1, "demo", None),
            (13.81795, 100.43797, "ถ.ราชพฤกษ์ ใกล้ถ.รัตนาธิเบศร์", "general", 15, 5, 6, 3, "demo", None),
            (13.72312, 100.43614, "ถ.กัลปพฤกษ์", "motorbike", 200, 170, 1, 1, "demo", None),
            (13.7765, 100.479, "ถ.บรมราชชนนี ปิ่นเกล้า", "alcohol", 45, 20, 5, 2, "demo", None),
            (13.6681, 100.60474, "ถ.บางนา-ตราด กม.1", "general", 90, 70, 2, 1, "demo", None),
            (13.66504, 100.63787, "ถ.บางนา-ตราด หน้าเซ็นทรัลบางนา", "alcohol", 30, 12, 3, 2, "demo", None),
            (13.66297, 100.67596, "ถ.บางนา-ตราด กม.8", "general", 25, 8, 4, 2, "demo", None),
            (13.67007, 100.61981, "แยกบางนา ถ.สรรพาวุธ", "motorbike", 60, 30, 3, 2, "demo", None),
            (13.69314, 100.60393, "ถ.สุขุมวิท 101/1", "motorbike", 140, 120, 2, 1, "demo", None),
            (13.80268, 100.55359, "ถ.พหลโยธิน ห้าแยกลาดพร้าว", "alcohol", 15, 5, 6, 3, "demo", None),
            (13.81598, 100.59598, "ถ.ลาดพร้าว 101", "motorbike", 200, 170, 1, 1, "demo", None),
            (13.78917, 100.63992, "ถ.รามอินทรา กม.2", "general", 45, 20, 5, 2, "demo", None),
            (13.75699, 100.64593, "ถ.รามคำแหง หน้าม.ราม", "motorbike", 90, 70, 2, 1, "demo", None),
            (13.74499, 100.59602, "ถ.พัฒนาการ ซ.20", "alcohol", 30, 12, 3, 2, "demo", None),
            (13.69602, 100.54271, "ถ.พระราม 3 ใกล้สาธุประดิษฐ์", "general", 25, 8, 4, 2, "demo", None),
            (13.71783, 100.50289, "ถ.เจริญนคร", "motorbike", 60, 30, 3, 2, "demo", None),
            (13.68684, 100.4904, "ถ.สุขสวัสดิ์ ดาวคะนอง", "black_smoke", 140, 120, 2, 1, "demo", None),
            (13.72917, 100.47407, "ถ.เพชรเกษม ภาษีเจริญ", "alcohol", 15, 5, 6, 3, "demo", None),
            (13.71397, 100.4084, "ถ.เพชรเกษม หลักสอง", "truck", 200, 170, 1, 1, "demo", None),
            (13.83315, 100.51498, "ถ.งามวงศ์วาน แคราย", "general", 45, 20, 5, 2, "demo", None),
            (13.847, 100.5725, "ถ.วิภาวดีรังสิต หลักสี่", "black_smoke", 90, 70, 2, 1, "demo", None),
            (13.7608, 100.57731, "ถ.เพชรบุรีตัดใหม่ อโศก", "alcohol", 30, 12, 3, 2, "demo", None),
            # road incidents (same table; category comes from the type)
            (13.72258, 100.56003, "ถ.พระราม 4 ใกล้คลองเตย", "roadwork", 240, 40, 3, 2, "demo", None),
            (13.77610, 100.55870, "ถ.วิภาวดีรังสิต ขาเข้า ใกล้ดินแดง", "accident", 25, 10, 4, 3, "demo", None),
            (13.71862, 100.59672, "ถ.สุขุมวิท ซ.71", "flood", 70, 30, 2, 2, "demo", None),
        ]
        for lat, lng, label, typ, rep_m, conf_m, confirms, reports, source, sname in seed:
            db.execute(
                "INSERT INTO checkpoints (lat,lng,label,type,reported_at,last_confirmed_at,confirms,dismisses,reports,source,source_name) VALUES (?,?,?,?,?,?,?,0,?,?,?)",
                (lat, lng, label, typ, now - rep_m * 60, now - conf_m * 60, confirms, reports, source, sname),
            )
    db.commit()
    db.close()


def row_to_dict(row, now):
    age = now - row["last_confirmed_at"]
    if row["cleared_at"] is not None:
        status = "cleared"
    elif age <= ACTIVE_SECONDS:
        status = "active"
    else:
        status = "stale"
    return {
        "id": row["id"],
        "lat": row["lat"],
        "lng": row["lng"],
        "label": row["label"],
        "type": row["type"],
        "reported_at": row["reported_at"],
        "last_confirmed_at": row["last_confirmed_at"],
        "age_minutes": age // 60,
        "confirms": row["confirms"],
        "dismisses": row["dismisses"],
        "reports": row["reports"],
        "status": status,
        "source": row["source"],
        "source_name": row["source_name"],
        "heading": row["heading"] if "heading" in row.keys() else None,
    }


@app.route("/")
def index():
    return render_template("index.html", photo_on=PHOTO_REQUIRED, gmaps_key=GOOGLE_MAPS_KEY)


# ---------- analytics (first-party, anonymous) ----------
STATS_TOKEN = os.environ.get("STATS_TOKEN", "").strip()
TZ_OFFSET = 7 * 3600   # report days in Bangkok time


EVENT_KINDS = {"tour_shown", "tour_done", "tour_skip", "place_save", "report_open", "route_search", "nav_google", "nav_apple", "detail_open", "share",
               "install_shown", "install_click", "installed", "filter", "lang", "theme", "area", "cam_layer", "cam_open",
               # drop-off tracking
               "tour_step", "loc", "legal_ack", "tab", "report_step", "report_cancel", "report_submit", "report_fail",
               "route_dest", "route_fail", "leave"}


def log_event(db, kind, standalone=False, meta=None):
    try:
        db.execute("INSERT INTO events (kind, device_id, standalone, created_at, meta) VALUES (?,?,?,?,?)",
                   (kind, _device_id() or _client_id(), bool(standalone), int(time.time()),
                    json.dumps(meta, ensure_ascii=False)[:500] if meta else None))
    except Exception as e:  # noqa: BLE001 — analytics must never break the app
        app.logger.warning("event log failed: %s", e)


@app.route("/api/visit", methods=["POST"])
def visit():
    db = get_db()
    d = request.get_json(silent=True) or {}
    meta = {k: str(d.get(k))[:60] for k in ("platform", "lang", "src", "theme") if d.get(k) is not None}
    meta["new"] = bool(d.get("new"))
    log_event(db, "visit", d.get("standalone", False), meta)
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/event", methods=["POST"])
def event():
    """Feature-usage events from the client (whitelisted kinds, small meta)."""
    d = request.get_json(silent=True) or {}
    kind = str(d.get("kind", ""))
    if kind not in EVENT_KINDS:
        return jsonify({"ok": False}), 400
    meta = d.get("meta") if isinstance(d.get("meta"), dict) else None
    if meta:
        meta = {str(k)[:20]: (v if isinstance(v, (int, float, bool)) else str(v)[:60]) for k, v in list(meta.items())[:8]}
    if kind == "area":  # rough visitor area: keep only lat/lng, re-rounded to 0.1° (~11 km)
        try:
            lat, lng = round(float(meta["lat"]), 1), round(float(meta["lng"]), 1)
        except (TypeError, KeyError, ValueError):
            return jsonify({"ok": False}), 400
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return jsonify({"ok": False}), 400
        meta = {"lat": lat, "lng": lng}
    db = get_db()
    log_event(db, kind, d.get("standalone", False), meta)
    db.commit()
    return jsonify({"ok": True})


def _stats(days, gran="day"):
    """Data for the interactive dashboard: current period + previous period (for deltas and the
    comparison line), per-bucket metrics *and* per-bucket breakdowns so the UI can cross-filter
    by clicking a period."""
    import datetime as dt
    from collections import Counter, defaultdict
    now = int(time.time())
    since, prev_since = now - days * 86400, now - 2 * days * 86400
    db = get_db()
    rows = db.execute(
        "SELECT kind, device_id, standalone, created_at, meta FROM events WHERE created_at >= ?", (prev_since,)
    ).fetchall()
    first_seen = {r["device_id"]: r["fs"] for r in db.execute(
        "SELECT device_id, MIN(created_at) AS fs FROM events WHERE kind = 'visit' GROUP BY device_id").fetchall()}
    local = lambda ts: dt.datetime.utcfromtimestamp(ts + TZ_OFFSET)

    def bucket(ts):
        d = local(ts)
        if gran == "month":
            return d.strftime("%Y-%m")
        if gran == "week":
            return (d - dt.timedelta(days=d.weekday())).strftime("%Y-%m-%d")
        return d.strftime("%Y-%m-%d")

    def keys(a, b):
        out, t = [], a
        while t <= b:
            k = bucket(t)
            if not out or out[-1] != k:
                out.append(k)
            t += 86400
        if bucket(b) != out[-1]:
            out.append(bucket(b))
        return out

    def empty():
        return {"visitors": set(), "new": set(), "visits": 0, "sa": 0, "cp": 0, "inc": 0, "merged": 0,
                "reporters": set(), "routes": 0, "route_users": set(), "nav": 0, "nav_users": set(),
                "report_open": set(), "inst_shown": set(), "inst_click": set(), "installed": set(),
                "src": Counter(), "plat": {}, "types": Counter()}

    cur_keys, prev_keys = keys(since, now), keys(prev_since, since - 1)
    cur = {k: empty() for k in cur_keys}
    prev = {k: empty() for k in prev_keys}
    tot, ptot = empty(), empty()
    feat, feat_users = Counter(), defaultdict(set)
    hours, points, daily_users = Counter(), [], defaultdict(set)
    areas = defaultdict(set)

    for r in rows:
        kind, dev, ts = r["kind"], r["device_id"], r["created_at"]
        try:
            m = json.loads(r["meta"]) if r["meta"] else {}
        except ValueError:
            m = {}
        is_cur = ts >= since
        k = bucket(ts)
        bk = (cur if is_cur else prev).get(k)
        start = since if is_cur else prev_since
        for b, scope in ((bk, "bucket"), (tot if is_cur else ptot, "total")):
            if b is None:
                continue
            if kind == "visit":
                b["visits"] += 1; b["visitors"].add(dev)
                if r["standalone"]:
                    b["sa"] += 1
                fs = first_seen.get(dev, ts)
                if (scope == "bucket" and bucket(fs) == k) or (scope == "total" and fs >= start):
                    b["new"].add(dev)
                b["src"][m.get("src") or "direct"] += 1
                b["plat"].setdefault(dev, m.get("platform", "unknown"))
            elif kind == "report":
                b["inc" if m.get("cat") == "incident" else "cp"] += 1
                b["reporters"].add(dev); b["types"][m.get("type", "general")] += 1
                if m.get("merged"):
                    b["merged"] += 1
            elif kind == "route_search":
                b["routes"] += 1; b["route_users"].add(dev)
            elif kind in ("nav_google", "nav_apple"):
                b["nav"] += 1; b["nav_users"].add(dev)
            elif kind == "report_open":
                b["report_open"].add(dev)
            elif kind == "install_shown":
                b["inst_shown"].add(dev)
            elif kind == "install_click":
                b["inst_click"].add(dev)
            elif kind == "installed":
                b["installed"].add(dev)
        if is_cur:
            feat[kind] += 1; feat_users[kind].add(dev)
            if kind == "visit":
                daily_users[local(ts).strftime("%Y-%m-%d")].add(dev)
            if kind == "area" and "lat" in m:
                areas[(m["lat"], m["lng"])].add(dev)
            if kind == "report":
                lt = local(ts); hours[(lt.weekday(), lt.hour)] += 1
                if "lat" in m and len(points) < 3000:
                    points.append([m["lat"], m["lng"], m.get("cat", "checkpoint")])

    pct = lambda a, b: round(100 * a / b, 1) if b else 0

    def ser(b, period=None):
        v = len(b["visitors"]); n = len(b["new"] & b["visitors"]); rep = b["cp"] + b["inc"]
        plat = Counter(b["plat"].values())
        return {
            "period": period, "visitors": v, "new": n, "returning": v - n, "returning_pct": pct(v - n, v),
            "visits": b["visits"], "reports": rep, "reports_cp": b["cp"], "reports_inc": b["inc"],
            "reporters": len(b["reporters"]), "contrib": pct(len(b["reporters"]), v), "merge_rate": pct(b["merged"], rep),
            "routes": b["routes"], "route_users": len(b["route_users"]), "nav": b["nav"],
            "shortcut_pct": pct(b["sa"], b["visits"]),
            "sources": b["src"].most_common(10), "platforms": plat.most_common(), "types": b["types"].most_common(),
            "funnel": {"report": [v, len(b["report_open"]), len(b["reporters"])],
                       "route": [v, len(b["route_users"]), len(b["nav_users"])],
                       "install": [len(b["inst_shown"]), len(b["inst_click"]), len(b["installed"])]},
        }

    timeline = [ser(cur[k], k) for k in cur_keys]
    prev_tl = [ser(prev[k], k) for k in prev_keys][-len(cur_keys):]
    prev_tl = [None] * (len(cur_keys) - len(prev_tl)) + prev_tl

    all_days = [(local(since) + dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days + 1)]
    dau = sum(len(daily_users.get(x, ())) for x in all_days) / max(1, len(all_days))
    mau = len({r["device_id"] for r in rows if r["kind"] == "visit" and r["created_at"] >= now - 30 * 86400})

    # weekly retention cohorts by first visit
    def wk(ts):
        x = local(ts); return (x - dt.timedelta(days=x.weekday())).date()
    visit_weeks = defaultdict(set)
    for r in db.execute("SELECT device_id, created_at FROM events WHERE kind = 'visit' AND created_at >= ?",
                        (now - 9 * 7 * 86400,)).fetchall():
        visit_weeks[r["device_id"]].add(wk(r["created_at"]))
    cohorts = defaultdict(set)
    for dev, fs in first_seen.items():
        if fs >= now - 8 * 7 * 86400:
            cohorts[wk(fs)].add(dev)
    retention = []
    for c in sorted(cohorts, reverse=True):
        devs = cohorts[c]
        weeks = []
        for n in range(6):
            w = c + dt.timedelta(weeks=n)
            if w > wk(now):
                break
            weeks.append(round(100 * sum(1 for x in devs if w in visit_weeks[x]) / len(devs)))
        retention.append({"cohort": c.isoformat(), "size": len(devs), "weeks": weeks})

    dropoff = _dropoff(rows, since, first_seen, local)

    FEATS = ("route_search", "nav_google", "nav_apple", "detail_open", "vote", "share", "report_open", "report",
             "filter", "lang", "theme")
    return {
        "days": days, "gran": gran, "generated": local(now).strftime("%Y-%m-%d %H:%M"),
        "total": ser(tot), "prev": ser(ptot),
        "engagement": {"dau": round(dau, 1), "mau": mau, "stickiness": pct(dau, mau)},
        "timeline": timeline, "prev_timeline": prev_tl,
        "features": sorted([[f, feat[f], len(feat_users[f])] for f in FEATS if feat[f]], key=lambda x: -x[1]),
        "hours": [[w, h, n] for (w, h), n in hours.items()], "points": points, "retention": retention,
        "areas": sorted([[a, b, len(d)] for (a, b), d in areas.items()], key=lambda x: -x[2])[:2000],
        "dropoff": dropoff,
    }


def _dropoff(rows, since, first_seen, local):
    """Where people drop off, for the current period (unique devices unless noted)."""
    from collections import Counter, defaultdict
    ev = defaultdict(list)                                   # device -> [(ts, kind, meta)]
    for r in rows:
        if r["created_at"] < since:
            continue
        try:
            m = json.loads(r["meta"]) if r["meta"] else {}
        except ValueError:
            m = {}
        ev[r["device_id"]].append((r["created_at"], r["kind"], m))
    has = lambda d, *kinds: any(k in kinds for _, k, _m in ev[d])
    ACTIONS = ("detail_open", "route_dest", "route_search", "report_open", "filter", "cam_open", "cam_layer",
               "share", "nav_google", "nav_apple", "vote", "place_save")

    # 1. First visit journey: devices whose first ever visit is in this period
    new = [d for d in ev if first_seen.get(d, 0) >= since]
    day = lambda ts: local(ts).date()
    came_back = lambda d: len({day(ts) for ts, k, _m in ev[d] if k == "visit"}) > 1
    loc_ok = lambda d: any(k == "loc" and m.get("result") == "granted" for _, k, m in ev[d])
    journey = [["New visitors", len(new)],
               ["Finished or skipped the tour", sum(1 for d in new if has(d, "tour_done", "tour_skip"))],
               ["Allowed location", sum(1 for d in new if loc_ok(d))],
               ["Did something (opened a report, searched a route, reported…)", sum(1 for d in new if has(d, *ACTIONS))],
               ["Came back another day", sum(1 for d in new if came_back(d))]]

    # 2. Tour: furthest step reached, and where people skipped
    tour_reach, tour_skip, tour_done = Counter(), Counter(), 0
    for d, es in ev.items():
        if not any(k == "tour_shown" for _, k, _m in es):
            continue
        furthest = max([1] + [int(m.get("at", 1)) for _, k, m in es if k in ("tour_step", "tour_skip", "tour_done")])
        for i in range(1, furthest + 1):
            tour_reach[i] += 1
        for _, k, m in es:
            if k == "tour_skip":
                tour_skip[int(m.get("at", 1))] += 1
            elif k == "tour_done":
                tour_done += 1
    # 3. Location answer (latest per device)
    loc = Counter()
    for d, es in ev.items():
        last = [m.get("result") for _, k, m in es if k == "loc"]
        if last:
            loc[last[-1]] += 1
    # 4. Report flow
    opened = [d for d in ev if has(d, "report_open")]
    reached = lambda d, st: any(k == "report_step" and m.get("step") == st for _, k, m in ev[d])
    report = [["Opened the report sheet", len(opened)],
              ["Picked a type → place step", sum(1 for d in opened if reached(d, "where"))],
              ["Pressed submit", sum(1 for d in opened if has(d, "report_submit"))],
              ["Report saved", sum(1 for d in opened if has(d, "report"))]]
    if any(reached(d, "photo") for d in opened):
        report.insert(2, ["Reached the photo step", sum(1 for d in opened if reached(d, "photo"))])
    cancel_at = Counter(m.get("step", "?") for es in ev.values() for _, k, m in es if k == "report_cancel")
    fail_why = Counter(m.get("reason", "?") for es in ev.values() for _, k, m in es if k == "report_fail")
    # 5. Route flow
    tab_route = [d for d in ev if any(k == "tab" and m.get("tab") == "route" for _, k, m in ev[d])]
    route = [["Opened the route tab", len(tab_route)],
             ["Set a destination", sum(1 for d in tab_route if has(d, "route_dest"))],
             ["Saw routes", sum(1 for d in tab_route if has(d, "route_search"))],
             ["Opened Google/Apple Maps", sum(1 for d in tab_route if has(d, "nav_google", "nav_apple"))]]
    route_fail = Counter(m.get("reason", "?") for es in ev.values() for _, k, m in es if k == "route_fail")
    # 6. Exit points (sessions): last screen before leaving, time spent, bounces
    exits = defaultdict(list)
    for es in ev.values():
        for _, k, m in es:
            if k == "leave":
                exits[str(m.get("where", "?"))[:30]].append((int(m.get("secs", 0) or 0), int(m.get("actions", 0) or 0)))
    def med(xs):
        xs = sorted(xs); return xs[len(xs) // 2] if xs else 0
    exit_rows = sorted([[w, len(v), med([a for a, _ in v]), round(100 * sum(1 for _, n in v if n == 0) / len(v))]
                        for w, v in exits.items()], key=lambda x: -x[1])
    return {"journey": journey, "tour": {"reach": [[i, tour_reach[i]] for i in sorted(tour_reach)],
                                          "skip": [[i, tour_skip[i]] for i in sorted(tour_skip)], "done": tour_done},
            "loc": loc.most_common(), "report": report, "report_cancel": cancel_at.most_common(),
            "report_fail": fail_why.most_common(), "route": route, "route_fail": route_fail.most_common(),
            "exits": exit_rows[:15]}


def _token_ok(tok):
    # Render generates base64 tokens; a "+" in a pasted link arrives as a space, so put it back.
    tok = (tok or "").strip().replace(" ", "+")
    return bool(STATS_TOKEN) and hmac.compare_digest(tok.encode(), STATS_TOKEN.encode())


def _stats_allowed():
    return _token_ok(request.args.get("token"))


@app.route("/api/stats")
def stats_json():
    if not _stats_allowed():
        return jsonify({"error": "forbidden"}), 403
    return jsonify(_stats(*_stats_args()))


@app.route("/stats")
def stats_page():
    if not _stats_allowed():
        return "Set STATS_TOKEN on the server and open /stats?token=…", 403
    days, gran = _stats_args()
    return render_template("stats.html", data=_stats(days, gran), token=request.args.get("token"))


def _stats_args():
    try:
        days = max(1, min(int(request.args.get("days", 30)), 730))
    except ValueError:
        days = 30
    gran = request.args.get("gran", "day" if days <= 31 else "week" if days <= 180 else "month")
    return days, gran if gran in ("day", "week", "month") else "day"


LEGAL_UPDATED = "2026-12-03"
CONTACT_EMAIL = "glubDD.admin@gmail.com"


@app.route("/privacy")
def privacy_page():
    return render_template("legal.html", page="privacy", updated=LEGAL_UPDATED, email=CONTACT_EMAIL,
                           keep=dict(log=LOG_KEEP_DAYS, report=REPORT_KEEP_DAYS, event=EVENT_KEEP_DAYS))


@app.route("/terms")
def terms_page():
    return render_template("legal.html", page="terms", updated=LEGAL_UPDATED, email=CONTACT_EMAIL, keep={})


@app.route("/manifest.webmanifest")
def manifest():
    return app.response_class(json.dumps({
        "id": "/", "name": "GlubDD", "short_name": "GlubDD", "start_url": "/", "scope": "/", "display": "standalone",
        "description": "แผนที่จุดตรวจและเหตุบนถนน จากผู้ใช้ — Road checkpoints and incidents shared by drivers",
        # lets Chrome tell the page "this app is already installed" (navigator.getInstalledRelatedApps)
        "related_applications": [{"platform": "webapp", "url": request.url_root.rstrip("/") + "/manifest.webmanifest"}],
        "background_color": "#131313", "theme_color": "#131313", "lang": "th",
        "icons": [{"src": "/static/icon-192.png?v=5", "sizes": "192x192", "type": "image/png"},
                  {"src": "/static/icon-512.png?v=5", "sizes": "512x512", "type": "image/png"},
                  {"src": "/static/icon-maskable-512.png?v=5", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    }), mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    # Network-first worker. It keeps a copy of the start page so the app opens (with an offline
    # message from the browser for live data) when there is no connection; this also meets Chrome's
    # installability check, so Android shows the one-tap install prompt.
    js = ("const C='gd-v2';"
          "self.addEventListener('install',e=>{self.skipWaiting();e.waitUntil(caches.open(C).then(c=>c.add('/')).catch(()=>{}));});"
          "self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==C).map(k=>caches.delete(k)))).then(()=>self.clients.claim())));"
          "self.addEventListener('fetch',e=>{if(e.request.mode==='navigate'){e.respondWith(fetch(e.request).catch(()=>caches.match('/')));}});")
    return app.response_class(js, mimetype="application/javascript", headers={"Cache-Control": "no-cache"})


@app.route("/api/quota")
def quota():
    """Today's TomTom budget, so the app can say up front when route planning is paused."""
    used = tomtom_used()
    return jsonify({"routes": used + 2 <= TOMTOM_DAILY_LIMIT, "search": used + 1 <= TOMTOM_DAILY_LIMIT - SEARCH_RESERVE,
                    "used": used, "limit": TOMTOM_DAILY_LIMIT, "reset_at": quota_reset_at()})


@app.route("/api/health")
def health():
    """Which storage is live (no secrets) — handy after changing DATABASE_URL."""
    try:
        n = get_db().scalar("SELECT COUNT(*) FROM checkpoints")
        return jsonify({"ok": True, "db": "postgres" if dbmod.IS_PG else "sqlite", "reports": n,
                        "tomtom_today": tomtom_used(), "tomtom_limit": TOMTOM_DAILY_LIMIT})
    except Exception as e:  # noqa: BLE001 — report connectivity problems, not crash
        app.logger.warning("health check failed: %s", e)
        return jsonify({"ok": False, "db": "postgres" if dbmod.IS_PG else "sqlite"}), 503


@app.route("/api/checkpoints")
def list_checkpoints():
    now = int(time.time())
    rows = get_db().execute(
        "SELECT * FROM checkpoints WHERE last_confirmed_at > ? ORDER BY last_confirmed_at DESC",
        (now - HIDE_AFTER_SECONDS,),
    ).fetchall()
    return jsonify({"now": now, "checkpoints": [row_to_dict(r, now) for r in rows]})


def _device_id():
    """Anonymous per-browser id (random UUID kept in localStorage). Becomes linkable to a user
    account once accounts exist. Not trusted for security on its own. sendBeacon can't set
    headers, so a "device" field in the JSON body is accepted too."""
    d = (request.headers.get("X-Device-Id") or "").strip()
    if not d and request.is_json:
        d = str((request.get_json(silent=True) or {}).get("device") or "").strip()
    return d[:64] if d else None


def _client_id():
    return _device_id() or (request.headers.get("X-Forwarded-For") or request.remote_addr or "?").split(",")[0].strip()


def _client_ip():
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()[:64]


# ---------- retention ----------
# Computer Crime Act s.26: keep submission records at least 90 days -> we keep 95, then delete.
# Personal data is kept no longer than needed (PDPA s.37(3)); these periods are stated in /privacy.
LOG_KEEP_DAYS = 95
REPORT_KEEP_DAYS = 365       # reports and their votes
EVENT_KEEP_DAYS = 395        # analytics events (~13 months)
FLAG_KEEP_DAYS = 365         # resolved complaints
_last_purge = [0.0]


def purge_old(db, force=False):
    """Delete data past its retention period. Runs at most hourly (and at startup)."""
    if not force and time.time() - _last_purge[0] < 3600:
        return
    _last_purge[0] = time.time()
    now = int(time.time())
    day = 86400
    db.execute("DELETE FROM submission_log WHERE created_at < ?", (now - LOG_KEEP_DAYS * day,))
    old = now - REPORT_KEEP_DAYS * day
    db.execute("DELETE FROM votes WHERE report_id IN (SELECT id FROM checkpoints WHERE last_confirmed_at < ? AND source != 'demo')", (old,))
    db.execute("DELETE FROM checkpoints WHERE last_confirmed_at < ? AND source != 'demo'", (old,))
    db.execute("DELETE FROM events WHERE created_at < ?", (now - EVENT_KEEP_DAYS * day,))
    db.execute("DELETE FROM flags WHERE resolved_at IS NOT NULL AND resolved_at < ?", (now - FLAG_KEEP_DAYS * day,))


def log_submission(db, kind, report_id=None):
    """Record who submitted what (device id, IP, browser, time) for abuse handling and s.26."""
    try:
        db.execute("INSERT INTO submission_log (kind, report_id, device_id, ip, user_agent, created_at) VALUES (?,?,?,?,?,?)",
                   (kind, report_id, _device_id(), _client_ip(), (request.headers.get("User-Agent") or "")[:200], int(time.time())))
        purge_old(db)
    except Exception as e:  # noqa: BLE001 — never block a report because of logging
        app.logger.warning("submission log failed: %s", e)


def _rate_limited():
    now = time.time()
    n, window = REPORT_RATE
    hits = [t for t in _recent_reports.get(_client_id(), []) if now - t < window]
    _recent_reports[_client_id()] = hits
    return len(hits) >= n


def _clean_type(t):
    t = LEGACY_TYPES.get((t or "").strip(), (t or "").strip())
    return t if t in TYPE_CODES and t not in RETIRED_TYPES else "general"


def _clean_heading(h):
    try:
        return float(h) % 360 if h not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _save_report(db, lat, lng, label, typ, heading, seen_at, source="user", source_name=None):
    """Merge into a matching active report (same category, same spot/direction) or create a new one.
    Returns (report_id, merged)."""
    now = int(time.time())
    # Grouping: reports from any users of the same category (checkpoint vs incident) within
    # DEDUP_RADIUS_M of an active report are the same thing → merge into the nearest one and count
    # the new report as a confirmation (ยืนยัน). Each device confirms a given report at most once.
    active = db.execute(
        "SELECT * FROM checkpoints WHERE cleared_at IS NULL AND source != 'demo' AND last_confirmed_at > ?",
        (now - ACTIVE_SECONDS,),
    ).fetchall()
    cat = type_category(typ)
    cands = []
    for r in active:
        if type_category(r["type"]) != cat:
            continue
        ok, d = same_spot(lat, lng, heading, r)
        if ok:
            cands.append((d, r))
    cands.sort(key=lambda x: x[0])
    if cands:
        row = cands[0][1]
        device = _device_id() or _client_id()
        voted = db.execute("SELECT 1 FROM votes WHERE report_id = ? AND device_id = ?", (row["id"], device)).fetchone()
        last = max(row["last_confirmed_at"], seen_at)
        if row["reporter_device"] == device or voted:
            db.execute("UPDATE checkpoints SET last_confirmed_at=? WHERE id=?", (last, row["id"]))
        else:
            db.execute(
                "UPDATE checkpoints SET last_confirmed_at=?, confirms=confirms+1, reports=reports+1, dismisses=0 WHERE id=?",
                (last, row["id"]),
            )
            db.execute("INSERT INTO votes (report_id, device_id, still_there, created_at) VALUES (?,?,?,?)", (row["id"], device, True, now))
        log_event(db, "report", meta={"type": typ, "cat": cat, "merged": True, "src": source, "lat": round(lat, 3), "lng": round(lng, 3)})
        log_submission(db, "report_merged", row["id"])
        return row["id"], True
    new_id = db.insert(
        "INSERT INTO checkpoints (lat,lng,label,type,reported_at,last_confirmed_at,reporter_device,heading,source,source_name) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (lat, lng, label, typ, seen_at, seen_at, _device_id(), heading, source, source_name),
    )
    log_event(db, "report", meta={"type": typ, "cat": cat, "merged": False, "src": source, "lat": round(lat, 3), "lng": round(lng, 3)})
    log_submission(db, "report_admin" if source == "admin" else "report", new_id)
    return new_id, False


def _admin_seen_at(v):
    """When the source saw it: minutes ago (number) or a Bangkok clock time "HH:MM" / "HH.MM"
    (today, or yesterday if that time hasn't come yet). Clamped to the last 12 h; never in the future."""
    now = int(time.time())
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", str(v or ""))
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        local_midnight = (now + TZ_OFFSET) // 86400 * 86400 - TZ_OFFSET
        ts = local_midnight + int(m.group(1)) * 3600 + int(m.group(2)) * 60
        if ts > now + 300:
            ts -= 86400
        return max(now - HIDE_AFTER_SECONDS, min(now, ts))
    try:
        mins = max(0, min(HIDE_AFTER_SECONDS // 60, int(float(v or 0))))
    except (TypeError, ValueError):
        mins = 0
    return now - mins * 60


@app.route("/api/checkpoints", methods=["POST"])
def add_checkpoint():
    data = request.get_json(force=True)
    # Admin (owner) reports come from verified outside sources, so they skip the "reporter must be
    # within 1 km" check and the rate limit, and are labelled source='admin' with the source name.
    admin = _admin_allowed()
    try:
        lat, lng = float(data["lat"]), float(data["lng"])
        if not admin:
            ulat, ulng = float(data["user_lat"]), float(data["user_lng"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "need_gps"}), 400
    label = (data.get("label") or "").strip()[:80] or "ไม่ระบุตำแหน่ง"
    typ = _clean_type(data.get("type"))
    heading = _clean_heading(data.get("heading"))
    if not admin:
        if _rate_limited():
            return jsonify({"ok": False, "error": "rate_limited"}), 429
        if haversine_m(lat, lng, ulat, ulng) > REPORT_MAX_DIST_M:
            return jsonify({"ok": False, "error": "too_far"}), 400
        _recent_reports.setdefault(_client_id(), []).append(time.time())
    db = get_db()
    if admin:
        rid, merged = _save_report(db, lat, lng, label, typ, heading, _admin_seen_at(data.get("minutes_ago")),
                                   "admin", (str(data.get("source_name") or "").strip()[:80] or None))
    else:
        rid, merged = _save_report(db, lat, lng, label, typ, heading, int(time.time()))
    db.commit()
    return jsonify({"ok": True, "merged": merged, "id": rid})


@app.route("/api/admin/check")
def admin_check():
    return jsonify({"admin": _admin_allowed()}), (200 if _admin_allowed() else 403)


# ---------- geocoding for screenshot imports (owner only) ----------
# Named intersections ("แยกบางนา") are best in OpenStreetMap (Nominatim: max 1 request/s, so calls are
# serialised); shops and landmarks fall back to TomTom search (counts toward the daily TomTom quota).
_geo_cache = {}
_geo_lock = threading.Lock()
_geo_last = [0.0]


def _nominatim(q):
    with _geo_lock:
        wait = 1.1 - (time.time() - _geo_last[0])
        if wait > 0:
            time.sleep(wait)
        _geo_last[0] = time.time()
        u = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
            {"q": q, "format": "jsonv2", "countrycodes": "th", "limit": 3, "accept-language": "th"})
        req = urllib.request.Request(u, headers={"User-Agent": "GlubDD report import/1.0 (+https://glubdd.com)"})
        with urllib.request.urlopen(req, timeout=15) as r:
            rows = json.loads(r.read())
    return [{"lat": round(float(x["lat"]), 6), "lng": round(float(x["lon"]), 6), "name": x.get("name") or "",
             "address": x.get("display_name", "")[:140], "src": "osm",
             # a whole road/area is too vague to pin a checkpoint on; the review screen won't auto-tick it
             "area": x.get("category") == "boundary" or x.get("addresstype") in ("suburb", "city_district", "city", "province", "quarter", "neighbourhood")
                     or (x.get("category") == "highway" and x.get("type") in ("motorway", "trunk", "primary", "secondary", "tertiary"))}
            for x in rows]


def _geocode(q):
    q = q.strip()[:120]
    if q in _geo_cache:
        return _geo_cache[q]
    out, failed = [], False
    try:
        out = _nominatim(q)
    except NET_ERRORS + (OSError,) as e:              # includes OSM rate-limit replies
        app.logger.info("nominatim failed: %s", e); failed = True
    if not out and TOMTOM_KEY:
        try:
            take_tomtom(1, reserve=SEARCH_RESERVE)
            out = [dict(r, src="tomtom") for r in _tomtom_search(q, 13.75, 100.55, "th")[:3]]
            failed = False
        except (QuotaExceeded,) + NET_ERRORS:
            pass
    out = [r for r in out if 5 <= r["lat"] <= 21 and 97 <= r["lng"] <= 106]
    if not failed:                                     # never remember "not found" caused by an error
        _geo_cache[q] = out
    return out


@app.route("/api/admin/geocode", methods=["POST"])
def admin_geocode():
    """{"queries": ["แยกบางนา", ...]} → {"results": [[candidate, ...], ...]} (up to 3 each)."""
    if not _admin_allowed():
        return jsonify({"error": "forbidden"}), 403
    qs = [str(q) for q in ((request.get_json(silent=True) or {}).get("queries") or [])][:20]
    return jsonify({"results": [_geocode(q) if q.strip() else [] for q in qs]})


@app.route("/api/admin/reports", methods=["POST"])
def admin_bulk_reports():
    """Bulk add from verified sources: {"reports":[{lat,lng,type,label,minutes_ago,source_name,heading}]}."""
    if not _admin_allowed():
        return jsonify({"error": "forbidden"}), 403
    items = (request.get_json(silent=True) or {}).get("reports") or []
    db = get_db()
    out = []
    for i, it in enumerate(items[:200]):
        try:
            lat, lng = float(it["lat"]), float(it["lng"])
            if not (5 <= lat <= 21 and 97 <= lng <= 106):      # roughly Thailand
                raise ValueError("outside Thailand")
        except (KeyError, TypeError, ValueError) as e:
            out.append({"row": i + 1, "ok": False, "error": str(e) or "bad lat/lng"}); continue
        rid, merged = _save_report(db, lat, lng, (str(it.get("label") or "").strip()[:80] or "ไม่ระบุตำแหน่ง"),
                                   _clean_type(it.get("type")), _clean_heading(it.get("heading")),
                                   _admin_seen_at(it.get("minutes_ago")), "admin",
                                   (str(it.get("source_name") or "").strip()[:80] or None))
        out.append({"row": i + 1, "ok": True, "id": rid, "merged": merged})
    db.commit()
    return jsonify({"results": out})


# ---------- traffic incidents from TomTom (owner-triggered import) ----------
# TomTom Traffic "Incident Details" (same key and daily quota as routing). Only incident kinds we
# show are imported; jams and weather are skipped. iconCategory → our type.
TOMTOM_INCIDENTS_URL = "https://api.tomtom.com/traffic/services/5/incidentDetails"
TOMTOM_INCIDENT_TYPES = {1: "accident", 8: "blocked", 9: "roadwork", 11: "flood"}
BKK_BBOX = (100.30, 13.49, 100.95, 14.05)   # Greater Bangkok (TomTom max bbox area 10,000 km²)


def _tomtom_incidents(bbox):
    fields = "{incidents{type,geometry{type,coordinates},properties{id,iconCategory,startTime,from,to,roadNumbers,events{description}}}}"
    params = {"key": TOMTOM_KEY, "bbox": ",".join(f"{v:.5f}" for v in bbox), "fields": fields,
              "language": "th-TH", "timeValidityFilter": "present",
              "categoryFilter": ",".join(str(k) for k in TOMTOM_INCIDENT_TYPES)}
    return _http_json(TOMTOM_INCIDENTS_URL + "?" + urllib.parse.urlencode(params)).get("incidents", [])


@app.route("/api/admin/import/tomtom-incidents", methods=["POST"])
def admin_import_tomtom_incidents():
    """Import current TomTom incidents in a bbox (default Greater Bangkok) as team reports.
    Each incident is imported at most once per Bangkok day. ?dry=1 previews without saving."""
    if not _admin_allowed():
        return jsonify({"error": "forbidden"}), 403
    if not TOMTOM_KEY:
        return jsonify({"error": "TOMTOM_KEY not set"}), 503
    try:
        bbox = tuple(float(x) for x in request.args["bbox"].split(",")) if request.args.get("bbox") else BKK_BBOX
        assert len(bbox) == 4 and bbox[0] < bbox[2] and bbox[1] < bbox[3]
    except (ValueError, AssertionError):
        return jsonify({"error": "bbox must be minLng,minLat,maxLng,maxLat"}), 400
    dry = request.args.get("dry") in ("1", "true")
    try:
        take_tomtom(1)
    except QuotaExceeded:
        return _quota_response()
    try:
        incidents = _tomtom_incidents(bbox)
    except NET_ERRORS as e:
        app.logger.warning("TomTom incidents failed: %s", e)
        return jsonify({"error": "tomtom", "detail": str(e)[:200]}), 502
    db = get_db()
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + TZ_OFFSET))
    out = {"found": len(incidents), "added": 0, "merged": 0, "already": 0, "skipped": 0, "items": []}
    for inc in incidents:
        pr, geo = inc.get("properties") or {}, inc.get("geometry") or {}
        typ = TOMTOM_INCIDENT_TYPES.get(pr.get("iconCategory"))
        coords = geo.get("coordinates") or []
        if geo.get("type") == "LineString" and coords:
            coords = coords[len(coords) // 2]
        try:
            lng, lat = float(coords[0]), float(coords[1])
        except (TypeError, ValueError, IndexError):
            typ = None
        if not typ or not (5 <= lat <= 21 and 97 <= lng <= 106):
            out["skipped"] += 1; continue
        desc = ((pr.get("events") or [{}])[0].get("description") or "").strip()
        road = (pr.get("from") or "").strip()
        label = (" · ".join(x for x in (road, desc) if x) or "ไม่ระบุตำแหน่ง")[:80]
        ext = f"tomtom:{pr.get('id')}:{day}"
        item = {"type": typ, "lat": round(lat, 5), "lng": round(lng, 5), "label": label}
        if db.scalar("SELECT COUNT(*) FROM imports WHERE ext_id = ?", (ext,)):
            out["already"] += 1; continue
        if not dry:
            rid, merged = _save_report(db, lat, lng, label, typ, None, int(time.time()), "admin", "TomTom Traffic")
            db.execute("INSERT INTO imports (ext_id, report_id, created_at) VALUES (?,?,?)", (ext, rid, int(time.time())))
            out["merged" if merged else "added"] += 1
            item["id"] = rid
        out["items"].append(item)
    db.commit()
    out["dry"] = dry
    return jsonify(out)


@app.route("/api/checkpoints/<int:cid>/flip", methods=["POST"])
def flip_side(cid):
    """'Wrong side' fix: reverse the report's direction, then merge it into a matching report on
    that side if one exists."""
    db = get_db()
    row = db.execute("SELECT * FROM checkpoints WHERE id = ?", (cid,)).fetchone()
    if row is None or row["heading"] is None:
        return jsonify({"ok": False, "error": "no_direction"}), 400
    h = (row["heading"] + 180) % 360
    db.execute("UPDATE checkpoints SET heading = ? WHERE id = ?", (h, cid))
    log_submission(db, "flip", cid)
    now = int(time.time())
    others = db.execute(
        "SELECT * FROM checkpoints WHERE id != ? AND cleared_at IS NULL AND source != 'demo' AND last_confirmed_at > ?",
        (cid, now - ACTIVE_SECONDS),
    ).fetchall()
    cat = type_category(row["type"])
    match = sorted(((d, r) for r in others if type_category(r["type"]) == cat
                    for ok, d in [same_spot(row["lat"], row["lng"], h, r)] if ok), key=lambda x: x[0])
    if match:
        target = match[0][1]
        db.execute(
            "UPDATE checkpoints SET confirms = confirms + ?, reports = reports + ?, last_confirmed_at = ? WHERE id = ?",
            (row["confirms"], row["reports"], max(row["last_confirmed_at"], target["last_confirmed_at"]), target["id"]),
        )
        db.execute("DELETE FROM checkpoints WHERE id = ?", (cid,))
        db.commit()
        return jsonify({"ok": True, "merged_into": target["id"]})
    db.commit()
    return jsonify({"ok": True, "heading": h})


@app.route("/api/checkpoints/<int:cid>/vote", methods=["POST"])
def vote(cid):
    still = bool(request.get_json(force=True).get("still"))
    now = int(time.time())
    db = get_db()
    if db.scalar("SELECT COUNT(*) FROM checkpoints WHERE id = ?", (cid,)) == 0:
        return jsonify({"ok": False, "error": "not_found"}), 404
    device = _device_id() or _client_id()
    prev = db.execute("SELECT still_there FROM votes WHERE report_id = ? AND device_id = ?", (cid, device)).fetchone()
    if prev is not None and bool(prev["still_there"]) == still:
        return jsonify({"ok": True, "already": True})   # same vote again: no double counting
    if prev is None:
        db.execute("INSERT INTO votes (report_id, device_id, still_there, created_at) VALUES (?,?,?,?)", (cid, device, still, now))
    else:
        db.execute("UPDATE votes SET still_there = ?, created_at = ? WHERE report_id = ? AND device_id = ?", (still, now, cid, device))
    if still:
        db.execute(
            "UPDATE checkpoints SET last_confirmed_at=?, confirms=confirms+1, dismisses=0, cleared_at=NULL WHERE id=?",
            (now, cid),
        )
    else:
        db.execute("UPDATE checkpoints SET dismisses=dismisses+1 WHERE id=?", (cid,))
        if db.scalar("SELECT dismisses FROM checkpoints WHERE id=?", (cid,)) >= DISMISS_THRESHOLD:
            db.execute("UPDATE checkpoints SET cleared_at=? WHERE id=?", (now, cid))
    log_event(db, "vote", meta={"still": still})
    log_submission(db, "vote_yes" if still else "vote_no", cid)
    db.commit()
    return jsonify({"ok": True})


# ---------- "report a problem" (complaints) ----------
# A complaint never hides a report by itself: the admin reviews it on /stats and keeps or removes it.
# This is the notice-and-takedown process the Computer Crime Act s.15 relies on.
FLAG_REASONS = {"fake", "wrong_place", "offensive", "other"}


@app.route("/api/checkpoints/<int:cid>/flag", methods=["POST"])
def flag_report(cid):
    d = request.get_json(silent=True) or {}
    reason = str(d.get("reason", ""))
    if reason not in FLAG_REASONS:
        return jsonify({"ok": False, "error": "bad_reason"}), 400
    note = (str(d.get("note") or "").strip()[:300]) or None
    db = get_db()
    row = db.execute("SELECT id, label, type FROM checkpoints WHERE id = ?", (cid,)).fetchone()
    if row is None:
        return jsonify({"ok": False, "error": "not_found"}), 404
    device = _device_id() or _client_id()
    if db.scalar("SELECT COUNT(*) FROM flags WHERE report_id = ? AND device_id = ? AND resolved_at IS NULL", (cid, device)):
        return jsonify({"ok": True, "already": True})
    if db.scalar("SELECT COUNT(*) FROM flags WHERE device_id = ? AND created_at > ?", (device, int(time.time()) - 3600)) >= 10:
        return jsonify({"ok": False, "error": "rate_limited"}), 429
    db.execute("INSERT INTO flags (report_id, device_id, reason, note, report_label, report_type, created_at) VALUES (?,?,?,?,?,?,?)",
               (cid, device, reason, note, row["label"], row["type"], int(time.time())))
    log_submission(db, "flag", cid)
    db.commit()
    return jsonify({"ok": True})


def _admin_allowed():
    return _token_ok(request.args.get("token") or request.headers.get("X-Admin-Token"))


@app.route("/api/admin/flags")
def admin_flags():
    """Open complaints grouped by report, newest first (for the review list on /stats)."""
    if not _admin_allowed():
        return jsonify({"error": "forbidden"}), 403
    db = get_db()
    now = int(time.time())
    rows = db.execute("SELECT * FROM flags WHERE resolved_at IS NULL ORDER BY created_at DESC").fetchall()
    out = {}
    for f in rows:
        g = out.setdefault(f["report_id"], {"report_id": f["report_id"], "label": f["report_label"], "type": f["report_type"],
                                            "count": 0, "reasons": {}, "notes": [], "first": f["created_at"], "last": f["created_at"]})
        g["count"] += 1
        g["reasons"][f["reason"]] = g["reasons"].get(f["reason"], 0) + 1
        if f["note"]:
            g["notes"].append(f["note"])
        g["first"] = min(g["first"], f["created_at"])
    for rid, g in out.items():
        r = db.execute("SELECT * FROM checkpoints WHERE id = ?", (rid,)).fetchone()
        g["report"] = row_to_dict(r, now) if r else None
    return jsonify({"flags": list(out.values())})


@app.route("/api/admin/reports/<int:cid>/resolve", methods=["POST"])
def admin_resolve(cid):
    """action=keep: close the complaints, report stays. action=remove: delete the report."""
    if not _admin_allowed():
        return jsonify({"error": "forbidden"}), 403
    action = str((request.get_json(silent=True) or {}).get("action", ""))
    if action not in ("keep", "remove"):
        return jsonify({"ok": False, "error": "bad_action"}), 400
    db = get_db()
    now = int(time.time())
    db.execute("UPDATE flags SET resolved_at = ?, resolution = ? WHERE report_id = ? AND resolved_at IS NULL",
               (now, "kept" if action == "keep" else "removed", cid))
    if action == "remove":
        db.execute("DELETE FROM votes WHERE report_id = ?", (cid,))
        db.execute("DELETE FROM checkpoints WHERE id = ?", (cid,))
    db.commit()
    return jsonify({"ok": True})


# ---------- routing ----------
# Returns the engine's normal route options (tolls allowed + tolls avoided), each tagged
# with whether it uses a tollway. Routes are ordered by travel time only — checkpoints are
# never used to pick, filter or rank routes (see HANDOFF.md, scope boundary).

def _http_json(url, body=None, headers=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())




def _tomtom_routes(o, d, avoid_tolls):
    params = {
        "key": TOMTOM_KEY, "traffic": "true", "travelMode": "car", "routeType": "fastest",
        "maxAlternatives": 2, "routeRepresentation": "polyline",
        # `tollRoad` is deprecated by TomTom (may return HTTP 400) → `toll`. `motorway` is
        # requested so the app can keep route points off motorways.
        "sectionType": ["toll", "motorway"],
    }
    if avoid_tolls:
        params["avoid"] = "tollRoads"
    url = TOMTOM_ROUTE_URL.format(o_lat=o[0], o_lng=o[1], d_lat=d[0], d_lng=d[1])
    js = _http_json(url + "?" + urllib.parse.urlencode(params, doseq=True))
    out = []
    for rt in js.get("routes", []):
        summ = rt.get("summary", {})
        secs = rt.get("sections", [])
        coords = [[p["latitude"], p["longitude"]] for leg in rt.get("legs", []) for p in leg.get("points", [])]
        out.append({
            "coords": coords,
            "km": summ.get("lengthInMeters", 0) / 1000,
            "mins": round(summ.get("travelTimeInSeconds", 0) / 60),
            "delay_mins": round(summ.get("trafficDelayInSeconds", 0) / 60),
            "toll": any(sec.get("sectionType") == "TOLL" for sec in secs),
            # [startPointIndex, endPointIndex] of tollway/motorway sections (indices into coords)
            "restricted": [[sec["startPointIndex"], sec["endPointIndex"]] for sec in secs
                           if sec.get("sectionType") in ("TOLL", "MOTORWAY")
                           and "startPointIndex" in sec and "endPointIndex" in sec],
        })
    return out


def _same_route(a, b):
    return abs(a["km"] - b["km"]) < 0.3 and abs(a["mins"] - b["mins"]) <= 1


NET_ERRORS = (urllib.error.URLError, TimeoutError, ValueError, KeyError)


# ---------- TomTom daily quota ----------
class QuotaExceeded(Exception):
    pass


_quota_lock = threading.Lock()


def _utc_day():
    return time.strftime("%Y-%m-%d", time.gmtime())


def quota_reset_at():
    """TomTom counts per UTC day: the quota resets at 00:00 UTC (07:00 Bangkok)."""
    now = int(time.time())
    return now - now % 86400 + 86400


def tomtom_used(db=None):
    db = db or get_db()
    return db.scalar("SELECT calls FROM api_usage WHERE day = ? AND api = 'tomtom'", (_utc_day(),)) or 0


def take_tomtom(n, reserve=0):
    """Reserve n TomTom calls for today, or raise QuotaExceeded. Counted before calling so
    failed calls still count (TomTom bills them too)."""
    db = get_db()
    with _quota_lock:
        if tomtom_used(db) + n > TOMTOM_DAILY_LIMIT - reserve:
            raise QuotaExceeded()
        db.execute("INSERT INTO api_usage (day, api, calls) VALUES (?, 'tomtom', ?) "
                   "ON CONFLICT (day, api) DO UPDATE SET calls = api_usage.calls + excluded.calls", (_utc_day(), n))
        db.commit()


def _quota_response():
    return jsonify({"error": "quota", "reset_at": quota_reset_at()}), 429


class _TTLCache:
    """Small in-memory cache so repeated searches/routes don't spend quota."""
    def __init__(self, ttl, size):
        self.ttl, self.size, self.d = ttl, size, {}

    def get(self, k):
        v = self.d.get(k)
        return v[1] if v and time.time() - v[0] < self.ttl else None

    def put(self, k, val):
        if len(self.d) >= self.size:
            for old in sorted(self.d, key=lambda x: self.d[x][0])[: self.size // 4]:
                self.d.pop(old, None)
        self.d[k] = (time.time(), val)


_route_cache = _TTLCache(300, 500)        # same trip within 5 min (traffic changes)
_search_cache = _TTLCache(86400, 3000)    # same text near the same place within a day


def _tomtom_quota_error(e):
    return isinstance(e, urllib.error.HTTPError) and e.code in (403, 429)


@app.route("/api/routes")
def routes():
    try:
        o = (float(request.args["olat"]), float(request.args["olng"]))
        d = (float(request.args["dlat"]), float(request.args["dlng"]))
    except (KeyError, ValueError):
        return jsonify({"error": "bad coordinates"}), 400
    if not TOMTOM_KEY:
        return jsonify({"error": "routing not configured"}), 503
    key = (round(o[0], 4), round(o[1], 4), round(d[0], 4), round(d[1], 4))
    cached = _route_cache.get(key)
    if cached:
        return jsonify(cached)
    # Two TomTom calls: normal options with tolls allowed, and with tolls avoided.
    try:
        take_tomtom(2)
    except QuotaExceeded:
        return _quota_response()
    found = []
    for avoid in (False, True):
        try:
            for r in _tomtom_routes(o, d, avoid):
                if r["coords"] and not any(_same_route(r, x) for x in found):
                    found.append(r)
        except NET_ERRORS as e:
            app.logger.warning("tomtom route failed (avoid_tolls=%s): %s", avoid, e)
            if _tomtom_quota_error(e):
                return _quota_response()
    if not found:
        return jsonify({"error": "routing unavailable"}), 502
    found.sort(key=lambda r: r["mins"])  # travel time only
    out = {"engine": "tomtom", "traffic": True, "routes": found}
    _route_cache.put(key, out)
    return jsonify(out)


# ---------- place search (autocomplete) ----------
# TomTom fuzzy search (typo-tolerant, typeahead). TomTom is the only routing/search provider.

def _tomtom_search(q, lat, lng, lang):
    params = {
        "key": TOMTOM_KEY, "typeahead": "true", "limit": 7, "countrySet": "TH",
        "language": "th-TH" if lang == "th" else "en-US",
    }
    if lat is not None:
        params.update(lat=lat, lon=lng)
    url = TOMTOM_SEARCH_URL.format(q=urllib.parse.quote(q, safe="")) + "?" + urllib.parse.urlencode(params)
    out = []
    for r in _http_json(url).get("results", []):
        addr = r.get("address", {})
        name = (r.get("poi") or {}).get("name") or addr.get("streetName") or addr.get("freeformAddress", "")
        out.append({
            "name": name,
            "address": addr.get("freeformAddress", ""),
            "lat": r["position"]["lat"],
            "lng": r["position"]["lon"],
            "dist_m": r.get("dist"),
        })
    return out



# ---------- live traffic cameras (iTIC Foundation public feed: Department of Highways + iTIC) ----------
# The list is fetched server-side and cached; video streams play directly from iTIC in the viewer's
# browser (HLS, CORS-enabled). Shown with credit to the camera owner and iTIC.
CAMERA_FEED_URL = "https://camera.longdo.com/feed/?command=json"
CAMERA_TTL = 30 * 60
_cam_cache = {"at": 0, "data": [], "live": [], "checked_at": None}
_cam_lock = threading.Lock()


def _clean_camera(c):
    try:
        lat, lng = float(c.get("latitude")), float(c.get("longitude"))
    except (TypeError, ValueError):
        return None
    if not (5 <= lat <= 21 and 97 <= lng <= 106):
        return None
    hls = (c.get("hls_url") or "").strip()
    img = (c.get("imgurl") or "").strip()
    if "X.X.X.X" in img:
        img = ""
    if not hls.startswith("https://") or "tempsus" in hls:
        hls = ""
    if not (hls or img.startswith("https://")):
        return None
    title = re.sub(r"^\([^)]*\)\s*", "", (c.get("title") or "").strip())[:90]
    return {"id": str(c.get("camid") or "")[:40], "title": title, "lat": round(lat, 6), "lng": round(lng, 6),
            "org": (c.get("organization") or "").replace("iTIC Motion", "iTIC").strip()[:40],
            "hls": hls, "img": img if img.startswith("https://") else ""}


# Health check: a camera is listed only if its stream is really live right now —
#   HLS: playlist loads, its newest segment downloads, and the segment sequence has moved on since the
#        previous check (so a frozen stream that keeps serving the same playlist drops out);
#   still-image cameras: the image downloads as a real JPEG.
# Checks run in a background thread every CAMERA_TTL; the endpoint never waits for them.
_cam_health = {}          # camera id -> {"ok": bool, "seq": int|None, "at": ts}
_cam_run = {"id": 0, "started": 0.0}   # current check run; a run older than CAMERA_RUN_MAX is abandoned
CAMERA_RUN_MAX = 15 * 60


def _http_get(url, timeout=8, limit=None, deadline=20):
    """GET with a hard overall deadline: a server that trickles bytes can't stall the check forever
    (the socket timeout alone only limits each read, not the whole download)."""
    req = urllib.request.Request(url, headers={"User-Agent": "GlubDD camera check (+https://glubdd.com)"})
    end = time.time() + deadline
    with urllib.request.urlopen(req, timeout=timeout) as r:
        chunks, n = [], 0
        while limit is None or n < limit:
            if time.time() > end:
                raise TimeoutError("download too slow")
            b = r.read1(min(65536, (limit - n) if limit else 65536))   # returns what has arrived; no long block
            if not b:
                break
            chunks.append(b); n += len(b)
        return r.status, r.headers.get("Content-Type", ""), b"".join(chunks)


def _ts_video_codec(seg):
    """Video codec of an MPEG-TS segment from its program map table: 'h264', 'hevc', or None."""
    pmt_pids, types = set(), set()
    for i in range(0, len(seg) - 187, 188):
        pkt = seg[i:i + 188]
        if pkt[0] != 0x47 or not pkt[1] & 0x40:                 # sync byte + payload unit start
            continue
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        off = 4 + (1 + pkt[4] if pkt[3] & 0x20 else 0)          # skip adaptation field
        if off >= 188:
            continue
        sec = pkt[off + 1 + pkt[off]:]                          # skip pointer field
        if len(sec) < 12:
            continue
        slen = ((sec[1] & 0x0F) << 8) | sec[2]
        if pid == 0 and sec[0] == 0x00:                         # PAT → PMT pids
            for j in range(8, min(3 + slen - 4, len(sec) - 3), 4):
                if (sec[j] << 8 | sec[j + 1]) != 0:
                    pmt_pids.add(((sec[j + 2] & 0x1F) << 8) | sec[j + 3])
        elif pid in pmt_pids and sec[0] == 0x02:                 # PMT → elementary stream types
            j = 12 + (((sec[10] & 0x0F) << 8) | sec[11])
            while j + 5 <= min(3 + slen - 4, len(sec)):
                types.add(sec[j]); j += 5 + (((sec[j + 3] & 0x0F) << 8) | sec[j + 4])
            break
    return "h264" if 0x1B in types else "hevc" if 0x24 in types else None


def _media_playlist(url):
    """Follow a master playlist to its first variant; returns (url, seq, target_duration, segment_uris, codecs)."""
    codecs = ""
    for _ in range(3):
        st, _ct, body = _http_get(url, limit=200_000)
        lines = [ln.strip() for ln in body.decode("utf-8", "replace").splitlines() if ln.strip()]
        if st != 200 or not lines or lines[0] != "#EXTM3U":
            return None
        uris = [ln for ln in lines if not ln.startswith("#")]
        inf = [ln for ln in lines if ln.startswith("#EXT-X-STREAM-INF")]
        if inf and uris:
            m = re.search(r'CODECS="([^"]+)"', inf[0]); codecs = m.group(1) if m else codecs
            url = urllib.parse.urljoin(url, uris[0]); continue
        seq = next((int(ln.split(":")[1]) for ln in lines if ln.startswith("#EXT-X-MEDIA-SEQUENCE:")), None)
        td = next((float(ln.split(":")[1]) for ln in lines if ln.startswith("#EXT-X-TARGETDURATION:")), 4.0)
        return (url, seq, td, uris, codecs) if uris and seq is not None else None
    return None


def _check_hls(url, prev_seq=None):
    """Live = playable H.264 whose segment sequence moves on while we watch (a frozen stream keeps
    re-serving its last few seconds forever, often from days ago)."""
    first = _media_playlist(url)
    if not first:                                               # one retry for a network blip
        time.sleep(2); first = _media_playlist(url)
    if not first:
        return False, None, None
    murl, seq1, td, uris, codecs = first
    if codecs and "avc1" not in codecs:
        return False, seq1, None
    st, _ct, seg = _http_get(urllib.parse.urljoin(murl, uris[-1]), timeout=12, limit=400_000)
    if st != 200 or len(seg) < 4_000 or seg[:1] != b"G" or _ts_video_codec(seg) not in ("h264", None):
        return False, seq1, None
    time.sleep(min(max(td, 2.0) + 1.5, 25))                    # wait a bit over one segment
    second = _media_playlist(murl)
    if not second or second[1] <= seq1:
        return False, seq1, None
    return True, second[1], seg


# Poster: one frame of the segment the check just downloaded, shown instantly when a camera is opened
# while the live video starts (iTIC servers can take ~10 s to send the first video piece).
_cam_posters = {}         # camera id -> (jpeg bytes, taken at)


def _poster_from_segment(seg):
    try:
        import av   # PyAV (bundles FFmpeg); optional — without it cameras just have no poster
    except ImportError:
        return None
    import io
    try:
        with av.open(io.BytesIO(seg)) as cont:
            for frame in cont.decode(video=0):
                im = frame.to_image()
                im.thumbnail((640, 360))
                out = io.BytesIO(); im.save(out, "JPEG", quality=70, optimize=True)
                return out.getvalue()
    except Exception as e:  # noqa: BLE001 — a bad segment just means no poster
        app.logger.info("poster decode failed: %s", e)
    return None


def _check_still(url):
    st, ct, body = _http_get(url, limit=400_000)
    return st == 200 and ct.startswith("image/") and len(body) > 2_000 and body[:2] == b"\xff\xd8"


def _check_camera(c):
    prev = _cam_health.get(c["id"], {})
    ok, seq = False, None
    try:
        if c["hls"]:
            ok, seq, seg = _check_hls(c["hls"])
            if ok and seg:
                jpg = _poster_from_segment(seg)
                if jpg:
                    _cam_posters[c["id"]] = (jpg, int(time.time()))
        if not ok and c["img"]:
            ok = _check_still(c["img"])
            if ok:
                c["hls"] = ""                                   # stream is down: show the still image
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        ok = False
    _cam_health[c["id"]] = {"ok": ok, "seq": seq, "at": int(time.time())}
    return ok


def _run_camera_checks(cams, run_id):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=24) as pool:       # mostly waiting on the network/sleep
        oks = list(pool.map(_check_camera, cams))
    live = [c for c, ok in zip(cams, oks) if ok]
    with _cam_lock:
        if _cam_run["id"] != run_id:                         # abandoned as too slow; a newer run owns the list
            return
        _cam_cache.update(live=live, checked_at=int(time.time()))
        _cam_run["started"] = 0
        _cam_failed.clear()
    app.logger.info("camera check: %d of %d live", len(live), len(cams))


def _start_camera_check():
    """Start a check unless one is running; a run stuck longer than CAMERA_RUN_MAX is replaced."""
    with _cam_lock:
        busy = _cam_run["started"] and time.time() - _cam_run["started"] < CAMERA_RUN_MAX
        if busy or not _cam_cache["data"]:
            return
        _cam_run["id"] += 1; _cam_run["started"] = time.time()
        run_id, cams = _cam_run["id"], [dict(c) for c in _cam_cache["data"]]
    threading.Thread(target=_run_camera_checks, args=(cams, run_id), daemon=True).start()


@app.route("/api/cameras")
def cameras():
    now = time.time()
    with _cam_lock:
        stale = now - _cam_cache["at"] > CAMERA_TTL or not _cam_cache["data"]
    if stale:
        try:
            raw = _http_json(CAMERA_FEED_URL, timeout=20)
            data = [x for x in (_clean_camera(c) for c in raw if isinstance(c, dict)) if x]
            with _cam_lock:
                if data:
                    _cam_cache.update(at=now, data=data)
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            app.logger.warning("camera feed failed: %s", e)
            with _cam_lock:
                _cam_cache["at"] = now - CAMERA_TTL + 120          # retry in 2 min, keep the old list
        _start_camera_check()
    elif _cam_cache.get("checked_at") and now - _cam_cache["checked_at"] > CAMERA_TTL + CAMERA_RUN_MAX:
        _start_camera_check()                                    # results too old (a run got stuck): recheck
    with _cam_lock:
        checked = _cam_cache.get("checked_at")
        listed = _cam_cache["live"] if checked else []
    listed = [dict(c, poster_at=_cam_posters[c["id"]][1]) if c["id"] in _cam_posters else c
              for c in listed if c["id"] not in _cam_failed]
    resp = jsonify({"cameras": listed, "checked_at": checked, "checking": not checked})
    resp.headers["Cache-Control"] = "public, max-age=300" if checked else "no-store"
    return resp


@app.route("/api/cameras/<cam_id>/poster.jpg")
def camera_poster(cam_id):
    p = _cam_posters.get(cam_id)
    if not p:
        return "", 404
    resp = app.response_class(p[0], mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=300"
    resp.headers["X-Taken-At"] = str(p[1])
    return resp


# A camera that fails to play in someone's app is hidden at once, until the next check re-tests it.
_cam_failed = set()


@app.route("/api/cameras/<cam_id>/failed", methods=["POST"])
def camera_failed(cam_id):
    with _cam_lock:
        if any(c["id"] == cam_id for c in _cam_cache["live"]):
            _cam_failed.add(cam_id)
    return jsonify({"ok": True})


@app.route("/api/search")
def search():
    q = (request.args.get("q") or "").strip()[:120]
    if len(q) < 2:
        return jsonify({"results": []})
    lang = "en" if request.args.get("lang") == "en" else "th"
    try:
        lat, lng = float(request.args["lat"]), float(request.args["lng"])
    except (KeyError, ValueError):
        lat = lng = None
    if not TOMTOM_KEY:
        return jsonify({"results": [], "error": "search not configured"}), 503
    key = (q.lower(), lang, round(lat, 2) if lat is not None else None, round(lng, 2) if lng is not None else None)
    cached = _search_cache.get(key)
    if cached is not None:
        return jsonify({"results": cached})
    try:
        take_tomtom(1, reserve=SEARCH_RESERVE)   # searches stop earlier so route requests keep some quota
    except QuotaExceeded:
        return _quota_response()
    try:
        results = _tomtom_search(q, lat, lng, lang)
    except NET_ERRORS as e:
        app.logger.warning("TomTom search failed: %s", e)
        if _tomtom_quota_error(e):
            return _quota_response()
        return jsonify({"results": []})
    _search_cache.put(key, results)
    return jsonify({"results": results})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5051)), use_reloader=False)
