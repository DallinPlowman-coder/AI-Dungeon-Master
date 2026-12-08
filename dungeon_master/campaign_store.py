import json
import uuid
from contextlib import nullcontext

from .database import now
from .alignment import AlignmentMemory
from .dice import CampaignDice
from .battle import CampaignBattle
from .records import CharacterSheet, NpcMemory, TurnUpdate
from .rulesets import RuleSetConflict
from .rules import EDITIONS


class CampaignStore:
    def __init__(self, database, rule_sets):
        self.db = database
        self.rule_sets = rule_sets
        self.alignment = AlignmentMemory(database)
        self.dice = CampaignDice(database)
        self.battle = CampaignBattle(database)

    def initialize(self):
        with self.db.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS campaigns (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    source_book_id TEXT REFERENCES books(id) ON DELETE SET NULL,
                    source_title TEXT NOT NULL, source_sha256 TEXT NOT NULL,
                    character_json TEXT NOT NULL, character_revision INTEGER NOT NULL DEFAULT 0, plan_json TEXT,
                    plan_status TEXT NOT NULL DEFAULT 'queued', plan_progress INTEGER NOT NULL DEFAULT 0,
                    plan_detail TEXT NOT NULL DEFAULT 'Waiting to read the adventure', plan_error TEXT,
                    plan_version INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS campaign_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE, campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    idempotency_key TEXT NOT NULL, event_json TEXT NOT NULL, created_at TEXT NOT NULL,
                    UNIQUE(campaign_id, idempotency_key)
                );
                CREATE TABLE IF NOT EXISTS npc_memories (
                    id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    memory_json TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_campaign ON campaign_events(campaign_id, sequence);
                CREATE INDEX IF NOT EXISTS npcs_campaign ON npc_memories(campaign_id);
                CREATE TABLE IF NOT EXISTS campaign_readings (
                    campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    batch_hash TEXT NOT NULL, digest_json TEXT NOT NULL,
                    PRIMARY KEY(campaign_id, batch_hash)
                );
                CREATE TABLE IF NOT EXISTS campaign_plan_history (
                    campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    version INTEGER NOT NULL, plan_json TEXT NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY(campaign_id, version)
                );
            """)
            if "character_revision" not in {row["name"] for row in db.execute("PRAGMA table_info(campaigns)")}:
                db.execute("ALTER TABLE campaigns ADD COLUMN character_revision INTEGER NOT NULL DEFAULT 0")
            if "rule_set_id" not in {row["name"] for row in db.execute("PRAGMA table_info(campaigns)")}:
                db.execute("ALTER TABLE campaigns ADD COLUMN rule_set_id TEXT REFERENCES rule_sets(id) ON DELETE SET NULL")
            if "rules_version" not in {row["name"] for row in db.execute("PRAGMA table_info(campaigns)")}:
                db.execute("""ALTER TABLE campaigns ADD COLUMN rules_version TEXT NOT NULL DEFAULT 'srd-5.1'
                              CHECK (rules_version IN ('srd-5.1', 'srd-5.2.1'))""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_rules_version BEFORE UPDATE OF rules_version ON campaigns
                          WHEN NEW.rules_version IS NOT OLD.rules_version
                          BEGIN SELECT RAISE(ABORT, 'Campaign rules_version is immutable'); END""")
            if "bg3_inspiration" not in {row["name"] for row in db.execute("PRAGMA table_info(campaigns)")}:
                db.execute("""ALTER TABLE campaigns ADD COLUMN bg3_inspiration INTEGER NOT NULL DEFAULT 0
                              CHECK (bg3_inspiration IN (0, 1))""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_bg3_inspiration BEFORE UPDATE OF bg3_inspiration ON campaigns
                          WHEN NEW.bg3_inspiration IS NOT OLD.bg3_inspiration
                          BEGIN SELECT RAISE(ABORT, 'Campaign inspiration mode is immutable'); END""")
            self.alignment.initialize(db)
            self.dice.initialize(db)
            self.battle.initialize(db)

    @staticmethod
    def decode(row):
        if row is None:
            return None
        result = dict(row)
        result["bg3_inspiration"] = bool(result["bg3_inspiration"])
        result["character"] = json.loads(result.pop("character_json"))
        result["plan"] = json.loads(result.pop("plan_json") or "null")
        return result

    def list(self):
        with self.db.connect() as db:
            saves = []
            for row in db.execute("""SELECT c.id, c.name, c.source_title, c.plan_status, c.plan_progress,
                    c.character_json, c.created_at, c.updated_at, c.rule_set_id, c.rules_version,
                    r.name AS rule_set_name, r.revision AS rule_set_revision
                    FROM campaigns c LEFT JOIN rule_sets r ON r.id = c.rule_set_id
                    ORDER BY c.updated_at DESC, c.id"""):
                save = {key:row[key] for key in ("id", "name", "source_title", "plan_status", "plan_progress", "created_at", "updated_at", "rule_set_id", "rule_set_name", "rule_set_revision", "rules_version")}
                character = json.loads(row["character_json"])
                save["character"] = {key:character[key] for key in ("name", "class_name", "level")}
                saves.append(save)
            return saves

    def get(self, campaign_id):
        with self.db.connect() as db:
            return self.decode(db.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone())

    def delete(self, campaign_id):
        with self.db.connect() as db:
            # Foreign keys remove only this save's records; source books remain in Materials.
            return db.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,)).rowcount == 1

    def create(self, name, book, rule_set_id=None, *, rules_version="srd-5.1", bg3_inspiration=False):
        campaign_id, stamp = str(uuid.uuid4()), now()
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if rule_set_id is not None:
                self.rule_sets.require_ready(rule_set_id, db)
            db.execute("""INSERT INTO campaigns (id, name, source_book_id, source_title, source_sha256,
                character_json, created_at, updated_at, rule_set_id, rules_version, bg3_inspiration) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (campaign_id, name, book["id"], book["title"], book["sha256"],
                 CharacterSheet().model_dump_json(), stamp, stamp, rule_set_id, rules_version, bg3_inspiration))
            self.alignment.create(db, campaign_id, 1)
        return campaign_id

    def select_rules(self, campaign_id, selection):
        selected = str(selection.rule_set_id) if selection.rule_set_id else None
        expected = str(selection.expected_rule_set_id) if selection.expected_rule_set_id else None
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT rule_set_id FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if row is None or row[0] != expected:
                raise RuleSetConflict("This campaign's rulebook selection changed. Reopen the selector before saving.")
            if selected is not None:
                self.rule_sets.require_ready(selected, db)
            db.execute("UPDATE campaigns SET rule_set_id = ?, updated_at = ? WHERE id = ?", (selected, now(), campaign_id))

    def character(self, campaign_id, sheet, expected_revision=None):
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT character_json FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if previous is None:
                return False
            inspiration = json.loads(previous["character_json"]).get("inspiration", False)
            if "inspiration" in sheet.model_fields_set and sheet.inspiration != inspiration:
                return False
            sheet.inspiration = inspiration
            saved = db.execute("""UPDATE campaigns SET character_json = ?, character_revision = character_revision + 1,
                updated_at = ? WHERE id = ? AND (? IS NULL OR character_revision = ?)""",
                (sheet.model_dump_json(), now(), campaign_id, expected_revision, expected_revision)).rowcount == 1
            if saved:
                self.alignment.queue(db, campaign_id, json.loads(previous["character_json"])["level"], sheet)
            return saved

    def events(self, campaign_id, player=False):
        with self.db.connect() as db:
            records = [{**json.loads(row["event_json"]), "id":row["id"], "sequence":row["sequence"],
                        "created_at":row["created_at"]} for row in db.execute(
                "SELECT * FROM campaign_events WHERE campaign_id = ? ORDER BY sequence", (campaign_id,))]
        return [record for record in records if record["player_visible"] or not player]

    def npcs(self, campaign_id, player=False):
        with self.db.connect() as db:
            records = [json.loads(row["memory_json"]) for row in db.execute(
                "SELECT * FROM npc_memories WHERE campaign_id = ? ORDER BY rowid", (campaign_id,))]
        if not player:
            return records
        visible = []
        for npc in records:
            if not npc["player_visible"]:
                continue
            item = {key:npc[key] for key in ("id", "name", "role", "public_notes")}
            if npc["relationship_revealed"]:
                item.update({key:npc[key] for key in ("disposition", "trust", "feelings")})
            item["knowledge"] = [{key:fact[key] for key in ("fact", "learned_from", "evidence_event_id")}
                                 for fact in npc["knowledge"] if fact["player_visible"]]
            visible.append(item)
        return visible

    def _save_npc(self, db, campaign_id, memory):
        npc_id = str(memory.id or uuid.uuid4())
        existing = db.execute("SELECT campaign_id FROM npc_memories WHERE id = ?", (npc_id,)).fetchone()
        if existing and existing["campaign_id"] != campaign_id:
            raise ValueError("This NPC belongs to another campaign")
        for fact in memory.knowledge:
            if fact.evidence_event_id:
                event = db.execute("SELECT campaign_id FROM campaign_events WHERE id = ?",
                                   (str(fact.evidence_event_id),)).fetchone()
                if not event or event["campaign_id"] != campaign_id:
                    raise ValueError("NPC knowledge must reference an event from this campaign")
        data = memory.model_dump(mode="json")
        data["id"] = npc_id
        db.execute("""INSERT INTO npc_memories (id, campaign_id, memory_json, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET memory_json = excluded.memory_json, updated_at = excluded.updated_at""",
            (npc_id, campaign_id, json.dumps(data), now()))
        return data

    def npc(self, campaign_id, memory):
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._save_npc(db, campaign_id, memory)

    def turn(self, campaign_id, update: TurnUpdate, connection=None, *, roll_breakdown=None):
        # The log, stats, NPC memory, and milestone changes commit together.
        with (self.db.connect() if connection is None else nullcontext(connection)) as db:
            if connection is None:
                db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT id FROM campaign_events WHERE campaign_id = ? AND idempotency_key = ?",
                                  (campaign_id, str(update.idempotency_key))).fetchone()
            if previous:
                return {"event_id":previous["id"], "duplicate":True}
            row = db.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if row is None:
                raise ValueError("Campaign not found")
            sheet = json.loads(row["character_json"])
            changes = dict(update.character_changes)
            if "abilities" in changes and isinstance(changes["abilities"], dict):
                changes["abilities"] = {**sheet["abilities"], **changes["abilities"]}
            sheet = CharacterSheet.model_validate({**sheet, **changes})
            event_id = str(uuid.uuid4())
            db.execute("""INSERT INTO campaign_events (id, campaign_id, idempotency_key, event_json, created_at)
                VALUES (?, ?, ?, ?, ?)""", (event_id, campaign_id, str(update.idempotency_key), update.event.model_dump_json(), now()))
            for memory in update.npc_updates:
                # Facts without a supplied reference are learned during this turn.
                memory = memory.model_copy(deep=True)
                for fact in memory.knowledge:
                    if fact.evidence_event_id is None:
                        fact.evidence_event_id = uuid.UUID(event_id)
                if memory.id:
                    existing = db.execute("SELECT memory_json FROM npc_memories WHERE id = ? AND campaign_id = ?",
                                          (str(memory.id), campaign_id)).fetchone()
                    if existing:
                        previous = json.loads(existing["memory_json"])
                        changes = memory.model_dump(mode="json", exclude_unset=True)
                        if "knowledge" in changes:
                            known = {fact["fact"].casefold():fact for fact in previous["knowledge"]}
                            for fact in changes["knowledge"]:
                                key = fact["fact"].casefold()
                                if key in known:
                                    known[key]["player_visible"] |= fact["player_visible"]
                                else:
                                    known[key] = fact
                            changes["knowledge"] = list(known.values())
                        memory = NpcMemory.model_validate({**previous, **changes})
                self._save_npc(db, campaign_id, memory)
            plan = json.loads(row["plan_json"] or "null")
            for phase in update.phase_updates:
                target = next((item for item in (plan or {}).get("phases", []) if item["id"] == phase.phase_id), None)
                if target is None:
                    raise ValueError("Campaign phase not found")
                if phase.status == "active":
                    for other in plan["phases"]:
                        if other["status"] == "active":
                            other["status"] = "planned"
                target["status"] = phase.status
            db.execute("""UPDATE campaigns SET character_json = ?, plan_json = ?, updated_at = ?,
                character_revision = character_revision + ? WHERE id = ?""",
                (sheet.model_dump_json(), json.dumps(plan) if plan else None, now(), int(bool(update.character_changes)), campaign_id))
            self.alignment.queue(db, campaign_id, json.loads(row["character_json"])["level"], sheet)
            for request in update.roll_requests:
                self.dice.queue(db, campaign_id, request, source_event_id=event_id, breakdown=roll_breakdown)
            if update.battle_update is not None:
                self.battle.apply(campaign_id, update.battle_update, db=db)
            return {"event_id":event_id, "duplicate":False}

    def planning(self, campaign_id, **values):
        allowed = {"plan_status", "plan_progress", "plan_detail", "plan_error"}
        if not values.keys() <= allowed:
            raise ValueError("Invalid planning update")
        with self.db.connect() as db:
            db.execute(f"UPDATE campaigns SET {', '.join(key + ' = ?' for key in values)}, updated_at = ? WHERE id = ?",
                       (*values.values(), now(), campaign_id))

    def reading(self, campaign_id, batch_hash, digest=None):
        with self.db.connect() as db:
            if digest is not None:
                db.execute("INSERT OR REPLACE INTO campaign_readings VALUES (?, ?, ?)",
                           (campaign_id, batch_hash, json.dumps(digest)))
            row = db.execute("SELECT digest_json FROM campaign_readings WHERE campaign_id = ? AND batch_hash = ?",
                             (campaign_id, batch_hash)).fetchone()
            return json.loads(row["digest_json"]) if row else None

    def save_plan(self, campaign_id, document):
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("SELECT plan_version FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()[0] + 1
            document = {**document, "version":version, "created_at":now()}
            encoded = json.dumps(document)
            db.execute("INSERT INTO campaign_plan_history VALUES (?, ?, ?, ?)", (campaign_id, version, encoded, now()))
            db.execute("""UPDATE campaigns SET plan_json = ?, plan_version = ?, plan_status = 'ready',
                plan_progress = 100, plan_error = NULL, plan_detail = 'Campaign outline ready', updated_at = ? WHERE id = ?""",
                (encoded, version, now(), campaign_id))

    def snapshot(self, campaign_id, dm=False):
        campaign = self.get(campaign_id)
        if campaign is None:
            return None
        campaign["rule_set"] = self.rule_sets.get(campaign["rule_set_id"]) if campaign["rule_set_id"] else None
        campaign["events"] = self.events(campaign_id, player=not dm)
        campaign["npcs"] = self.npcs(campaign_id, player=not dm)
        sheet = CharacterSheet.model_validate(campaign["character"])
        exhaustion = EDITIONS[campaign["rules_version"]].effects(sheet.exhaustion)
        campaign["derived"] = {**sheet.derived(), "effective_speed": exhaustion.speed(sheet.speed),
                               "effective_hp_max": exhaustion.maximum_hp(sheet.hp_max), "dead_from_exhaustion": exhaustion.dead}
        campaign["rolls"] = self.dice.list(campaign_id, dm=dm)
        if not dm:
            campaign["roller"] = self.dice.active(campaign_id)
        campaign["battle"] = self.battle.snapshot(campaign_id, character=campaign["character"])
        if hasattr(self, "ai"):
            campaign["ai"] = self.ai.public_state(campaign_id)
        if dm:
            campaign["alignment"] = self.alignment.context(campaign_id)
        if not dm:
            campaign["character"].pop("dm_notes", None)
            campaign.pop("plan", None)
            # Failures can contain internal planning details; expose only the generic status.
            campaign.pop("plan_error", None)
            campaign.pop("plan_detail", None)
        return campaign
