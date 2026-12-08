"""Durable player-triggered d20 requests and authoritative, single-use results."""
import json
import secrets
import uuid
from dataclasses import asdict

from .database import now
from .records import StoryEvent
from .rules import LockedCheck, lock_check


class RollConflict(ValueError):
    pass


class RollNotFound(LookupError):
    pass


class CampaignDice:
    def __init__(self, database):
        self.db = database

    @staticmethod
    def initialize(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS campaign_rolls (
                id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                request_key TEXT NOT NULL, request_json TEXT NOT NULL,
                source_event_id TEXT REFERENCES campaign_events(id) ON DELETE SET NULL,
                result_json TEXT, created_at TEXT NOT NULL,
                UNIQUE(campaign_id, request_key)
            );
            CREATE INDEX IF NOT EXISTS rolls_campaign ON campaign_rolls(campaign_id, created_at);
        """)
        if "locked_json" not in {row["name"] for row in db.execute("PRAGMA table_info(campaign_rolls)")}:
            db.execute("ALTER TABLE campaign_rolls ADD COLUMN locked_json TEXT")
        # Before the engine, AI checks kept their hidden DC on the originating turn.
        has_turns = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dm_turns'").fetchone()
        for row in db.execute("SELECT * FROM campaign_rolls WHERE locked_json IS NULL"):
            request = json.loads(row["request_json"])
            turn = db.execute("SELECT check_json FROM dm_turns WHERE campaign_id=? AND roll_id=?",
                              (row["campaign_id"], row["id"])).fetchone() if has_turns else None
            terms = LockedCheck(None, None, request["modifier"])
            result = row["result_json"]
            if turn and turn[0]:
                check = json.loads(turn[0])
                kind = "saving_throw" if check["kind"] == "saving_throw" else "ability_check"
                terms = LockedCheck(kind, check["difficulty"], request["modifier"])
                if result:
                    saved = json.loads(result)
                    result = json.dumps({**saved, **terms.resolve([saved["value"]])})
            db.execute("UPDATE campaign_rolls SET locked_json=?, result_json=? WHERE id=?",
                       (json.dumps(asdict(terms)), result, row["id"]))
        db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_check BEFORE UPDATE OF
            locked_json, request_json, campaign_id, request_key ON campaign_rolls
            WHEN OLD.locked_json IS NOT NULL
            BEGIN SELECT RAISE(ABORT, 'Locked check terms are immutable'); END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_die_result BEFORE UPDATE OF result_json ON campaign_rolls
            WHEN OLD.result_json IS NOT NULL AND OLD.locked_json IS NOT NULL
            BEGIN SELECT RAISE(ABORT, 'Roll already resolved'); END""")

    @staticmethod
    def decode(row, dm=False):
        terms = json.loads(row["locked_json"])
        result = {"id":row["id"], **json.loads(row["request_json"]), **terms, "created_at":row["created_at"],
                  "status":"rolled" if row["result_json"] else "pending", "result":json.loads(row["result_json"] or "null")}
        if dm:
            result["source_event_id"] = row["source_event_id"]
        else:
            result.pop("target")
        return result

    def queue(self, db, campaign_id, request, source_event_id=None):
        data = request.model_dump(mode="json", exclude={"idempotency_key"})
        existing = db.execute("SELECT * FROM campaign_rolls WHERE campaign_id = ? AND request_key = ?",
                              (campaign_id, str(request.idempotency_key))).fetchone()
        if existing:
            original = type(request).model_validate(json.loads(existing["request_json"]))
            if original.model_dump(mode="json", exclude={"idempotency_key"}) != data:
                raise RollConflict("This roll request key already belongs to a different check.")
            return self.decode(existing), True
        roll_id = str(uuid.uuid4())
        campaign = db.execute("SELECT rules_version, character_json FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
        terms = lock_check(campaign["rules_version"], request.kind, request.target, request.modifier,
                           exhaustion=json.loads(campaign["character_json"]).get("exhaustion", 0),
                           advantage=request.advantage, disadvantage=request.disadvantage, surprised=request.surprised)
        db.execute("""INSERT INTO campaign_rolls
            (id, campaign_id, request_key, request_json, locked_json, source_event_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (roll_id, campaign_id, str(request.idempotency_key), json.dumps(data), json.dumps(asdict(terms)), source_event_id, now()))
        return self.decode(db.execute("SELECT * FROM campaign_rolls WHERE id = ?", (roll_id,)).fetchone()), False

    def request(self, campaign_id, request):
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            roll, duplicate = self.queue(db, campaign_id, request)
            if not duplicate:
                db.execute("UPDATE campaigns SET updated_at = ? WHERE id = ?", (now(), campaign_id))
            return {"roll":roll, "duplicate":duplicate}

    def list(self, campaign_id, dm=False):
        with self.db.connect() as db:
            return [self.decode(row, dm) for row in db.execute(
                "SELECT * FROM campaign_rolls WHERE campaign_id = ? ORDER BY created_at, id", (campaign_id,))]

    def roll(self, campaign_id, roll_id, faces=None):
        with self.db.connect() as db:
            # Random generation and event recording share the lock: retries and concurrent clicks
            # return the original result, even when a response is lost after committing it.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM campaign_rolls WHERE campaign_id = ? AND id = ?", (campaign_id, roll_id)).fetchone()
            if row is None:
                raise RollNotFound("Roll request not found in this campaign.")
            if row["result_json"]:
                if faces is not None and faces != json.loads(row["result_json"]).get("faces"):
                    raise RollConflict("A different result is already saved for this roll.")
                return {"roll":self.decode(row), "duplicate":True}
            request = json.loads(row["request_json"])
            terms = LockedCheck(**json.loads(row["locked_json"]))
            physical = faces is not None
            if not physical:
                faces = [secrets.randbelow(20) + 1 for _ in range(terms.dice_count)]
            result = terms.resolve(faces)
            value, total, stamp = result["value"], result["total"], now()
            event_id = str(uuid.uuid4())
            context = {}
            for event in db.execute("SELECT event_json FROM campaign_events WHERE campaign_id = ? ORDER BY sequence DESC", (campaign_id,)):
                data = json.loads(event["event_json"])
                if data["player_visible"]:
                    context = data
                    break
            calculation = f"d20 {value}" + (f" {terms.modifier:+d}" if terms.modifier else "") + f" = {total}"
            if len(faces) == 2:
                calculation += f" ({terms.mode}, faces {faces[0]} and {faces[1]})"
            if "succeeded" in result:
                calculation += " — success" if result["succeeded"] else " — failure"
            if terms.skip_first_turn:
                calculation += " — surprised, skip the first turn"
            event = StoryEvent(title=f"Roll: {request['label']}", summary=f"{request['label']}: {calculation}.",
                kind="roll", details=request["reason"], session=context.get("session", 1), world_time=context.get("world_time", ""))
            db.execute("INSERT INTO campaign_events (id, campaign_id, idempotency_key, event_json, created_at) VALUES (?, ?, ?, ?, ?)",
                       (event_id, campaign_id, f"d20:{roll_id}", event.model_dump_json(), stamp))
            result.update(source="physical" if physical else "digital", event_id=event_id, rolled_at=stamp)
            db.execute("UPDATE campaign_rolls SET result_json = ? WHERE id = ?", (json.dumps(result), roll_id))
            db.execute("UPDATE campaigns SET updated_at = ? WHERE id = ?", (stamp, campaign_id))
            return {"roll":self.decode(db.execute("SELECT * FROM campaign_rolls WHERE id = ?", (roll_id,)).fetchone()), "duplicate":False}
