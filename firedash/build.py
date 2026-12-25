"""Turn the SQLite tables into the JSON the page draws: state, county, town and department views,
the search index and the list of states."""
import json
import sqlite3
import math
import re
from collections import Counter, defaultdict

from . import geo, store, weather
from .nfirs import CATS as NFIRS_CATS, PREFIX_41 as NFIRS_PREFIX_41
from .store import STATE_NAMES, STATES, county_name, id_range, inc_table

TYPE_LABELS = {
    "MEDICAL": "Medical", "PUBSERV": "Public service", "NOEMERG": "No emergency / false alarm",
    "HAZSIT": "Hazardous situation", "FIRE": "Fire", "RESCUE": "Rescue", "LAWENFORCE": "Law enforcement",
}
DEPT_TYPES = {"CAREER": "Career", "VOLUNTEER": "Volunteer", "COMBINATION": "Combination"}
AID = {"NEITHER": "No mutual aid", "GIVEN": "Aid given", "RECEIVED": "Aid received", "BOTH": "Given and received"}
REPORTING_SHARE = 0.8   # "Reporting" = incidents in at least 80% of the months so far this year

# Station entries that are not buildings: placeholders some departments add to their NERIS profile
PLACEHOLDER = re.compile(r"non[\s-]*dispatch|mutual\s*aid|placeholder|\btest\b|unknown|^n/?a$|out of (county|district)",
                         re.I)
_WORDS = {"ems": "EMS", "co": "CO", "mvc": "MVC", "nonmed": "non-medical", "nonchem": "non-chemical",
          "elec": "electrical", "malfunc": "malfunction", "detatched": "detached", "hazmat": "hazmat",
          "cpr": "CPR", "aed": "AED", "ppv": "PPV", "rit": "RIT", "fd": "FD", "lp": "LP", "atv": "ATV",
          "bls": "BLS", "als": "ALS", "amb": "ambulance", "struct": "structure", "trans": "transport",
          "wui": "WUI", "hazsit": "hazardous situation", "pubserv": "public service", "noemerg": "no emergency"}
_INC = re.compile(r",?\s+(inc\.?|incorporated)$", re.I)
_TAIL = re.compile(r"\s+(volunteer\s+)?fire\s+(department|dept\.?|company|co\.?|corporation|district|protection district)$", re.I)
_FDNUM = re.compile(r"\s+fire\s+district\s+(no\.?\s*)?(\d+)", re.I)


def human(code):
    """FIRE_ALARM -> 'Fire alarm'."""
    if not code:
        return "Not recorded"
    code = code.split("||")[-1]   # hierarchical codes: keep the most specific part
    words = [_WORDS.get(w, w) for w in code.strip().lower().split("_") if w]
    s = " ".join(words)
    return s[:1].upper() + s[1:]


def type_label(type_1):
    parts = (type_1 or "").split("||")
    top = TYPE_LABELS.get(parts[0], human(parts[0]))
    return (human(parts[-1]) if len(parts) > 1 else top + " (general)"), top


def short_name(name):
    """'Kingston Fire Department' -> 'Kingston' for chart labels (full name stays in tooltips and tables).
    Numbered companies keep their number: 'Ulster Hose Company 5' stays, 'X Fire District 1' -> 'X FD 1'."""
    def one(x):
        x = _INC.sub("", x.strip())
        x = _TAIL.sub("", x)
        return _FDNUM.sub(lambda m: " FD " + m.group(2), x).strip()
    s = re.sub(r"\(([^)]*)\)", lambda m: "(" + one(m.group(1)) + ")", one(name or ""))
    return s or name


def _addr_key(a):
    return re.sub(r"[^a-z0-9]", "", (a or "").lower())


# A station entry some departments keep to record calls 911 never dispatched (ones they went to
# check on their own). Real use, but not a building, so it isn't counted as a station.
LOG_ONLY = re.compile(r"non[\s-]*dispatch|self[\s-]*(initiated|dispatch)", re.I)


RECENT_MAX = 500   # newest calls sent for a department page; the page shows 10 to all of these


def is_placeholder(station):
    name, addr = station["station_name"] or "", (station["address"] or "").strip()
    return bool(PLACEHOLDER.search(name)) or bool(re.fullmatch(r"\d{5}(-\d{4})?", addr))


def station_summary(stations, units_by_station):
    """Per-department station counts that ignore placeholders and duplicate entries for one building."""
    out = defaultdict(lambda: {"listed": 0, "with_apparatus": 0, "units": 0, "raw": 0, "_addrs": set()})
    for s in stations:
        d = out[s["department_neris_id"]]
        d["raw"] += 1
        n_units = units_by_station.get(s["neris_id"], 0) or (s["unit_count"] or 0)
        d["units"] += n_units
        if n_units > 0:
            d["with_apparatus"] += 1
        if is_placeholder(s):
            continue
        k = _addr_key(s["address"])
        if k and k in d["_addrs"]:
            continue
        d["_addrs"].add(k)
        d["listed"] += 1
    for d in out.values():
        d.pop("_addrs")
    return out


class View:
    """Shared helpers over one database connection, for one state."""

    def __init__(self, db, state):
        self.db, self.state = db, state
        self.lo, self.hi = id_range(state)

    def q(self, sql, *a):
        return [dict(r) for r in self.db.execute(sql, a)]

    def meta(self):
        st = self.state
        last_ok = self.q("SELECT finished FROM refresh_log WHERE ok=1 AND state=? AND message='ok' "
                         "ORDER BY id DESC LIMIT 1", st)
        last_try = self.q("SELECT finished, ok, message FROM refresh_log WHERE state=? "
                          "AND (message='ok' OR ok=0) AND message NOT LIKE 'NFIRS%' ORDER BY id DESC LIMIT 1", st)
        ls = self.q("SELECT status, message FROM loaded_states WHERE state=?", st)
        m = {"refreshed": last_ok[0]["finished"] if last_ok else None,
             "last_attempt": last_try[0] if last_try else None, "state": st, "state_name": STATE_NAMES[st],
             "status": ls[0]["status"] if ls else None}
        latest = self.q("SELECT max(month) m FROM dept_month WHERE neris_id_dept >= ? AND neris_id_dept < ?",
                        self.lo, self.hi)[0]["m"]
        if latest:
            year = latest[:4]
            months = [f"{year}-{i:02d}" for i in range(1, int(latest[5:7]) + 1)]
            m.update(year=int(year), months=months,
                     reporting_threshold=max(1, math.ceil(REPORTING_SHARE * len(months))))
        return m

    def dept_activity(self, year, where="", *args):
        """neris_id -> {incidents, months} for the year."""
        out = defaultdict(lambda: {"incidents": 0, "months": 0})
        for r in self.q(f"""SELECT neris_id_dept id, month, sum(n) n FROM dept_month
                            WHERE neris_id_dept >= ? AND neris_id_dept < ? AND substr(month,1,4)=? {where}
                            GROUP BY 1,2""", self.lo, self.hi, str(year), *args):
            out[r["id"]]["incidents"] += r["n"]
            out[r["id"]]["months"] += 1
        return out

    def status(self, act, threshold):
        return "None" if act["incidents"] == 0 else ("Reporting" if act["months"] >= threshold else "Partial")

    def stations(self, where="", *args):
        units = {r["station_neris_id"]: r["n"] for r in self.q(
            f"SELECT station_neris_id, count(*) n FROM units WHERE department_neris_id >= ? "
            f"AND department_neris_id < ? {where} GROUP BY 1", self.lo, self.hi, *args)}
        return station_summary(self.q(f"SELECT * FROM stations WHERE department_neris_id >= ? "
                                      f"AND department_neris_id < ? {where}", self.lo, self.hi, *args), units)

    def has_incidents(self):
        return bool(self.q("SELECT 1 FROM sqlite_master WHERE name=?", inc_table(self.state)))


def _cat_label(t):
    return TYPE_LABELS.get(t, human(t))


def _types(v, where, *args):
    return [{"category": _cat_label(r["t"]), "incidents": r["n"]} for r in v.q(
        f"SELECT type_top t, sum(n) n FROM dept_month WHERE neris_id_dept >= ? AND neris_id_dept < ? {where} "
        f"GROUP BY 1", v.lo, v.hi, *args)]


def _dept_rows(v, depts, year, thr):
    """Rows for a department table (county and town views)."""
    act = v.dept_activity(year)
    st = v.stations()
    last_call = {}
    if depts and v.has_incidents():
        ids = [d["neris_id"] for d in depts]
        q = ",".join("?" * len(ids))
        last_call = {r["d"]: r["last"] for r in v.q(
            f"SELECT neris_id_dept d, max(substr(call_local,1,10)) last FROM {inc_table(v.state)} "
            f"WHERE neris_id_dept IN ({q}) GROUP BY 1", *ids)}
    pop = {}
    if depts:
        ids = [d["neris_id"] for d in depts]
        try:
            pop = {r["neris_id"]: r["population"] for r in v.q(
                f"SELECT neris_id, population FROM dept_pop WHERE neris_id IN ({','.join('?' * len(ids))})", *ids)}
        except sqlite3.OperationalError:   # a database from before the Census step
            pop = {}
    out = []
    for d in depts:
        a = act.get(d["neris_id"], {"incidents": 0, "months": 0})
        s = st.get(d["neris_id"])
        out.append({
            "department": d["name"], "short": short_name(d["name"]), "neris_id": d["neris_id"],
            "nys_fdid": d["nys_fdid"], "nfirs_fdid": d["nfirs_fdid"],
            "type": DEPT_TYPES.get(d["department_type"], d["department_type"]),
            "city": d["city"], "fips": d["county"], "county": county_name(d["county"]),
            "stations_listed": s["listed"] if s else None,
            "stations_with_apparatus": s["with_apparatus"] if s and s["units"] else None,
            "station_entries": s["raw"] if s else 0, "units": s["units"] if s else 0,
            "volunteer_ff": d["firefighters_volunteer"], "career_ff": d["firefighters_career_ft"],
            "population_protected": d["population_protected"], "census_pop": pop.get(d["neris_id"]),
            "incidents": a["incidents"], "months_reported": a["months"],
            "last_call": last_call.get(d["neris_id"]), "status": v.status(a, thr),
        })
    return out


def _history(db, where, args):
    """NFIRS yearly totals by category (and average response minutes) over nfirs_year rows `m`
    joined to nfirs_fd `f`."""
    rows = db.execute(f"""SELECT m.year y, m.cat, sum(m.n) n, sum(m.resp_sum) rs, sum(m.resp_n) rn
                          FROM nfirs_year m LEFT JOIN nfirs_fd f ON f.state=m.state AND f.fdid=m.fdid
                          WHERE {where} GROUP BY 1,2 ORDER BY 1""", args).fetchall()
    if not rows:
        return None
    years = {}
    for r in rows:
        y = years.setdefault(r["y"], {"year": int(r["y"]), "incidents": 0, "by_cat": {}, "_rs": 0, "_rn": 0})
        y["incidents"] += r["n"]
        y["by_cat"][r["cat"]] = r["n"]
        y["_rs"] += r["rs"] or 0
        y["_rn"] += r["rn"] or 0
    fds = {r["y"]: r["n"] for r in db.execute(
        f"""SELECT m.year y, count(DISTINCT m.fdid) n FROM nfirs_year m
            LEFT JOIN nfirs_fd f ON f.state=m.state AND f.fdid=m.fdid WHERE {where} GROUP BY 1""", args)}
    # categories the state passed to NFIRS at all each year: a 0 outside them means "not reported"
    reported = {}
    for r in db.execute("SELECT year, cat FROM nfirs_year WHERE state=? GROUP BY 1, 2", (args[0],)):
        reported.setdefault(r["year"], []).append(r["cat"])
    out = []
    for k, y in sorted(years.items()):
        y["reported"] = sorted(reported.get(y["year"], []))
        y["avg_response"] = round(y["_rs"] / y["_rn"], 1) if y["_rn"] else None
        y["response_n"] = y["_rn"]   # calls with both times recorded
        y["departments"] = fds.get(k, 0)
        y.pop("_rs"), y.pop("_rn")
        out.append(y)
    return {"years": out, "categories": [c for c in NFIRS_CATS.values()]}


def state(db, st):
    if st not in STATES:
        return None
    v = View(db, st)
    meta = v.meta()
    out = {"meta": meta, "counties": [], "monthly": [], "types": [], "top_departments": [], "states": [],
           "history": None}
    out["states"] = v.q("SELECT * FROM states WHERE incidents > 0 ORDER BY incidents DESC")
    if "year" not in meta:
        return out
    year, thr = str(meta["year"]), meta["reporting_threshold"]
    act = v.dept_activity(year)
    depts = v.q("SELECT neris_id, name, county, department_type, firefighters_volunteer v, "
                "firefighters_career_ft c FROM departments WHERE state=?", st)
    sf = STATES[st][0]
    counties = {sf + f: {"fips": sf + f, "county": n, "departments": 0, "reporting": 0, "full": 0, "incidents": 0,
                         "volunteer_ff": 0, "career_ff": 0} for f, n in store.COUNTIES.get(sf, {}).items()}
    tops = []
    for d in depts:
        c = counties.get(d["county"])
        if c is None:   # a county code the Census list doesn't have
            c = counties.setdefault(d["county"], {"fips": d["county"], "county": f"County {d['county'][2:]}",
                                                  "departments": 0, "reporting": 0, "full": 0, "incidents": 0,
                                                  "volunteer_ff": 0, "career_ff": 0})
        a = act.get(d["neris_id"], {"incidents": 0, "months": 0})
        c["departments"] += 1
        c["incidents"] += a["incidents"]
        c["reporting"] += a["incidents"] > 0
        c["full"] += a["months"] >= thr
        c["volunteer_ff"] += d["v"] or 0
        c["career_ff"] += d["c"] or 0
        tops.append({"neris_id": d["neris_id"], "department": d["name"], "short": short_name(d["name"]),
                     "county": c["county"], "fips": d["county"], "incidents": a["incidents"],
                     "months_reported": a["months"], "status": v.status(a, thr)})
    out["counties"] = list(counties.values())
    out["top_departments"] = sorted(tops, key=lambda d: -d["incidents"])[:25]
    out["monthly"] = v.q("""SELECT month, type_top, sum(n) incidents FROM dept_month
                            WHERE neris_id_dept >= ? AND neris_id_dept < ? AND substr(month,1,4)=?
                            GROUP BY 1,2""", v.lo, v.hi, year)
    out["types"] = _types(v, "AND substr(month,1,4)=?", year)
    out["history"] = _history(db, "m.state=?", (st,))
    p20 = v.q("SELECT sum(population) p FROM muni_pop WHERE state=?", st)
    out["census"] = _census(v, "state", st, p20[0]["p"] if p20 else None)
    out["ff_hist"] = _ff_hist(v, "neris_id >= ? AND neris_id < ?", v.lo, v.hi)
    return out


def county(db, fips):
    st = store.BY_FIPS.get(fips[:2])
    name = county_name(fips) if st else None
    if not name:
        return None
    v = View(db, st)
    meta = v.meta()
    meta.update(fips=fips, county=name)
    out = {"meta": meta, "departments": [], "monthly": [], "types": [], "nys_only": [], "rank": None, "history": None}
    if "year" not in meta:
        return out
    year, thr = str(meta["year"]), meta["reporting_threshold"]
    lo = "FD" + fips
    hi = "FD" + f"{int(fips) + 1:05d}"      # index-friendly range instead of LIKE
    depts = v.q("SELECT * FROM departments WHERE county=? ORDER BY name", fips)
    out["departments"] = _dept_rows(v, depts, year, thr)
    out["psap"] = _psap_county(depts)
    out["radio"] = _county_radio(v, fips)
    try:   # 911 centers the FCC lists in this county
        out["psap_centers"] = [dict(r) for r in v.q("SELECT psap_id, name, city, change, modified FROM psap WHERE county=? ORDER BY name", fips)]
        out["psap_loaded"] = bool(v.q("SELECT 1 FROM psap LIMIT 1"))
    except sqlite3.OperationalError:
        out["psap_centers"], out["psap_loaded"] = [], False
    p20 = v.q("SELECT sum(population) p FROM muni_pop WHERE substr(geoid,1,5)=?", fips)
    out["census"] = _census(v, "county", fips, p20[0]["p"] if p20 else None)
    out["ff_hist"] = _ff_hist(v, "neris_id >= ? AND neris_id < ?", lo, hi)
    names = {d["neris_id"]: d["department"] for d in out["departments"]}
    out["monthly"] = [dict(r, department=names.get(r["neris_id"], r["neris_id"])) for r in v.q(
        """SELECT neris_id_dept neris_id, month, sum(n) incidents FROM dept_month
           WHERE neris_id_dept >= ? AND neris_id_dept < ? AND substr(month,1,4)=? GROUP BY 1,2""", lo, hi, year)]
    out["types"] = _types(v, "AND neris_id_dept >= ? AND neris_id_dept < ? AND substr(month,1,4)=?", lo, hi, year)
    if st == "NY":
        matched = {d["nys_fdid"] for d in out["departments"] if d["nys_fdid"]}
        out["nys_only"] = [r for r in v.q("SELECT fdid, name FROM nys_directory WHERE county=? ORDER BY name", fips)
                           if r["fdid"] not in matched]
    ranks = v.q("""SELECT substr(neris_id_dept,3,5) f, sum(n) n FROM dept_month
                   WHERE neris_id_dept >= ? AND neris_id_dept < ? AND substr(month,1,4)=?
                   GROUP BY 1 ORDER BY 2 DESC""", v.lo, v.hi, year)
    out["rank"] = next((i + 1 for i, r in enumerate(ranks) if r["f"] == fips), None)
    out["rank_of"] = len(store.COUNTIES.get(fips[:2], {}))
    # NFIRS: departments are placed by the county in their NFIRS header, or by the NERIS match
    out["history"] = _history(db, "m.state=? AND (f.county=? OR m.fdid IN (SELECT nfirs_fdid FROM departments "
                                  "WHERE county=? AND nfirs_fdid IS NOT NULL))", (st, fips[2:], fips))
    return out


def town(db, st, name):
    if st not in STATES or not name:
        return None
    v = View(db, st)
    meta = v.meta()
    meta.update(town=name)
    key = name.strip().upper()
    ids = {r["neris_id"] for r in v.q("SELECT neris_id FROM departments WHERE state=? AND upper(trim(city))=?", st, key)}
    via_station = {d: {"stations": names} for d, names in _stations_here(
        v, "s.department_neris_id >= ? AND s.department_neris_id < ? AND upper(trim(s.city))=?",
        (v.lo, v.hi, key)).items()}
    out = _place(db, v, st, meta, ids, via_station)
    if out:
        # the town(s) or cities this place name sits in, from where its departments are
        out["part_of"] = [dict(r) for r in v.q(
            "SELECT DISTINCT m.geoid, m.label FROM departments d JOIN municipalities m ON m.geoid=d.muni "
            "WHERE d.state=? AND upper(trim(d.city))=? ORDER BY m.label", st, key)]
    return out


def muni(db, geoid):
    """A town, city or township (Census county subdivision): departments located in it, and those
    with a station there."""
    st = store.BY_FIPS.get(geoid[:2])
    if not st:
        return None
    v = View(db, st)
    m = v.q("SELECT * FROM municipalities WHERE geoid=?", geoid)
    if not m:
        return None
    m = m[0]
    meta = v.meta()
    meta.update(town=m["label"], muni=geoid, county_fips=m["county"], county_name=county_name(m["county"]))
    try:   # 2020 Census people and housing units in the town
        p = v.q("SELECT population, housing_units FROM muni_pop WHERE geoid=?", geoid)
    except sqlite3.OperationalError:
        p = []
    if p:
        meta.update(population=p[0]["population"], housing_units=p[0]["housing_units"])
    meta["census"] = _census(v, "muni", geoid, p[0]["population"] if p else None)
    ids = {r["neris_id"] for r in v.q("SELECT neris_id FROM departments WHERE muni=?", geoid)}
    # departments based elsewhere whose own NERIS jurisdiction is partly here (land only); for those
    # without a jurisdiction boundary, a station here
    others = {r["neris_id"]: {"share": r["share"]} for r in v.q(
        "SELECT neris_id, share FROM dept_muni WHERE muni=? AND share >= ?", geoid, COVER_MIN)}
    for d, names in _stations_here(v, "s.muni=?", (geoid,), skip_bounded=True).items():
        others.setdefault(d, {"stations": names})
    via_station = others
    # named hamlets and villages in this town, with the departments whose district holds each
    hamlets = {}
    # (a hamlet with its own post office: every department with a real share of its ZIP area, largest first)
    for r in v.q("""SELECT p.gaz_id, p.name, d.neris_id, d.name dname, x.share, x.zip FROM places p
                    LEFT JOIN place_dept x ON x.gaz_id = p.gaz_id LEFT JOIN departments d ON d.neris_id = x.neris_id
                    WHERE p.muni=? ORDER BY p.name, x.share DESC, d.name""", geoid):
        h = hamlets.setdefault(r["gaz_id"], {"name": r["name"], "zip": None, "departments": []})
        if r["neris_id"]:
            h["zip"] = h["zip"] or r["zip"]
            h["departments"].append({"neris_id": r["neris_id"], "short": short_name(r["dname"]), "share": r["share"]})
    # how much of this town's land each department's district covers
    town_shares = {r["neris_id"]: r["town_share"] for r in v.q(
        "SELECT neris_id, town_share FROM dept_muni WHERE muni=? AND town_share IS NOT NULL", geoid)}
    out = _place(db, v, st, meta, ids, via_station, town_shares) or {"meta": meta, "departments": [], "history": None}
    out["hamlets"] = list(hamlets.values())
    return out


# a department "covers part of" a town when at least this share of its jurisdiction's land is there
COVER_MIN = 0.04
# about 250 m: closer than this, a unit-less station is taken to be another department's firehouse
NEAR_LAT, NEAR_LON = 0.00225, 0.003


def _stations_here(v, where, args, skip_bounded=False):
    """{department: [station names]} for the stations matching `where` (alias s).
    Some departments list firehouses they run mutual aid to, training sites, or a placeholder such as
    "County ERROR" as stations of their own. So: a station named as an error never counts; for a
    department that lists units, only its stations with units count; for one that lists none, a
    station counts unless it is on top of another department's station."""
    out = {}
    for r in v.q(f"""SELECT s.department_neris_id d, s.station_name name FROM stations s
                     WHERE {where} AND coalesce(s.station_name, '') NOT LIKE '%error%'
                     {"AND NOT EXISTS (SELECT 1 FROM dept_muni j WHERE j.neris_id = s.department_neris_id)" if skip_bounded else ""}
                     AND (coalesce(s.unit_count, 0) > 0 OR (
                       NOT EXISTS (SELECT 1 FROM stations u WHERE u.department_neris_id = s.department_neris_id
                                   AND u.unit_count > 0) AND NOT EXISTS (
                         SELECT 1 FROM stations o WHERE o.department_neris_id <> s.department_neris_id
                           AND s.lat IS NOT NULL AND o.lat BETWEEN s.lat - {NEAR_LAT} AND s.lat + {NEAR_LAT}
                           AND o.lon BETWEEN s.lon - {NEAR_LON} AND s.lon + {NEAR_LON})))""", *args):
        out.setdefault(r["d"], []).append(r["name"] or "unnamed station")
    return out


def _place(db, v, st, meta, ids, via_station, town_shares=None):
    allids = sorted(ids | set(via_station))
    if not allids:
        return None
    q = ",".join("?" * len(allids))
    depts = v.q(f"SELECT * FROM departments WHERE neris_id IN ({q}) ORDER BY name", *allids)
    out = {"meta": meta, "departments": [], "history": None}
    if "year" in meta:
        out["departments"] = _dept_rows(v, depts, str(meta["year"]), meta["reporting_threshold"])
        for d in out["departments"]:
            d["based_here"] = d["neris_id"] in ids
            o = via_station.get(d["neris_id"]) or {}
            if "share" in o:
                d["covers"] = o["share"]       # share of its jurisdiction's land that is here
            if town_shares and d["neris_id"] in town_shares:
                d["town_share"] = town_shares[d["neris_id"]]   # share of this town's land its district covers
            if not d["based_here"] and "stations" in o:
                d["stations_here"] = o["stations"]
    # NFIRS history of the departments based here (one with only a station here would add all its calls)
    fdids = sorted({d["nfirs_fdid"] for d in depts if d["nfirs_fdid"] and (d["neris_id"] in ids or not ids)})
    if fdids:
        out["history"] = _history(db, f"m.state=? AND m.fdid IN ({','.join('?' * len(fdids))})", (st, *fdids))
        if out["history"]:
            out["history"]["matched"] = len(fdids)
    return out


def search(db, st):
    """Everything the search box needs for one state, in one small response."""
    if st not in STATES:
        return None
    v = View(db, st)
    depts = v.q("""SELECT d.neris_id, d.name, d.city, d.county, m.label town FROM departments d
                   LEFT JOIN municipalities m ON m.geoid = d.muni WHERE d.state=? ORDER BY d.name""", st)
    towns = Counter()
    for d in depts:
        if d["city"]:
            towns[d["city"].strip().title()] += 1
    station_towns = {(r["city"] or "").strip().title() for r in v.q(
        "SELECT DISTINCT city FROM stations WHERE department_neris_id >= ? AND department_neris_id < ?", v.lo, v.hi)}
    for t in station_towns:
        if t and t not in towns:
            towns[t] = 0
    sf = STATES[st][0]
    return {
        "state": st, "state_name": STATE_NAMES[st],
        # [id, name, town by map location (else mailing city), county, mailing city]
        "departments": [[d["neris_id"], d["name"], d["town"] or (d["city"] or "").strip().title(),
                         county_name(d["county"]) or "", (d["city"] or "").strip().title()] for d in depts],
        "towns": sorted([t, n] for t, n in towns.items()),
        "munis": [[r["geoid"], r["label"], county_name(r["county"]) or "", r["n"]] for r in v.q(
            "SELECT m.geoid, m.label, m.county, count(d.neris_id) n FROM municipalities m "
            "JOIN departments d ON d.muni=m.geoid WHERE m.state=? GROUP BY 1 ORDER BY 2", st)],
        "counties": [[sf + f, n] for f, n in sorted(store.COUNTIES.get(sf, {}).items(), key=lambda x: x[1])],
        # named hamlets and villages: [name, municipality geoid, municipality label, covering departments]
        "hamlets": _hamlet_index(v, st),
    }


def _hamlet_index(v, st):
    rows = v.q("""SELECT p.gaz_id, p.name, p.muni, m.label, group_concat(d.name, '|') depts
                  FROM places p JOIN municipalities m ON m.geoid = p.muni
                  LEFT JOIN place_dept x ON x.gaz_id = p.gaz_id LEFT JOIN departments d ON d.neris_id = x.neris_id
                  WHERE p.state=? GROUP BY p.gaz_id ORDER BY p.name""", st)
    return [[r["name"], r["muni"], r["label"], ", ".join(sorted({short_name(n) for n in (r["depts"] or "").split("|") if n}))]
            for r in rows]


def states_list(db, nfirs_files=()):
    v = View(db, "NY")
    neris = {r["state"]: r for r in v.q("SELECT * FROM states")}
    ls = {r["state"]: r for r in v.q("SELECT * FROM loaded_states")}
    hist = {r["state"]: r for r in v.q("SELECT state, min(year) y0, max(year) y1 FROM nfirs_year GROUP BY 1")}
    out = []
    for s, (f, name) in STATES.items():
        n, l, h = neris.get(s, {}), ls.get(s, {}), hist.get(s)
        out.append({"state": s, "fips": f, "name": name, "departments": n.get("departments"), "incidents": n.get("incidents"),
                    "status": l.get("status"), "loaded": l.get("loaded"), "message": l.get("message"),
                    "history": f"{h['y0']}–{h['y1']}" if h else None})
    return {"states": out, "nfirs_files": list(nfirs_files)}


def _median(db, tbl, where, args):
    n = db.execute(f"SELECT count(duration) FROM {tbl} WHERE {where}", args).fetchone()[0]
    if not n:
        return None
    return db.execute(f"SELECT duration FROM {tbl} WHERE {where} AND duration IS NOT NULL "
                      f"ORDER BY duration LIMIT 1 OFFSET ?", (*args, n // 2)).fetchone()[0]


def _hist_scope(db, kind, key, name=None):
    """(state, where, args) selecting the NFIRS departments of a page, as its history uses them."""
    if kind == "state":
        return (key, "m.state=?", (key,)) if key in STATES else None
    st = store.BY_FIPS.get(key[2:4] if kind == "dept" else key[:2])
    if not st:
        return None
    if kind == "county":
        return st, ("m.state=? AND m.fdid IN (SELECT fdid FROM nfirs_fd WHERE state=? AND county=? UNION "
                    "SELECT nfirs_fdid FROM departments WHERE county=? AND nfirs_fdid IS NOT NULL)"), \
            (st, st, key[2:], key)
    if kind == "dept":
        rows = db.execute("SELECT nfirs_fdid FROM departments WHERE neris_id=?", (key,)).fetchall()
    elif kind == "muni":
        rows = db.execute("SELECT nfirs_fdid FROM departments WHERE muni=?", (key,)).fetchall()
    elif kind == "town":
        rows = db.execute("SELECT nfirs_fdid FROM departments WHERE state=? AND upper(trim(city))=?",
                          (st, (name or "").strip().upper())).fetchall()
    else:
        return None
    fdids = sorted({r[0] for r in rows if r[0]})
    if not fdids:
        return None
    return st, f"m.state=? AND m.fdid IN ({','.join('?' * len(fdids))})", (st, *fdids)


def history_year(db, kind, key, year, name=None):
    """One NFIRS year of a page, month by month by category, with its most common incident types."""
    scope = _hist_scope(db, kind, key, name)
    if not scope:
        return None
    st, where, args = scope
    rows = db.execute(f"""SELECT m.month, m.cat, sum(m.n) n, sum(m.resp_sum) rs, sum(m.resp_n) rn
                          FROM nfirs_month m WHERE {where} AND m.month >= ? AND m.month < ?
                          GROUP BY 1, 2 ORDER BY 1""", (*args, f"{year}-01", f"{year + 1}-01")).fetchall()
    if not rows:
        return None
    months = {}
    for r in rows:
        m = months.setdefault(r["month"], {"month": r["month"], "incidents": 0, "by_cat": {}, "_rs": 0, "_rn": 0})
        m["incidents"] += r["n"]
        m["by_cat"][r["cat"]] = r["n"]
        m["_rs"] += r["rs"] or 0
        m["_rn"] += r["rn"] or 0
    out = []
    for mo in (f"{year}-{i:02d}" for i in range(1, 13)):   # every month, so a missing month shows as empty
        m = months.get(mo, {"month": mo, "incidents": 0, "by_cat": {}, "_rs": 0, "_rn": 0})
        m["avg_response"] = round(m["_rs"] / m["_rn"], 1) if m["_rn"] else None
        m.pop("_rs"), m.pop("_rn")
        out.append(m)
    names = {r["code"]: r["descr"] for r in db.execute("SELECT code, descr FROM nfirs_codes WHERE field='INC_TYPE'")}
    types = []
    for r in db.execute(f"""SELECT m.inc_type, sum(m.n) n FROM nfirs_type m WHERE {where} AND m.year=?
                            GROUP BY 1 ORDER BY 2 DESC LIMIT 15""", (*args, year)):
        c = r["inc_type"]
        code = c[len(NFIRS_PREFIX_41):] if c and c.startswith(NFIRS_PREFIX_41) else c
        types.append({"code": code, "label": names.get(c) or (f"Type {code}" if c else "Not recorded"),
                      "category": NFIRS_CATS.get((code or "")[:1], "Other"), "n": r["n"]})
    reported = sorted(r["cat"] for r in db.execute(
        "SELECT DISTINCT cat FROM nfirs_year WHERE state=? AND year=?", (st, year)))
    return {"year": year, "months": out, "types": types, "reported": reported}


def dept_history(db, st, fdid):
    """A department's NFIRS history: yearly totals, months, and its most common incident types."""
    h = _history(db, "m.state=? AND m.fdid=?", (st, fdid))
    if not h:
        return None
    names = {r["code"]: r["descr"] for r in db.execute("SELECT code, descr FROM nfirs_codes WHERE field='INC_TYPE'")}
    h["months"] = [dict(r) for r in db.execute(
        "SELECT month, sum(n) n FROM nfirs_month WHERE state=? AND fdid=? GROUP BY 1 ORDER BY 1", (st, fdid))]
    def tcode(c):   # NFIRS 4.1 codes are stored as "41-<code>"
        return c[len(NFIRS_PREFIX_41):] if c and c.startswith(NFIRS_PREFIX_41) else c

    def tlabel(c):
        label = names.get(c) or (f"Type {tcode(c)}" if c else "Not recorded")
        return label + " (1980s–90s code)" if c and c.startswith(NFIRS_PREFIX_41) else label
    h["types"] = [{"code": tcode(r["inc_type"]), "label": tlabel(r["inc_type"]),
                   "category": NFIRS_CATS.get((tcode(r["inc_type"]) or "")[:1], "Other"), "n": r["n"]}
                  for r in db.execute("""SELECT inc_type, sum(n) n FROM nfirs_type WHERE state=? AND fdid=?
                                         GROUP BY 1 ORDER BY 2 DESC LIMIT 15""", (st, fdid))]
    fd = db.execute("SELECT * FROM nfirs_fd WHERE state=? AND fdid=?", (st, fdid)).fetchone()
    h["fd"] = dict(fd) if fd else {"fdid": fdid}
    return h


FCC_SERVICES = {"PW": "Public Safety Pool", "YW": "Public Safety Pool, trunked", "IG": "Industrial/Business Pool",
                "YG": "Industrial/Business Pool, trunked", "PA": "Public Safety 4.9 GHz",
                "GE": "Public Safety 800 MHz", "YE": "Public Safety 800 MHz, trunked",
                "GF": "Public Safety 800 MHz (NPSPAC)", "YF": "Public Safety 800 MHz (NPSPAC), trunked",
                "SG": "Public Safety 700 MHz", "SY": "Public Safety 700 MHz, trunked",
                "GB": "Business 800 MHz", "YB": "Business 800 MHz, trunked"}


def _has(v, table):
    return bool(v.q("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", table))


def _census(v, kind, key, y2020=None):
    """[{year, population}] by census year; 2020 from the 2020 blocks when the series lacks it."""
    try:
        rows = {r["year"]: r["population"] for r in v.q(
            "SELECT year, population FROM census_hist WHERE kind=? AND key=? ORDER BY year", kind, key)}
    except sqlite3.OperationalError:
        rows = {}
    if 2020 not in rows and y2020:
        rows[2020] = y2020
    return [{"year": y, "population": rows[y]} for y in sorted(rows)]


def _ff_hist(v, where, *args):
    """Firefighters as NERIS listed them, month by month (summed over the departments in `where`)."""
    try:
        return [dict(r) for r in v.q(f"""SELECT month, sum(volunteer) volunteer, sum(career_ft) career_ft,
                sum(career_pt) career_pt, count(*) departments FROM ff_hist WHERE {where}
                GROUP BY month ORDER BY month""", *args)]
    except sqlite3.OperationalError:
        return []


def _licenses(v, lic):
    """FCC license rows with their frequencies, as the page shows them."""
    from . import fcc
    out = []
    for L in lic:
        freqs = [{"mhz": f["mhz"], "class": f["class"], "watts": f["watts"], "emission": f["emission"],
                  "mode": fcc.mode(f["emission"])}
                 for f in v.q("SELECT * FROM fcc_freq WHERE usi=? ORDER BY mhz, class", L["usi"])]
        out.append({"usi": L["usi"], "call_sign": L["call_sign"], "name": L["name"], "service": L["service"],
                    "service_label": FCC_SERVICES.get(L["service"]), "grant": L["grant_date"],
                    "expire": L["expire_date"], "how": L["how"], "lat": L["lat"], "lon": L["lon"], "freqs": freqs})
    return out


def _fcc_time(v):
    when = v.q("SELECT value FROM fcc_meta WHERE key='file_time'")
    return float(when[0]["value"]) if when else None


def _radio(v, d):
    """FCC radio licenses matched to the department (fcc.py), with their frequencies, and when the
    FCC file was read."""
    try:
        v.q("SELECT 1 FROM dept_fcc LIMIT 1")
    except sqlite3.OperationalError:   # a database from before the FCC step
        return {"licenses": [], "file_time": None}
    lic = v.q("""SELECT l.*, x.how FROM dept_fcc x JOIN fcc_license l ON l.usi = x.usi
                 WHERE x.neris_id=? ORDER BY l.call_sign""", d["neris_id"])
    return {"licenses": _licenses(v, lic), "file_time": _fcc_time(v)}


def _county_radio(v, fips):
    """The county government's FCC licenses: the 911 / emergency ones first (fcc.py says which).
    loaded: False until the FCC file has been read with county licenses in mind."""
    try:
        lic = v.q("""SELECT l.*, x.kind how FROM county_fcc x JOIN fcc_license l ON l.usi = x.usi
                     WHERE x.fips=? ORDER BY x.kind='other', l.name, l.call_sign""", fips)
        loader = v.q("SELECT value FROM fcc_meta WHERE key='loader'")
    except sqlite3.OperationalError:
        return {"licenses": [], "file_time": None, "loaded": False}
    from . import fcc
    return {"licenses": _licenses(v, lic), "file_time": _fcc_time(v),
            "loaded": bool(loader) and loader[0]["value"] == fcc.LOADER}


# What departments tell NERIS about the 911 center that dispatches them (store.PSAP_FIELDS)
PSAP_LABELS = {
    "psap_type": ("911 center", {"PRIMARY": "Primary (answers the 911 call)", "SECONDARY": "Secondary (911 calls are transferred to it)"}),
    "psap_capability": ("911 system", {"NG911": "Next Generation 911 (NG911)", "LEGACY": "Legacy (E911)"}),
    "psap_discipline": ("Dispatches", {"MULTIPLE": "Several services (fire, EMS, police)", "SINGLE": "One service"}),
    "psap_jurisdiction": ("Serves", {"MULTIPLE": "Several jurisdictions", "SINGLE": "One jurisdiction"}),
    "protocol_fire": ("Fire call-taking protocol", {"APCO": "APCO", "PROQA": "ProQA (Priority Dispatch)", "IAED": "IAED (Priority Dispatch)", "OTHER": "Other"}),
    "protocol_med": ("Medical call-taking protocol", {"APCO": "APCO", "PROQA": "ProQA (Priority Dispatch)", "IAED": "IAED (Priority Dispatch)", "OTHER": "Other"}),
    "avl_usage": ("Vehicle tracking (AVL)", {"TRUE": "Used", "FALSE": "Not marked as used"}),
}


def _psap_label(k, val):
    return PSAP_LABELS[k][1].get(val) or human(val)


def _psap(d):
    """A department's own answers, in a fixed order: [{label, value}]."""
    try:
        got = json.loads(d["psap"] or "{}")
    except (IndexError, KeyError, ValueError):
        return []
    return [{"label": lab, "value": _psap_label(k, got[k])} for k, (lab, _) in PSAP_LABELS.items() if k in got]


def _psap_county(depts):
    """How a county's departments answered: [{label, counts: [{value, n}], blank}] and how many answered at all."""
    answers = []
    for d in depts:
        try:
            answers.append(json.loads(d["psap"] or "{}"))
        except (IndexError, KeyError, ValueError):
            answers.append({})
    fields = []
    for k, (lab, _) in PSAP_LABELS.items():
        c = Counter(a[k] for a in answers if k in a)
        fields.append({"label": lab, "counts": [{"value": _psap_label(k, x), "n": n} for x, n in c.most_common()],
                       "blank": len(answers) - sum(c.values())})
    # AVL is "false" unless a department ticks it, so it doesn't count as an answer
    return {"departments": len(depts), "answered": sum(1 for a in answers if set(a) - {"avl_usage"}), "fields": fields}


def _coverage(v, d):
    """Where a department is: its headquarters town, and the towns its own NERIS jurisdiction covers
    (share of the jurisdiction's land in each, rivers and lakes left out; slivers under 1% dropped)."""
    hq = v.q("SELECT geoid, label FROM municipalities WHERE geoid=?", d["muni"]) if d.get("muni") else []
    towns = v.q("""SELECT m.geoid, m.label, j.share, j.town_share FROM dept_muni j JOIN municipalities m ON m.geoid = j.muni
                   WHERE j.neris_id=? AND j.share >= 0.01 ORDER BY j.share DESC""", d["neris_id"])
    places = v.q("""SELECT p.name, p.muni, m.label town, x.share, x.zip FROM place_dept x JOIN places p ON p.gaz_id = x.gaz_id
                    LEFT JOIN municipalities m ON m.geoid = p.muni WHERE x.neris_id=? ORDER BY p.name""", d["neris_id"])
    try:
        p = v.q("SELECT population, housing_units FROM dept_pop WHERE neris_id=?", d["neris_id"])
    except sqlite3.OperationalError:
        p = []
    return {"hq": hq[0] if hq else None, "towns": towns, "min_share": COVER_MIN, "places": places,
            "census": p[0] if p else None}


MAP_ASPECT = 1.5      # the map is drawn 3:2 wide; the view is widened or heightened to that shape
MAP_DETAIL = 900      # outlines are simplified to about one map pixel at this width


COUNTY_TRIM = 0.95   # see _map: share of a district's land in its own county for it to be trimmed at the county line
MAP_ZOOM = 6          # the map zooms in up to this many times; roads are sent with detail for it


def _map_view(own, d, stations):
    """(view, box, k, tol) for a district map: the area shown (west, south, east, north), the area cut
    to (a little larger), the cosine of its latitude, and the simplifying tolerance in degrees."""
    if own:
        x0, y0, x1, y1 = own[0]["x0"], own[0]["y0"], own[0]["x1"], own[0]["y1"]
    else:   # no boundary drawn: frame the stations and the headquarters
        pts = [(s["lon"], s["lat"]) for s in stations if s["lon"] is not None and s["lat"] is not None and not s.get("placeholder")]
        if d["lon"] is not None and d["lat"] is not None:
            pts.append((d["lon"], d["lat"]))
        if not pts:
            return None
        x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
        y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
    k = math.cos(math.radians((y0 + y1) / 2))
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    h = max((y1 - y0) * 1.15, (x1 - x0) * k * 1.15 / MAP_ASPECT, 0.03)   # degrees of latitude shown; at least ~3 km
    view = [cx - h * MAP_ASPECT / k / 2, cy - h / 2, cx + h * MAP_ASPECT / k / 2, cy + h / 2]
    m = h * 0.1   # cut a little outside the view so cut edges stay out of sight
    box = (view[0] - m / k, view[1] - m, view[2] + m / k, view[3] + m)
    return view, box, k, h * MAP_ASPECT / MAP_DETAIL


def roads(db, neris_id):
    """Roads, railroads and detailed water for a department's district map, from Census TIGER (fetched
    and stored the first time an area is shown): {"roads": [[class, name, [line, ...]], ...],
    "rails": [line, ...], "water": [rings, ...], "missing": tiles that couldn't be fetched}. All of it
    is simplified for the map zoomed in MAP_ZOOM times."""
    st = store.BY_FIPS.get(neris_id[2:4])
    if not st:
        return None
    v = View(db, st)
    d = v.q("SELECT * FROM departments WHERE neris_id=?", neris_id)
    if not d or not _has(v, "shapes"):
        return None
    own = v.q("SELECT x0, y0, x1, y1 FROM shapes WHERE kind='dept' AND key=?", neris_id)
    stations = v.q("SELECT lon, lat FROM stations WHERE department_neris_id=?", neris_id)
    framed = _map_view(own, d[0], stations)
    if not framed:
        return None
    _, box, k, tol = framed
    tiles, missing = store.road_tiles(db, box)
    seen, groups, rails, water = set(), {}, [], []

    def crosses(pts):
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return not (max(xs) < box[0] or min(xs) > box[2] or max(ys) < box[1] or min(ys) > box[3])

    def rnd(line):
        return [[round(x, 5), round(y, 5)] for x, y in line]
    for tile in tiles:
        for oid, name, line in tile["rails"]:
            if ("r", oid, line[0][0], line[0][1]) not in seen and crosses(line):
                seen.add(("r", oid, line[0][0], line[0][1]))
                rails += [rnd(s) for s in geo.simplify([line], tol / MAP_ZOOM, lines=True)]
        for oid, rings in tile["water"]:   # one water area can cross several tiles: keep it once, cut to the map
            if ("w", oid) in seen:
                continue
            seen.add(("w", oid))
            cut = [rnd(r) for r in geo.simplify(geo.clip(rings, box), tol / MAP_ZOOM)]
            if cut:
                water.append(cut)
        for oid, cls, name, line in tile["roads"]:
            xs, ys = [p[0] for p in line], [p[1] for p in line]
            if (oid, line[0][0], line[0][1]) in seen or max(xs) < box[0] or min(xs) > box[2] or max(ys) < box[1] or min(ys) > box[3]:
                continue
            seen.add((oid, line[0][0], line[0][1]))
            for s in geo.simplify([line], tol / MAP_ZOOM, lines=True):
                groups.setdefault((cls, name or ""), []).append([[round(x, 5), round(y, 5)] for x, y in s])
    return {"roads": [[c, n, ls] for (c, n), ls in sorted(groups.items(), key=lambda g: -g[0][0])],
            "rails": rails, "water": water, "missing": missing}


def _map(v, d, stations):
    """What the department page's district map draws: the department's own NERIS jurisdiction, the
    neighbouring jurisdictions, town lines, larger water areas and named places, cut to the area shown
    and simplified to the map's scale. None before the first refresh that stores outlines."""
    if not _has(v, "shapes") or not v.q("SELECT 1 FROM shapes LIMIT 1"):
        return None
    own = v.q("SELECT rings, x0, y0, x1, y1 FROM shapes WHERE kind='dept' AND key=?", d["neris_id"])
    framed = _map_view(own, d, stations)
    if not framed:
        return None
    view, box, k, tol = framed

    def near(kind, extra=""):
        return v.q(f"""SELECT key, rings FROM shapes WHERE kind=? AND x0 <= ? AND x1 >= ? AND y0 <= ? AND y1 >= ? {extra}""",
                   kind, box[2], box[0], box[3], box[1])

    def fit(rings, t=tol, min_px=0):
        out = []
        for r in geo.simplify(geo.clip(json.loads(rings), box), t):
            b = geo.bbox([r])
            if (b[2] - b[0]) * k >= min_px * tol or b[3] - b[1] >= min_px * tol:
                out.append([[round(x, 5), round(y, 5)] for x, y in r])
        return out

    names = {r["neris_id"]: short_name(r["name"]) for r in v.q("SELECT neris_id, name FROM departments")}
    neighbors = []
    for r in near("dept"):
        if r["key"] == d["neris_id"]:
            continue
        rings = fit(r["rings"])
        if rings:
            neighbors.append({"id": r["key"], "short": names.get(r["key"]) or r["key"], "rings": rings})
    # A district drawn across a river into the next county (many drawings take in the whole river) is
    # trimmed at the county line, which runs down the middle: when at least COUNTY_TRIM of its land is in
    # its own county (the county is in its NERIS ID). One that really crosses a county line is left as drawn.
    ids = [d["neris_id"]] + [n["id"] for n in neighbors]
    home = {i: i[2:7] for i in ids}
    trim = set()
    if _has(v, "dept_muni"):
        q = ",".join("?" * len(ids))
        for r in v.q(f"""SELECT neris_id, sum(share) s FROM dept_muni WHERE neris_id IN ({q})
                         AND substr(muni, 1, 5) = substr(neris_id, 3, 5) GROUP BY neris_id""", *ids):
            if r["s"] >= COUNTY_TRIM:
                trim.add(r["neris_id"])
    counties = {}
    for f in {home[i] for i in trim}:
        c = v.q("SELECT rings FROM shapes WHERE kind='county' AND key=?", f)
        if c:
            counties[f] = fit(c[0]["rings"])
    for n in neighbors:
        n["clip"] = home[n["id"]] if n["id"] in trim and home[n["id"]] in counties else None
    towns = []
    labels = {r["geoid"]: r["label"] for r in v.q("SELECT geoid, label FROM municipalities")}
    for r in near("muni"):
        rings = fit(r["rings"])
        if rings:
            towns.append({"geoid": r["key"], "label": labels.get(r["key"], ""), "rings": rings})
    water = [w for w in (fit(r["rings"], tol * 2, 4) for r in near("water")) if w]   # coarser; specks left out
    places = v.q("""SELECT p.name, p.lon, p.lat FROM place_dept x JOIN places p ON p.gaz_id = x.gaz_id
                    WHERE x.neris_id=? ORDER BY p.name""", d["neris_id"]) if _has(v, "place_dept") else []
    own_clip = home[d["neris_id"]] if d["neris_id"] in trim and home[d["neris_id"]] in counties else None
    return {"view": [round(x, 5) for x in view], "district": fit(own[0]["rings"]) if own else None,
            "clip": own_clip, "counties": counties,
            "neighbors": neighbors, "towns": towns, "water": water,
            "places": [p for p in places if p["lon"] is not None and p["lat"] is not None]}


def _boundary_note(v, d):
    """Why the department's NERIS boundary isn't used as drawn, or None: {"kind": "corrected", "note"} or
    {"kind": "stray", "pieces": [{"km", "km2", "town"}]}."""
    if not _has(v, "boundary_notes"):
        return None
    r = v.q("SELECT kind, note, detail FROM boundary_notes WHERE neris_id=?", d["neris_id"])
    if not r:
        return None
    r = r[0]
    if r["kind"] == "corrected":
        return {"kind": "corrected", "note": r["note"]}
    pieces = []
    for p in json.loads(r["detail"] or "[]"):
        x, y = p["at"]
        town = None
        for m in v.q("SELECT key, rings FROM shapes WHERE kind='muni' AND x0 <= ? AND x1 >= ? AND y0 <= ? AND y1 >= ?", x, x, y, y):
            if geo._inside(x, y, json.loads(m["rings"])):
                lab = v.q("SELECT label, county FROM municipalities WHERE geoid=?", m["key"])
                if lab:
                    cn = county_name(lab[0]["county"])
                    town = lab[0]["label"] + (f", {cn}" if cn else "")
                break
        pieces.append({"km": p["km"], "km2": p["km2"], "town": town})
    return {"kind": "stray", "pieces": pieces}


def _weather(v, d, meta):
    """Weather warnings and the calls on warning days (weather.py), or None before they are loaded."""
    if not _has(v, "wx_event"):
        return None
    days = defaultdict(Counter)
    for r in v.db.execute(f"SELECT substr(call_local,1,10) day, type_1, count(*) n FROM {inc_table(v.state)} "
                          "WHERE neris_id_dept=? GROUP BY 1,2", (d["neris_id"],)):
        days[r["day"]][r["type_1"]] += r["n"]
    names = {r["code"]: r["descr"] for r in v.q("SELECT code, descr FROM nfirs_codes WHERE field='INC_TYPE'")}
    return weather.department(v.db, d, meta["year"], meta["months"][-1], days, names, lambda t: type_label(t)[0])


def department(db, neris_id, month=None):
    st = store.BY_FIPS.get(neris_id[2:4])
    if not st:
        return None
    v = View(db, st)
    d = v.q("SELECT * FROM departments WHERE neris_id=?", neris_id)
    if not d:
        return None
    d = d[0]
    meta = v.meta()
    history = dept_history(db, st, d["nfirs_fdid"]) if d["nfirs_fdid"] else None
    if "year" not in meta or not v.has_incidents():
        return {"meta": meta, "department": d, "history": history, "coverage": _coverage(v, d), "radio": _radio(v, d),
                "boundary": _boundary_note(v, d)}
    tbl = inc_table(st)
    year = str(meta["year"])
    if month and not re.fullmatch(r"\d{4}-\d{2}", month):
        month = None
    period = month or year
    meta.update(month=month, period=period)
    where, args = "neris_id_dept=? AND substr(call_local,1,?)=?", (neris_id, len(period), period)

    # profile and stations
    units_by_station = Counter(r["station_neris_id"] for r in
                               v.q("SELECT station_neris_id FROM units WHERE department_neris_id=?", neris_id))
    stations = []
    for s in v.q("""SELECT s.*, m.label town FROM stations s LEFT JOIN municipalities m ON m.geoid = s.muni
                    WHERE s.department_neris_id=? ORDER BY s.neris_id""", neris_id):
        # town: from the station's map location (the mailing city can be another town's post office)
        stations.append({"name": s["station_name"], "address": s["address"], "city": s["city"],
                         "town": s["town"], "town_geoid": s["muni"], "lon": s["lon"], "lat": s["lat"],
                         "units": units_by_station.get(s["neris_id"], 0) or (s["unit_count"] or 0),
                         "placeholder": is_placeholder(s),
                         "log_only": bool(LOG_ONLY.search(s["station_name"] or ""))})
    unit_types = [{"label": human(r["type"]), "n": r["n"]} for r in v.q(
        "SELECT type, count(*) n FROM units WHERE department_neris_id=? GROUP BY 1 ORDER BY 2 DESC", neris_id)]
    summ = station_summary(v.q("SELECT * FROM stations WHERE department_neris_id=?", neris_id),
                           dict(units_by_station)).get(neris_id)
    act = v.dept_activity(year, "AND neris_id_dept=?", neris_id).get(neris_id, {"incidents": 0, "months": 0})
    profile = {
        "department": d["name"], "short": short_name(d["name"]), "neris_id": d["neris_id"],
        "state": st, "state_name": STATE_NAMES[st],
        "nys_fdid": d["nys_fdid"], "nfirs_fdid": d["nfirs_fdid"], "fips": d["county"], "county": county_name(d["county"]),
        "type": DEPT_TYPES.get(d["department_type"], d["department_type"]),
        "address": d["address"], "city": d["city"], "website": d["website"], "lon": d["lon"], "lat": d["lat"],
        "volunteer_ff": d["firefighters_volunteer"], "career_ff": d["firefighters_career_ft"],
        "career_pt": d["firefighters_career_pt"], "population_protected": d["population_protected"],
        "stations_listed": summ["listed"] if summ else 0,
        "stations_with_apparatus": summ["with_apparatus"] if summ and summ["units"] else None,
        "units": sum(units_by_station.values()),
        "incidents_year": act["incidents"], "months_reported": act["months"],
        "status": v.status(act, meta["reporting_threshold"]),
        "psap": _psap(d),
    }
    p20 = v.q("SELECT population FROM dept_pop WHERE neris_id=?", neris_id) if _has(v, "dept_pop") else []
    profile["census"] = _census(v, "dept", neris_id, p20[0]["population"] if p20 else None)
    profile["ff_hist"] = _ff_hist(v, "neris_id = ?", neris_id)

    # month-by-month for the whole year (always), by category, with averages
    monthly = v.q("""SELECT month, type_top, n, dur_sum, dur_n, units_sum, aid_given, aid_received
                     FROM dept_month WHERE neris_id_dept=? AND substr(month,1,4)=?""", neris_id, year)
    by_month = {}
    for r in monthly:
        m = by_month.setdefault(r["month"], {"month": r["month"], "incidents": 0, "dur_sum": 0, "dur_n": 0,
                                             "units_sum": 0, "aid_given": 0, "aid_received": 0, "by_type": {}})
        for k in ("dur_sum", "dur_n", "units_sum", "aid_given", "aid_received"):
            m[k] += r[k] or 0
        m["incidents"] += r["n"]
        m["by_type"][_cat_label(r["type_top"])] = r["n"]
    months_out = []
    for mo in meta["months"]:
        m = by_month.get(mo, {"month": mo, "incidents": 0, "dur_n": 0, "units_sum": 0, "aid_given": 0,
                              "aid_received": 0, "by_type": {}, "dur_sum": 0})
        months_out.append({
            "month": mo, "incidents": m["incidents"], "by_type": m["by_type"],
            "avg_minutes": round(m["dur_sum"] / m["dur_n"] / 60) if m["dur_n"] else None,
            "avg_units": round(m["units_sum"] / m["incidents"], 1) if m["incidents"] else None,
            "aid_given": m["aid_given"], "aid_received": m["aid_received"],
        })

    # details for the selected period
    rows = v.q(f"""SELECT call_local, type_1, type_top, duration, units, aid_direction, nonfd_aid,
                          location_use, actions, building_damage, smoke_alarm, displaced
                   FROM {tbl} WHERE {where}""", *args)
    n = len(rows)
    types = Counter(r["type_1"] for r in rows)
    cats = Counter(_cat_label(r["type_top"]) for r in rows)
    loc = Counter(human((r["location_use"] or "").split("||")[-1]) if r["location_use"] else "Not recorded"
                  for r in rows)
    acts, agencies = Counter(), Counter()
    for r in rows:
        acts.update(human(a) for a in (r["actions"] or "").split(",") if a)
        agencies.update(human(a.strip()) for a in (r["nonfd_aid"] or "").split(",") if a.strip())
    fires = [r for r in rows if r["type_top"] == "FIRE"]
    heat = [[0] * 24 for _ in range(7)]
    import datetime as _dt
    for r in rows:
        t = _dt.datetime.fromisoformat(r["call_local"])
        heat[t.weekday()][t.hour] += 1
    buckets = [("Under 10 min", 0, 600), ("10–30 min", 600, 1800), ("30–60 min", 1800, 3600),
               ("1–2 hours", 3600, 7200), ("2+ hours", 7200, 10 ** 12)]
    durs = [r["duration"] for r in rows if r["duration"]]
    detail = {
        "incidents": n,
        "median_minutes": round(_median(db, tbl, where, args) / 60) if durs else None,
        "avg_units": round(sum(r["units"] or 0 for r in rows) / n, 1) if n else None,
        "aid": [{"label": AID.get(k, human(k)), "n": c} for k, c in
                Counter(r["aid_direction"] or "NEITHER" for r in rows).most_common()],
        "agencies": [{"label": k, "n": c} for k, c in agencies.most_common(8)],
        "categories": [{"label": k, "n": c} for k, c in cats.most_common()],
        "types": [{"label": type_label(k)[0], "category": type_label(k)[1], "n": c}
                  for k, c in types.most_common(15)],
        "locations": [{"label": k, "n": c} for k, c in loc.most_common(10)],
        "actions": [{"label": k, "n": c} for k, c in acts.most_common(10)],
        "durations": [{"label": b[0], "n": sum(1 for x in durs if b[1] <= x < b[2])} for b in buckets],
        "durations_missing": n - len(durs),
        "heat": heat,
        "fires": {
            "n": len(fires),
            "building_damage": [{"label": human(k), "n": c} for k, c in
                                Counter(r["building_damage"] for r in fires if r["building_damage"]).most_common()],
            "smoke_alarm": [{"label": human(k), "n": c} for k, c in
                            Counter(r["smoke_alarm"] for r in fires if r["smoke_alarm"]).most_common()],
            "displaced": sum(r["displaced"] or 0 for r in fires),
        },
        "recent": [{
            "time": r["call_local"][:16].replace("T", " "),
            "type": type_label(r["type_1"])[0], "category": type_label(r["type_1"])[1],
            "location": human((r["location_use"] or "").split("||")[-1]) if r["location_use"] else None,
            "minutes": round(r["duration"] / 60) if r["duration"] else None,
            "units": r["units"], "aid": AID.get(r["aid_direction"]) if r["aid_direction"] not in (None, "NEITHER") else None,
        } for r in sorted(rows, key=lambda r: r["call_local"], reverse=True)[:RECENT_MAX]],
    }
    return {"meta": meta, "department": profile, "stations": stations, "unit_types": unit_types,
            "monthly": months_out, "detail": detail, "history": history, "coverage": _coverage(v, d), "radio": _radio(v, d),
            "map": _map(v, d, stations), "boundary": _boundary_note(v, d), "weather": _weather(v, d, meta)}
