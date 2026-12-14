"""FCC radio licenses held by fire departments, and by county governments (their 911 centers).

Source: the FCC Universal Licensing System's weekly public file of private land mobile licenses
(l_LMpriv.zip, about 425 MB), which includes the Public Safety Pool. The nightly refresh downloads it
with curl twice a year (or a copy can be dropped into the FCC folder). Only active licenses whose
licensee is a fire organization or a county government in a loaded state are kept, with their transmitter locations and
frequencies. Contact names, phone numbers and emails in the file are never read.

A license is matched to a NERIS department when
  - the licensee's name, stripped of generic words (fire, district, company, inc, town of ...), has the
    same distinctive words and numbers as the department's ("Town of Ulster Fire District 5" and
    "Ulster Hose Company 5"), and one of its fixed transmitters is within NAME_KM of the department's
    headquarters or a station (or, when there are no locations to compare, its city is the
    department's, or no other department in the state has that name), or
  - one of its fixed transmitters is within SITE_M of one of the department's stations.

A license belongs to a county when its licensee is the county government by name ("ULSTER, COUNTY OF",
"County of Dutchess", "Cayuga County 911 Communications"), not a school, college or business that
carries the county's name. Those whose name says 911, emergency communications, dispatch,
emergency management, fire (the county fire coordinator) or sheriff are marked as the 911 / emergency group; many counties hold their 911
center's licenses under the plain county name, so the rest are kept too.
"""

import io
import math
import os
import re
import subprocess
import time
import zipfile

URL = "https://data.fcc.gov/download/pub/uls/complete/l_LMpriv.zip"
NAME_KM = 25
SITE_M = 200

_FIREWORDS = re.compile(r"\b(FIRE|HOSE|ENGINE|LADDER|F\s?D|FIREMEN|FIREMENS|FIREMAN)\b")
_PUNCT = re.compile(r"[^A-Z0-9 ]+")
LOADER = "2"   # bump when read() keeps more: the next refresh then reads the FCC file again
_NOT_GOV = re.compile(r"\b(BOCES|COLLEGE|UNIVERSITY|SCHOOLS?|SCHOOL DISTRICT|RESOURCE RECOVERY|AGRICULTURAL|SOCIETY|"
                      r"ASSOCIATION|ASSN|INC|CORP|CORPORATION|LLC|LTD|CLUB|HOSPITAL|MEDICAL CENTER|CHAMBER|"
                      r"RAILROAD|COUNTRY|PARAMEDICS|AMBULANCE|AUTHORITY|EDUCATION|COOP|COOPERATIVE)\b")
_EMERG = re.compile(r"\b(911|9 1 1|E911|EMERGENCY|DISPATCH|PSAP|COMMUNICATIONS? CENTER|FIRE|MUTUAL AID|EMO|OEM|EMS|SHERIFFS?)\b")


def county_matchers(states, counties, state_fips):
    """{state: [(regex, fips5)]}: a county government's names as licensees write them."""
    out = {}
    for st in states:
        sf = state_fips[st]
        for cf, cname in counties.get(sf, {}).items():
            m = re.fullmatch(r"(.+?) (County|Parish|Borough)", cname)
            if not m:
                continue
            base, word = _PUNCT.sub(" ", m.group(1).upper()).split(), m.group(2).upper()
            alts = {" ".join(base)} | {" ".join("SAINT" if w == "ST" else w for w in base)}
            alt = "|".join(re.escape(a) for a in sorted(alts))
            rx = re.compile(rf"^(THE )?({word} OF ({alt})\b|({alt}) {word}\b)")
            out.setdefault(st, []).append((rx, sf + cf))
    return out


def county_of(name, st, matchers):
    """(fips5, '911' or 'other') when the licensee is a county government, else None."""
    n = " ".join(_PUNCT.sub(" ", name.upper()).split())
    if _NOT_GOV.search(n):
        return None
    for rx, fips in matchers.get(st, ()):
        if rx.search(n):
            return fips, "911" if _EMERG.search(n) else "other"
    return None
_GENERIC = set("""FIRE FIREMEN FIREMENS FIREMAN DISTRICT DIST DEPARTMENT DEPT DEPTS CO COMPANY COMPANIES CORP CORPORATION
INC INCORPORATED VOLUNTEER VOLUNTEERS VOL VOLS THE OF TOWN TOWNSHIP VILLAGE CITY HOSE ENGINE LADDER HOOK AND NO NUMBER
ASSOCIATION ASSN ASSOC FD F D BOARD COMMISSIONERS COMMISSIONER COMM COMMISSION PROTECTION SERVICE SERVICES INC LLC
EMERGENCY RESCUE SQUAD AMBULANCE EMS STATION STA NY NEW YORK OF""".split())
_SUBST = {"ST": "SAINT", "STE": "SAINT", "MT": "MOUNT", "FT": "FORT", "PT": "POINT", "N": "NORTH", "S": "SOUTH",
          "E": "EAST", "W": "WEST", "1ST": "1", "2ND": "2", "3RD": "3", "4TH": "4", "5TH": "5", "ONE": "1", "TWO": "2",
          "THREE": "3", "FOUR": "4", "FIVE": "5", "SIX": "6", "SEVEN": "7", "EIGHT": "8", "NINE": "9", "TEN": "10"}


def name_key(name):
    """The distinctive words of a fire organization's name, as a frozenset."""
    s = _PUNCT.sub(" ", (name or "").upper().replace("&", " AND ").replace(".", " "))
    return frozenset(_SUBST.get(w, w).lstrip("0") or "0" for w in s.split() if _SUBST.get(w, w) not in _GENERIC)


# words that make a different place of the same name: North Massapequa is not Massapequa
_QUALIFIERS = {"NORTH", "SOUTH", "EAST", "WEST", "UPPER", "LOWER", "OLD", "NEW", "GREAT", "LITTLE", "CENTER",
               "CENTRAL", "PORT", "MOUNT", "LAKE", "FALLS", "HEIGHTS", "BEACH", "VALLEY", "HILLS", "ISLAND", "POINT"}


def names_match(a, b):
    """Same distinctive words; or one name's words inside the other's, with the same numbers and the
    extra words not a qualifier like North or Lake. A number on one side only is allowed when the
    words are otherwise the same ("Hurley" and "Hurley Fire District 1")."""
    if not a or not b:
        return False
    if a == b:
        return True
    nums = lambda k: {w for w in k if w.isdigit()}
    words = lambda k: {w for w in k if not w.isdigit()}
    na, nb = nums(a), nums(b)
    if na != nb:
        return bool(na) != bool(nb) and words(a) == words(b) and bool(words(a))
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    return small <= big and bool(words(small)) and not ((big - small) & _QUALIFIERS)


def _km(lat1, lon1, lat2, lon2):
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    return 6371 * math.hypot(x, math.radians(lat2 - lat1))


def mode(emission):
    """A plain name for an FCC emission designator."""
    e = (emission or "").upper()
    if "F3E" in e:
        return "Analog FM"
    if e.startswith("8K10") or e.startswith("8K30"):
        return "Digital (P25)"
    if e.startswith("7K60"):
        return "Digital (DMR)"
    if e.startswith("4K00"):
        return "Digital (NXDN)"
    if "F1E" in e or "F1D" in e or "G1E" in e or "D1" in e or "F7" in e:
        return "Digital"
    if "F2D" in e or "F1D" in e:
        return "Data"
    return e or None


# --------------------------------------------------------------------------- read

def _rows(z, name):
    with z.open(name) as f:
        for line in io.TextIOWrapper(f, encoding="latin-1", newline=""):
            yield line.rstrip("\r\n").split("|")


def _dms(d, m, s, h):
    try:
        v = float(d) + float(m or 0) / 60 + float(s or 0) / 3600
    except ValueError:
        return None
    return -v if h in ("S", "W") else v


def read(zip_path, states, counties=None):
    """Active licenses of fire organizations, and of county governments when `counties` (from
    county_matchers) is given, in `states`:
    {usi: {call_sign, name, city, state, service, grant, expire, sites: [(lat, lon, city)], freqs: [...],
           county: (fips5, kind) or None}}"""
    states = set(states)
    counties = counties or {}
    z = zipfile.ZipFile(zip_path)
    lic = {}
    for r in _rows(z, "EN.dat"):
        # the licensee row only (entity type L); its name, city and state
        if len(r) > 17 and r[5] == "L" and r[17] in states:
            cty = county_of(r[7], r[17], counties)
            if cty or _FIREWORDS.search(_PUNCT.sub(" ", r[7].upper())):
                lic[r[1]] = {"name": r[7].strip(), "city": r[16].strip().title(), "state": r[17], "county": cty}
    for r in _rows(z, "HD.dat"):
        u = lic.get(r[1])
        if u is not None:
            if r[5] != "A":
                del lic[r[1]]
            else:
                u.update(call_sign=r[4], service=r[6], grant=r[7], expire=r[8], sites=[], freqs={})
    lic = {k: v for k, v in lic.items() if "call_sign" in v}
    for r in _rows(z, "LO.dat"):
        u = lic.get(r[1])
        if u is not None and r[6] in ("F", "P") and len(r) > 26:   # fixed or temporary-fixed site with coordinates
            lat, lon = _dms(r[19], r[20], r[21], r[22]), _dms(r[23], r[24], r[25], r[26])
            if lat is not None and lon is not None:
                u["sites"].append((lat, lon, r[12].strip().title()))
    for r in _rows(z, "FR.dat"):
        u = lic.get(r[1])
        if u is not None and len(r) > 16:
            try:
                fq = round(float(r[10]), 5)
            except ValueError:
                continue
            pw = r[15] or r[16]
            key = (fq, r[8])
            if key not in u["freqs"]:
                u["freqs"][key] = {"mhz": fq, "class": r[8], "watts": float(pw) if pw else None, "emission": None}
    for r in _rows(z, "EM.dat"):
        u = lic.get(r[1])
        if u is not None and len(r) > 8:
            try:
                fq = round(float(r[7]), 5)
            except ValueError:
                continue
            for (f, _), v in u["freqs"].items():
                if f == fq and not v["emission"]:
                    v["emission"] = r[9] if len(r) > 9 and r[9] else r[8]
    for v in lic.values():
        v["freqs"] = sorted(v["freqs"].values(), key=lambda x: (x["mhz"], x["class"]))
    return lic


# --------------------------------------------------------------------------- match

def match(lic, depts, stations):
    """[(neris_id, usi, how)]. depts: [{neris_id, name, city, lat, lon}]; stations: [(neris_id, lat, lon)]."""
    pts = {}
    for d in depts:
        if d["lat"] is not None:
            pts.setdefault(d["neris_id"], []).append((d["lat"], d["lon"]))
    for n, la, lo in stations:
        if la is not None:
            pts.setdefault(n, []).append((la, lo))
    keys = [(d["neris_id"], name_key(d["name"]), (d["city"] or "").strip().upper()) for d in depts]
    seen = {}
    for _, k, _ in keys:
        seen[k] = seen.get(k, 0) + 1
    unique = {k: n == 1 for k, n in seen.items()}
    out = {}
    for usi, L in lic.items():
        lk = name_key(L["name"])
        cities = {L["city"].upper()} | {c.upper() for _, _, c in L["sites"] if c}
        best, named = None, False
        for nid, dk, city in keys:
            if not names_match(lk, dk):
                continue
            named = True
            dist = min((_km(a, b, c, e) for a, b, _ in L["sites"] for c, e in pts.get(nid, [])), default=None)
            if dist is not None:
                if dist > NAME_KM:
                    continue
            elif city in cities or (lk == dk and unique[dk]):
                # no locations to compare: the same city, or the only department of that exact name
                dist = NAME_KM
            else:
                continue
            score = (0 if lk == dk else 1, dist)
            if best is None or score < best[0]:
                best = (score, nid)
        if best:
            out[usi] = (best[1], "name")
            continue
        if named:   # it's another department's license, just farther away than expected
            continue
        # no name match: a fixed transmitter at one of a department's stations
        near = None
        for a, b, _ in L["sites"]:
            for nid, ps in pts.items():
                for c, e in ps:
                    dm = _km(a, b, c, e) * 1000
                    if dm <= SITE_M and (near is None or dm < near[0]):
                        near = (dm, nid)
        if near:
            out[usi] = (near[1], "site")
    return [(nid, usi, how) for usi, (nid, how) in out.items()]


# --------------------------------------------------------------------------- refresh step

MAX_AGE_DAYS = 182   # download a fresh license file twice a year


def refresh(db, states, folder, log=print, zip_path=None):
    """Rebuild the license tables for `states`:
    - from l_LMpriv.zip in `folder` (or zip_path) when someone copied in a file newer than the last one read;
    - otherwise by downloading the FCC's file when the loaded licenses are over MAX_AGE_DAYS old or a
      state is new. The download uses curl, as itself (the FCC's server refuses Python's downloader;
      if it ever refuses curl too, this says so and the file can still be copied in by hand).
    Keeps the previous tables whenever there's no file or it can't be read."""
    if not states:
        return True
    done = db.execute("SELECT value FROM fcc_meta WHERE key='file_time'").fetchone()
    have = {r[0] for r in db.execute("SELECT DISTINCT state FROM fcc_license")}
    zip_path = zip_path or (os.path.join(folder, "l_LMpriv.zip") if folder else None)
    if zip_path and os.path.exists(zip_path):
        when = os.path.getmtime(zip_path)
        loader = db.execute("SELECT value FROM fcc_meta WHERE key='loader'").fetchone()
        if not (done and float(done[0]) >= when and set(states) <= have and loader and loader[0] == LOADER):
            return _load_from(db, states, zip_path, log, when)
    age = (time.time() - float(done[0])) / 86400 if done else None
    loader = db.execute("SELECT value FROM fcc_meta WHERE key='loader'").fetchone()
    if loader is None or loader[0] != LOADER:
        log("FCC: this version also keeps county 911 licenses; reading a fresh FCC file")
    elif age is not None and age < MAX_AGE_DAYS and set(states) <= have:
        log(f"FCC: licenses are from a file {age:.0f} days old; the next download is at {MAX_AGE_DAYS} days")
        return True
    tmp = _download(db, log)
    if not tmp:
        return True
    try:
        return _load_from(db, states, tmp, log, time.time())
    finally:
        os.remove(tmp)


def _load_from(db, states, path, log, when):
    ok = _load(db, states, path, log)
    if ok:
        db.execute("INSERT OR REPLACE INTO fcc_meta VALUES ('file_time', ?)", (str(when),))
        db.execute("INSERT OR REPLACE INTO fcc_meta VALUES ('loader', ?)", (LOADER,))
        db.commit()
    return ok


def _download(db, log):
    """Download the license file (about 425 MB) next to the database; its path, or None."""
    folder = os.path.dirname(db.execute("PRAGMA database_list").fetchone()[2])
    tmp = os.path.join(folder, "l_LMpriv.download.zip")
    log(f"FCC: downloading {URL} ...")
    try:
        r = subprocess.run(["curl", "-fsSL", "--retry", "2", "--max-time", "3600", "-o", tmp, URL],
                           capture_output=True, text=True)
    except FileNotFoundError:
        log(f"FCC: curl isn't installed; download {URL} by hand and copy it into the fcc folder")
        return None
    if r.returncode != 0 or not zipfile.is_zipfile(tmp):
        log(f"FCC: download failed ({r.stderr.strip() or 'not a zip file'}); keeping the licenses already loaded. "
            f"The file can also be downloaded by hand from {URL} and copied into the fcc folder.")
        if os.path.exists(tmp):
            os.remove(tmp)
        return None
    log(f"  {os.path.getsize(tmp) / 1e6:.0f} MB")
    return tmp


def _load(db, states, zip_path, log):
    try:
        log(f"FCC: reading licenses for {', '.join(sorted(states))} ...")
        from . import store
        lic = read(zip_path, states, county_matchers(states, store.COUNTIES, {s: store.STATES[s][0] for s in states}))
        log(f"  {sum(1 for L in lic.values() if not L['county'])} active fire-organization licenses, "
            f"{sum(1 for L in lic.values() if L['county'])} county-government licenses")
        rows = []
        for st in states:
            depts = [dict(zip(("neris_id", "name", "city", "lat", "lon"), r)) for r in db.execute(
                "SELECT neris_id, name, city, lat, lon FROM departments WHERE state=?", (st,))]
            stations = db.execute("""SELECT s.department_neris_id, s.lat, s.lon FROM stations s
                                     JOIN departments d ON d.neris_id = s.department_neris_id WHERE d.state=?""", (st,)).fetchall()
            # a county license goes through the department match too: county-run fire agencies
            # (Suffolk County Fire, Rescue and Emergency Services) are NERIS departments themselves
            # (only those with a fire word in the name, as for any license; "ULSTER, COUNTY OF" is not a department)
            m = match({k: v for k, v in lic.items() if v["state"] == st and _FIREWORDS.search(_PUNCT.sub(" ", v["name"].upper()))},
                      depts, stations)
            log(f"  {st}: {len(m)} licenses matched to {len({x[0] for x in m})} departments")
            rows += [(st, *x) for x in m]
        crow = [(L["state"], L["county"][0], usi, L["county"][1]) for usi, L in lic.items() if L["county"]]
    except Exception as e:   # noqa: BLE001 - an extra; keep what was there
        log(f"  FCC licenses skipped: {e}")
        return False
    q = ",".join("?" * len(states))
    with db:
        db.execute(f"DELETE FROM fcc_freq WHERE usi IN (SELECT usi FROM fcc_license WHERE state IN ({q}))", tuple(states))
        db.execute(f"DELETE FROM fcc_license WHERE state IN ({q})", tuple(states))
        db.execute(f"DELETE FROM dept_fcc WHERE state IN ({q})", tuple(states))
        db.execute(f"DELETE FROM county_fcc WHERE state IN ({q})", tuple(states))
        def put(usi, st):
            L = lic[usi]
            site = L["sites"][0] if L["sites"] else (None, None, None)
            db.execute("INSERT OR REPLACE INTO fcc_license VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (int(usi), st, L["call_sign"], L["name"], L["city"], L["service"], L["grant"], L["expire"],
                        site[0], site[1], len(L["sites"])))
            db.executemany("INSERT OR REPLACE INTO fcc_freq VALUES (?,?,?,?,?)",
                           [(int(usi), f["mhz"], f["class"], f["watts"], f["emission"]) for f in L["freqs"]])
        for st, nid, usi, how in rows:
            put(usi, st)
            db.execute("INSERT OR REPLACE INTO dept_fcc VALUES (?,?,?,?)", (nid, int(usi), how, st))
        for st, fips, usi, kind in crow:
            put(usi, st)
            db.execute("INSERT OR REPLACE INTO county_fcc VALUES (?,?,?,?)", (fips, int(usi), kind, st))
    return True
