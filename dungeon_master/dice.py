"""Durable player-triggered d20 requests and authoritative, single-use results."""
import json
import secrets
import uuid
from dataclasses import asdict, replace

from .database import now
from .records import StoryEvent
from .rules import LockedCheck, lock_check


class RollConflict(ValueError):
    pass


class RollNotFound(LookupError):
    pass


def inspiration_mode(campaign):
    if campaign["rules_version"] == "srd-5.2.1" or campaign["bg3_inspiration"]:
        return "reroll"
    return "advantage"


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
        columns = {row["name"] for row in db.execute("PRAGMA table_info(campaign_rolls)")}
        for name in ("roller_json", "spend_json", "closed_at"):
            if name not in columns:
                db.execute(f"ALTER TABLE campaign_rolls ADD COLUMN {name} TEXT")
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
        if has_turns:
            for row in db.execute("""SELECT r.*, c.rules_version, c.bg3_inspiration FROM campaign_rolls r
                JOIN dm_turns t ON t.campaign_id=r.campaign_id AND t.roll_id=r.id
                JOIN campaigns c ON c.id=r.campaign_id
                WHERE r.roller_json IS NULL AND t.status='complete' AND t.resolved_by IS NULL
                AND json_extract(t.result_json, '$.roll_id')=r.id"""):
                locked = json.loads(row["locked_json"])
                if locked["target"] is None:
                    continue
                settings = {"inspiration": inspiration_mode(row),
                            "disadvantage": locked["mode"] == "disadvantage",
                            "breakdown": [{"label": "Saved modifier", "value": locked["modifier"]}]}
                db.execute("UPDATE campaign_rolls SET roller_json=? WHERE id=?", (json.dumps(settings), row["id"]))
        db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_roller_terms BEFORE UPDATE OF roller_json ON campaign_rolls
                      WHEN OLD.roller_json IS NOT NULL
                      BEGIN SELECT RAISE(ABORT, 'Roller terms are immutable'); END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_inspiration_spend BEFORE UPDATE OF spend_json ON campaign_rolls
                      WHEN OLD.spend_json IS NOT NULL OR OLD.closed_at IS NOT NULL
                      BEGIN SELECT RAISE(ABORT, 'Inspiration spend is final'); END""")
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
            result["managed"] = row["roller_json"] is not None
            result["closed"] = row["closed_at"] is not None
        if row["spend_json"]:
            spend = json.loads(row["spend_json"])
            result["result"] = spend.get("result", result["result"])
            result["mode"] = spend.get("mode", result["mode"])
        if not dm:
            result.pop("target")
        return result

    @staticmethod
    def roller(db, row):
        data = CampaignDice.decode(row, dm=True)
        settings = json.loads(row["roller_json"])
        sheet = db.execute("SELECT character_json FROM campaigns WHERE id=?", (row["campaign_id"],)).fetchone()
        inspired = json.loads(sheet[0]).get("inspiration", False)
        can_spend = inspired and not row["spend_json"] and not row["closed_at"]
        has_result = row["result_json"] is not None
        return {
            **{key: data[key] for key in ("id", "label", "reason", "kind", "target", "mode", "modifier", "result")},
            "breakdown": settings["breakdown"],
            "inspiration_action": settings["inspiration"] if can_spend and
            has_result == (settings["inspiration"] == "reroll") else None,
            "inspiration_spent": bool(row["spend_json"]),
            "original": json.loads(row["result_json"]) if row["spend_json"] and has_result else None,
        }

    def active(self, campaign_id):
        with self.db.connect() as db:
            row = db.execute("""SELECT r.* FROM campaign_rolls r JOIN dm_turns t
                ON t.campaign_id=r.campaign_id AND t.roll_id=r.id
                WHERE r.campaign_id=? AND r.roller_json IS NOT NULL AND r.closed_at IS NULL
                AND t.status='complete' AND t.resolved_by IS NULL ORDER BY t.sequence DESC LIMIT 1""",
                (campaign_id,)).fetchone()
            return self.roller(db, row) if row else None

    @staticmethod
    def get_roll(db, campaign_id, roll_id, *, managed=False):
        row = db.execute("SELECT * FROM campaign_rolls WHERE campaign_id=? AND id=?", (campaign_id, roll_id)).fetchone()
        if row is None or (managed and not row["roller_json"]):
            raise RollNotFound("Locked player check not found in this campaign.")
        return row

    @staticmethod
    def terms(row):
        locked = LockedCheck(**json.loads(row["locked_json"]))
        spend = json.loads(row["spend_json"] or "{}")
        return replace(locked, mode=spend.get("mode", locked.mode))

    @staticmethod
    def touch(db, campaign_id):
        db.execute("UPDATE campaigns SET updated_at=? WHERE id=?", (now(), campaign_id))

    def inspire(self, campaign_id, roll_id, payload):
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.get_roll(db, campaign_id, roll_id, managed=True)
            roller = self.roller(db, row)
            action = roller["inspiration_action"]
            if not action:
                raise RollConflict("Inspiration is unavailable for this check.")
            if action == "advantage":
                if payload.model_fields_set:
                    raise ValueError("Spend Inspiration before submitting any dice.")
                settings = json.loads(row["roller_json"])
                spend = {"mode": "normal" if settings["disadvantage"] else "advantage"}
            else:
                original = json.loads(row["result_json"])
                faces = list(original.get("faces", [original["value"]]))
                index = payload.die_index
                if index is None and len(faces) == 1:
                    index = 0
                if index is None or index >= len(faces):
                    raise ValueError("Choose one of the rolled dice to reroll.")
                faces[index] = secrets.randbelow(20) + 1 if payload.face is None else payload.face
                result = {**original, **self.terms(row).resolve(faces),
                          "source": "physical" if payload.face is not None else "digital"}
                spend = {"die_index": index, "face": faces[index], "result": result}
            db.execute("UPDATE campaign_rolls SET spend_json=? WHERE id=?", (json.dumps(spend), roll_id))
            db.execute("""UPDATE campaigns SET character_json=json_set(character_json, '$.inspiration', json('false')),
                          character_revision=character_revision+1 WHERE id=?""", (campaign_id,))
            self.touch(db, campaign_id)
            return {"roller": self.roller(db, self.get_roll(db, campaign_id, roll_id))}

    def continue_check(self, campaign_id, roll_id):
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.get_roll(db, campaign_id, roll_id, managed=True)
            if row["closed_at"]:
                return {"closed": True}
            if not row["result_json"]:
                raise RollConflict("Roll the dice before continuing.")
            data = self.decode(row, dm=True)
            self.record_event(db, row, self.terms(row), data["result"])
            db.execute("UPDATE campaign_rolls SET closed_at=? WHERE id=?", (now(), roll_id))
            self.touch(db, campaign_id)
            return {"closed": True}

    def queue(self, db, campaign_id, request, source_event_id=None, *, breakdown=None):
        data = request.model_dump(mode="json", exclude={"idempotency_key"})
        existing = db.execute("SELECT * FROM campaign_rolls WHERE campaign_id = ? AND request_key = ?",
                              (campaign_id, str(request.idempotency_key))).fetchone()
        if existing:
            original = type(request).model_validate(json.loads(existing["request_json"]))
            if original.model_dump(mode="json", exclude={"idempotency_key"}) != data:
                raise RollConflict("This roll request key already belongs to a different check.")
            return self.decode(existing), True
        roll_id = str(uuid.uuid4())
        campaign = db.execute("SELECT rules_version, bg3_inspiration, character_json FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
        exhaustion = json.loads(campaign["character_json"]).get("exhaustion", 0)
        terms = lock_check(campaign["rules_version"], request.kind, request.target, request.modifier,
                           exhaustion=exhaustion,
                           advantage=request.advantage, disadvantage=request.disadvantage, surprised=request.surprised)
        roller = None
        if breakdown is not None:
            # Resolve with advantage to recover the locked disadvantage source even if the sources cancel.
            with_advantage = lock_check(campaign["rules_version"], request.kind, request.target, request.modifier,
                                        exhaustion=exhaustion, advantage=True, disadvantage=request.disadvantage,
                                        surprised=request.surprised)
            penalty = terms.modifier - request.modifier
            chips = [*breakdown]
            if penalty:
                chips.append({"label": "Exhaustion", "value": penalty})
            roller = json.dumps({
                "inspiration": inspiration_mode(campaign),
                "disadvantage": with_advantage.mode == "normal",
                "breakdown": chips,
            })
        db.execute("""INSERT INTO campaign_rolls
            (id, campaign_id, request_key, request_json, locked_json, source_event_id, created_at, roller_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (roll_id, campaign_id, str(request.idempotency_key), json.dumps(data), json.dumps(asdict(terms)), source_event_id, now(), roller))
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

    def roll(self, campaign_id, roll_id, faces=None, *, strict=False):
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.get_roll(db, campaign_id, roll_id, managed=strict)
            if row["result_json"]:
                if strict or row["roller_json"] or (faces is not None and faces != json.loads(row["result_json"]).get("faces")):
                    raise RollConflict("This check already has a saved roll.")
                return {"roll": self.decode(row), "duplicate": True}
            terms = self.terms(row)
            physical = faces is not None
            if not physical:
                faces = [secrets.randbelow(20) + 1 for _ in range(terms.dice_count)]
            result = terms.resolve(faces)
            result.update(source="physical" if physical else "digital", event_id=str(uuid.uuid4()), rolled_at=now())
            if not row["roller_json"]:
                self.record_event(db, row, terms, result)
            db.execute("UPDATE campaign_rolls SET result_json=? WHERE id=?", (json.dumps(result), roll_id))
            self.touch(db, campaign_id)
            saved = self.get_roll(db, campaign_id, roll_id)
            response = {"roll": self.decode(saved), "duplicate": False}
            if saved["roller_json"]:
                response["roller"] = self.roller(db, saved)
            return response

    @staticmethod
    def record_event(db, row, terms, result):
        request = json.loads(row["request_json"])
        value, total = result["value"], result["total"]
        context = {}
        for event in db.execute("SELECT event_json FROM campaign_events WHERE campaign_id=? ORDER BY sequence DESC", (row["campaign_id"],)):
            data = json.loads(event["event_json"])
            if data["player_visible"]:
                context = data
                break
        calculation = f"d20 {value}" + (f" {terms.modifier:+d}" if terms.modifier else "") + f" = {total}"
        if len(result["faces"]) == 2:
            calculation += f" ({terms.mode}, faces {result['faces'][0]} and {result['faces'][1]})"
        if "succeeded" in result:
            calculation += " — success" if result["succeeded"] else " — failure"
        if terms.skip_first_turn:
            calculation += " — surprised, skip the first turn"
        event = StoryEvent(title=f"Roll: {request['label']}", summary=f"{request['label']}: {calculation}.",
                           kind="roll", details=request["reason"], session=context.get("session", 1),
                           world_time=context.get("world_time", ""))
        db.execute("""INSERT INTO campaign_events(id, campaign_id, idempotency_key, event_json, created_at)
                      VALUES (?, ?, ?, ?, ?) ON CONFLICT(campaign_id, idempotency_key)
                      DO UPDATE SET event_json=excluded.event_json WHERE campaign_events.id=excluded.id""",
                   (result["event_id"], row["campaign_id"], f"d20:{row['id']}", event.model_dump_json(), now()))
