"""The same campaign and dice entry points exercise both SRD editions."""
import json
import random
import sqlite3
import uuid

import pytest

from dungeon_master.rules import EDITIONS, lock_check
from test_campaign_records import campaign_client, wait_plan
from test_rule_sets import rulebook


@pytest.fixture(params=["srd-5.1", "srd-5.2.1"])
def edition(request):
    return request.param


@pytest.fixture
def save(campaign_client, edition):
    client = campaign_client
    book = rulebook(client, "Adventure", collection="campaign")
    response = client.post("/api/campaigns", json={"name": "Rules test", "source_book_id": book, "rules_version": edition})
    assert response.status_code == 201, response.text
    campaign = response.json()
    assert campaign["rules_version"] == edition and campaign["rule_set_id"] is None
    wait_plan(client, campaign["id"])
    return client, f"/api/campaigns/{campaign['id']}"


def queue(save, **fields):
    client, route = save
    response = client.post(route + "/rolls", json={"label": "Test", **fields})
    assert response.status_code == 201, response.text
    return response.json()["roll"]


def test_seeded_digital_roll_and_immutability(save, edition, monkeypatch):
    client, route = save
    key = str(uuid.uuid4())
    terms = dict(kind="ability_check", target=15, modifier=5, idempotency_key=key)
    roll = queue(save, **terms)
    url = route + "/rolls/" + roll["id"]
    assert roll["status"] == "pending" and "target" not in roll
    assert client.get(route + "/dm-context").json()["rolls"][0]["target"] == 15
    for edit in ({"target": 10}, {"modifier": 12}):
        assert client.patch(url, json=edit).status_code in (404, 405)
        assert client.post(url + "/roll", json=edit).status_code == 422
        assert client.post(route + "/rolls", json={"label": "Test", **terms, **edit}).status_code == 409
        with client.app.state.library.db.connect() as db, pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE campaign_rolls SET locked_json=json_patch(locked_json, ?) WHERE id=?",
                       (json.dumps(edit), roll["id"]))
    other = "srd-5.2.1" if edition == "srd-5.1" else "srd-5.1"
    assert client.patch(route, json={"rules_version": other}).status_code == 405
    assert client.put(route + "/rules", json={"rules_version": other}).status_code == 422
    with client.app.state.library.db.connect() as db, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE campaigns SET rules_version=? WHERE id=?", (other, route.split("/")[-1]))
    assert client.get(route).json()["rules_version"] == edition
    rng = random.Random(18)  # First randrange(20) yields 5.
    monkeypatch.setattr("dungeon_master.dice.secrets.randbelow", rng.randrange)
    result = client.post(url + "/roll", json={}).json()["roll"]["result"]
    assert (result["faces"], result["total"], result["succeeded"]) == ([6], 11, False)


@pytest.mark.parametrize("kind", ["ability_check", "saving_throw", "attack_roll"])
def test_ties_cancelled_advantage_and_attack_naturals(edition, kind):
    check = lock_check(edition, kind, 15, 5, advantage=True, disadvantage=True)
    assert check.mode == "normal" and check.resolve([10])["succeeded"]
    assert lock_check(edition, kind, 30, 0).resolve([20])["succeeded"] == (kind == "attack_roll")
    assert lock_check(edition, kind, 10, 10).resolve([1])["succeeded"] == (kind != "attack_roll")
    assert lock_check(edition, kind, 15, 5, advantage=True).resolve([6, 14])["total"] == 19


def test_locked_exhaustion_survives_sheet_edit_and_physical_retries(save, edition):
    client, route = save
    assert client.put(route + "/character", json={"exhaustion": 1}).status_code == 200
    roll = queue(save, kind="ability_check", modifier=5, target=15)
    classic = edition == "srd-5.1"
    assert (roll["mode"], roll["modifier"]) == (("disadvantage", 5) if classic else ("normal", 3))
    assert client.put(route + "/character", json={"exhaustion": 0}).status_code == 200
    url = route + "/rolls/" + roll["id"] + "/roll"
    for invalid in ([[1]] if classic else [[1, 2]]) + [[0], [21], [True], ["6"], []]:
        assert client.post(url, json={"faces": invalid}).status_code == 422
    faces = [17, 6] if classic else [6]
    result = client.post(url, json={"faces": faces}).json()["roll"]["result"]
    assert (result["value"], result["total"], result["succeeded"]) == (6, 11 if classic else 9, False)
    assert result["source"] == "physical" and result["faces"] == faces
    assert client.post(url, json={"faces": faces}).json()["duplicate"]
    assert client.post(url, json={"faces": [1] * len(faces)}).status_code == 409


def test_all_exhaustion_steps_and_death(save, edition):
    client, route = save
    classic = edition == "srd-5.1"
    for level in range(7):
        sheet = client.put(route + "/character", json={"speed": 30, "hp_max": 21, "exhaustion": level}).json()
        derived = sheet["derived"]
        assert derived["dead_from_exhaustion"] == (level == 6)
        assert derived["effective_speed"] == ([30, 30, 15, 15, 15, 0, 0][level] if classic else 30 - 5 * level)
        assert derived["effective_hp_max"] == (10 if classic and level >= 4 else 21)
        for kind in ("ability_check", "attack_roll", "saving_throw"):
            if level == 6:
                assert client.post(route + "/rolls", json={"label": "Test", "kind": kind, "target": 12}).status_code == 422
                continue
            roll = queue(save, kind=kind, target=12)
            disadvantage = classic and (level >= 3 or kind == "ability_check" and level >= 1)
            assert roll["mode"] == ("disadvantage" if disadvantage else "normal")
            assert roll["modifier"] == (0 if classic else -2 * level)


def test_surprise_only_changes_first_turn_or_initiative(save, edition):
    client, route = save
    classic = edition == "srd-5.1"
    roll = queue(save, kind="initiative", surprised=True, modifier=2)
    assert roll["skip_first_turn"] == classic
    assert roll["mode"] == ("normal" if classic else "disadvantage")
    faces = [12] if classic else [19, 12]
    saved = client.post(route + "/rolls/" + roll["id"] + "/roll", json={"faces": faces}).json()["roll"]
    assert saved["result"]["total"] == 14 and "succeeded" not in saved["result"]
    assert saved["result"]["first_action_round"] == (2 if classic else 1)
    normal = queue(save, kind="initiative")
    assert not normal["skip_first_turn"] and normal["mode"] == "normal"
    assert client.post(route + "/rolls", json={"label": "Save", "kind": "saving_throw", "target": 15,
                                               "surprised": True}).status_code == 422
    assert "Creative Commons Attribution 4.0 International License" in EDITIONS[edition].attribution


def test_two_campaigns_in_same_database_keep_separate_rules(save, edition):
    client, route = save
    source = client.get(route).json()["source_book_id"]
    other = "srd-5.2.1" if edition == "srd-5.1" else "srd-5.1"
    second = client.post("/api/campaigns", json={"name": "Second edition", "source_book_id": source,
                                                "rules_version": other}).json()
    second_route = "/api/campaigns/" + second["id"]
    for path in [route, second_route]:
        client.put(path + "/character", json={"exhaustion": 1}).raise_for_status()
    for path, version in [(route, edition), (second_route, other), (route, edition)]:
        roll = queue((client, path), kind="ability_check", target=15, advantage=True)
        expected = ("normal", 0) if version == "srd-5.1" else ("advantage", -2)
        assert (roll["mode"], roll["modifier"]) == expected


def test_upgrade_preserves_legacy_campaign_and_pending_dm_difficulty(tmp_path):
    from fastapi.testclient import TestClient
    from conftest import TestEmbeddings
    from dungeon_master.config import Settings
    from dungeon_master.main import create_app
    from test_campaign_records import TestPlanner, campaign

    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings, TestEmbeddings(), TestPlanner())) as client:
        cid = campaign(client)
        route = "/api/campaigns/" + cid
        roll = queue((client, route), modifier=5)
        database = client.app.state.library.db
    # Restore the previous schema and its split DM-check / dice-request records.
    with database.connect() as db:
        for trigger in ("immutable_rules_version", "immutable_check", "immutable_die_result"):
            db.execute("DROP TRIGGER " + trigger)
        db.execute("ALTER TABLE campaigns DROP COLUMN rules_version")
        db.execute("ALTER TABLE campaign_rolls DROP COLUMN locked_json")
        db.execute("UPDATE campaign_rolls SET request_json=? WHERE id=?",
                   (json.dumps({"label": "Test", "reason": "", "modifier": 5}), roll["id"]))
        db.execute("""INSERT INTO dm_turns(campaign_id, request_id, input_hash, message, status,
                      result_json, check_json, roll_id, created_at) VALUES (?, 'key', 'hash', '', 'complete',
                      '{}', ?, ?, 'test')""", (cid, json.dumps({"kind": "ability", "difficulty": 15}), roll["id"]))
    for _ in range(2):
        with TestClient(create_app(settings, TestEmbeddings(), TestPlanner())) as client:
            state = client.get(route + "/dm-context").json()
            assert state["rules_version"] == "srd-5.1" and state["rolls"][0]["target"] == 15
            response = client.post(route + "/rolls/" + roll["id"] + "/roll", json={"faces": [6]})
            assert response.json()["roll"]["result"]["succeeded"] is False
            assert len(client.get(route).json()["events"]) == 1
