"""The FCC's 911 Master PSAP Registry: the name, county and city of every 911 center (PSAP).

Source: https://www.fcc.gov/general/9-1-1-master-psap-registry, "Download the FCC Master PSAP
Registry File (csv)". The FCC's server refuses automated downloads, so the file is downloaded in a
browser and copied into the PSAP folder (/srv/firedash/psap on a server install); the nightly refresh
reads it when it's newer than the last one read. Only the columns named below are read.
"""

import csv
import glob
import io
import os
import re

from . import store

# header words -> our field; the registry's column names have changed between versions, so match loosely
_COLS = {"id": ("psap id", "fcc id", "id"), "name": ("psap name", "name"), "state": ("state",),
         "county": ("county",), "city": ("city",), "change": ("type of change", "change"),
         "modified": ("date last modified", "last modified", "modified", "date")}


def _columns(header):
    h = [re.sub(r"\s+", " ", (c or "").strip().lower()) for c in header]
    out = {}
    for field, names in _COLS.items():
        for name in names:   # the most specific name first
            hit = next((i for i, c in enumerate(h) if c == name), None)
            if hit is None:
                hit = next((i for i, c in enumerate(h) if name in c and i not in out.values()), None)
            if hit is not None:
                out[field] = hit
                break
    return out


def _county_key(name):
    s = re.sub(r"[^A-Z0-9 ]", " ", (name or "").upper())
    s = re.sub(r"\b(COUNTY|PARISH|BOROUGH)\b", " ", s)
    return " ".join({"ST": "SAINT"}.get(w, w) for w in s.split())


def read(path, states):
    """[(state, psap_id, name, county_fips or None, city, change, modified)] for `states`."""
    with open(path, "rb") as f:
        text = f.read().decode("utf-8-sig", errors="replace")
    rows = csv.reader(io.StringIO(text))
    header = next(rows, [])
    for _ in range(40):   # a title and a legend of change codes come before the header
        if {"state", "county"} <= set(_columns(header)):
            break
        header = next(rows, [])
    col = _columns(header)
    if not {"name", "state", "county"} <= set(col):
        raise ValueError(f"no PSAP name / state / county columns in {os.path.basename(path)}: {header[:8]}")
    want = set(states)
    by_name = {st: {_county_key(n): store.STATES[st][0] + f for f, n in store.COUNTIES.get(store.STATES[st][0], {}).items()}
               for st in want}
    get = lambda r, k: r[col[k]].strip() if k in col and col[k] < len(r) else ""  # noqa: E731
    out = []
    for r in rows:
        st = get(r, "state").upper()
        if st not in want or not get(r, "name") or get(r, "change").upper() == "O":
            continue   # O: orphaned, no longer answers 911 calls
        out.append((st, get(r, "id") or None, get(r, "name"), by_name[st].get(_county_key(get(r, "county"))),
                    get(r, "city").title() or None, get(r, "change") or None, get(r, "modified") or None))
    return out


def newest(folder):
    files = glob.glob(os.path.join(folder, "*.csv")) if folder and os.path.isdir(folder) else []
    return max(files, key=os.path.getmtime) if files else None


def refresh(db, states, folder, log=print):
    """Read the newest registry CSV in `folder` when it's newer than the last one read."""
    path = newest(folder)
    if not path or not states:
        return True
    done = db.execute("SELECT value FROM fcc_meta WHERE key='psap_file_time'").fetchone()
    when = os.path.getmtime(path)
    have = {r[0] for r in db.execute("SELECT DISTINCT state FROM psap")}
    if done and float(done[0]) >= when and set(states) <= have:
        return True
    try:
        rows = read(path, states)
    except Exception as e:   # noqa: BLE001 - an extra; keep what was there
        log(f"PSAP registry skipped: {e}")
        return False
    q = ",".join("?" * len(states))
    with db:
        db.execute(f"DELETE FROM psap WHERE state IN ({q})", tuple(states))
        db.executemany("INSERT INTO psap VALUES (?,?,?,?,?,?,?)", rows)
        db.execute("INSERT OR REPLACE INTO fcc_meta VALUES ('psap_file_time', ?)", (str(when),))
    log(f"PSAP registry: {len(rows)} 911 centers in {', '.join(sorted(states))}, "
        f"{sum(1 for r in rows if r[3])} placed in a county ({os.path.basename(path)})")
    return True
