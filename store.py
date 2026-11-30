"""SQLite persistence: generic records (bills, renewals, ...) plus an append-only audit log."""
import json
import sqlite3
import time


class Store:
    def __init__(self, path="adminagent.db"):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS records("
            "kind TEXT, id INTEGER, data TEXT, PRIMARY KEY(kind, id))"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS audit(ts REAL, event TEXT, detail TEXT)")
        self.db.commit()

    def put(self, kind, data):
        (nid,) = self.db.execute(
            "SELECT COALESCE(MAX(id),0)+1 FROM records WHERE kind=?", (kind,)
        ).fetchone()
        row = {**data, "id": nid}
        self.db.execute("INSERT INTO records VALUES (?,?,?)", (kind, nid, json.dumps(row)))
        self.db.commit()
        return row

    def get(self, kind, id_):
        r = self.db.execute(
            "SELECT data FROM records WHERE kind=? AND id=?", (kind, int(id_))
        ).fetchone()
        return json.loads(r[0]) if r else None

    def all(self, kind):
        cur = self.db.execute("SELECT data FROM records WHERE kind=? ORDER BY id", (kind,))
        return [json.loads(r[0]) for r in cur]

    def update(self, kind, id_, **changes):
        row = self.get(kind, id_)
        row.update(changes)
        self.db.execute(
            "UPDATE records SET data=? WHERE kind=? AND id=?", (json.dumps(row), kind, int(id_))
        )
        self.db.commit()
        return row

    def delete(self, kind, id_):
        self.db.execute("DELETE FROM records WHERE kind=? AND id=?", (kind, int(id_)))
        self.db.commit()

    def log(self, event, **detail):
        self.db.execute(
            "INSERT INTO audit VALUES (?,?,?)", (time.time(), event, json.dumps(detail, default=str))
        )
        self.db.commit()

    def audit(self, limit=50):
        cur = self.db.execute(
            "SELECT ts, event, detail FROM audit ORDER BY ts DESC, rowid DESC LIMIT ?", (limit,)
        )
        return [(ts, ev, json.loads(d)) for ts, ev, d in cur]
