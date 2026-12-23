# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "httpx>=0.27",
#     "python-dotenv>=1.0",
# ]
# ///
"""tts.py のテスト。Gemini API は偽物の応答に差し替えるので、キーも通信も課金もない。

実行: uv run plugins/narration/tests/test_tts.py
"""
from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import httpx

TTS_PATH = Path(__file__).parents[1] / "skills" / "gemini-tts" / "scripts" / "tts.py"
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("tts", TTS_PATH)
tts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tts)

SCRIPT = "# intro\n一\n\n# dash board\n二\n\n三\n"


def wav_response(seconds: int = 1) -> httpx.Response:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\0\0" * 24000 * seconds)
    data = base64.b64encode(buf.getvalue()).decode()
    return httpx.Response(200, json={
        "steps": [{"type": "model_output", "content": [{"type": "audio", "data": data}]}]})


class TtsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.script = self.dir / "script.txt"
        self.script.write_text(SCRIPT, encoding="utf-8")
        self.out = self.dir / "audio"
        self.calls: list[str] = []

    def run_tts(self, *args: str, replies: tuple = ()) -> tuple[str, str]:
        """tts.py を動かす。replies を使い切ったら成功を返す。戻り値は (標準出力, 終了メッセージ)。"""
        self.calls = []
        queue = list(replies)

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls.append(json.loads(request.content)["input"][0]["content"][0]["text"])
            reply = queue.pop(0) if queue else 200
            if isinstance(reply, Exception):
                raise reply
            return wav_response() if reply == 200 else httpx.Response(reply, text="error")

        client = httpx.Client
        out, message = io.StringIO(), ""
        with (mock.patch.object(tts.httpx, "Client",
                                lambda **kw: client(transport=httpx.MockTransport(handler), **kw)),
              mock.patch.object(tts.time, "sleep"),
              mock.patch.dict(os.environ, {"GEMINI_API_KEY": "dummy"}),
              mock.patch.object(sys, "argv", ["tts.py", *args]),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO())):
            try:
                tts.main()
            except SystemExit as e:
                message = str(e.code)
        return out.getvalue(), message

    def run_script(self, *args: str, replies: tuple = ()) -> tuple[str, str]:
        return self.run_tts(str(self.script), "-o", str(self.out), *args, replies=replies)

    def manifest(self) -> list[tuple[str, str]]:
        rows = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        return [(r["file"], r["text"]) for r in rows]

    def test_all_scenes(self) -> None:
        out, message = self.run_script()
        self.assertEqual(message, "")
        self.assertEqual(self.calls, ["一", "二", "三"])
        self.assertEqual(self.manifest(), [("01-intro.wav", "一"), ("02-dash-board.wav", "二"), ("03.wav", "三")])
        self.assertNotIn("--only", out)

    def test_failure_keeps_finished_scenes_and_only_resumes(self) -> None:
        _, message = self.run_script(replies=(200, 200, 500, 500, 500))
        self.assertEqual(self.calls, ["一", "二", "三", "三", "三"])
        self.assertEqual(self.manifest(), [("01-intro.wav", "一"), ("02-dash-board.wav", "二")])
        self.assertIn("未作成: 03.wav", message)
        self.assertIn("--only 3", message)

        _, message = self.run_script("--only", "3")
        self.assertEqual(message, "")
        self.assertEqual(self.calls, ["三"])
        self.assertEqual([f for f, _ in self.manifest()], ["01-intro.wav", "02-dash-board.wav", "03.wav"])

    def test_timeout_is_retried(self) -> None:
        _, message = self.run_script(replies=(200, httpx.ReadTimeout("slow"), 200))
        self.assertEqual(message, "")
        self.assertEqual(self.calls, ["一", "二", "二", "三"])

    def test_repeated_timeout_ends_with_a_message(self) -> None:
        _, message = self.run_script(replies=(200, *[httpx.ReadTimeout("slow")] * 3))
        self.assertEqual(self.calls, ["一", "二", "二", "二"])
        self.assertIn("ReadTimeout", message)
        self.assertIn("--only 2,3", message)
        self.assertEqual(self.manifest(), [("01-intro.wav", "一")])

    def test_client_error_is_not_retried(self) -> None:
        _, message = self.run_script(replies=(400,))
        self.assertEqual(self.calls, ["一"])
        self.assertIn("HTTP 400", message)

    def test_only_by_name_updates_the_manifest(self) -> None:
        self.run_script()
        self.script.write_text(SCRIPT.replace("二", "二の直し"), encoding="utf-8")
        for key in ("dash board", "dash-board"):
            self.run_script("--only", key)
            self.assertEqual(self.calls, ["二の直し"])
        self.assertEqual(self.manifest(), [("01-intro.wav", "一"), ("02-dash-board.wav", "二の直し"), ("03.wav", "三")])

    def test_changed_scenes_that_were_not_redone_are_reported(self) -> None:
        self.run_script()
        self.script.write_text("# intro\n一の直し\n\n# dash board\n二の直し\n\n三\n", encoding="utf-8")
        out, _ = self.run_script("--only", "1")
        self.assertIn("--only 2 で", out)

    def test_unknown_scene_stops_before_any_call(self) -> None:
        for key in ("4", "0", "nope", ","):
            _, message = self.run_script("--only", key)
            self.assertIn("--only", message)
            self.assertEqual(self.calls, [])

    def test_only_needs_a_script(self) -> None:
        _, message = self.run_tts("--text", "一", "--only", "1")
        self.assertEqual(message, "2")
        self.assertEqual(self.calls, [])

    def test_dry_run_lists_only_the_selected_scenes(self) -> None:
        out, _ = self.run_script("--dry-run", "--only", "2")
        self.assertIn("02-dash-board.wav", out)
        self.assertNotIn("01-intro.wav", out)
        self.assertEqual(self.calls, [])

    def test_audition_failure_does_not_suggest_only(self) -> None:
        _, message = self.run_tts("--text", "一", "--audition", "Zephyr,Leda", "-o", str(self.out), replies=(200, 400))
        self.assertIn("未作成: Leda.wav", message)
        self.assertNotIn("--only", message)

    def test_name_followed_by_a_blank_line_names_the_next_scene(self) -> None:
        self.script.write_text("# intro\n\n一\n\n二\n\n# 見出しだけ\n\n# end\n三\n", encoding="utf-8")
        self.assertEqual(tts.parse_script(self.script), [("intro", "一"), (None, "二"), ("end", "三")])


if __name__ == "__main__":
    unittest.main()
