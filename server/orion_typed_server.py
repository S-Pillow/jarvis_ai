#!/usr/bin/env python3
"""ORION typed-first HUD server.

Purpose:
- serve the existing ORION HUD without importing or warming the voice/STT stack;
- proxy a narrow read-only Hermes status surface for HUD widgets;
- send typed HUD turns through the Hermes Sessions API using the COMPANION session key;
- keep API_SERVER_KEY server-side;
- retain the HUD websocket as an event/summon channel while voice is deferred.

This is the P4-02B2 typed-first entry point.  It intentionally does not import
RealtimeSTT, faster-whisper, silero-vad, numpy, or Anthropic.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from typing import Iterator

import requests
import uvicorn
import yaml
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

try:
    import psutil
except ImportError:  # optional: machines panel degrades gracefully
    psutil = None


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(
    os.environ.get("ORION_TYPED_CONFIG", str(ROOT / "config" / "server.yaml"))
)
STATE_DIR = Path(
    os.environ.get("ORION_TYPED_STATE_DIR", str(ROOT / "logs"))
)
STATE_PATH = STATE_DIR / "hermes_sessions.json"
USAGE_PATH = STATE_DIR / "usage_stats.json"
_USAGE_LOCK = threading.Lock()


def load_env() -> None:
    """Load server-side secrets from the existing Hermes env locations."""
    paths = [
        Path.home() / ".hermes" / ".env",
        ROOT / ".env",
    ]
    for path in paths:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config() -> dict:
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise RuntimeError(f"ORION typed config must be a mapping: {CONFIG_PATH}")
    return raw


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def record_usage(llm_in: int = 0, llm_out: int = 0, turns: int = 0) -> None:
    """Keep the existing HUD usage panel useful without voice/TTS dependencies."""
    with _USAGE_LOCK:
        try:
            data = json.loads(USAGE_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {"total": {}, "days": {}}
        if not isinstance(data, dict):
            data = {"total": {}, "days": {}}
        data.setdefault("total", {})
        data.setdefault("days", {})
        day = data["days"].setdefault(_today(), {})
        for bucket in (data["total"], day):
            bucket["llm_in"] = int(bucket.get("llm_in", 0)) + int(llm_in)
            bucket["llm_out"] = int(bucket.get("llm_out", 0)) + int(llm_out)
            bucket["turns"] = int(bucket.get("turns", 0)) + int(turns)
        for key in sorted(data["days"])[:-60]:
            del data["days"][key]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        USAGE_PATH.write_text(json.dumps(data), encoding="utf-8")


def read_usage() -> dict:
    with _USAGE_LOCK:
        try:
            data = json.loads(USAGE_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {"total": {}, "days": {}}
    if not isinstance(data, dict):
        data = {"total": {}, "days": {}}
    return {
        "total": data.get("total", {}),
        "today": (data.get("days") or {}).get(_today(), {}),
    }


class HermesSessionClient:
    """Minimal Hermes Sessions API client for typed ORION turns."""

    def __init__(self, cfg: dict):
        self.cfg = cfg.get("hermes") or {}

    @property
    def base(self) -> str:
        return (self.cfg.get("base_url") or "http://127.0.0.1:8642").rstrip("/")

    def headers(self) -> dict[str, str]:
        env_name = self.cfg.get("api_key_env", "API_SERVER_KEY")
        key = os.environ.get(env_name, "")
        if not key:
            raise RuntimeError(f"Hermes API key not found in environment: {env_name}")
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        session_key = self.cfg.get("session_key")
        if session_key:
            headers["X-Hermes-Session-Key"] = str(session_key)
        return headers

    def _load_state(self) -> dict:
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, state: dict) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, STATE_PATH)

    def get_session_id(self, name: str, force_new: bool = False) -> str:
        state = self._load_state()
        session_id = state.get(name)
        if session_id and not force_new:
            return str(session_id)

        response = requests.post(
            f"{self.base}/api/sessions",
            headers=self.headers(),
            json={"title": name},
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        session_id = (data.get("session") or data).get("id")
        if not session_id:
            raise RuntimeError("Hermes session create response did not contain an id")
        state[name] = session_id
        self._save_state(state)
        return str(session_id)

    def chat_stream_events(
        self,
        session_id: str,
        input_text: str,
        timeout: float,
    ) -> Iterator[tuple[str, str]]:
        response = requests.post(
            f"{self.base}/api/sessions/{session_id}/chat/stream",
            headers={**self.headers(), "Accept": "text/event-stream"},
            json={"input": input_text},
            stream=True,
            timeout=(10, timeout),
        )
        if response.status_code >= 400:
            body = response.text[:300]
            response.close()
            raise RuntimeError(
                f"Hermes session chat HTTP {response.status_code}: {body}"
            )
        response.encoding = "utf-8"
        try:
            yield from self._parse_sse(response)
        finally:
            response.close()

    @staticmethod
    def _parse_sse(response) -> Iterator[tuple[str, str]]:
        event_name = ""
        for raw in response.iter_lines(decode_unicode=True):
            if raw is None:
                continue
            if raw.startswith("event: "):
                event_name = raw[7:].strip()
                continue
            if not raw.startswith("data: "):
                continue

            data_text = raw[6:].strip()
            try:
                data = json.loads(data_text)
            except json.JSONDecodeError:
                continue

            event = event_name or data.get("event", "")
            if event == "run.started":
                yield "run", data.get("run_id") or ""
            elif event == "assistant.delta":
                delta = data.get("delta") or ""
                if delta:
                    yield "text", delta
            elif event == "tool.started":
                name = data.get("tool_name") or "tool"
                if not str(name).startswith("_"):
                    yield "tool", json.dumps(
                        {
                            "name": name,
                            "preview": (data.get("preview") or "")[:200],
                        }
                    )
            elif "approval" in event:
                yield "approval", json.dumps(data)[:2000]
            elif event == "assistant.completed":
                yield "final", json.dumps(
                    {
                        "content": data.get("content") or "",
                        "interrupted": bool(data.get("interrupted")),
                    }
                )
            elif event in ("run.failed", "error"):
                raise RuntimeError(f"Hermes stream error: {data_text[:300]}")
            elif event == "run.completed":
                usage = data.get("usage") or {}
                if usage:
                    record_usage(
                        llm_in=int(usage.get("input_tokens") or 0),
                        llm_out=int(usage.get("output_tokens") or 0),
                        turns=1,
                    )


load_env()
CFG = load_config()
HERMES = HermesSessionClient(CFG)

app = FastAPI(title="ORION Typed HUD")
HUD_DIR = ROOT / "hud"

ALLOWED_ORIGIN_HOSTS = {"localhost", "127.0.0.1", "orion", "jarvis", "jarvis.local"}
ALLOWED_ORIGIN_HOSTS |= set(
    (CFG.get("security") or {}).get("extra_origin_hosts") or []
)


def hud_token() -> str | None:
    env_name = (CFG.get("security") or {}).get(
        "hud_token_env", "JARVIS_HUD_TOKEN"
    )
    return os.environ.get(env_name) or None


def _request_authed(request: Request) -> bool:
    token = hud_token()
    if not token:
        return True
    supplied = request.headers.get("x-jarvis-token") or request.cookies.get(
        "jarvis_token"
    )
    return supplied == token


@app.middleware("http")
async def api_auth_middleware(request: Request, call_next):
    if request.url.path.startswith("/api/") and not _request_authed(request):
        return Response(status_code=401, content="orion hud auth required")
    return await call_next(request)


def _ws_allowed(ws: WebSocket) -> bool:
    origin = ws.headers.get("origin")
    if origin:
        from urllib.parse import urlparse

        host = (urlparse(origin).hostname or "").lower()
        if host not in ALLOWED_ORIGIN_HOSTS:
            return False

    token = hud_token()
    if not token:
        return True
    return (
        ws.cookies.get("jarvis_token") == token
        or ws.query_params.get("token") == token
    )


ALLOWED_GET_PATHS = {
    "/health",
    "/health/detailed",
    "/v1/capabilities",
    "/v1/skills",
    "/v1/toolsets",
    "/api/jobs",
    "/api/sessions",
}


def _proxy_allowed(method: str, path: str) -> bool:
    if method == "GET":
        return path in ALLOWED_GET_PATHS or (
            path.startswith("/api/sessions/") and path.endswith("/messages")
        )
    if method == "POST":
        return path == "/v1/responses"
    return False


@app.get("/api/orion/status")
async def orion_status() -> JSONResponse:
    return JSONResponse(
        {
            "mode": "typed-first",
            "voice_enabled": False,
            "hermes_base": HERMES.base,
            "conversation": (CFG.get("hermes") or {}).get(
                "conversation", "orion-main"
            ),
            "session_key_configured": bool(
                (CFG.get("hermes") or {}).get("session_key")
            ),
        }
    )


@app.api_route("/api/hermes/{path:path}", methods=["GET", "POST"])
async def hermes_proxy(path: str, request: Request) -> Response:
    target = "/" + path
    if not _proxy_allowed(request.method, target):
        return Response(status_code=403, content="path not allowed")

    body = await request.body()
    params = dict(request.query_params)

    def do_request() -> requests.Response:
        return requests.request(
            request.method,
            HERMES.base + target,
            params=params,
            headers=HERMES.headers(),
            data=body if body else None,
            timeout=300,
        )

    response = await asyncio.to_thread(do_request)
    return Response(
        content=response.content,
        status_code=response.status_code,
        media_type=response.headers.get("Content-Type", "application/json"),
    )


@app.post("/api/chat")
async def hud_chat(request: Request) -> JSONResponse:
    """Typed chat through the same named Hermes session on every turn."""
    body = await request.json()
    text = (body.get("input") or "").strip()
    conversation = body.get("conversation") or (
        CFG.get("hermes") or {}
    ).get("conversation", "orion-main")
    if not text:
        return JSONResponse({"error": "empty input"}, status_code=400)

    out: dict = {
        "text": "",
        "tools": [],
        "approvals": [],
        "run_id": None,
        "conversation": conversation,
    }

    def run_sync() -> None:
        timeout = float((CFG.get("hermes") or {}).get("timeout", 240))

        def consume(session_id: str) -> list[str]:
            parts: list[str] = []
            for kind, value in HERMES.chat_stream_events(
                session_id, text, timeout
            ):
                if kind == "text":
                    parts.append(value)
                elif kind == "tool":
                    out["tools"].append(json.loads(value))
                elif kind == "approval":
                    out["approvals"].append(json.loads(value))
                elif kind == "run":
                    out["run_id"] = value
                elif kind == "final":
                    info = json.loads(value)
                    if info.get("content"):
                        parts = [info["content"]]
            return parts

        try:
            session_id = HERMES.get_session_id(str(conversation))
            parts = consume(session_id)
        except RuntimeError as exc:
            if "404" not in str(exc):
                raise
            out["tools"].clear()
            out["approvals"].clear()
            session_id = HERMES.get_session_id(
                str(conversation), force_new=True
            )
            parts = consume(session_id)

        out["session_id"] = session_id
        out["text"] = "".join(parts).strip()

    try:
        await asyncio.to_thread(run_sync)
        return JSONResponse(out)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


@app.get("/api/usage")
async def usage() -> JSONResponse:
    data = read_usage()
    cost_cfg = CFG.get("usage") or {}
    cost_in = float(cost_cfg.get("llm_cost_per_mtok_input", 0) or 0)
    cost_out = float(cost_cfg.get("llm_cost_per_mtok_output", 0) or 0)

    def estimate(bucket: dict) -> float | None:
        if not (cost_in or cost_out):
            return None
        return round(
            int(bucket.get("llm_in", 0)) / 1e6 * cost_in
            + int(bucket.get("llm_out", 0)) / 1e6 * cost_out,
            4,
        )

    return JSONResponse(
        {
            "llm": {
                "today": data["today"],
                "total": data["total"],
                "today_cost": estimate(data["today"]),
                "total_cost": estimate(data["total"]),
            },
            "elevenlabs": None,
        }
    )


@app.get("/api/machines")
async def machines() -> JSONResponse:
    local: dict = {"name": "ORION HUD", "online": True}
    if psutil is not None:
        local.update(
            {
                "cpu": psutil.cpu_percent(interval=0.05),
                "mem": psutil.virtual_memory().percent,
                "disk": psutil.disk_usage(str(ROOT)).percent,
            }
        )
    return JSONResponse({"machines": [local]})


WS_CLIENTS: set[WebSocket] = set()


@app.post("/api/summon")
async def summon(request: Request) -> JSONResponse:
    body = await request.json()
    if body.get("action") == "dismiss":
        payload = {"type": "dismiss_panels"}
    else:
        payload = {
            "type": "summon_panel",
            "media": body.get("media") or body.get("type") or "iframe",
            "src": body.get("src", ""),
            "title": body.get("title", "INCOMING FEED"),
            "position": body.get("position", "center"),
        }

    sent = 0
    for client in list(WS_CLIENTS):
        try:
            await client.send_json(payload)
            sent += 1
        except Exception:
            WS_CLIENTS.discard(client)
    return JSONResponse({"sent_to": sent})


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    """HUD event channel; voice commands are intentionally rejected for P4-02B2."""
    if not _ws_allowed(ws):
        await ws.close(code=4401)
        return

    await ws.accept()
    WS_CLIENTS.add(ws)
    await ws.send_json(
        {
            "type": "status",
            "message": "ORION typed-first HUD channel connected.",
        }
    )
    try:
        while True:
            message = await ws.receive()
            if message.get("type") == "websocket.disconnect":
                break
            text = message.get("text")
            if text is None:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                await ws.send_json(
                    {"type": "error", "message": "invalid websocket event"}
                )
                continue

            event_type = event.get("type")
            if event_type == "ping":
                await ws.send_json({"type": "pong"})
            elif event_type in {
                "start",
                "stop",
                "stop_run",
                "approval_decision",
            }:
                await ws.send_json(
                    {
                        "type": "error",
                        "message": (
                            "Voice controls are deferred in ORION typed-first mode."
                        ),
                    }
                )
            else:
                await ws.send_json(
                    {
                        "type": "error",
                        "message": f"unknown event type: {event_type}",
                    }
                )
    except WebSocketDisconnect:
        pass
    finally:
        WS_CLIENTS.discard(ws)


@app.get("/")
async def root() -> RedirectResponse:
    return RedirectResponse("/hud/")


if HUD_DIR.exists():
    app.mount("/hud", StaticFiles(directory=str(HUD_DIR), html=True), name="hud")


def main() -> int:
    server = CFG.get("server") or {}
    host = server.get("host", "0.0.0.0")
    port = int(server.get("port", 8765))
    print(
        f"Starting ORION typed HUD on http://{host}:{port}/hud/ "
        f"-> Hermes {HERMES.base}",
        flush=True,
    )
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
