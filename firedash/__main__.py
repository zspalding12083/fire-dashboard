"""python3 -m firedash --db PATH {serve,refresh,load-state,drop-state,nfirs-import,nfirs-days,nfirs-extract,fcc,weather,status,snapshot}"""
import argparse
import contextlib
import gzip
import os
import shutil
import sqlite3
import tempfile
import json
import sys

from . import nfirs, server, store


def main(argv=None):
    p = argparse.ArgumentParser(prog="firedash", description=__doc__)
    p.add_argument("--db", help="SQLite database path (every command but nfirs-days and nfirs-extract needs it)")
    p.add_argument("--nfirs-dir", default="/srv/firedash/nfirs",
                   help="folder holding the NFIRS yearly zip files (default: %(default)s)")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("refresh", help="refresh every loaded state from NERIS, then read any new NFIRS files")
    r.add_argument("--state", action="append", help="only this state (repeatable)")
    s = sub.add_parser("serve", help="serve the dashboard")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=9480)
    s.add_argument("--title", default="Fire departments")
    s.add_argument("--tls-port", type=int, help="also serve HTTPS here, for the WordPress plugin (needs --tls-dir and --key-file)")
    s.add_argument("--tls-dir", help="folder with cert.pem and key.pem")
    s.add_argument("--key-file", help="file holding the key the plugin must send")
    ls = sub.add_parser("load-state", help="load a state now (e.g. NY) and keep it refreshed nightly")
    ls.add_argument("state")
    ds = sub.add_parser("drop-state", help="remove a state's data and stop refreshing it")
    ds.add_argument("state")
    sub.add_parser("nfirs-import", help="read the NFIRS zip files for the loaded states")
    nd = sub.add_parser("nfirs-days", help="read the 2014+ NFIRS zips on this computer and write small nfirs_days*.csv files "
                        "for a server's NFIRS folder (needs no database)")
    nd.add_argument("state", nargs="+")
    nd.add_argument("--out", default="nfirs_days", help="folder to write to (default: %(default)s)")
    nd.add_argument("--workers", type=int, default=2, help="zips to read at once (default: %(default)s)")
    ne = sub.add_parser("nfirs-extract", help="write small one-state copies of the yearly NFIRS zips, which nfirs-import "
                        "reads like the originals (needs no database)")
    ne.add_argument("state", nargs="+")
    ne.add_argument("--out", default="nfirs_extract", help="folder to write to (default: %(default)s)")
    ne.add_argument("--workers", type=int, default=2, help="zips to read at once (default: %(default)s)")
    sub.add_parser("status", help="show loaded states and the last refreshes")
    fc = sub.add_parser("fcc", help="load FCC radio licenses for the loaded states from the FCC folder beside the NFIRS one")
    fc.add_argument("--zip", help="read this copy of l_LMpriv.zip instead")
    sub.add_parser("weather", help="read weather warnings for the loaded states now")
    sn = sub.add_parser("snapshot", help="write a compact, gzipped copy of the database (safe while serving)")
    sn.add_argument("out", help="output file, e.g. firedash.db.gz, or - for standard output")
    a = p.parse_args(argv)
    log = lambda m: print(m, flush=True)

    def state_arg(x):
        x = x.upper()
        if x not in store.STATES:
            sys.exit(f"unknown state {x!r}; use a two-letter abbreviation such as NY")
        return x

    if a.cmd == "nfirs-days":
        sys.exit(0 if nfirs.write_days(a.nfirs_dir, [state_arg(x) for x in a.state], a.out, a.workers, log) else 1)
    if a.cmd == "nfirs-extract":
        sys.exit(0 if nfirs.write_extracts(a.nfirs_dir, [state_arg(x) for x in a.state], a.out, a.workers, log) else 1)
    if not a.db:
        p.error("--db is required")
    if a.cmd == "snapshot":
        snapshot(a.db, a.out)
        return
    if a.cmd == "serve":
        if a.tls_port and not (a.tls_dir and a.key_file):
            p.error("--tls-port needs --tls-dir and --key-file")
        server.serve(a.db, a.host, a.port, a.title, a.nfirs_dir, a.tls_port, a.tls_dir, a.key_file)
        return
    with store.write_lock(a.db) if a.cmd != "status" else contextlib.nullcontext():
        db = store.connect(a.db)
        if a.cmd == "refresh":
            ok = store.refresh(db, a.nfirs_dir, [state_arg(x) for x in a.state] if a.state else None, log)
            sys.exit(0 if ok else 1)
        elif a.cmd == "load-state":
            st = state_arg(a.state)
            store.request_state(db, st)
            store.load_queued(db, a.nfirs_dir, log)
            row = db.execute("SELECT status FROM loaded_states WHERE state=?", (st,)).fetchone()
            sys.exit(0 if row and row[0] == "ok" else 1)
        elif a.cmd == "drop-state":
            store.drop_state(db, state_arg(a.state))
            db.execute("VACUUM")
        elif a.cmd == "fcc":
            sys.exit(0 if store.refresh_fcc(db, store.loaded(db, ("ok",)), log, a.zip, store.fcc_dir_of(a.nfirs_dir)) else 1)
        elif a.cmd == "weather":
            sys.exit(0 if store.refresh_weather(db, store.loaded(db, ("ok",)), log) else 1)
        elif a.cmd == "nfirs-import":
            sys.exit(0 if nfirs.import_dir(db, a.nfirs_dir, store.loaded(db, ("ok",)), log) else 1)
        elif a.cmd == "status":
            for r in db.execute("SELECT * FROM loaded_states ORDER BY state"):
                print(json.dumps(dict(r)))
            for r in db.execute("SELECT * FROM refresh_log ORDER BY id DESC LIMIT 10"):
                print(json.dumps(dict(r)))


def snapshot(db_path, out):
    """VACUUM INTO a temp file beside the database (a consistent copy, even mid-refresh),
    drop the local refresh log, then gzip it to `out`."""
    folder = os.path.dirname(os.path.abspath(db_path))
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        copy = os.path.join(tmp, "snapshot.db")
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        src.execute("VACUUM INTO ?", (copy,))
        src.close()
        db = sqlite3.connect(copy)
        db.execute("DELETE FROM refresh_log")
        db.execute("PRAGMA journal_mode=DELETE")
        db.commit()
        db.execute("VACUUM")
        db.close()
        dst = sys.stdout.buffer if out == "-" else open(out, "wb")
        with open(copy, "rb") as f, gzip.GzipFile(fileobj=dst, mode="wb", compresslevel=6, filename="") as z:
            shutil.copyfileobj(f, z, 1 << 20)
        if out != "-":
            dst.close()
        print(f"snapshot: {os.path.getsize(copy) / 1e6:.0f} MB database", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
