import json
import os
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from conftest import TestEmbeddings
from dungeon_master.ai_providers import AIError, Providers
from dungeon_master.config import Settings
from dungeon_master.dm import DMAnswer, PlayerMessage
from dungeon_master.main import create_app
from test_campaign_records import TestPlanner, campaign, wait_plan
from test_rule_sets import group, rulebook


class Network:
    def __init__(self):
        self.calls = []
        self.answer = {"title":"The lantern inn", "narration":"Mara sets down a lantern. What do you ask her?", "check":None}
        self.failure = None
        self.hook = None
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.private_key.public_key(), as_dict=True)
        self.jwk.update(kid="test-key", alg="RS256", use="sig")
        self.nonce = ""
        self.bad_claim = None
        self.scopes = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
        self.revoke = 200

    def request(self, request):
        self.calls.append(request)
        path = request.url.path
        if path == "/api/accounts/oauth/token":
            body = parse_qs(request.content.decode())
            if body["grant_type"] == ["refresh_token"]:
                return httpx.Response(200, json={"access_token":"NEW_ACCESS_SECRET", "refresh_token":"NEW_REFRESH_SECRET", "expires_in":3600})
            claims = {"iss":"https://auth.openai.com", "aud":body["client_id"][0], "sub":"player-1", "email":"player@example.test",
                      "iat":int(time.time()), "exp":int(time.time()) + 3600, "nonce":self.nonce}
            if self.bad_claim:
                claims.update(self.bad_claim)
            return httpx.Response(200, json={"access_token":"ACCESS_SECRET", "refresh_token":"REFRESH_SECRET", "scope":self.scopes,
                "expires_in":3600, "id_token":jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid":"test-key"})})
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer":"https://auth.openai.com", "jwks_uri":"https://auth.openai.com/jwks",
                                           "revocation_endpoint":"https://auth.openai.com/revoke"})
        if path == "/jwks":
            return httpx.Response(200, json={"keys":[self.jwk]})
        if path == "/revoke":
            return httpx.Response(self.revoke)
        if path == "/api/tags":
            return httpx.Response(200, json={"models":[{"name":"local-test"}, {"name":"remote:cloud", "remote_host":"cloud.example"}]})
        if path == "/v1/models":
            if request.url.host == "api.openai.com":
                return httpx.Response(200, json={"models":[{"slug":"cloud-test", "display_name":"Cloud test", "visibility":"list"},
                                                          {"slug":"hidden", "display_name":"Hidden", "visibility":"hide"}]})
            return httpx.Response(200, json={"data":[{"id":"claude-test", "display_name":"Claude test"}], "has_more":False})
        if self.hook:
            self.hook()
        if path == "/v1/responses":
            if self.failure:
                events = [{"type":"response.failed", "response":{"error":{"code":self.failure, "message":"RAW_PROVIDER_SECRET"}}}]
            else:
                text = json.dumps(self.answer)
                events = [{"type":"response.output_text.delta", "delta":text}, {"type":"response.completed", "response":{"output":[
                    {"type":"message", "content":[{"type":"output_text", "text":text}]}]}}]
            return httpx.Response(200, text="\n\n".join("data: " + json.dumps(e) for e in events), headers={"Content-Type":"text/event-stream"})
        if path == "/api/chat":
            if self.failure:
                return httpx.Response(503, json={"error":"RAW_PROVIDER_SECRET"})
            return httpx.Response(200, json={"message":{"content":json.dumps(self.answer)}, "done_reason":"stop"})
        if path == "/v1/messages":
            return httpx.Response(200, json={"content":[{"type":"text", "text":json.dumps(self.answer)}], "stop_reason":"end_turn"})
        raise AssertionError(f"Unexpected provider request: {request.method} {path}")

    @property
    def generations(self):
        return [r for r in self.calls if r.url.path in {"/api/chat", "/v1/responses", "/v1/messages"}]


@pytest.fixture
def ai_client(tmp_path):
    network = Network()
    app = create_app(Settings(data_dir=tmp_path), TestEmbeddings(), TestPlanner(), httpx.MockTransport(network.request))
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        client.network = network
        yield client


def sign_in(client):
    result = client.post("/api/ai/chatgpt/connect", json={})
    assert result.status_code == 200
    query = parse_qs(urlparse(result.json()["authorization_url"]).query)
    client.network.nonce = query["nonce"][0]
    response = client.get("/auth/chatgpt/callback", params={"state":query["state"][0], "code":"ONE_TIME_SECRET", "client_id":"issued-client"}, follow_redirects=False)
    return query, response


def select(client, cid, provider="ollama", model="local-test", revision=0):
    response = client.put(f"/api/campaigns/{cid}/ai", json={"provider":provider, "model":model, "expected_revision":revision})
    assert response.status_code == 200, response.text
    return response.json()


def send(client, cid, message="I greet Mara.", key=None, roll_id=None):
    return client.post(f"/api/campaigns/{cid}/play", json={"message":message, "idempotency_key":key or str(uuid.uuid4()), "roll_id":roll_id})


def test_chatgpt_pkce_identity_verification_credentials_and_model_catalog(ai_client):
    client = ai_client
    query, response = sign_in(client)
    assert response.status_code == 303 and response.headers["location"] == "/ai?chatgpt=connected"
    assert query["client_id"] == ["dynamic_agent_client"]
    assert query["code_challenge_method"] == ["S256"] and len(query["code_challenge"][0]) == 43
    assert query["redirect_uri"] == ["http://127.0.0.1:80/auth/chatgpt/callback"]
    assert "chatgpt.tokens.use.direct" in query["scope"][0]
    providers = client.app.state.ai_providers
    saved = providers.credentials.read()["chatgpt"]
    assert saved["client_id"] == "issued-client" and saved["sub"] == "player-1"
    assert os.stat(providers.credentials.path).st_mode & 0o777 == 0o600
    assert os.stat(providers.credentials.folder).st_mode & 0o777 == 0o700
    public = client.get("/api/ai/connections")
    assert "ACCESS_SECRET" not in public.text and "REFRESH_SECRET" not in public.text and "id_token" not in public.text
    assert public.headers["cache-control"] == "no-store"
    assert client.get("/api/ai/chatgpt/models").json()["models"] == [{"id":"cloud-test", "name":"Cloud test"}]
    assert client.get("/api/ai/ollama/models").json()["models"] == [{"id":"local-test", "name":"local-test"}]
    repeated = client.get("/auth/chatgpt/callback", params={"state":query["state"][0], "code":"ONE_TIME_SECRET", "client_id":"issued-client"}, follow_redirects=False)
    assert "failed" in repeated.headers["location"]
    restarted = Providers(client.app.state.library.settings, client.app.state.ai_providers.transport)
    assert restarted.status()["connections"][0]["connected"]


@pytest.mark.parametrize("claim", [{"nonce":"wrong"}, {"aud":"wrong-client"}, {"iss":"https://attacker.example"}, {"exp":1}])
def test_bad_identity_claims_never_replace_a_saved_connection(ai_client, claim):
    client = ai_client
    providers = client.app.state.ai_providers
    assert sign_in(client)[1].headers["location"] == "/ai?chatgpt=connected"
    saved = providers.credentials.read()["chatgpt"]
    result = client.post("/api/ai/chatgpt/connect", json={}).json()
    query = parse_qs(urlparse(result["authorization_url"]).query)
    client.network.nonce = query["nonce"][0]
    client.network.bad_claim = claim
    response = client.get("/auth/chatgpt/callback", params={"state":query["state"][0], "code":"secret"}, follow_redirects=False)
    assert "failed" in response.headers["location"]
    assert providers.credentials.read()["chatgpt"] == saved


def test_denied_scope_state_and_disconnect_do_not_grant_plan_access(ai_client):
    client = ai_client
    assert "failed" in client.get("/auth/chatgpt/callback?state=invalid&code=secret", follow_redirects=False).headers["location"]
    client.network.scopes = "openid profile email"
    sign_in(client)
    assert client.get("/api/ai/connections").json()["connections"][0]["plan_enabled"] is False
    assert client.get("/api/ai/chatgpt/models").status_code == 401
    pending = client.post("/api/ai/chatgpt/connect", json={}).json()
    state = parse_qs(urlparse(pending["authorization_url"]).query)["state"][0]
    client.network.revoke = 503
    response = client.delete("/api/ai/chatgpt/connection")
    assert not response.json()["revocation_confirmed"]
    assert "chatgpt" not in client.app.state.ai_providers.credentials.read()
    assert "failed" in client.get("/auth/chatgpt/callback", params={"state":state, "code":"secret", "client_id":"issued-client"}, follow_redirects=False).headers["location"]


def test_refresh_rotation_uses_issued_client_and_persists_replacements(ai_client):
    client = ai_client
    sign_in(client)
    providers = client.app.state.ai_providers
    saved = providers.credentials.read()["chatgpt"]
    saved["expires_at"] = 0
    providers.credentials.set("chatgpt", saved)
    client.get("/api/ai/chatgpt/models")
    latest = providers.credentials.read()["chatgpt"]
    assert latest["access_token"] == "NEW_ACCESS_SECRET" and latest["refresh_token"] == "NEW_REFRESH_SECRET"
    refreshed = [r for r in client.network.calls if b"grant_type=refresh_token" in r.content]
    assert parse_qs(refreshed[-1].content.decode())["client_id"] == ["issued-client"]


def test_local_connections_reject_remote_origin_and_do_not_echo_keys(ai_client):
    client = ai_client
    assert client.post("/api/ai/chatgpt/connect", json={}, headers={"Origin":"https://evil.example"}).status_code == 403
    assert client.get("/api/ai/connections", headers={"Host":"evil.example"}).status_code == 400
    response = client.put("/api/ai/claude/connect", json={"api_key":"SECRET"})
    assert response.status_code == 422 and "SECRET" not in response.text
    remote = TestClient(client.app, client=("192.0.2.1", 50000))
    assert remote.get("/api/ai/connections").status_code == 403


def test_claude_uses_explicit_api_connection_without_exposing_key(ai_client):
    client = ai_client
    response = client.put("/api/ai/claude/connect", json={"api_key":"ANTHROPIC_SECRET", "workspace_id":"workspace-test"})
    assert response.status_code == 200 and "ANTHROPIC_SECRET" not in response.text
    cid = campaign(client)
    select(client, cid, "claude", "claude-test")
    result = send(client, cid)
    assert result.status_code == 200
    request = client.network.generations[-1]
    assert request.headers["authorization"] == "Bearer ANTHROPIC_SECRET"
    assert request.headers["anthropic-workspace-id"] == "workspace-test"
    assert request.headers["anthropic-version"] == "2026-10-21"
    assert client.delete("/api/ai/claude/connection").status_code == 200
    assert send(client, cid, "I ask another question.").status_code == 401
    assert len(client.network.generations) == 1  # Never falls back to another provider.


def test_model_switches_preserve_memory_retries_do_not_generate_twice(ai_client):
    client = ai_client
    cid = campaign(client)
    assert send(client, cid).status_code == 409
    select(client, cid)
    key = str(uuid.uuid4())
    result = send(client, cid, key=key)
    assert result.status_code == 200, result.text
    assert send(client, cid, key=key).json()["duplicate"]
    assert send(client, cid, "Different action", key=key).status_code == 409
    assert len(client.network.generations) == 1
    sign_in(client)
    select(client, cid, "chatgpt", "cloud-test", revision=1)
    second = send(client, cid, "I ask about the lantern.")
    assert second.status_code == 200, second.text
    body = json.loads(client.network.generations[-1].content)
    assert body["store"] is False and body["stream"] is True and "previous_response_id" not in body
    material = json.loads(body["input"][0]["content"])
    assert material["recent_events"][0]["details"] == "Player: I greet Mara."
    state = client.get(f"/api/campaigns/{cid}").json()
    assert len(state["ai"]["dialogue"]) == len(state["events"]) == 2
    assert state["ai"]["model"] == "cloud-test"
    assert "SECRET_VILLAIN_MOTIVE" not in second.text and "ACCESS_SECRET" not in json.dumps(state)
    assert client.put(f"/api/campaigns/{cid}/ai", json={"provider":None,"model":"","expected_revision":1}).status_code == 409
    assert client.put(f"/api/campaigns/{cid}/ai", json={"provider":"ollama","model":"missing","expected_revision":2}).status_code == 422


def test_retrieval_is_scoped_to_campaign_and_selected_rulebooks(ai_client):
    client = ai_client
    cid = campaign(client)
    included = rulebook(client, "Selected rules", b"A lantern illuminates the inn.")
    rulebook(client, "Excluded edition", b"A lantern ALWAYS EXPLODES.")
    rulebook(client, "Other adventure", b"A lantern is SECRET_OTHER_CAMPAIGN.", "campaign")
    selected = group(client, [included])
    client.put(f"/api/campaigns/{cid}/rules", json={"rule_set_id":selected["id"], "expected_rule_set_id":None})
    select(client, cid)
    response = send(client, cid, "I inspect the lantern.")
    assert response.status_code == 200
    body = json.loads(client.network.generations[-1].content)
    material = json.loads(body["messages"][-1]["content"])
    assert "ALWAYS EXPLODES" not in json.dumps(material) and "SECRET_OTHER_CAMPAIGN" not in json.dumps(material)
    assert {s["book_id"] for s in response.json()["sources"]} == {included, client.get(f"/api/campaigns/{cid}").json()["source_book_id"]}


def test_requested_roll_waits_for_player_uses_canonical_modifier_and_resolves_once(ai_client):
    client = ai_client
    cid = campaign(client)
    rules = group(client, [rulebook(client, "Rules")])
    client.put(f"/api/campaigns/{cid}/rules", json={"rule_set_id":rules["id"],"expected_rule_set_id":None})
    state = client.get(f"/api/campaigns/{cid}").json()
    client.put(f"/api/campaigns/{cid}/character", json={**state["character"], "abilities":{**state["character"]["abilities"], "wisdom":16}, "skill_proficiencies":["Perception"]})
    select(client, cid)
    client.network.answer = {"title":"A sound beneath the floor", "narration":"Listen carefully. Roll Perception.",
                            "check":{"kind":"skill", "key":"Perception", "label":"Perception", "reason":"Listen at the cellar door.", "difficulty":14}}
    first = send(client, cid, "I listen at the door.")
    assert first.status_code == 200, first.text
    assert "difficulty" not in first.text
    roll_id = first.json()["roll_id"]
    state = client.get(f"/api/campaigns/{cid}").json()
    assert state["rolls"][0]["modifier"] == 5 and state["rolls"][0]["result"] is None
    assert send(client, cid, "I go inside.").status_code == 409
    assert send(client, cid, "", roll_id=roll_id).status_code == 409
    result = client.post(f"/api/campaigns/{cid}/rolls/{roll_id}/roll", json={}).json()["roll"]["result"]
    client.network.answer = {"title":"Behind the cellar door", "narration":"The sound resolves into faint footsteps.", "check":None}
    assert send(client, cid, "", roll_id=roll_id).status_code == 409
    assert client.post(f"/api/campaigns/{cid}/rolls/{roll_id}/roller/continue", json={}).status_code == 200
    continued = send(client, cid, "", roll_id=roll_id)
    assert continued.status_code == 200, continued.text
    body = json.loads(client.network.generations[-1].content)
    verified = json.loads(body["messages"][-1]["content"])["verified_roll"]
    assert verified["result"] == result and verified["difficulty"] == 14
    assert verified["succeeded"] == (result["total"] >= 14)
    assert send(client, cid, "", roll_id=roll_id).status_code == 409
    assert len(client.network.generations) == 2


def test_invalid_or_incomplete_replies_save_nothing_and_same_request_can_retry(ai_client):
    client = ai_client
    cid = campaign(client)
    sign_in(client)
    select(client, cid, "chatgpt", "cloud-test")
    key = str(uuid.uuid4())
    client.network.failure = "subscription_sharing_usage_limit_exceeded"
    response = send(client, cid, key=key)
    assert response.status_code == 429 and "RAW_PROVIDER_SECRET" not in response.text
    assert client.get(f"/api/campaigns/{cid}").json()["events"] == []
    client.network.failure = None
    client.network.answer = {"narration":"Missing title", "check":None}
    assert send(client, cid, key=key).status_code == 502
    client.network.answer = {"title":"A fresh start", "narration":"Mara greets you.", "check":None}
    assert send(client, cid, key=key).status_code == 200
    assert len(client.get(f"/api/campaigns/{cid}").json()["events"]) == 1


def test_stale_records_are_not_overwritten_by_inflight_reply(ai_client):
    client = ai_client
    cid = campaign(client)
    select(client, cid)
    def changed():
        sheet = client.get(f"/api/campaigns/{cid}").json()["character"]
        client.put(f"/api/campaigns/{cid}/character", json={**sheet,"name":"Changed during request"})
    client.network.hook = changed
    result = send(client, cid)
    assert result.status_code == 409
    state = client.get(f"/api/campaigns/{cid}").json()
    assert state["events"] == [] and state["character"]["name"] == "Changed during request"


def test_concurrent_turns_and_selection_block_then_deleted_campaign_stays_deleted(ai_client):
    client = ai_client
    cid = campaign(client)
    select(client, cid)
    started, release = threading.Event(), threading.Event()
    def blocked():
        started.set()
        assert release.wait(5)
    client.network.hook = blocked
    with ThreadPoolExecutor() as executor:
        future = executor.submit(send, client, cid)
        assert started.wait(5)
        assert send(client, cid, "Second turn").status_code == 409
        assert client.put(f"/api/campaigns/{cid}/ai", json={"provider":None,"model":"","expected_revision":1}).status_code == 409
        assert client.delete(f"/api/campaigns/{cid}").status_code == 200
        release.set()
        assert future.result().status_code == 404
    with client.app.state.library.db.connect() as db:
        assert db.execute("SELECT count(*) FROM dm_turns").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM campaign_ai").fetchone()[0] == 0


def test_cloud_planning_requires_explicit_full_book_consent(ai_client):
    client = ai_client
    cid = campaign(client)
    sign_in(client)
    select(client, cid, "chatgpt", "cloud-test")
    assert client.post(f"/api/campaigns/{cid}/plan", json={}).status_code == 409
    assert client.network.generations == []
    # Inspect the selected adapter without starting a real planning job against a narration fixture.
    provider = client.app.state.dm.planner(cid, client.app.state.planning.provider)
    assert provider.status()["provider"] == "chatgpt" and provider.status()["model"] == "cloud-test"
    from dungeon_master.records import ReadingDigest, GeneratedPlan
    from test_campaign_records import wait_plan
    def planning_answer():
        request = client.network.calls[-1]
        body = json.loads(request.content)
        schema = GeneratedPlan if '"phases"' in body["instructions"] else ReadingDigest
        client.network.answer = TestPlanner().generate("", body["input"][0]["content"], schema)
    client.network.hook = planning_answer
    assert client.post(f"/api/campaigns/{cid}/plan", json={"allow_cloud":True}).status_code == 202
    planned = wait_plan(client, cid)
    assert planned["plan_status"] == "ready", planned.get("plan_error")
    assert planned["plan"]["model"] == "cloud-test" and planned["plan"]["provider"] == "chatgpt"
    assert planned["plan"]["coverage"]["complete"]


def test_restart_retains_campaign_model_dialogue_and_idempotency(tmp_path):
    network = Network()
    settings = Settings(data_dir=tmp_path)
    transport = httpx.MockTransport(network.request)
    with TestClient(create_app(settings, TestEmbeddings(), TestPlanner(), transport), client=("127.0.0.1",50000)) as client:
        client.network = network
        cid = campaign(client)
        select(client, cid)
        key = str(uuid.uuid4())
        assert send(client, cid, key=key).status_code == 200
    with TestClient(create_app(settings, TestEmbeddings(), TestPlanner(), transport), client=("127.0.0.1",50000)) as client:
        client.network = network
        state = client.get(f"/api/campaigns/{cid}").json()
        assert state["ai"]["model"] == "local-test" and len(state["ai"]["dialogue"]) == 1
        assert send(client, cid, key=key).json()["duplicate"]
        assert len(network.generations) == 1


def test_ai_pages_assets_and_connection_errors_are_actionable(ai_client):
    client = ai_client
    for url in ["/ai", "/static/ai.js", "/static/play.js", "/static/ai.css"]:
        response = client.get(url)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-cache"
    for url in ["/", "/materials"]:
        assert 'href="/ai"' in client.get(url).text
    assert "Claude subscriptions cannot be connected directly" in client.get("/api/ai/connections").text


@pytest.mark.parametrize(("edition", "bg3", "reroll"), [
    ("srd-5.1", False, False),
    ("srd-5.1", True, True),
    ("srd-5.2.1", False, True),
])
def test_locked_roller_inspiration(ai_client, monkeypatch, edition, bg3, reroll):
    client = ai_client
    book = rulebook(client, "Roller adventure", collection="campaign")
    created = client.post("/api/campaigns", json={"name": "Roller", "source_book_id": book,
                                                "rules_version": edition, "bg3_inspiration": bg3})
    assert created.status_code == 201
    assert created.json()["bg3_inspiration"] is bg3
    cid = created.json()["id"]
    route = f"/api/campaigns/{cid}"
    assert client.get(route).json()["roller"] is None
    assert client.post(f"{route}/rolls/{uuid.uuid4()}/roller/roll", json={}).status_code == 404
    legacy_id = client.post(route + "/rolls", json={"label": "Free die"}).json()["roll"]["id"]
    assert client.post(f"{route}/rolls/{legacy_id}/roller/roll", json={}).status_code == 404
    assert client.put(route + "/character", json={"inspiration": True}).status_code == 409
    illicit = {"event": {"title": "Award", "summary": "Award"}, "character_changes": {"inspiration": True}}
    assert client.post(route + "/turns", json=illicit).status_code == 422
    assert client.put(route + "/rules", json={"bg3_inspiration": not bg3}).status_code == 422
    with client.app.state.library.db.connect() as db, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE campaigns SET bg3_inspiration=? WHERE id=?", (not bg3, cid))
    wait_plan(client, cid)
    select(client, cid)
    assert client.put(route + "/character", json={"abilities": {"wisdom": 16},
                      "skill_proficiencies": ["Perception"]}).status_code == 200
    client.network.answer = {"title": "Listen", "narration": "A sound comes from below.",
                             "award_inspiration": True, "check": {"kind": "skill", "key": "Perception",
                             "label": "Perception Check", "reason": "Hear the footsteps.",
                             "difficulty": 15, "advantage": reroll}}
    first = send(client, cid)
    assert first.status_code == 200, first.text
    rid = first.json()["roll_id"]
    url = f"{route}/rolls/{rid}/roller"
    pending = client.get(route).json()["roller"]
    assert pending["target"] == 15
    assert pending["breakdown"] == [{"label": "Wisdom", "value": 3}, {"label": "Proficiency", "value": 2}]
    assert pending["result"] is None
    assert pending["inspiration_action"] == (None if reroll else "advantage")
    assert client.post(url + "/continue", json={}).status_code == 409
    if reroll:
        assert client.post(url + "/inspiration", json={}).status_code == 409
    else:
        assert client.post(url + "/inspiration", json={}).json()["roller"]["mode"] == "advantage"
        assert not client.get(route).json()["character"]["inspiration"]
        assert client.post(url + "/inspiration", json={}).status_code == 409
    assert client.post(url + "/roll", json={"faces": [21, 1]}).status_code == 422
    assert client.post(url + "/roll", json={"faces": [12]}).status_code == 422
    faces = iter([11, 5])
    monkeypatch.setattr("dungeon_master.dice.secrets.randbelow", lambda _: next(faces))
    rolled = client.post(url + "/roll", json={})
    assert rolled.status_code == 200, rolled.text
    shown = rolled.json()["roller"]
    assert shown["result"]["faces"] == [12, 6] and shown["result"]["total"] == 17
    assert client.get(route).json()["roller"] == shown
    assert client.post(url + "/roll", json={}).status_code == 409
    assert client.post(f"{route}/rolls/{rid}/roll", json={}).status_code == 409
    assert send(client, cid, "", roll_id=rid).status_code == 409
    assert len(client.network.generations) == 1
    if reroll:
        assert shown["inspiration_action"] == "reroll"
        assert client.post(url + "/inspiration", json={"face": 3}).status_code == 422
        replacement = client.post(url + "/inspiration", json={"die_index": 0, "face": 3})
        assert replacement.status_code == 200, replacement.text
        final = replacement.json()["roller"]
        assert final["original"]["faces"] == [12, 6]
        assert final["result"]["faces"] == [3, 6]
        assert (final["result"]["total"], final["result"]["succeeded"]) == (11, False)
        assert final["target"] == 15 and final["breakdown"] == pending["breakdown"]
        assert not client.get(route).json()["character"]["inspiration"]
    else:
        final = shown
        assert final["inspiration_action"] is None
    assert client.get(route).json()["roller"] == final
    assert client.post(url + "/inspiration", json={"die_index": 0, "face": 20}).status_code == 409
    assert client.post(url + "/continue", json={}).status_code == 200
    assert client.get(route).json()["roller"] is None
    assert client.post(url + "/inspiration", json={}).status_code == 409
    client.network.answer = {"title": "The sound", "narration": "You move onward."}
    assert send(client, cid, "", roll_id=rid).status_code == 200
    verified = json.loads(json.loads(client.network.generations[-1].content)["messages"][-1]["content"])["verified_roll"]
    assert verified["result"] == final["result"]
