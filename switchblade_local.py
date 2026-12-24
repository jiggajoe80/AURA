"""Disposable local candidate preferences store; explicitly created by caller."""
import json
import sqlite3
from pathlib import Path
from uuid import uuid4
from switchblade import PreferencesUnavailable, validate_preferences


class LocalPreferences:
    def __init__(self, path, initial):
        self.db = sqlite3.connect(Path(path))
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS prefs (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER, body TEXT)")
            self.db.execute("INSERT OR IGNORE INTO prefs VALUES (1,?,?)",
                            (initial["revision"],json.dumps(validate_preferences(initial))))
            self.db.execute("CREATE TABLE IF NOT EXISTS reservations (key TEXT PRIMARY KEY, intent TEXT, operation TEXT)")

    def read(self):
        try:
            row = self.db.execute("SELECT body FROM prefs WHERE id=1").fetchone()
            if row is None:
                raise PreferencesUnavailable("Settings record absent")
            return row[0]
        except sqlite3.Error as error:
            raise PreferencesUnavailable("Settings store unavailable") from error

    def compare_and_swap(self, revision, body):
        try:
            with self.db:
                return self.db.execute("UPDATE prefs SET revision=?,body=? WHERE id=1 AND revision=?",
                                       (revision+1,body,revision)).rowcount == 1
        except sqlite3.Error as error:
            raise PreferencesUnavailable("Settings store unavailable") from error

    def claim(self, key, operation, inputs):
        intent = json.dumps([operation,inputs],sort_keys=True,allow_nan=False)
        try:
            with self.db:
                created = self.db.execute("INSERT OR IGNORE INTO reservations VALUES (?,?,?)",
                                          (key,intent,str(uuid4()))).rowcount==1
                recorded, oid = self.db.execute("SELECT intent,operation FROM reservations WHERE key=?",
                                               (key,)).fetchone()
                if recorded != intent:
                    raise ValueError("Interaction or message identity conflict")
                return oid, created
        except sqlite3.Error as error:
            raise ValueError("Reservation store unavailable") from error

    def prior(self, key, operation, inputs):
        intent = json.dumps([operation,inputs],sort_keys=True,allow_nan=False)
        try:
            row = self.db.execute("SELECT intent,operation FROM reservations WHERE key=?",(key,)).fetchone()
        except sqlite3.Error as error:
            raise ValueError("Reservation store unavailable") from error
        if row is not None and row[0] != intent:
            raise ValueError("Interaction or message identity conflict")
        return None if row is None else row[1]

    def close(self):
        self.db.close()
