import logging

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
    datefmt="%H:%M:%S",
)

# 파일 로그 (2026-12-01) — 컨테이너 로그는 배포(재생성) 때마다 지워져 운행 중 문제 원인을 못 찾음.
# LOG_DIR(서버: /app/logs → 호스트 data/logs) 에 날짜 포함 형식으로 10MB × 20개 회전 보관.
# (uvicorn 접근 로그는 propagate=False 라 여기 안 들어옴 — 배차·이동·램프 등 앱 로그만)
import os as _os
from logging.handlers import RotatingFileHandler as _RFH
_log_dir = _os.environ.get("LOG_DIR", "")
if _log_dir:
    try:
        _os.makedirs(_log_dir, exist_ok=True)
        _fh = _RFH(_os.path.join(_log_dir, "backend.log"), maxBytes=10 * 1024 * 1024,
                   backupCount=20, encoding="utf-8")
        _fh.setLevel(logging.INFO)
        _fh.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
                                           datefmt="%Y-%m-%d %H:%M:%S"))
        logging.getLogger().addHandler(_fh)
    except Exception as _e:
        logging.getLogger(__name__).warning(f"[startup] 파일 로그 설정 실패(무시): {_e}")

# AnyIO 워커 스레드(동기 엔드포인트 실행용)를 데몬으로 — 기본은 비데몬이라, 종료 신호를 못 받은
# 유휴 워커가 남으면 프로세스가 threading._shutdown 에서 끝나지 못하고 Windows --reload 가 멈춘다.
# uvicorn 강제 종료 시엔 lifespan 종료 훅도 건너뛰므로 훅에 기대지 않고 스레드 자체를 데몬으로 만든다.
# (2026-10-23 py-spy 로 확인)
try:
    from anyio._backends import _asyncio as _anyio_asyncio

    _anyio_worker_init = _anyio_asyncio.WorkerThread.__init__

    def _daemon_worker_init(self, *args, **kwargs):
        _anyio_worker_init(self, *args, **kwargs)
        self.daemon = True

    _anyio_asyncio.WorkerThread.__init__ = _daemon_worker_init
except Exception as _e:  # anyio 내부 구조가 바뀌어도 서버 기동은 막지 않음
    logging.getLogger(__name__).warning(f"[startup] AnyIO 워커 데몬화 실패(무시): {_e}")

from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.database import init_db
from app.routers import user, robot, auth, map, alarm_log, activity_log, backup, log, jack_test, task, settings, dispatch, lamp
from app.services.scheduler import init_scheduler, shutdown_scheduler
from app.services import dispatch_service
# 데드락 감지/양보 기능 비활성화 — 좁은 통로 없는 사이트.
# 다시 켜려면 아래 import 와 lifespan 의 start/stop 주석을 해제하세요.
# from app.services import deadlock_monitor

# 모델 import (테이블 메타데이터 등록용)
import app.models  # noqa: F401


def _apply_saved_speeds():
    """서버 시작 시 DB에 저장된 속도를 로봇에 적용"""
    import requests
    from app.database import SessionLocal
    from app.models.robot import Robot
    db = SessionLocal()
    try:
        robots = db.query(Robot).filter(Robot.is_active == True, Robot.ip_address != None, Robot.max_speed != None).all()
        for r in robots:
            try:
                requests.post(
                    f"http://{r.ip_address}:8090/robot-params",
                    json={"/wheel_control/max_forward_velocity": r.max_speed},
                    timeout=3,
                )
                logging.getLogger(__name__).info(f"[startup] 속도 적용: {r.name} → {r.max_speed} m/s")
            except Exception:
                logging.getLogger(__name__).warning(f"[startup] 속도 적용 실패: {r.name} ({r.ip_address})")
    finally:
        db.close()


@asynccontextmanager
async def lifespan(application: FastAPI):
    log = logging.getLogger(__name__)
    log.info("[startup] init_db...")
    init_db()
    log.info("[startup] init_db done")
    from app.services.thread_utils import safe_thread
    safe_thread(target=_apply_saved_speeds, name="apply-saved-speeds").start()
    log.info("[startup] init_scheduler...")
    init_scheduler()
    log.info("[startup] init_scheduler done")
    log.info("[startup] dispatch recovery...")
    try:
        dispatch_service.recover_on_startup()
    except Exception as e:
        log.warning(f"[startup] dispatch recovery 실패: {e}")
    # 로봇 부팅(재부팅) 후 자동 복구 — 온라인 감지 시 current-map 설정 + 충전소 기준 위치재조정
    log.info("[startup] boot_recovery.start...")
    try:
        from app.services import boot_recovery
        boot_recovery.start()
    except Exception as e:
        log.warning(f"[startup] boot_recovery 시작 실패: {e}")
    # 램프 서버가 새로 발견한 보드를 DB(lamp_configs)에 자동 등록
    try:
        from app.services import lamp_service
        lamp_service.start_sync()
    except Exception as e:
        log.warning(f"[startup] lamp sync 시작 실패: {e}")
    # 데드락 자동 감지/양보 기능 비활성화 — 사이트에 좁은 통로 없어 양보 불필요
    # 다시 켜려면 아래 두 줄 주석 해제
    # log.info("[startup] deadlock_monitor.start...")
    # deadlock_monitor.start()
    yield
    try:
        from app.services import boot_recovery
        boot_recovery.stop()
    except Exception:
        pass
    try:
        from app.services import lamp_service
        lamp_service.stop_sync()
    except Exception:
        pass
    # deadlock_monitor.stop()
    shutdown_scheduler()

    # 종료 보장 — 대기 중인 AnyIO 워커 스레드(비데몬)가 종료 신호를 못 받으면 메인 스레드가
    # threading._shutdown 에서 영원히 기다려, Windows --reload 가 새 프로세스를 못 띄우고 멈춘다
    # (2026-10-23 py-spy 로 확인). 정리가 끝났으니 짧은 유예 후 프로세스를 강제 종료한다.
    import os
    import threading
    _exit_timer = threading.Timer(3.0, os._exit, args=(0,))
    _exit_timer.daemon = True
    _exit_timer.start()


app = FastAPI(
    title="RCS API",
    description="Robot Control System — 사용자 / 로봇 관리 API",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS (프론트 연결용)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# 라우터 등록
app.include_router(auth.router)
app.include_router(user.router)
app.include_router(robot.router)
app.include_router(map.router)
app.include_router(alarm_log.router)
app.include_router(activity_log.router)
app.include_router(backup.router)
app.include_router(log.router)
app.include_router(jack_test.router)
app.include_router(task.router)
app.include_router(settings.router)
app.include_router(dispatch.router)
app.include_router(lamp.router)


# 정적 파일 서빙 (맵 이미지 등)
_static_dir = Path(__file__).resolve().parent.parent / "static"
_static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")


@app.get("/ping")
def ping():
    return {"message": "pong"}


@app.get("/health")
def health_check():
    """헬스체크 — DB 연결 확인"""
    from app.database import engine
    from sqlalchemy import text as sa_text
    import time

    result = {"status": "ok", "timestamp": time.time(), "checks": {}}

    try:
        with engine.connect() as conn:
            conn.execute(sa_text("SELECT 1"))
        result["checks"]["database"] = "ok"
    except Exception as e:
        result["checks"]["database"] = f"error: {e}"
        result["status"] = "degraded"

    return result
