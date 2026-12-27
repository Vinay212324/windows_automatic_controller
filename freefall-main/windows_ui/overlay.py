"""Freefall for Windows — Always-On-Top Floating Voice Status Popup.

Floats over every browser tab and Windows app so you can immediately tell:
  - Whether the mic is actively LISTENING (green + moving audio bars)
  - The EXACT words Freefall just heard from your voice
  - What Freefall is currently doing (Working / Speaking / Paused / Idle)
  - Active language (TE / EN / HI) and mode (LIVE / DRY)
  - One-click MIC toggle, Open App, Stop, and Hide buttons
"""

from __future__ import annotations

import json
import math
import threading
import time
import tkinter as tk
import urllib.request
import webbrowser

BASE_URL = "http://127.0.0.1:8787"


def _http_get(path: str, timeout: float = 0.8) -> dict | None:
    try:
        with urllib.request.urlopen(BASE_URL + path, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _http_post(path: str) -> None:
    def _run():
        try:
            req = urllib.request.Request(
                BASE_URL + path,
                data=b"{}",
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=1.0):
                pass
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


def _clean_text(s: str, limit: int = 44) -> str:
    txt = " ".join((s or "").replace("\n", " ").replace('"', "").split())
    if txt.lower().startswith("say "):
        txt = txt[4:].strip()
    if len(txt) > limit:
        return txt[: limit - 1] + "…"
    return txt


class FreefallOverlay:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("Freefall Voice Status")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.96)
        except Exception:
            pass
        self.root.lift()

        self.bg = "#0c1220"
        self.panel = "#131c30"
        self.fg = "#f8fafc"
        self.muted = "#94a3b8"
        self.border = "#334155"

        self.root.configure(bg=self.border)

        self.w = 408
        self.h = 122
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(12, sw - self.w - 20)
        y = max(12, sh - self.h - 66)
        self.root.geometry(f"{self.w}x{self.h}+{x}+{y}")

        self.card = tk.Frame(self.root, bg=self.bg, highlightthickness=0)
        self.card.pack(fill="both", expand=True, padx=2, pady=2)

        # Drag anywhere on the popup
        self._dx = 0
        self._dy = 0

        # Header band
        self.header = tk.Frame(self.card, bg=self.panel, height=38)
        self.header.place(x=0, y=0, width=self.w - 4, height=38)

        # Status dot + wave bars canvas
        self.wave = tk.Canvas(self.header, width=42, height=28, bg=self.panel, highlightthickness=0)
        self.wave.place(x=8, y=5)
        self.bars = []
        for i in range(6):
            rect = self.wave.create_rectangle(3 + i * 6, 12, 7 + i * 6, 16, fill="#64748b", outline="")
            self.bars.append(rect)

        # Big clear status title
        self.status_lbl = tk.Label(
            self.header,
            text="MIC OFF",
            font=("Segoe UI Bold", 10),
            fg=self.fg,
            bg=self.panel,
            anchor="w",
        )
        self.status_lbl.place(x=54, y=8, width=190, height=22)

        # Mode pill + Language pill
        self.mode_lbl = tk.Label(
            self.header,
            text="DRY",
            font=("Segoe UI Bold", 8),
            fg="#cbd5e1",
            bg="#1e293b",
            padx=6,
            pady=2,
        )
        self.mode_lbl.place(x=248, y=9)

        self.lang_lbl = tk.Label(
            self.header,
            text="TE",
            font=("Segoe UI Bold", 8),
            fg="#bae6fd",
            bg="#0c4a6e",
            padx=6,
            pady=2,
        )
        self.lang_lbl.place(x=294, y=9)

        # Open main window & Close buttons in header
        self.open_btn = tk.Button(
            self.header,
            text="↗",
            font=("Segoe UI Bold", 10),
            fg="#cbd5e1",
            bg=self.panel,
            activebackground="#1e293b",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=lambda: webbrowser.open(BASE_URL),
        )
        self.open_btn.place(x=344, y=6, width=26, height=26)

        self.close_btn = tk.Button(
            self.header,
            text="×",
            font=("Segoe UI Bold", 12),
            fg="#94a3b8",
            bg=self.panel,
            activebackground="#1e293b",
            activeforeground="#f8fafc",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=self.close,
        )
        self.close_btn.place(x=372, y=6, width=26, height=26)

        # Line 1: Heard voice transcript
        self.heard_tag = tk.Label(
            self.card,
            text="HEARD:",
            font=("Segoe UI Bold", 8),
            fg="#38bdf8",
            bg=self.bg,
            anchor="w",
        )
        self.heard_tag.place(x=12, y=46, width=54, height=20)

        self.heard_lbl = tk.Label(
            self.card,
            text="Waiting for your voice…",
            font=("Segoe UI Semibold", 9),
            fg="#e2e8f0",
            bg=self.bg,
            anchor="w",
        )
        self.heard_lbl.place(x=66, y=45, width=240, height=22)

        # Line 2: Current action / reply
        self.act_tag = tk.Label(
            self.card,
            text="ACTION:",
            font=("Segoe UI Bold", 8),
            fg="#94a3b8",
            bg=self.bg,
            anchor="w",
        )
        self.act_tag.place(x=12, y=71, width=54, height=20)

        self.act_lbl = tk.Label(
            self.card,
            text="Ready",
            font=("Segoe UI", 9),
            fg="#cbd5e1",
            bg=self.bg,
            anchor="w",
        )
        self.act_lbl.place(x=66, y=70, width=240, height=22)

        # Bottom provider hint
        self.hint_lbl = tk.Label(
            self.card,
            text="Drag anywhere • Esc×2 stops Live mode",
            font=("Segoe UI", 8),
            fg="#64748b",
            bg=self.bg,
            anchor="w",
        )
        self.hint_lbl.place(x=12, y=95, width=294, height=18)

        # Big crisp MIC & STOP buttons on right
        self.mic_btn = tk.Button(
            self.card,
            text="MIC",
            font=("Segoe UI Bold", 9),
            fg="#f8fafc",
            bg="#1e293b",
            activebackground="#334155",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=lambda: _http_post("/api/voice_toggle"),
        )
        self.mic_btn.place(x=312, y=48, width=48, height=56)

        self.stop_btn = tk.Button(
            self.card,
            text="■",
            font=("Segoe UI", 13),
            fg="#fecdd3",
            bg="#4c0519",
            activebackground="#e11d48",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=lambda: _http_post("/api/stop"),
        )
        self.stop_btn.place(x=364, y=48, width=32, height=56)

        # Bind dragging on non-button surfaces
        for wdg in (self.card, self.header, self.wave, self.status_lbl, self.heard_tag, self.heard_lbl, self.act_tag, self.act_lbl, self.hint_lbl):
            wdg.bind("<ButtonPress-1>", self._start_drag)
            wdg.bind("<B1-Motion>", self._do_drag)

        self._state: dict = {}
        self._last_transcript = ""
        self._heard_flash = 0.0
        self._tick = 0
        self._running = True

        threading.Thread(target=self._poll_loop, daemon=True).start()
        self._render_tick()

    def _start_drag(self, ev) -> None:
        self._dx = ev.x_root - self.root.winfo_x()
        self._dy = ev.y_root - self.root.winfo_y()

    def _do_drag(self, ev) -> None:
        self.root.geometry(f"+{ev.x_root - self._dx}+{ev.y_root - self._dy}")

    def _poll_loop(self) -> None:
        while self._running:
            data = _http_get("/api/overlay_state")
            if data:
                # Also grab voice_lang from /api/status occasionally
                if self._tick % 6 == 0:
                    st = _http_get("/api/status", timeout=0.6)
                    if st:
                        data["voice_lang"] = st.get("voice_lang", "te-IN")
                self._state = data
            else:
                self._state = {"offline": True}
            time.sleep(0.22)

    def _animate_bars(self, color: str, active: bool) -> None:
        for i, rect in enumerate(self.bars):
            if active:
                h = 5 + int(9 * (0.5 + 0.5 * math.sin(self._tick * 0.55 + i * 0.9)))
            else:
                h = 3
            y1 = 14 - h
            y2 = 14 + h
            self.wave.coords(rect, 3 + i * 6, y1, 7 + i * 6, y2)
            self.wave.itemconfig(rect, fill=color)

    def _render_tick(self) -> None:
        if not self._running:
            return
        self._tick += 1
        s = self._state

        if s.get("offline"):
            border, color = "#475569", "#64748b"
            title = "OFFLINE"
            heard_txt = "Start Freefall server first"
            act_txt = "Run Start-Freefall-Windows.bat"
            mic_bg, mic_fg = "#1e293b", "#94a3b8"
            self._animate_bars(color, False)
            self.hint_lbl.config(text="Server not reachable on :8787")
        else:
            run_st = s.get("status", "idle")
            voice_st = s.get("voice_state", "off")
            mode = str(s.get("mode", "dry-run")).upper()
            vlang = str(s.get("voice_lang", "te-IN")).split("-")[0].upper()
            provider = str(s.get("provider", ""))
            transcript = str(s.get("voice_transcript", "") or "").strip()
            last_action = _clean_text(str(s.get("last_action", "") or "Ready"), 36)
            active_n = int(s.get("active_count", 0) or 0)
            queued_n = int(s.get("queued_count", 0) or 0)

            if transcript and transcript != self._last_transcript:
                self._last_transcript = transcript
                self._heard_flash = time.time()

            if mode == "LIVE":
                self.mode_lbl.config(text="LIVE", fg="#ffe4e6", bg="#be123c")
            else:
                self.mode_lbl.config(text="DRY", fg="#cbd5e1", bg="#1e293b")
            self.lang_lbl.config(text=vlang or "TE")

            if run_st in ("running", "stopping"):
                border, color = "#38bdf8", "#38bdf8"
                title = f"WORKING ({active_n}+{queued_n}Q)" if queued_n > 0 else (f"WORKING ({active_n} tasks)" if active_n > 1 else "WORKING…")
                heard_txt = _clean_text(transcript, 36) if transcript else "Executing your task…"
                act_txt = last_action
                mic_bg, mic_fg = "#0c4a6e", "#bae6fd"
                self._animate_bars(color, True)
            elif voice_st == "listening":
                border, color = "#22c55e", "#22c55e"
                title = "LISTENING (వింటున్నాను)" if vlang == "TE" else "LISTENING — SPEAK"
                heard_txt = _clean_text(transcript, 36) if transcript else "Speak now — mic is ON!"
                act_txt = last_action
                mic_bg, mic_fg = "#15803d", "#f0fdf4"
                self._animate_bars(color, True)
            elif voice_st == "speaking":
                border, color = "#a855f7", "#c084fc"
                title = "SPEAKING (చెబుతున్నాను)" if vlang == "TE" else "SPEAKING REPLY"
                heard_txt = _clean_text(transcript, 36) if transcript else "Paused while speaking"
                act_txt = last_action
                mic_bg, mic_fg = "#581c87", "#f3e8ff"
                self._animate_bars(color, True)
            elif voice_st == "paused":
                border, color = "#f59e0b", "#fbbf24"
                title = "MIC PAUSED"
                heard_txt = _clean_text(transcript, 36) if transcript else "Waiting for task…"
                act_txt = last_action
                mic_bg, mic_fg = "#78350f", "#fef3c7"
                self._animate_bars(color, False)
            else:
                border, color = "#334155", "#64748b"
                title = "MIC OFF — Click MIC"
                heard_txt = _clean_text(transcript, 36) if transcript else "Not listening right now"
                act_txt = last_action
                mic_bg, mic_fg = "#1e293b", "#f8fafc"
                self._animate_bars(color, False)

            short_prov = provider.split(":")[1] if ":" in provider else provider
            self.hint_lbl.config(text=f"AI: {short_prov[:26]} • Esc×2 stops")

        # Flash heard line bright green for 1.5s whenever new voice words arrive
        heard_color = "#86efac" if (time.time() - self._heard_flash) < 1.5 else "#e2e8f0"
        self.root.configure(bg=border)
        self.status_lbl.config(text=title, fg=color if border != "#334155" else "#e2e8f0")
        self.heard_lbl.config(text=heard_txt, fg=heard_color)
        self.act_lbl.config(text=act_txt)
        self.mic_btn.config(bg=mic_bg, fg=mic_fg)

        self.root.attributes("-topmost", True)
        self.root.after(140, self._render_tick)

    def close(self) -> None:
        self._running = False
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    FreefallOverlay().run()
