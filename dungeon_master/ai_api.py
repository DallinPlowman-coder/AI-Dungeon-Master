"""Local-only connection management and campaign DM endpoints."""
import ipaddress
from typing import Literal
from urllib.parse import urlencode
import uuid

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import Field

from .ai_providers import AIError
from .dm import AISelection, PlayerMessage
from .records import Record


class ClaudeConnection(Record):
    api_key: str = Field(min_length=10, max_length=500, repr=False)
    workspace_id: str = Field(default="", max_length=160)


def local_only(request: Request):
    try:
        loopback = ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        loopback = False
    if not loopback or request.url.hostname not in {"127.0.0.1", "localhost", "::1", "testserver"}:
        raise HTTPException(403, "AI account connections are available only on this computer. Open the app at http://127.0.0.1:8000.")


def ai_routes(providers, dm, store):
    router = APIRouter(tags=["AI connections and play"], dependencies=[])

    def call(action):
        try:
            return action()
        except AIError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            # Never pass provider response bodies, OAuth codes, or credentials to browsers/logs.
            raise HTTPException(503, "The provider connection is unavailable. Check your connection and try again.") from exc

    def require(campaign_id):
        if store.get(str(campaign_id)) is None:
            raise HTTPException(404, "Campaign not found.")

    @router.get("/api/ai/connections")
    def connections(request: Request):
        local_only(request)
        return providers.status()

    @router.post("/api/ai/chatgpt/connect")
    def start_sign_in(request: Request):
        local_only(request)
        port = request.url.port or 80
        return call(lambda:providers.start_chatgpt(f"http://127.0.0.1:{port}/auth/chatgpt/callback"))

    @router.get("/auth/chatgpt/callback", include_in_schema=False)
    def finish_sign_in(request: Request):
        params = dict(request.query_params)
        # Uvicorn logs the scope at response start; strip the authorization code from its access log.
        request.scope["query_string"] = b""
        local_only(request)
        try:
            call(lambda:providers.finish_chatgpt(params.get("state", ""), params.get("code"), params.get("client_id"), params.get("error")))
            return RedirectResponse("/ai?chatgpt=connected", status_code=303)
        except HTTPException as exc:
            return RedirectResponse("/ai?" + urlencode({"chatgpt":"failed", "message":exc.detail}), status_code=303)

    @router.put("/api/ai/claude/connect")
    def connect_claude(request: Request, payload: ClaudeConnection):
        local_only(request)
        call(lambda:providers.connect_claude(payload.api_key, payload.workspace_id))
        return providers.status()

    @router.delete("/api/ai/{provider}/connection")
    def disconnect(request: Request, provider: Literal["chatgpt", "claude"]):
        local_only(request)
        return call(lambda:providers.disconnect(provider))

    @router.get("/api/ai/{provider}/models")
    def models(request: Request, provider: Literal["chatgpt", "claude", "ollama"]):
        local_only(request)
        return {"models":call(lambda:providers.models(provider))}

    @router.put("/api/campaigns/{campaign_id}/ai")
    def select_ai(request: Request, campaign_id: uuid.UUID, payload: AISelection):
        local_only(request)
        require(campaign_id)
        call(lambda:dm.select(str(campaign_id), payload))
        return store.snapshot(str(campaign_id))

    @router.post("/api/campaigns/{campaign_id}/play")
    def play(request: Request, campaign_id: uuid.UUID, payload: PlayerMessage):
        local_only(request)
        require(campaign_id)
        return call(lambda:dm.play(str(campaign_id), payload))

    return router
