"""RCS 교통 정리 (2026-12-04) — 경로 선(map_lines) 그래프 위에서 로봇끼리 마주쳐 막히지 않게 한다.

배경: 로봇(AutoXing)은 다른 로봇을 피해 다른 길로 돌아가지 않는다. 한 줄 선에서 양방향으로 마주치면
서로 0.8m 앞에서 멈춰 교착(12/04 A 테스트). graph planner 는 '경로 계산 실패'가 잦아 nav_fn 으로 운영하고
교통 정리는 RCS 가 맡는다.

규칙
  1. 먼저 출발한 로봇이 자기 경로의 포인트·선을 예약한다.
  2. 나중 로봇은 다른 로봇이 예약했거나 서 있는 포인트·선을 피해 최단 경로를 찾는다 (우회).
  3. 피할 길이 없으면(목적지가 예약 중 등) 길이 빌 때까지 기다린다 — 태블릿에 대기 표시.
  4. 경유 포인트에 닿을 때마다 지나온 구간을 풀고, 도착하면 도착 포인트만 차지한다.

예) tp J1→J3 출발(J1·J2·J3 예약) → tr J4→J2 는 J2 가 예약 중이라 대기 → tp 가 J3 도착(J3만 차지)
    → tr 은 J3 을 피해 J4→J5→J6→J7→J2 로 우회.

경로 선이 없는 맵이거나 출발/목적지가 선에 연결돼 있지 않으면 아무것도 하지 않는다(예전처럼 바로 이동).
환경변수 TRAFFIC=0 으로 끔.
"""
from __future__ import annotations

import heapq
import logging
import math
import os
import threading
import time
from typing import Callable, Optional

from app.database import SessionLocal
from app.models.map import MapLine, MapPOI

logger = logging.getLogger(__name__)

TRAFFIC_ENABLED = os.environ.get("TRAFFIC", "1") != "0"
MERGE_TURN_RAD = math.radians(20)   # 이보다 덜 꺾이는 경유 포인트는 멈추지 않고 지나감 (일직선 구간 한 번에)
WAIT_POLL_SEC = 1.0
WAIT_ALARM_SEC = 120                # 이 이상 기다리면 알람 1회

_lock = threading.Lock()
# robot_id -> {"nodes": set[poi_id], "edges": set[frozenset]}
_holds: dict[int, dict] = {}


# ── 그래프 ────────────────────────────────────────────────────

def _load_graph(poi_id: int) -> Optional[dict]:
    """poi_id 가 속한 맵의 경로 선 그래프. {adj: {a: {b: 거리}}, pos: {id: (x, y)}, names: {id: name}}"""
    db = SessionLocal()
    try:
        p = db.query(MapPOI).filter(MapPOI.id == poi_id).first()
        if not p:
            return None
        lines = db.query(MapLine).filter(MapLine.map_id == p.map_id, MapLine.is_active == True).all()
        lines = [ln for ln in lines
                 if (ln.line_type or "straight") != "firewall"
                 and ln.from_poi_id is not None and ln.to_poi_id is not None]
        if not lines:
            return None
        ids = {ln.from_poi_id for ln in lines} | {ln.to_poi_id for ln in lines}
        pois = db.query(MapPOI).filter(MapPOI.id.in_(ids), MapPOI.is_active == True).all()
        pos = {q.id: (float(q.world_x), float(q.world_y)) for q in pois
               if q.world_x is not None and q.world_y is not None}
        names = {q.id: q.name for q in pois}
        adj: dict[int, dict[int, float]] = {}
        for ln in lines:
            a, b = ln.from_poi_id, ln.to_poi_id
            if a not in pos or b not in pos:
                continue
            d = math.dist(pos[a], pos[b])
            direction = ln.direction or "forward"
            if direction in ("forward", "bidirectional"):
                adj.setdefault(a, {})[b] = d
            if direction in ("backward", "bidirectional"):
                adj.setdefault(b, {})[a] = d
            adj.setdefault(a, {})
            adj.setdefault(b, {})
        return {"adj": adj, "pos": pos, "names": names}
    finally:
        db.close()


def _shortest(adj: dict, start: int, goal: int, blocked_nodes: set, blocked_edges: set) -> Optional[list[int]]:
    """다익스트라 — 막힌 포인트(출발점 제외)·선을 피해 start→goal."""
    dist = {start: 0.0}
    prev: dict[int, int] = {}
    heap = [(0.0, start)]
    while heap:
        d, u = heapq.heappop(heap)
        if u == goal:
            path = [u]
            while u in prev:
                u = prev[u]
                path.append(u)
            return path[::-1]
        if d > dist.get(u, math.inf):
            continue
        for v, w in adj.get(u, {}).items():
            if v in blocked_nodes or frozenset((u, v)) in blocked_edges:
                continue
            nd = d + w
            if nd < dist.get(v, math.inf):
                dist[v], prev[v] = nd, u
                heapq.heappush(heap, (nd, v))
    return None


def _edges_of(path: list[int]) -> set:
    return {frozenset((a, b)) for a, b in zip(path, path[1:])}


def _heading(pos: dict, a: int, b: int) -> float:
    (x1, y1), (x2, y2) = pos[a], pos[b]
    return math.atan2(y2 - y1, x2 - x1)


def _stops(path: list[int], pos: dict) -> list[int]:
    """경로에서 실제로 멈춰야 하는 경유 포인트 (일직선으로 이어지는 포인트는 건너뜀). 목적지 제외."""
    stops = []
    for i in range(1, len(path) - 1):
        h1 = _heading(pos, path[i - 1], path[i])
        h2 = _heading(pos, path[i], path[i + 1])
        turn = abs((h2 - h1 + math.pi) % (2 * math.pi) - math.pi)
        if turn >= MERGE_TURN_RAD:
            stops.append(path[i])
    return stops


# ── 예약 ──────────────────────────────────────────────────────

def held_node(robot_id: int) -> Optional[int]:
    """로봇이 지금 서 있는(차지한) 포인트 — 경로 이동 중이 아니고 한 곳만 잡고 있을 때."""
    with _lock:
        h = _holds.get(robot_id)
        if h and len(h["nodes"]) == 1 and not h["edges"]:
            return next(iter(h["nodes"]))
    return None


def park(robot_id: int, poi_id: Optional[int]) -> None:
    """도착/정지 — 그 포인트만 차지."""
    with _lock:
        if poi_id is None:
            _holds.pop(robot_id, None)
        else:
            _holds[robot_id] = {"nodes": {poi_id}, "edges": set()}


def release(robot_id: int) -> None:
    with _lock:
        _holds.pop(robot_id, None)


def _blocked_by_others(robot_id: int) -> tuple[set, set, dict]:
    nodes, edges, owner = set(), set(), {}
    for rid, h in _holds.items():
        if rid == robot_id:
            continue
        nodes |= h["nodes"]
        edges |= h["edges"]
        for n in h["nodes"]:
            owner[n] = rid
    return nodes, edges, owner


def snapshot() -> dict:
    """디버그/관제용 — {robot_id: [poi_id...]}"""
    with _lock:
        return {rid: sorted(h["nodes"]) for rid, h in _holds.items()}


def plan(robot_id: int, start: Optional[int], goal: int, *,
         should_stop: Callable[[], bool],
         on_wait: Callable[[Optional[str]], None],
         robot_name: Callable[[int], str] = str) -> Optional[dict]:
    """start→goal 경로를 찾아 예약한다. 길이 없으면 빌 때까지 기다린다.

    반환
      {"stops": [{id,x,y,ori}...], "path": [...]} — 멈춰 갈 경유 포인트(목적지 제외). 빈 리스트면 바로 목적지로.
      {"stops": [], "path": None}                 — 교통 정리 대상 아님 (선 없음/출발·목적지가 선 밖) → 예전처럼 이동
      None                                        — 기다리는 중 취소/종료됨
    """
    if not TRAFFIC_ENABLED or start is None or start == goal:
        return {"stops": [], "path": None}
    g = _load_graph(goal)
    if not g or start not in g["adj"] or goal not in g["adj"]:
        return {"stops": [], "path": None}
    adj, pos, names = g["adj"], g["pos"], g["names"]
    if _shortest(adj, start, goal, set(), set()) is None:
        return {"stops": [], "path": None}   # 선으로 아예 안 이어짐 — 교통 정리 불가, 예전처럼

    waited_since = None
    alarmed = False
    while True:
        with _lock:
            b_nodes, b_edges, owner = _blocked_by_others(robot_id)
            path = None
            if goal not in b_nodes:
                path = _shortest(adj, start, goal, b_nodes - {start}, b_edges)
            if path:
                _holds[robot_id] = {"nodes": set(path), "edges": _edges_of(path), "path": path,
                                    "pos": {n: pos[n] for n in path}, "from": 0}
        if path:
            if waited_since is not None:
                logger.info(f"[traffic] robot={robot_id} 대기 끝 ({time.time() - waited_since:.0f}초)")
            on_wait(None)
            stops = _stops(path, pos)
            out = []
            seq = stops + [goal]
            for i, n in enumerate(stops):
                nxt = seq[i + 1]
                k = path.index(n)
                h_in = _heading(pos, path[k - 1], n)
                h_out = _heading(pos, n, nxt)
                out.append({"id": n, "name": names.get(n, str(n)), "x": pos[n][0], "y": pos[n][1],
                            "ori": h_out,
                            "turn": abs((h_out - h_in + math.pi) % (2 * math.pi) - math.pi)})
            route = " → ".join(names.get(n, str(n)) for n in path)
            logger.info(f"[traffic] robot={robot_id} 경로 {route}")
            return {"stops": out, "path": path,
                    "coords": [pos[n] for n in path],
                    "goal": {"id": goal, "x": pos[goal][0], "y": pos[goal][1]}}

        # 길 없음 — 대기
        if should_stop():
            on_wait(None)
            return None
        now = time.time()
        if waited_since is None:
            waited_since = now
        who = owner.get(goal)
        if who is not None:
            msg = f"🚦 {names.get(goal, goal)}을(를) {robot_name(who)} 로봇이 쓰는 중 — 비면 출발합니다"
        else:
            blockers = sorted({robot_name(r) for r in owner.values()})
            msg = f"🚦 다른 로봇({', '.join(blockers)})이 지나갈 때까지 대기 중 — 길이 열리면 출발합니다"
        if waited_since == now:
            logger.info(f"[traffic] robot={robot_id} {names.get(start, start)}→{names.get(goal, goal)} 대기: {msg}")
        on_wait(msg)
        if not alarmed and now - waited_since >= WAIT_ALARM_SEC:
            alarmed = True
            on_wait(msg + f" ({int(now - waited_since)}초째)")
            try:
                from app.crud.alarm_log import create_alarm_log
                from app.schemas.alarm_log import AlarmLogCreate
                db = SessionLocal()
                try:
                    create_alarm_log(db, AlarmLogCreate(
                        error_code="DISPATCH_TRAFFIC", error_type="dispatch", severity="warning",
                        message=f"교통 대기 {int(now - waited_since)}초 — robot {robot_name(robot_id)}: {msg}"[:500],
                        source="dispatch", robot_sn=robot_name(robot_id)))
                finally:
                    db.close()
            except Exception as e:
                logger.debug(f"[traffic] 알람 기록 실패(무시): {e}")
        time.sleep(WAIT_POLL_SEC)


def _release_upto(h: dict, k: int, keep_edge: bool) -> None:
    """경로 path[k] 까지 지나감 — path[:k+1] 포인트 해제. keep_edge=True 면 지금 달리는 구간(path[k]~path[k+1]) 선은 유지."""
    path = h["path"]
    if k < h["from"]:
        return
    h["from"] = k
    rest_nodes = path[k + 1:]
    h["nodes"] = set(rest_nodes) if rest_nodes else {path[-1]}
    h["edges"] = _edges_of(path[k:] if keep_edge else path[k + 1:])


def passed(robot_id: int, path: list[int], node: int) -> None:
    """경유 포인트 도착(근처) — 지나온 구간을 풀고 남은 경로만 예약."""
    if node not in path:
        return
    k = path.index(node)
    with _lock:
        h = _holds.get(robot_id)
        if not h or h.get("path") is not path:
            return
        rest = path[k:]
        h["nodes"], h["edges"] = set(rest), _edges_of(rest)
        h["from"] = max(h["from"], k)


# (2026-12-04) 위치 기반 해제 — 예전엔 먼저 간 로봇이 도착할 때까지 경로 전체를 잡고 있어 2대 조합의 34% 가
# 대기였음. 로봇이 포인트를 CLEAR_M 이상 지나가면 그 포인트(와 지나온 선)를 바로 푼다.
CLEAR_M = 0.8


def current_path(robot_id: int):
    with _lock:
        h = _holds.get(robot_id)
        return h.get("path") if h else None


def progress(robot_id: int, path: list[int], x: float, y: float) -> None:
    """이동 중 로봇 위치 → 이미 지나간 포인트 해제."""
    with _lock:
        h = _holds.get(robot_id)
        if not h or h.get("path") is not path or len(path) < 2:
            return
        pos = h["pos"]
        # 가장 가까운 경로 구간 찾기
        best, best_d, best_t = None, math.inf, 0.0
        for i in range(max(0, h["from"] - 1), len(path) - 1):
            (ax, ay), (bx, by) = pos[path[i]], pos[path[i + 1]]
            vx, vy = bx - ax, by - ay
            L2 = vx * vx + vy * vy or 1e-9
            t = max(0.0, min(1.0, ((x - ax) * vx + (y - ay) * vy) / L2))
            d = math.dist((x, y), (ax + t * vx, ay + t * vy))
            if d < best_d:
                best, best_d, best_t = i, d, t
        if best is None or best_d > 1.5:
            return  # 경로에서 너무 벗어남 — 판단 보류
        seg_len = math.dist(pos[path[best]], pos[path[best + 1]])
        if best_t * seg_len >= CLEAR_M:
            # path[best] 를 CLEAR_M 이상 지나옴 → path[best] 까지 해제 (지금 달리는 구간 선은 유지)
            _release_upto(h, best, keep_edge=True)
