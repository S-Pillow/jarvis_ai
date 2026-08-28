from __future__ import annotations

import ast
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


SERVER_PATH = Path(__file__).resolve().parents[1] / "orion_typed_server.py"


class FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data=None,
        lines: list[str] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self._lines = lines or []
        self.text = text
        self.encoding = None
        self.content = text.encode("utf-8")
        self.headers = {"Content-Type": "application/json"}
        self.ok = status_code < 400

    def json(self):
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_lines(self, decode_unicode: bool = True):
        del decode_unicode
        yield from self._lines

    def close(self) -> None:
        return None


class OrionTypedServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        config = root / "server.yaml"
        state = root / "state"
        config.write_text(
            """
hermes:
  base_url: http://fake-hermes:8642
  api_key_env: API_SERVER_KEY
  conversation: orion-main
  session_key: orion:user:main
  timeout: 5
server:
  host: 127.0.0.1
  port: 8765
security:
  hud_token_env: JARVIS_HUD_TOKEN
  extra_origin_hosts: []
usage:
  llm_cost_per_mtok_input: 0
  llm_cost_per_mtok_output: 0
""".strip()
            + "\n",
            encoding="utf-8",
        )

        self.old_env = {
            "ORION_TYPED_CONFIG": os.environ.get("ORION_TYPED_CONFIG"),
            "ORION_TYPED_STATE_DIR": os.environ.get("ORION_TYPED_STATE_DIR"),
            "API_SERVER_KEY": os.environ.get("API_SERVER_KEY"),
            "JARVIS_HUD_TOKEN": os.environ.get("JARVIS_HUD_TOKEN"),
        }
        os.environ["ORION_TYPED_CONFIG"] = str(config)
        os.environ["ORION_TYPED_STATE_DIR"] = str(state)
        os.environ["API_SERVER_KEY"] = "unit-test-api-key-do-not-expose"
        os.environ.pop("JARVIS_HUD_TOKEN", None)

        spec = importlib.util.spec_from_file_location(
            f"orion_typed_server_test_{id(self)}", SERVER_PATH
        )
        assert spec is not None and spec.loader is not None
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.client = TestClient(self.mod.app)
        self.state_dir = state

    def tearDown(self) -> None:
        self.client.close()
        self.tmp.cleanup()
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_typed_entry_point_has_no_voice_stack_imports(self) -> None:
        tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add(node.module or "")

        forbidden = {
            "RealtimeSTT",
            "faster_whisper",
            "silero_vad",
            "numpy",
            "anthropic",
        }
        self.assertTrue(forbidden.isdisjoint(imports))

    def test_two_typed_turns_reuse_one_hermes_session(self) -> None:
        create_calls = []
        chat_calls = []

        def fake_post(url: str, **kwargs):
            if url.endswith("/api/sessions"):
                create_calls.append((url, kwargs))
                return FakeResponse(json_data={"id": "session-123"})
            if "/chat/stream" in url:
                chat_calls.append((url, kwargs))
                return FakeResponse(
                    lines=[
                        "event: run.started",
                        'data: {"run_id":"run-1"}',
                        "event: assistant.delta",
                        'data: {"delta":"typed "}',
                        "event: assistant.delta",
                        'data: {"delta":"reply"}',
                        "event: run.completed",
                        'data: {"usage":{"input_tokens":10,"output_tokens":5}}',
                        "event: assistant.completed",
                        'data: {"content":"typed reply","interrupted":false}',
                    ]
                )
            raise AssertionError(f"unexpected POST {url}")

        with patch.object(self.mod.requests, "post", side_effect=fake_post):
            first = self.client.post(
                "/api/chat",
                json={"input": "first", "conversation": "orion-main"},
            )
            second = self.client.post(
                "/api/chat",
                json={"input": "second", "conversation": "orion-main"},
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["session_id"], "session-123")
        self.assertEqual(second.json()["session_id"], "session-123")
        self.assertEqual(len(create_calls), 1)
        self.assertEqual(len(chat_calls), 2)

        create_headers = create_calls[0][1]["headers"]
        self.assertEqual(
            create_headers["X-Hermes-Session-Key"],
            "orion:user:main",
        )
        self.assertEqual(
            create_headers["Authorization"],
            "Bearer unit-test-api-key-do-not-expose",
        )

        combined_response = json.dumps([first.json(), second.json()])
        self.assertNotIn("unit-test-api-key-do-not-expose", combined_response)

        persisted = json.loads(
            (self.state_dir / "hermes_sessions.json").read_text(encoding="utf-8")
        )
        self.assertEqual(persisted, {"orion-main": "session-123"})

    def test_status_reports_typed_first_without_secret(self) -> None:
        response = self.client.get("/api/orion/status")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["mode"], "typed-first")
        self.assertFalse(body["voice_enabled"])
        self.assertEqual(body["conversation"], "orion-main")
        self.assertTrue(body["session_key_configured"])
        self.assertNotIn("unit-test-api-key-do-not-expose", response.text)

    def test_websocket_rejects_voice_but_keeps_event_channel(self) -> None:
        with self.client.websocket_connect("/ws") as ws:
            hello = ws.receive_json()
            self.assertEqual(hello["type"], "status")
            ws.send_json({"type": "start"})
            rejected = ws.receive_json()
            self.assertEqual(rejected["type"], "error")
            self.assertIn("typed-first", rejected["message"])


if __name__ == "__main__":
    unittest.main()
