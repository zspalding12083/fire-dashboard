"""National Weather Service warnings, and how a department's calls compare on warning days.

The warnings come from the Iowa Environmental Mesonet's archive (Iowa State University), which lists
every watch, warning and advisory by UGC: a county (NYC111) or a public forecast zone (NYZ064). Flood
and thunderstorm warnings are issued by county, wind, winter and heat ones by zone, so a department
gets the events of both: the county in its NERIS id and the zone its headquarters is in. Watches are
not kept. The first run for a UGC reads from SINCE on; later ones re-read the last REREAD_DAYS days.

Calls by day come from the state's NERIS incidents (2026 on) and nfirs_day (nfirs.py).
"""
import calendar
import datetime as dt
import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from . import geo, sources

SINCE = 2014          # New York's NFIRS files have every kind of call from this year on
REREAD_DAYS = 120
WORKERS = 4           # parallel requests; keep it polite
LAG_DAYS = 60         # NERIS publishes incidents about this late
MIN_DAYS, MIN_EXPECTED = 10, 5   # fewer warning days or expected calls than this: no "times usual"
THIN_MONTH = 0.25     # a month with under this share of the department's typical month is taken as unreported
BUSY = 8              # busiest days listed

KINDS = {   # NWS phenomena codes; anything else (fog, frost and freeze, red flag, marine ...) is left out
    "Heat and cold": ("HT", "EH", "XH", "WC", "EC", "CW"),
    "Wind and thunderstorm": ("HW", "WI", "SV", "TO", "TR", "HU", "TI", "HI", "EW"),
    "Flood": ("FF", "FA", "FL", "CF", "SS"),
    "Winter storm": ("WS", "WW", "IS", "BZ", "LE", "ZR", "SQ", "HS", "SN", "SB", "BS", "IP", "LB"),
}
KIND_OF = {p: k for k, ps in KINDS.items() for p in ps}


# ---------- loading ----------
def _utc(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def event_rows(ugc, events, tz):
    """wx_event rows from the archive's events: warnings and advisories of the KINDS, one row per event
    (an event listed more than once is joined), with its days in local time."""
    got = {}
    for e in events:
        kind = KIND_OF.get(e.get("phenomena"))
        if not kind or e.get("significance") not in ("W", "Y") or not e.get("issue") or not e.get("expire"):
            continue
        a, b = _utc(e["issue"]).astimezone(tz), _utc(e["expire"]).astimezone(tz)
        k = e["url"]
        if k in got:
            a, b = min(a, got[k][0]), max(b, got[k][1])
        got[k] = (a, b, kind, e["significance"], e["name"])
    return [(ugc, k, kind, sig, name, a.date().isoformat(), max(a, b).date().isoformat())
            for k, (a, b, kind, sig, name) in got.items()]


def refresh(db, states, log=print, today=None):
    """Bring the warnings of every department's county and zone up to date."""
    from . import store
    today = today or dt.date.today()
    ok = True
    for st in states:
        depts = db.execute("SELECT neris_id, county, lon, lat, time_zone FROM departments WHERE state=?", (st,)).fetchall()
        if not depts:
            continue
        log(f"{st}: fetching weather zones ...")
        try:
            where = geo.Locator(sources.weather_zones(st))
            rows = [(d["neris_id"], f"{st}C{d['county'][2:]}", where.find(d["lon"], d["lat"]), st) for d in depts]
            with db:
                db.execute("DELETE FROM dept_wx WHERE state=?", (st,))
                db.executemany("INSERT OR REPLACE INTO dept_wx VALUES (?,?,?,?)", rows)
        except Exception as e:   # noqa: BLE001 - the zones found last time are kept
            log(f"  weather zones skipped: {e}")
            ok = False
        tz_of = {d["neris_id"]: d["time_zone"] for d in depts}
        tz = {}
        for r in db.execute("SELECT neris_id, county, zone FROM dept_wx WHERE state=?", (st,)):
            for u in (r["county"], r["zone"]):
                if u:
                    tz.setdefault(u, store.zone(tz_of.get(r["neris_id"])))
        done = {r["ugc"]: r["through"] for r in db.execute("SELECT ugc, through FROM wx_ugc")}

        def since(u):
            first = dt.date(SINCE, 1, 1)
            return max(first, dt.date.fromisoformat(done[u]) - dt.timedelta(REREAD_DAYS)) if u in done else first

        def get(u):
            try:
                return u, sources.weather_events(u, since(u), today + dt.timedelta(1)), None
            except Exception as e:   # noqa: BLE001 - this area is tried again next time
                return u, None, e
        log(f"{st}: fetching weather warnings for {len(tz)} counties and zones ...")
        n = failed = 0
        with ThreadPoolExecutor(WORKERS) as ex:
            for u, events, err in ex.map(get, sorted(tz)):
                if err:
                    failed += 1
                    log(f"  {u} skipped: {err}")
                    continue
                rows = event_rows(u, events, tz[u])
                with db:
                    # drop what is being replaced; an event from the first day itself is overwritten by its key
                    db.execute("DELETE FROM wx_event WHERE ugc=? AND first > ?", (u, since(u).isoformat()))
                    db.executemany("INSERT OR REPLACE INTO wx_event VALUES (?,?,?,?,?,?,?)", rows)
                    db.execute("INSERT OR REPLACE INTO wx_ugc VALUES (?,?,?)", (u, st, today.isoformat()))
                n += len(rows)
        log(f"  {n} warnings and advisories" + (f", {failed} areas failed" if failed else ""))
        ok = ok and not failed
    with db:   # the server's cache notices this
        db.execute("INSERT OR REPLACE INTO fcc_meta VALUES ('weather_time', ?)", (store._now(),))
    return ok


# ---------- one department ----------
def compare(days, calls, hit):
    """{days, calls, expected} for the days in `hit`, each measured against the other days of its month.
    A month with no such day, or nothing but such days, has nothing to compare and is left out."""
    months = defaultdict(lambda: ([], []))
    for d in days:
        months[d[:7]][d in hit].append(calls.get(d, 0))
    n = got = 0
    expected = 0.0
    for other, on in months.values():
        if other and on:
            n += len(on)
            got += sum(on)
            expected += len(on) * sum(other) / len(other)
    return {"days": n, "calls": got, "expected": round(expected, 1),
            "times": round(got / expected, 2) if n >= MIN_DAYS and expected >= MIN_EXPECTED else None}


def _days_of(month):
    y, m = int(month[:4]), int(month[5:7])
    return [f"{month}-{i:02d}" for i in range(1, calendar.monthrange(y, m)[1] + 1)]


def last_full_month(latest, today):
    """The last month whose calls NERIS has had time to publish in full, no later than `latest`."""
    cut = today - dt.timedelta(LAG_DAYS)
    full = cut if cut.day == calendar.monthrange(cut.year, cut.month)[1] else cut.replace(day=1) - dt.timedelta(1)
    return min(latest, full.strftime("%Y-%m"))


def department(db, dept, year, latest, neris_days, names, label, today=None):
    """The weather section's numbers for one department, or None without any warnings loaded.
    neris_days: {day: Counter(type)} from NERIS; names: NFIRS type code -> name; label: NERIS type -> name."""
    today = today or dt.date.today()
    area = db.execute("SELECT county, zone FROM dept_wx WHERE neris_id=?", (dept["neris_id"],)).fetchone()
    if not area:
        return None
    ugcs = [u for u in (area["county"], area["zone"]) if u]
    marks = ",".join("?" * len(ugcs))
    through = [r[0] for r in db.execute(f"SELECT through FROM wx_ugc WHERE ugc IN ({marks})", ugcs)]
    if len(through) < len(ugcs):
        return None   # half the warnings would read as fewer warnings
    events = {}
    for r in db.execute(f"SELECT * FROM wx_event WHERE ugc IN ({marks})", ugcs):
        o = events.get(r["vkey"])
        events[r["vkey"]] = (r["kind"], r["sig"], r["name"], min(r["first"], o[3]) if o else r["first"],
                             max(r["last"], o[4]) if o else r["last"])

    calls, types = {}, {}
    for r in db.execute("SELECT day, n, types FROM nfirs_day WHERE state=? AND fdid=? AND day < ?",
                        (dept["state"], dept["nfirs_fdid"], "2026")):
        calls[r["day"]] = r["n"]
        if r["types"]:
            types[r["day"]] = [[names.get(c) or f"Type {c}", n] for c, n in json.loads(r["types"])]
    end = last_full_month(latest, today)
    for day, c in neris_days.items():
        if "2026" <= day and day[:7] <= end:
            calls[day] = sum(c.values())
            types[day] = [[label(t), n] for t, n in c.most_common(2)]
    by_month = Counter()
    for day, n in calls.items():
        by_month[day[:7]] += n
    if not by_month:
        months = []
    else:
        a, b = min(by_month), end if max(by_month) >= "2026" else max(by_month)
        years = {m[:4] for m in by_month}
        months = [f"{y}-{m:02d}" for y in range(int(a[:4]), int(b[:4]) + 1) for m in range(1, 13)
                  if str(y) in years and f"{y}-{m:02d}" <= b]
    typical = sorted(by_month.values())[len(by_month) // 2] if by_month else 0
    kept = [m for m in months if by_month[m] and by_month[m] >= THIN_MONTH * typical]
    days = [d for m in kept for d in _days_of(m)]

    on, also = defaultdict(set), defaultdict(set)   # day -> {(kind, name)}: warnings, advisories
    issued = defaultdict(Counter)
    for kind, sig, name, first, last in events.values():
        if sig == "W":
            issued[first[:7]][kind] += 1
        d, stop = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
        stop = min(stop, d + dt.timedelta(30))   # a river can stay in flood for months
        while d <= stop:
            (on if sig == "W" else also)[d.isoformat()].add((kind, name))
            d += dt.timedelta(1)

    def busiest(prefix=""):
        top = sorted((d for d in days if d.startswith(prefix) and calls.get(d, 0) >= 2), key=lambda d: (-calls[d], d))[:BUSY]
        return [{"day": d, "calls": calls[d], "warnings": sorted({n for _, n in on[d]}) if d in on else [],
                 "advisories": sorted({n for _, n in also[d]}) if d in also else [],
                 "types": types.get(d, [])[:2]} for d in top]
    hit = {d for d in days if d in on}
    years = sorted({m[:4] for m in kept})
    ranked = sorted(hit, key=lambda d: (-calls.get(d, 0), d))
    rest = compare([d for d in days if d not in ranked[:10]], calls, set(ranked[10:]))
    return {
        "kinds": list(KINDS), "area": {"county": area["county"], "zone": area["zone"]},
        "warnings_through": min(through), "calls_through": months[-1] if months else None,
        "neris_year": str(year), "years": years,
        "months": {m: by_month.get(m, 0) for m in months}, "left_out": [m for m in months if m not in kept],
        "warnings": {m: dict(c) for m, c in sorted(issued.items())},
        "compare": {"all": compare(days, calls, hit),
                    **{y: compare([d for d in days if d[:4] == y], calls, hit) for y in years}},
        "without_top": rest["times"], "quiet_days": sum(1 for d in hit if not calls.get(d)), "warning_days": len(hit),
        "by_kind": [{"kind": k, **compare(days, calls, {d for d in hit if any(x == k for x, _ in on[d])})} for k in KINDS],
        "busiest": {"all": busiest(), **{y: busiest(y) for y in years}},
    }
