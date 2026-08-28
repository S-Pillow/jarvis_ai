# P4-02B2 — ORION Typed-First HUD

Status: **IMPLEMENTED ON FEATURE BRANCH / NOT DEPLOYED**

## Purpose

Bring up the accepted ORION HUD as a typed local interface to the accepted
Hermes COMPANION runtime without making the deferred voice/STT stack a launch
dependency.

The P4-02B2 path is:

`browser HUD -> ORION typed server -> Hermes Sessions API -> iai-backed COMPANION -> response -> HUD`

Hermes remains the agent runtime. iai remains the authoritative memory engine.
This ticket does not introduce a second memory store, alternate memory policy,
or alternate agent runtime.

## Source boundary

P4-02B2 adds a dedicated `server/orion_typed_server.py` entry point rather
than altering the accepted voice server while voice is out of scope.

The typed entry point intentionally does not import or initialize:

- RealtimeSTT
- faster-whisper
- silero-vad
- numpy
- Anthropic fallback client
- ElevenLabs TTS

The existing `server/server.py` voice implementation is unchanged.

## Runtime contract

The typed server expects:

- `server/config/server.orion.typed.example.yaml` copied or mounted as
  `server/config/server.yaml`, or supplied via `ORION_TYPED_CONFIG`;
- Hermes reachable at `http://orion-iai-m5-c:8642` on `orion-control-net`;
- `API_SERVER_KEY` available only to the server process;
- stable memory scope header `X-Hermes-Session-Key: orion:user:main`;
- named conversation `orion-main`;
- state directory optionally supplied with `ORION_TYPED_STATE_DIR`;
- container port `8765` published to Windows loopback only.

The browser never receives `API_SERVER_KEY`.

## HTTP/WebSocket surface

The typed server provides:

- `/hud/` — existing ORION HUD assets;
- `POST /api/chat` — typed turn through the Hermes Sessions API;
- `/api/hermes/...` — narrow allowlisted HUD status proxy;
- `/api/orion/status` — typed-mode diagnostic;
- `/api/usage` and `/api/machines` — HUD support data;
- `/api/summon` plus `/ws` — HUD event/media channel.

The `/ws` endpoint stays available for HUD events, but voice commands are
explicitly rejected in typed-first mode instead of constructing the STT
pipeline.

## Acceptance for live deployment

A production acceptance run must prove all of the following without changing
the accepted COMPANION memory/runtime semantics:

1. HUD loads from Windows localhost.
2. `/api/orion/status` reports `mode=typed-first`.
3. Hermes health is reachable through the server-side allowlisted proxy.
4. First typed message returns a real Hermes response.
5. Response uses `conversation=orion-main` and a persisted Hermes session id.
6. A second typed message reuses the same session id.
7. `API_SERVER_KEY` is not present in browser HTML/JavaScript or HTTP response
   bodies.
8. `orion-iai-m5-c` remains on its accepted image/container/runtime state.
9. iai remains the memory engine; no alternate memory store is introduced.
10. No RealtimeSTT/Whisper model is imported or initialized for the typed-only
    launch.
11. Only the HUD port is published, and only on Windows loopback.

## Deferred

Voice capture/TTS, richer approvals, document actions, and system-control
surfaces remain later bounded tickets. P4-02B1A autonomous lifecycle
observation is also separate and remains pending its scheduled real-idle run.
