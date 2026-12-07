"""로봇 부팅(재부팅) 후 자동 복구 모니터.

배경: 로봇 부팅 시간이 30초~1분으로 길어지면서, 부팅 중/직후에는 current-map 이
안 잡히고 SLAM 위치가 리셋된다. 로봇은 **항상 충전소에 도킹된 상태로 부팅**하므로,
로봇이 오프라인 → 온라인(부팅 완료)으로 전환되면 자동으로:
  1) current-map 을 해당 area 활성 맵으로 설정 (안 잡혀 있거나 다른 맵일 때만)
  2) 충전소(charging POI) 기준으로 위치재조정(relocalize)
을 수행한다.

안전장치:
  - 활성 배차 워커가 있는 로봇(작업 중이라 도킹 위치가 아닐 수 있음)은 제외.
  - 백그라운드 시작 시점의 상태는 기준선으로만 기록 — 이미 켜져 있던 로봇은
    건드리지 않고, 실제로 오프라인→온라인 전환이 관측된 경우에만 복구한다.
"""
import logging
import threading

logger = logging.getLogger(__name__)

POLL_SEC = 10        # 온라인 상태 점검 주기
STABILIZE_SEC = 8    # 온라인 감지 후 SLAM 안정화 대기 (부팅 직후 API 는 떠도 SLAM 준비 전일 수 있음)

_prev_online: dict[int, bool] = {}
_recovering: set[int] = set()
_lock = threading.Lock()
_stop = threading.Event()
_thread: threading.Thread | None = None


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    from app.services.thread_utils import safe_thread
    _thread = safe_thread(target=_loop, name="boot-recovery")
    _thread.start()
    logger.info("[boot_recovery] 시작 (부팅 후 맵/위치 자동 복구)")


def stop() -> None:
    _stop.set()


def _loop() -> None:
    while not _stop.is_set():
        try:
            _check_all()
        except Exception:
            logger.exception("[boot_recovery] 점검 오류")
        _stop.wait(POLL_SEC)


def _check_all() -> None:
    from app.database import SessionLocal
    from app.models.robot import Robot
    from app.services import dispatch_service

    db = SessionLocal()
    try:
        robots = db.query(Robot).filter(
            Robot.is_active == True, Robot.ip_address != None
        ).all()
        # 필요한 값만 뽑아둔다 (세션 닫은 뒤 접근 방지)
        infos = [(r.id, r.ip_address) for r in robots]
    finally:
        db.close()
    if not infos:
        return

    ips = [ip for _, ip in infos]
    try:
        online_ips = dispatch_service.online_ips_cached(ips)
    except Exception:
        return  # 라이브 체크 자체가 실패하면 이번 주기 건너뜀

    for robot_id, ip in infos:
        online = ip in online_ips
        with _lock:
            was = _prev_online.get(robot_id)
            _prev_online[robot_id] = online
            already = robot_id in _recovering

        # 오프라인 → 온라인 전환 = 부팅 완료 신호
        if online and was is False and not already:
            # 활성 배차 중이면 도킹 위치가 아닐 수 있으므로 자동 복구 제외
            if dispatch_service.has_active_worker(robot_id):
                continue
            with _lock:
                _recovering.add(robot_id)
            from app.services.thread_utils import safe_thread
            safe_thread(target=_recover_robot, args=(robot_id,),
                        name=f"boot-recover-{robot_id}").start()
            logger.info(f"[boot_recovery] 부팅 완료 감지 → 복구 시작 (robot_id={robot_id}, {ip})")


def _recover_robot(robot_id: int) -> None:
    import math
    import time
    from app.database import SessionLocal
    from app.models.robot import Robot
    from app.models.map import RobotMap, MapPOI
    from app.robot_api.robot_map_service import get_current_map, set_current_map, set_chassis_pose

    try:
        time.sleep(STABILIZE_SEC)  # SLAM 안정화 대기

        from app.routers.map import _find_secret, _correct_map_grid_origin, DOCKING_OFFSET

        db = SessionLocal()
        pose = None
        ip = secret = None
        try:
            robot = db.query(Robot).filter(Robot.id == robot_id).first()
            if not robot or not robot.ip_address:
                return
            ip = robot.ip_address
            try:
                secret = _find_secret(ip)
            except Exception:
                from app.routers.robot import DEFAULT_SECRET
                secret = DEFAULT_SECRET

            # 1) current-map 설정 — 안 잡혀 있거나 다른 맵일 때만.
            #    (재선택은 포즈를 리셋하므로, 이미 맞으면 건드리지 않는다)
            target_map_id = None
            if robot.area_id:
                rm = (db.query(RobotMap)
                      .filter(RobotMap.area_id == int(robot.area_id),
                              RobotMap.is_active == True)
                      .order_by(RobotMap.id.desc()).first())
                if rm and rm.robot_map_id:
                    target_map_id = rm.robot_map_id
            if target_map_id is not None:
                try:
                    cur = get_current_map(ip, secret)
                    cur_id = cur.get("id") if isinstance(cur, dict) else None
                except Exception:
                    cur_id = None
                if cur_id != target_map_id:
                    try:
                        set_current_map(ip, secret, {"map_id": target_map_id})
                        logger.info(f"[boot_recovery] current-map 설정 {ip}: {cur_id} → {target_map_id}")
                        time.sleep(2.0)  # 맵 로드 대기
                    except Exception as e:
                        logger.warning(f"[boot_recovery] current-map 설정 실패 {ip}: {e}")

            # (2단계 위치재조정은 db 를 닫은 뒤 공용 함수로 처리)
        finally:
            db.close()

        # 2) 충전소 기준 위치재조정 (부팅/동기화 공용 함수)
        relocalize_robot_to_dock(robot_id)
    except Exception:
        logger.exception(f"[boot_recovery] 복구 오류 robot_id={robot_id}")
    finally:
        with _lock:
            _recovering.discard(robot_id)


def relocalize_robot_to_dock(robot_id: int) -> bool:
    """(호환용) 라이다 검증 위치재조정. 성공(또는 이미 정확) 시 True."""
    ok, _msg = relocalize_with_check(robot_id)
    return ok


def relocalize_with_check(robot_id: int) -> tuple[bool, str]:
    """충전소(없으면 대기장소) 근처에서 라이다 스캔으로 확인한 위치로 재조정.

    예전처럼 "로봇 위치 = 충전소 POI" 로 덮어쓰지 않는다 (2026-10-23):
      1) 충전소 POI 가 로봇 영역의 현재 맵 소속인지 확인 — 다른 맵이면 거부
      2) 현재 위치가 이미 맵 벽과 잘 맞으면(GOOD_SCORE) 아무것도 안 함
         (네트워크 순단을 부팅으로 착각한 경우도 여기서 걸러짐)
      3) 충전소 도킹 위치를 출발점으로 주변을 탐색해 스캔이 가장 잘 맞는 위치를 설정
      4) 그래도 안 맞으면(MIN_SCORE 미만) 설정하지 않음
    반환: (성공 여부, 사람이 읽을 메시지)
    """
    import math
    import time
    from app.database import SessionLocal
    from app.models.robot import Robot
    from app.models.map import MapPOI, RobotMap
    from app.robot_api.robot_map_service import set_chassis_pose
    from app.services import pose_check

    db = SessionLocal()
    try:
        from app.routers.map import _find_secret, DOCKING_OFFSET
        robot = db.query(Robot).filter(Robot.id == robot_id).first()
        if not robot or not robot.ip_address:
            return False, "로봇 정보(IP)가 없습니다"
        ip = robot.ip_address
        try:
            secret = _find_secret(ip)
        except Exception:
            from app.routers.robot import DEFAULT_SECRET
            secret = DEFAULT_SECRET

        active_map = None
        if robot.area_id:
            active_map = (db.query(RobotMap)
                          .filter(RobotMap.area_id == int(robot.area_id), RobotMap.is_active == True)
                          .order_by(RobotMap.id.desc()).first())
        if not active_map:
            return False, "로봇 영역의 현재 맵을 찾을 수 없습니다"

        poi, use_dock = None, False
        if robot.charging_id:
            poi = db.query(MapPOI).filter(MapPOI.id == robot.charging_id, MapPOI.is_active == True).first()
            use_dock = poi is not None
        if not poi and robot.standby_id:
            poi = db.query(MapPOI).filter(MapPOI.id == robot.standby_id, MapPOI.is_active == True).first()
        if not poi:
            return False, "충전소/대기장소가 지정되지 않았습니다"
        if poi.map_id != active_map.id:
            return False, (f"'{poi.name}' 은(는) 다른 맵(#{poi.map_id})의 포인트입니다 — "
                           f"로봇 관리에서 현재 맵(#{active_map.id})의 충전소로 바꾸세요")
        if poi.world_x is None or poi.world_y is None:
            return False, f"'{poi.name}' 에 월드 좌표가 없습니다"

        yaw = poi.angle if poi.angle is not None else 0.0
        if use_dock:
            guess = (poi.world_x + DOCKING_OFFSET * math.cos(yaw), poi.world_y + DOCKING_OFFSET * math.sin(yaw), yaw)
        else:
            guess = (poi.world_x, poi.world_y, yaw)
        grid = pose_check.load_map_grid(active_map)
        poi_name = poi.name
    finally:
        db.close()

    if grid is None:
        return False, "맵 이미지를 읽을 수 없습니다"
    scan = pose_check.fetch_scan(ip)
    if scan is None:
        return False, "로봇 라이다 스캔을 받지 못했습니다 (연결/SLAM 상태 확인)"

    current = pose_check.score_pose(grid, scan, scan.pose)
    if current >= pose_check.GOOD_SCORE:
        msg = f"현재 위치가 이미 정확합니다 (벽 일치 {current:.0%}) — 변경 없음"
        logger.info(f"[relocalize] {ip}: {msg}")
        return True, msg

    best, best_score = pose_check.search_pose(grid, scan, guess)
    if best_score < pose_check.MIN_SCORE:
        msg = (f"'{poi_name}' 근처에서 맞는 위치를 찾지 못했습니다 (최고 {best_score:.0%}, 현재 {current:.0%}) "
               f"— 로봇이 충전소에 있는지 확인하세요. 위치는 변경하지 않았습니다")
        logger.warning(f"[relocalize] {ip}: {msg}")
        return False, msg

    pose = {"position": [best[0], best[1], 0], "ori": best[2]}
    off = math.dist(best[:2], guess[:2])
    for attempt in range(3):
        try:
            set_chassis_pose(ip, secret, pose)
            msg = (f"위치재조정 완료 — '{poi_name}' 기준, 벽 일치 {current:.0%} → {best_score:.0%} "
                   f"(포인트 대비 {off * 100:.0f}cm 보정)")
            logger.info(f"[relocalize] {ip}: {msg} pos=({best[0]:.2f},{best[1]:.2f}) ori={best[2]:.2f}")
            return True, msg
        except Exception as e:
            logger.warning(f"[relocalize] 위치 설정 실패 {ip} 시도 {attempt + 1}/3: {e}")
            time.sleep(2)
    return False, "로봇에 위치 설정 명령을 보내지 못했습니다"
