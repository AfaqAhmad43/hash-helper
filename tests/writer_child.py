"""A child process that writes to a SQLite database like an external program (run by tests/test_restore_writers.py).

argv: <src folder> <database>. Prints {"state": "ready"}, then waits for stdin lines:
  go    start writing continuously: one short connection per write (open, INSERT into ext, commit, close), printing
        {"id": n} for every commit that SQLite acknowledged; a write that fails is simply retried
  stop  stop and exit
"""

import json
import sqlite3
import sys
import threading
import time

sys.path.insert(0, sys.argv[1])


def say(**fields):
    print(json.dumps(fields), flush=True)


def main():
    database = sys.argv[2]
    going, stopping = threading.Event(), threading.Event()

    def commands():
        for line in sys.stdin:
            word = line.strip()
            if word == "go":
                going.set()
            elif word == "stop":
                break
        stopping.set()

    threading.Thread(target=commands, daemon=True).start()
    say(state="ready")
    while not stopping.is_set():
        if not going.is_set():
            time.sleep(0.0005)
            continue
        conn = None
        try:
            conn = sqlite3.connect(database, timeout=0, isolation_level=None)
            cursor = conn.execute("INSERT INTO ext (v) VALUES ('external')")
            say(id=cursor.lastrowid)
        except sqlite3.Error:
            time.sleep(0.02)  # a failed write backs off, as a busy handler does
        finally:
            if conn is not None:
                conn.close()
    say(state="stopped")


main()
