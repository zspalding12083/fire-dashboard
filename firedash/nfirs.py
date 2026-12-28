"""Import NFIRS history (NFIRS 5.0: 1999/2000-2025) from the yearly national zip files FEMA publishes.

FEMA's site does not allow scripted downloads, so the zips are downloaded in a browser and copied into
the NFIRS folder (see STATUS.md). Each zip is read straight from disk (nothing is unpacked) and only the
loaded states are kept, as monthly counts per department and incident category plus yearly counts per
incident type. A zip is read again only for a state it has not been read for yet, so loading a new
state later picks up its history from the same files.

Files used from each release (text with a header row: comma-separated with a .csv or .csv.YEAR name up to
about 2013, caret-delimited .txt after): basicincident (one row per
incident exposure; only exposure 0 is counted, so each incident counts once), fdheader (the department list)
and codelookup (incident type names). The 1980s-1998 releases are NFIRS 4.1: dBase files holding fire
incidents only, read by read_41.
"""
import concurrent.futures
import csv
import glob
import datetime as dt
import io
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import traceback
import zipfile

# NFIRS incident type series (first digit of INC_TYPE)
CATS = {"1": "Fire", "2": "Overpressure / explosion", "3": "Rescue & EMS", "4": "Hazardous condition",
        "5": "Service call", "6": "Good intent", "7": "False alarm", "8": "Severe weather", "9": "Special"}


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Unsupported(Exception):
    """A zip this importer cannot read and should not retry (an older NFIRS format)."""


DAYS_FROM = 2014   # calls per day are kept from this year on, to compare with weather warnings
SETTLE = 600   # a zip changed in the last 10 minutes may still be copying in


def zips(folder):
    if not folder or not os.path.isdir(folder):
        return []
    return sorted(os.path.join(folder, f) for f in os.listdir(folder) if f.lower().endswith(".zip"))


def only_state(name):
    """The state a one-state zip written by write_extracts holds (nfirs_ny_2014.zip -> NY), or None for a
    national file. Such a zip must not be read for other states: it would replace their year with nothing."""
    m = re.fullmatch(r"nfirs_([a-z]{2})_\d{4}\.zip", name, re.I)
    return m.group(1).upper() if m else None


DEFLATE64 = 9   # used for the big files in the 2020+ releases; Python's zipfile cannot read it


class _unzip_pipe:
    """A member compressed with Deflate64, streamed through Info-ZIP's unzip (which supports it)."""

    def __init__(self, zip_path, name):
        if not shutil.which("unzip"):
            raise RuntimeError("this file needs the 'unzip' program (apt install unzip)")
        self.proc = subprocess.Popen(["unzip", "-p", "-qq", zip_path, glob.escape(name)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def __enter__(self):
        return self.proc.stdout

    def __exit__(self, *exc):
        self.proc.stdout.close()
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        err = self.proc.stderr.read().decode("latin-1").strip()
        self.proc.stderr.close()
        if exc[0] is None and self.proc.returncode not in (0, -9):
            raise RuntimeError(f"unzip failed ({self.proc.returncode}): {err[:300]}")


def _members(zf, zip_path, tmp, depth=0):
    """(basename, opener) for every file in a zip, looking inside nested zips too."""
    for info in zf.infolist():
        if info.is_dir():
            continue
        path = info.filename.replace("\\", "/")
        base = path.rsplit("/", 1)[-1].lower()
        if path.startswith("__MACOSX/") or base.startswith("._"):   # macOS metadata, not real files
            continue
        if base.endswith(".zip") and depth < 2:
            # copy a nested zip to disk first: opened in place, every seek re-reads the compressed stream
            fd, inner_path = tempfile.mkstemp(suffix=".zip", dir=tmp)
            with zf.open(info) as src, os.fdopen(fd, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            yield from _members(zipfile.ZipFile(inner_path), inner_path, tmp, depth + 1)
        elif info.compress_type == DEFLATE64:
            yield base, (lambda zp=zip_path, name=info.filename: _unzip_pipe(zp, name))
        else:
            yield base, (lambda zf=zf, info=info: zf.open(info))


def _find(members, stem):
    for base, opener in members:
        # seen: basicincident.txt, basicincident_2016.txt, basicincident.csv, basicincident.csv.2010
        if re.fullmatch(stem + r"(_\d{4})?\.(txt|csv)(\.\d{4})?", base):
            return opener
    return None


def _reader(binary):
    """Rows (lists of str) from a caret- or comma-delimited text file, header first (upper-cased)."""
    text = io.TextIOWrapper(binary, encoding="latin-1", newline="")
    head = text.readline().rstrip("\r\n")
    delim = "^" if "^" in head else ","
    cols = [c.strip().strip('"').upper() for c in head.split(delim)]
    if delim == "^":
        rows = (line.rstrip("\r\n").split("^") for line in text)
    else:
        rows = csv.reader(text)
    return cols, delim, text, rows


def _clean(v):
    return v.strip().strip('"').strip() if v else ""


def _date(v):
    """INC_DATE -> (year, 'YYYY-MM') from MMDDYYYY, M/D/YYYY or YYYY-MM-DD."""
    v = _clean(v)
    if re.fullmatch(r"\d{7,8}", v):
        v = v.zfill(8)
        return int(v[4:8]), f"{v[4:8]}-{v[0:2]}"
    m = re.match(r"(\d{4})-(\d{2})", v)
    if m:
        return int(m.group(1)), f"{m.group(1)}-{m.group(2)}"
    m = re.match(r"(\d{1,2})/\d{1,2}/(\d{4})", v)
    if m:
        return int(m.group(2)), f"{m.group(2)}-{int(m.group(1)):02d}"
    return None, None


def _day(v):
    """INC_DATE -> 'YYYY-MM-DD', or None."""
    v = _clean(v)
    if re.fullmatch(r"\d{7,8}", v):
        v = v.zfill(8)
        y, m, d = v[4:8], v[0:2], v[2:4]
    elif re.match(r"\d{4}-\d{2}-\d{2}", v):
        y, m, d = v[:4], v[5:7], v[8:10]
    elif re.match(r"\d{1,2}/\d{1,2}/\d{4}", v):
        m, d, y = v[:10].split()[0].split("/")
    else:
        return None
    try:
        return dt.date(int(y), int(m), int(d)).isoformat()
    except ValueError:
        return None


def _stamp(v):
    """ALARM / ARRIVAL (MMDDYYYYHHMM, or ISO) -> minutes since epoch, or None."""
    v = _clean(v)
    try:
        if re.fullmatch(r"\d{11,12}", v):
            v = v.zfill(12)
            t = dt.datetime(int(v[4:8]), int(v[0:2]), int(v[2:4]), int(v[8:10]), int(v[10:12]))
        elif re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", v):
            t = dt.datetime.fromisoformat(v[:16].replace(" ", "T"))
        else:
            return None
    except ValueError:
        return None
    return int(t.timestamp() // 60)


def read_zip(path, states, log, tmp_parent=None):
    """Scan one yearly zip for the given states. Returns {fd, month, type, codes, rows, years}.
    Nested zips are copied to a temporary folder under tmp_parent (up to about 1.5 GB) while it runs."""
    with tempfile.TemporaryDirectory(prefix="nfirs-", dir=tmp_parent) as tmp:
        return _read_zip(path, set(states), log, tmp)


def _read_zip(path, want, log, tmp):
    with zipfile.ZipFile(path) as zf:
        members = list(_members(zf, path, tmp))
        out = {"fd": {}, "month": {}, "type": {}, "codes": [], "rows": 0, "years": set(), "day": {}}

        op = _find(members, "codelookup")
        if op:
            with op() as f:
                cols, _, _, rows = _reader(f)
                ix = {c: i for i, c in enumerate(cols)}
                if {"FIELDID", "CODE_VALUE", "CODE_DESCR"} <= ix.keys():
                    for r in rows:
                        if len(r) >= len(cols) and _clean(r[ix["FIELDID"]]).upper() == "INC_TYPE":
                            out["codes"].append(("INC_TYPE", _clean(r[ix["CODE_VALUE"]]), _clean(r[ix["CODE_DESCR"]])))

        op = _find(members, "fdheader")
        if op:
            with op() as f:
                cols, _, _, rows = _reader(f)
                ix = {c: i for i, c in enumerate(cols)}
                g = lambda r, c: _clean(r[ix[c]]) if c in ix and ix[c] < len(r) else ""
                for r in rows:
                    st = g(r, "STATE").upper()
                    if st not in want:
                        continue
                    fdid = g(r, "FDID")
                    num = lambda c: int(g(r, c)) if g(r, c).isdigit() else None
                    rec = (g(r, "FD_NAME"), g(r, "FD_CITY"), g(r, "FD_ZIP")[:5], g(r, "FD_FIP_CTY").zfill(3) if g(r, "FD_FIP_CTY") else None,
                           num("NO_STATION"), num("NO_PD_FF"), num("NO_VOL_FF"))
                    old = out["fd"].get((st, fdid))
                    # some releases list a department twice, once without its counts: keep the fuller row
                    if not old or sum(x is not None for x in rec) > sum(x is not None for x in old):
                        out["fd"][(st, fdid)] = rec

        op = _find(members, "basicincident")
        if not op and any(b == "incident.dbf" for b, _ in members):
            return read_41(path, members, want, out, log)
        if not op:   # e.g. a hazmat-only or other module zip rather than the yearly incident release
            raise Unsupported(f"{os.path.basename(path)}: no basicincident file inside (not an "
                              "'All Incidents' release?)")
        with op() as f:
            cols, delim, text, rows = _reader(f)
            ix = {c: i for i, c in enumerate(cols)}
            if ix.get("STATE") == 0:
                # cheap text test before parsing: national files are ~30M lines, a state is a few percent
                starts = tuple(f"{s}{delim}" for s in want) + tuple(f'"{s}"{delim}' for s in want)
                lines = (line for line in text if line.startswith(starts))
                rows = ((line.rstrip("\r\n").split("^") for line in lines) if delim == "^"
                        else csv.reader(lines))
            for need in ("STATE", "FDID", "INC_DATE", "INC_TYPE"):
                if need not in ix:
                    raise RuntimeError(f"{os.path.basename(path)}: basicincident has no {need} column ({cols[:12]})")
            i_st, i_fd, i_date, i_type = ix["STATE"], ix["FDID"], ix["INC_DATE"], ix["INC_TYPE"]
            i_exp, i_alarm, i_arr = ix.get("EXP_NO"), ix.get("ALARM"), ix.get("ARRIVAL")
            width = max(ix.values()) + 1
            t0, seen = time.time(), 0
            for r in rows:
                seen += 1
                if seen % 500_000 == 0:
                    log(f"  {os.path.basename(path)}: {out['rows']:,} incidents so far, {time.time() - t0:.0f} s")
                if len(r) < width:
                    continue
                st = _clean(r[i_st]).upper()
                if st not in want:
                    continue
                if i_exp is not None and _clean(r[i_exp]) not in ("0", ""):
                    continue
                year, month = _date(r[i_date])
                if not year:
                    continue
                fdid, it = _clean(r[i_fd]), _clean(r[i_type])
                cat = CATS.get(it[:1], "Other") if it else "Not recorded"
                resp = None
                if i_alarm is not None and i_arr is not None:
                    a, b = _stamp(r[i_alarm]), _stamp(r[i_arr])
                    if a is not None and b is not None and 0 <= b - a <= 120:
                        resp = b - a
                k = (st, fdid, month, cat)
                m = out["month"].get(k)
                if m is None:
                    m = out["month"][k] = [0, 0, 0]
                m[0] += 1
                if resp is not None:
                    m[1] += resp
                    m[2] += 1
                tk = (st, fdid, year, it or None)
                out["type"][tk] = out["type"].get(tk, 0) + 1
                day = _day(r[i_date]) if year >= DAYS_FROM else None
                if day:
                    out["day"].setdefault((st, fdid, day), {}).setdefault(it, 0)
                    out["day"][(st, fdid, day)][it] += 1
                out["rows"] += 1
                out["years"].add(year)
            log(f"  {os.path.basename(path)}: {out['rows']:,} incidents kept for {', '.join(sorted(want))}")
        return out


# ---------- NFIRS 4.1 (the 1980s to 1998 releases) ----------
# dBase files. INCIDENT.DBF holds the fire incident records only (record type 10), so these years count
# fires; INCID01.DBF is the department header. Situation-found codes (TSF, 2 digits) group by first
# digit like the later incident types, and are stored as "41-<code>" so they never collide with them.
CODES_41 = os.path.join(os.path.dirname(__file__), "nfirs41_codes.json")
PREFIX_41 = "41-"


def _dbf(f):
    """(row count, record length, {field: (start, end)}) for a dBase file, leaving f at the first record."""
    head = f.read(32)
    n, hl, rl = struct.unpack("<IHH", head[4:12])
    rest = f.read(hl - 32)
    fields, p = {}, 1   # byte 0 of each record is the deleted flag
    for k in range(0, len(rest) - 31, 32):
        d = rest[k:k + 32]
        if d[0] == 0x0D:
            break
        fields[d[:11].split(b"\0")[0].decode("latin-1").upper()] = (p, p + d[16])
        p += d[16]
    return n, rl, fields


def _dbf_rows(opener, need):
    """Records of a dBase file as dicts of the `need` fields (stripped text)."""
    with opener() as f:
        n, rl, fields = _dbf(f)
        missing = [c for c in need if c not in fields]
        if missing:
            raise RuntimeError(f"dBase file has no {missing} field ({list(fields)[:12]})")
        spans = [(c, *fields[c]) for c in need]
        for _ in range(n):
            r = f.read(rl)
            if len(r) < rl:
                return
            if r[:1] == b"*":   # deleted record
                continue
            yield {c: r[a:b].decode("latin-1").strip() for c, a, b in spans}


def _hhmm(v):
    return int(v[:-2] or 0) * 60 + int(v[-2:]) if v.isdigit() and len(v) >= 3 and int(v[-2:]) < 60 else None


def read_41(path, members, want, out, log):
    name = os.path.basename(path)
    with open(CODES_41) as f:
        out["codes"] = [("INC_TYPE", PREFIX_41 + k, v) for k, v in json.load(f).items()]
    head = next((op for b, op in members if b == "incid01.dbf"), None)
    if head:
        num = lambda v: int(v) if v.isdigit() else None
        for r in _dbf_rows(head, ("STATE", "FDID", "FD_NAME", "ZIP", "FIPS_CO", "NPV", "NVPPC", "NVNP")):
            st = r["STATE"].upper()
            if st not in want:
                continue
            vol = [x for x in (num(r["NVPPC"]), num(r["NVNP"])) if x is not None]
            out["fd"][(st, r["FDID"])] = (r["FD_NAME"], "", r["ZIP"][:5], r["FIPS_CO"].zfill(3) if r["FIPS_CO"].isdigit() else None,
                                         None, num(r["NPV"]), sum(vol) if vol else None)
    inc = next(op for b, op in members if b == "incident.dbf")
    t0 = time.time()
    for r in _dbf_rows(inc, ("STATE", "FDID", "EXP_NO", "I_MON", "I_YEAR", "TSF", "ALARM", "TOA")):
        st = r["STATE"].upper()
        if st not in want or r["EXP_NO"].strip("0"):
            continue
        if not (r["I_YEAR"].isdigit() and r["I_MON"].isdigit() and 1 <= int(r["I_MON"]) <= 12):
            continue
        year = 1900 + int(r["I_YEAR"]) if len(r["I_YEAR"]) == 2 else int(r["I_YEAR"])
        month = f"{year}-{int(r['I_MON']):02d}"
        tsf = r["TSF"]
        cat = CATS.get(tsf[:1], "Other") if tsf else "Not recorded"
        a, b = _hhmm(r["ALARM"]), _hhmm(r["TOA"])
        resp = None
        if a is not None and b is not None:
            d = (b - a) % 1440   # same-day clock times; past midnight wraps
            resp = d if d <= 120 else None
        k = (st, r["FDID"], month, cat)
        m = out["month"].get(k)
        if m is None:
            m = out["month"][k] = [0, 0, 0]
        m[0] += 1
        if resp is not None:
            m[1] += resp
            m[2] += 1
        tk = (st, r["FDID"], year, PREFIX_41 + tsf if tsf else None)
        out["type"][tk] = out["type"].get(tk, 0) + 1
        out["rows"] += 1
        out["years"].add(year)
    log(f"  {name}: NFIRS 4.1 (fires only), {out['rows']:,} incidents kept for {', '.join(sorted(want))}, "
        f"{time.time() - t0:.0f} s")
    return out


def day_rows(days):
    """nfirs_day rows from {(state, fdid, day): {type: n}}."""
    out = []
    for (st, fdid, day), types in days.items():
        n = sum(types.values())
        top = sorted(((k, v) for k, v in types.items() if k), key=lambda x: (-x[1], x[0]))[:2]
        out.append((st, fdid, day, n, json.dumps(top, separators=(",", ":")) if n >= 3 and top else None))
    return out


def save_days(db, got, states, name, size):
    """Store a zip's calls per day. Call inside a transaction."""
    for st in states:
        for y in got["years"]:
            db.execute("DELETE FROM nfirs_day WHERE state=? AND day >= ? AND day < ?", (st, f"{y}-01-01", f"{y + 1}-01-01"))
        db.execute("INSERT OR REPLACE INTO nfirs_day_done VALUES (?,?,?)", (name, size, st))
    db.executemany("INSERT OR REPLACE INTO nfirs_day VALUES (?,?,?,?,?)",
                   [r for r in day_rows(got["day"]) if r[0] in states])


def import_day_files(db, folder, states, log=print):
    """Calls per day from nfirs_days*.csv files in the NFIRS folder (columns state,
    fdid, day, type; one row per incident): for when the yearly zips are read on
    another computer (write_days) or not at hand. A department's day
    already read from a zip is left alone."""
    for name in sorted(os.listdir(folder)) if folder and os.path.isdir(folder) else []:
        if not re.fullmatch(r"nfirs_days.*\.csv", name, re.I):
            continue
        path = os.path.join(folder, name)
        size = os.path.getsize(path)
        if db.execute("SELECT 1 FROM nfirs_day_done WHERE file=? AND size=?", (name, size)).fetchone():
            continue
        try:
            days = {}
            with open(path, newline="") as f:
                for r in csv.DictReader(f):
                    day = _day(r["day"])
                    if day and int(day[:4]) >= DAYS_FROM and r["state"] in states:
                        t = days.setdefault((r["state"], r["fdid"], day), {})
                        t[r["type"]] = t.get(r["type"], 0) + 1
            with db:
                db.executemany("INSERT OR IGNORE INTO nfirs_day VALUES (?,?,?,?,?)", day_rows(days))
                for st in {k[0] for k in days}:
                    db.execute("INSERT OR REPLACE INTO nfirs_day_done VALUES (?,?,?)", (name, size, st))
            log(f"NFIRS: {name}: calls on {len(days)} days")
        except Exception as e:   # noqa: BLE001 - an extra; tried again next time
            log(f"NFIRS: {name} skipped: {type(e).__name__}: {e}")


def _write_days(job):
    path, states, out = job
    got = read_zip(path, states, lambda m: None, out)   # nested zips are unpacked beside the results, not in /tmp
    done = []
    for st in states:
        for y in sorted({k[2][:4] for k in got["day"] if k[0] == st}):
            name, n = f"nfirs_days_{st.lower()}_{y}.csv", 0
            part = os.path.join(out, f"{name}.{os.getpid()}.part")
            with open(part, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["state", "fdid", "day", "type"])
                for (s, fdid, day), types in sorted((k, v) for k, v in got["day"].items() if k[0] == st and k[2][:4] == y):
                    for t, c in sorted(types.items()):
                        w.writerows([(s, fdid, day, t)] * c)
                        n += c
            os.replace(part, os.path.join(out, name))
            done.append((name, n))
    return done


def write_days(folder, states, out, workers=2, log=print):
    """Read the zips in `folder` on this computer and write nfirs_days_STATE_YEAR.csv files to `out`, for
    import_day_files on a server to read instead of the zips. True if every zip was read."""
    files = [p for p in zips(folder) if not (m := re.search(r"(?:19|20)\d\d", os.path.basename(p)))
             or int(m.group()) >= DAYS_FROM]
    if not files:
        log(f"no NFIRS zips from {DAYS_FROM} on in {folder}")
        return False
    os.makedirs(out, exist_ok=True)
    ok = True
    with concurrent.futures.ProcessPoolExecutor(max(1, workers)) as pool:
        jobs = {pool.submit(_write_days, (p, states, out)): os.path.basename(p) for p in files}
        for j in concurrent.futures.as_completed(jobs):
            try:
                for name, n in j.result():
                    log(f"{jobs[j]}: {n:,} incidents -> {name}")
            except Unsupported as e:   # some other zip in the folder
                log(f"skipped: {e}")
            except Exception as e:   # noqa: BLE001 - carry on with the other years
                ok = False
                log(f"{jobs[j]} failed: {type(e).__name__}: {e}")
    return ok


def _extract_41(members, st, dst):
    """Copy one state's records of the two NFIRS 4.1 dBase files to the zip `dst`. Returns {year: records}."""
    years = {}
    for name in ("incident.dbf", "incid01.dbf"):
        op = next((o for b, o in members if b == name), None)
        if not op:
            continue
        keep = []
        with op() as f:
            head = f.read(32)
            n, hl, rl = struct.unpack("<IHH", head[4:12])
            rest = f.read(hl - 32)
            _, _, fields = _dbf(io.BytesIO(head + rest))
            a, b = fields["STATE"]
            for _ in range(n):
                r = f.read(rl)
                if len(r) < rl:
                    break
                if r[:1] == b"*" or r[a:b].decode("latin-1").strip().upper() != st:
                    continue
                keep.append(r)
                if name == "incident.dbf":
                    y = r[slice(*fields["I_YEAR"])].decode("latin-1").strip()
                    y = (1900 + int(y) if len(y) == 2 else int(y)) if y.isdigit() else None
                    years[y] = years.get(y, 0) + 1
        with dst.open(name, "w") as out:   # same header, with the new record count
            out.write(head[:4] + struct.pack("<I", len(keep)) + head[8:] + rest + b"".join(keep) + b"\x1a")
    return years


def _extract(job):
    path, st, out = job
    name = os.path.basename(path)
    with tempfile.TemporaryDirectory(prefix="nfirs-", dir=out) as tmp, zipfile.ZipFile(path) as zf:
        members = list(_members(zf, path, tmp))
        old = not _find(members, "basicincident")
        if old and not any(b == "incident.dbf" for b, _ in members):
            raise Unsupported(f"{name}: no basicincident file inside (not an 'All Incidents' release?)")
        part, n, years = os.path.join(tmp, "out.zip"), 0, {}
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as dst:
            if old:
                years = _extract_41(members, st, dst)
                n = sum(years.values())
            for stem in () if old else ("basicincident", "fdheader", "codelookup"):   # the tables read_zip uses
                op = _find(members, stem)
                if not op:
                    continue
                with op() as src, dst.open(stem + ".txt", "w", force_zip64=True) as raw:
                    cols, delim, text, rows = _reader(src)
                    to = io.TextIOWrapper(raw, encoding="latin-1", newline="")
                    i = cols.index("STATE") if stem != "codelookup" else None
                    i_date = cols.index("INC_DATE") if stem == "basicincident" else None
                    w = csv.writer(to, lineterminator="\r\n") if delim == "," else None
                    put = w.writerow if w else (lambda r: to.write("^".join(r) + "\r\n"))
                    put(cols)
                    for r in rows:
                        if i is not None and (len(r) <= i or _clean(r[i]).upper() != st):
                            continue
                        put(r)
                        if i_date is not None:
                            n += 1
                            y = _date(r[i_date])[0] if len(r) > i_date else None
                            years[y] = years.get(y, 0) + 1
                    to.flush()
                    to.detach()
        years.pop(None, None)
        if not years:
            return None, 0
        m = re.search(r"(?:19|20)\d\d", name)   # the release's year, or else the year of most records
        result = f"nfirs_{st.lower()}_{m.group() if m else max(years, key=years.get)}.zip"
        os.replace(part, os.path.join(out, result))
        return result, n


def write_extracts(folder, states, out, workers=2, log=print):
    """Write nfirs_STATE_YEAR.zip files to `out`: one state's rows of the tables the importer reads, with all
    their columns, from the yearly national zips in `folder`. import_dir reads them like FEMA's own zips.
    True if every zip was read."""
    files = [p for p in zips(folder) if "nfirs" in os.path.basename(p).lower() and not only_state(os.path.basename(p))]
    if not files:
        log(f"no NFIRS zips in {folder}")
        return False
    os.makedirs(out, exist_ok=True)
    ok = True
    with concurrent.futures.ProcessPoolExecutor(max(1, workers)) as pool:
        jobs = {pool.submit(_extract, (p, st, out)): (os.path.basename(p), st) for p in files for st in states}
        for j in concurrent.futures.as_completed(jobs):
            name, st = jobs[j]
            try:
                result, n = j.result()
                log(f"{name}: {n:,} {st} records -> {result}" if result else f"{name}: nothing for {st}")
            except Unsupported as e:
                log(f"skipped: {e}")
            except Exception as e:   # noqa: BLE001 - carry on with the other years
                ok = False
                log(f"{name} failed: {type(e).__name__}: {e}")
    return ok


def _import_days(db, path, states, log, tmp_parent):
    """Read calls per day from a zip whose monthly counts are already in. True if all went well."""
    name, size = os.path.basename(path), os.path.getsize(path)
    rows = db.execute("SELECT state, years FROM nfirs_done WHERE file=? AND size=?", (name, size)).fetchall()
    have = {r[0] for r in db.execute("SELECT state FROM nfirs_day_done WHERE file=? AND size=?", (name, size))}
    todo = [r["state"] for r in rows if r["state"] in states and r["state"] not in have
            and any(y >= DAYS_FROM for y in json.loads(r["years"] or "[]"))]
    if not todo:
        return True
    log(f"NFIRS: reading calls per day from {name} for {', '.join(todo)} ...")
    try:
        got = read_zip(path, todo, log, tmp_parent)
        with db:
            save_days(db, got, todo, name, size)
        return True
    except Exception:   # noqa: BLE001 - tried again next time
        db.rollback()
        log(traceback.format_exc())
        return False


def import_dir(db, folder, states, log=print):
    """Read every zip in the folder for every state it has not been read for yet. True if all went well."""
    from . import store
    import_day_files(db, folder, states, log)
    files = zips(folder)
    if not files or not states:
        return True
    ok = True
    # temporary copies of nested zips go next to the database (on disk; /tmp may be in memory)
    db_file = db.execute("PRAGMA database_list").fetchone()[2]
    tmp_parent = os.path.dirname(os.path.abspath(db_file)) if db_file else None
    for path in files:
        name, size = os.path.basename(path), os.path.getsize(path)
        done = {r[0] for r in db.execute("SELECT state FROM nfirs_done WHERE file=? AND size=?", (name, size))}
        todo = [s for s in states if s not in done and only_state(name) in (None, s)]
        if not todo:
            ok = _import_days(db, path, states, log, tmp_parent) and ok
            continue
        if time.time() - os.path.getmtime(path) < SETTLE:
            log(f"NFIRS: skipping {name} for now: it changed in the last {SETTLE // 60} minutes (still copying?)")
            continue
        log(f"NFIRS: reading {name} for {', '.join(todo)} ...")
        started = store._now()
        try:
            got = read_zip(path, todo, log, tmp_parent)
            years = sorted(got["years"])
            with db:
                if got["codes"]:
                    db.executemany("INSERT OR REPLACE INTO nfirs_codes VALUES (?,?,?)", got["codes"])
                for st in todo:
                    for y in years:
                        db.execute("DELETE FROM nfirs_month WHERE state=? AND month >= ? AND month < ?",
                                   (st, f"{y}-01", f"{y + 1}-01"))
                        db.execute("DELETE FROM nfirs_type WHERE state=? AND year=?", (st, y))
                db.executemany("INSERT INTO nfirs_month VALUES (?,?,?,?,?,?,?)",
                               [(*k, *v) for k, v in got["month"].items()])
                db.executemany("INSERT INTO nfirs_type VALUES (?,?,?,?,?)", [(*k, v) for k, v in got["type"].items()])
                save_days(db, got, todo, name, size)
                if years:
                    for st in todo:
                        store.rebuild_nfirs_year(db, st, years)
                y = max(years) if years else None
                for (st, fdid), rec in got["fd"].items():
                    old = db.execute("SELECT year FROM nfirs_fd WHERE state=? AND fdid=?", (st, fdid)).fetchone()
                    if old is None or (y and (old[0] or 0) <= y):   # keep the newest year's department details
                        db.execute("INSERT OR REPLACE INTO nfirs_fd VALUES (?,?,?,?,?,?,?,?,?,?)", (st, fdid, *rec, y))
                for st in todo:
                    n = sum(v[0] for k, v in got["month"].items() if k[0] == st)
                    db.execute("INSERT OR REPLACE INTO nfirs_done VALUES (?,?,?,?,?,?)",
                               (name, size, st, store._now(), json.dumps(years), n))
                db.execute("INSERT INTO refresh_log (started, finished, ok, counts, message, state) VALUES (?,?,1,?,?,?)",
                           (started, store._now(), json.dumps({"file": name, "years": years, "rows": got["rows"]}),
                            "nfirs import", ",".join(todo)))
            for st in todo:
                matched = store.match_nfirs(db, st)
                log(f"  {st}: {matched} NERIS departments matched to NFIRS")
        except Unsupported as e:
            db.rollback()
            log(f"  skipped: {e}")
            with db:   # remember it, so it is not re-read every night
                for st in todo:
                    db.execute("INSERT OR REPLACE INTO nfirs_done VALUES (?,?,?,?,?,?)",
                               (name, size, st, store._now(), "[]", 0))
        except Exception as e:
            ok = False
            db.rollback()
            with db:
                db.execute("INSERT INTO refresh_log (started, finished, ok, counts, message, state) VALUES (?,?,0,NULL,?,?)",
                           (started, store._now(), f"NFIRS {name}: {type(e).__name__}: {e}", ",".join(todo)))
            log(traceback.format_exc())
    return ok
