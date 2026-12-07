#!/usr/bin/env python3
"""Canberra walk-in centre wait-time watcher.

Polls the Canberra Health Services wait-times feed every 50-60 seconds,
stores every new reading in SQLite, and serves a dashboard + JSON API.

Standard library only. Run:  python3 server.py   then open http://localhost:8050
"""
import argparse
import json
import math
import os
import random
import re
import sqlite3
import statistics
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

FEED_URL = ("https://www.canberrahealthservices.act.gov.au/_designs/generic-modules/"
            "entitywaitingtimes/asset-listings/dynamic-wait-times-data-raw-asset-listing")
TZ = ZoneInfo("Australia/Sydney")  # Canberra
ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("WAIT_TIMES_DATA") or ROOT / "data") / "history.db"
STATIC = ROOT / "static"

POLL_MIN, POLL_MAX = 50, 60
SLOT_MIN = 15            # forecast / profile granularity (minutes)
PROFILE_DAYS = 56        # how much history feeds the "typical day" pattern
DECAY_MIN = 90           # how fast today's deviation from the pattern fades (minutes)
SMOOTH_MIN = 30          # window for the staffing estimate (queue and wait move out of step)
STALE_MIN = 30           # a reading older than this isn't treated as "now"

# Opening hours by centre type, local time as (open, close) minutes from midnight.
# Walk-in centres: 7:30 am to 10 pm every day. Types not listed are open 24 hours.
OPEN_HOURS = {"WIC": (7 * 60 + 30, 22 * 60)}

status = {"started": time.time(), "last_poll": None, "last_ok": None,
          "last_error": None, "polls": 0, "new_rows": 0}
_db_lock = threading.Lock()


# ---------------------------------------------------------------- storage
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS readings (
            centre_id   TEXT NOT NULL,
            source_ts   REAL NOT NULL,   -- feed's lastUpdated (epoch s)
            fetched_ts  REAL NOT NULL,   -- when we polled (epoch s)
            wait_min    REAL,
            treat_min   REAL,
            total_min   REAL,
            queue       INTEGER,
            PRIMARY KEY (centre_id, source_ts)
        );
        CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings (centre_id, source_ts);
        CREATE TABLE IF NOT EXISTS centres (
            id TEXT PRIMARY KEY, name TEXT, type TEXT
        );
        """)


# ---------------------------------------------------------------- polling
def parse_duration(s):
    """'1:07' -> 67.0 minutes."""
    if not s:
        return None
    m = re.match(r"^\s*(\d+):(\d{1,2})\s*$", str(s))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def parse_int(s):
    try:
        return int(str(s).strip())
    except (TypeError, ValueError):
        return None


def fetch_feed():
    req = urllib.request.Request(FEED_URL, headers={
        "User-Agent": "Mozilla/5.0 (wait-time-watcher; personal use)",
        "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=20) as r:
        html = r.read().decode("utf-8", "replace")
    m = re.search(r'id="divEntitiesJSON"\s*>(.*?)</div>', html, re.S)
    if not m:
        raise ValueError("divEntitiesJSON not found in feed")
    return json.loads(m.group(1))


def store(entities, fetched_ts):
    new = 0
    with _db_lock, db() as c:
        for e in entities:
            wt = {w.get("name"): w for w in e.get("waitTimes", [])}
            try:
                src = datetime.fromisoformat(e["lastUpdated"]).timestamp()
            except (KeyError, ValueError):
                src = fetched_ts
            wait = parse_duration(wt.get("Wait", {}).get("duration"))
            treat = parse_duration(wt.get("Treat", {}).get("duration"))
            total = parse_duration(wt.get("Total", {}).get("duration"))
            if total is None and wait is not None and treat is not None:
                total = wait + treat
            queue = parse_int(wt.get("Wait", {}).get("queue"))
            c.execute("INSERT OR REPLACE INTO centres VALUES (?,?,?)",
                      (e["id"], e.get("name", e["id"]), e.get("type", "")))
            cur = c.execute(
                "INSERT OR IGNORE INTO readings VALUES (?,?,?,?,?,?,?)",
                (e["id"], src, fetched_ts, wait, treat, total, queue))
            new += cur.rowcount
    return new


def poll_once():
    now = time.time()
    status["last_poll"] = now
    status["polls"] += 1
    try:
        new = store(fetch_feed(), now)
        status["last_ok"] = now
        status["last_error"] = None
        status["new_rows"] += new
        print(f"[{datetime.now(TZ):%H:%M:%S}] poll ok, {new} new readings", flush=True)
    except Exception as ex:  # keep polling whatever happens
        status["last_error"] = f"{type(ex).__name__}: {ex}"
        print(f"[{datetime.now(TZ):%H:%M:%S}] poll failed: {status['last_error']}", flush=True)


def poller():
    while True:
        poll_once()
        delay = random.uniform(POLL_MIN, POLL_MAX)
        status["next_poll"] = time.time() + delay
        time.sleep(delay)


# ---------------------------------------------------------------- analysis
def per_person(wait, queue):
    return round(wait / queue, 2) if wait is not None and queue else None


def staffing(q, w, tr):
    """Little's law estimates from average queue q, wait w (min) and treatment tr (min).

    throughput  = q / w            patients starting treatment per minute
    in_treatment = throughput * tr  patients being treated at the same time
                                    (~ clinicians busy, if each sees one patient at a time)
    Returns (patients_per_hour, in_treatment); None where it can't be inferred
    (an empty queue says nothing about how fast patients are being seen).
    """
    if not q or not w or q <= 0 or w <= 0:
        return None, None
    lam = q / w
    return round(lam * 60, 2), (round(lam * tr, 2) if tr is not None else None)


def add_staffing(rows, window=SMOOTH_MIN * 60):
    """Rolling ratio-of-means staffing estimate over the trailing window."""
    j, sq, sw, st, n = 0, 0.0, 0.0, 0.0, 0
    valid = lambda r: r["queue"] is not None and r["wait"] is not None and r["treat"] is not None
    for i, r in enumerate(rows):
        if valid(r):
            sq += r["queue"]; sw += r["wait"]; st += r["treat"]; n += 1
        while rows[j]["t"] <= r["t"] - window:
            if valid(rows[j]):
                sq -= rows[j]["queue"]; sw -= rows[j]["wait"]; st -= rows[j]["treat"]; n -= 1
            j += 1
        r["per_hour"], r["in_treatment"] = staffing(sq / n, sw / n, st / n) if n else (None, None)
    return rows


def centre_type(cid):
    with db() as c:
        r = c.execute("SELECT type FROM centres WHERE id=?", (cid,)).fetchone()
    return r[0] if r else None


def is_open(ctype, dt):
    hrs = OPEN_HOURS.get(ctype)
    if not hrs:
        return True
    m = dt.hour * 60 + dt.minute
    return hrs[0] <= m < hrs[1]


def at_minutes(day_dt, minutes):
    """Local datetime for `minutes` past midnight on day_dt's date."""
    d = datetime(day_dt.year, day_dt.month, day_dt.day, tzinfo=TZ)
    return d + timedelta(minutes=minutes)


def opening_info(ctype, now_dt):
    hrs = OPEN_HOURS.get(ctype)
    if not hrs:
        return {"open": True, "opens_at": None, "closes_at": None, "hours": None}
    o, cl = hrs
    m = now_dt.hour * 60 + now_dt.minute
    info = {"open": o <= m < cl, "opens_at": None, "closes_at": None,
            "hours": {"open": o, "close": cl}}
    if m < o:
        info["opens_at"] = at_minutes(now_dt, o).timestamp()
    elif m >= cl:
        info["opens_at"] = at_minutes(now_dt + timedelta(days=1), o).timestamp()
    else:
        info["closes_at"] = at_minutes(now_dt, cl).timestamp()
    return info


def closed_spans(ctype, t0, t1):
    """[(start, end), ...] epoch spans when this type of centre is closed, clipped to [t0, t1]."""
    hrs = OPEN_HOURS.get(ctype)
    if not hrs:
        return []
    o, cl = hrs
    spans = []
    day = datetime.fromtimestamp(t0, TZ) - timedelta(days=1)
    while day.timestamp() <= t1 + 86400:
        a = at_minutes(day, cl).timestamp()
        b = at_minutes(day + timedelta(days=1), o).timestamp()
        if b > t0 and a < t1:
            spans.append((max(a, t0), min(b, t1)))
        day += timedelta(days=1)
    return spans


def history(cid, hours):
    since = time.time() - hours * 3600
    with db() as c:
        if hours <= 48:
            rows = c.execute(
                "SELECT source_ts t, wait_min w, treat_min tr, total_min tot, queue q "
                "FROM readings WHERE centre_id=? AND source_ts>=? ORDER BY source_ts",
                (cid, since)).fetchall()
        else:  # average into buckets so long ranges stay light (~800 points)
            bucket = max(60, int(hours * 3600 / 800))
            rows = c.execute(
                "SELECT AVG(source_ts) t, AVG(wait_min) w, AVG(treat_min) tr, "
                "AVG(total_min) tot, AVG(queue) q FROM readings "
                "WHERE centre_id=? AND source_ts>=? "
                "GROUP BY CAST(source_ts / ? AS INTEGER) ORDER BY t",
                (cid, since, bucket)).fetchall()
    return add_staffing([{"t": r["t"], "wait": r["w"], "treat": r["tr"], "total": r["tot"],
                          "queue": r["q"], "per_person": per_person(r["w"], r["q"])} for r in rows])


_profile_cache = {}


def profile(cid, ctype=None):
    """Typical pattern from past days.

    Each calendar day contributes one mean per 15-min slot, so a day with many
    readings doesn't outweigh a day with few. Returns
    {(dow, slot): [daily means...], (None, slot): [...]} for each metric.
    """
    hit = _profile_cache.get(cid)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    since = time.time() - PROFILE_DAYS * 86400
    with db() as c:
        rows = c.execute(
            "SELECT source_ts, wait_min, treat_min, queue FROM readings "
            "WHERE centre_id=? AND source_ts>=?", (cid, since)).fetchall()
    daily = {}
    for ts, w, tr, q in rows:
        d = datetime.fromtimestamp(ts, TZ)
        if not is_open(ctype, d):
            continue  # overnight readings would distort the pattern
        key = (d.date(), (d.hour * 60 + d.minute) // SLOT_MIN)
        acc = daily.setdefault(key, {"wait": [], "treat": [], "queue": []})
        for k, v in (("wait", w), ("treat", tr), ("queue", q)):
            if v is not None:
                acc[k].append(v)
    prof = {"wait": {}, "treat": {}, "queue": {}, "days": set()}
    today = datetime.now(TZ).date()
    for (day, slot), acc in daily.items():
        if day == today:
            continue  # today is the thing we forecast; don't let it define "typical"
        prof["days"].add(day)
        for k in ("wait", "treat", "queue"):
            if acc[k]:
                m = sum(acc[k]) / len(acc[k])
                prof[k].setdefault((day.weekday(), slot), []).append(m)
                prof[k].setdefault((None, slot), []).append(m)
    _profile_cache[cid] = (time.time(), prof)
    return prof


def baseline(prof, metric, dt):
    """(mean, sd) of the typical value at datetime dt, or None if unknown."""
    slot = (dt.hour * 60 + dt.minute) // SLOT_MIN
    vals = prof[metric].get((dt.weekday(), slot))
    if not vals or len(vals) < 2:          # need 2+ same-weekdays to trust weekday pattern
        vals = prof[metric].get((None, slot))
    if not vals:
        return None
    sd = statistics.pstdev(vals) if len(vals) > 1 else None
    return sum(vals) / len(vals), sd


def trend_slope(points):
    """Least-squares slope (units/minute) over (t_seconds, value) points."""
    pts = [(t, v) for t, v in points if v is not None]
    if len(pts) < 4 or pts[-1][0] - pts[0][0] < 600:
        return 0.0
    n = len(pts)
    mt = sum(t for t, _ in pts) / n
    mv = sum(v for _, v in pts) / n
    den = sum((t - mt) ** 2 for t, _ in pts)
    if den == 0:
        return 0.0
    return sum((t - mt) * (v - mv) for t, v in pts) / den * 60


def forecast(cid, horizon_h=6, back_h=24):
    """Forecast wait, treat, total and queue in 15-min steps from the actual time now.

    Fresh data while open: start from the latest reading and pull toward the typical value
    for that weekday and time (today's gap from typical fades over ~90 min). With no
    history yet, fall back to a damped recent trend.
    Data older than STALE_MIN, or the centre is closed: the latest reading says nothing
    about later, so use the typical pattern only.
    Closed hours get no forecast, and the best time is only ever an open time.
    """
    now = time.time()
    now_dt = datetime.fromtimestamp(now, TZ)
    ctype = centre_type(cid)
    info = opening_info(ctype, now_dt)
    base = {"now": now, "hours": info["hours"], "open": info["open"],
            "opens_at": info["opens_at"], "closes_at": info["closes_at"],
            "closed": closed_spans(ctype, now - back_h * 3600, now + horizon_h * 3600)}
    with db() as c:
        last = c.execute("SELECT MAX(source_ts) FROM readings WHERE centre_id=?",
                         (cid,)).fetchone()[0]
        if last is None:
            return {**base, "method": "none", "points": [], "best": None, "history_days": 0,
                    "stale": True, "last_ts": None}
        recent = c.execute(
            "SELECT source_ts, wait_min, treat_min, queue FROM readings "
            "WHERE centre_id=? AND source_ts>=? ORDER BY source_ts",
            (cid, last - 45 * 60)).fetchall()
    cur = recent[-1]
    stale = now - cur[0] > STALE_MIN * 60
    use_current = not stale and info["open"]
    prof = profile(cid, ctype)
    metrics = {"wait": 1, "treat": 2, "queue": 3}
    current = {m: (cur[i] if use_current else None) for m, i in metrics.items()}
    slopes = {m: trend_slope([(r[0], r[i]) for r in recent]) for m, i in metrics.items()}
    anchor_dt = datetime.fromtimestamp(cur[0], TZ) if use_current else now_dt

    start = now_dt.replace(second=0, microsecond=0)
    start += timedelta(minutes=SLOT_MIN - start.minute % SLOT_MIN)
    steps = int(horizon_h * 60 / SLOT_MIN)
    used_pattern = False
    out = []
    if use_current:
        out.append({"t": cur[0], **current, "open": True, "current": True,
                    "total": (current["wait"] or 0) + (current["treat"] or 0), "lo": {}, "hi": {}})
    for i in range(steps):
        dt = start + timedelta(minutes=SLOT_MIN * i)
        pt = {"t": dt.timestamp(), "open": is_open(ctype, dt), "lo": {}, "hi": {}}
        h = (dt - anchor_dt).total_seconds() / 60       # minutes ahead
        w = math.exp(-h / DECAY_MIN)                    # weight on "now"
        for m in metrics:
            pt[m] = None
            if not pt["open"]:
                continue
            v0 = current[m]
            b_t = baseline(prof, m, dt)
            if v0 is None:                              # pattern only
                if not b_t:
                    continue
                used_pattern = True
                f = b_t[0]
                spread = b_t[1] if b_t[1] else max(f, 5) * 0.25
            else:
                # damped trend: approaches slope * 30 min, never runs away
                trend_now = v0 + slopes[m] * 30 * (1 - math.exp(-h / 30))
                b_0 = baseline(prof, m, anchor_dt)
                if b_t and b_0:
                    used_pattern = True
                    f = b_t[0] + (v0 - b_0[0]) * w
                elif b_t:
                    used_pattern = True
                    f = w * trend_now + (1 - w) * b_t[0]
                else:
                    f = trend_now
                # likely range: day-to-day spread of the pattern, else grows with horizon
                sd = b_t[1] if b_t and b_t[1] else None
                spread = (sd * math.sqrt(1 - w * w)) if sd else max(f, 5) * 0.12 * math.sqrt(max(h, 0) / 60)
            f = max(0.0, f)
            pt[m] = round(f, 2)
            pt["lo"][m] = round(max(0.0, f - spread), 2)
            pt["hi"][m] = round(f + spread, 2)
        if pt["wait"] is not None and pt["treat"] is not None:
            pt["total"] = round(pt["wait"] + pt["treat"], 2)
            pt["lo"]["total"] = round(pt["lo"]["wait"] + pt["lo"]["treat"], 2)
            pt["hi"]["total"] = round(pt["hi"]["wait"] + pt["hi"]["treat"], 2)
        else:
            pt["total"] = None
        out.append(pt)
    for pt in out:
        pt["per_person"] = per_person(pt.get("wait"), pt.get("queue"))
        pt["per_hour"], pt["in_treatment"] = staffing(pt.get("queue"), pt.get("wait"), pt.get("treat"))
    best = min((p for p in out if not p.get("current") and p["open"] and p.get("total") is not None),
               key=lambda p: p["total"], default=None)
    method = "pattern" if used_pattern else ("trend" if any(p.get("total") for p in out) else "none")
    return {**base, "method": method, "history_days": len(prof["days"]),
            "points": out, "best": best, "stale": stale, "last_ts": cur[0]}


def day_profile(cid, dow=None):
    """Average by hour of day (one value per past day per hour, then averaged)."""
    ctype = centre_type(cid)
    since = time.time() - PROFILE_DAYS * 86400
    with db() as c:
        rows = c.execute(
            "SELECT source_ts, wait_min, treat_min, queue FROM readings "
            "WHERE centre_id=? AND source_ts>=?", (cid, since)).fetchall()
    daily = {}
    for ts, w, tr, q in rows:
        d = datetime.fromtimestamp(ts, TZ)
        if (dow is not None and d.weekday() != dow) or not is_open(ctype, d):
            continue
        acc = daily.setdefault((d.date(), d.hour), [[], [], []])
        for lst, v in zip(acc, (w, tr, q)):
            if v is not None:
                lst.append(v)
    hours = {h: {"wait": [], "treat": [], "queue": [], "per_person": []} for h in range(24)}
    for (_day, hr), (ws, trs, qs) in daily.items():
        mw = sum(ws) / len(ws) if ws else None
        mq = sum(qs) / len(qs) if qs else None
        if mw is not None:
            hours[hr]["wait"].append(mw)
        if trs:
            hours[hr]["treat"].append(sum(trs) / len(trs))
        if mq is not None:
            hours[hr]["queue"].append(mq)
        pp = per_person(mw, mq)
        if pp is not None:
            hours[hr]["per_person"].append(pp)
    avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
    out = []
    for h in range(24):
        a = {k: avg(v) for k, v in hours[h].items()}
        a["per_hour"], a["in_treatment"] = staffing(a["queue"], a["wait"], a["treat"])
        out.append({"hour": h, **a, "n": len(hours[h]["wait"])})
    return {"dow": dow, "days": len({d for d, _ in daily}), "hours": out,
            "open_hours": OPEN_HOURS.get(ctype)}


def latest_all():
    with db() as c:
        rows = c.execute("""
            SELECT r.*, c.name, c.type FROM readings r JOIN centres c ON c.id = r.centre_id
            WHERE r.source_ts = (SELECT MAX(source_ts) FROM readings WHERE centre_id = r.centre_id)
            ORDER BY c.type DESC, c.name""").fetchall()
        first = c.execute("SELECT MIN(source_ts), COUNT(*) FROM readings").fetchone()
        smooth = {r["centre_id"]: staffing(*c.execute(
            "SELECT AVG(queue), AVG(wait_min), AVG(treat_min) FROM readings "
            "WHERE centre_id=? AND source_ts>?", (r["centre_id"], r["source_ts"] - SMOOTH_MIN * 60)
        ).fetchone()) for r in rows}
    now = time.time()
    now_dt = datetime.fromtimestamp(now, TZ)
    info = {r["centre_id"]: opening_info(r["type"], now_dt) for r in rows}
    return {"centres": [{"id": r["centre_id"], "name": r["name"], "type": r["type"],
                         "open": info[r["centre_id"]]["open"],
                         "opens_at": info[r["centre_id"]]["opens_at"],
                         "closes_at": info[r["centre_id"]]["closes_at"],
                         "stale": now - r["source_ts"] > STALE_MIN * 60,
                         "t": r["source_ts"], "wait": r["wait_min"], "treat": r["treat_min"],
                         "total": r["total_min"], "queue": r["queue"],
                         "per_person": per_person(r["wait_min"], r["queue"]),
                         "per_hour": smooth[r["centre_id"]][0],
                         "in_treatment": smooth[r["centre_id"]][1]} for r in rows],
            "history_since": first[0], "readings": first[1],
            "status": {**status, "server_time": time.time()}}


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                body = (STATIC / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/favicon.svg":
                body = (STATIC / "favicon.svg").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/latest":
                self.send_json(latest_all())
            elif u.path == "/api/history":
                self.send_json(history(q["centre"], float(q.get("hours", 24))))
            elif u.path == "/api/forecast":
                self.send_json(forecast(q["centre"], float(q.get("hours", 6)), float(q.get("back", 24))))
            elif u.path == "/api/profile":
                dow = q.get("dow")
                self.send_json(day_profile(q["centre"], int(dow) if dow not in (None, "") else None))
            else:
                self.send_json({"error": "not found"}, 404)
        except KeyError as ex:
            self.send_json({"error": f"missing parameter {ex}"}, 400)
        except Exception as ex:
            self.send_json({"error": str(ex)}, 500)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8050)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    init_db()
    threading.Thread(target=poller, daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Wait-time watcher on http://localhost:{args.port}  (db: {DB_PATH})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
