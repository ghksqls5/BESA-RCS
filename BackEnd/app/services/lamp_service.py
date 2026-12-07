"""POI 램프(경광등+부저) 제어 — 로봇 도착 시 켜고, 떠날 때 끈다.

램프 보드는 별도 램프 서버(server/api.py)가 WSS로 붙잡고 있고,
RCS는 그 REST API(POST /boards/{name}/relays)만 호출한다.

  - 배차 워커는 on_arrival / on_departure 만 부른다 (즉시 반환, 블로킹 없음)
  - 램프 명령은 단일 스레드 큐로 순서대로 보낸다 — 도착→출발이 빠르게 이어져도
    '끄기'가 '켜기'를 앞지르지 않도록
  - 켠 램프는 POI별로 기억해 두고, 떠날 때는 '그때 켰던 램프'를 끈다
    (로봇이 머무는 동안 설정이 바뀌어도 램프가 켜진 채 남지 않게)
  - 램프 서버가 꺼져 있어도 배차에는 영향 없음 (로그만 남김)
"""
from __future__ import annotations

import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import requests

from app.database import SessionLocal
from app.models.lamp import LampConfig

logger = logging.getLogger(__name__)

LAMP_API_URL = os.getenv("LAMP_API_URL", "http://127.0.0.1:8000").rstrip("/")
ALL_CHANNELS = 0             # channel=0 → 보드의 1·2번 채널 동시 (현장 램프는 둘 다 켜야 램프+부저 동작)
BOARD_CHANNELS = (1, 2)
DEFAULT_CHANNEL = ALL_CHANNELS
REQUEST_TIMEOUT = 3

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lamp")
# 한 POI 에 램프가 여러 대면 보드별 명령을 동시에 보낸다 — 순서대로 보내면 보드 응답(0.1~1초)이
# 누적돼 뒤 순서 램프가 1~2초 늦게 꺼졌음(2026-10-29). 도착/출발 작업 간 순서는 _executor 가 보장.
_fanout = ThreadPoolExecutor(max_workers=16, thread_name_prefix="lamp-io")
_lit_lock = threading.Lock()
_lit_by_poi: dict[int, set[tuple[str, int]]] = {}   # poi_id -> 켜 둔 (board, channel)


# 보드 이름은 besa-lampN (프로젝트명 BESA). 예전에 이름 붙인 보드(vesa-lampN)도 같은 번호로 인식
_BOARD_NAME = re.compile(r"^(?:besa|vesa)-lamp(\d+)$")


def lamp_no_of(board_name: str) -> Optional[int]:
    """besa-lamp3(또는 예전 vesa-lamp3) → 3. 규칙에 안 맞는 이름이면 None."""
    m = _BOARD_NAME.match(board_name)
    return int(m.group(1)) if m else None


def present_boards(boards: dict[str, dict]) -> dict[str, dict]:
    """램프 서버 보드 목록 중 실제로 발견된 것만.

    램프 서버는 fleet.yaml 에 적힌 보드도 같이 돌려주는데, 한 번도 발견 안 된 보드는
    address 가 비어 있다 — 그건 이름만 등록된 것이지 실제 램프가 아니다.
    """
    return {name: b for name, b in boards.items() if b.get("address")}


def sync_discovered(db, present: dict[str, dict]) -> None:
    """발견된 보드를 DB(lamp_configs)에 반영.

    - DB에 없는 besa-lampN → 램프 N번 행 자동 추가 (IP 포함)
    - DB에 있는데 IP가 비어 있으면 발견된 IP로 채움
    - DB에 적힌 IP는 사람이 관리하는 값이므로 덮어쓰지 않는다 (다르면 화면에서 경고)
    """
    rows = {row.board_name: row for row in db.query(LampConfig).all()}
    used_nos = {row.lamp_no for row in rows.values()}
    changed = False
    for name, board in present.items():
        address = board.get("address")
        row = rows.get(name)
        if row is not None:
            if not row.ip_address and address:
                row.ip_address = address
                changed = True
            continue
        lamp_no = lamp_no_of(name)
        if lamp_no is None:
            logger.warning(f"[lamp] 보드 이름 규칙(besa-lampN) 밖 — 무시: {name}")
            continue
        if lamp_no in used_nos:
            logger.warning(f"[lamp] 램프 {lamp_no}번은 이미 다른 보드에 배정됨 — {name} 자동 등록 생략")
            continue
        db.add(LampConfig(lamp_no=lamp_no, board_name=name, ip_address=address, channel=DEFAULT_CHANNEL))
        used_nos.add(lamp_no)
        changed = True
        logger.info(f"[lamp] 새 램프 발견 → 램프 {lamp_no}번 등록 ({name} @ {address})")
    if changed:
        db.commit()


# ── 램프 서버 호출 ─────────────────────────────────────────────


def set_relay(board: str, channel: int, on: bool) -> dict:
    """램프 서버에 릴레이 명령. {ok, applied, detail} 반환 (예외 안 던짐).

    applied=False 는 보드가 오프라인이라 램프 서버가 기록만 해 둔 상태 (재접속 시 적용).
    channel=ALL_CHANNELS(0) 이면 1·2번 채널을 함께 바꾼다.
    """
    channels = BOARD_CHANNELS if channel == ALL_CHANNELS else (channel,)
    try:
        res = requests.post(
            f"{LAMP_API_URL}/boards/{board}/relays",
            json={"channels": {str(c): on for c in channels}},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as e:
        return {"ok": False, "applied": False, "detail": f"램프 서버 연결 실패: {e}"}
    if res.status_code in (200, 202):
        body = res.json()
        return {"ok": True, "applied": bool(body.get("applied")), "detail": body.get("detail", "")}
    try:
        detail = res.json().get("detail", res.text)
    except ValueError:
        detail = res.text
    return {"ok": False, "applied": False, "detail": f"HTTP {res.status_code}: {detail}"}


def fetch_boards() -> Optional[dict[str, dict]]:
    """램프 서버의 보드 목록 {name: {online, address, ...}}. 서버 연결 실패 시 None."""
    try:
        res = requests.get(f"{LAMP_API_URL}/boards", timeout=REQUEST_TIMEOUT)
        res.raise_for_status()
        return {b["name"]: b for b in res.json()}
    except (requests.RequestException, ValueError, KeyError) as e:
        logger.debug(f"[lamp] 보드 목록 조회 실패: {e}")
        return None


# ── 백그라운드 동기화 (램프 서버 → DB) ─────────────────────────

SYNC_INTERVAL_SEC = 10
_sync_stop = threading.Event()


def _sync_loop() -> None:
    while not _sync_stop.wait(SYNC_INTERVAL_SEC):
        boards = fetch_boards()
        if boards is None:
            continue  # 램프 서버 꺼짐 — 다음 주기에 다시
        db = SessionLocal()
        try:
            sync_discovered(db, present_boards(boards))
        except Exception:
            logger.exception("[lamp] 발견 보드 DB 동기화 실패")
        finally:
            db.close()


def start_sync() -> None:
    """설정 화면을 안 열어도 새로 발견된 보드가 DB에 등록되도록 주기 동기화."""
    from app.services.thread_utils import safe_thread
    _sync_stop.clear()
    safe_thread(target=_sync_loop, name="lamp-sync").start()
    logger.info(f"[lamp] 램프 서버 동기화 시작 ({LAMP_API_URL}, {SYNC_INTERVAL_SEC}s 주기)")


def stop_sync() -> None:
    _sync_stop.set()


# ── 배차 연동 (도착/출발) ──────────────────────────────────────


def _targets_for_poi(poi_id: int) -> set[tuple[str, int]]:
    db = SessionLocal()
    try:
        rows = (
            db.query(LampConfig)
            .filter(LampConfig.poi_id == poi_id, LampConfig.is_enabled == True)
            .all()
        )
        return {(r.board_name, r.channel) for r in rows}
    finally:
        db.close()


def _arrive(poi_id: int) -> None:
    targets = _targets_for_poi(poi_id)
    if not targets:
        return
    with _lit_lock:
        _lit_by_poi.setdefault(poi_id, set()).update(targets)
    _send_all(poi_id, targets, True)


def _depart(poi_id: int) -> None:
    with _lit_lock:
        targets = _lit_by_poi.pop(poi_id, set())
    _send_all(poi_id, targets, False)


def _send_all(poi_id: int, targets: set[tuple[str, int]], on: bool) -> None:
    """보드별 릴레이 명령을 동시에 보내고 모두 끝날 때까지 기다린다(다음 작업과 순서 유지)."""
    if not targets:
        return
    order = sorted(targets)
    futures = [_fanout.submit(set_relay, board, channel, on) for board, channel in order]
    label = "도착 → ON" if on else "출발 → OFF"
    for (board, channel), fut in zip(order, futures):
        try:
            result = fut.result()
        except Exception as e:
            result = {"detail": f"오류: {e}"}
        logger.info(f"[lamp] POI {poi_id} {label} {board} CH{channel}: {result.get('detail') or result}")


def _submit(fn, poi_id: int) -> None:
    def run():
        try:
            fn(poi_id)
        except Exception:
            logger.exception(f"[lamp] {fn.__name__}({poi_id}) 실패")
    _executor.submit(run)


def adopt_lit(poi_id: int) -> bool:
    """서버 재시작 복구용 — 램프를 새로 켜지 않고, 실제로 켜져 있으면 '켜 둔 램프'로 기록만 한다.

    (예전엔 복구 시 무조건 ON → [도착 확인]으로 끈 램프가 재시작마다 다시 울렸음)
    켜져 있는 걸 기록해 둬야 로봇이 떠날 때 끌 수 있다. 반환: 켜져 있었는지.
    """
    targets = _targets_for_poi(poi_id)
    boards = fetch_boards() or {}
    lit = set()
    for board, channel in targets:
        b = boards.get(board) or {}
        mask_hex = b.get("reported") or b.get("desired")
        try:
            mask = int(mask_hex, 16) if mask_hex else 0
        except ValueError:
            mask = 0
        wanted = 0b11 if channel == ALL_CHANNELS else (1 << (channel - 1))
        if mask & wanted:
            lit.add((board, channel))
    if lit:
        with _lit_lock:
            _lit_by_poi.setdefault(poi_id, set()).update(lit)
    return bool(lit)


def is_lit(poi_id: int) -> bool:
    """poi_id 도착으로 켠 램프가 아직 켜져 있는지."""
    with _lit_lock:
        return bool(_lit_by_poi.get(poi_id))


def on_arrival(poi_id: int) -> None:
    """로봇이 poi_id에 도착 — 연결된 램프 ON (비동기)."""
    _submit(_arrive, poi_id)


def on_departure(poi_id: int) -> None:
    """로봇이 poi_id를 떠남 — 도착 때 켠 램프 OFF (비동기)."""
    _submit(_depart, poi_id)
