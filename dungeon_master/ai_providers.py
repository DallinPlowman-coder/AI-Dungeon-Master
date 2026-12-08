"""Explicit provider connections. Credentials stay in the local server, never the browser."""
import base64
import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx
import jwt


class AIError(ValueError):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class CredentialStore:
    def __init__(self, folder):
        self.folder = Path(folder) / "connections"
        self.path = self.folder / "credentials.json"
        self.lock = threading.RLock()

    def read(self):
        with self.lock:
            if not self.path.exists():
                return {}
            return json.loads(self.path.read_text())

    def set(self, provider, value):
        with self.lock:
            data = self.read()
            if value is None:
                data.pop(provider, None)
            else:
                data[provider] = value
            self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.folder, 0o700)
            fd, temporary = tempfile.mkstemp(dir=self.folder)
            try:
                with os.fdopen(fd, "w") as output:
                    json.dump(data, output)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, self.path)
                os.chmod(self.path, 0o600)
            finally:
                Path(temporary).unlink(missing_ok=True)


class Providers:
    names = {"chatgpt":"ChatGPT", "claude":"Claude", "ollama":"Local Ollama"}

    def __init__(self, settings, transport=None):
        self.settings = settings
        self.credentials = CredentialStore(settings.data_dir)
        self.transport = transport
        self.lock = threading.RLock()
        self.pending = {}
        self.epoch = 0

    def client(self):
        return httpx.Client(transport=self.transport, trust_env=False, follow_redirects=False,
                            timeout=httpx.Timeout(240, connect=10))

    @staticmethod
    def check(response, provider):
        if response.is_success:
            return
        if response.status_code in (401, 403):
            raise AIError(f"Reconnect {provider}; this account or credential cannot complete the request.", 401)
        if response.status_code == 429:
            raise AIError(f"{provider} usage limit reached. Review your allowance or retry later; no other provider was charged.", 429)
        raise AIError(f"{provider} could not complete the request. Check the selected model and connection, then retry.")

    def status(self):
        saved = self.credentials.read()
        chatgpt = saved.get("chatgpt", {})
        return {"connections":[
            {"id":"chatgpt", "name":"ChatGPT", "connected":bool(chatgpt.get("refresh_token") or chatgpt.get("access_token")),
             "account":chatgpt.get("email", ""), "plan_enabled":"chatgpt.tokens.use.direct" in chatgpt.get("scopes", []),
             "access":"Your ChatGPT plan", "notice":"Eligible Plus / Pro accounts. Shares your existing plan limits."},
            {"id":"claude", "name":"Claude", "connected":bool(saved.get("claude")), "access":"API key · usage billed by Anthropic",
             "notice":"Claude subscriptions cannot be connected directly to this app. An Anthropic API key is optional."},
            {"id":"ollama", "name":"Local Ollama", "connected":True, "access":"Runs on this computer",
             "notice":"No cloud account or API charges. Install a local model in Ollama."},
        ]}

    def start_chatgpt(self, redirect_uri):
        with self.lock:
            self.pending.clear()  # Only the most recent sign-in attempt may replace the connection.
            host = self.credentials.read().get("host")
            if not host:
                host = "urn:uuid:" + str(uuid.uuid4())
                self.credentials.set("host", host)
            saved = self.credentials.read().get("chatgpt", {})
            state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
            client_id = saved.get("client_id", "dynamic_agent_client")
            self.pending[state] = {"nonce":nonce, "verifier":verifier, "redirect_uri":redirect_uri,
                                   "client_id":client_id, "sub":saved.get("sub"), "expires":time.time() + 600,
                                   "epoch":self.epoch}
            params = {"client_id":client_id, "ext_agent_host_id":host, "response_type":"code",
                      "redirect_uri":redirect_uri, "scope":"openid profile email offline_access resource.invoke chatgpt.tokens.use.direct",
                      "resource":"https://api.openai.com/v1", "state":state, "nonce":nonce,
                      "code_challenge_method":"S256",
                      "code_challenge":base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")}
            if client_id == "dynamic_agent_client":
                params["agent_name_hint"] = "AI Dungeon Master"
            return {"authorization_url":"https://auth.openai.com/api/accounts/authorize?" + urlencode(params)}

    def finish_chatgpt(self, state, code=None, client_id=None, error=None):
        with self.lock:
            pending = self.pending.pop(state, None)
            if not pending or pending["expires"] < time.time() or pending["epoch"] != self.epoch:
                raise AIError("This sign-in attempt expired or was already used. Start again in AI connections.", 400)
            if error or not code:
                raise AIError("ChatGPT sign-in was canceled. Your previous connection is unchanged.", 400)
            issued = client_id or pending["client_id"]
            if issued == "dynamic_agent_client" or (pending["client_id"] != "dynamic_agent_client" and issued != pending["client_id"]):
                raise AIError("ChatGPT returned a different app registration. Start sign-in again.", 400)
            with self.client() as client:
                response = client.post("https://auth.openai.com/api/accounts/oauth/token", data={
                    "grant_type":"authorization_code", "client_id":issued, "code":code,
                    "code_verifier":pending["verifier"], "redirect_uri":pending["redirect_uri"], "resource":"https://api.openai.com/v1"})
                self.check(response, "ChatGPT")
                tokens = response.json()
                discovery = client.get("https://auth.openai.com/.well-known/openid-configuration")
                self.check(discovery, "ChatGPT")
                metadata = discovery.json()
                jwks_uri = metadata.get("jwks_uri", "")
                if metadata.get("issuer") != "https://auth.openai.com" or not self.auth_url(jwks_uri):
                    raise AIError("ChatGPT identity verification is unavailable.")
                keys = client.get(jwks_uri)
                self.check(keys, "ChatGPT")
            try:
                header = jwt.get_unverified_header(tokens["id_token"])
                key = next(key for key in keys.json()["keys"] if key.get("kid") == header.get("kid") and key.get("kty") == "RSA")
                claims = jwt.decode(tokens["id_token"], jwt.PyJWK.from_dict(key).key, algorithms=["RS256"],
                                    audience=issued, issuer="https://auth.openai.com",
                                    options={"require":["exp", "iat", "sub", "nonce", "iss", "aud"]})
                if not secrets.compare_digest(claims["nonce"], pending["nonce"]):
                    raise ValueError("Nonce mismatch")
                if pending["sub"] and claims["sub"] != pending["sub"]:
                    raise ValueError("Account mismatch")
                access = tokens["access_token"]
                if not isinstance(access, str) or not access:
                    raise ValueError("Missing access token")
            except (jwt.PyJWTError, KeyError, ValueError, StopIteration, TypeError) as exc:
                raise AIError("ChatGPT identity could not be verified. Your previous connection is unchanged.", 400) from exc
            self.credentials.set("chatgpt", {"client_id":issued, "sub":claims["sub"], "email":claims.get("email", ""),
                "access_token":access, "refresh_token":tokens.get("refresh_token"), "id_token":tokens["id_token"],
                "scopes":tokens.get("scope", "").split(), "expires_at":time.time() + int(tokens.get("expires_in", 3600))})
            self.epoch += 1

    @staticmethod
    def auth_url(url):
        parsed = urlparse(url)
        return parsed.scheme == "https" and parsed.hostname == "auth.openai.com" and not parsed.username and parsed.port in (None, 443)

    def chatgpt_token(self):
        with self.lock:
            saved = self.credentials.read().get("chatgpt", {})
            if "chatgpt.tokens.use.direct" not in saved.get("scopes", []):
                raise AIError("Connect ChatGPT and allow this app to use your ChatGPT plan.", 401)
            if saved.get("expires_at", 0) < time.time() + 60:
                if not saved.get("refresh_token"):
                    raise AIError("Your ChatGPT sign-in expired. Reconnect in AI connections.", 401)
                with self.client() as client:
                    response = client.post("https://auth.openai.com/api/accounts/oauth/token", data={
                        "grant_type":"refresh_token", "client_id":saved["client_id"], "refresh_token":saved["refresh_token"],
                        "resource":"https://api.openai.com/v1"})
                    self.check(response, "ChatGPT")
                    refreshed = response.json()
                saved.update(access_token=refreshed["access_token"], refresh_token=refreshed.get("refresh_token", saved["refresh_token"]),
                             expires_at=time.time() + int(refreshed.get("expires_in", 3600)))
                if "scope" in refreshed:
                    saved["scopes"] = refreshed["scope"].split()
                self.credentials.set("chatgpt", saved)
                if "chatgpt.tokens.use.direct" not in saved["scopes"]:
                    raise AIError("Reconnect ChatGPT and grant permission to use your plan.", 401)
            return saved["access_token"]

    def claude_headers(self, saved=None):
        saved = saved if saved is not None else self.credentials.read().get("claude")
        if not saved:
            raise AIError("Claude needs your own Anthropic API key. This uses API billing, not a Claude subscription.", 401)
        headers = {"Authorization":"Bearer " + saved["api_key"], "anthropic-version":"2026-10-21"}
        if saved.get("workspace_id"):
            headers["anthropic-workspace-id"] = saved["workspace_id"]
        return headers

    def connect_claude(self, api_key, workspace_id):
        with self.lock:
            candidate = {"api_key":api_key, "workspace_id":workspace_id}
            self.models("claude", candidate)
            self.credentials.set("claude", candidate)
            self.epoch += 1

    def disconnect(self, provider):
        confirmed = True
        with self.lock:
            self.epoch += 1
            if provider == "chatgpt":
                self.pending.clear()
                saved = self.credentials.read().get(provider, {})
                if saved.get("refresh_token"):
                    try:
                        with self.client() as client:
                            metadata = client.get("https://auth.openai.com/.well-known/openid-configuration").json()
                            url = metadata.get("revocation_endpoint", "")
                            if not self.auth_url(url):
                                raise ValueError("Invalid revocation endpoint")
                            response = client.post(url, data={"token":saved["refresh_token"], "token_type_hint":"refresh_token", "client_id":saved["client_id"]})
                            confirmed = response.status_code == 200
                    except (httpx.HTTPError, ValueError, KeyError):
                        confirmed = False
            self.credentials.set(provider, None)
        return {"disconnected":True, "revocation_confirmed":confirmed,
                "message":"Disconnected on this device." if confirmed else "Disconnected locally. Remote revocation was not confirmed; remove this app in ChatGPT Settings → Security and login."}

    def models(self, provider, claude_candidate=None):
        with self.client() as client:
            if provider == "chatgpt":
                response = client.get("https://api.openai.com/v1/models", headers={"Authorization":"Bearer " + self.chatgpt_token()})
                self.check(response, "ChatGPT")
                return [{"id":item["slug"], "name":item["display_name"]} for item in response.json()["models"] if item.get("visibility") == "list"]
            if provider == "claude":
                result, after = [], None
                for _ in range(10):
                    response = client.get("https://api.anthropic.com/v1/models", headers=self.claude_headers(claude_candidate),
                                          params={"limit":100, **({"after_id":after} if after else {})})
                    self.check(response, "Claude")
                    page = response.json()
                    result.extend({"id":item["id"], "name":item.get("display_name", item["id"])} for item in page["data"])
                    if not page.get("has_more"):
                        return result
                    after = page["last_id"]
                return result
            if provider == "ollama":
                response = client.get(self.settings.ollama_url + "/api/tags")
                self.check(response, "Ollama")
                return [{"id":item["name"], "name":item["name"]} for item in response.json().get("models", []) if not item.get("remote_host") and not item.get("remote_model")]
        raise AIError("Unknown AI provider.", 422)

    def generate(self, provider, model, instructions, material, schema):
        prompt = instructions + "\nReturn ONLY a JSON object matching this schema:\n" + json.dumps(schema.model_json_schema())
        with self.client() as client:
            if provider == "chatgpt":
                with client.stream("POST", "https://api.openai.com/v1/responses", headers={"Authorization":"Bearer " + self.chatgpt_token()},
                    json={"model":model, "store":False, "stream":True, "instructions":prompt,
                          "input":[{"role":"user", "content":material}]}) as response:
                    self.check(response, "ChatGPT")
                    parts, total, completed = [], 0, None
                    started = time.monotonic()
                    for line in response.iter_lines():
                        total += len(line)
                        if total > 2_000_000 or time.monotonic() - started > 300:
                            raise AIError("The model response exceeded this turn's limit. Try a shorter action.")
                        if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                            continue
                        event = json.loads(line[5:])
                        if event.get("type") == "response.output_text.delta":
                            parts.append(event.get("delta", ""))
                        elif event.get("type") in {"response.failed", "response.incomplete", "error"}:
                            code = (event.get("response", {}).get("error") or event.get("error") or event).get("code", "")
                            if "usage" in code or "limit" in code:
                                raise AIError("ChatGPT plan limit reached. Review your app allowance in ChatGPT Settings → Usage.", 429)
                            raise AIError("ChatGPT did not complete this turn. Reconnect or retry; nothing was added to the story.")
                        elif event.get("type") == "response.completed":
                            completed = event.get("response", {})
                            break
                    if completed is None:
                        raise AIError("ChatGPT disconnected before completing the turn. Retry the same message.")
                    text = "".join(block.get("text", "") for item in completed.get("output", []) if item.get("type") == "message"
                                   for block in item.get("content", []) if block.get("type") == "output_text") or "".join(parts)
            elif provider == "claude":
                response = client.post("https://api.anthropic.com/v1/messages", headers=self.claude_headers(), json={
                    "model":model, "max_tokens":6000, "system":prompt, "messages":[{"role":"user", "content":material}]})
                self.check(response, "Claude")
                data = response.json()
                if data.get("stop_reason") != "end_turn":
                    raise AIError("Claude did not finish the response. Try a shorter action.")
                text = "".join(block["text"] for block in data.get("content", []) if block["type"] == "text")
            elif provider == "ollama":
                response = client.post(self.settings.ollama_url + "/api/chat", json={"model":model, "stream":False, "think":False,
                    "format":schema.model_json_schema(), "messages":[{"role":"system", "content":prompt + " /no_think"},
                    {"role":"user", "content":material}], "options":{"num_ctx":32768, "num_predict":6000}})
                self.check(response, "Ollama")
                data = response.json()
                if data.get("done_reason") == "length":
                    raise AIError("The local model ran out of response space. Try a shorter action or larger model.")
                text = data["message"]["content"]
            else:
                raise AIError("Choose an AI provider first.", 409)
        if len(text) > 60000:
            raise AIError("The model response was too large; nothing was saved.")
        stripped = text.strip()
        if stripped.startswith("```") and stripped.endswith("```"):
            stripped = stripped.split("\n", 1)[1].rsplit("```", 1)[0]
        try:
            return schema.model_validate_json(stripped)
        except ValueError as exc:
            raise AIError("The model returned an invalid response. Retry or choose another model; nothing was added to the story.", 502) from exc
