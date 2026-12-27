"""Freefall for Windows — Desktop Control Center Backend.

A local-only Starlette + Uvicorn server that connects a Windows-native UI
(opened as a standalone Edge app window) directly to Freefall's real Python
engine: screen capture (mss), Brain loop, SafetyGate confirmations,
kill switch (Esc x2), providers, telemetry logs, and brain WebSocket status.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import json
import os
import re
import socket
import subprocess
import sys
import time
import uuid
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

# Ensure src/ is importable if launched directly
REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.exists() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from freefall import __version__
from freefall.act.backend import make_input_backend
from freefall.act.executor import ExecResult, Executor
from freefall.brain import Brain, BrainConfig, Printer
from freefall.capture.backends import make_backend
from freefall.capture.capturer import Capturer
from freefall.capture.displays import cursor_position, list_displays, pick_display
from freefall.capture.gate import ChangeGate
from freefall.capture.ring import FrameRing
from freefall.cli import KEY_ENV_FOR, _key_vendor, _vendor_has_key
from freefall.clock import SessionClock
from freefall.commands import Command, parse_line
from freefall.config import Config, load_config, split_spec
from freefall.decide import get_decider
from freefall.providers import get_provider
from freefall.providers._http import aclose_all
from freefall.safety import KillSwitch, SafetyGate
from freefall.safety.gate import Verdict
from freefall.tasks import TaskStore
from freefall.telemetry import Telemetry, iter_run

UI_DIR = Path(__file__).resolve().parent
INDEX_HTML = UI_DIR / "index.html"
DEFAULT_PORT = int(os.environ.get("FREEFALL_UI_PORT", "8787"))
BRAIN_WS_PORT = int(os.environ.get("FREEFALL_BRAIN_PORT", "8765"))
RUNS_DIR = REPO_ROOT / "runs"

# Recommended provider presets for the Windows UI
PROVIDER_PRESETS = [
    {
        "id": "fake:demo",
        "vendor": "fake",
        "label": "Demo (Offline)",
        "description": "Scripted dry-run model — no API key, no network",
        "needs_key": False,
        "key_env": None,
        "models": ["fake:demo"],
    },
    {
        "id": "gemini:gemini-3.1-flash-lite",
        "vendor": "gemini",
        "label": "Google Gemini",
        "description": "Fast multimodal vision model from Google",
        "needs_key": True,
        "key_env": "GEMINI_API_KEY",
        "models": [
            "gemini:gemini-3.1-flash-lite",
            "gemini:gemini-2.5-flash",
            "gemini:gemini-2.5-pro",
        ],
    },
    {
        "id": "openrouter:anthropic/claude-haiku-5.5",
        "vendor": "openrouter",
        "label": "OpenRouter",
        "description": "One key for Claude, Gemini, GPT, and more",
        "needs_key": True,
        "key_env": "OPENROUTER_API_KEY",
        "models": [
            "openrouter:anthropic/claude-haiku-5.5",
            "openrouter:google/gemini-3.1-flash-lite",
            "openrouter:openai/gpt-4o-mini",
        ],
    },
    {
        "id": "openai:gpt-6-luna",
        "vendor": "openai",
        "label": "OpenAI",
        "description": "OpenAI Responses API with fast decision checks",
        "needs_key": True,
        "key_env": "OPENAI_API_KEY",
        "models": [
            "openai:gpt-6-luna",
            "openai:gpt-4.1-mini",
            "openai:gpt-4o-mini",
        ],
    },
    {
        "id": "anthropic:claude-haiku-5-5",
        "vendor": "anthropic",
        "label": "Anthropic Claude",
        "description": "Claude Messages API, streamed line by line",
        "needs_key": True,
        "key_env": "ANTHROPIC_API_KEY",
        "models": [
            "anthropic:claude-haiku-5-5",
            "anthropic:claude-sonnet-4-5",
        ],
    },
    {
        "id": "deepseek:deepseek-flash",
        "vendor": "deepseek",
        "label": "DeepSeek",
        "description": "Fast streamed chat completions with vision",
        "needs_key": True,
        "key_env": "DEEPSEEK_API_KEY",
        "models": ["deepseek:deepseek-flash"],
    },
    {
        "id": "ollama:moondream",
        "vendor": "ollama",
        "label": "Ollama (Local)",
        "description": "Fast local vision & instant app commands (1.7 GB, no key)",
        "needs_key": False,
        "key_env": None,
        "models": ["ollama:moondream", "ollama:qwen2.5vl:3b"],
    },
]

LOCAL_SERVERS = [
    ("ollama", "http://localhost:11434/v1/models"),
    ("lmstudio", "http://localhost:1234/v1/models"),
    ("vllm", "http://localhost:8000/v1/models"),
]


# ------------------------------------------------------------------ Windows App Launcher & Smart Action Router
_START_APPS_CACHE: list[dict[str, str]] = []
_START_APPS_LOADED_AT: float = 0.0

_WELL_KNOWN_APPS: dict[str, str] = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "paint": "mspaint.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "files": "explorer.exe",
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "task manager": "taskmgr.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "terminal": "wt.exe",
    "powershell": "powershell.exe",
    "snipping tool": "ms-screenclip:",
    "whatsapp": "whatsapp:",
    "spotify": "spotify:",
    "edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
}

_WELL_KNOWN_SITES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "github": "https://github.com",
    "chatgpt": "https://chatgpt.com",
    "whatsapp web": "https://web.whatsapp.com",
    "instagram": "https://www.instagram.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "reddit": "https://www.reddit.com",
    "linkedin": "https://www.linkedin.com",
    "maps": "https://maps.google.com",
    "google maps": "https://maps.google.com",
}

_FOLDER_SHORTCUTS: dict[str, Path] = {
    "downloads": Path.home() / "Downloads",
    "download": Path.home() / "Downloads",
    "desktop": Path.home() / "Desktop",
    "documents": Path.home() / "Documents",
    "document": Path.home() / "Documents",
    "pictures": Path.home() / "Pictures",
    "photos": Path.home() / "Pictures",
    "music": Path.home() / "Music",
    "videos": Path.home() / "Videos",
    "home": Path.home(),
}


def _load_start_apps(force: bool = False) -> list[dict[str, str]]:
    """Query Windows Start Menu apps (Store + Desktop) via PowerShell Get-StartApps."""
    global _START_APPS_CACHE, _START_APPS_LOADED_AT
    if not force and _START_APPS_CACHE and (time.time() - _START_APPS_LOADED_AT) < 300:
        return _START_APPS_CACHE
    try:
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress",
            ],
            stderr=subprocess.DEVNULL,
            timeout=8,
            text=True,
            encoding="utf-8",
            errors="ignore",
        ).strip()
        if out:
            data = json.loads(out)
            if isinstance(data, dict):
                data = [data]
            _START_APPS_CACHE = [
                {"name": str(item.get("Name", "")).strip(), "app_id": str(item.get("AppID", "")).strip()}
                for item in data
                if item.get("Name") and item.get("AppID")
            ]
            _START_APPS_LOADED_AT = time.time()
    except Exception:
        pass
    return _START_APPS_CACHE


def _resolve_windows_target(raw_name: str) -> dict[str, str] | None:
    """Resolve an app name, folder name, or URL/site into a concrete launch target."""
    name = re.sub(r"\s+", " ", raw_name.strip(" .!?\"'")).strip()
    if not name:
        return None
    low = name.lower()
    # Strip trailing filler like "app", "application", "folder", "window"
    low_clean = re.sub(r"\s+(?:app|application|program|software|folder|window)$", "", low).strip()
    if not low_clean:
        low_clean = low

    # 1. Explicit URL or bare domain
    if re.match(r"^https?://", low_clean):
        return {"kind": "url", "label": name, "target": name}
    if re.match(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/\S*)?$", low_clean) and not low_clean.endswith(".exe"):
        return {"kind": "url", "label": low_clean, "target": "https://" + low_clean}

    # 2. Windows user folders
    if low_clean in _FOLDER_SHORTCUTS and _FOLDER_SHORTCUTS[low_clean].exists():
        p = _FOLDER_SHORTCUTS[low_clean]
        return {"kind": "folder", "label": p.name or str(p), "target": str(p)}

    # 3. Search installed Start Menu apps first (exact match, then substring)
    apps = _load_start_apps()
    exact = next((a for a in apps if a["name"].lower() == low_clean), None)
    if exact:
        return {"kind": "app_id", "label": exact["name"], "target": exact["app_id"]}
    # Prefer shortest app name containing the query (so "WhatsApp" beats "WhatsApp Beta Helper")
    partial = sorted(
        (a for a in apps if low_clean in a["name"].lower() or a["name"].lower() in low_clean),
        key=lambda a: len(a["name"]),
    )
    if partial and len(low_clean) >= 3:
        return {"kind": "app_id", "label": partial[0]["name"], "target": partial[0]["app_id"]}

    # 4. Well-known Windows executables / URI schemes (settings, calc, notepad, whatsapp:, etc.)
    if low_clean in _WELL_KNOWN_APPS:
        return {"kind": "shell", "label": low_clean.title(), "target": _WELL_KNOWN_APPS[low_clean]}

    # 5. Well-known websites
    if low_clean in _WELL_KNOWN_SITES:
        return {"kind": "url", "label": low_clean.title(), "target": _WELL_KNOWN_SITES[low_clean]}

    return None


# Safe mapping of user app names -> Windows process names for graceful close (CloseMainWindow)
_CLOSE_PROCESS_MAP: dict[str, tuple[str, list[str]]] = {
    "google chrome": ("Google Chrome", ["chrome"]),
    "chrome": ("Google Chrome", ["chrome"]),
    "microsoft edge": ("Microsoft Edge", ["msedge"]),
    "edge": ("Microsoft Edge", ["msedge"]),
    "brave": ("Brave", ["brave"]),
    "firefox": ("Firefox", ["firefox"]),
    "whatsapp": ("WhatsApp", ["WhatsApp", "WhatsApp.Root"]),
    "notepad": ("Notepad", ["Notepad", "notepad"]),
    "calculator": ("Calculator", ["CalculatorApp", "calc"]),
    "calc": ("Calculator", ["CalculatorApp", "calc"]),
    "paint": ("Paint", ["mspaint"]),
    "vs code": ("VS Code", ["Code"]),
    "vscode": ("VS Code", ["Code"]),
    "visual studio code": ("VS Code", ["Code"]),
    "pycharm": ("PyCharm", ["pycharm64", "pycharm"]),
    "postman": ("Postman", ["Postman"]),
    "spotify": ("Spotify", ["Spotify"]),
    "telegram": ("Telegram", ["Telegram"]),
    "settings": ("Settings", ["SystemSettings"]),
    "task manager": ("Task Manager", ["Taskmgr"]),
}


def _resolve_close_target(raw_name: str) -> tuple[str, list[str]] | None:
    low = re.sub(r"\s+", " ", (raw_name or "").strip(" .!?\"'")).lower()
    low = re.sub(r"\s+(?:app|application|program|browser|window)$", "", low).strip()
    if low in _CLOSE_PROCESS_MAP:
        return _CLOSE_PROCESS_MAP[low]
    for key, val in _CLOSE_PROCESS_MAP.items():
        if key in low or (len(low) >= 4 and low in key):
            return val
    return None


def _close_windows_app(proc_names: list[str]) -> bool:
    """Gracefully close matching Windows app windows (CloseMainWindow, never kills OS processes)."""
    if not proc_names:
        return False
    quoted = ",".join(f"'{p}'" for p in proc_names)
    ps = (
        f"$closed = $false; "
        f"Get-Process -Name @({quoted}) -ErrorAction SilentlyContinue | ForEach-Object {{ "
        f"  if ($_.MainWindowHandle -ne 0) {{ if ($_.CloseMainWindow()) {{ $closed = $true }} }} "
        f"}}; "
        f"if (-not $closed) {{ "
        f"  $p = Get-Process -Name @({quoted}) -ErrorAction SilentlyContinue | Select-Object -First 1; "
        f"  if ($p) {{ Stop-Process -Name @({quoted}) -ErrorAction SilentlyContinue; $closed = $true }} "
        f"}}; "
        f"if ($closed) {{ 'CLOSED' }} else {{ 'NOT_RUNNING' }}"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps],
            stderr=subprocess.DEVNULL,
            timeout=6,
            text=True,
        ).strip()
        return "CLOSED" in out
    except Exception:
        return False


def _launch_windows_target(resolved: dict[str, str]) -> None:
    kind = resolved["kind"]
    target = resolved["target"]
    if kind == "app_id":
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{target}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif kind == "url":
        webbrowser.open(target)
    elif kind == "folder":
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        os.startfile(target)  # type: ignore[attr-defined]


_TELUGU_RX = re.compile(r"[\u0C00-\u0C7F]")

# Map Telugu & Tanglish app/site/folder names to English canonical targets
_TELUGU_NAMES: dict[str, str] = {
    "వాట్సాప్": "whatsapp",
    "వాట్స్అప్": "whatsapp",
    "నోట్ ప్యాడ్": "notepad",
    "నోట్‌ప్యాడ్": "notepad",
    "నోట్ప్యాడ్": "notepad",
    "క్యాలిక్యులేటర్": "calculator",
    "కాలిక్యులేటర్": "calculator",
    "క్రోమ్": "chrome",
    "గూగుల్ క్రోమ్": "google chrome",
    "ఎడ్జ్": "edge",
    "బ్రేవ్": "brave",
    "యూట్యూబ్": "youtube",
    "యుట్యూబ్": "youtube",
    "గూగుల్": "google",
    "జీమెయిల్": "gmail",
    "జిమెయిల్": "gmail",
    "గిట్‌హబ్": "github",
    "గిట్ హబ్": "github",
    "చాట్ జిపిటి": "chatgpt",
    "చాట్‌జిపిటి": "chatgpt",
    "ఇన్‌స్టాగ్రామ్": "instagram",
    "ఇన్స్టాగ్రామ్": "instagram",
    "సెట్టింగ్స్": "settings",
    "సెట్టింగ్‌లు": "settings",
    "డౌన్‌లోడ్స్": "downloads",
    "డౌన్లోడ్స్": "downloads",
    "డెస్క్‌టాప్": "desktop",
    "డాక్యుమెంట్స్": "documents",
    "ఫోటోలు": "pictures",
    "పిక్చర్స్": "pictures",
    "ఫైల్స్": "explorer",
    "ఫైల్ ఎక్స్‌ప్లోరర్": "explorer",
    "ఎక్స్‌ప్లోరర్": "explorer",
    "పైంట్": "paint",
    "పెయింట్": "paint",
    "స్పాటిఫై": "spotify",
    "కెమెరా": "camera",
    "విఎస్ కోడ్": "vs code",
    "పైచార్మ్": "pycharm",
    "పైచారం": "pycharm",
    "పైచరం": "pycharm",
    "పై చార్మ్": "pycharm",
    "పై చారం": "pycharm",
    "పోస్ట్‌మాన్": "postman",
    "పోస్ట్మాన్": "postman",
    "డాకర్": "docker desktop",
    "ఓబిఎస్": "obs studio",
    "గిట్ బ్యాష్": "git bash",
    "టెర్మినల్": "terminal",
}


def _has_telugu(text: str) -> bool:
    return bool(_TELUGU_RX.search(text or ""))


def _is_telugu_mode(text: str = "") -> bool:
    return _has_telugu(text) or controller.voice_lang.lower().startswith("te")


async def _translate_en_to_te(text: str) -> str:
    """Translate short English screen descriptions/replies to Telugu cleanly."""
    clean = (text or "").strip()
    if not clean or _has_telugu(clean):
        return clean
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                "https://api.mymemory.translated.net/get",
                params={"q": clean[:450], "langpair": "en|te"},
            )
            if resp.status_code == 200:
                tr = str(resp.json().get("responseData", {}).get("translatedText") or "").strip()
                # Strip any stray bidi control chars
                tr = re.sub(r"[\u200b-\u200f\u061c\ufeff]", "", tr).strip()
                if tr:
                    return tr
    except Exception:
        pass
    return clean


def _normalize_telugu_command(text: str) -> str:
    """Convert common Telugu/Tanglish voice commands to canonical English intents."""
    s = re.sub(r"\s+", " ", (text or "").strip()).strip(".,!?।")
    low = s.lower()

    # Stop listening
    if re.search(r"(?:వినడం\s*ఆపు|మైక్\s*ఆఫ్|ఆపు|ఆపండి|స్టాప్\s*లిసనింగ్|aapu|mic\s*off)", s, re.I):
        return "stop listening"

    # Replace known Telugu app/site/folder words inside the phrase
    for te, en in _TELUGU_NAMES.items():
        if te in s:
            s = s.replace(te, en)
    low = s.lower()

    # Screen Q&A in Telugu
    if re.search(r"(?:స్క్రీన్.{0,12}(?:ఏముంది|ఏం\s*కనిపిస్తుంది|చదువు|వివరించు|చెప్పు)|ఏముంది\s*స్క్రీన్|screen\s+meeda\s+emundi)", s, re.I):
        return "what is on my screen?"

    # Scroll commands
    if re.search(r"(?:కిందకి|కిందికి|డౌన్).{0,8}(?:స్క్రోల్|వెళ్ళు|తిప్పు)|(?:స్క్రోల్).{0,8}(?:కిందకి|కిందికి|డౌన్)|kindaki\s*scroll", s, re.I):
        return "scroll down"
    if re.search(r"(?:పైకి|అప్).{0,8}(?:స్క్రోల్|వెళ్ళు|తిప్పు)|(?:స్క్రోల్).{0,8}(?:పైకి|అప్)|paiki\s*scroll", s, re.I):
        return "scroll up"
    if re.search(r"^(?:కిందకి|కిందికి)$", s):
        return "scroll down"
    if re.search(r"^(?:పైకి)$", s):
        return "scroll up"

    # Tab / window shortcuts in Telugu
    if re.search(r"(?:కొత్త\s*ట్యాబ్|న్యూ\s*ట్యాబ్)", s):
        return "new tab"
    if re.search(r"(?:తర్వాతి\s*ట్యాబ్|నెక్స్ట్\s*ట్యాబ్)", s):
        return "next tab"
    if re.search(r"(?:ముందు\s*ట్యాబ్|ప్రీవియస్\s*ట్యాబ్)", s):
        return "previous tab"
    if re.search(r"(?:ట్యాబ్\s*మూసివేయి|క్లోజ్\s*ట్యాబ్|ట్యాబ్\s*క్లోజ్)", s):
        return "close tab"
    if re.search(r"(?:వెనక్కి|బ్యాక్)", s):
        return "go back"
    if re.search(r"(?:ముందుకు|ఫార్వర్డ్)", s):
        return "go forward"
    if re.search(r"(?:రీలోడ్|రీఫ్రెష్)", s):
        return "reload"
    if re.search(r"(?:కాపీ)", s):
        return "copy"
    if re.search(r"(?:పేస్ట్)", s):
        return "paste"
    if re.search(r"(?:సేవ్)", s):
        return "save"
    if re.search(r"(?:స్క్రీన్‌షాట్|స్క్రీన్\s*షాట్)", s):
        return "screenshot"
    if re.search(r"(?:డెస్క్‌టాప్\s*చూపించు|డెస్క్‌టాప్\s*కి\s*వెళ్ళు)", s):
        return "show desktop"
    if re.search(r"(?:మినిమైజ్)", s):
        return "minimize window"
    if re.search(r"(?:మాక్సిమైజ్)", s):
        return "maximize window"

    # YouTube search in Telugu: "<query> యూట్యూబ్ లో వెతుకు/సెర్చ్/ప్లే చెయ్"
    m = re.search(r"^(.+?)\s*(?:youtube|యూట్యూబ్)\s*(?:లో|lo)\s*(?:వెతుకు|సెర్చ్|ప్లే|search|play|చూపించు)", s, re.I)
    if m and m.group(1).strip():
        return f"search YouTube for {m.group(1).strip()}"

    # Google search in Telugu: "<query> గూగుల్ లో వెతుకు/సెర్చ్ చెయ్"
    m = re.search(r"^(.+?)\s*(?:google|గూగుల్)?\s*(?:లో|lo)?\s*(?:సెర్చ్\s*చెయ్|సెర్చ్\s*చేయి|వెతుకు|వెతకండి|శోధించు|search\s*chey)", s, re.I)
    if m and m.group(1).strip():
        q = re.sub(r"\s*(?:google|గూగుల్)\s*(?:లో|lo)?$", "", m.group(1).strip(), flags=re.I).strip()
        if q:
            return f"search Google for {q}"

    # Close app in Telugu: "google chrome క్లోజ్ చెయ్" / "క్రోమ్ మూసివేయి" / "chrome close chey"
    m = re.search(
        r"^(.+?)\s*(?:క్లోజ్\s*చెయ్|క్లోజ్\s*చేయి|క్లోజ్\s*చేయండి|క్లోజ్|మూసివేయి|మూసివేయండి|మూసేయి|ఆఫ్\s*చెయ్|close\s*chey|close\s*cheyi|museyi)$",
        s,
        re.I,
    )
    if m and m.group(1).strip() and "tab" not in s.lower() and "ట్యాబ్" not in s:
        target = re.sub(r"\s*(?:యాప్|అప్లికేషన్|బ్రౌజర్|app|browser|ni|ను|ని)$", "", m.group(1).strip(), flags=re.I).strip()
        if target:
            return f"close {target}"

    # Reverse order: "క్లోజ్ chrome" / "మూసివేయి whatsapp"
    m = re.search(r"^(?:క్లోజ్|మూసివేయి|మూసేయి|close\s*chey)\s+(.+)$", s, re.I)
    if m and m.group(1).strip() and "tab" not in s.lower() and "ట్యాబ్" not in s:
        return f"close {m.group(1).strip()}"

    # Strip common Telugu polite lead-ins ("నాకు ", "దయచేసి ")
    s = re.sub(r"^(?:దయచేసి|నాకు|ఒకసారి|ఇప్పుడు|నువ్వు)\s+", "", s).strip()

    # Open app in Telugu: "whatsapp ఓపెన్ చెయ్" / "పైచారం ఓపెన్ చేసి" / "whatsapp తెరువు"
    m = re.search(
        r"^(.+?)\s*(?:ఓపెన్\s*చెయ్|ఓపెన్\s*చేయి|ఓపెన్\s*చేసి|ఓపెన్\s*చేయండి|ఓపెన్\s*చేయవా|ఓపెన్|తెరువు|తెరవండి|తీయి|స్టార్ట్\s*చెయ్|చూపించు|open\s*chey|open\s*cheyi|open\s*chesi|teruvu)$",
        s,
        re.I,
    )
    if m and m.group(1).strip():
        target = re.sub(r"\s*(?:యాప్|అప్లికేషన్|app|ni|ను|ని)$", "", m.group(1).strip(), flags=re.I).strip()
        if target:
            return f"open {target}"

    # Reverse order: "ఓపెన్ whatsapp" / "తెరువు notepad"
    m = re.search(r"^(?:ఓపెన్|తెరువు|తీయి|స్టార్ట్|open\s*chey)\s+(.+)$", s, re.I)
    if m and m.group(1).strip():
        return f"open {m.group(1).strip()}"

    # Type text in Telugu: "టైప్ చెయ్ hello" / "hello టైప్ చెయ్"
    m = re.search(r"^(?:టైప్\s*చెయ్|టైప్\s*చేయి|రాయి|type\s*chey)\s+(.+)$", s, re.I)
    if m and m.group(1).strip():
        return f"type {m.group(1).strip()}"
    m = re.search(r"^(.+?)\s*(?:టైప్\s*చెయ్|టైప్\s*చేయి|type\s*chey)$", s, re.I)
    if m and m.group(1).strip():
        return f"type {m.group(1).strip()}"

    return s


def _normalize_voice_text(text: str) -> str:
    """Clean polite/conversational filler from speech-to-text output (English + Telugu)."""
    text = _normalize_telugu_command(text)
    s = re.sub(r"\s+", " ", text.strip()).strip(".,!?")
    # Strip leading polite phrases repeatedly
    lead_rx = re.compile(
        r"^(?:hey\s+freefall|freefall|ok\s+freefall|okay|please|kindly|hi|hello|"
        r"i\s+(?:want|would\s+like|need)\s+(?:you\s+)?to|can\s+you|could\s+you|would\s+you|will\s+you|just|let'?s)\s+",
        re.I,
    )
    while True:
        ns = lead_rx.sub("", s).strip(" ,")
        if ns == s:
            break
        s = ns
    # Strip trailing filler ("please", "please open", "for me", "now", "right now")
    s = re.sub(r"\s+(?:please(?:\s+(?:open|launch|start|do\s+it|run))?|for\s+me|right\s+now|now|thanks|thank\s+you)$", "", s, flags=re.I).strip()
    return s


def _match_windows_action(raw_text: str) -> dict[str, Any] | None:
    """Match conversational voice/text commands into fast, reliable Windows actions."""
    import urllib.parse

    clean = _normalize_voice_text(raw_text)
    low = clean.lower()

    # 0. Voice control commands (handled cleanly)
    if re.match(r"^(?:stop\s+listening|mute\s+mic|mic\s+off|turn\s+off\s+mic|pause\s+listening)$", low):
        return {"kind": "say_only", "text": "Voice listening paused."}

    # 1. Explicit URL anywhere inside the prompt (e.g. "open chrome and go to https://github.com/odoo/odoo/releases")
    url_m = re.search(r"(https?://[^\s\"'<>]+)", clean, re.I)
    if url_m:
        url = url_m.group(1).rstrip(".,);")
        extra_search = None
        sm = re.search(r"search\s+(?:google\s+)?for\s+[\"']([^\"']+)[\"']", clean, re.I)
        if sm:
            extra_search = sm.group(1).strip()
        urls = [url]
        if extra_search:
            q = urllib.parse.quote_plus(extra_search)
            tbs = "&tbs=qdr:h" if re.search(r"\b(?:last|past|next|1)\s*hour\b", low) else ""
            urls.append(f"https://www.google.com/search?q={q}{tbs}")
        return {"kind": "open_urls", "urls": urls, "raw": f'open "{urls[0]}"'}

    # 2. Search YouTube
    m = re.match(r"^(?:search\s+youtube\s+for|youtube\s+search|play)\s+(.+?)(?:\s+on\s+youtube)?$", clean, re.I)
    if m and ("youtube" in low or low.startswith("play ")):
        query = m.group(1).strip(" \"'.")
        if query:
            url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(query)}"
            return {"kind": "open_urls", "urls": [url], "label": f"YouTube search: {query}", "raw": f'open "{url}"'}

    # 3. Search Google / web (supports "last hour" / "past hour" filter!)
    m = re.match(r"^(?:search(?:\s+google|\s+the\s+web|\s+online)?\s+for|google(?:\s+search)?|look\s+up|find\s+info\s+(?:about|on))\s+(.+)$", clean, re.I)
    if m:
        query = m.group(1).strip(" \"'.")
        query = re.sub(r"\s+(?:in|on)\s+(?:the\s+)?(?:past|last)\s+hour$", "", query, flags=re.I).strip()
        if query:
            tbs = "&tbs=qdr:h" if re.search(r"\b(?:last|past|within\s+1)\s+hour\b", low) else ""
            url = f"https://www.google.com/search?q={urllib.parse.quote_plus(query)}{tbs}"
            suffix = " (past hour)" if tbs else ""
            return {"kind": "open_urls", "urls": [url], "label": f"Google search: {query}{suffix}", "raw": f'open "{url}"'}

    # 4. Multi-step: "open <app> and type <text>"
    m = re.match(r"^(?:open|launch|start)\s+(?:the\s+|my\s+)?(.+?)\s+and\s+(?:type|write)\s+[\"']?(.+?)[\"']?$", clean, re.I)
    if m:
        app_name, to_type = m.group(1).strip(), m.group(2).strip()
        resolved = _resolve_windows_target(app_name)
        if resolved and to_type:
            return {"kind": "open_and_type", "resolved": resolved, "text": to_type, "raw": f'open "{resolved["label"]}"'}

    # 4b. Close app directly ("close Google Chrome", "quit WhatsApp", "exit Notepad") — avoids press denied!
    m = re.match(r"^(?:close|quit|exit|shut\s+down|kill|turn\s+off)\s+(?:the\s+|my\s+)?(.+)$", clean, re.I)
    if m and not re.search(r"^(?:tab|this\s+tab|the\s+tab|window|this\s+window|current\s+window)$", m.group(1).strip(), re.I):
        target = _resolve_close_target(m.group(1).strip())
        if target:
            label, procs = target
            return {"kind": "close_app", "label": label, "procs": procs, "raw": f'close "{label}"'}

    # 5. Open / launch / start / run <app|folder|site>
    m = re.match(r"^(?:open(?:\s+up)?|launch|start|run|bring\s+up|go\s+to)\s+(?:the\s+|my\s+|a\s+)?(.+)$", clean, re.I)
    if m:
        candidate = m.group(1).strip()
        if not re.search(r"\b(?:and|then|to\s+(?:search|send|type|write|click|call|message))\b", candidate, re.I):
            resolved = _resolve_windows_target(candidate)
            if resolved:
                return {"kind": "open", "resolved": resolved, "raw": f'open "{resolved["label"]}"'}

    # 6. Scroll commands
    m = re.match(r"^scroll\s+(up|down|top|bottom)(?:\s+(?:by\s+)?(\d{1,2}))?(?:\s+(?:a\s+little|a\s+bit|more|times|steps|pages?))?$", low)
    if m:
        direction = m.group(1)
        if direction == "top":
            return {"kind": "command", "verb": "press", "raw": "press control+home", "label": "Scroll to top"}
        if direction == "bottom":
            return {"kind": "command", "verb": "press", "raw": "press control+end", "label": "Scroll to bottom"}
        notches = int(m.group(2)) if m.group(2) else 4
        dy = -notches * 120 if direction == "down" else notches * 120
        return {"kind": "command", "verb": "scroll", "raw": f"scroll 640 360 0 {dy}", "label": f"Scroll {direction}"}

    # 7. Common shortcuts & window controls
    shortcuts: dict[str, tuple[str, str]] = {
        "next tab": ("press control+tab", "Next tab"),
        "previous tab": ("press control+shift+tab", "Previous tab"),
        "prev tab": ("press control+shift+tab", "Previous tab"),
        "new tab": ("press control+t", "New tab"),
        "open new tab": ("press control+t", "New tab"),
        "close tab": ("press control+w", "Close tab"),
        "reopen tab": ("press control+shift+t", "Reopen tab"),
        "zoom in": ("press control+=", "Zoom in"),
        "zoom out": ("press control+-", "Zoom out"),
        "reset zoom": ("press control+0", "Reset zoom"),
        "go back": ("press alt+left", "Go back"),
        "back": ("press alt+left", "Go back"),
        "go forward": ("press alt+right", "Go forward"),
        "forward": ("press alt+right", "Go forward"),
        "reload": ("press control+r", "Reload"),
        "refresh": ("press control+r", "Refresh"),
        "undo": ("press control+z", "Undo"),
        "redo": ("press control+y", "Redo"),
        "copy": ("press control+c", "Copy"),
        "paste": ("press control+v", "Paste"),
        "select all": ("press control+a", "Select all"),
        "save": ("press control+s", "Save"),
        "find": ("press control+f", "Find"),
        "enter": ("press return", "Enter"),
        "press enter": ("press return", "Enter"),
        "escape": ("press escape", "Escape"),
        "minimize": ("press cmd+down", "Minimize window"),
        "minimize window": ("press cmd+down", "Minimize window"),
        "maximize": ("press cmd+up", "Maximize window"),
        "maximize window": ("press cmd+up", "Maximize window"),
        "show desktop": ("press cmd+d", "Show desktop"),
        "switch window": ("press alt+tab", "Switch window"),
        "next window": ("press alt+tab", "Switch window"),
        "screenshot": ("press cmd+shift+s", "Screenshot tool"),
        "take screenshot": ("press cmd+shift+s", "Screenshot tool"),
        "close window": ("press alt+f4", "Close window"),
    }
    if low in shortcuts:
        raw_cmd, label = shortcuts[low]
        return {"kind": "command", "verb": "press", "raw": raw_cmd, "label": label}

    # 8. Explicit press chord ("press ctrl+t", "press enter")
    m = re.match(r"^(?:press|hit)\s+([a-z0-9+\- ]{1,30})$", low)
    if m:
        combo = m.group(1).strip().replace("ctrl", "control").replace("enter", "return").replace(" ", "+")
        return {"kind": "command", "verb": "press", "raw": f"press {combo}", "label": f"Press {combo}"}

    # 9. Type text ("type hello world")
    m = re.match(r"^(?:type|write)\s+[\"']?(.+?)[\"']?$", clean, re.I)
    if m:
        txt = m.group(1).strip()
        if txt:
            escaped = txt.replace('"', '\\"')
            return {"kind": "command", "verb": "type", "raw": f'type "{escaped}"', "label": "Type text"}

    # 10. Screen visual Q&A (perfect fit for local moondream!)
    if re.search(
        r"\b(?:what(?:'s|\s+is)\s+on\s+(?:my\s+|the\s+)?screen|describe\s+(?:my\s+|the\s+)?screen|what\s+do\s+you\s+see|read\s+(?:my\s+|the\s+)?screen|explain\s+(?:my\s+|the\s+)?screen|summarize\s+(?:my\s+|the\s+)?screen|look\s+at\s+(?:my\s+|the\s+)?screen)\b",
        low,
    ):
        return {"kind": "describe_screen", "question": raw_text.strip()}

    # 11. Any single short question goes to moondream screen Q&A when on moondream
    if raw_text.strip().endswith("?") or re.match(r"^(?:what|who|where|how|why|which|is\s+there|are\s+there|can\s+you\s+see)\b", low):
        return {"kind": "describe_screen", "question": raw_text.strip()}

    return None


def _port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _capture_snapshot_jpeg(max_edge: int = 1280, quality: int = 72) -> dict[str, Any]:
    return grab_screen_jpeg(max_edge=max_edge, quality=quality)


def grab_screen_jpeg(max_edge: int = 1280, quality: int = 70) -> dict[str, Any]:
    """Fast, safe snapshot of the primary Windows monitor using mss + Pillow."""
    import io
    import mss
    from PIL import Image

    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        shot = sct.grab(mon)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        orig_w, orig_h = img.size
        if max(orig_w, orig_h) > max_edge:
            scale = max_edge / max(orig_w, orig_h)
            img = img.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        data = buf.getvalue()
        cx, cy = (0, 0)
        try:
            cx, cy = cursor_position()
        except Exception:
            pass
        return {
            "jpeg": data,
            "width": img.size[0],
            "height": img.size[1],
            "display_width": orig_w,
            "display_height": orig_h,
            "cursor_x": int(cx),
            "cursor_y": int(cy),
            "t": time.time(),
        }


@dataclass
class PendingConfirm:
    id: str
    command: str
    verb: str
    reason: str
    risk: float
    future: asyncio.Future[bool]
    created_at: float = field(default_factory=time.time)
    timeout_s: float = 30.0


class LiveTelemetry(Telemetry):
    """Telemetry wrapper that writes JSONL logs AND broadcasts events to the UI."""

    def __init__(self, runs_dir: Path, clock: SessionClock, emit):
        super().__init__(runs_dir, clock, enabled=True)
        self._emit = emit

    def event(self, type_: str, **fields: Any) -> None:
        super().event(type_, **fields)
        payload = {"t": round(self.clock.now(), 4), "type": type_, **fields}
        self._emit({"kind": "telemetry", "event": payload})


@dataclass
class TaskItem:
    id: str
    text: str
    mode: str
    lane: str  # "parallel" | "serial"
    status: str = "queued"  # "queued" | "running" | "done" | "error" | "stopped"
    summary: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "mode": self.mode,
            "lane": self.lane,
            "status": self.status,
            "summary": self.summary,
            "error": self.error,
            "created_at": self.created_at,
        }


def _split_compound_tasks(text: str) -> list[str]:
    """Split obvious chained commands like 'open WhatsApp, open Notepad and search Google for X'."""
    s = re.sub(r"\s+", " ", (text or "").strip())
    if not s:
        return []
    # Leave long multi-sentence AI prompts containing URLs intact
    if len(s) > 180 and "http" in s.lower():
        return [s]
    # Keep "open X and type Y" together as one compound command
    if re.match(r"^(?:open|launch|start)\s+.+?\s+and\s+(?:type|write)\s+", s, re.I):
        return [s]
    parts = re.split(
        r"(?:\s*;\s*|\s*,\s*(?:and\s+|then\s+)?|\s+(?:and\s+then|then|and\s+also|also)\s+|\s+and\s+(?=(?:open|launch|start|search|google|play|scroll|close|minimize|maximize|new\s+tab|next\s+tab|previous\s+tab|press|what(?:'s|\s+is)\s+on|describe|read)\b))",
        s,
        flags=re.I,
    )
    cleaned = [p.strip(" ,.;") for p in parts if p and p.strip(" ,.;")]
    return cleaned if len(cleaned) > 1 else [s]


class DeduplicatingExecutor:
    """Wraps Executor to guarantee launch/type/open commands run at most ONCE per task.

    Prevents AI planners from opening PyCharm / CMD / running `odoo-bin` 3-5 times
    when an app simply takes a few seconds to appear on screen.
    """

    def __init__(self, inner: Executor, killswitch: KillSwitch, printer) -> None:
        self._inner = inner
        self._killswitch = killswitch
        self._printer = printer
        self._seen_keys: set[str] = set()
        self._dup_blocks = 0

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def _dedup_key(self, cmd: Command) -> str | None:
        verb = cmd.verb.lower()
        if verb == "open":
            return f"open:{cmd.raw.strip().lower()}"
        if verb == "type":
            txt = ""
            if isinstance(cmd.args, dict):
                txt = str(cmd.args.get("text", "")).strip().lower()
            else:
                txt = cmd.raw.strip().lower()
            if txt:
                return f"type:{txt}"
        if verb == "press":
            raw_low = cmd.raw.strip().lower()
            if raw_low in ("press win", "press cmd", "press super", "press meta"):
                return "press:win"
        return None

    async def execute(self, cmd: Command, frame):
        key = self._dedup_key(cmd)
        if key is not None:
            if key in self._seen_keys:
                self._dup_blocks += 1
                self._printer(f"blocked duplicate command (already ran once): {cmd.raw}")
                if self._dup_blocks >= 2:
                    self._printer("stopping task to prevent repeated execution loop")
                    self._killswitch.trigger("Duplicate command loop prevented")
                return ExecResult(
                    cmd,
                    error="Already ran this command once in this task. Do NOT repeat it — wait for the app/output or emit done.",
                )
            self._seen_keys.add(key)
        return await self._inner.execute(cmd, frame)


class UIController:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.provider: str = "ollama:moondream"
        self.decider: str = "local"
        self.mode: str = "dry-run"  # "dry-run" | "live"
        self.max_turns: int = 4
        self.confirmations: bool = False  # Full-access default (auto-allow normal actions; Esc x2 & hard deny stay on)
        self.voice_lang: str = "te-IN"  # Default voice language (Telugu; switchable anytime in UI)
        self.status: str = "idle"  # "idle" | "running" | "stopping"
        self.voice_state: str = "off"  # "off" | "listening" | "speaking" | "paused"
        self.voice_transcript: str = ""
        self.last_action: str = "Ready"
        self.current_task_text: str = ""
        self.last_error: str = ""
        self.active_run: asyncio.Task | None = None
        self.killswitch: KillSwitch | None = None
        self.pending_confirm: PendingConfirm | None = None
        self.session_keys: dict[str, str] = {}  # kept ONLY in RAM, never persisted
        self.last_frame_meta: dict[str, Any] = {}
        self.history: list[dict[str, Any]] = []  # recent events for new WS clients
        self._frame_task: asyncio.Task | None = None
        # Multi-task engine
        self.tasks_map: dict[str, TaskItem] = {}
        self.parallel_tasks: dict[str, asyncio.Task] = {}
        self.serial_queue: deque[TaskItem] = deque()
        self.serial_worker_task: asyncio.Task | None = None
        self.active_serial_id: str | None = None
        self.history: list[dict[str, Any]] = []  # recent events for new WS clients
        self._frame_task: asyncio.Task | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def _effective_cfg(self) -> Config:
        overrides: dict[str, Any] = {
            "provider": self.provider,
            "decider": self.decider,
            "runs_dir": str(RUNS_DIR),
        }
        if self.max_turns > 0:
            overrides["max_turns"] = self.max_turns
        # Use workspace-local data dir fallback if ~/.freefall is not writable
        cfg = load_config(None, overrides)
        cfg.confirmations = self.confirmations
        return cfg

    def _key_status(self, cfg: Config) -> dict[str, bool]:
        out: dict[str, bool] = {}
        for vendor, env_name in KEY_ENV_FOR.items():
            has = bool(self.session_keys.get(env_name) or os.environ.get(env_name))
            out[vendor] = has
        # Check alternate Gemini/Anthropic names
        if os.environ.get("GOOGLE_API_KEY") or self.session_keys.get("GOOGLE_API_KEY"):
            out["gemini"] = True
        if os.environ.get("CLAUDE_API_KEY") or self.session_keys.get("CLAUDE_API_KEY"):
            out["anthropic"] = True
        return out

    async def _probe_local_servers(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        async with httpx.AsyncClient(timeout=0.5) as client:
            for name, url in LOCAL_SERVERS:
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        data = resp.json()
                        models = [m.get("id", "") for m in data.get("data", []) if isinstance(m, dict)][:10]
                        result[name] = {"running": True, "url": url, "models": models}
                    else:
                        result[name] = {"running": False, "url": url, "models": []}
                except Exception:
                    result[name] = {"running": False, "url": url, "models": []}
        return result

    async def get_status_payload(self) -> dict[str, Any]:
        cfg = self._effective_cfg()
        displays = []
        try:
            for d in list_displays():
                displays.append({
                    "id": d.display_id,
                    "width": int(d.width_pt),
                    "height": int(d.height_pt),
                    "scale": d.scale,
                    "main": bool(getattr(d, "is_main", d.display_id == 1)),
                })
        except Exception:
            pass
        cursor = [0, 0]
        try:
            cx, cy = cursor_position()
            cursor = [int(cx), int(cy)]
        except Exception:
            pass

        local_servers = await self._probe_local_servers()
        keys = self._key_status(cfg)
        vendor = _key_vendor(self.provider)
        provider_ready = (vendor is None) or keys.get(vendor, False)
        active_count = sum(1 for t in self.tasks_map.values() if t.status == "running")
        queued_count = sum(1 for t in self.tasks_map.values() if t.status == "queued")
        self.status = "running" if (active_count > 0 or queued_count > 0) else "idle"
        recent_tasks = [t.to_dict() for t in sorted(self.tasks_map.values(), key=lambda x: x.created_at, reverse=True)[:15]]
        return {
            "version": __version__,
            "platform": sys.platform,
            "status": self.status,
            "active_count": active_count,
            "queued_count": queued_count,
            "tasks": recent_tasks,
            "mode": self.mode,
            "provider": self.provider,
            "decider": self.decider,
            "max_turns": self.max_turns,
            "confirmations": self.confirmations,
            "voice_lang": self.voice_lang,
            "voice_state": self.voice_state,
            "voice_transcript": self.voice_transcript,
            "last_action": self.last_action,
            "provider_ready": provider_ready,
            "missing_key_env": None if provider_ready else KEY_ENV_FOR.get(vendor or "", f"{(vendor or '').upper()}_API_KEY"),
            "current_task": self.current_task_text,
            "last_error": self.last_error,
            "displays": displays,
            "cursor": cursor,
            "keys_present": keys,
            "local_servers": local_servers,
            "brain_ws_running": _port_open("127.0.0.1", BRAIN_WS_PORT),
            "brain_ws_url": f"ws://127.0.0.1:{BRAIN_WS_PORT}/v1/session",
            "presets": PROVIDER_PRESETS,
            "pending_confirm": (
                {
                    "id": self.pending_confirm.id,
                    "command": self.pending_confirm.command,
                    "verb": self.pending_confirm.verb,
                    "reason": self.pending_confirm.reason,
                    "risk": self.pending_confirm.risk,
                    "timeout_s": self.pending_confirm.timeout_s,
                    "created_at": self.pending_confirm.created_at,
                }
                if self.pending_confirm
                else None
            ),
        }

    def emit(self, msg: dict[str, Any]) -> None:
        if msg.get("kind") in {"log", "command", "result", "confirm_request", "confirm_resolved"}:
            self.history.append(msg)
            if len(self.history) > 200:
                self.history = self.history[-200:]
        if not self.loop or not self.clients:
            return
        text = json.dumps(msg, default=str)

        async def _send_all():
            dead: list[WebSocket] = []
            for ws in list(self.clients):
                try:
                    await ws.send_text(text)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self.clients.discard(ws)

        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(_send_all()))

    def apply_settings(self, data: dict[str, Any]) -> None:
        if "provider" in data and isinstance(data["provider"], str) and data["provider"].strip():
            self.provider = data["provider"].strip()
        if "decider" in data and isinstance(data["decider"], str) and data["decider"].strip():
            self.decider = data["decider"].strip()
        if "mode" in data and data["mode"] in ("dry-run", "live"):
            self.mode = data["mode"]
        if "max_turns" in data:
            try:
                self.max_turns = max(1, min(30, int(data["max_turns"])))
            except (TypeError, ValueError):
                pass
        if "confirmations" in data:
            self.confirmations = bool(data["confirmations"])
        if "voice_lang" in data and isinstance(data["voice_lang"], str) and data["voice_lang"].strip():
            self.voice_lang = data["voice_lang"].strip()

        # Handle in-memory API key update (never written to disk or printed!)
        api_key_env = data.get("api_key_env")
        api_key_value = data.get("api_key_value")
        if isinstance(api_key_env, str) and api_key_env in set(KEY_ENV_FOR.values()):
            if data.get("clear_key"):
                self.session_keys.pop(api_key_env, None)
                os.environ.pop(api_key_env, None)
            elif isinstance(api_key_value, str) and api_key_value.strip():
                val = api_key_value.strip()
                self.session_keys[api_key_env] = val
                os.environ[api_key_env] = val

    async def broadcast_status(self) -> None:
        payload = await self.get_status_payload()
        self.emit({"kind": "status", "status": payload})

    async def request_confirm(self, cmd: Command, verdict: Verdict) -> bool:
        if not self.confirmations:
            self.emit({"kind": "log", "line": f"auto-allowed (full access): {cmd.raw}"})
            return True
        if not self.loop:
            return False
        fut: asyncio.Future[bool] = self.loop.create_future()
        cid = uuid.uuid4().hex[:10]
        self.pending_confirm = PendingConfirm(
            id=cid,
            command=cmd.raw,
            verb=cmd.verb,
            reason=verdict.reason or "Action requires confirmation",
            risk=round(float(verdict.risk or 0.0), 2),
            future=fut,
            timeout_s=30.0,
        )
        self.emit({
            "kind": "confirm_request",
            "id": cid,
            "command": cmd.raw,
            "verb": cmd.verb,
            "reason": self.pending_confirm.reason,
            "risk": self.pending_confirm.risk,
            "timeout_s": 30.0,
        })
        try:
            allowed = await asyncio.wait_for(fut, timeout=30.0)
        except asyncio.TimeoutError:
            allowed = False
        finally:
            self.pending_confirm = None
            self.emit({"kind": "confirm_resolved", "id": cid, "allowed": allowed})
        return allowed

    def resolve_confirm(self, cid: str, allowed: bool) -> bool:
        if self.pending_confirm and self.pending_confirm.id == cid and not self.pending_confirm.future.done():
            self.pending_confirm.future.set_result(bool(allowed))
            return True
        return False

    def _refresh_status(self) -> None:
        active = sum(1 for t in self.tasks_map.values() if t.status == "running")
        queued = sum(1 for t in self.tasks_map.values() if t.status == "queued")
        self.status = "running" if (active > 0 or queued > 0) else "idle"
        # Trim old finished tasks to keep payload tiny
        if len(self.tasks_map) > 30:
            finished = sorted(
                (t for t in self.tasks_map.values() if t.status in ("done", "error", "stopped")),
                key=lambda x: x.created_at,
            )
            for old in finished[: max(0, len(self.tasks_map) - 24)]:
                self.tasks_map.pop(old.id, None)

    def stop(self) -> None:
        # Cancel all queued serial tasks
        while self.serial_queue:
            qitem = self.serial_queue.popleft()
            qitem.status = "stopped"
            qitem.summary = "Stopped by user"
        # Cancel all parallel tasks
        for tid, task in list(self.parallel_tasks.items()):
            if not task.done():
                task.cancel()
            if tid in self.tasks_map and self.tasks_map[tid].status in ("queued", "running"):
                self.tasks_map[tid].status = "stopped"
                self.tasks_map[tid].summary = "Stopped by user"
        if self.pending_confirm and not self.pending_confirm.future.done():
            self.pending_confirm.future.set_result(False)
        if self.killswitch:
            self.killswitch.trigger("Stopped from Windows UI")
        if self.active_run and not self.active_run.done():
            self.active_run.cancel()
        if self.active_serial_id and self.active_serial_id in self.tasks_map:
            self.tasks_map[self.active_serial_id].status = "stopped"
            self.tasks_map[self.active_serial_id].summary = "Stopped by user"
        self.last_action = "Stopped all tasks"
        self._refresh_status()
        self.emit({"kind": "log", "line": "Stop all requested — cleared queue and halted running tasks."})

    def stop_task(self, tid: str) -> bool:
        item = self.tasks_map.get(tid)
        if not item:
            return False
        if item.status == "queued":
            try:
                self.serial_queue.remove(item)
            except ValueError:
                pass
            item.status = "stopped"
            item.summary = "Cancelled from queue"
            self._refresh_status()
            return True
        if item.status == "running":
            if tid in self.parallel_tasks and not self.parallel_tasks[tid].done():
                self.parallel_tasks[tid].cancel()
                item.status = "stopped"
                item.summary = "Cancelled"
                self._refresh_status()
                return True
            if tid == self.active_serial_id:
                if self.killswitch:
                    self.killswitch.trigger("Cancelled by user")
                if self.active_run and not self.active_run.done():
                    self.active_run.cancel()
                item.status = "stopped"
                item.summary = "Cancelled"
                self._refresh_status()
                return True
        return False

    async def start_task(self, text: str, mode_override: str | None = None) -> tuple[bool, str]:
        raw_text = (text or "").strip()
        if not raw_text:
            return False, "Please enter a task or command."

        if mode_override in ("dry-run", "live"):
            self.mode = mode_override

        cfg = self._effective_cfg()
        vendor = _key_vendor(cfg.provider)
        if vendor is not None and not _vendor_has_key(cfg, cfg.provider):
            env_name = KEY_ENV_FOR.get(vendor, f"{vendor.upper()}_API_KEY")
            return False, f"Missing API key: set {env_name} in Settings, or switch to Demo / Ollama."

        subtasks = _split_compound_tasks(raw_text)
        # Drop accidental duplicate submissions of the exact same task within 5s
        now_ts = time.time()
        deduped: list[str] = []
        for sub in subtasks:
            low_sub = sub.strip().lower()
            recent_dup = any(
                t.text.strip().lower() == low_sub and (now_ts - t.created_at) < 5.0
                for t in self.tasks_map.values()
            )
            if not recent_dup:
                deduped.append(sub)
        if not deduped:
            return True, "already running"
        subtasks = deduped
        self.last_error = ""
        created_ids: list[str] = []
        parallel_kinds = {"open", "open_urls", "say_only", "close_app"}

        for sub in subtasks:
            action = await asyncio.to_thread(_match_windows_action, sub)
            lane = "parallel" if (action and action.get("kind") in parallel_kinds) else "serial"
            tid = uuid.uuid4().hex[:8]
            item = TaskItem(id=tid, text=sub, mode=self.mode, lane=lane, status="queued")
            self.tasks_map[tid] = item
            created_ids.append(tid)

            if lane == "parallel":
                item.status = "running"
                t = asyncio.create_task(self._run_parallel_item(item, action))
                self.parallel_tasks[tid] = t
            else:
                self.serial_queue.append(item)

        if self.serial_queue and (self.serial_worker_task is None or self.serial_worker_task.done()):
            self.serial_worker_task = asyncio.create_task(self._serial_worker())

        self._refresh_status()
        await self.broadcast_status()
        if len(created_ids) > 1:
            return True, f"Started/queued {len(created_ids)} tasks"
        return True, "started" if self.tasks_map[created_ids[0]].status == "running" else "queued"

    async def _run_parallel_item(self, item: TaskItem, action: dict[str, Any]) -> None:
        """Fast lane: launch apps, URLs, or web searches concurrently without blocking other tasks."""
        live = item.mode == "live"
        try:
            kind = action["kind"]
            use_te = _is_telugu_mode(item.text)
            if kind == "say_only":
                summary = "వాయిస్ వినడం ఆపాను." if use_te else action["text"]
                self.emit({"kind": "command", "id": item.id, "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": 0})
            elif kind == "close_app":
                label = action["label"]
                procs = action["procs"]
                raw_cmd = action["raw"]
                self.last_action = f"Closing {label}"
                self.emit({"kind": "command", "id": item.id, "verb": "close", "args": {"name": label, "procs": procs}, "raw": raw_cmd, "t": 0})
                if live:
                    closed = await asyncio.to_thread(_close_windows_app, procs)
                    if closed:
                        summary = f"{label} క్లోజ్ చేశాను." if use_te else f"Closed {label}."
                    else:
                        summary = f"{label} ప్రస్తుతం ఓపెన్ అయి లేదు." if use_te else f"{label} is not currently running."
                else:
                    summary = f"డ్రై రన్: {label} క్లోజ్ అవుతుంది." if use_te else f"Dry run: would close {label}."
                self.emit({"kind": "command", "id": item.id, "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": 0})
            elif kind == "open":
                resolved = action["resolved"]
                raw_cmd = action["raw"]
                self.last_action = f"Opening {resolved['label']}"
                self.emit({"kind": "command", "id": item.id, "verb": "open", "args": {"name": resolved["label"], "target": resolved["target"]}, "raw": raw_cmd, "t": 0})
                if live:
                    await asyncio.to_thread(_launch_windows_target, resolved)
                    summary = f"{resolved['label']} ఓపెన్ చేశాను." if use_te else f"Opened {resolved['label']}."
                else:
                    summary = f"డ్రై రన్: {resolved['label']} ఓపెన్ అవుతుంది." if use_te else f"Dry run: would open {resolved['label']}."
                self.emit({"kind": "command", "id": item.id, "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": 0})
            elif kind == "open_urls":
                urls = action["urls"]
                label = action.get("label") or f"{len(urls)} link(s)"
                self.last_action = f"Opening {label[:32]}"
                for u in urls:
                    self.emit({"kind": "command", "id": item.id, "verb": "open", "args": {"name": u, "target": u}, "raw": f'open "{u}"', "t": 0})
                    if live:
                        await asyncio.to_thread(webbrowser.open, u)
                if live:
                    summary = f"{label} ఓపెన్ చేశాను." if use_te else f"Opened {label}."
                else:
                    summary = f"డ్రై రన్: {label} ఓపెన్ అవుతుంది." if use_te else f"Dry run: would open {label}."
                self.emit({"kind": "command", "id": item.id, "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": 0})
            else:
                summary = "Done"
            item.status = "done"
            item.summary = summary
            self.emit({"kind": "result", "task_id": item.id, "status": "done", "turns": 1, "commands": 1, "summary": summary, "error": ""})
        except asyncio.CancelledError:
            item.status = "stopped"
            item.summary = "Stopped by user"
            self.emit({"kind": "result", "task_id": item.id, "status": "stopped", "turns": 0, "commands": 0, "summary": "Stopped by user", "error": ""})
        except Exception as exc:
            item.status = "error"
            item.error = str(exc)
            self.emit({"kind": "result", "task_id": item.id, "status": "error", "turns": 0, "commands": 0, "summary": "", "error": str(exc)})
        finally:
            self.parallel_tasks.pop(item.id, None)
            self._refresh_status()
            await self.broadcast_status()

    async def _serial_worker(self) -> None:
        """FIFO worker for mouse/keyboard/AI screen tasks so two tasks never fight over the cursor."""
        while self.serial_queue:
            item = self.serial_queue.popleft()
            if item.status == "stopped":
                continue
            cfg = self._effective_cfg()
            item.status = "running"
            self.active_serial_id = item.id
            self.current_task_text = item.text
            self._refresh_status()
            await self.broadcast_status()
            self.active_run = asyncio.create_task(self._execute_task(item.text, cfg, task_item=item))
            try:
                await self.active_run
            except asyncio.CancelledError:
                item.status = "stopped"
                item.summary = "Stopped by user"
            except Exception as exc:
                item.status = "error"
                item.error = str(exc)
            finally:
                self.active_run = None
                self.active_serial_id = None
                self._refresh_status()
                await self.broadcast_status()

    async def _stream_frames_while_running(self, ring: FrameRing) -> None:
        last_seq = -1
        while self.status in ("running", "stopping"):
            try:
                frame = ring.latest()
                if frame is not None and frame.seq != last_seq:
                    last_seq = frame.seq
                    b64 = base64.b64encode(frame.jpeg).decode("ascii")
                    self.emit({
                        "kind": "frame",
                        "seq": frame.seq,
                        "width": frame.width,
                        "height": frame.height,
                        "display_width": int(frame.display.width_pt) if frame.display else frame.width,
                        "display_height": int(frame.display.height_pt) if frame.display else frame.height,
                        "data_url": f"data:image/jpeg;base64,{b64}",
                    })
            except Exception:
                pass
            await asyncio.sleep(0.35)

    async def _execute_task(self, task_text: str, cfg: Config, task_item: TaskItem | None = None) -> None:
        live = (task_item.mode if task_item else self.mode) == "live"
        clock = SessionClock()
        tele: LiveTelemetry | None = None
        capturer: Capturer | None = None
        monitor = None
        tasks: TaskStore | None = None
        executor: Executor | None = None

        def ui_printer(line: str) -> None:
            self.emit({"kind": "log", "t": round(clock.now(), 3), "line": line})
            # Extract live command lines to draw animated overlays on the screen preview
            stripped = line.strip()
            if stripped.startswith("cmd "):
                parts = stripped.split(None, 2)
                if len(parts) == 3:
                    raw = parts[2]
                    try:
                        parsed = parse_line(raw)
                        if isinstance(parsed, Command):
                            self.last_action = raw[:48]
                            self.emit({
                                "kind": "command",
                                "id": parts[1],
                                "verb": parsed.verb,
                                "args": parsed.args,
                                "raw": raw,
                                "t": round(clock.now(), 3),
                            })
                    except Exception:
                        pass

        try:
            tele = LiveTelemetry(RUNS_DIR, clock, self.emit)
            mode_label = "LIVE" if live else "dry-run (nothing is injected)"
            ui_printer(f"freefall {__version__} | mode={mode_label} | provider={cfg.provider}")

            provider = get_provider(cfg.provider, cfg)
            decider_spec = cfg.decider
            if not _vendor_has_key(cfg, decider_spec):
                ui_printer(f"decider {decider_spec}: no key, using offline 'local' decider")
                decider_spec = "local"
            decider = get_decider(decider_spec, cfg)

            display = pick_display(cfg.display)
            backend = make_backend("mss", cfg.exclude_bundle_ids)
            self.killswitch = KillSwitch()
            exec_backend = make_input_backend(live)
            raw_executor = Executor(exec_backend, clock, self.killswitch, live=live)
            executor = DeduplicatingExecutor(raw_executor, self.killswitch, ui_printer)

            loop = asyncio.get_running_loop()

            def capture_lost() -> None:
                if self.killswitch:
                    self.killswitch.trigger("screen capture failed")
                loop.call_soon_threadsafe(executor.release_all)

            ring = FrameRing(cfg.ring_size)
            capturer = Capturer(
                backend,
                display,
                clock,
                ring,
                fps=cfg.fps,
                max_edge=cfg.max_edge,
                jpeg_quality=cfg.jpeg_quality,
                gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
                on_capture_lost=capture_lost,
            )
            capturer.start()

            self._frame_task = asyncio.create_task(self._stream_frames_while_running(ring))

            gate = SafetyGate(
                decider,
                threshold=cfg.risk_threshold,
                timeout_s=cfg.risk_timeout_s,
                mode=cfg.risk_check,
                # Always pass request_confirm in live mode: when confirmations=False (Full Access),
                # it auto-allows CLOSE_COMBOS (alt+f4, ctrl+w, ctrl+q) instead of denying them!
                # Hard deny rules (dangerous shell commands) remain enforced by SafetyGate.
                confirm=self.request_confirm if live else None,
                live=live,
                confirmations=self.confirmations,
                fast_path=cfg.risk_fast_path,
            )

            data_dir = Path(cfg.data_dir)
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
                tasks = TaskStore(data_dir / "tasks.sqlite", session=tele.session_id)
            except Exception:
                fallback_dir = REPO_ROOT / ".freefall"
                fallback_dir.mkdir(parents=True, exist_ok=True)
                tasks = TaskStore(fallback_dir / "tasks.sqlite", session=tele.session_id)

            brain = Brain(
                provider=provider,
                decider=decider,
                ring=ring,
                executor=executor,
                gate=gate,
                clock=clock,
                telemetry=tele,
                tasks=tasks,
                killswitch=self.killswitch,
                printer=ui_printer,
                cursor=cursor_position,
                ax_chain=None,
                front_app=None,
                config=BrainConfig(
                    max_turns=min(self.max_turns, 5),
                    max_seconds=cfg.max_seconds,
                    max_tokens=cfg.max_tokens,
                    frames_per_turn=cfg.frames_per_turn,
                    app_response_timeout_s=max(float(cfg.app_response_timeout_s), 3.5),
                    coordinate_space=cfg.coordinate_space,
                    language=self.voice_lang.split("-")[0] if self.voice_lang else cfg.stt_language,
                    dry_run=not live,
                    show_events=True,
                ),
            )

            # Attach Esc x2 killswitch listener
            try:
                from freefall.act.interrupt import UserInputMonitor

                executor.user_event_count = lambda: brain.takeovers

                def on_user_input(kind: str, keycode: int | None = None, at: float | None = None) -> None:
                    if live:
                        loop.call_soon_threadsafe(
                            brain.interrupt, f"user {kind}", keycode, time.monotonic() if at is None else at
                        )

                monitor = UserInputMonitor(
                    self.killswitch,
                    on_user_input=on_user_input if live else None,
                    on_kill=lambda: loop.call_soon_threadsafe(ui_printer, "KILL SWITCH: Esc x2, stopping"),
                ).start()
                brain.user_idle = monitor.idle_for
                if monitor.error:
                    ui_printer(f"note: input monitor warning ({monitor.error})")
            except Exception as exc:
                ui_printer(f"note: input monitor unavailable ({exc})")

            req = tasks.add(task_text, activate=True)
            brain.note_task_id = req.id
            tele.event(
                "session",
                version=__version__,
                live=live,
                provider=provider.name,
                decider=decider_spec,
            )
            self.last_action = f"Running: {task_text[:40]}"
            self.emit({"kind": "overlay_update", "status": self.status, "voice_state": self.voice_state, "last_action": self.last_action})
            ui_printer(f"task: {task_text}")

            # Fast, reliable Windows action router before hitting the vision planner
            action = _match_windows_action(task_text)
            if action is not None:
                if action["kind"] == "say_only":
                    summary = action["text"]
                    self.emit({"kind": "command", "id": "1.1", "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": round(clock.now(), 3)})
                    tele.event("run_done", status="done", summary=summary, turns=1, commands=1, error=None)
                    tasks.done(req.id)
                    self.emit({"kind": "result", "status": "done", "turns": 1, "commands": 1, "summary": summary, "error": "", "log_file": tele.path.name if tele.path else None})
                    return

                if action["kind"] == "open_urls":
                    urls = action["urls"]
                    label = action.get("label") or f"{len(urls)} link(s)"
                    for idx, u in enumerate(urls, 1):
                        raw_cmd = f'open "{u}"'
                        self.emit({
                            "kind": "command",
                            "id": f"1.{idx}",
                            "verb": "open",
                            "args": {"name": u, "target": u},
                            "raw": raw_cmd,
                            "t": round(clock.now(), 3),
                        })
                        tele.event("timing", turn=1, index=idx, command=raw_cmd, extra={"verdict": "allow", "risk": 0.0, "risk_ms": 0.1, "risk_backend": "local"})
                        if live:
                            webbrowser.open(u)
                    summary = f"Opened {label}." if live else f"Dry run: would open {label}. Switch to Live to open in browser."
                    self.emit({"kind": "command", "id": f"1.{len(urls)+1}", "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": round(clock.now(), 3)})
                    tele.event("run_done", status="done", summary=summary, turns=1, commands=len(urls), error=None)
                    tasks.done(req.id)
                    self.emit({"kind": "result", "status": "done", "turns": 1, "commands": len(urls), "summary": summary, "error": "", "log_file": tele.path.name if tele.path else None})
                    return

                if action["kind"] == "open_and_type":
                    resolved = action["resolved"]
                    to_type = action["text"]
                    raw_open = f'open "{resolved["label"]}"'
                    escaped = to_type.replace('"', '\\"')
                    raw_type = f'type "{escaped}"'
                    self.emit({"kind": "command", "id": "1.1", "verb": "open", "args": {"name": resolved["label"], "target": resolved["target"]}, "raw": raw_open, "t": round(clock.now(), 3)})
                    self.emit({"kind": "command", "id": "1.2", "verb": "type", "args": {"text": to_type}, "raw": raw_type, "t": round(clock.now(), 3)})
                    if live:
                        _launch_windows_target(resolved)
                        await asyncio.sleep(1.4)
                        parsed_type = parse_line(raw_type)
                        if isinstance(parsed_type, Command):
                            verdict = await gate.check(parsed_type, ring.latest(), task_text)
                            allowed = verdict.action == "allow" or (verdict.action == "confirm" and not self.confirmations)
                            if verdict.action == "confirm" and self.confirmations:
                                allowed = await self.request_confirm(parsed_type, verdict)
                            if allowed:
                                await executor.execute(parsed_type, ring.latest())
                                summary = f"Opened {resolved['label']} and typed your text."
                            else:
                                summary = f"Opened {resolved['label']}, typing cancelled."
                        else:
                            summary = f"Opened {resolved['label']}."
                    else:
                        summary = f"Dry run: would open {resolved['label']} and type '{to_type}'."
                    self.emit({"kind": "command", "id": "1.3", "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": round(clock.now(), 3)})
                    tele.event("run_done", status="done", summary=summary, turns=1, commands=2, error=None)
                    tasks.done(req.id)
                    self.emit({"kind": "result", "status": "done", "turns": 1, "commands": 2, "summary": summary, "error": "", "log_file": tele.path.name if tele.path else None})
                    return

                if action["kind"] == "open":
                    resolved = action["resolved"]
                    raw_cmd = action["raw"]
                    self.emit({
                        "kind": "command",
                        "id": "1.1",
                        "verb": "open",
                        "args": {"name": resolved["label"], "target": resolved["target"]},
                        "raw": raw_cmd,
                        "t": round(clock.now(), 3),
                    })
                    self.last_action = f"Opening {resolved['label']}"
                    tele.event("timing", turn=1, index=1, command=raw_cmd, extra={"verdict": "allow", "risk": 0.0, "risk_ms": 0.1, "risk_backend": "local"})
                    if live:
                        _launch_windows_target(resolved)
                        summary = f"Opened {resolved['label']}."
                    else:
                        summary = f"Dry run: would open {resolved['label']} ({resolved['target']}). Switch to Live to launch it."
                    ui_printer(f"say: \"{summary}\"")
                    self.emit({"kind": "command", "id": "1.2", "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": round(clock.now(), 3)})
                    tele.event("run_done", status="done", summary=summary, turns=1, commands=1, error=None)
                    tasks.done(req.id)
                    self.emit({"kind": "result", "status": "done", "turns": 1, "commands": 1, "summary": summary, "error": "", "log_file": tele.path.name if tele.path else None})
                    return

                if action["kind"] == "command":
                    raw_cmd = action["raw"]
                    parsed = parse_line(raw_cmd)
                    if isinstance(parsed, Command):
                        verdict = await gate.check(parsed, ring.latest(), task_text)
                        self.emit({
                            "kind": "command",
                            "id": "1.1",
                            "verb": parsed.verb,
                            "args": parsed.args,
                            "raw": raw_cmd,
                            "t": round(clock.now(), 3),
                        })
                        tele.event(
                            "timing",
                            turn=1,
                            index=1,
                            command=raw_cmd,
                            extra={"verdict": verdict.action, "risk": round(float(verdict.risk or 0.0), 2), "risk_ms": round(float(verdict.decision_ms or 0.0), 1), "risk_backend": verdict.backend},
                        )
                        allowed = verdict.action == "allow" or (verdict.action == "confirm" and not self.confirmations)
                        if verdict.action == "confirm" and live and self.confirmations:
                            allowed = await self.request_confirm(parsed, verdict)
                        if allowed:
                            await executor.execute(parsed, ring.latest())
                            summary = f"{action['label']} పూర్తి చేశాను." if _is_telugu_mode(task_text) else f"{action['label']} executed."
                        elif not live and verdict.action == "confirm":
                            summary = f"డ్రై రన్: {raw_cmd} కి అనుమతి అడుగుతాను." if _is_telugu_mode(task_text) else f"Dry run: would ask confirmation before running {raw_cmd}."
                        else:
                            summary = f"సేఫ్టీ గేట్ ఆపింది: {verdict.reason or verdict.action}" if _is_telugu_mode(task_text) else f"Blocked by safety gate: {verdict.reason or verdict.action}"
                        self.emit({"kind": "command", "id": "1.2", "verb": "say", "args": {"text": summary}, "raw": f'say "{summary}"', "t": round(clock.now(), 3)})
                        tele.event("run_done", status="done", summary=summary, turns=1, commands=1, error=None)
                        tasks.done(req.id)
                        self.emit({"kind": "result", "status": "done", "turns": 1, "commands": 1, "summary": summary, "error": "", "log_file": tele.path.name if tele.path else None})
                        return

                if action["kind"] == "describe_screen":
                    snap = grab_screen_jpeg(max_edge=1280, quality=72)
                    b64 = base64.b64encode(snap["jpeg"]).decode("ascii")
                    if cfg.provider.startswith("ollama:"):
                        model_name = cfg.provider.split(":", 1)[1]
                        prompt_text = action["question"] or "Describe this computer screen concisely."
                        async with httpx.AsyncClient(timeout=60.0) as client:
                            resp = await client.post(
                                "http://127.0.0.1:11434/v1/chat/completions",
                                json={
                                    "model": model_name,
                                    "messages": [{
                                        "role": "user",
                                        "content": [
                                            {"type": "text", "text": prompt_text},
                                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                                        ],
                                    }],
                                    "stream": False,
                                },
                            )
                            resp.raise_for_status()
                            answer = resp.json()["choices"][0]["message"]["content"].strip()
                        if _is_telugu_mode(task_text):
                            answer = await _translate_en_to_te(answer)
                        self.emit({"kind": "command", "id": "1.1", "verb": "say", "args": {"text": answer}, "raw": f'say "{answer}"', "t": round(clock.now(), 3)})
                        tele.event("run_done", status="done", summary=answer, turns=1, commands=1, error=None)
                        tasks.done(req.id)
                        self.emit({"kind": "result", "status": "done", "turns": 1, "commands": 1, "summary": answer, "error": "", "log_file": tele.path.name if tele.path else None})
                        return

            # Avoid 8 wasted empty turns on tiny moondream when a request needs a full AI planner
            if cfg.provider.startswith("ollama:moondream"):
                if _is_telugu_mode(task_text):
                    msg = (
                        "మల్టిపుల్ క్లిక్స్ లేదా క్లిష్టమైన AI పనులకు దయచేసి Models & Keys ట్యాబ్‌లో Gemini API కీని జోడించండి. "
                        "ప్రస్తుతం నేను యాప్స్ ఓపెన్ చేయడం, గూగుల్/యూట్యూబ్ సెర్చ్, స్క్రోల్, షార్ట్‌కట్స్, టైప్ చేయడం మరియు స్క్రీన్‌పై ఏముందో చెప్పగలను."
                    )
                else:
                    msg = (
                        "For multi-step clicking or custom AI tasks, please add a Gemini API key in Models & Keys. "
                        "Right now I can open apps, search Google or YouTube, scroll, press shortcuts, type text, and describe your screen."
                    )
                if task_item:
                    task_item.status = "error"
                    task_item.error = msg
                self.emit({"kind": "command", "id": "1.1", "verb": "say", "args": {"text": msg}, "raw": f'say "{msg}"', "t": round(clock.now(), 3)})
                tele.event("run_done", status="error", summary="", turns=0, commands=0, error=msg)
                self.emit({"kind": "result", "status": "error", "turns": 0, "commands": 0, "summary": "", "error": msg, "log_file": tele.path.name if tele.path else None})
                ui_printer(f"note: {msg}")
                return

            result = await brain.run(task_text)
            if result.status == "done" and (rec := tasks.get(req.id)) and rec.status != "done":
                tasks.done(req.id)

            summary = result.summary or ""
            error_msg = result.error or ""
            if result.commands == 0 and cfg.provider.startswith("ollama:moondream"):
                error_msg = (
                    "moondream is a tiny vision model and cannot write multi-step Freefall commands. "
                    "Try direct commands like 'open WhatsApp', 'open Notepad', 'scroll down', 'new tab', "
                    "'what is on my screen?', or add a Gemini / OpenRouter / OpenAI API key in Models & Keys."
                )

            if task_item:
                task_item.status = "done" if result.status == "done" else ("stopped" if result.status == "stopped" else "error")
                task_item.summary = summary
                task_item.error = error_msg
            self.emit({
                "kind": "result",
                "task_id": task_item.id if task_item else None,
                "status": result.status,
                "turns": result.turns,
                "commands": result.commands,
                "summary": summary,
                "error": error_msg,
                "log_file": tele.path.name if tele.path else None,
            })
            ui_printer(
                f"result: {result.status} after {result.turns} turn(s), {result.commands} command(s)"
                + (f": {summary}" if summary else "")
                + (f" — {error_msg}" if error_msg else "")
            )
        except asyncio.CancelledError:
            if task_item:
                task_item.status = "stopped"
                task_item.summary = "Stopped by user"
            self.emit({"kind": "result", "task_id": task_item.id if task_item else None, "status": "stopped", "turns": 0, "commands": 0, "summary": "Stopped by user", "error": ""})
        except Exception as exc:
            self.last_error = str(exc)
            if task_item:
                task_item.status = "error"
                task_item.error = str(exc)
            ui_printer(f"error: {type(exc).__name__}: {exc}")
            self.emit({"kind": "result", "task_id": task_item.id if task_item else None, "status": "error", "turns": 0, "commands": 0, "summary": "", "error": str(exc)})
        finally:
            if self._frame_task:
                self._frame_task.cancel()
                self._frame_task = None
            if executor:
                try:
                    executor.release_all()
                except Exception:
                    pass
            if capturer:
                try:
                    capturer.stop()
                except Exception:
                    pass
            if monitor:
                try:
                    monitor.stop()
                except Exception:
                    pass
            try:
                await aclose_all()
            except Exception:
                pass
            if tele:
                tele.close()
            if tasks:
                tasks.close()
            self.pending_confirm = None
            self.killswitch = None
            if task_item and task_item.status == "running":
                task_item.status = "done"
            self._refresh_status()
            await self.broadcast_status()


controller = UIController()


async def homepage(request: Request) -> Response:
    return FileResponse(INDEX_HTML)


async def api_status(request: Request) -> JSONResponse:
    return JSONResponse(await controller.get_status_payload())


async def api_settings(request: Request) -> JSONResponse:
    data = await request.json()
    controller.apply_settings(data)
    await controller.broadcast_status()
    return JSONResponse({"ok": True, "status": await controller.get_status_payload()})


async def api_run(request: Request) -> JSONResponse:
    data = await request.json()
    ok, msg = await controller.start_task(data.get("text", ""), data.get("mode"))
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


async def api_stop(request: Request) -> JSONResponse:
    controller.stop()
    await controller.broadcast_status()
    return JSONResponse({"ok": True})


async def api_stop_task(request: Request) -> JSONResponse:
    data = await request.json()
    ok = controller.stop_task(str(data.get("id", "")))
    await controller.broadcast_status()
    return JSONResponse({"ok": ok})


async def api_confirm(request: Request) -> JSONResponse:
    data = await request.json()
    ok = controller.resolve_confirm(str(data.get("id", "")), bool(data.get("allow", False)))
    return JSONResponse({"ok": ok})


async def api_voice_state(request: Request) -> JSONResponse:
    data = await request.json()
    st = str(data.get("state", "off"))
    if st in ("off", "listening", "speaking", "paused"):
        controller.voice_state = st
    if "transcript" in data and isinstance(data["transcript"], str):
        controller.voice_transcript = data["transcript"].strip()[:120]
    if "last_action" in data and isinstance(data["last_action"], str) and data["last_action"].strip():
        controller.last_action = data["last_action"].strip()[:80]
    return JSONResponse({"ok": True})


async def api_overlay_state(request: Request) -> JSONResponse:
    active_count = sum(1 for t in controller.tasks_map.values() if t.status == "running")
    queued_count = sum(1 for t in controller.tasks_map.values() if t.status == "queued")
    return JSONResponse({
        "status": "running" if (active_count or queued_count) else "idle",
        "active_count": active_count,
        "queued_count": queued_count,
        "mode": controller.mode,
        "provider": controller.provider,
        "confirmations": controller.confirmations,
        "voice_state": controller.voice_state,
        "voice_transcript": controller.voice_transcript,
        "last_action": controller.last_action,
    })


async def api_voice_toggle(request: Request) -> JSONResponse:
    controller.emit({"kind": "control", "action": "toggle_mic"})
    return JSONResponse({"ok": True})


async def api_tts(request: Request) -> Response:
    """Reliable MP3 TTS fallback (supports Telugu, Hindi, English) when browser lacks a native voice."""
    import urllib.parse

    text = (request.query_params.get("text") or "").strip()
    lang = (request.query_params.get("lang") or "te").split("-")[0].lower()
    if lang not in ("te", "hi", "en"):
        lang = "te"
    if not text:
        return JSONResponse({"error": "missing text"}, status_code=400)
    # Chunk long strings safely to <= 180 chars so TTS endpoint never drops text
    chunks: list[str] = []
    rem = text
    while rem:
        if len(rem) <= 180:
            chunks.append(rem)
            break
        cut = rem.rfind(" ", 0, 180)
        if cut <= 0:
            cut = 180
        chunks.append(rem[:cut].strip())
        rem = rem[cut:].strip()
    audio = bytearray()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            for ch in chunks[:5]:
                q = urllib.parse.quote(ch)
                url = f"https://translate.googleapis.com/translate_tts?ie=UTF-8&tl={lang}&client=tw-ob&q={q}"
                r = await client.get(url)
                if r.status_code == 200:
                    audio.extend(r.content)
        if not audio:
            return JSONResponse({"error": "tts unavailable"}, status_code=502)
        return Response(content=bytes(audio), media_type="audio/mpeg", headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


async def api_launch_overlay(request: Request) -> JSONResponse:
    overlay_script = UI_DIR / "overlay.py"
    if not overlay_script.is_file():
        return JSONResponse({"ok": False, "error": "overlay.py not found"}, status_code=404)
    try:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        exe = str(pyw if pyw.is_file() else sys.executable)
        flags = 0
        if sys.platform == "win32":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        subprocess.Popen([exe, str(overlay_script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
        return JSONResponse({"ok": True})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_frame(request: Request) -> Response:
    try:
        snap = grab_screen_jpeg(max_edge=1280, quality=72)
        return Response(
            content=snap["jpeg"],
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Width": str(snap["width"]),
                "X-Frame-Height": str(snap["height"]),
                "X-Display-Width": str(snap["display_width"]),
                "X-Display-Height": str(snap["display_height"]),
                "X-Cursor-X": str(snap["cursor_x"]),
                "X-Cursor-Y": str(snap["cursor_y"]),
            },
        )
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


async def api_runs(request: Request) -> JSONResponse:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(RUNS_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]
    items = []
    for f in files:
        summary = {"file": f.name, "size": f.stat().st_size, "mtime": int(f.stat().st_mtime), "status": "unknown", "provider": "", "commands": 0, "summary": ""}
        try:
            for ev in iter_run(f):
                if ev.get("type") == "session":
                    summary["provider"] = ev.get("provider", "")
                    summary["live"] = bool(ev.get("live", False))
                elif ev.get("type") == "run_done":
                    summary["status"] = ev.get("status", "unknown")
                    summary["commands"] = ev.get("commands", 0)
                    summary["summary"] = ev.get("summary", "") or ""
        except Exception:
            pass
        items.append(summary)
    return JSONResponse({"runs": items})


async def api_run_detail(request: Request) -> JSONResponse:
    name = request.path_params["name"]
    if "/" in name or "\\" in name or ".." in name or not name.endswith(".jsonl"):
        return JSONResponse({"error": "invalid filename"}, status_code=400)
    path = RUNS_DIR / name
    if not path.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    events = []
    try:
        for ev in iter_run(path):
            events.append(ev)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"file": name, "events": events})


async def ws_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    controller.clients.add(websocket)
    try:
        await websocket.send_text(json.dumps({"kind": "status", "status": await controller.get_status_payload()}))
        if controller.history:
            await websocket.send_text(json.dumps({"kind": "history", "events": controller.history[-80:]}))
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
                if msg.get("kind") == "ping":
                    await websocket.send_text(json.dumps({"kind": "pong"}))
            except Exception:
                pass
    except WebSocketDisconnect:
        pass
    finally:
        controller.clients.discard(websocket)


@asynccontextmanager
async def lifespan(_app: Starlette):
    controller.set_loop(asyncio.get_running_loop())
    # Warm up installed Windows apps list in background so first 'open <app>' is instant
    asyncio.get_running_loop().run_in_executor(None, _load_start_apps, True)
    yield


routes = [
    Route("/", homepage),
    Route("/api/status", api_status, methods=["GET"]),
    Route("/api/settings", api_settings, methods=["POST"]),
    Route("/api/run", api_run, methods=["POST"]),
    Route("/api/stop", api_stop, methods=["POST"]),
    Route("/api/stop_task", api_stop_task, methods=["POST"]),
    Route("/api/confirm", api_confirm, methods=["POST"]),
    Route("/api/voice_state", api_voice_state, methods=["POST"]),
    Route("/api/overlay_state", api_overlay_state, methods=["GET"]),
    Route("/api/voice_toggle", api_voice_toggle, methods=["POST"]),
    Route("/api/tts", api_tts, methods=["GET"]),
    Route("/api/launch_overlay", api_launch_overlay, methods=["POST"]),
    Route("/api/frame", api_frame, methods=["GET"]),
    Route("/api/runs", api_runs, methods=["GET"]),
    Route("/api/runs/{name}", api_run_detail, methods=["GET"]),
    WebSocketRoute("/ws", ws_endpoint),
]

app = Starlette(debug=False, routes=routes, lifespan=lifespan)


def main() -> None:
    port = DEFAULT_PORT
    print(f"Freefall for Windows UI listening on http://127.0.0.1:{port}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
