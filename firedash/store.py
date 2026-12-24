"""SQLite storage and the refresh job.

States are loaded only once someone picks them (on the settings page, or `load-state` on the command
line); after that the nightly refresh keeps every loaded state current. Each state's incidents live in
their own table (inc_36 for New York), so a state can be replaced without touching the others.

A state refresh downloads its department data into memory and streams its incidents into a staging
table; only when everything has arrived (and the incident total matches NERIS's own count) are the
live rows replaced, in one transaction. A failed refresh leaves the previous data in place.
"""
import math
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import sqlite3
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from importlib import resources

from . import geo, sources

WORKERS = 3                    # parallel incident downloads; keep it polite
SCHEMA_VERSION = 3

STATES = {  # abbreviation -> (FIPS, name). NERIS dept id = FD + state FIPS (2) + county FIPS (3) + 3 digits
    "AL": ("01", "Alabama"), "AK": ("02", "Alaska"), "AZ": ("04", "Arizona"), "AR": ("05", "Arkansas"),
    "CA": ("06", "California"), "CO": ("08", "Colorado"), "CT": ("09", "Connecticut"), "DE": ("10", "Delaware"),
    "DC": ("11", "District of Columbia"), "FL": ("12", "Florida"), "GA": ("13", "Georgia"), "HI": ("15", "Hawaii"),
    "ID": ("16", "Idaho"), "IL": ("17", "Illinois"), "IN": ("18", "Indiana"), "IA": ("19", "Iowa"),
    "KS": ("20", "Kansas"), "KY": ("21", "Kentucky"), "LA": ("22", "Louisiana"), "ME": ("23", "Maine"),
    "MD": ("24", "Maryland"), "MA": ("25", "Massachusetts"), "MI": ("26", "Michigan"), "MN": ("27", "Minnesota"),
    "MS": ("28", "Mississippi"), "MO": ("29", "Missouri"), "MT": ("30", "Montana"), "NE": ("31", "Nebraska"),
    "NV": ("32", "Nevada"), "NH": ("33", "New Hampshire"), "NJ": ("34", "New Jersey"), "NM": ("35", "New Mexico"),
    "NY": ("36", "New York"), "NC": ("37", "North Carolina"), "ND": ("38", "North Dakota"), "OH": ("39", "Ohio"),
    "OK": ("40", "Oklahoma"), "OR": ("41", "Oregon"), "PA": ("42", "Pennsylvania"), "RI": ("44", "Rhode Island"),
    "SC": ("45", "South Carolina"), "SD": ("46", "South Dakota"), "TN": ("47", "Tennessee"), "TX": ("48", "Texas"),
    "UT": ("49", "Utah"), "VT": ("50", "Vermont"), "VA": ("51", "Virginia"), "WA": ("53", "Washington"),
    "WV": ("54", "West Virginia"), "WI": ("55", "Wisconsin"), "WY": ("56", "Wyoming"),
    "AS": ("60", "American Samoa"), "GU": ("66", "Guam"), "MP": ("69", "Northern Mariana Islands"),
    "PR": ("72", "Puerto Rico"), "VI": ("78", "U.S. Virgin Islands"),
}
STATE_NAMES = {k: v[1] for k, v in STATES.items()}
BY_FIPS = {v[0]: k for k, v in STATES.items()}
# Census county names by state FIPS then county FIPS (TIGERweb, 2026), plus Connecticut's pre-2022
# counties, which some NERIS ids still use.
COUNTIES = json.loads(resources.files("firedash").joinpath("counties.json").read_text())
# local corrections to NERIS data (see the file's _about)
CORRECTIONS = json.loads(resources.files("firedash").joinpath("corrections.json").read_text())
STRAY_KM = 10   # a piece of a department's drawing farther than this from the rest is taken as a drawing error
COUNTIES["09"].update({"001": "Fairfield County", "003": "Hartford County", "005": "Litchfield County",
                       "007": "Middlesex County", "009": "New Haven County", "011": "New London County",
                       "013": "Tolland County", "015": "Windham County"})


def prefix_of(state):
    return "FD" + STATES[state][0]


def id_range(state):
    """(lo, hi) so that lo <= neris_id < hi selects one state's ids with an index."""
    f = STATES[state][0]
    return "FD" + f, "FD" + f"{int(f) + 1:02d}"


def inc_table(state):
    return "inc_" + STATES[state][0]


def county_name(fips5):
    return COUNTIES.get(fips5[:2], {}).get(fips5[2:5])


SCHEMA = """
CREATE TABLE IF NOT EXISTS departments (
  neris_id TEXT PRIMARY KEY, state TEXT, county TEXT, name TEXT, department_type TEXT,
  address TEXT, city TEXT, zip TEXT, time_zone TEXT, website TEXT,
  firefighters_volunteer INTEGER, firefighters_career_ft INTEGER, firefighters_career_pt INTEGER,
  population_protected INTEGER, station_count INTEGER, unit_count INTEGER,
  nys_fdid TEXT, nfirs_fdid TEXT, lon REAL, lat REAL, muni TEXT,
  psap TEXT   -- JSON: what the department told NERIS about the 911 center that dispatches it
);
CREATE TABLE IF NOT EXISTS nys_directory (
  fdid TEXT PRIMARY KEY, name TEXT, city TEXT, county TEXT
);
CREATE TABLE IF NOT EXISTS stations (
  neris_id TEXT PRIMARY KEY, department_neris_id TEXT, station_name TEXT,
  address TEXT, city TEXT, unit_count INTEGER, lon REAL, lat REAL, muni TEXT
);
CREATE INDEX IF NOT EXISTS stations_dept ON stations(department_neris_id);
-- Census county subdivisions (towns, cities, townships); departments and stations get the one
-- their location falls in
CREATE TABLE IF NOT EXISTS municipalities (
  geoid TEXT PRIMARY KEY, state TEXT, county TEXT, name TEXT, label TEXT
);
CREATE TABLE IF NOT EXISTS units (
  neris_id TEXT PRIMARY KEY, department_neris_id TEXT, station_neris_id TEXT, type TEXT
);
CREATE INDEX IF NOT EXISTS units_dept ON units(department_neris_id);
CREATE TABLE IF NOT EXISTS dept_month (
  neris_id_dept TEXT, month TEXT, type_top TEXT, n INTEGER,
  dur_sum INTEGER, dur_n INTEGER, units_sum INTEGER,
  aid_given INTEGER, aid_received INTEGER
);
CREATE INDEX IF NOT EXISTS dept_month_dept ON dept_month(neris_id_dept);
CREATE TABLE IF NOT EXISTS states (
  state TEXT PRIMARY KEY, state_name TEXT, departments INTEGER, volunteer INTEGER,
  career INTEGER, combination INTEGER, incidents INTEGER
);
CREATE TABLE IF NOT EXISTS loaded_states (
  state TEXT PRIMARY KEY, status TEXT, requested TEXT, loaded TEXT, message TEXT,
  departments INTEGER, incidents INTEGER
);
CREATE TABLE IF NOT EXISTS refresh_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, started TEXT, finished TEXT, ok INTEGER,
  counts TEXT, message TEXT, state TEXT
);
CREATE TABLE IF NOT EXISTS nfirs_done (
  file TEXT, size INTEGER, state TEXT, imported TEXT, years TEXT, rows INTEGER,
  PRIMARY KEY (file, size, state)
);
CREATE TABLE IF NOT EXISTS nfirs_fd (
  state TEXT, fdid TEXT, name TEXT, city TEXT, zip TEXT, county TEXT,
  stations INTEGER, paid_ff INTEGER, vol_ff INTEGER, year INTEGER,
  PRIMARY KEY (state, fdid)
);
CREATE TABLE IF NOT EXISTS nfirs_month (
  state TEXT, fdid TEXT, month TEXT, cat TEXT, n INTEGER, resp_sum INTEGER, resp_n INTEGER
);
CREATE INDEX IF NOT EXISTS nfirs_month_fd ON nfirs_month(state, fdid);
CREATE INDEX IF NOT EXISTS nfirs_month_sm ON nfirs_month(state, month);
CREATE TABLE IF NOT EXISTS nfirs_type (
  state TEXT, fdid TEXT, year INTEGER, inc_type TEXT, n INTEGER
);
CREATE INDEX IF NOT EXISTS nfirs_type_fd ON nfirs_type(state, fdid);
-- nfirs_month added up by year: the history charts read this (46 years of months is millions of rows)
CREATE TABLE IF NOT EXISTS nfirs_year (
  state TEXT, fdid TEXT, year INTEGER, cat TEXT, n INTEGER, resp_sum INTEGER, resp_n INTEGER
);
CREATE INDEX IF NOT EXISTS nfirs_year_fd ON nfirs_year(state, fdid);
CREATE INDEX IF NOT EXISTS nfirs_year_sy ON nfirs_year(state, year);
-- 2020 Census population and housing units inside each department's NERIS jurisdiction (blocks
-- counted by their internal point)
CREATE TABLE IF NOT EXISTS dept_pop (
  neris_id TEXT PRIMARY KEY, population INTEGER, housing_units INTEGER
);
-- the same for each municipality (Census town, city ...)
CREATE TABLE IF NOT EXISTS muni_pop (
  geoid TEXT PRIMARY KEY, state TEXT, population INTEGER, housing_units INTEGER
);
-- FCC radio licenses held by fire organizations, matched to departments (see fcc.py)
CREATE TABLE IF NOT EXISTS fcc_license (
  usi INTEGER PRIMARY KEY, state TEXT, call_sign TEXT, name TEXT, city TEXT, service TEXT,
  grant_date TEXT, expire_date TEXT, lat REAL, lon REAL, sites INTEGER
);
CREATE TABLE IF NOT EXISTS fcc_freq (
  usi INTEGER, mhz REAL, class TEXT, watts REAL, emission TEXT, PRIMARY KEY (usi, mhz, class)
);
CREATE TABLE IF NOT EXISTS dept_fcc (
  neris_id TEXT, usi INTEGER, how TEXT, state TEXT, PRIMARY KEY (neris_id, usi)
);
CREATE INDEX IF NOT EXISTS dept_fcc_state ON dept_fcc(state);
-- population by census year: kind 'state' | 'county' (key = FIPS) from the census tables, 'muni' | 'dept'
-- (key = GEOID | NERIS id) from that year's blocks inside today's boundary. 2020 for towns and
-- districts is in muni_pop / dept_pop.
CREATE TABLE IF NOT EXISTS census_hist (
  kind TEXT, key TEXT, year INTEGER, population INTEGER, housing_units INTEGER, state TEXT,
  PRIMARY KEY (kind, key, year)
);
CREATE TABLE IF NOT EXISTS census_done (state TEXT PRIMARY KEY, computed TEXT);
-- 911 centers from the FCC's Master PSAP Registry (psap.py)
CREATE TABLE IF NOT EXISTS psap (
  state TEXT, psap_id TEXT, name TEXT, county TEXT, city TEXT, change TEXT, modified TEXT
);
CREATE INDEX IF NOT EXISTS psap_county ON psap(county);
-- firefighters as listed in NERIS, kept once a month so the counts can be followed over time
CREATE TABLE IF NOT EXISTS ff_hist (
  neris_id TEXT, month TEXT, volunteer INTEGER, career_ft INTEGER, career_pt INTEGER,
  PRIMARY KEY (neris_id, month)
);
-- licenses held by county governments (fcc.py): kind '911' when the name says 911 / emergency, else 'other'
CREATE TABLE IF NOT EXISTS county_fcc (
  fips TEXT, usi INTEGER, kind TEXT, state TEXT, PRIMARY KEY (fips, usi)
);
-- National Weather Service warnings and advisories (weather.py) by county or forecast zone (UGC); first and
-- last are the local days it covered. dept_wx: each department's county and zone. wx_ugc: read through when
CREATE TABLE IF NOT EXISTS wx_event (
  ugc TEXT, vkey TEXT, kind TEXT, sig TEXT, name TEXT, first TEXT, last TEXT, PRIMARY KEY (ugc, vkey)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS wx_ugc (ugc TEXT PRIMARY KEY, state TEXT, through TEXT);
CREATE TABLE IF NOT EXISTS dept_wx (neris_id TEXT PRIMARY KEY, county TEXT, zone TEXT, state TEXT);
-- NFIRS calls per day from 2014 on, to compare with the warnings; types: the day's two most common
-- incident types, on days with 3 or more calls. nfirs_day_done: the files read for it
CREATE TABLE IF NOT EXISTS nfirs_day (
  state TEXT, fdid TEXT, day TEXT, n INTEGER, types TEXT, PRIMARY KEY (state, fdid, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS nfirs_day_done (file TEXT, size INTEGER, state TEXT, PRIMARY KEY (file, size, state));
CREATE TABLE IF NOT EXISTS fcc_meta (key TEXT PRIMARY KEY, value TEXT);
-- share of each department's NERIS jurisdiction (land only) that lies in each municipality, and
-- town_share: the share of the municipality's land that the jurisdiction covers
CREATE TABLE IF NOT EXISTS dept_muni (
  neris_id TEXT, muni TEXT, share REAL, town_share REAL, PRIMARY KEY (neris_id, muni)
);
CREATE INDEX IF NOT EXISTS dept_muni_muni ON dept_muni(muni);
-- named hamlets and villages (USGS GNIS), the municipality each is in, and the departments whose
-- NERIS jurisdiction contains it
CREATE TABLE IF NOT EXISTS places (
  gaz_id INTEGER PRIMARY KEY, state TEXT, name TEXT, county TEXT, lon REAL, lat REAL, muni TEXT
);
CREATE INDEX IF NOT EXISTS places_muni ON places(muni);
CREATE INDEX IF NOT EXISTS places_state ON places(state);
-- share: for a hamlet with its own post office, the share of its ZIP area's land in the department's
-- jurisdiction (zip says which); NULL when the hamlet's point is simply inside the jurisdiction
CREATE TABLE IF NOT EXISTS place_dept (
  gaz_id INTEGER, neris_id TEXT, share REAL, zip TEXT, PRIMARY KEY (gaz_id, neris_id)
);
CREATE INDEX IF NOT EXISTS place_dept_dept ON place_dept(neris_id);
-- outlines for the department map: kind 'dept' (NERIS jurisdiction, key neris_id), 'muni' (Census
-- county subdivision, key GEOID) or 'water' (Census water area of 0.1 km² or more); rings as JSON
CREATE TABLE IF NOT EXISTS shapes (
  kind TEXT, key TEXT, state TEXT, x0 REAL, y0 REAL, x1 REAL, y1 REAL, rings TEXT, PRIMARY KEY (kind, key)
);
CREATE INDEX IF NOT EXISTS shapes_box ON shapes(kind, x0, x1);
-- district maps' roads, railroads and detailed water, fetched from Census TIGER the first time a map needs a tile (ROAD_TILE degrees square)
-- why a department's NERIS boundary isn't used as drawn: kind 'corrected' (left out, see corrections.json)
-- or 'stray' (far-away pieces left out); detail is JSON
CREATE TABLE IF NOT EXISTS boundary_notes (
  neris_id TEXT PRIMARY KEY, state TEXT, kind TEXT, note TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS road_tiles (
  tile TEXT PRIMARY KEY, fetched REAL, roads TEXT
);
CREATE TABLE IF NOT EXISTS nfirs_codes (
  field TEXT, code TEXT, descr TEXT, PRIMARY KEY (field, code)
);
"""

INC_COLS = """(
  neris_id_incident TEXT, neris_id_dept TEXT, call_local TEXT,
  type_1 TEXT, type_top TEXT, type_1_primary INTEGER,
  duration INTEGER, units INTEGER, aid_direction TEXT, nonfd_aid TEXT,
  location_use TEXT, actions TEXT, building_damage TEXT, smoke_alarm TEXT,
  displaced INTEGER, zip TEXT
)"""

# NERIS name -> NYS FDID where the name match fails (Ulster reconciliation, 2026-12-11)
FDID_OVERRIDES = {
    "Ulster Fire District 1 (Spring Lake Fire Department)": "56045",
    "Ulster Hose Company 5": "56044",
    "Big Indian-Oliverea Fire Department": "56002",
    "Olive Fire Department": "56030",
}
_STOP = {"fire", "department", "dept", "dep", "company", "co", "district", "dist", "volunteer", "vol", "inc",
         "hose", "no", "fd", "vfd", "the", "of", "1", "5", "#1", "protection", "fpd", "and", "rescue", "squad",
         "corp", "corporation", "association", "assn", "city", "town", "township", "twp", "village", "borough"}


def name_key(x):
    x = (x or "").lower().replace("mount ", "mt ").replace("saint ", "st ").replace("-", " ")
    return " ".join(t for t in re.sub(r"[^a-z0-9 ]", " ", x).split() if t not in _STOP)


def _county_key(x):
    return re.sub(r"[^a-z]", "", (x or "").lower().replace("saint", "st").replace("county", ""))


def connect(path):
    db = sqlite3.connect(path, timeout=120)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")   # the page can read while a refresh writes
    v = db.execute("PRAGMA user_version").fetchone()[0]
    if v == 2:
        _migrate_v2(db)
    elif v < SCHEMA_VERSION:
        for t in ("departments", "nys_directory", "stations", "units", "incidents", "dept_month", "states"):
            db.execute(f"DROP TABLE IF EXISTS {t}")
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    for t in ("departments", "stations"):   # columns added after a database was created
        have = {r[1] for r in db.execute(f"PRAGMA table_info({t})")}
        for col, typ in (("lon", "REAL"), ("lat", "REAL"), ("muni", "TEXT")) + ((("psap", "TEXT"),) if t == "departments" else ()):
            if have and col not in have:
                db.execute(f"ALTER TABLE {t} ADD COLUMN {col} {typ}")
    db.executescript(SCHEMA)
    if "town_share" not in {r[1] for r in db.execute("PRAGMA table_info(dept_muni)")}:
        db.execute("ALTER TABLE dept_muni ADD COLUMN town_share REAL")
    have = {r[1] for r in db.execute("PRAGMA table_info(place_dept)")}
    for col, typ in (("share", "REAL"), ("zip", "TEXT")):
        if col not in have:
            db.execute(f"ALTER TABLE place_dept ADD COLUMN {col} {typ}")
    db.execute("CREATE INDEX IF NOT EXISTS departments_muni ON departments(muni)")
    db.execute("CREATE INDEX IF NOT EXISTS stations_muni ON stations(muni)")
    if (db.execute("SELECT 1 FROM nfirs_month LIMIT 1").fetchone()
            and not db.execute("SELECT 1 FROM nfirs_year LIMIT 1").fetchone()):
        with db:   # one-time fill for databases imported before nfirs_year existed
            rebuild_nfirs_year(db)
    return db


def rebuild_nfirs_year(db, state=None, years=None):
    """Recompute nfirs_year from nfirs_month: everything, one state, or some years of one state.
    Call inside a transaction."""
    where, args = [], []
    if state:
        where.append("state=?"); args.append(state)
    if years:
        where.append(f"CAST(substr(month,1,4) AS INTEGER) IN ({','.join('?' * len(years))})"); args += list(years)
    w = ("WHERE " + " AND ".join(where)) if where else ""
    db.execute(f"DELETE FROM nfirs_year {w.replace('CAST(substr(month,1,4) AS INTEGER)', 'year')}", args)
    db.execute(f"""INSERT INTO nfirs_year SELECT state, fdid, CAST(substr(month,1,4) AS INTEGER), cat,
                    sum(n), sum(resp_sum), sum(resp_n) FROM nfirs_month {w} GROUP BY 1,2,3,4""", args)


def _migrate_v2(db):
    """v2 held New York only: keep its data, as the first loaded state."""
    with db:
        cols = [r[1] for r in db.execute("PRAGMA table_info(refresh_log)")]
        if cols and "state" not in cols:
            db.execute("ALTER TABLE refresh_log ADD COLUMN state TEXT")
            db.execute("UPDATE refresh_log SET state='NY'")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='incidents'").fetchone():
            db.execute("DROP INDEX IF EXISTS incidents_dept")
            db.execute("ALTER TABLE incidents RENAME TO inc_36")
            db.execute("CREATE INDEX IF NOT EXISTS inc_36_dept ON inc_36(neris_id_dept, call_local)")
        db.execute("ALTER TABLE departments RENAME TO departments_v2")
        db.execute("ALTER TABLE nys_directory RENAME TO nys_directory_v2")
        db.executescript(SCHEMA)
        db.execute("""INSERT INTO departments SELECT neris_id, 'NY', '36' || county_fips, name, department_type,
                      address, city, NULL, 'AMERICA NEW YORK', website, firefighters_volunteer,
                      firefighters_career_ft, firefighters_career_pt, population_protected, station_count,
                      unit_count, nys_fdid, NULL FROM departments_v2""")
        db.execute("""INSERT INTO nys_directory SELECT fdid, name, city,
                      CASE WHEN county_fips IS NULL THEN NULL ELSE '36' || county_fips END FROM nys_directory_v2""")
        db.execute("DROP TABLE departments_v2")
        db.execute("DROP TABLE nys_directory_v2")
        last = db.execute("SELECT finished, counts FROM refresh_log WHERE ok=1 ORDER BY id DESC LIMIT 1").fetchone()
        if last:
            c = json.loads(last["counts"] or "{}")
            db.execute("INSERT OR REPLACE INTO loaded_states VALUES ('NY','ok',?,?,'ok',?,?)",
                       (last["finished"], last["finished"], c.get("departments"), c.get("incidents")))
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


@contextlib.contextmanager
def write_lock(db_path):
    """One writer at a time across processes (the nightly timer and loads started from the page)."""
    with open(db_path + ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


PSAP_FIELDS = ("psap_type", "psap_capability", "psap_discipline", "psap_jurisdiction",
               "protocol_med", "protocol_fire", "avl_usage")


def psap_json(d):
    """The department's answers about its 911 center (NERIS), only the ones it gave, as JSON."""
    out = {k: str(d[k]).strip().upper() for k in PSAP_FIELDS if d.get(k) not in (None, "")}
    return json.dumps(out, sort_keys=True) if out else None


def _int(v):
    try:
        return None if v is None or v == "" else int(float(v))
    except (TypeError, ValueError):
        return None


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# ---- time zones: NERIS writes them as "AMERICA NEW YORK", "US EASTERN", ...
_ZONES = {}


def zone(name):
    """NERIS time zone text -> ZoneInfo (falls back to US Eastern)."""
    from zoneinfo import ZoneInfo, available_timezones
    if not _ZONES:
        for z in available_timezones():
            _ZONES[re.sub(r"[/_\-]", " ", z).upper()] = z
    key = re.sub(r"[/_\-]", " ", (name or "").upper()).strip()
    return ZoneInfo(_ZONES.get(key) or "America/New_York")


def _local(ms, tz):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).astimezone(tz).isoformat(timespec="minutes")


def _incident_row(i, tz):
    t1 = i.get("type_1") or ""
    dur = _int(i.get("duration"))
    zip_ = re.search(r"\b(\d{5})\b", i.get("civic_location") or "")
    acts = [a.strip() for a in (i.get("action_and_tactics") or "").split(",") if a.strip()]
    return (
        i.get("neris_id_incident"), i.get("neris_id_dept"), _local(i["call_create"], tz),
        t1, t1.split("||")[0] or None, 1 if str(i.get("type_1_primary")) == "True" else 0,
        dur if dur and dur > 0 else None, _int(i.get("unit_response_count")),
        i.get("aid_direction"), i.get("nonfd_aid") or None,
        i.get("type_location_use") or None, ",".join(dict.fromkeys(acts)) or None,
        i.get("building_damage") or None, i.get("smoke_alarm_present") or None,
        _int(i.get("displacement_count")), zip_.group(1) if zip_ else None,
    )


# ---- national rollups (cheap server-side counts) ----
def refresh_rollups(db, log=print):
    log("fetching national counts ...")
    inc, deps = sources.incidents_by_state(), sources.departments_by_state_type()
    name_to_abbr = {v: k for k, v in STATE_NAMES.items()}
    blank = lambda: {"departments": 0, "VOLUNTEER": 0, "CAREER": 0, "COMBINATION": 0, "incidents": 0}
    st = {}
    for r in deps:
        if r.get("state"):
            e = st.setdefault(r["state"], blank())
            e["departments"] += r["n"]
            if r.get("department_type") in e:
                e[r["department_type"]] += r["n"]
    for r in inc:
        s = name_to_abbr.get(r.get("department_state"))
        if s:
            st.setdefault(s, blank())["incidents"] += r["n"]
    if not st:
        raise RuntimeError("NERIS returned no state counts")
    with db:
        db.execute("DELETE FROM states")
        db.executemany("INSERT INTO states VALUES (?,?,?,?,?,?,?)", [(
            s, STATE_NAMES.get(s, s), e["departments"], e["VOLUNTEER"], e["CAREER"], e["COMBINATION"], e["incidents"],
        ) for s, e in st.items()])
    return {s: e["incidents"] for s, e in st.items()}


def expected_incidents(db, state):
    r = db.execute("SELECT incidents FROM states WHERE state=?", (state,)).fetchone()
    return r[0] if r else None


# ---- one state ----
def fetch_small(state, log, hist_due=False):
    p = prefix_of(state)
    out = {}
    jobs = [("departments", lambda: sources.departments(p)), ("stations", lambda: sources.stations(p)),
            ("units", lambda: sources.units(p)),
            ("municipalities", lambda: sources.municipalities(STATES[state][0]))]
    for name, fn in jobs:
        log(f"{state}: fetching {name} ...")
        out[name] = fn()
        log(f"  {len(out[name])} rows")
    if state == "NY":
        try:
            log(f"{state}: fetching nys_directory ...")
            out["nys_directory"] = sources.nys_directory()
            log(f"  {len(out['nys_directory'])} rows")
        except Exception as e:   # noqa: BLE001 - an extra: the previous directory is kept
            log(f"  nys_directory skipped, keeping the previous one: {e}")
            out["nys_directory"] = None
    try:
        log(f"{state}: fetching named places ...")
        out["places"] = sources.places(state)
        log(f"  {len(out['places'])} rows")
    except Exception as e:   # noqa: BLE001 - an extra: the previous places are kept
        log(f"  named places skipped: {e}")
        out["places"] = None
    try:
        log(f"{state}: fetching census counts for the state and counties ...")
        out["county_census"] = sources.county_census(state, STATES[state][0])
        log(f"  {len(out['county_census'])} rows")
    except Exception as e:   # noqa: BLE001 - an extra: the previous counts are kept
        log(f"  census counts skipped: {e}")
        out["county_census"] = None
    try:   # an extra: the map trims districts that spill over a county line on a river
        log(f"{state}: fetching county outlines ...")
        out["county_shapes"] = sources.counties(STATES[state][0])
        log(f"  {len(out['county_shapes'])} rows")
    except Exception as e:   # noqa: BLE001 - the previous outlines are kept
        log(f"  county outlines skipped: {e}")
        out["county_shapes"] = None
    keep, anchors = {}, {}
    for d in out["departments"]:
        if d.get("_lon") is not None:
            anchors.setdefault(d["neris_id"], []).append((d["_lon"], d["_lat"]))
    for s_ in out["stations"]:
        if s_.get("_lon") is not None:
            anchors.setdefault(s_["department_neris_id"], []).append((s_["_lon"], s_["_lat"]))
    out["coverage"], out["place_dept"], out["dept_pop"], out["muni_pop"], out["census_hist"] = coverage(
        state, p, out["municipalities"], out["places"], log, hist_due, keep, anchors)
    out["juris_shapes"], out["water_shapes"] = keep.get("juris"), keep.get("water")
    out["boundary_notes"] = keep.get("notes")
    return out


def hist_due(db, state):
    """True when the 2000 and 2010 counts for districts and towns are missing or HIST_DAYS old."""
    r = db.execute("SELECT computed FROM census_done WHERE state=?", (state,)).fetchone()
    if not r:
        return True
    try:
        return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(r[0])).days >= HIST_DAYS
    except ValueError:
        return True


ZIP_MIN = 0.10      # a department covers a post office hamlet when this share of its ZIP area's land is in its district
ZIP_NEAR_KM = 8     # the GNIS hamlet and the GeoNames post office of the same name must be this close


def _norm_place(s):
    s = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())
    return " ".join({"st": "saint", "mt": "mount", "ft": "fort"}.get(w, w) for w in s.split())


def _zip_hamlets(state, places, juris, water, inside, log):
    """Hamlets that have their own post office (a GeoNames ZIP of the same name, nearby) are measured
    by their Census ZIP area: every department with at least ZIP_MIN of its land. Others keep the
    point rule. Returns place_dept rows (gaz_id, neris_id, share, zip)."""
    log(f"{state}: fetching ZIP code names ...")
    zips = sources.zip_names(state)
    by_name = {}
    for z in zips:
        by_name.setdefault(_norm_place(z["name"]), []).append(z)
    hz = {}
    for p in places:
        best = None
        for z in by_name.get(_norm_place(p["name"]), []):
            dx = (z["lon"] - p["lon"]) * 111.32 * math.cos(math.radians(p["lat"]))
            d = math.hypot(dx, (z["lat"] - p["lat"]) * 110.57)
            if d <= ZIP_NEAR_KM and (best is None or d < best[0]):
                best = (d, z["zip"])
        if best:
            hz[p["gaz_id"]] = best[1]
    log(f"  {len(zips)} ZIP codes, {len(hz)} hamlets with their own; fetching ZIP areas ...")
    areas = sources.zip_areas(set(hz.values()))
    log(f"  {len(areas)} ZIP areas; measuring ...")
    shares = {z: {k: v / land for k, v in by.items()} for z, (land, by) in geo.land_areas(areas, juris, water).items()}
    rows = {}
    for g, n, _, _ in inside:
        rows[(g, n)] = (g, n, None, None)
    for g, z in hz.items():
        if z not in shares:
            continue
        for k in [k for k in list(rows) if k[0] == g]:
            del rows[k]
        sh = shares[z]
        point = [n for gg, n, _, _ in inside if gg == g]
        for n, v in sh.items():
            if v >= ZIP_MIN or n in point:
                rows[(g, n)] = (g, n, round(v, 4), z)
    return list(rows.values())


HIST_DAYS = 90   # 2000 and 2010 blocks are counted into today's districts and towns this often


MAP_WATER_M2 = 100_000   # smaller ponds aren't drawn on the department map


def shape_rows(kind, items, state):
    """shapes rows from (key, rings): coordinates rounded to about a metre; a key listed more than once
    (a department with several boundary features) gets all its rings."""
    merged = {}
    for key, rings in items:
        merged.setdefault(str(key), []).extend(rings)
    out = []
    for key, rings in merged.items():
        rings = [[[round(x, 5), round(y, 5)] for x, y in r] for r in rings if len(r) >= 3]
        b = geo.bbox(rings)
        if b:
            out.append((kind, str(key), state, *b, json.dumps(rings, separators=(",", ":"))))
    return out


def clean_juris(juris, anchors, log):
    """Departments' NERIS boundaries with known-wrong ones (corrections.json) and far-away stray pieces
    left out: (juris, notes). anchors: {neris_id: [(lon, lat), ...]} of its headquarters and stations;
    the piece nearest them is the district, with any other piece within STRAY_KM of it. notes:
    {neris_id: (kind, note, detail)}."""
    fixes = CORRECTIONS.get("boundaries", {})
    out, notes = [], {}

    def signed(r):
        return sum(r[i][0] * r[i + 1][1] - r[i + 1][0] * r[i][1] for i in range(len(r) - 1)) / 2

    def gap_km(a, b):   # distance between two bounding boxes
        k = math.cos(math.radians((a[1] + a[3]) / 2))
        dx = max(0.0, b[0] - a[2], a[0] - b[2]) * k * 111.32
        dy = max(0.0, b[1] - a[3], a[1] - b[3]) * 111.32
        return math.hypot(dx, dy)
    for nid, rings in juris:
        fix = fixes.get(nid)
        if fix and not fix.get("use", True):
            notes[nid] = ("corrected", fix["note"], json.dumps({"reported": fix.get("reported")}))
            continue
        outers = [r for r in rings if signed(r) < 0]   # ArcGIS outer rings run clockwise; holes the other way
        if len(outers) < 2:
            out.append((nid, rings))
            continue
        parts = {id(o): [o] for o in outers}
        for r in rings:
            if signed(r) >= 0:   # a hole goes with the outer ring around it
                owner = next((o for o in outers if geo._inside(r[0][0], r[0][1], [o])), None)
                if owner is not None:
                    parts[id(owner)].append(r)
        parts = list(parts.values())
        pts = anchors.get(nid) or []

        def score(p):   # stations and headquarters inside, then nearness to them, then size
            b = geo.bbox(p)
            inside = sum(1 for x, y in pts if geo._inside(x, y, p))
            near = min((gap_km(b, (x, y, x, y)) for x, y in pts), default=0.0)
            return (-inside, near, -geo.area_m2(p))
        main = min(parts, key=score)
        mb = geo.bbox(main)
        kept = [p for p in parts if p is main or gap_km(mb, geo.bbox(p)) <= STRAY_KM]
        dropped = [p for p in parts if not any(p is k for k in kept)]
        out.append((nid, [r for p in kept for r in p]))
        if dropped:
            far = [{"km": round(gap_km(mb, geo.bbox(p))), "km2": round(geo.area_m2(p) / 1e6, 1),
                    "at": [round(sum(geo.bbox(p)[i] for i in (0, 2)) / 2, 4), round(sum(geo.bbox(p)[i] for i in (1, 3)) / 2, 4)]}
                   for p in dropped]
            notes[nid] = ("stray", None, json.dumps(far))
    if notes:
        log(f"  boundaries: {sum(1 for v in notes.values() if v[0] == 'corrected')} left out by correction, "
            f"{sum(1 for v in notes.values() if v[0] == 'stray')} with far-away pieces left out")
    return out, notes


def coverage(state, prefix, munis, places, log, hist_due=False, keep=None, anchors=None):
    """([(neris_id, muni, share, town_share)], [(gaz_id, neris_id)]): how much of each department's own jurisdiction
    boundary (land only, rivers and lakes left out) lies in each municipality, and which named places
    each boundary contains. None, None if the boundaries can't be had: the previous ones are kept
    then, as this is an extra. `keep`, a dict, gets the boundaries and water areas for the map."""
    if not munis:
        return None, None, None, None, None
    try:
        log(f"{state}: fetching jurisdiction boundaries ...")
        juris, notes = clean_juris(sources.jurisdictions(prefix), anchors or {}, log)
        if keep is not None:
            keep["notes"] = notes
        xs = [p[0] for _, rings in munis for r in rings for p in r]
        ys = [p[1] for _, rings in munis for r in rings for p in r]
        log(f"  {len(juris)} boundaries; fetching water areas ...")
        water = sources.water((min(xs), min(ys), max(xs), max(ys)))
        log(f"  {len(water)} water areas; measuring ...")
        mp = [(a["GEOID"], r) for a, r in munis]
        areas = geo.land_areas(juris, mp, water)
        town_land = {g: land for g, (land, _) in geo.land_areas(mp, [], water).items()}
        inside = geo.containing(juris, [(p["gaz_id"], p["lon"], p["lat"]) for p in places]) if places else None
        if keep is not None:
            keep["juris"] = juris
            keep["water"] = [r for r in water if geo.area_m2(r) >= MAP_WATER_M2]
    except Exception as e:   # noqa: BLE001 - towns fall back to station locations
        log(f"  jurisdiction boundaries skipped: {e}")
        return None, None, None, None, None
    inside = [(g, n, None, None) for g, n in inside] if inside is not None else None
    if inside is not None:
        try:
            inside = _zip_hamlets(state, places, juris, water, inside, log)
        except Exception as e:   # noqa: BLE001 - hamlets keep the point rule
            log(f"  ZIP areas skipped: {e}")
    def add_up(blk, polys):
        pts = [(i, x, y) for i, (x, y, _, _) in enumerate(blk)]
        tot = {}
        for i, k in geo.containing(polys, pts):
            t = tot.setdefault(k, [0, 0])
            t[0] += blk[i][2]
            t[1] += blk[i][3]
        return tot

    pop = mpop = hist = None
    try:
        log(f"{state}: fetching 2020 Census blocks ...")
        blk = sources.blocks(STATES[state][0])
        log(f"  {len(blk)} populated blocks; placing them in districts and towns ...")
        pop = [(k, v[0], v[1]) for k, v in add_up(blk, juris).items()]
        mpop = [(k, state, v[0], v[1]) for k, v in add_up(blk, mp).items()]
    except Exception as e:   # noqa: BLE001 - an extra; keep what was there
        log(f"  Census blocks skipped: {e}")
    if hist_due:   # the same count for 2000 and 2010, inside today's boundaries
        try:
            hist = []
            for y in (2010, 2000):
                log(f"{state}: fetching {y} Census blocks ...")
                blk = sources.blocks(STATES[state][0], year=y, counties=sorted(COUNTIES.get(STATES[state][0], {})))
                log(f"  {len(blk)} populated blocks; placing them in districts and towns ...")
                hist += [("dept", k, y, v[0], v[1], state) for k, v in add_up(blk, juris).items()]
                hist += [("muni", k, y, v[0], v[1], state) for k, v in add_up(blk, mp).items()]
        except Exception as e:   # noqa: BLE001 - an extra; try again next time
            log(f"  earlier Census blocks skipped: {e}")
            hist = None
    rows = []
    for k, (land, by) in areas.items():
        for g, v in by.items():
            if v / land >= 0.005:
                t = town_land.get(g)
                rows.append((k, g, round(v / land, 4), round(min(v / t, 1.0), 4) if t else None))
    return rows, inside, pop, mpop, hist


def stage_incidents(db, state, tz_of, default_tz, log):
    """Download the state's incidents into a staging table. Returns the row count."""
    stage = inc_table(state) + "_new"
    db.execute(f"DROP TABLE IF EXISTS {stage}")
    db.execute(f"CREATE TABLE {stage} {INC_COLS}")
    chunks = sources.incident_chunks(STATE_NAMES[state])
    log(f"{state}: fetching incidents: {len(chunks)} pages ...")
    n, t0 = 0, time.time()
    sql = f"INSERT INTO {stage} VALUES (" + ",".join("?" * 16) + ")"
    with ThreadPoolExecutor(WORKERS) as ex:
        for k, rows in enumerate(ex.map(lambda c: sources.incident_chunk(c[0], c[1], STATE_NAMES[state]), chunks), 1):
            db.executemany(sql, [_incident_row(r, tz_of.get(r.get("neris_id_dept"), default_tz))
                                 for r in rows if r.get("call_create")])
            n += len(rows)
            if k % 100 == 0 or k == len(chunks):
                db.commit()
                log(f"  {k}/{len(chunks)} pages, {n} rows, {time.time() - t0:.0f} s")
    db.commit()
    return n


def _nys_fdids(raw, db=None):
    """NYS directory rows -> (rows for the table, function giving a NERIS department its FDID).
    raw None (the download failed) uses the directory already in db."""
    by_name = {_county_key(v): "36" + k for k, v in COUNTIES["36"].items()}
    if raw is None:
        nys = [tuple(r) for r in db.execute("SELECT fdid, name, city, county FROM nys_directory")]
    else:
        nys = [(r["Fire Department Code"], r["Fire Department Name"], r.get("City"),
                by_name.get(_county_key(r.get("County Name")))) for r in raw]
    by_county = {(c, name_key(nm)): code for code, nm, _, c in nys}
    statewide = {}
    for code, nm, _, c in nys:
        statewide.setdefault(name_key(nm), []).append(code)

    def fdid(d):
        if d.get("name") in FDID_OVERRIDES:
            return FDID_OVERRIDES[d["name"]]
        k = name_key(d.get("name"))
        return by_county.get((d["neris_id"][2:7], k)) or (statewide[k][0] if len(statewide.get(k, [])) == 1 else None)
    return nys, fdid


def write_state(db, state, raw):
    lo, hi = id_range(state)
    tbl = inc_table(state)
    nys, fdid = _nys_fdids(raw.get("nys_directory"), db) if state == "NY" else ([], lambda d: None)
    munis = raw.get("municipalities") or []
    where = geo.Locator([(a["GEOID"], rings) for a, rings in munis])
    with db:
        if munis:
            db.execute("DELETE FROM shapes WHERE kind='muni' AND state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO shapes VALUES (?,?,?,?,?,?,?,?)",
                           shape_rows("muni", [(a["GEOID"], r) for a, r in munis], state))
        if raw.get("county_shapes"):
            db.execute("DELETE FROM shapes WHERE kind='county' AND state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO shapes VALUES (?,?,?,?,?,?,?,?)",
                           shape_rows("county", raw["county_shapes"], state))
        if raw.get("boundary_notes") is not None:
            db.execute("DELETE FROM boundary_notes WHERE state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO boundary_notes VALUES (?,?,?,?,?)",
                           [(k, state, kind, note, detail) for k, (kind, note, detail) in raw["boundary_notes"].items()])
        if raw.get("juris_shapes") is not None:
            db.execute("DELETE FROM shapes WHERE kind IN ('dept','water') AND state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO shapes VALUES (?,?,?,?,?,?,?,?)",
                           shape_rows("dept", raw["juris_shapes"], state)
                           + shape_rows("water", [(f"{state}-{i}", r) for i, r in enumerate(raw["water_shapes"] or [])], state))
        if munis:
            db.execute("DELETE FROM municipalities WHERE state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO municipalities VALUES (?,?,?,?,?)", [
                (a["GEOID"], state, a["GEOID"][:5], a["NAME"], geo.label(a["NAME"])) for a, _ in munis])
        db.execute("DELETE FROM departments WHERE neris_id >= ? AND neris_id < ?", (lo, hi))
        db.execute("DELETE FROM stations WHERE department_neris_id >= ? AND department_neris_id < ?", (lo, hi))
        db.execute("DELETE FROM units WHERE department_neris_id >= ? AND department_neris_id < ?", (lo, hi))
        db.execute("DELETE FROM dept_month WHERE neris_id_dept >= ? AND neris_id_dept < ?", (lo, hi))
        if state == "NY" and raw.get("nys_directory") is not None:
            db.execute("DELETE FROM nys_directory")
            db.executemany("INSERT OR REPLACE INTO nys_directory VALUES (?,?,?,?)", nys)
        db.executemany("""INSERT OR REPLACE INTO departments (neris_id, state, county, name, department_type,
            address, city, zip, time_zone, website, firefighters_volunteer, firefighters_career_ft,
            firefighters_career_pt, population_protected, station_count, unit_count, nys_fdid, nfirs_fdid,
            lon, lat, muni, psap) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", [(
            d["neris_id"], state, d["neris_id"][2:7], d.get("name"), d.get("department_type"),
            d.get("address_line_1"), d.get("city"), (d.get("zip_code") or "")[:5] or None, d.get("time_zone"),
            d.get("website"), _int(d.get("firefighters_volunteer")), _int(d.get("firefighters_career_ft")),
            _int(d.get("firefighters_career_pt")), _int(d.get("population_protected")),
            _int(d.get("station_count")), _int(d.get("unit_count")), fdid(d), None,
            d.get("_lon"), d.get("_lat"), where.find(d.get("_lon"), d.get("_lat")), psap_json(d),
        ) for d in raw["departments"] if d.get("neris_id")])
        db.executemany("INSERT OR REPLACE INTO stations VALUES (?,?,?,?,?,?,?,?,?)", [(
            s["neris_id"], s.get("department_neris_id"), s.get("station_name"),
            " ".join(x for x in (s.get("address_line_1"), s.get("address_line_2")) if x),
            s.get("city"), _int(s.get("unit_count")),
            s.get("_lon"), s.get("_lat"), where.find(s.get("_lon"), s.get("_lat")),
        ) for s in raw["stations"] if s.get("neris_id")])
        db.executemany("INSERT OR REPLACE INTO units VALUES (?,?,?,?)", [(
            u["neris_id"], u.get("department_neris_id"), u.get("station_neris_id"), u.get("type"),
        ) for u in raw["units"] if u.get("neris_id")])
        if raw.get("places") is not None:
            db.execute("DELETE FROM places WHERE state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO places VALUES (?,?,?,?,?,?,?)", [
                (p["gaz_id"], state, p["name"], p["county"], p["lon"], p["lat"], where.find(p["lon"], p["lat"]))
                for p in raw["places"]])
        if raw.get("place_dept") is not None:
            db.execute("DELETE FROM place_dept WHERE neris_id >= ? AND neris_id < ?", (lo, hi))
            db.executemany("INSERT OR REPLACE INTO place_dept (gaz_id, neris_id, share, zip) VALUES (?,?,?,?)", raw["place_dept"])
        if raw.get("muni_pop") is not None:
            db.execute("DELETE FROM muni_pop WHERE state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO muni_pop VALUES (?,?,?,?)", raw["muni_pop"])
        if raw.get("county_census") is not None:
            db.execute("DELETE FROM census_hist WHERE kind IN ('state','county') AND state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO census_hist VALUES (?,?,?,?,?,?)",
                           [(*r, state) for r in raw["county_census"]])
        if raw.get("census_hist") is not None:
            db.execute("DELETE FROM census_hist WHERE kind IN ('muni','dept') AND state=?", (state,))
            db.executemany("INSERT OR REPLACE INTO census_hist VALUES (?,?,?,?,?,?)", raw["census_hist"])
            db.execute("INSERT OR REPLACE INTO census_done VALUES (?,?)", (state, _now()))
        # firefighters as NERIS lists them today, kept for this month (the last refresh of a month stays)
        month = dt.date.today().strftime("%Y-%m")
        db.execute("""INSERT OR REPLACE INTO ff_hist SELECT neris_id, ?, firefighters_volunteer,
                      firefighters_career_ft, firefighters_career_pt FROM departments
                      WHERE neris_id >= ? AND neris_id < ?""", (month, lo, hi))
        if raw.get("dept_pop") is not None:
            db.execute("DELETE FROM dept_pop WHERE neris_id >= ? AND neris_id < ?", (lo, hi))
            db.executemany("INSERT OR REPLACE INTO dept_pop VALUES (?,?,?)", raw["dept_pop"])
        if raw.get("coverage") is not None:
            db.execute("DELETE FROM dept_muni WHERE neris_id >= ? AND neris_id < ?", (lo, hi))
            db.executemany("INSERT OR REPLACE INTO dept_muni (neris_id, muni, share, town_share) VALUES (?,?,?,?)", raw["coverage"])
        # a department without a usable location goes where most of its stations are
        db.execute("""UPDATE departments SET muni = (
                          SELECT s.muni FROM stations s WHERE s.department_neris_id = departments.neris_id
                          AND s.muni IS NOT NULL GROUP BY s.muni ORDER BY count(*) DESC LIMIT 1)
                      WHERE muni IS NULL AND neris_id >= ? AND neris_id < ?""", (lo, hi))
        # swap in the staged incidents and rebuild the monthly summary
        db.execute(f"DROP TABLE IF EXISTS {tbl}")
        db.execute(f"ALTER TABLE {tbl}_new RENAME TO {tbl}")
        db.execute(f"CREATE INDEX IF NOT EXISTS {tbl}_dept ON {tbl}(neris_id_dept, call_local)")
        db.execute(f"""INSERT INTO dept_month
            SELECT neris_id_dept, substr(call_local,1,7), type_top, count(*),
                   sum(duration), count(duration), sum(units),
                   sum(aid_direction IN ('GIVEN','BOTH')), sum(aid_direction IN ('RECEIVED','BOTH'))
            FROM {tbl} GROUP BY 1,2,3""")
    match_nfirs(db, state)


def match_nfirs(db, state):
    """Give each NERIS department its NFIRS FDID: NY by its NYS FDID (the same code), elsewhere by name
    within the county, then by a name unique in the state, then by name and city."""
    fds = [dict(r) for r in db.execute("SELECT fdid, name, city, county FROM nfirs_fd WHERE state=?", (state,))]
    if not fds:
        return 0
    have = {f["fdid"] for f in fds}
    by_county, by_name, by_city = {}, {}, {}
    for f in fds:
        k = name_key(f["name"])
        if not k:
            continue
        by_county.setdefault((f["county"], k), []).append(f["fdid"])
        by_name.setdefault(k, []).append(f["fdid"])
        by_city.setdefault((k, (f["city"] or "").upper()), []).append(f["fdid"])
    one = lambda xs: xs[0] if xs and len(xs) == 1 else None
    depts = [dict(r) for r in db.execute("SELECT neris_id, name, city, county, nys_fdid FROM departments "
                                         "WHERE state=?", (state,))]
    got = {d["neris_id"]: d["nys_fdid"] for d in depts if d["nys_fdid"] in have}   # NY: same code
    used = set(got.values())
    for d in depts:   # then by name; an FDID goes to one department only
        k = name_key(d["name"])
        if d["neris_id"] in got or not k:
            continue
        f = (one(by_county.get((d["county"][2:], k))) or one(by_name.get(k))
             or one(by_city.get((k, (d["city"] or "").upper()))))
        if f and f not in used:
            got[d["neris_id"]] = f
            used.add(f)
    out = [(got.get(d["neris_id"]), d["neris_id"]) for d in depts]
    with db:
        db.executemany("UPDATE departments SET nfirs_fdid=? WHERE neris_id=?", out)
    return sum(1 for f, _ in out if f)


def refresh_state(db, state, log=print):
    started = _now()
    with db:
        db.execute("INSERT INTO loaded_states (state, status, requested) VALUES (?, 'loading', ?) "
                   "ON CONFLICT(state) DO UPDATE SET status=CASE WHEN status='ok' THEN 'ok' ELSE 'loading' END",
                   (state, started))
    try:
        if expected_incidents(db, state) is None:
            refresh_rollups(db, log)
        raw = fetch_small(state, log, hist_due(db, state))
        if not raw["departments"]:
            raise RuntimeError(f"NERIS returned no departments for {STATE_NAMES[state]}")
        zones = {}
        tz_of = {}
        for d in raw["departments"]:
            z = d.get("time_zone") or ""
            zones.setdefault(z, zone(z))
            tz_of[d["neris_id"]] = zones[z]
        common = max(zones, key=lambda z: sum(1 for d in raw["departments"] if (d.get("time_zone") or "") == z))
        n = stage_incidents(db, state, tz_of, zones[common], log)
        expected = expected_incidents(db, state)
        if expected and abs(n - expected) > max(100, 0.005 * expected):
            raise RuntimeError(f"downloaded {n} incidents but NERIS counts {expected} for {STATE_NAMES[state]}")
        write_state(db, state, raw)
        counts = {k: len(v) if v is not None else None for k, v in raw.items()}
        counts.update(incidents=n, incidents_expected=expected)
        with db:
            db.execute("INSERT INTO refresh_log (started, finished, ok, counts, message, state) VALUES (?,?,1,?,?,?)",
                       (started, _now(), json.dumps(counts), "ok", state))
            db.execute("UPDATE loaded_states SET status='ok', loaded=?, message='ok', departments=?, incidents=? "
                       "WHERE state=?", (_now(), counts["departments"], n, state))
        log(f"{state}: refresh ok: {counts}")
        return True
    except Exception as e:
        db.rollback()
        db.execute(f"DROP TABLE IF EXISTS {inc_table(state)}_new")
        msg = f"{type(e).__name__}: {e}"
        with db:
            db.execute("INSERT INTO refresh_log (started, finished, ok, counts, message, state) VALUES (?,?,0,?,?,?)",
                       (started, _now(), None, msg, state))
            db.execute("UPDATE loaded_states SET status=CASE WHEN loaded IS NULL THEN 'failed' ELSE 'ok' END, "
                       "message=? WHERE state=?", (msg, state))
        log(traceback.format_exc())
        return False


def loaded(db, statuses=("ok", "loading", "queued", "failed")):
    q = ",".join("?" * len(statuses))
    return [r[0] for r in db.execute(f"SELECT state FROM loaded_states WHERE status IN ({q}) ORDER BY state", statuses)]


def request_state(db, state):
    """Mark a state to be loaded (the server's worker or the next refresh picks it up)."""
    with db:
        db.execute("INSERT INTO loaded_states (state, status, requested) VALUES (?, 'queued', ?) "
                   "ON CONFLICT(state) DO UPDATE SET status=CASE WHEN status IN ('ok','loading') THEN status "
                   "ELSE 'queued' END, requested=excluded.requested", (state, _now()))


def drop_state(db, state):
    lo, hi = id_range(state)
    with db:
        for t, c in (("departments", "neris_id"), ("stations", "department_neris_id"),
                     ("units", "department_neris_id"), ("dept_month", "neris_id_dept"), ("dept_muni", "neris_id"),
                     ("place_dept", "neris_id"), ("dept_pop", "neris_id")):
            db.execute(f"DELETE FROM {t} WHERE {c} >= ? AND {c} < ?", (lo, hi))
        db.execute(f"DROP TABLE IF EXISTS {inc_table(state)}")
        db.execute("DELETE FROM fcc_freq WHERE usi IN (SELECT usi FROM fcc_license WHERE state=?)", (state,))
        for t in ("nfirs_fd", "nfirs_month", "nfirs_year", "nfirs_type", "nfirs_done", "places", "fcc_license", "dept_fcc", "muni_pop", "shapes", "boundary_notes",
                  "nfirs_day", "nfirs_day_done", "dept_wx"):
            db.execute(f"DELETE FROM {t} WHERE state=?", (state,))
        db.execute("DELETE FROM wx_event WHERE ugc IN (SELECT ugc FROM wx_ugc WHERE state=?)", (state,))
        db.execute("DELETE FROM wx_ugc WHERE state=?", (state,))
        db.execute("DELETE FROM loaded_states WHERE state=?", (state,))
        db.execute("INSERT INTO refresh_log (started, finished, ok, counts, message, state) VALUES (?,?,1,NULL,?,?)",
                   (_now(), _now(), "state removed", state))


def refresh(db, nfirs_dir=None, states=None, log=print):
    """Nightly job: national counts, then every loaded state, then any new NFIRS files."""
    from . import nfirs
    ok = True
    try:
        refresh_rollups(db, log)
    except Exception:
        log(traceback.format_exc())
        ok = False
    for st in states or loaded(db):
        ok = refresh_state(db, st, log) and ok
    if nfirs_dir:
        ok = nfirs.import_dir(db, nfirs_dir, states or loaded(db, ("ok",)), log) and ok
    refresh_fcc(db, states or loaded(db, ("ok",)), log, fcc_dir=fcc_dir_of(nfirs_dir))
    refresh_psap(db, states or loaded(db, ("ok",)), log, psap_dir_of(nfirs_dir))
    refresh_weather(db, states or loaded(db, ("ok",)), log)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    compact(db, log)
    return ok


def compact(db, log=print, min_free=0.2):
    """Give back the space each night's swap of incident tables leaves unused, once it's a fifth
    of the file. Readers keep working meanwhile (WAL); it needs that much free disk for a while."""
    pages, free = db.execute("PRAGMA page_count").fetchone()[0], db.execute("PRAGMA freelist_count").fetchone()[0]
    if pages and free / pages >= min_free:
        size = db.execute("PRAGMA page_size").fetchone()[0]
        log(f"compacting the database: {free * size / 1e6:.0f} of {pages * size / 1e6:.0f} MB unused")
        db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def fcc_dir_of(nfirs_dir):
    """The FCC license file goes in a folder beside the NFIRS one (/srv/firedash/fcc)."""
    return os.path.join(os.path.dirname(os.path.abspath(nfirs_dir)), "fcc") if nfirs_dir else None


def psap_dir_of(nfirs_dir):
    """The FCC 911 registry CSV goes in a folder beside the NFIRS one (/srv/firedash/psap)."""
    return os.path.join(os.path.dirname(os.path.abspath(nfirs_dir)), "psap") if nfirs_dir else None


def refresh_weather(db, states, log=print):
    """Weather warnings for the departments' counties and zones. An extra: failures are logged only."""
    from . import weather
    try:
        return weather.refresh(db, list(states), log)
    except Exception:
        log(traceback.format_exc())
        return False


def refresh_psap(db, states, log=print, folder=None):
    """The FCC 911 registry from a CSV someone copied into `folder`. An extra: failures are logged only."""
    from . import psap
    try:
        return psap.refresh(db, list(states), folder, log)
    except Exception:
        log(traceback.format_exc())
        return False


def refresh_fcc(db, states, log=print, zip_path=None, fcc_dir=None):
    """FCC radio licenses from the weekly file someone copied into fcc_dir. An extra: failures are logged only."""
    from . import fcc
    if not zip_path and not fcc_dir:
        return True
    try:
        return fcc.refresh(db, list(states), fcc_dir, log, zip_path)
    except Exception:
        log(traceback.format_exc())
        return False


def load_queued(db, nfirs_dir=None, log=print):
    """Load every state someone has asked for. Returns the states processed."""
    from . import nfirs
    done = []
    while True:
        q = loaded(db, ("queued",))
        if not q:
            return done
        st = q[0]
        refresh_state(db, st, log)
        if nfirs_dir and os.path.isdir(nfirs_dir):
            nfirs.import_dir(db, nfirs_dir, [st], log)
        refresh_fcc(db, loaded(db, ("ok",)), log, fcc_dir=fcc_dir_of(nfirs_dir))
        if st in loaded(db, ("ok",)):
            refresh_weather(db, [st], log)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        done.append(st)


# ---------- roads for the district maps ----------
ROAD_TILE = 0.2              # degrees; a district map needs about 2-9 tiles
ROAD_MAX_AGE = 365 * 86400   # TIGER roads change once a year
_road_locks = {}
_road_locks_lock = threading.Lock()


def road_tiles(db, box, fetch=sources.map_tile, workers=4):
    """The map tiles covering box (west, south, east, north), as (tiles, missing): tiles is a list of
    sources.map_tile dicts; a tile not stored yet (or a year old, or from before water and railroads
    were added) is fetched from TIGER and stored, and one that can't be fetched is counted in missing."""
    def fresh(r):
        if not r or time.time() - r[0] >= ROAD_MAX_AGE:
            return None
        t = json.loads(r[1])
        return t if isinstance(t, dict) and t.get("v") == 2 else None

    keys = [(i, j) for i in range(math.floor(box[0] / ROAD_TILE), math.floor(box[2] / ROAD_TILE) + 1)
            for j in range(math.floor(box[1] / ROAD_TILE), math.floor(box[3] / ROAD_TILE) + 1)]
    have = {}
    for i, j in keys:
        t = fresh(db.execute("SELECT fetched, roads FROM road_tiles WHERE tile=?", (f"{i},{j}",)).fetchone())
        if t:
            have[(i, j)] = t

    def get(key):
        i, j = key
        with _road_locks_lock:
            lock = _road_locks.setdefault(key, threading.Lock())
        with lock:   # two pages wanting the same tile fetch it once
            con = sqlite3.connect(path, timeout=60)
            try:
                t = fresh(con.execute("SELECT fetched, roads FROM road_tiles WHERE tile=?", (f"{i},{j}",)).fetchone())
                if t:
                    return key, t
                t = ROAD_TILE
                roads = fetch((i * t, j * t, (i + 1) * t, (j + 1) * t))
                with con:
                    con.execute("INSERT OR REPLACE INTO road_tiles VALUES (?,?,?)",
                                (f"{i},{j}", time.time(), json.dumps(roads, separators=(",", ":"))))
                return key, roads
            except Exception:   # noqa: BLE001 - the map is drawn without this tile's roads
                return key, None
            finally:
                con.close()

    todo = [k for k in keys if k not in have]
    path = db.execute("PRAGMA database_list").fetchone()[2]   # each fetching thread opens its own connection
    if todo:
        with ThreadPoolExecutor(min(workers, len(todo))) as ex:
            for key, roads in ex.map(get, todo):
                if roads is not None:
                    have[key] = roads
    return [have[k] for k in keys if k in have], len(keys) - len(have)
