"""A child process for the restore lock tests (run by tests/test_restore_locking.py, never collected as a test).

Modes (argv[1]); argv[2] is the src folder to import hash_helper from:
  hold <lockfile> <gate|presence> <shared|exclusive>   take that lock, print ready/busy, keep it until a line arrives on stdin
  prober <lockfile>                                      answer "probe" lines with which locks a fresh handle could take
  poller <lockfile>                                      try the gate in a tight loop until "stop"; report how often it got it
  instance <db> <barrier> <delay> <record>               a Hash-Helper start: wait for the barrier, run the startup protocol,
                                                         open the database, record the outcome once, then stay alive (holding
                                                         presence, as a running instance does) until "quit"
"""

import json
import sys
import time

sys.path.insert(0, sys.argv[2])

from hash_helper import locking, restore  # noqa: E402


def say(**fields):
    print(json.dumps(fields), flush=True)


def main():
    mode = sys.argv[1]
    if mode == "hold":
        _, _, _, path, region, kind = sys.argv
        lock = locking.LockFile(path)
        got = lock.try_lock(locking.GATE if region == "gate" else locking.PRESENCE, kind == "exclusive")
        say(state="ready" if got else "busy")
        sys.stdin.readline()
    elif mode == "prober":
        path = sys.argv[3]
        say(state="ready")
        for line in sys.stdin:
            if line.strip() != "probe":
                break
            result = {}
            for name, region, exclusive in (("gate_shared", locking.GATE, False), ("gate_exclusive", locking.GATE, True),
                                            ("presence_shared", locking.PRESENCE, False), ("presence_exclusive", locking.PRESENCE, True)):
                fresh = locking.LockFile(path)
                result[name] = fresh.try_lock(region, exclusive)
                fresh.close()
            say(**result)
    elif mode == "poller":
        path = sys.argv[3]
        lock = locking.LockFile(path)
        say(state="ready")
        got = tries = 0
        import threading

        stop = threading.Event()
        threading.Thread(target=lambda: (sys.stdin.readline(), stop.set()), daemon=True).start()
        while not stop.is_set():
            tries += 1
            if lock.try_lock(locking.GATE, False):  # a Hash-Helper instance starting up takes the gate first
                got += 1
                lock.unlock(locking.GATE)
        say(tries=tries, got=got)
    elif mode == "instance":
        db, barrier, delay, record = sys.argv[3], sys.argv[4], float(sys.argv[5]), sys.argv[6] == "1"
        import os

        say(state="ready")
        while not os.path.exists(barrier):
            time.sleep(0.001)
        time.sleep(delay)
        opened = []

        def open_database():
            from hash_helper.storage import Store

            store = Store.open(db)
            opened.append(store)
            return store

        result, store = restore.run_startup(db, open_database, wait=locking.sleep_wait)
        recorded = None
        entry = restore.outcome_entry(result.outcome)
        if store is not None and record and entry is not None:
            recorded = store.record_activity_once(entry)
        if store is not None:
            store.close()
        say(kind=result.outcome.kind, code=result.outcome.code, recorded=recorded, exit=result.exit_requested)
        sys.stdin.readline()  # stay alive, holding presence, like a running instance
        result.close()


main()
