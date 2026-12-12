"""python3 -m firedash --db PATH {serve,refresh,load-state,drop-state,nfirs-import,status}"""
import argparse
import contextlib
import json
import sys

from . import nfirs, server, store


def main(argv=None):
    p = argparse.ArgumentParser(prog="firedash", description=__doc__)
    p.add_argument("--db", required=True, help="SQLite database path")
    p.add_argument("--nfirs-dir", default="/srv/firedash/nfirs",
                   help="folder holding the NFIRS yearly zip files (default: %(default)s)")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("refresh", help="refresh every loaded state from NERIS, then read any new NFIRS files")
    r.add_argument("--state", action="append", help="only this state (repeatable)")
    s = sub.add_parser("serve", help="serve the dashboard")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=9480)
    s.add_argument("--title", default="Fire departments")
    ls = sub.add_parser("load-state", help="load a state now (e.g. NY) and keep it refreshed nightly")
    ls.add_argument("state")
    ds = sub.add_parser("drop-state", help="remove a state's data and stop refreshing it")
    ds.add_argument("state")
    sub.add_parser("nfirs-import", help="read the NFIRS zip files for the loaded states")
    sub.add_parser("status", help="show loaded states and the last refreshes")
    a = p.parse_args(argv)
    log = lambda m: print(m, flush=True)

    def state_arg(x):
        x = x.upper()
        if x not in store.STATES:
            sys.exit(f"unknown state {x!r}; use a two-letter abbreviation such as NY")
        return x

    if a.cmd == "serve":
        server.serve(a.db, a.host, a.port, a.title, a.nfirs_dir)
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
        elif a.cmd == "nfirs-import":
            sys.exit(0 if nfirs.import_dir(db, a.nfirs_dir, store.loaded(db, ("ok",)), log) else 1)
        elif a.cmd == "status":
            for r in db.execute("SELECT * FROM loaded_states ORDER BY state"):
                print(json.dumps(dict(r)))
            for r in db.execute("SELECT * FROM refresh_log ORDER BY id DESC LIMIT 10"):
                print(json.dumps(dict(r)))


if __name__ == "__main__":
    main()
