# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "httpx>=0.27",
#     "python-dotenv>=1.0",
# ]
# ///
"""Generate narration audio (WAV) from text with the Gemini TTS API.

Usage:
  uv run tts.py script.txt [-o out_dir]          # one WAV per scene block
  uv run tts.py script.txt --only 2,intro        # redo only these scenes
  uv run tts.py --text "こんにちは" [-o out.wav]  # single utterance
  uv run tts.py --text "..." --audition Zephyr,Leda,Autonoe   # compare voices
  uv run tts.py --list-voices                    # prebuilt voices for Japanese

Scene script format (script.txt): blocks separated by blank lines.
A first line starting with '#' names the block (used in the file name).
A block that is only a name is the name of the next block.

  # intro
  こんにちは。このシステムの紹介を始めます。

  # feature-1
  まず、ダッシュボードの使い方です。

API key lookup order: GEMINI_API_KEY env var -> ./.env -> ~/.claude/narration/.env
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import wave
from pathlib import Path

import httpx
from dotenv import dotenv_values

# Windows consoles default to cp932; keep Japanese output readable everywhere.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-3.8-flash-tts"
MODEL_ALIASES = {
    "flash": "gemini-3.8-flash-tts",
    "flash-lite": "gemini-3.8-flash-lite-tts",
    "lite": "gemini-3.8-flash-lite-tts",
}
DEFAULT_VOICE = "Zephyr"
DEFAULT_STYLE = "明るく、はきはきとした、親しみやすいナレーション"
USER_ENV = Path.home() / ".claude" / "narration" / ".env"
MAX_ATTEMPTS = 3
RETRY_STATUS = {429, 500, 502, 503, 504}

Job = tuple[Path, str, str]  # (output_path, text, voice)


class TTSError(Exception):
    """One utterance could not be synthesized. WAVs already written stay valid."""


# ---------------------------------------------------------------- API key ---
def resolve_api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY")
    if key:
        return key
    candidates = [Path.cwd() / ".env", USER_ENV]
    for env_path in candidates:
        if env_path.is_file():
            key = dotenv_values(env_path).get("GEMINI_API_KEY")
            if key:
                return key
    sys.exit(
        "GEMINI_API_KEY が見つかりません。次のいずれかに設定してください:\n"
        "  - 環境変数 GEMINI_API_KEY\n"
        f"  - {candidates[0]}  (GEMINI_API_KEY=...)\n"
        f"  - {candidates[1]}  (GEMINI_API_KEY=...)"
    )


# --------------------------------------------------------------- parsing ---
def parse_script(path: Path) -> list[tuple[str | None, str]]:
    """Return [(name_or_None, text), ...] from a blank-line separated script."""
    raw = path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\n\s*\n", raw.strip())
    scenes: list[tuple[str | None, str]] = []
    name = None
    for block in blocks:
        lines = [ln.rstrip() for ln in block.strip().splitlines()]
        if lines and lines[0].startswith("#"):
            name = lines[0].lstrip("#").strip() or None
            lines = lines[1:]
        text = "\n".join(ln for ln in lines if ln.strip())
        if text:
            scenes.append((name, text))
            name = None
        # A name with no text under it (blank line after "# intro") carries over to the next block.
    return scenes


def safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\s]+', "-", name.strip())
    return name.strip("-") or "scene"


def select_scenes(only: str, scenes: list[tuple[str | None, str]]) -> list[int]:
    """Resolve --only ("2,intro") to 0-based scene indexes, in script order."""
    picked: set[int] = set()
    for key in [k.strip() for k in only.split(",") if k.strip()]:
        if key.isdecimal() and 1 <= int(key) <= len(scenes):
            picked.add(int(key) - 1)
            continue
        hits = [i for i, (name, _) in enumerate(scenes)
                if name and key in (name, safe_name(name))]
        if not hits:
            sys.exit(f"--only のシーンが原稿にありません: {key}（番号は 1〜{len(scenes)}、または # の名前）")
        picked.update(hits)
    if not picked:
        sys.exit("--only にシーンの番号か名前を書いてください（例: --only 2,intro）")
    return sorted(picked)


# -------------------------------------------------------------- manifest ---
def load_manifest(path: Path) -> dict[str, dict]:
    """Entries of an existing manifest.json by file name; {} if missing or unreadable."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(entries, list):
        return {}
    return {e["file"]: e for e in entries if isinstance(e, dict) and "file" in e}


def write_manifest(path: Path, jobs: list[Job], entries: dict[str, dict]) -> None:
    """Write the entries of the planned files that exist, in script order."""
    rows = [entries[p.name] for p, _, _ in jobs if p.name in entries and p.is_file()]
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


# ------------------------------------------------------------------- API ---
def synthesize(client: httpx.Client, api_key: str, *, model: str, text: str,
               voice: str, style: str | None) -> bytes:
    annotation: dict = {"type": "speech_metadata"}
    if style:
        annotation["style"] = style
    body = {
        "model": model,
        "input": [{
            "type": "user_input",
            "content": [{"type": "text", "text": text, "annotations": [annotation]}],
        }],
        "response_format": {"type": "audio"},  # WAV, 24 kHz, 16-bit mono
        "generation_config": {"speech_config": [{"voice": voice}]},
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}

    last_err = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if attempt > 1:
            time.sleep(2 * (attempt - 1))
        try:
            resp = client.post(f"{API_BASE}/interactions", json=body, headers=headers)
        except httpx.TransportError as e:  # timeouts, dropped connections
            last_err = f"通信エラー {type(e).__name__}: {e}"
            continue
        if resp.status_code == 200:
            data = resp.json()
            audio = [
                c["data"]
                for step in data.get("steps", []) if step.get("type") == "model_output"
                for c in step.get("content", []) if c.get("type") == "audio"
            ]
            if not audio:
                raise TTSError("音声が返ってきませんでした。レスポンス:\n"
                               + json.dumps(data, ensure_ascii=False)[:2000])
            return base64.b64decode(audio[-1])
        last_err = f"HTTP {resp.status_code}: {resp.text[:1000]}"
        if resp.status_code not in RETRY_STATUS:
            break
    raise TTSError(f"Gemini API エラー: {last_err}")


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


def list_voices(client: httpx.Client, api_key: str) -> None:
    resp = client.get(
        f"{API_BASE}/voices",
        params=[("language_code", "ja-JP"), ("type", "prebuilt"), ("page_size", "100")],
        headers={"x-goog-api-key": api_key},
    )
    if resp.status_code != 200:
        sys.exit(f"Gemini API エラー: HTTP {resp.status_code}: {resp.text[:1000]}")
    for v in resp.json().get("voices", []):
        vid = v.get("id") or v.get("name") or ""
        print(f"{vid:<16} {v.get('gender', ''):<8} pitch={v.get('pitch', ''):<7} {v.get('description', '')}")


# ------------------------------------------------------------------ main ---
def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("script", nargs="?", type=Path,
                   help="scene script file (blank-line separated blocks)")
    p.add_argument("--text", "-t", help="single text to synthesize instead of a script file")
    p.add_argument("-o", "--out", type=Path,
                   help="output dir (script mode) or .wav path (--text mode)")
    p.add_argument("--voice", default=DEFAULT_VOICE,
                   help=f"prebuilt voice name (default: {DEFAULT_VOICE})")
    p.add_argument("--style", default=DEFAULT_STYLE, help="delivery instruction; '' to disable")
    p.add_argument("--model", default=DEFAULT_MODEL,
                   help=f"model id or alias flash|flash-lite (default: {DEFAULT_MODEL})")
    p.add_argument("--audition", metavar="VOICES",
                   help="comma-separated voices; with --text, writes one WAV per voice")
    p.add_argument("--only", metavar="SCENES",
                   help="comma-separated scene numbers or names; redo only these scenes of the script")
    p.add_argument("--list-voices", action="store_true",
                   help="list prebuilt voices for ja-JP and exit")
    p.add_argument("--dry-run", action="store_true",
                   help="show planned scenes/files without calling the API")
    args = p.parse_args()

    model = MODEL_ALIASES.get(args.model, args.model)
    style = args.style or None

    if args.list_voices:
        with httpx.Client(timeout=60) as client:
            list_voices(client, resolve_api_key())
        return

    if args.only is not None and (args.text or not args.script):
        p.error("--only works with a script file")

    # jobs: every file of this script / audition. selected: the ones to synthesize now.
    jobs: list[Job] = []
    selected: list[int] | None = None
    if args.text:
        if args.audition:
            out_dir = args.out or Path("audition")
            for v in [x.strip() for x in args.audition.split(",") if x.strip()]:
                jobs.append((out_dir / f"{v}.wav", args.text, v))
        else:
            jobs.append((args.out or Path("out.wav"), args.text, args.voice))
    elif args.script:
        if not args.script.is_file():
            sys.exit(f"原稿ファイルがありません: {args.script}")
        scenes = parse_script(args.script)
        if not scenes:
            sys.exit("原稿にシーンが見つかりません（空行区切りでブロックを書いてください）")
        out_dir = args.out or Path(args.script.stem)
        width = max(2, len(str(len(scenes))))
        for i, (name, text) in enumerate(scenes, 1):
            fname = f"{i:0{width}d}-{safe_name(name)}.wav" if name else f"{i:0{width}d}.wav"
            jobs.append((out_dir / fname, text, args.voice))
        if args.only is not None:
            selected = select_scenes(args.only, scenes)
    else:
        p.error("script file or --text is required")

    if selected is None:
        selected = list(range(len(jobs)))

    print(f"model={model} style={style!r}")
    if args.dry_run:
        for path, text, voice in (jobs[i] for i in selected):
            print(f"[dry-run] {path}  voice={voice}  {text[:40]!r}")
        return

    api_key = resolve_api_key()
    # Updated after every WAV, so a run that stops halfway keeps what it already paid for.
    mpath = jobs[0][0].parent / "manifest.json" if len(jobs) > 1 else None
    entries = load_manifest(mpath) if mpath else {}
    with httpx.Client(timeout=120) as client:
        for n, i in enumerate(selected):
            path, text, voice = jobs[i]
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                audio = synthesize(client, api_key, model=model, text=text, voice=voice, style=style)
            except TTSError as e:
                rest = selected[n:]
                msg = f"{e}\n未作成: {', '.join(jobs[k][0].name for k in rest)}"
                if args.script and not args.text and len(jobs) > 1:
                    msg += f"\n残りだけ作るには、同じコマンドに --only {','.join(str(k + 1) for k in rest)} を付ける"
                sys.exit(msg)
            path.write_bytes(audio)
            dur = wav_duration(path)
            print(f"{path}  {dur:6.2f}s  voice={voice}")
            if mpath:
                entries[path.name] = {"file": path.name, "voice": voice,
                                      "duration_sec": round(dur, 3), "text": text}
                write_manifest(mpath, jobs, entries)

    if mpath:
        print(f"manifest: {mpath}")
        stale = [str(i + 1) for i, (path, text, _) in enumerate(jobs)
                 if not path.is_file() or entries.get(path.name, {}).get("text") != text]
        if stale:
            print(f"まだ作っていないか、本文が原稿と違うシーン: {','.join(stale)}（--only {','.join(stale)} で作れる）")


if __name__ == "__main__":
    main()
