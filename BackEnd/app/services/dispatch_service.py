"""인터랙티브 배차 (VESA 모드) — 워커 스레드 + Event 기반 next/end

운영 흐름:
  start  → standby에서 align_with_rack → jack_up
         → first POI로 이동 → 도착 (잭 유지)
  next   → target POI로 이동 → 도착 (잭 유지)
  end    → standby로 이동 → jack_down → 충전소 도킹

핵심:
  - 로봇당 워커 스레드 1개 (동시 세션 1개 보장)
  - next/end 명령은 threading.Event 로 워커에 전달
  - 종료(returning) 상태가 되면 그 이후 next/end 명령은 모두 무시
  - 서버 재시작 시 awaiting_next 세션은 워커만 재기동 (로봇은 이미 도착 상태)
"""
from __future__ import annotations

import json
import os
import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from app.database import SessionLocal
from app.models.dispatch import DispatchSession
from app.models.map import MapPOI
from app.models.robot import Robot, RobotStatus
from app.crud import dispatch as dispatch_crud
from app.services import jack_service, lamp_service, traffic
from app.services.thread_utils import safe_thread

logger = logging.getLogger(__name__)

# 잭 업/다운 후 안정화 대기 (jack_service의 JACK_WAIT_SEC와 동일 기준)
JACK_SETTLE_SEC = 8


@dataclass
class _Worker:
    robot_id: int
    session_id: int
    robot_ip: str
    area_id: Optional[int]
    with_rack: bool = True   # (리프팅) True=렉 픽업 후 작업, False=렉 없이
    use_jack: bool = True    # False=서빙 로봇 (잭 동작 전혀 없음, 단순 이동만)
    thread: Optional[threading.Thread] = None
    next_event: threading.Event = field(default_factory=threading.Event)       # 경유지 등록+출발 신호
    confirm_event: threading.Event = field(default_factory=threading.Event)    # 로봇 태블릿 [확인] 신호
    end_flag: bool = False
    abort_flag: bool = False   # 강제 정리 — 복귀 시퀀스 없이 세션만 종료 (로봇 이동/잭 동작 없음)
    abort_status: str = "failed"           # 강제 정리 시 남길 세션 상태 (원격 충전소 복귀는 completed)
    abort_note: Optional[str] = "작업 강제 정리"
    pending_route: Optional[list[int]] = None  # 콘솔이 등록한 경유지 큐 (출발 시 워커가 소비)
    # True  = 콘솔 경로: 경유지마다 [확인] 대기, 마지막 확인 후 종료
    # False = 위치별 태블릿 [다음]: 도착하면 awaiting_next — 그 위치 태블릿의 다음 지시(다음/종료) 대기
    route_confirm: bool = True
    # 콘솔 경로의 마지막 경유지에서 [확인] 대기 중 — 이때 경유지를 더 등록하면 종료 대신 이어서 진행
    at_last_confirm: bool = False
    route_extend: bool = False  # True = 마지막 경유지에서 경로가 추가됨 → 종료하지 말고 pending_route 로 계속
    # 이동 감시 경고 — 출발 안 함 / 이동 중 멈춤 (태블릿·콘솔에 표시, 다시 움직이면 지움)
    warning: Optional[str] = None
    battery_warning: Optional[str] = None  # 작업 중 배터리 부족 (2026-12-01)
    # 도착 후 잭 질문 (렉 없이 모드, 2026-12-01) — 이 POI 에서 잭 사용 여부를 골랐는지 / 잭 동작 중 / 잭 올라감
    jack_answered_poi: Optional[int] = None
    end_by_user: bool = False       # [충전소로 복귀]로 끝냄 — 대기 예약이 있으면 충전소 대신 그리로 (2026-12-01)
    cancel_requested: bool = False  # [이동 취소] — 진행 중 이동을 멈추고 출발지로 되돌아감 (2026-12-01)
    jack_busy: bool = False
    jack_is_up: bool = False
    lit_poi_id: Optional[int] = None  # 도착해서 램프를 켠 POI (떠날 때 끔)
    arrival_poi_id: Optional[int] = None  # 이번 이동에서 '도착' 처리를 이미 한 POI (조기 도착 감지 포함)


# 워커 레지스트리 — robot_id 기준
_workers: dict[int, _Worker] = {}
_workers_lock = threading.Lock()

# 예약 자동 처리 직렬화 — 여러 워커가 동시에 종료해도 예약 배정은 한 번에 하나씩
_reservation_lock = threading.Lock()

# ── 로봇 라이브(ONLINE) 상태 캐시 ────────────────────────────
# fetch_all_robots_live 는 로봇당 REST(3s)+WS(최대 4s) 를 태워 수 초가 걸린다.
# 콘솔 폴링(2초)과 호출/예약 요청마다 이걸 그대로 태우면 응답이 밀려 UI 반영이 늦어지므로
# IP 별로 짧은 TTL 캐시를 둔다.
LIVE_CACHE_TTL = 15.0  # LTE: 라이브 체크가 무거우므로 캐시를 길게 (온·오프라인은 급변 안 함)
_live_ip_cache: dict[str, tuple[float, bool]] = {}  # ip -> (조회시각, online)
_live_cache_lock = threading.Lock()


_live_refreshing: set[str] = set()


def online_ips_cached(ips: list[str], *, block: bool = True) -> set[str]:
    """주어진 IP 중 온라인인 것 (TTL 캐시). 만료된 IP만 실제 라이브 조회.

    block=False: 만료돼도 기다리지 않고 마지막 값을 바로 돌려주고, 갱신은 백그라운드로 한다
    (태블릿 0.5초 폴링이 가끔 ~2초씩 막혀 옛 응답이 늦게 도착하던 문제 — 표시용 집계에 사용).
    """
    if not ips:
        return set()
    if not block:
        with _live_cache_lock:
            known = {ip for ip in ips if ip in _live_ip_cache}
            result = {ip for ip in known if _live_ip_cache[ip][1]}
            stale = [ip for ip in ips if ip not in _live_ip_cache
                     or (time.time() - _live_ip_cache[ip][0]) >= LIVE_CACHE_TTL]
            todo = [ip for ip in stale if ip not in _live_refreshing]
            _live_refreshing.update(todo)
        if todo:
            def _bg():
                try:
                    online_ips_cached(todo)
                finally:
                    with _live_cache_lock:
                        _live_refreshing.difference_update(todo)
            safe_thread(target=_bg, name="live-refresh").start()
        if len(known) < len(ips):
            # 처음 보는 IP 는 아직 값이 없음 — 온라인으로 가정(호출 시 배정 로직이 다시 확인)
            result |= {ip for ip in ips if ip not in known}
        return result

    now = time.time()
    result: set[str] = set()
    stale: list[str] = []
    with _live_cache_lock:
        for ip in ips:
            entry = _live_ip_cache.get(ip)
            if entry and (now - entry[0]) < LIVE_CACHE_TTL:
                if entry[1]:
                    result.add(ip)
            else:
                stale.append(ip)

    if stale:
        try:
            from app.robot_api.robot_live_service import fetch_all_robots_live
            from app.routers.robot import DEFAULT_SECRET
            live = fetch_all_robots_live([{"ip": ip, "secret": DEFAULT_SECRET} for ip in stale])
            online = {it.get("IP") for it in live.get("items", []) if it.get("ONLINE") == "Online"}
            _store_battery(live.get("items", []))
        except Exception as e:
            logger.warning(f"[live] 라이브 체크 실패(무시 — 전부 온라인 취급): {e}")
            online = set(stale)

        ts = time.time()
        with _live_cache_lock:
            for ip in stale:
                _live_ip_cache[ip] = (ts, ip in online)
        result |= {ip for ip in stale if ip in online}

    return result


def _store_battery(items: list) -> None:
    """(2026-12-01) 라이브 조회 결과의 배터리를 robot_status 에 저장.
    예전엔 아무도 채우지 않아 서버 robot_status 가 비어 있었음 → 호출 '배터리 많은 로봇 우선',
    20% 미만 제외, 예약 이어받기 배터리 확인이 전부 무력(None=통과)했음. boot_recovery 10초 점검이 이 경로를 탄다."""
    vals = {}
    for it in items:
        ip, pw = it.get("IP"), str(it.get("POWER(%)") or "")
        if ip and pw.endswith("%") and pw[:-1].strip().isdigit():
            vals[ip] = int(pw[:-1])
    if not vals:
        return
    db = SessionLocal()
    try:
        for r in db.query(Robot).filter(Robot.ip_address.in_(list(vals))).all():
            st = db.query(RobotStatus).filter(RobotStatus.robot_id == r.id).first()
            if st is None:
                st = RobotStatus(robot_id=r.id, status=0)
                db.add(st)
            st.battery_level = vals[r.ip_address]
        db.commit()
    except Exception as e:
        db.rollback()
        logger.debug(f"[live] 배터리 저장 실패(무시): {e}")
    finally:
        db.close()


def _get_worker(robot_id: int) -> Optional[_Worker]:
    with _workers_lock:
        return _workers.get(robot_id)


def _set_worker(worker: _Worker) -> None:
    with _workers_lock:
        _workers[worker.robot_id] = worker


def _remove_worker(robot_id: int) -> None:
    with _workers_lock:
        _workers.pop(robot_id, None)


def has_active_worker(robot_id: int) -> bool:
    w = _get_worker(robot_id)
    if w is None:
        return False
    # thread 미시작(예약 상태) 또는 실행 중이면 활성 — 동시 호출의 중복 배정 방지
    return w.thread is None or w.thread.is_alive()


# ── POI 조회 헬퍼 ─────────────────────────────────────────────


def _load_poi(poi_id: int) -> Optional[dict]:
    """POI id → {id, name, x, y, ori}"""
    db = SessionLocal()
    try:
        p = db.query(MapPOI).filter(MapPOI.id == poi_id, MapPOI.is_active == True).first()
        if not p or p.world_x is None or p.world_y is None:
            return None
        return {
            "id": p.id,
            "name": p.name,
            "x": float(p.world_x),
            "y": float(p.world_y),
            "ori": float(p.angle or 0),
        }
    finally:
        db.close()


def _load_robot(robot_id: int) -> Optional[Robot]:
    db = SessionLocal()
    try:
        return db.query(Robot).filter(Robot.id == robot_id).first()
    finally:
        db.close()


def _load_charging_poi(robot: Robot) -> Optional[dict]:
    if not robot.charging_id:
        return None
    return _load_poi(robot.charging_id)


def _find_charge_approach_poi(area_id: Optional[int], charger_name: str) -> Optional[dict]:
    """충전소 사전 접근 POI("<charger_name>-1") 검색.

    같은 area의 활성 맵에서 name=`{charger_name}-1` 인 활성 POI를 찾음.
    없으면 None (그러면 호출자가 충전소 좌표를 그대로 사전 접근에 사용).
    """
    if not charger_name:
        return None
    from app.models.map import RobotMap
    db = SessionLocal()
    try:
        active_map = None
        if area_id is not None:
            active_map = (
                db.query(RobotMap)
                .filter(RobotMap.area_id == area_id, RobotMap.is_active == True)
                .order_by(RobotMap.id.desc())
                .first()
            )
        if active_map is None:
            active_map = (
                db.query(RobotMap)
                .filter(RobotMap.is_active == True)
                .order_by(RobotMap.id.desc())
                .first()
            )
        if not active_map:
            return None
        poi = (
            db.query(MapPOI)
            .filter(
                MapPOI.map_id == active_map.id,
                MapPOI.name == f"{charger_name}-1",
                MapPOI.is_active == True,
            )
            .first()
        )
        if poi and poi.world_x is not None:
            return {
                "name": poi.name,
                "x": float(poi.world_x),
                "y": float(poi.world_y),
                "ori": float(poi.angle if poi.angle is not None else 0),
            }
        return None
    finally:
        db.close()


# ── 이동 + 잭 헬퍼 (jack_service 재활용) ─────────────────────


def _pickup_at_standby(worker: _Worker) -> bool:
    """standby로 가서 align_with_rack → jack_up. 성공 시 True."""
    standby = jack_service._get_standby_poi(area_id=worker.area_id, robot_ip=worker.robot_ip)
    if not standby:
        logger.error(f"[dispatch] robot_id={worker.robot_id} standby POI 조회 실패")
        return False

    jack_service.update_job_status(worker.robot_ip, message="대기장소로 이동 (랙 정렬)")
    result = jack_service.safe_move(
        worker.robot_ip,
        "align_with_rack",
        standby["x"], standby["y"], standby["ori"],
    )
    if str(result.get("state", "")).lower() != "succeeded":
        logger.error(f"[dispatch] align_with_rack 실패: {result}")
        return False

    jack_service.update_job_status(worker.robot_ip, message="잭 업 진행 중")
    try:
        jack_service.jack_up(worker.robot_ip)
    except Exception as e:
        logger.error(f"[dispatch] jack_up 실패: {e}")
        return False
    time.sleep(JACK_SETTLE_SEC)
    return True


# 도착(정착) 감지 — 로봇은 목적지 근처에 와서도 자리를 잡느라 몇 초간 조금씩 움직인 뒤 'succeeded' 를 보고한다.
# 목적지 근처 진입 순간(예전 0.15m 기준)에 울리면 "아직 움직이는데 울린다" → 실제로 멈춘 순간에 울린다 (2026-10-29).
#   - 목적지 SETTLE_RADIUS_M 이내에서 위치가 SETTLE_STILL_SEC 동안 거의 안 바뀌면(1cm·1° 미만) 정착으로 판단
#   - 못 잡으면 'succeeded' 시점에 워커가 처리 (_lamp_arrive_once 안전망)
SETTLE_RADIUS_M = 0.30
SETTLE_STILL_SEC = 1.0
SETTLE_MOVE_M = 0.01
SETTLE_TURN_RAD = math.radians(1.0)
EARLY_ARRIVAL_ARM_M = 0.5   # 출발 직후 오탐 방지 — 한 번 이 이상 멀어진 뒤에만 감지


def _watch_early_arrival(worker: _Worker, poi: dict, done: threading.Event) -> None:
    """이동 중 /tracked_pose 를 구독하다 목적지 근처에서 로봇이 실제로 멈추면 도착 처리(램프·알림)."""
    from websocket import create_connection
    try:
        ws = create_connection(f"ws://{worker.robot_ip}:{jack_service.ROBOT_PORT}/ws/v2/topics", timeout=5)
    except Exception as e:
        logger.debug(f"[dispatch] 도착(정착) 감지 연결 실패(무시 — 완료 시점에 처리): {e}")
        return
    goal = (poi["x"], poi["y"])
    try:
        ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
        ws.settimeout(0.25)   # 멈추면 포즈가 안 올 수 있어 주기적으로 깨어나 판단
        armed = False         # 한 번 목적지에서 멀리 있었던 뒤에만 감지 (출발 직후 오탐 방지)
        anchor = None         # 마지막으로 '움직였다'고 본 포즈 (x, y, ori)
        still_since = None    # anchor 이후 정지가 시작된 시각
        last = None
        start_pos = None      # 이동 명령 직후 위치 — 출발 감시용
        started_at = time.time()
        departed = False
        while not done.is_set() and not worker.end_flag:
            try:
                m = json.loads(ws.recv())
                if m.get("topic") == "/tracked_pose" and m.get("pos"):
                    last = (float(m["pos"][0]), float(m["pos"][1]), float(m.get("ori") or 0.0))
            except Exception:
                pass  # 타임아웃 — 포즈 변화 없음으로 보고 아래에서 정지 시간만 판단
            if last is None:
                continue
            d = math.dist(last[:2], goal)
            _watch_stall(worker, poi, last, d, start_pos, started_at, departed, still_since)
            if start_pos is None:
                start_pos = last
            elif not departed and math.dist(last[:2], start_pos[:2]) >= DEPART_MOVE_M:
                departed = True
            if d >= EARLY_ARRIVAL_ARM_M:
                armed = True
            now = time.time()
            moved = (anchor is None
                     or math.dist(last[:2], anchor[:2]) >= SETTLE_MOVE_M
                     or abs((last[2] - anchor[2] + math.pi) % (2 * math.pi) - math.pi) >= SETTLE_TURN_RAD)
            if moved:
                anchor, still_since = last, now
                continue
            if armed and d <= SETTLE_RADIUS_M and now - still_since >= SETTLE_STILL_SEC and not done.is_set():
                logger.info(f"[dispatch] 도착(정착) — robot={worker.robot_id} {poi['name']} "
                            f"거리 {d:.2f}m, {now - still_since:.1f}초 정지")
                _lamp_arrive_once(worker, poi["id"])
                return
    finally:
        try:
            ws.close()
        except Exception:
            pass


# ── 이동 감시 (2026-12-01) — 이동 명령을 보냈는데 로봇이 안 움직이면 화면·알람으로 알림 ──
# safe_move 는 실패해도 최대 200회(≈17분) 재시도하므로 그동안 화면엔 '이동 중'만 보였음.
DEPART_MOVE_M = 0.10        # 이만큼 움직이면 '출발'
NO_DEPART_SEC = 20          # 이동 명령 후 이 시간 동안 출발 안 하면 경고
STALL_SEC = 60              # 출발 후 목적지 전에 이 시간 동안 멈춰 있으면 경고


REMOTE_MODE_MSG = "로봇이 [직접 제어](원격) 모드라 움직이지 않습니다 — 직접 제어 창을 닫거나 자동 모드로 돌려 주세요"


def _is_remote_mode(ip: str) -> bool:
    """(2026-12-04) [직접 제어] 후 원격 모드에 남아 있으면 모든 이동 명령을 받기만 하고 실행 안 함(tr 12/04)."""
    try:
        return str(jack_service.robot_get(ip, "/chassis/status", retries=1).get("control_mode", "")).lower() == "remote"
    except Exception:
        return False


def _watch_stall(worker: _Worker, poi: dict, last, d: float, start_pos, started_at: float,
                 departed: bool, still_since) -> None:
    now = time.time()
    msg = None
    if worker.warning is None and now - started_at >= 8 and (
            (start_pos is not None and not departed) or (still_since is not None and now - still_since >= 8)) \
            and int(now) % 5 == 0 and _is_remote_mode(worker.robot_ip):
        worker.warning = REMOTE_MODE_MSG
        return
    if start_pos is not None and not departed and math.dist(last[:2], start_pos[:2]) < DEPART_MOVE_M \
            and now - started_at >= NO_DEPART_SEC:
        msg = f"로봇이 출발하지 않습니다 ({poi['name']}행, {int(now - started_at)}초째 제자리)"
    elif departed and still_since is not None and d > SETTLE_RADIUS_M and now - still_since >= STALL_SEC:
        msg = f"로봇이 이동 중 멈춰 있습니다 ({poi['name']}까지 {d:.1f}m, {int(now - still_since)}초째)"
    if msg and worker.warning is None:
        logger.warning(f"[dispatch] 이동 감시 — robot={worker.robot_id}: {msg}")
        _raise_alarm(worker, msg)
    if msg:
        worker.warning = msg
    elif worker.warning and (departed and (still_since is None or now - still_since < 2)):
        worker.warning = None  # 다시 움직임


def _raise_alarm(worker: _Worker, msg: str, code: str = "DISPATCH_STALL") -> None:
    """관제 알람 로그 1건 (실패해도 무시)."""
    try:
        from app.crud.alarm_log import create_alarm_log
        from app.schemas.alarm_log import AlarmLogCreate
        robot = _load_robot(worker.robot_id)
        db = SessionLocal()
        try:
            create_alarm_log(db, AlarmLogCreate(
                error_code=code, error_type="dispatch", severity="warning",
                message=msg[:500], source="dispatch",
                robot_sn=getattr(robot, "serial_number", None) or getattr(robot, "name", None),
            ))
        finally:
            db.close()
    except Exception as e:
        logger.debug(f"[dispatch] 알람 기록 실패(무시): {e}")


# ── 작업 중 배터리 감시 (2026-12-01) — 호출 시엔 min_battery(기본 20%) 미만을 빼고 배정하지만
#    작업 도중 떨어지는 건 알 길이 없었음. 경고만 띄우고 자동 복귀는 안 함(렉을 든 채 갑자기 떠나면 위험).
LOW_BATTERY_PCT = 15
BATTERY_CHECK_SEC = 60


def _battery_watch(worker: _Worker) -> None:
    from app.robot_api.robot_live_service import _collect_ws_topics
    while _get_worker(worker.robot_id) is worker and not worker.end_flag:
        try:
            data, _ = _collect_ws_topics(worker.robot_ip, ["/battery_state"], timeout_sec=5)
            p = (data.get("/battery_state") or {}).get("percentage")
            if isinstance(p, (int, float)):
                pct = p * 100 if p <= 1 else p
                if pct < LOW_BATTERY_PCT:
                    msg = f"배터리 부족 ({int(pct)}%) — 지금 작업을 마치고 [충전소로 복귀]를 눌러 주세요"
                    if worker.battery_warning is None:
                        logger.warning(f"[dispatch] 배터리 부족 — robot={worker.robot_id} {pct:.0f}%")
                        _raise_alarm(worker, msg, code="DISPATCH_BATT")
                    worker.battery_warning = msg
                elif pct >= LOW_BATTERY_PCT + 3:
                    worker.battery_warning = None
        except Exception as e:
            logger.debug(f"[dispatch] 배터리 확인 실패(무시): {e}")
        for _ in range(BATTERY_CHECK_SEC):
            if _get_worker(worker.robot_id) is not worker or worker.end_flag:
                return
            time.sleep(1)


def _robot_label(robot_id: int) -> str:
    r = _load_robot(robot_id)
    return (r.name if r and r.name else str(robot_id))


def _traffic_start(worker: _Worker) -> Optional[int]:
    """교통 정리용 출발 포인트 — 차지 중인 포인트 → 세션 현재 위치 → (호출 직후) 충전소."""
    n = traffic.held_node(worker.robot_id)
    if n is not None:
        return n
    cur = _session_current_poi(worker.session_id)
    if cur:
        return cur
    robot = _load_robot(worker.robot_id)
    return robot.charging_id if robot else None


def _traffic_progress_watch(worker: _Worker, path: list) -> None:
    """(2026-12-04) 이동 중 위치를 보고 이미 지나간 포인트를 바로 해제 — 이 경로 예약이 끝나면(도착·정지) 종료."""
    from websocket import create_connection, WebSocketTimeoutException
    ws = None
    deadline = time.time() + 30 * 60
    while time.time() < deadline and traffic.current_path(worker.robot_id) is path:
        try:
            if ws is None:
                ws = create_connection(f"ws://{worker.robot_ip}:{jack_service.ROBOT_PORT}/ws/v2/topics", timeout=5)
                ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
                ws.settimeout(1.0)
            m = json.loads(ws.recv())
            if m.get("topic") == "/tracked_pose" and m.get("pos"):
                traffic.progress(worker.robot_id, path, float(m["pos"][0]), float(m["pos"][1]))
        except WebSocketTimeoutException:
            continue   # 멈춰 있으면 포즈가 안 옴 — 연결은 유지
        except Exception:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
                ws = None
            time.sleep(1)
    if ws is not None:
        try:
            ws.close()
        except Exception:
            pass


# (2026-12-04) 경로 전체를 이동 명령 하나로 — AutoXing standard 이동 + route_coordinates("x1, y1, x2, y2, ...")
# 로 주면 로봇이 그 경로를 따라 한 번에 간다. 경유지마다 목표점을 따로 주던 방식은 경유지마다 감속·지나침
# (J7 을 지나 J8 아래까지 갔다 되돌아옴)·후진이 생겼음. ROUTE_MOVE=0 이면 예전 경유 방식.
ROUTE_MOVE_ENABLED = os.environ.get("ROUTE_MOVE", "1") != "0"
# 경로를 따라가다 장애물을 피해 벗어날 수 있는 거리. 0 = 경로를 최대한 그대로 따르고 장애물 앞에선 멈춰 기다림.
# 0.5 로 주니 경로를 무시하고 두 줄 사이를 대각선으로 가로질러 J2 로 직행(12/04, J3 의 tp 옆 0.8m 스침) → 0.
ROUTE_DETOUR_M = float(os.environ.get("ROUTE_DETOUR_M", "0"))


def _route_extra(coords: list) -> dict:
    return {
        "route_coordinates": ", ".join(f"{x:.3f}, {y:.3f}" for x, y in coords),
        "detour_tolerance": ROUTE_DETOUR_M,
    }


def _traffic_route(worker: _Worker, goal_id: int, should_stop) -> Optional[dict]:
    """(2026-12-04) 교통 정리 — 경로 예약(필요하면 대기) 후 출발 준비.
    반환: {"path", "last", "extra"} — extra 는 목적지 이동 명령에 붙일 route_coordinates (경로 한 번에).
          (예전 방식 ROUTE_MOVE=0 이면 경유 포인트까지 이동한 뒤 반환, extra 없음)
          None — 취소·종료·경유 이동 실패."""
    start = _traffic_start(worker)
    route = traffic.plan(
        worker.robot_id, start, goal_id,
        should_stop=should_stop,
        on_wait=lambda m: setattr(worker, "warning", m),
        robot_name=_robot_label,
    )
    if route is None:
        return None
    last = start
    if route["path"]:
        safe_thread(target=_traffic_progress_watch, args=(worker, route["path"]),
                    name=f"traffic-progress-{worker.robot_id}").start()
        if ROUTE_MOVE_ENABLED:
            # 출발 전 제자리 회전은 하지 않음 — inplace_rotate 명령을 줘도 돌지 않고 0.7m 직진 후 8초 허비(12/04)
            return {"path": route["path"], "last": last, "extra": _route_extra(route["coords"])}
        nxt = route["coords"][1] if len(route["coords"]) > 1 else (route["goal"]["x"], route["goal"]["y"])
        _face_toward(worker, nxt[0], nxt[1])
    for st in route["stops"]:
        jack_service.update_job_status(worker.robot_ip, message=f"이동 중: 경유 {st['name']}")
        if not _pass_through(worker, st, should_stop):
            traffic.park(worker.robot_id, last)
            return None
        traffic.passed(worker.robot_id, route["path"], st["id"])
        last = st["id"]
    return {"path": route["path"], "last": last, "extra": {}}


# 경유 포인트에 이만큼 다가가면 멈추지 않고 다음 구간 명령 (새 이동 명령이 이전 것을 대체).
# 0.6m 로는 관성으로 경유 포인트를 0.8m 지나쳐 벽을 보고 멈춤(12/04 J5) → 1.0m 에서 미리 꺾는다.
PASS_RADIUS_M = 1.0
# 크게 꺾이는 경유 포인트(사다리 가로선 진입·이탈 70~90°)는 미리 꺾으면 로봇이 공간 부족으로 0.9m 후진 후 재진입
# (12/04 tr J2→J7) → 포인트까지 가서 다음 방향으로 제자리 회전(같은 명령의 도착 방향) 후 바로 출발.
SHARP_TURN_RAD = math.radians(45)
SHARP_PASS_RADIUS_M = 0.15
PASS_LEG_TIMEOUT = 180
PASS_STALL_SEC = 8        # 이동 중인데 이 시간 동안 5cm 도 안 움직이면 같은 명령을 다시 보냄 (로봇이 '이동 중'인 채 멈추는 경우)
FACE_MIN_TURN = math.radians(30)   # 60° 로는 J4(아래 향함)→J5(56°) 가 걸러져 또 아래로 0.8m 직진했음


def _read_pose(ip: str, timeout: float = 3.0):
    from websocket import create_connection
    ws = None
    try:
        ws = create_connection(f"ws://{ip}:{jack_service.ROBOT_PORT}/ws/v2/topics", timeout=timeout)
        ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
        ws.settimeout(timeout)
        end = time.time() + timeout
        while time.time() < end:
            m = json.loads(ws.recv())
            if m.get("topic") == "/tracked_pose" and m.get("pos"):
                return float(m["pos"][0]), float(m["pos"][1]), float(m.get("ori") or 0.0)
    except Exception:
        return None
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
    return None


def _face_toward(worker: _Worker, x: float, y: float) -> None:
    """(2026-12-04) 출발 전 제자리 회전 — 첫 구간 방향과 60° 넘게 어긋나 있으면 먼저 그쪽을 보게 한다.
    nav_fn 은 보고 있는 쪽으로 먼저 나가며 크게 돌아(J4 에서 J5 대신 아래로 0.8m 직진 후 회전, 11초 손해)."""
    ip = worker.robot_ip
    pose = _read_pose(ip)
    if not pose or math.dist(pose[:2], (x, y)) < 0.3:
        return
    want = math.atan2(y - pose[1], x - pose[0])
    if abs((want - pose[2] + math.pi) % (2 * math.pi) - math.pi) < FACE_MIN_TURN:
        return
    t0 = time.time()
    try:
        # properties.inplace_rotate (펌웨어 2.11+) — 직진 없이 제자리 회전만
        move_id = jack_service.create_move(ip, "standard", pose[0], pose[1], want,
                                           properties={"inplace_rotate": True})
    except RuntimeError:
        raise
    except Exception as e:
        logger.info(f"[traffic] 출발 전 회전 명령 실패(무시): {e}")
        return
    end = time.time() + 8
    while time.time() < end:
        jack_service._check_stop(ip)
        try:
            state = str(jack_service.robot_get(ip, f"/chassis/moves/{move_id}").get("state", "")).lower()
        except Exception:
            state = ""
        if state in ("succeeded", "failed", "cancelled"):
            break
        p = _read_pose(ip, timeout=1.0)
        if p and abs((want - p[2] + math.pi) % (2 * math.pi) - math.pi) < math.radians(15):
            break
        time.sleep(0.3)
    logger.info(f"[traffic] robot={worker.robot_id} 출발 전 회전 → {math.degrees(want):.0f}° "
                f"({time.time() - t0:.1f}초)")


def _pass_through(worker: _Worker, st: dict, should_stop) -> bool:
    """(2026-12-04) 경유 포인트를 멈추지 않고 지나가기 — 근처(PASS_RADIUS_M)에 오면 True 를 돌려
    호출자가 바로 다음 구간 이동을 보낸다. 실패·멈춤이면 다시 보내고, 취소·종료면 False."""
    from websocket import create_connection
    ip = worker.robot_ip
    goal = (st["x"], st["y"])
    sharp = st.get("turn", 0.0) >= SHARP_TURN_RAD
    # 크게 꺾이면 반경 안에 들어와도 바로 넘기지 않고, 그 자리에서 다음 방향으로 돌 때까지(succeeded) 기다림
    radius = SHARP_PASS_RADIUS_M if sharp else PASS_RADIUS_M
    for attempt in range(1, 21):
        jack_service._check_stop(ip)
        if should_stop():
            return False
        try:
            move_id = jack_service.create_move(ip, "standard", st["x"], st["y"], st["ori"])
        except RuntimeError:
            raise
        except Exception as e:
            logger.warning(f"[traffic] 경유 {st['name']} 이동 명령 실패 (시도 {attempt}): {e}")
            time.sleep(3)
            continue
        ws = None
        try:
            ws = create_connection(f"ws://{ip}:{jack_service.ROBOT_PORT}/ws/v2/topics", timeout=5)
            ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
            ws.settimeout(0.25)
        except Exception:
            ws = None
        deadline = time.time() + PASS_LEG_TIMEOUT
        last_state_check = 0.0
        state = ""
        anchor, anchor_t = None, time.time()
        stalled = False
        try:
            while time.time() < deadline:
                jack_service._check_stop(ip)
                if ws is not None:
                    try:
                        m = json.loads(ws.recv())
                        if m.get("topic") == "/tracked_pose" and m.get("pos"):
                            p = (float(m["pos"][0]), float(m["pos"][1]), float(m.get("ori") or 0.0))
                            if math.dist(p[:2], goal) <= radius and (
                                    not sharp
                                    or abs((st["ori"] - p[2] + math.pi) % (2 * math.pi) - math.pi) < math.radians(20)):
                                return True
                            if (anchor is None or math.dist(p[:2], anchor[:2]) >= 0.05
                                    or abs((p[2] - anchor[2] + math.pi) % (2 * math.pi) - math.pi) >= math.radians(5)):
                                anchor, anchor_t = p, time.time()
                    except Exception:
                        pass
                else:
                    time.sleep(0.25)
                if time.time() - anchor_t >= PASS_STALL_SEC:
                    if _is_remote_mode(ip):
                        worker.warning = REMOTE_MODE_MSG   # 다시 보내도 소용없음 — 자동 모드로 돌아올 때까지 대기
                        anchor_t = time.time() - PASS_STALL_SEC + 2
                        continue
                    if worker.warning == REMOTE_MODE_MSG:
                        worker.warning = None
                    stalled = True
                    break
                if time.time() - last_state_check >= 1.0:
                    last_state_check = time.time()
                    try:
                        state = str(jack_service.robot_get(ip, f"/chassis/moves/{move_id}").get("state", "")).lower()
                    except Exception:
                        state = ""
                    if state == "succeeded":
                        return True
                    if state == "cancelled":
                        return False   # [이동 취소]·강제 종료 등
                    if state == "failed":
                        break
            logger.warning(f"[traffic] 경유 {st['name']} 이동 "
                           f"{'멈춤(' + str(PASS_STALL_SEC) + '초 제자리)' if stalled else '미완료(state=' + (state or 'timeout') + ')'}"
                           f" — 다시 보냄 {attempt}")
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
        if not stalled:
            time.sleep(3)
    return False


def _move_to_poi(worker: _Worker, poi: dict) -> bool:
    """POI로 standard 이동. 목적지에서 로봇이 실제로 멈추면 램프·도착 알림을 처리한다(정착 감지, 없으면 완료 시).
    (2026-12-04) 경로 선이 있는 맵이면 교통 정리(traffic) — 다른 로봇 경로를 피해 우회하거나 빌 때까지 대기."""
    traffic_last = None
    if poi.get("id") is not None:
        tr = _traffic_route(worker, poi["id"],
                            should_stop=lambda: worker.end_flag or worker.abort_flag or worker.cancel_requested)
        if tr is None:
            return False
        traffic_last = tr["last"]
        route_extra = tr.get("extra") or {}
    else:
        route_extra = {}
    jack_service.update_job_status(worker.robot_ip, message=f"이동 중: {poi['name']}")
    worker.arrival_poi_id = None
    done = threading.Event()
    if poi.get("id") is not None:
        safe_thread(target=_watch_early_arrival, args=(worker, poi, done),
                    name=f"early-arrival-{worker.robot_id}").start()
    try:
        result = jack_service.safe_move(
            worker.robot_ip,
            "standard",
            poi["x"], poi["y"], poi["ori"],
            **route_extra,
        )
    finally:
        done.set()
        worker.warning = None
    ok = str(result.get("state", "")).lower() == "succeeded"
    if ok:
        worker.cancel_requested = False  # 취소가 도착과 엇갈린 경우 — 다음 이동에 남지 않게
        if poi.get("id") is not None:
            traffic.park(worker.robot_id, poi["id"])
    elif traffic_last is not None:
        traffic.park(worker.robot_id, traffic_last)  # 마지막으로 닿은 포인트 기준으로 둔다
    return ok


def _lamp_arrive(worker: _Worker, poi_id: int) -> None:
    """도착 — 그 POI에 연결된 램프(경광등+부저) ON."""
    _lamp_leave(worker)
    worker.lit_poi_id = poi_id
    lamp_service.on_arrival(poi_id)


def _lamp_arrive_once(worker: _Worker, poi_id: int) -> None:
    """이번 이동에서 아직 도착 처리를 안 했을 때만 램프 ON — 조기 도착 후 [도착 확인]으로 끈 램프를
    'succeeded' 시점에 다시 켜지 않도록."""
    if worker.arrival_poi_id == poi_id:
        return
    worker.arrival_poi_id = poi_id
    _lamp_arrive(worker, poi_id)


def _lamp_leave(worker: _Worker) -> None:
    """출발/종료 — 도착 때 켠 램프 OFF. 켠 게 없으면 아무것도 안 함."""
    if worker.lit_poi_id is not None:
        lamp_service.on_departure(worker.lit_poi_id)
        worker.lit_poi_id = None


def _jack_up_step(worker: _Worker, label: str = "잭 업") -> None:
    """잭 업 + 안정화 대기 — with_rack 무관 항상 동작 (렉 없는 모드여도 잭은 올림)."""
    jack_service.update_job_status(worker.robot_ip, message=label)
    try:
        jack_service.jack_up(worker.robot_ip)
    except Exception as e:
        logger.warning(f"[dispatch] jack_up 실패: {e}")
    time.sleep(JACK_SETTLE_SEC)


def _jack_down_step(worker: _Worker, label: str = "잭 다운") -> None:
    """잭 다운 + 안정화 대기 — with_rack 무관 항상 동작."""
    jack_service.update_job_status(worker.robot_ip, message=label)
    try:
        jack_service.jack_down(worker.robot_ip)
    except Exception as e:
        logger.warning(f"[dispatch] jack_down 실패: {e}")
    time.sleep(JACK_SETTLE_SEC)


def _return_to_standby_and_park(worker: _Worker) -> None:
    """종료 시퀀스:
      - 서빙(use_jack=False) : 잭/대기장소 없이 바로 충전소
      - 리프팅 + 렉  : 잭 든 채 standby 이동 → 잭다운(렉 반납) → 충전소 도킹
      - 리프팅 + 렉없이 : 잭 동작 없이 바로 충전소 도킹
    """
    robot = _load_robot(worker.robot_id)
    if not robot:
        return

    if not worker.use_jack:
        # 서빙 로봇 : 잭 없음, 대기장소 경유 없이 바로 충전소
        logger.info(f"[dispatch] {worker.robot_ip} 서빙 로봇 — 잭/대기장소 생략, 바로 충전소")
    elif worker.with_rack:
        # 도착 상태에서 잭을 든 채로 대기장소까지 운반 (잭업 불필요 — 작업 내내 들고 있음)
        standby = jack_service._get_standby_poi(area_id=worker.area_id, robot_ip=worker.robot_ip)
        if standby:
            jack_service.update_job_status(worker.robot_ip, message="복귀 중: 대기장소")
            jack_service.safe_move(
                worker.robot_ip,
                "standard",
                standby["x"], standby["y"], standby["ori"],
            )

        # standby에 도착 후 잭 다운 (렉 반납) — 작업 전체에서 유일한 잭다운
        _jack_down_step(worker, label="잭 다운 — 대기장소 반납")
    else:
        # 리프팅 + 렉없이 : 잭을 올린 적이 없으므로 잭다운·대기 없이 바로 충전소로
        logger.info(f"[dispatch] {worker.robot_ip} 렉 없이 모드 — 잭/standby 생략, 바로 충전소")

    # (2026-12-01) 충전소 진입 시 잭은 무조건 내려가 있어야 함 — 렉 없이 모드에서도 수동으로 잭을 올렸을 수 있음.
    # 이미 내려가 있으면 상태만 읽고 바로 진행(지연 없음).
    if worker.use_jack:
        jack_service.ensure_jack_down(worker.robot_ip)

    # 충전소 도킹 (선택) — 2단계: 사전 접근 POI("<name>-1") → charge
    charging = _load_charging_poi(robot)
    if charging and not worker.with_rack:
        # (2026-12-04) 교통 정리 — 충전소까지 선을 따라 다른 로봇을 피해 경유 포인트로 이동(필요하면 대기).
        # 복귀 중엔 end_flag 가 켜져 있으므로 강제 정리(abort)만 대기 중단 조건.
        tr = _traffic_route(worker, charging["id"], should_stop=lambda: worker.abort_flag)
        charge_route_extra = (tr or {}).get("extra") or {}
    else:
        charge_route_extra = {}
    if charging:
        cx, cy, cori = charging["x"], charging["y"], charging["ori"]
        approach = _find_charge_approach_poi(worker.area_id, charging["name"])
        if approach:
            charge_route_extra = {}  # 경로 끝(충전소)과 사전 접근 위치가 다름 — 경로 없이

        # 1단계: 사전 접근 (best-effort — 실패해도 charge 단계로 진행)
        sx, sy, sori = (approach["x"], approach["y"], approach["ori"]) if approach else (cx, cy, cori)
        label = f"사전 접근({approach['name']})" if approach else "충전소 사전 접근"
        jack_service.update_job_status(worker.robot_ip, message=label)
        try:
            jack_service.safe_move(
                worker.robot_ip, "standard", sx, sy, sori,
                max_attempts=12, timeout=60,
                **charge_route_extra,
            )
        except Exception as e:
            logger.warning(f"[dispatch] {label} 실패(무시): {e}")
        time.sleep(2)

        # 2단계: 도킹
        jack_service.update_job_status(worker.robot_ip, message="충전소 도킹 중")
        try:
            jack_service.safe_move(
                worker.robot_ip,
                "charge",
                cx, cy, cori,
                charge_retry_count=5,
            )
        except Exception as e:
            logger.warning(f"[dispatch] 충전소 도킹 실패: {e}")


# ── 워커 메인 루프 ─────────────────────────────────────────────


def _worker_loop(worker: _Worker, *, skip_pickup: bool = False) -> None:
    """로봇 1대의 인터랙티브 배차 전 생명주기.

    skip_pickup=True: 서버 재시작 복구 — 이미 잭 들고 도착해 있으므로 픽업 단계 스킵.
    worker.with_rack=False: 렉 없이 운영 — standby 픽업(align_with_rack)·잭 동작 모두 건너뛰고 바로 출발,
                           종료 시에도 잭다운 없이 바로 충전소.
    """
    try:
        jack_service._running_robot_id_by_ip[worker.robot_ip] = worker.robot_id
        safe_thread(target=_battery_watch, args=(worker,), name=f"battery-{worker.robot_id}").start()
        jack_service._stop_flags[worker.robot_ip] = False
        jack_service._paused_flags[worker.robot_ip] = False

        db = SessionLocal()
        try:
            session = db.query(DispatchSession).filter(DispatchSession.id == worker.session_id).first()
            if not session:
                logger.error(f"[dispatch] session {worker.session_id} not found")
                return
            first_target_id = session.target_poi_id
            recovered_poi_id = session.current_poi_id
        finally:
            db.close()

        # 재시작 복구 — 이미 그 위치에 서 있음. 램프는 새로 켜지 않고 실제 상태만 이어받는다
        # ([도착 확인]으로 끈 램프가 재시작마다 다시 울리지 않도록; 켜져 있으면 떠날 때 끔)
        if skip_pickup and recovered_poi_id:
            traffic.park(worker.robot_id, recovered_poi_id)
            worker.arrival_poi_id = recovered_poi_id
            try:
                if lamp_service.adopt_lit(recovered_poi_id):
                    worker.lit_poi_id = recovered_poi_id
            except Exception as e:
                logger.warning(f"[dispatch] 복구 램프 상태 확인 실패(무시): {e}")

        # 1) 픽업 단계
        if not skip_pickup:
            if not worker.use_jack:
                # 서빙 로봇 : 잭/픽업 없음 — 바로 첫 POI로 이동
                pass
            elif worker.with_rack:
                # 리프팅 + 렉 : standby에서 align_with_rack + jack_up
                _set_db_status(worker.session_id, "picking_up")
                ok = _pickup_at_standby(worker)
                if not ok:
                    _set_db_status(worker.session_id, "failed", error="픽업 실패")
                    return
            else:
                # 리프팅 + 렉 없이 : 잭 동작 없이 바로 출발 (2026-10-23 — 출발 전 잭업+8초 대기 제거).
                # 잭만 올리고 대기를 빼면 로봇이 잭 동작 중 이동 명령을 400 으로 거부해 5초 재시도가
                # 생기므로, 렉이 없을 땐 잭 자체를 올리지 않는다.
                pass

        # 2) 첫 POI 이동 — 재시작 복구일 땐 스킵 (이미 도착 가정)
        if not skip_pickup:
            if first_target_id is None:
                _set_db_status(worker.session_id, "failed", error="first_poi_id 없음")
                return
            poi = _load_poi(first_target_id)
            if not poi:
                _set_db_status(worker.session_id, "failed", error="first POI 조회 실패")
                return
            _set_db_status(worker.session_id, "moving")
            ok = _move_to_poi(worker, poi)
            if not ok and worker.cancel_requested:
                # 호출 중 [이동 취소] — 출발지가 충전소이므로 그대로 종료 시퀀스(충전소 복귀)로
                worker.cancel_requested = False
                logger.info(f"[dispatch] 호출 이동 취소 — robot={worker.robot_id} 충전소로 복귀")
                _set_target_poi(worker.session_id, None)
                worker.end_flag = True
            elif not ok:
                _set_db_status(worker.session_id, "failed", error="첫 POI 이동 실패")
                return
            else:
                _set_current_poi(worker.session_id, first_target_id)
                _on_arrived_jack(worker)
                _lamp_arrive_once(worker, first_target_id)
                # 도착 — 잭을 든 채로 작업 대기 (잭 사이클 없음: 픽업 시 1회만 업)
                _set_db_status(worker.session_id, "awaiting_next")
                jack_service.update_job_status(worker.robot_ip, message=f"{poi['name']} 도착 — 작업 대기")

        # 3) 메인 루프 — 경유지 등록(awaiting_next) → 경유지 순회(moving/awaiting_confirm)
        while True:
            # === 경유지 등록 + 출발 대기 (호출 위치 도착 직후, 콘솔이 경로 등록) ===
            # 지나간 출발 신호/경로가 남아 있으면 이번 대기를 즉시 통과해
            # 의도치 않은 경로로 출발한다. 상태를 열기 전에 비운다.
            if worker.route_extend and worker.pending_route:
                # 마지막 경유지에서 콘솔이 경유지를 추가함 — 등록 대기 없이 바로 이어서 출발
                worker.route_extend = False
                worker.next_event.clear()
            else:
                worker.route_extend = False
                worker.next_event.clear()
                worker.pending_route = None
                if worker.end_flag:
                    if _continue_to_reservation_on_end(worker):
                        continue  # 충전소 대신 예약 위치로 이어서 — 거기서 다음 지시 대기
                    break

                _set_db_status(worker.session_id, "awaiting_next")
                jack_service.update_job_status(worker.robot_ip, message="경유지 등록 대기 중")

                worker.next_event.wait()
                worker.next_event.clear()
            if worker.end_flag:
                if _continue_to_reservation_on_end(worker):
                    continue
                break

            route = worker.pending_route
            confirm_each = worker.route_confirm
            worker.pending_route = None
            if not route:
                continue  # 잘못 깨움 — 다시 대기

            # === 경유지를 순서대로 진행 (각 도착마다 로봇 태블릿 [확인] 대기) ===
            aborted = False
            move_failed = False
            for idx, next_id in enumerate(route):
                poi = _load_poi(next_id)
                if not poi:
                    logger.warning(f"[dispatch] 경유지 POI {next_id} 조회 실패 — 건너뜀")
                    _mark_waypoint(worker.session_id, idx, "done")
                    continue

                _set_target_poi(worker.session_id, next_id)
                _mark_waypoint(worker.session_id, idx, "current")
                # 잭을 든 채로 이동 (잭 사이클 없음). 이 시점이 "출발"
                _set_db_status(worker.session_id, "moving")
                _lamp_leave(worker)
                ok = _move_to_poi(worker, poi)
                if not ok:
                    logger.warning(f"[dispatch] {poi['name']} 이동 실패")
                    if worker.end_flag:
                        aborted = True
                        break
                    if worker.cancel_requested:
                        worker.cancel_requested = False
                        _return_to_origin(worker, poi)
                        move_failed = True  # 루프 첫머리로 → 출발지(또는 멈춘 자리)에서 다음 지시 대기
                        break
                    # (2026-12-01) 실패를 '도착'으로 처리하지 않는다 — 예전엔 못 가도 도착 위치로 바꿔
                    # 출발도 안 한 로봇이 화면엔 '도착 대기'로 보였음. 출발한 위치에 그대로 두고
                    # 그 위치 태블릿에 실패를 띄워 [다시 보내기]/[충전소 복귀]를 고르게 한다.
                    _set_target_poi(worker.session_id, None)
                    _clear_waypoints(worker.session_id)
                    _set_db_status(worker.session_id, "awaiting_next",
                                   error=f"{poi['name']}(으)로 이동 실패 — 다시 보내거나 작업을 종료하세요")
                    jack_service.update_job_status(worker.robot_ip, message=f"{poi['name']} 이동 실패")
                    move_failed = True
                    break
                _set_current_poi(worker.session_id, next_id)
                _on_arrived_jack(worker)
                _clear_error(worker.session_id)
                if ok:
                    _lamp_arrive_once(worker, next_id)

                if not confirm_each:
                    # 위치별 태블릿: [확인] 없이 도착 처리 — 루프 끝에서 awaiting_next 로 돌아가
                    # 이 위치 태블릿의 다음 지시를 기다린다
                    _mark_waypoint(worker.session_id, idx, "done")
                    if worker.end_flag:
                        aborted = True
                        break
                    continue

                is_last = (idx == len(route) - 1)

                # 지나간 [확인] 신호가 남아 있으면 이번 대기를 즉시 통과해
                # 사람 확인 없이 다음 위치로 출발해 버린다(연타/재시도 시 발생).
                # 상태를 열기 전에 반드시 비운다.
                worker.confirm_event.clear()
                if worker.end_flag:
                    aborted = True
                    break

                worker.at_last_confirm = is_last
                _set_db_status(worker.session_id, "awaiting_confirm")
                label = f"{poi['name']} 도착 — 확인 대기" + (" (마지막 위치)" if is_last else "")
                jack_service.update_job_status(worker.robot_ip, message=label)

                # 로봇 부착 태블릿의 [확인] 대기 (사람이 누를 때까지)
                worker.confirm_event.wait()
                worker.confirm_event.clear()
                worker.at_last_confirm = False
                if not worker.route_extend:
                    # 경로가 추가됐으면 웨이포인트 행이 새 경로로 교체돼 있으므로 표시하지 않는다
                    _mark_waypoint(worker.session_id, idx, "done")
                if worker.end_flag:
                    aborted = True
                    break

            if worker.end_flag or aborted:
                break

            if move_failed:
                worker.route_extend = False
                continue  # 출발 위치에서 다음 지시 대기 (awaiting_next, 실패 메시지 유지)

            if worker.route_extend:
                # 마지막 경유지에서 경유지 추가 — 종료하지 않고 새 경로로 계속 (루프 첫머리에서 바로 출발)
                continue

            if not confirm_each:
                # 위치별 태블릿 흐름 — 종료하지 않고 도착 위치에서 다음 지시 대기 (루프 첫머리에서 awaiting_next)
                _clear_waypoints(worker.session_id)
                continue

            # 경유지 전체 완료 — 배터리 충분 + 대기 예약이 있으면
            # 충전소/렉 반납 없이 렉을 든 채 바로 다음 예약 장소로 이어서 진행
            cont = _take_next_reservation_if_continuable(worker)
            if cont is None:
                break  # 이어받을 예약 없음(또는 배터리 부족) → 종료 시퀀스로
            cont_poi, cont_res_id = cont

            poi = _load_poi(cont_poi)
            if not poi:
                logger.warning(f"[dispatch] 이어받기 POI {cont_poi} 조회 실패 — 예약 복구 후 종료")
                _mark_reservation(cont_res_id, "waiting")  # 선점 롤백
                break
            logger.info(f"[dispatch] 예약 이어받기 — robot={worker.robot_id} → poi={cont_poi} "
                        f"(충전소/렉반납 생략)")
            _clear_waypoints(worker.session_id)
            _set_target_poi(worker.session_id, cont_poi)
            _set_db_status(worker.session_id, "moving")
            jack_service.update_job_status(worker.robot_ip, message=f"이어서 작업 — {poi['name']}로 이동")
            _lamp_leave(worker)
            ok = _move_to_poi(worker, poi)
            if not ok:
                # 이동 실패 — 예약을 되돌려 다른 로봇/다음 기회에 처리되게 하고 종료 시퀀스로
                logger.warning("[dispatch] 이어받기 이동 실패 — 예약 복구 후 종료 시퀀스로 전환")
                _mark_reservation(cont_res_id, "waiting")
                break
            _set_current_poi(worker.session_id, cont_poi)
            _on_arrived_jack(worker)
            _lamp_arrive_once(worker, cont_poi)
            _set_db_status(worker.session_id, "awaiting_next")
            jack_service.update_job_status(worker.robot_ip, message=f"{poi['name']} 도착 — 경유지 등록 대기")
            continue  # 메인 루프 재진입 (새 경유지 등록 대기)

        # 4) 종료 시퀀스 — 어느 쪽이든 현재 위치를 떠나므로 램프 OFF
        _lamp_leave(worker)
        if worker.abort_flag:
            # 강제 정리 — 로봇 이동/잭 동작 없이 세션만 종료 (물리 위치·잭 상태 그대로).
            # 로봇을 충전소로 보내려면 원격제어의 '충전소 복귀'를 별도로 사용한다.
            logger.info(f"[dispatch] 강제 정리 — robot={worker.robot_id} 세션 종료(이동 없음)")
            _clear_waypoints(worker.session_id)
            _set_db_status(worker.session_id, worker.abort_status, error=worker.abort_note)
        else:
            # 중간 종료로 남은 경유지가 있으면 점유가 계속 잡히므로 비운다
            _clear_waypoints(worker.session_id)
            _set_db_status(worker.session_id, "returning")
            _set_target_poi(worker.session_id, None)
            jack_service.update_job_status(worker.robot_ip, message="작업 종료 — 복귀 시퀀스 시작")
            _return_to_standby_and_park(worker)
            _set_db_status(worker.session_id, "completed")
            jack_service.update_job_status(worker.robot_ip, message="작업 완료")

    except Exception as e:
        if worker.abort_flag:
            # 강제 종료로 이동이 중단됨 (stop_robot_job → RuntimeError) — 정상적인 강제 정리로 마감
            logger.info(f"[dispatch] 강제 정리(이동 중단) — robot={worker.robot_id}")
            _clear_waypoints(worker.session_id)
            _set_target_poi(worker.session_id, None)
            _set_db_status(worker.session_id, worker.abort_status, error=worker.abort_note)
        else:
            logger.exception(f"[dispatch] 워커 예외 — robot_id={worker.robot_id}")
            _set_db_status(worker.session_id, "failed", error=str(e))
    finally:
        worker.warning = None
        _lamp_leave(worker)  # 예외/실패로 끝나도 램프가 켜진 채 남지 않게
        jack_service._running_robot_id_by_ip.pop(worker.robot_ip, None)
        traffic.release(worker.robot_id)
        try:
            from app.services.zone_lock import release_all_by_robot as _release_zones
            _release_zones(worker.robot_id)
        except Exception:
            pass
        _remove_worker(worker.robot_id)
        # 이 로봇이 가용해졌으니 대기 중 예약이 있으면 FIFO로 자동 호출
        try:
            try_fulfill_reservations()
        except Exception:
            logger.exception("[dispatch] 종료 후 예약 자동 처리 실패")


# ── DB 상태 갱신 헬퍼 ─────────────────────────────────────────


def _set_db_status(session_id: int, status: str, *, error: Optional[str] = None) -> None:
    db = SessionLocal()
    try:
        dispatch_crud.update_status(db, session_id, status, error=error)
    finally:
        db.close()


def _clear_error(session_id: int) -> None:
    """정상 도착 — 이전 이동 실패 메시지를 지운다."""
    db = SessionLocal()
    try:
        s = db.query(DispatchSession).filter(DispatchSession.id == session_id).first()
        if s and s.last_error:
            s.last_error = None
            db.commit()
    finally:
        db.close()


def _set_target_poi(session_id: int, poi_id: Optional[int]) -> None:
    db = SessionLocal()
    try:
        dispatch_crud.set_target(db, session_id, poi_id)
    finally:
        db.close()


def _set_current_poi(session_id: int, poi_id: int) -> None:
    db = SessionLocal()
    try:
        dispatch_crud.set_current(db, session_id, poi_id)
    finally:
        db.close()


def _set_route_waypoints(session_id: int, poi_ids: list[int]) -> None:
    db = SessionLocal()
    try:
        dispatch_crud.set_route_waypoints(db, session_id, poi_ids)
    finally:
        db.close()


def _mark_waypoint(session_id: int, seq: int, status: str) -> None:
    db = SessionLocal()
    try:
        dispatch_crud.mark_waypoint(db, session_id, seq, status)
    finally:
        db.close()


def _clear_waypoints(session_id: int) -> None:
    db = SessionLocal()
    try:
        dispatch_crud.clear_route_waypoints(db, session_id)
    finally:
        db.close()


def _take_next_reservation_if_continuable(worker: "_Worker") -> Optional[tuple[int, int]]:
    """작업 종료 시점에 '충전소 안 가고 이어서' 가능한지 판단.

    조건: 종료 명령 없음 + 현재 배터리 >= robot.min_battery + 점유되지 않은 대기 예약 존재.
    만족하면 그 예약을 선점(fulfilled)하고 (poi_id, reservation_id) 반환, 아니면 None.
    호출자는 실제 이동에 실패하면 reservation_id 를 'waiting' 으로 되돌려야 한다.
    (잭/렉은 든 상태 그대로 유지 — 반납·충전소 생략)
    """
    if worker.end_flag:
        return None

    # 배터리 체크
    db = SessionLocal()
    try:
        robot = db.query(Robot).filter(Robot.id == worker.robot_id).first()
        if not robot:
            return None
        stat = db.query(RobotStatus).filter(RobotStatus.robot_id == worker.robot_id).first()
        battery = stat.battery_level if (stat and stat.battery_level is not None) else None
        min_batt = robot.min_battery if robot.min_battery is not None else 20
    finally:
        db.close()

    # 배터리 정보가 '있고' 기준 미만일 때만 충전 우선. 정보가 없으면(None) 이어받기 허용
    # (find_available_robot 의 배정 정책과 일관 — 모르면 진행).
    if battery is not None and battery < min_batt:
        logger.info(f"[dispatch] 이어받기 보류 — robot={worker.robot_id} 배터리 {battery}% < {min_batt}% → 충전 먼저")
        return None

    # 예약 소비 (try_fulfill_reservations 와 직렬화)
    with _reservation_lock:
        db = SessionLocal()
        try:
            reservations = dispatch_crud.list_waiting_reservations(db)
            if not reservations:
                logger.info(f"[dispatch] 이어받기 없음 — robot={worker.robot_id} 대기 예약 0 (battery={battery})")
                return None

            # 점유된 POI(다른 로봇이 가 있거나 경유지로 잡아둔 곳)는 건너뜀.
            # 단 내 현재 위치는 곧 떠나므로 제외한다.
            occupied = dispatch_crud.occupied_poi_ids(db)
            own = db.query(DispatchSession).filter(DispatchSession.id == worker.session_id).first()
            if own and own.current_poi_id:
                occupied.discard(own.current_poi_id)

            res = next((r for r in reservations if r.poi_id not in occupied), None)
            if not res:
                logger.info(f"[dispatch] 이어받기 없음 — robot={worker.robot_id} 대기 예약이 모두 점유 중")
                return None

            dispatch_crud.mark_reservation(db, res.id, "fulfilled")
            logger.info(f"[dispatch] 이어받기 — robot={worker.robot_id} battery={battery} min={min_batt} → poi={res.poi_id}")
            return res.poi_id, res.id
        finally:
            db.close()


def _peek_continuable_reservation(worker: "_Worker") -> Optional[tuple]:
    """[충전소로 복귀]를 눌렀을 때 충전소 대신 갈 수 있는 대기 예약 (선점하지 않고 보기만).
    반환 (poi_id, poi_name) 또는 None. 조건: 배터리 경고 없음·기준 이상, 렉 모드 일치, 점유 안 된 예약."""
    if worker.battery_warning:
        return None
    db = SessionLocal()
    try:
        robot = db.query(Robot).filter(Robot.id == worker.robot_id).first()
        stat = db.query(RobotStatus).filter(RobotStatus.robot_id == worker.robot_id).first()
        battery = stat.battery_level if (stat and stat.battery_level is not None) else None
        min_batt = (robot.min_battery if robot and robot.min_battery is not None else 20)
        if battery is not None and battery < min_batt:
            return None
        occupied = dispatch_crud.occupied_poi_ids(db)
        own = db.query(DispatchSession).filter(DispatchSession.id == worker.session_id).first()
        if own and own.current_poi_id:
            occupied.discard(own.current_poi_id)
        for r in dispatch_crud.list_waiting_reservations(db):
            if r.poi_id in occupied or bool(r.with_rack) != bool(worker.with_rack):
                continue
            p = db.query(MapPOI).filter(MapPOI.id == r.poi_id).first()
            return (r.poi_id, p.name if p else str(r.poi_id))
        return None
    finally:
        db.close()


def _continue_to_reservation_on_end(worker: "_Worker") -> bool:
    """(2026-12-01) 위치별 태블릿 [충전소로 복귀] — 기다리는 예약이 있고 배터리가 충분하면
    충전소에 들어갔다 나오지 않고 바로 예약 위치로 간다. 이어갔으면 True(작업 계속), 아니면 False(충전소로)."""
    if worker.abort_flag or not worker.end_by_user or worker.cancel_requested:
        return False
    peek = _peek_continuable_reservation(worker)
    if not peek:
        return False
    worker.end_flag = False  # 이어받기 함수가 '종료 명령 없음'을 조건으로 봄
    cont = _take_next_reservation_if_continuable(worker)
    if cont is None or cont[0] != peek[0]:
        if cont is not None:
            _mark_reservation(cont[1], "waiting")  # 다른 예약이 잡히면 되돌림 (렉 모드 불일치 등)
        worker.end_flag = True
        return False
    poi_id, res_id = cont
    poi = _load_poi(poi_id)
    if not poi:
        _mark_reservation(res_id, "waiting")
        worker.end_flag = True
        return False
    logger.info(f"[dispatch] 충전소 복귀 대신 예약 위치로 — robot={worker.robot_id} → {poi['name']}")
    worker.end_by_user = False
    _clear_waypoints(worker.session_id)
    _set_target_poi(worker.session_id, poi_id)
    _set_db_status(worker.session_id, "moving")
    jack_service.update_job_status(worker.robot_ip, message=f"예약된 {poi['name']}로 이동 (충전소 생략)")
    _lamp_leave(worker)
    ok = _move_to_poi(worker, poi)
    if not ok:
        _mark_reservation(res_id, "waiting")  # 다른 로봇/다음 기회에
        _set_target_poi(worker.session_id, None)
        worker.cancel_requested = False
        worker.end_flag = True  # 이동 실패·취소 → 원래 의도대로 충전소로
        return False
    _set_current_poi(worker.session_id, poi_id)
    _on_arrived_jack(worker)
    _clear_error(worker.session_id)
    _lamp_arrive_once(worker, poi_id)
    return True


def reservation_preview(robot_id: int) -> Optional[str]:
    """[충전소로 복귀]를 누르면 충전소 대신 갈 예약 위치 이름 (태블릿 안내용). 없으면 None."""
    worker = _get_worker(robot_id)
    if not worker or worker.abort_flag:
        return None
    peek = _peek_continuable_reservation(worker)
    return peek[1] if peek else None


# ── 외부 API ──────────────────────────────────────────────────


def start_session(robot_id: int, first_poi_id: int, with_rack: bool = True) -> tuple[bool, str]:
    """세션 시작. 이미 활성(또는 예약 중)인 워커가 있으면 거부.

    with_rack=False 면 standby 픽업 단계를 건너뛰고 바로 first_poi로 이동.
    동시 호출이 같은 로봇을 중복 배정하지 못하도록 워커 슬롯을 _workers_lock 안에서
    원자적으로 예약(thread=None 상태로 등록)한 뒤 DB 세션 생성/스레드 기동을 진행한다.
    """
    robot = _load_robot(robot_id)
    if not robot or not robot.ip_address:
        return False, "로봇 정보 없음 또는 IP 미설정"
    if not robot.is_active:
        return False, "비활성 로봇"

    poi = _load_poi(first_poi_id)
    if not poi:
        return False, "첫 작업 POI 조회 실패"

    # 서빙 로봇은 잭 동작 없음 + 렉 개념 무의미
    use_jack = (robot.robot_type != "serving")
    eff_with_rack = with_rack if use_jack else False

    worker = _Worker(
        robot_id=robot_id,
        session_id=0,  # DB 세션 생성 후 채움
        robot_ip=robot.ip_address,
        area_id=int(robot.area_id) if robot.area_id else None,
        with_rack=eff_with_rack,
        use_jack=use_jack,
    )

    # ── 원자적 슬롯 예약: 확인과 등록 사이의 틈(TOCTOU)을 제거 ──
    with _workers_lock:
        existing = _workers.get(robot_id)
        if existing is not None and (existing.thread is None or existing.thread.is_alive()):
            return False, "이미 진행 중인 배차가 있습니다"
        _workers[robot_id] = worker  # thread=None 상태로 슬롯 점유(예약)

    # ── 예약 확보 후 DB 세션 생성 + 워커 스레드 기동 ──
    try:
        db = SessionLocal()
        try:
            session = dispatch_crud.create_session(db, robot_id, first_poi_id, with_rack=with_rack)
            worker.session_id = session.id
        finally:
            db.close()
    except Exception as e:
        _remove_worker(robot_id)  # 예약 롤백
        logger.exception("[dispatch] 세션 생성 실패")
        return False, f"세션 생성 실패: {e}"

    t = safe_thread(target=_worker_loop, args=(worker,), name=f"dispatch-{robot_id}")
    worker.thread = t
    t.start()
    return True, "ok"


def send_route(robot_id: int, poi_ids: list[int], *, confirm_each: bool = True) -> tuple[bool, str]:
    """호출 위치에 도착(awaiting_next)한 로봇에 경유지 경로를 등록하고 출발시킨다.

    confirm_each=True (콘솔): poi_ids 순서대로 이동하며, 각 위치 도착 후 로봇 태블릿
      [확인](send_confirm)을 눌러야 다음으로 진행한다. 마지막 확인 후 자동 종료.
    confirm_each=False (위치별 태블릿 [다음]): 도착하면 awaiting_next — 도착 위치의
      태블릿이 다음 위치/종료를 지시할 때까지 대기.
    """
    worker = _get_worker(robot_id)
    if not worker:
        return False, "활성 배차 없음"
    if worker.end_flag:
        return False, "종료 진행 중 — 명령 무시"

    db = SessionLocal()
    try:
        s = db.query(DispatchSession).filter(DispatchSession.id == worker.session_id).first()
        if not s or s.status in ("returning", "completed", "failed"):
            return False, "종료/완료된 세션 — 명령 무시"
        # 콘솔 경로의 마지막 경유지 [확인] 대기 중이면 경유지 추가 허용 → 종료 대신 이어서 진행
        extend = (s.status == "awaiting_confirm" and worker.at_last_confirm and confirm_each)
        if s.status != "awaiting_next" and not extend:
            return False, f"현재 상태({s.status})에서는 경유지를 등록할 수 없습니다"
    finally:
        db.close()

    # 유효한 POI만 추림 — 중복 제거(순서 유지) + 조회 가능한 것만.
    # 연속으로 같은 위치가 들어오면 제자리 이동이 되므로 서비스 계층에서도 방어한다.
    valid: list[int] = []
    seen: set[int] = set()
    for pid in poi_ids:
        if pid in seen:
            continue
        if _load_poi(pid):
            seen.add(pid)
            valid.append(pid)
    if not valid:
        return False, "유효한 경유지가 없습니다"

    _set_route_waypoints(worker.session_id, valid)  # DB 영속 (로봇 태블릿 조회용)
    # 출발 상태를 동기적으로 반영 — 워커가 이벤트를 처리하기 전에 폴링이 이전 상태(awaiting_next)를
    # 보여 콘솔 UI가 롤백되는 것을 막는다. 워커는 깨어나 같은 값으로 재설정 후 실제 이동을 수행한다.
    _set_target_poi(worker.session_id, valid[0])
    _mark_waypoint(worker.session_id, 0, "current")
    _set_db_status(worker.session_id, "moving")
    worker.route_confirm = confirm_each
    worker.pending_route = valid
    if extend:
        # 워커는 마지막 경유지의 confirm_event 를 기다리는 중 — [확인]과 같이 깨워서 새 경로로 진행
        worker.route_extend = True
        worker.confirm_event.set()
    else:
        worker.next_event.set()
    return True, "ok"


def send_next(robot_id: int, next_poi_id: int) -> tuple[bool, str]:
    """위치별 태블릿 [다음] — 한 위치로 보내고, 도착하면 그 위치 태블릿의 지시를 기다린다."""
    worker = _get_worker(robot_id)
    if worker and jack_prompt_applies(worker):
        cur = _session_current_poi(worker.session_id)
        if worker.jack_busy:
            return False, "잭이 움직이는 중입니다 — 끝난 뒤 보내세요"
        if cur is not None and lamp_on(robot_id) == cur:
            return False, "먼저 [도착 확인]을 눌러 주세요"
        if cur is not None and worker.jack_answered_poi != cur:
            return False, "잭을 올릴지 먼저 선택해 주세요"
    return send_route(robot_id, [next_poi_id], confirm_each=False)


# ── 이동 취소 → 출발지로 되돌아가기 (2026-12-01) ──────────────
def _return_to_origin(worker: "_Worker", cancelled_poi: dict) -> None:
    """[이동 취소] 처리 — 로봇은 이미 멈춘 상태. 출발지(current_poi)가 비어 있으면 되돌아가고,
    다른 로봇이 쓰고 있으면 그 자리에 멈춘 채 다음 지시를 기다린다."""
    sid = worker.session_id
    origin_id = _session_current_poi(sid)
    _clear_waypoints(sid)
    _set_target_poi(sid, None)
    origin = _load_poi(origin_id) if origin_id else None
    if not origin:
        _set_db_status(sid, "awaiting_next",
                       error=f"{cancelled_poi['name']} 이동을 취소했습니다 — 로봇이 길 중간에 멈춰 있습니다")
        return
    # 다른 로봇이 출발지에 있거나 그리로 가는 중인지 (자기 세션은 제외)
    db = SessionLocal()
    try:
        from sqlalchemy import or_
        busy = db.query(DispatchSession).filter(
            DispatchSession.robot_id != worker.robot_id,
            DispatchSession.status.notin_(("completed", "failed", "returning")),
            or_(DispatchSession.target_poi_id == origin_id,
                (DispatchSession.current_poi_id == origin_id) & (DispatchSession.target_poi_id.is_(None))),
        ).first() is not None
    finally:
        db.close()
    if busy:
        logger.info(f"[dispatch] 이동 취소 — {origin['name']} 사용 중이라 되돌아가지 않음 (robot={worker.robot_id})")
        _set_db_status(sid, "awaiting_next",
                       error=f"이동 취소됨 — {origin['name']}을(를) 다른 로봇이 쓰고 있어 되돌아가지 못했습니다. "
                             f"로봇은 길 중간에 있습니다. 다른 위치를 고르거나 충전소로 보내세요")
        return
    logger.info(f"[dispatch] 이동 취소 — robot={worker.robot_id} {cancelled_poi['name']} → {origin['name']} 로 되돌아감")
    _set_target_poi(sid, origin_id)
    _set_db_status(sid, "moving")
    jack_service.update_job_status(worker.robot_ip, message=f"이동 취소 — {origin['name']}로 되돌아가는 중")
    ok = _move_to_poi(worker, origin)
    if not ok:
        worker.cancel_requested = False
        _set_target_poi(sid, None)
        _set_db_status(sid, "awaiting_next",
                       error=f"{origin['name']}로 되돌아가지 못했습니다 — 로봇이 길 중간에 멈춰 있습니다")
        return
    _set_current_poi(sid, origin_id)
    _on_arrived_jack(worker)
    _clear_error(sid)
    _lamp_arrive_once(worker, origin_id)


def cancel_move(robot_id: int) -> tuple[bool, str]:
    """진행 중인 이동 취소 — 다음 위치로 가는 중이면 출발지로 되돌아가고, 호출 중이면 충전소로 복귀."""
    worker = _get_worker(robot_id)
    if not worker:
        return False, "활성 배차 없음"
    if worker.end_flag:
        return False, "종료 진행 중입니다"
    if _session_status(worker.session_id) != "moving":
        return False, "이동 중이 아닙니다"
    if worker.cancel_requested:
        return True, "이미 취소 처리 중"
    worker.cancel_requested = True
    try:
        jack_service.cancel_current_move(worker.robot_ip)
    except Exception as e:
        worker.cancel_requested = False
        return False, f"로봇에 취소 명령을 보내지 못했습니다: {e}"
    return True, "ok"


# ── 도착 후 잭 질문 (B안, 2026-12-01) ─────────────────────────
# 위치별 태블릿 흐름: 도착 → [도착 확인](램프 끔) → "잭을 올릴까요?" [올리기]/[안 올리기] → 다음 위치 선택.
# 잭을 올린 채 다음 위치에 도착하면 무조건 먼저 내리고 다시 묻는다. 충전소 진입 전엔 항상 잭 다운(ensure_jack_down).
# 현장에서 필요 없다고 하면 환경변수 JACK_PROMPT=0 으로 끔 (질문·출발 제한 없음, 도착 시 잭 다운은 유지).
JACK_PROMPT_ENABLED = os.environ.get("JACK_PROMPT", "1") != "0"


def jack_prompt_applies(worker: "_Worker") -> bool:
    return JACK_PROMPT_ENABLED and worker.use_jack and not worker.with_rack


def _session_current_poi(session_id: int) -> Optional[int]:
    db = SessionLocal()
    try:
        s = db.query(DispatchSession).filter(DispatchSession.id == session_id).first()
        return s.current_poi_id if s else None
    finally:
        db.close()


def _on_arrived_jack(worker: "_Worker") -> None:
    """위치 도착 — 잭 질문 초기화, (렉 없이 모드) 잭이 올라가 있으면 먼저 내린다."""
    worker.jack_answered_poi = None
    if not (worker.use_jack and not worker.with_rack):
        return  # 렉 운반 중이면 잭을 든 채 대기하는 게 정상
    worker.jack_busy = True
    try:
        if jack_service.ensure_jack_down(worker.robot_ip, reason="도착 후"):
            worker.jack_is_up = False
    finally:
        worker.jack_busy = False


def jack_status(robot_id: int) -> dict:
    """태블릿 표시용 — {prompt: 질문 필요, busy: 동작 중, up: 올라감, answered_poi}"""
    w = _get_worker(robot_id)
    if not w:
        return {"prompt": False, "busy": False, "up": False, "answered_poi": None}
    return {"prompt": jack_prompt_applies(w), "busy": w.jack_busy, "up": w.jack_is_up,
            "answered_poi": w.jack_answered_poi}


def set_jack(robot_id: int, poi_id: int, up: bool) -> tuple[bool, str]:
    """위치별 태블릿의 잭 선택 — up=True 올리기 / False 안 올리기(올라가 있으면 내림). 동작은 백그라운드."""
    worker = _get_worker(robot_id)
    if not worker:
        return False, "활성 배차 없음"
    if not worker.use_jack:
        return False, "잭이 없는 로봇입니다"
    if worker.end_flag:
        return False, "종료 진행 중"
    if worker.jack_busy:
        return False, "잭이 움직이는 중입니다"
    if _session_status(worker.session_id) != "awaiting_next" or _session_current_poi(worker.session_id) != poi_id:
        return False, "이 위치에 도착해 대기 중인 로봇이 없습니다"
    if lamp_on(robot_id) == poi_id:
        return False, "먼저 [도착 확인]을 눌러 주세요"

    def _run():
        worker.jack_busy = True
        try:
            if up:
                jack_service.update_job_status(worker.robot_ip, message="잭 올리는 중")
                jack_service.jack_up(worker.robot_ip)
                deadline = time.time() + 20
                time.sleep(2)
                while time.time() < deadline:
                    p = jack_service.read_jack_progress(worker.robot_ip, timeout=2.0)
                    if p is not None and p >= 0.95:
                        break
                    time.sleep(1)
                worker.jack_is_up = True
            else:
                if jack_service.ensure_jack_down(worker.robot_ip, reason="잭 선택(내리기)"):
                    worker.jack_is_up = False
            worker.jack_answered_poi = poi_id
            logger.info(f"[dispatch] 잭 선택 — robot={robot_id} poi={poi_id} {'올림' if up else '안 올림'}")
        except Exception as e:
            logger.warning(f"[dispatch] 잭 동작 실패 robot={robot_id}: {e}")
        finally:
            worker.jack_busy = False

    worker.jack_busy = True  # 스레드 시작 전에 표시 — 바로 다음 폴링부터 '잭 동작 중'
    safe_thread(target=_run, name=f"jack-{robot_id}").start()
    return True, "ok"


def send_confirm(robot_id: int) -> tuple[bool, str]:
    """로봇 부착 태블릿의 [확인] — 다음 경유지로 진행(또는 마지막이면 종료 유도)."""
    worker = _get_worker(robot_id)
    if not worker:
        return False, "활성 배차 없음"
    if worker.end_flag:
        return False, "종료 진행 중 — 명령 무시"

    db = SessionLocal()
    try:
        s = db.query(DispatchSession).filter(DispatchSession.id == worker.session_id).first()
        if not s or s.status != "awaiting_confirm":
            return False, f"확인할 수 있는 상태가 아닙니다 ({s.status if s else 'none'})"
    finally:
        db.close()

    worker.confirm_event.set()
    return True, "ok"


def lamp_on(robot_id: int) -> Optional[int]:
    """이 로봇의 도착으로 켜진 램프가 있으면 그 POI id, 없으면 None."""
    worker = _get_worker(robot_id)
    if not worker or worker.lit_poi_id is None:
        return None
    return worker.lit_poi_id if lamp_service.is_lit(worker.lit_poi_id) else None


def move_warning(robot_id: int) -> Optional[str]:
    """이동 감시 경고(출발 안 함 / 이동 중 멈춤) — 없으면 None."""
    worker = _get_worker(robot_id)
    return worker.warning if worker else None


def battery_warning(robot_id: int) -> Optional[str]:
    """작업 중 배터리 부족 경고 — 없으면 None."""
    worker = _get_worker(robot_id)
    return worker.battery_warning if worker else None


def _session_status(session_id: int) -> Optional[str]:
    db = SessionLocal()
    try:
        s = db.query(DispatchSession).filter(DispatchSession.id == session_id).first()
        return s.status if s else None
    finally:
        db.close()


def acknowledge_arrival(robot_id: int, poi_id: Optional[int] = None) -> tuple[bool, str]:
    """로봇 태블릿 [도착 확인] — 램프(경광등+부저)만 끈다. 로봇은 그대로 대기.

    poi_id 를 주면 그 위치의 램프일 때만 끈다 — 누르는 사이 로봇이 다음 위치에 도착해
    새로 켜진 램프를 잘못 끄지 않도록.
    """
    worker = _get_worker(robot_id)
    if not worker:
        return False, "활성 배차 없음"
    if worker.lit_poi_id is None:
        return True, "켜진 램프 없음"
    if poi_id is not None and worker.lit_poi_id != poi_id:
        return False, "다른 위치의 램프입니다 — 화면을 새로고침하세요"
    logger.info(f"[dispatch] 도착 확인 — robot={robot_id} poi={worker.lit_poi_id} 램프 OFF")
    _lamp_leave(worker)
    return True, "ok"


def send_end(robot_id: int) -> tuple[bool, str]:
    worker = _get_worker(robot_id)
    if not worker:
        return False, "활성 배차 없음"
    if worker.end_flag:
        return True, "이미 종료 처리 중"
    # (2026-12-01) 충전소가 없으면 복귀 시퀀스가 아무 데도 안 가고 '완료'로 끝나 로봇이 제자리에 남았음
    # (맵 저장 때 충전소 포인트가 빠져 charging_id 가 비는 경우) → 종료를 거부하고 이유를 알린다.
    # 서빙 로봇이 아니고 렉도 없으면 충전소가 유일한 목적지.
    robot = _load_robot(robot_id)
    if robot is not None and _load_charging_poi(robot) is None:
        return False, (f"{robot.name} 의 충전소가 지정되지 않았거나 맵에서 지워져 복귀할 수 없습니다. "
                       f"RCS > 로봇 관리에서 충전소를 지정한 뒤 다시 누르세요.")
    worker.end_by_user = True
    worker.end_flag = True
    # 어느 대기 상태든 깨어나도록 두 이벤트 모두 set
    worker.next_event.set()
    worker.confirm_event.set()
    return True, "ok"


def force_clear(robot_id: int, *, status: str = "failed",
                note: Optional[str] = "작업 강제 정리") -> tuple[bool, str]:
    """실행 중인 배차 작업을 로봇 이동 없이 강제 정리.

    - 메모리 워커에 abort 신호 → 복귀(충전소) 시퀀스 없이 세션을 종료하고 워커 슬롯 해제.
      (로봇은 물리적으로 그대로 — 잭/위치 유지. 충전소로 보내려면 '충전소 복귀'를 별도로.)
    - 워커가 없으면(서버 재시작 후 유실 등) DB 활성 세션만 정리한다.
    - status/note: 남길 세션 상태 — 원격 '충전소 복귀'로 끝낸 경우 completed.
    """
    worker = _get_worker(robot_id)
    if worker:
        worker.abort_status = status
        worker.abort_note = note
        worker.abort_flag = True
        worker.end_flag = True  # 대기 루프를 깨워 종료로 진입시킴 (abort_flag 로 복귀 스킵)
        worker.next_event.set()
        worker.confirm_event.set()
        # (2026-12-01) 이동 중이면 즉시 멈춤 — 예전엔 safe_move 재시도(최대 ≈17분)가 끝나야 정리됐음
        st = _session_status(worker.session_id)
        if st in ("starting", "picking_up", "moving"):
            jack_service.stop_robot_job(worker.robot_ip)   # safe_move 재시도 루프 탈출
            try:
                jack_service.cancel_current_move(worker.robot_ip)  # 로봇의 현재 이동 취소
            except Exception as e:
                logger.warning(f"[dispatch] 강제 종료 — 이동 취소 실패(무시): {e}")
        return True, "ok"
    # 워커 없음 — DB 활성 세션만 정리
    db = SessionLocal()
    try:
        sess = dispatch_crud.get_active_session(db, robot_id)
        if not sess:
            return True, "정리할 작업 없음"
        dispatch_crud.clear_route_waypoints(db, sess.id)
        dispatch_crud.update_status(db, sess.id, status, error=note)
    finally:
        db.close()
    return True, "ok"


# ── 재시작 복구 ───────────────────────────────────────────────


def recover_on_startup() -> None:
    """서버 재시작 시 미완료 세션 복구.

    starting/picking_up/moving 상태는 로봇 실제 위치를 알 수 없으므로
    안전하게 awaiting_next로 강제 전환 후 워커 재기동 (사람이 다음 명령 결정).
    returning 상태는 로봇이 어디까지 갔는지 불명 → failed로 마감.
    """
    db = SessionLocal()
    try:
        active = dispatch_crud.list_active_sessions(db)
    finally:
        db.close()

    for session in active:
        robot = _load_robot(session.robot_id)
        if not robot or not robot.ip_address:
            _set_db_status(session.id, "failed", error="복구 시 로봇 정보 없음")
            continue

        if session.status == "returning":
            _set_db_status(session.id, "failed", error="서버 재시작 — 복귀 중 중단")
            continue

        # 그 외 상태는 awaiting_next 로 정상화하고 워커 재시작 (잭은 들고 있다고 가정 — with_rack=True인 경우)
        # 남은 경유지/이동 목표는 정리한다 (안 그러면 그 POI들이 계속 점유로 잡힘)
        _clear_waypoints(session.id)
        _set_target_poi(session.id, None)
        _set_db_status(session.id, "awaiting_next")

        # 서빙 로봇은 잭 동작 없음 — 복구 시에도 동일하게 반영해야 종료 때 잭다운을 시도하지 않음
        use_jack = (robot.robot_type != "serving")
        rec_with_rack = bool(session.with_rack) if session.with_rack is not None else True
        if not use_jack:
            rec_with_rack = False

        worker = _Worker(
            robot_id=session.robot_id,
            session_id=session.id,
            robot_ip=robot.ip_address,
            area_id=int(robot.area_id) if robot.area_id else None,
            with_rack=rec_with_rack,
            use_jack=use_jack,
        )
        t = safe_thread(target=_worker_loop, args=(worker,), kwargs={"skip_pickup": True},
                        name=f"dispatch-recover-{session.robot_id}")
        worker.thread = t
        _set_worker(worker)
        t.start()
        logger.info(f"[dispatch] 재시작 복구 — robot_id={session.robot_id} session={session.id}")

    # 복구 후, 가용 로봇이 남아있고 대기 예약이 있으면 자동 호출
    try:
        try_fulfill_reservations()
    except Exception:
        logger.exception("[dispatch] 복구 후 예약 자동 처리 실패")


# ── POI 호출 (위치별 태블릿용) ────────────────────────────────


def find_available_robot(area_id: Optional[int] = None,
                         robot_type: Optional[str] = None) -> Optional[Robot]:
    """가용 로봇 1대 선정.

    조건:
      - is_active=True, ip_address 있음
      - 같은 area_id (있을 경우)
      - 같은 robot_type (있을 경우 — 'lifting'/'serving')
      - 활성 워커 없음 (= 다른 호출에 배정 안 됨)
      - **현재 온라인** (관제와 동일한 라이브 체크 — `fetch_all_robots_live`)

    정렬: 배터리 내림차순 → robot_id 오름차순
    """
    db = SessionLocal()
    try:
        q = db.query(Robot, RobotStatus).outerjoin(RobotStatus, RobotStatus.robot_id == Robot.id) \
              .filter(Robot.is_active == True, Robot.ip_address != None)
        if area_id is not None:
            q = q.filter(Robot.area_id == str(area_id))
        if robot_type is not None:
            q = q.filter(Robot.robot_type == robot_type)
        rows = q.all()
    finally:
        db.close()

    candidates = []
    for robot, stat in rows:
        if has_active_worker(robot.id):
            continue
        battery_val = stat.battery_level if (stat and stat.battery_level is not None) else None
        if battery_val is not None:
            min_batt = robot.min_battery if robot.min_battery is not None else 20
            if battery_val < min_batt:
                continue  # 배터리 부족 — 충전 우선, 배정에서 제외
        battery = battery_val if battery_val is not None else -1
        candidates.append((battery, robot.id, robot))

    if not candidates:
        return None
    # 배터리 내림차순, 동률이면 ID 오름차순
    candidates.sort(key=lambda x: (-x[0], x[1]))

    # 라이브 ONLINE 체크 — TTL 캐시 사용 (매 요청마다 수 초 걸리는 것 방지)
    online_ips = online_ips_cached([r.ip_address for _, _, r in candidates])

    for battery, rid, robot in candidates:
        if robot.ip_address in online_ips:
            return robot
        logger.info(f"[find_available_robot] {robot.name} ({robot.ip_address}) Offline — 제외")
    return None


def get_session_at_poi(poi_id: int, statuses: tuple[str, ...] = ("awaiting_next",)) -> Optional[DispatchSession]:
    """그 POI에 도착해서 대기 중인 세션 (기본: awaiting_next)."""
    db = SessionLocal()
    try:
        return (
            db.query(DispatchSession)
            .filter(
                DispatchSession.current_poi_id == poi_id,
                DispatchSession.status.in_(statuses),
            )
            .order_by(DispatchSession.id.desc())
            .first()
        )
    finally:
        db.close()


def get_session_heading_to_poi(poi_id: int) -> Optional[DispatchSession]:
    """그 POI로 이동/준비 중인 세션."""
    db = SessionLocal()
    try:
        return (
            db.query(DispatchSession)
            .filter(
                DispatchSession.target_poi_id == poi_id,
                DispatchSession.status.in_(("starting", "picking_up", "moving")),
            )
            .order_by(DispatchSession.id.desc())
            .first()
        )
    finally:
        db.close()


def _poi_area_id(poi_id: int) -> Optional[int]:
    """POI가 속한 area_id (robot_maps.area_id 경유). 없으면 None."""
    db = SessionLocal()
    try:
        p = db.query(MapPOI).filter(MapPOI.id == poi_id).first()
        if p and p.map_id:
            from app.models.map import RobotMap
            rm = db.query(RobotMap).filter(RobotMap.id == p.map_id).first()
            if rm and rm.area_id is not None:
                return int(rm.area_id)
    finally:
        db.close()
    return None


def _assign_available_robot(poi_id: int, with_rack: bool,
                            robot_type: Optional[str] = None) -> tuple[bool, str, Optional[int]]:
    """가용 로봇 1대를 그 POI에 배정(start_session). 경쟁 시 다음 후보 재시도.

    robot_type 지정 시 그 타입('lifting'/'serving')만 배정.

    반환: (성공, 메시지, robot_id)
      - 성공: (True, "ok", robot_id)
      - 가용 로봇 없음: (False, "no_robot", None)  ← 호출자가 예약으로 전환
      - 기타 실패: (False, 메시지, None)
    """
    poi_area_id = _poi_area_id(poi_id)
    for _ in range(5):
        robot = find_available_robot(area_id=poi_area_id, robot_type=robot_type)
        if not robot:
            # 같은 area 없으면 전체에서 한번 더 시도 (필요 시)
            robot = find_available_robot(area_id=None, robot_type=robot_type)
        if not robot:
            return False, "no_robot", None

        ok, msg = start_session(robot.id, poi_id, with_rack=with_rack)
        if ok:
            return True, "ok", robot.id
        if msg == "이미 진행 중인 배차가 있습니다":
            # 다른 호출이 방금 이 로봇을 가져감 — 다음 후보 재선정
            time.sleep(0.05)
            continue
        return False, msg, None

    return False, "가용 로봇 배정 경합 — 잠시 후 다시 시도하세요", None


def call_to_poi(poi_id: int, robot_type: Optional[str] = None,
                with_rack: bool = True) -> tuple[bool, str, Optional[int], bool]:
    """그 POI로 가용 로봇 1대 배정해서 호출. 가용 로봇이 없으면 예약 생성.

    robot_type: 'lifting'/'serving' 지정 시 그 타입만. None이면 아무 타입.
    with_rack : (리프팅) True=렉 픽업 후 이동, False=렉 없이. 서빙은 무시(잭 없음).

    반환: (성공 여부, 메시지, 배정된 robot_id, 예약 여부)
      - 즉시 배차: (True, "ok", robot_id, False)
      - 예약 생성: (True, "reserved", None, True)
      - 거부:      (False, 사유, None, False)

    (2026-12-01) 같은 순간 호출이 2번 들어오면(태블릿 연타) 두 번째가 '가용 로봇 없음 → 예약'이 되어
    [충전소 복귀] 직후 로봇이 다시 불려오던 문제 → 호출을 한 번에 하나씩 처리하고,
    이미 이 위치로 오고 있거나 도착한 로봇이 있으면 새로 배정/예약하지 않고 그 로봇을 그대로 돌려준다.
    """
    with _call_lock:
        return _call_to_poi_locked(poi_id, robot_type, with_rack)


_call_lock = threading.Lock()


def _call_to_poi_locked(poi_id: int, robot_type: Optional[str], with_rack: bool):
    # 0) 이미 이 위치로 오는 중/도착한 로봇이 있으면 중복 호출 — 그대로 성공 처리
    db = SessionLocal()
    try:
        from sqlalchemy import or_
        same = (
            db.query(DispatchSession)
            .filter(
                DispatchSession.status.notin_(("completed", "failed", "returning")),
                or_(DispatchSession.target_poi_id == poi_id,
                    (DispatchSession.current_poi_id == poi_id) & (DispatchSession.status != "moving")),
            )
            .order_by(DispatchSession.id.desc())
            .first()
        )
        if same:
            logger.info(f"[dispatch] 중복 호출 무시 — poi={poi_id} 이미 robot={same.robot_id} ({same.status})")
            return True, "ok", same.robot_id, False
        if dispatch_crud.get_waiting_reservation(db, poi_id):
            return True, "reserved", None, True  # 이미 예약돼 있음 — 예약 중복 생성 안 함
        # 1) 점유 검증 — current/target 뿐 아니라 '다른 로봇의 미방문 경유지'도 거부
        occupied = dispatch_crud.occupied_poi_ids(db)
    finally:
        db.close()
    if poi_id in occupied:
        return False, "다른 로봇이 점유(또는 경유지로 예약) 중인 위치입니다", None, False

    poi = _load_poi(poi_id)
    if not poi:
        return False, "POI 조회 실패", None, False

    # 2) 가용 로봇 배정 시도
    ok, msg, robot_id = _assign_available_robot(poi_id, with_rack, robot_type=robot_type)
    if ok:
        # 이 POI에 남아있던 대기 예약이 있으면 소진 처리 (직접 배차로 충족됨)
        db = SessionLocal()
        try:
            r = dispatch_crud.get_waiting_reservation(db, poi_id)
            if r:
                dispatch_crud.mark_reservation(db, r.id, "fulfilled")
        finally:
            db.close()
        return True, "ok", robot_id, False
    if msg != "no_robot":
        return False, msg, None, False

    # 3) 가용 로봇 없음 → 예약 생성 (FIFO 대기열). 로봇이 종료되면 자동 호출됨.
    db = SessionLocal()
    try:
        dispatch_crud.create_reservation(db, poi_id, with_rack=with_rack)
    finally:
        db.close()
    return True, "reserved", None, True


# ── 예약 자동 처리 ────────────────────────────────────────────


def cancel_reservation_at_poi(poi_id: int) -> bool:
    """그 POI의 대기 중 예약을 취소. 취소된 게 있으면 True."""
    db = SessionLocal()
    try:
        return dispatch_crud.cancel_reservation(db, poi_id)
    finally:
        db.close()


def _mark_reservation(reservation_id: int, status: str) -> None:
    db = SessionLocal()
    try:
        dispatch_crud.mark_reservation(db, reservation_id, status)
    finally:
        db.close()


def try_fulfill_reservations() -> None:
    """가용 로봇이 생겼을 때 대기 중 예약을 FIFO로 자동 호출.

    - 여러 로봇이 동시에 가용해질 수 있으므로 가용 로봇이 떨어질 때까지 반복.
    - 이미 그 POI에 로봇이 도착/이동 중이면 그 예약은 소진(fulfilled) 처리.
    - 동시 호출은 _reservation_lock 으로 직렬화 (한쪽이 처리 중이면 스킵).
    """
    if not _reservation_lock.acquire(blocking=False):
        return  # 이미 다른 스레드가 처리 중 — 그쪽이 끝까지 소화함
    try:
        while True:
            db = SessionLocal()
            try:
                reservations = dispatch_crud.list_waiting_reservations(db)
                # 점유(도착/이동 중/다른 로봇의 미방문 경유지) 상태
                occupied = dispatch_crud.occupied_poi_ids(db)
            finally:
                db.close()
            if not reservations:
                return

            progressed = False
            for res in reservations:
                # 그새 그 POI가 점유되면(로봇이 이미 가 있거나 가기로 정해짐) 예약 소진 처리
                if res.poi_id in occupied:
                    _mark_reservation(res.id, "fulfilled")
                    progressed = True
                    break

                ok, msg, robot_id = _assign_available_robot(res.poi_id, bool(res.with_rack))
                if ok:
                    _mark_reservation(res.id, "fulfilled")
                    logger.info(f"[dispatch] 예약 자동 호출 — poi={res.poi_id} robot={robot_id}")
                    progressed = True
                    break
                if msg == "no_robot":
                    return  # 가용 로봇 없음 — 다음 종료 때 다시 시도
                # 기타 실패 — 그 예약은 건너뛰고 다음 예약 시도
                logger.warning(f"[dispatch] 예약 자동 호출 실패 poi={res.poi_id}: {msg}")

            if not progressed:
                return  # 처리할 수 있는 예약이 없음
    finally:
        _reservation_lock.release()
