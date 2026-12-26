"""Disposable local candidate preferences store; explicitly created by caller."""
import asyncio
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


class LocalEventReceipts:
    """AURA's isolated delivery receipts. Receiver acknowledgement is injected."""

    def __init__(self, path, epoch, high_water, acknowledge):
        self.acknowledge = acknowledge
        self.db = sqlite3.connect(Path(path))
        try:
            self.db.executescript("""
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS event_cursor (
                    id INTEGER PRIMARY KEY CHECK(id=1), epoch TEXT NOT NULL, sequence INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS event_intents (
                    sequence INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL,
                    body TEXT NOT NULL, routes TEXT NOT NULL, disposition TEXT);
                CREATE TABLE IF NOT EXISTS event_routes (
                    event_id TEXT NOT NULL, route TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(event_id, route));
                CREATE TABLE IF NOT EXISTS event_wire_plans (
                    sequence INTEGER PRIMARY KEY, plan TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS event_local_routes (
                    revision INTEGER PRIMARY KEY, routes TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS event_pending_ack (
                    id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
            """)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO event_cursor VALUES (1,?,?)", (epoch, high_water))
            observed = self.db.execute("SELECT epoch,sequence FROM event_cursor").fetchone()
            if observed[0] != epoch or observed[1] < high_water:
                raise ValueError("Event cursor requires reconciliation")
        except (sqlite3.Error, ValueError):
            self.db.close()
            raise

    async def cursor(self):
        return self.db.execute("SELECT epoch,sequence FROM event_cursor").fetchone()

    @staticmethod
    def body(event):
        return json.dumps(event, sort_keys=True, allow_nan=False, separators=(",", ":"))

    async def destinations(self, event, routes, revision, *, wire_plan=None):
        epoch, previous = await self.cursor()
        if epoch != event["epoch"] or event["sequence"] != previous + 1:
            raise ValueError("Event sequence requires reconciliation")
        canonical = self.body(event)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO event_intents VALUES (?,?,?,?,NULL)",
                (event["sequence"], event["event_id"], canonical, json.dumps(routes)),
            )
            existing = self.db.execute(
                "SELECT body,routes FROM event_intents WHERE sequence=?", (event["sequence"],),
            ).fetchone()
            if existing is None or existing[0] != canonical:
                raise ValueError("Conflicting event identity")
            if wire_plan is not None:
                plan = self.body([revision, wire_plan])
                self.db.execute("INSERT OR IGNORE INTO event_wire_plans VALUES (?,?)", (event["sequence"], plan))
                saved = self.db.execute("SELECT plan FROM event_wire_plans WHERE sequence=?",
                                        (event["sequence"],)).fetchone()
                if saved != (plan,):
                    # R3 can retire eligible routes on re-offer. Persist the
                    # narrowing so a later restart cannot widen the plan.
                    prior_revision, prior = json.loads(saved[0])
                    if (revision != prior_revision or prior.keys() != wire_plan.keys()
                            or any(state != prior[key] and
                                   (prior[key] != "eligible" or state not in ("expired", "suppressed"))
                                   for key, state in wire_plan.items())):
                        raise ValueError("Conflicting event route plan")
                    self.db.execute("UPDATE event_wire_plans SET plan=? WHERE sequence=?",
                                    (plan, event["sequence"]))
        return json.loads(existing[1])

    async def reserve_delivery(self, event, route):
        params = (event["event_id"], route)
        with self.db:
            prior = self.db.execute("SELECT state FROM event_routes WHERE event_id=? AND route=?", params).fetchone()
            if prior is not None:
                return prior[0]
            self.db.execute("INSERT INTO event_routes VALUES (?,?,'uncertain')", params)
        return None

    async def finish_delivery(self, event, route, state):
        with self.db:
            changed = self.db.execute(
                "UPDATE event_routes SET state=? WHERE event_id=? AND route=? AND state='uncertain'",
                (state, event["event_id"], route),
            ).rowcount
            if changed != 1:
                raise ValueError("Unreserved event result")

    async def replay_status(self, event):
        row = self.db.execute("SELECT body,disposition FROM event_intents WHERE sequence=?",
                              (event["sequence"],)).fetchone()
        return row[1] if row and row[0] == self.body(event) and row[1] else "gap"

    def pending(self):
        row = self.db.execute("SELECT body FROM event_pending_ack").fetchone()
        return json.loads(row[0]) if row else None

    def bind_routes(self, revision, routes):
        record = self.body(routes)
        with self.db:
            latest = self.db.execute("SELECT max(revision) FROM event_local_routes").fetchone()[0]
            if latest is not None and revision < latest:
                raise ValueError("Local event route revision regressed")
            self.db.execute("INSERT OR IGNORE INTO event_local_routes VALUES (?,?)", (revision, record))
            if self.db.execute("SELECT routes FROM event_local_routes WHERE revision=?", (revision,)).fetchone() != (record,):
                raise ValueError("Local route mapping changed without a new revision")

    async def settle(self, event, outcomes, eligible):
        disposition = next((state for state in ("uncertain", "delivered", "expired", "suppressed")
                            if state in outcomes.values()), "expired" if eligible == "expired" else "suppressed")
        record = self.body([event, outcomes, disposition])
        with self.db:
            latest = dict(self.db.execute("SELECT route,state FROM event_routes WHERE event_id=?", (event["event_id"],)))
            if latest != outcomes:
                raise ValueError("Event outcomes do not match the persisted receipts")
            self.db.execute("INSERT OR IGNORE INTO event_pending_ack VALUES (1,?)", (record,))
            if self.db.execute("SELECT body FROM event_pending_ack").fetchone() != (record,):
                raise ValueError("Conflicting pending event acknowledgement")
        return await self.retry_pending()

    async def retry_pending(self):
        pending = self.pending()
        if pending is None:
            raise ValueError("Missing pending event acknowledgement")
        event, outcomes, disposition = pending
        epoch, sequence = await self.cursor()
        intent = self.db.execute("SELECT body FROM event_intents WHERE sequence=?", (event["sequence"],)).fetchone()
        routes = dict(self.db.execute("SELECT route,state FROM event_routes WHERE event_id=?", (event["event_id"],)))
        if (event["epoch"] != epoch or event["sequence"] != sequence + 1 or intent != (self.body(event),)
                or routes != outcomes):
            raise ValueError("Pending event receipt requires reconciliation")
        try:
            async with asyncio.timeout(5):
                confirmed = await self.acknowledge(event, outcomes, disposition)
        except PermissionError:
            raise
        except (TimeoutError, OSError):
            return "ack_unconfirmed"
        if confirmed is not True:
            return "ack_unconfirmed"
        with self.db:
            changed = self.db.execute(
                "UPDATE event_cursor SET sequence=? WHERE id=1 AND epoch=? AND sequence=?",
                (event["sequence"], event["epoch"], event["sequence"] - 1),
            ).rowcount
            if changed != 1:
                raise ValueError("Event acknowledgement is no longer contiguous")
            self.db.execute("UPDATE event_intents SET disposition=? WHERE sequence=?",
                            (disposition, event["sequence"]))
            self.db.execute("DELETE FROM event_pending_ack WHERE id=1")
        return disposition

    def close(self):
        self.db.close()

