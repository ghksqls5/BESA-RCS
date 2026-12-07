"""라이다 스캔으로 로봇 위치를 검증·보정 (위치재조정 공용).

배경 (2026-10-23): 위치재조정이 "로봇 위치 = 충전소 POI" 로 무조건 덮어써서,
손으로 찍은 충전소 포인트 오차(실측 ~40cm)나 다른 맵의 충전소가 그대로 로봇 위치에 들어갔다.
부팅 복구는 네트워크 순단도 부팅으로 착각해 반복 실행 → 위치가 "자주" 틀어짐.

여기서는 로봇의 실시간 스캔(/scan_matched_points2)을 맵 벽(occupancy 이미지)에 겹쳐
"벽과 맞는 비율"로 위치를 판단한다.
  - 현재 위치가 이미 잘 맞으면 손대지 않는다
  - 틀어졌으면 충전소 포인트를 출발점으로 주변을 탐색해 가장 잘 맞는 위치를 찾는다
  - 찾은 위치도 안 맞으면 설정하지 않는다 (틀린 위치를 넣느니 그대로 둠)
"""
from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

ROBOT_PORT = 8090
GOOD_SCORE = 0.70      # 이 이상이면 현재 위치가 맞는 것으로 보고 건드리지 않음
MIN_SCORE = 0.60       # 탐색 결과가 이 미만이면 위치를 설정하지 않음
WALL_TOLERANCE_PX = 2  # 벽 근접 허용 (2px = 10cm @ 0.05m)

_STATIC_ROOT = Path(__file__).resolve().parent.parent.parent  # BackEnd/


@dataclass
class Scan:
    local: np.ndarray            # 로봇 기준 좌표 (N,2)
    pose: tuple[float, float, float]  # 스캔 시점 로봇 포즈 (x, y, yaw)


@dataclass
class MapGrid:
    near_wall: np.ndarray        # bool (H,W) — 벽 10cm 이내
    origin_x: float
    origin_y: float
    resolution: float

    def score(self, world: np.ndarray) -> float:
        h, w = self.near_wall.shape
        cx = ((world[:, 0] - self.origin_x) / self.resolution).astype(int)
        cy = (h - (world[:, 1] - self.origin_y) / self.resolution).astype(int)
        ok = (cx >= 0) & (cx < w) & (cy >= 0) & (cy < h)
        if not ok.any():
            return 0.0
        # 맵 밖으로 나간 점은 '안 맞음'으로 계산
        hits = np.zeros(len(world), dtype=bool)
        hits[ok] = self.near_wall[cy[ok], cx[ok]]
        return float(hits.mean())


def fetch_scan(ip: str, timeout: float = 8.0) -> Optional[Scan]:
    """로봇 WebSocket 에서 스캔 + 현재 포즈 1회 수집. 스캔은 world 좌표로 오므로 로컬로 되돌린다."""
    from websocket import create_connection
    ws = None
    seen: dict = {}
    try:
        ws = create_connection(f"ws://{ip}:{ROBOT_PORT}/ws/v2/topics", timeout=timeout)
        for t in ("/scan_matched_points2", "/tracked_pose"):
            ws.send(json.dumps({"enable_topic": t}))
        deadline = time.time() + timeout
        while time.time() < deadline and len(seen) < 2:
            msg = json.loads(ws.recv())
            if msg.get("topic") in ("/scan_matched_points2", "/tracked_pose"):
                seen.setdefault(msg["topic"], msg)
    except Exception as e:
        logger.warning(f"[pose_check] {ip} 스캔 수집 실패: {e}")
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
    scan, pose = seen.get("/scan_matched_points2"), seen.get("/tracked_pose")
    if not scan or not pose or not scan.get("points"):
        return None
    pts = np.array([p[:2] for p in scan["points"]], dtype=float)
    x, y, th = float(pose["pos"][0]), float(pose["pos"][1]), float(pose["ori"])
    c, s = math.cos(th), math.sin(th)
    dx, dy = pts[:, 0] - x, pts[:, 1] - y
    local = np.stack([dx * c + dy * s, -dx * s + dy * c], axis=1)
    return Scan(local=local, pose=(x, y, th))


@lru_cache(maxsize=8)
def _load_near_wall(image_path: str) -> np.ndarray:
    from PIL import Image
    from numpy.lib.stride_tricks import sliding_window_view
    occ = np.array(Image.open(image_path).convert("L")) < 100
    k = WALL_TOLERANCE_PX
    padded = np.pad(occ, k)
    return sliding_window_view(padded, (2 * k + 1, 2 * k + 1)).any(axis=(2, 3))


def load_map_grid(robot_map) -> Optional[MapGrid]:
    """RobotMap 행 → 벽 근접 격자. 맵 이미지 = 로봇 맵 이미지(동기화로 동일)."""
    url = robot_map.image_url or ""
    if not url.startswith("/static/") or robot_map.grid_origin_x is None:
        return None
    path = _STATIC_ROOT / url.lstrip("/")
    if not path.exists():
        return None
    return MapGrid(
        near_wall=_load_near_wall(str(path)),
        origin_x=float(robot_map.grid_origin_x),
        origin_y=float(robot_map.grid_origin_y),
        resolution=float(robot_map.grid_resolution or 0.05),
    )


def _place(local: np.ndarray, x: float, y: float, th: float) -> np.ndarray:
    c, s = math.cos(th), math.sin(th)
    return np.stack([x + local[:, 0] * c - local[:, 1] * s, y + local[:, 0] * s + local[:, 1] * c], axis=1)


def score_pose(grid: MapGrid, scan: Scan, pose: tuple[float, float, float]) -> float:
    return grid.score(_place(scan.local, *pose))


def search_pose(grid: MapGrid, scan: Scan, guess: tuple[float, float, float],
                radius: float = 0.6, angle_deg: float = 30.0) -> tuple[tuple[float, float, float], float]:
    """guess 주변에서 스캔이 벽과 가장 잘 맞는 포즈 (거친 탐색 → 정밀 탐색)."""
    def best_in(center, r, step, a, astep):
        cx, cy, ct = center
        best = (-1.0, center)
        for dt in np.radians(np.arange(-a, a + 1e-9, astep)):
            for dx in np.arange(-r, r + 1e-9, step):
                for dy in np.arange(-r, r + 1e-9, step):
                    p = (cx + dx, cy + dy, ct + dt)
                    s = score_pose(grid, scan, p)
                    if s > best[0]:
                        best = (s, p)
        return best

    s1, p1 = best_in(guess, radius, 0.1, angle_deg, 5.0)
    s2, p2 = best_in(p1, 0.1, 0.025, 5.0, 1.0)
    return (p2, s2) if s2 >= s1 else (p1, s1)
