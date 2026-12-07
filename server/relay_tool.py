"""BESA 램프 릴레이 제어 프로그램 (PC 데스크톱 창)

램프 서버(server/api.py, 기본 http://127.0.0.1:8000)에 직접 붙어 보드별 릴레이를
따로 켜고 끈다. 보드마다 배선이 달라 어느 릴레이가 램프·부저를 울리는지 현장에서 확인하는 용도.
릴레이 수는 보드별로 자동: fleet.yaml 에 등록된 채널 수(신형 ESP32-S3 1채널 besa-lampN = 1개),
미등록 보드는 2개.

  - 보드 목록·온라인·릴레이 상태는 2초마다 자동 갱신
  - 명령은 백그라운드 스레드에서 보내므로 보드가 응답 없어도 창이 멈추지 않음
  - 아래 기록창에 명령·응답 시간·실패를 남김 (보드가 끊기면 바로 보임)

실행: server/run_relay_tool.ps1  (또는 python relay_tool.py [램프서버주소])
표준 라이브러리만 사용 (tkinter + urllib).
"""
from __future__ import annotations

import json
import queue
import re
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from tkinter import ttk

LAMP_API = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
REFRESH_MS = 2000
PULSE_SEC = 3
TIMEOUT = 8

_NUM = re.compile(r"lamp(\d+)$")


def display_name(name: str) -> str:
    """프로젝트명은 BESA — 보드 펌웨어가 vesa 이름만 허용해서 실제 이름은 vesa-lampN, 표시만 besa."""
    return name.replace("vesa-lamp", "besa-lamp")


def board_no(name: str) -> int:
    m = _NUM.search(name)
    return int(m.group(1)) if m else 999


def _request(method: str, path: str, body: dict | None = None) -> dict | list:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{LAMP_API}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            return json.loads(res.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail")
        except Exception:
            detail = None
        raise RuntimeError(f"HTTP {e.code}: {detail or e.reason}") from None


def set_channels(board: str, channels: dict[int, bool]) -> dict:
    return _request("POST", f"/boards/{board}/relays", {"channels": {str(c): on for c, on in channels.items()}})


def channel_count(board: dict) -> int:
    """보드의 릴레이 수. fleet.yaml 에 등록된 보드는 등록된 채널 수(신형 S3 1채널 보드 = 1),
    등록 안 된 보드는 램프 서버 기본값 2."""
    return max(1, len(board.get("channels") or {})) if board.get("known") else 2


class BoardRow:
    """보드 한 줄 — 이름/IP/상태 + 릴레이별 켜기·끄기 + 3초 테스트 + 모두 끄기.
    릴레이 수는 보드마다 다름 (1채널 S3 보드 / 2채널 구형 보드)."""

    def __init__(self, app: "RelayTool", parent: ttk.Frame, row: int, name: str, n_ch: int):
        self.app, self.name, self.n_ch = app, name, n_ch
        chs = list(range(1, n_ch + 1))
        self.name_var = tk.StringVar(value=display_name(name))
        self.ip_var = tk.StringVar()
        self.state_var = tk.StringVar()
        self.r_vars = {ch: tk.StringVar(value="-") for ch in chs}
        self.r_labels: dict[int, tk.Label] = {}

        ttk.Label(parent, textvariable=self.name_var, width=13, font=("맑은 고딕", 10, "bold")).grid(row=row, column=0, sticky="w", padx=4, pady=3)
        ttk.Label(parent, textvariable=self.ip_var, width=15).grid(row=row, column=1, sticky="w")
        self.state_label = ttk.Label(parent, textvariable=self.state_var, width=8)
        self.state_label.grid(row=row, column=2, sticky="w")

        self.buttons: list[ttk.Button] = []
        relays = ttk.Frame(parent)
        relays.grid(row=row, column=3, sticky="w", padx=6)
        for ch in chs:
            box = ttk.Frame(relays)
            box.pack(side="left", padx=(0, 10))
            lamp = tk.Label(box, textvariable=self.r_vars[ch], width=3, font=("맑은 고딕", 11))
            lamp.pack(side="left")
            self.r_labels[ch] = lamp
            self._btn(box, "켜기", lambda c=ch: self.app.send(self.name, {c: True}, f"{c}번 켜기"))
            self._btn(box, "끄기", lambda c=ch: self.app.send(self.name, {c: False}, f"{c}번 끄기"))

        pulse = ttk.Frame(parent)
        pulse.grid(row=row, column=4, sticky="w", padx=6)
        if n_ch == 1:
            self._btn(pulse, "3초 테스트", lambda: self.app.pulse(self.name, {1: True}, "1번"))
        else:
            for ch in chs:
                self._btn(pulse, f"{ch}번 3초", lambda c=ch: self.app.pulse(self.name, {c: True}, f"{c}번"))
            self._btn(pulse, "동시 3초", lambda: self.app.pulse(self.name, {c: True for c in chs}, "동시"))

        self._btn(parent, "모두 끄기", lambda: self.app.send(self.name, {c: False for c in chs}, "모두 끄기"), grid=(row, 5))

    def _btn(self, parent, text, command, grid=None):
        b = ttk.Button(parent, text=text, command=command, width=len(text) + 3)
        if grid:
            b.grid(row=grid[0], column=grid[1], padx=6)
        else:
            b.pack(side="left", padx=1)
        self.buttons.append(b)

    def update(self, board: dict) -> None:
        online = bool(board.get("online"))
        self.ip_var.set(board.get("address") or "-")
        self.state_var.set("● 온라인" if online else "○ 오프라인")
        self.state_label.configure(foreground="#2e7d32" if online else "#c62828")
        # 오프라인이면 마지막 보고값일 뿐이라 표시 안 함
        mask = None
        if online and board.get("reported"):
            try:
                mask = int(board["reported"], 16)
            except ValueError:
                pass
        for ch, var in self.r_vars.items():
            label = self.r_labels[ch]
            if mask is None:
                var.set(f"{ch}-")
                label.configure(fg="#9e9e9e")
            else:
                on = bool(mask & (1 << (ch - 1)))
                var.set(f"{ch}●" if on else f"{ch}○")
                label.configure(fg="#e65100" if on else "#9e9e9e")
        for b in self.buttons:
            b.state(["!disabled"] if online else ["disabled"])


class RelayTool:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("BESA 램프 릴레이 제어")
        root.geometry("1000x620")
        self.rows: dict[str, BoardRow] = {}
        self.events: queue.Queue = queue.Queue()

        top = ttk.Frame(root, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text=f"램프 서버: {LAMP_API}").pack(side="left")
        self.server_var = tk.StringVar(value="확인 중…")
        self.server_label = ttk.Label(top, textvariable=self.server_var)
        self.server_label.pack(side="left", padx=10)
        self.show_offline = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text="오프라인 보드도 표시", variable=self.show_offline, command=self._rebuild).pack(side="right")

        header = ttk.Frame(root, padding=(8, 0))
        header.pack(fill="x")
        self.header = header
        self.table = ttk.Frame(root, padding=(8, 0))
        self.table.pack(fill="x")

        log_box = ttk.LabelFrame(root, text="기록", padding=4)
        log_box.pack(fill="both", expand=True, padx=8, pady=8)
        self.log = tk.Text(log_box, height=12, font=("Consolas", 10), state="disabled")
        self.log.pack(fill="both", expand=True)

        self.boards: dict[str, dict] = {}
        self._poll()
        self._drain()

    # ── 로그 ────────────────────────────────────────────
    def write(self, text: str) -> None:
        self.events.put(("log", f"{time.strftime('%H:%M:%S')}  {text}"))

    def _drain(self) -> None:
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.log.configure(state="normal")
                self.log.insert("end", payload + "\n")
                self.log.see("end")
                self.log.configure(state="disabled")
            elif kind == "boards":
                self._apply_boards(payload)
            elif kind == "server_down":
                self.server_var.set(f"연결 안 됨 — {payload}")
                self.server_label.configure(foreground="#c62828")
        self.root.after(100, self._drain)

    # ── 상태 갱신 ───────────────────────────────────────
    def _poll(self) -> None:
        threading.Thread(target=self._fetch, daemon=True).start()
        self.root.after(REFRESH_MS, self._poll)

    def _fetch(self) -> None:
        try:
            boards = _request("GET", "/boards")
            self.events.put(("boards", {b["name"]: b for b in boards}))
        except Exception as e:  # noqa: BLE001 - 서버 꺼짐 등은 화면에만 표시
            self.events.put(("server_down", str(e)))

    def _apply_boards(self, boards: dict[str, dict]) -> None:
        online = sum(1 for b in boards.values() if b.get("online"))
        self.server_var.set(f"연결됨 · 온라인 보드 {online}대")
        self.server_label.configure(foreground="#2e7d32")
        layout_before = {n: r.n_ch for n, r in self.rows.items()}
        self.boards = boards
        if {n: channel_count(boards[n]) for n in self._visible()} != layout_before:
            self._rebuild()
        for name, row in self.rows.items():
            row.update(boards[name])

    def _visible(self) -> list[str]:
        names = [n for n, b in self.boards.items() if self.show_offline.get() or b.get("online")]
        return sorted(names, key=board_no)

    def _rebuild(self) -> None:
        for frame in (self.header, self.table):
            for child in frame.winfo_children():
                child.destroy()
        # 헤더와 행을 같은 표(table)에 두어 열 너비가 맞게 함 — 릴레이 수가 보드마다 달라도 정렬 유지
        for i, text in enumerate(("램프", "IP", "상태", "릴레이", "3초 테스트", "")):
            ttk.Label(self.table, text=text, foreground="#616161").grid(row=0, column=i, sticky="w", padx=4)
        self.rows = {}
        for i, name in enumerate(self._visible(), start=1):
            board = self.boards[name]
            self.rows[name] = BoardRow(self, self.table, i, name, channel_count(board))
            self.rows[name].update(board)

    # ── 명령 ────────────────────────────────────────────
    def send(self, board: str, channels: dict[int, bool], label: str) -> None:
        threading.Thread(target=self._send, args=(board, channels, label), daemon=True).start()

    def _send(self, board: str, channels: dict[int, bool], label: str) -> bool:
        started = time.monotonic()
        try:
            res = set_channels(board, channels)
        except Exception as e:  # noqa: BLE001
            self.write(f"{display_name(board)} {label} → 실패: {e}")
            return False
        ms = int((time.monotonic() - started) * 1000)
        if res.get("applied"):
            self.write(f"{display_name(board)} {label} → 적용 (릴레이 {res.get('reported')}, {ms}ms)")
            threading.Thread(target=self._fetch, daemon=True).start()
            return True
        self.write(f"{display_name(board)} {label} → ⚠ 보드 응답 없음 ({ms}ms) — 연결되면 적용됨")
        return False

    def pulse(self, board: str, on_channels: dict[int, bool], label: str) -> None:
        def run():
            self._send(board, on_channels, f"{label} 켜기")
            time.sleep(PULSE_SEC)
            # 켜기가 미적용이어도 끄기는 보낸다 — 안 보내면 나중에 재연결될 때 '켜짐'이 적용된 채 남음
            self._send(board, {c: False for c in on_channels}, f"{label} 끄기")
        threading.Thread(target=run, daemon=True).start()


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    RelayTool(root)
    root.mainloop()


if __name__ == "__main__":
    main()
