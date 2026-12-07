# RCS Basic VESA 프로젝트

## 언어
- 모든 답변은 한국어로 작성

## 프로젝트 개요
- RCS (Robot Control System) **VESA/LG 버전** — Basic 모델에서 분기, 인터랙티브 배차 운영 방식으로 전환
- AutoXing 로봇 제어 시스템. 현장 로봇: **longjack 모델(펌웨어 2.12.28-pi64)**, LG 대차(랙) 운반. (구 crawler_s300_op5 계열도 지원)
- 백엔드: FastAPI (Python 3.10) + MariaDB
- 프론트엔드: Next.js 16 + TypeScript + Three.js (3D 모니터링)
- 태블릿: Android WebView 셸 (Kotlin) + 백엔드 서빙 HTML — **운영은 위치별 태블릿**(location 빌드). 콘솔용·로봇부착용 빌드도 있음
- DB: 원격 MariaDB (192.168.0.21, **rcs_vesa_db**) / 로컬 개발 **rcs_lg_db** (`run_local.ps1`)
- 로컬 REST API만 사용 (CSP/클라우드 미사용). **LTE(M2M) 망 운영 대응** — 유동 IP·지연 보정
- GitHub: https://github.com/UND-Magbot/RCS_Basic_VESA_ver (브랜치: `feature/backend_noah`)

### 운영 UI 방식 (현행 — 2026-10-22 확인: **위치별 태블릿이 운영 방식**)
- **위치별 태블릿(`/api/dispatch/tablet/{슬롯}`)** — 각 작업 위치에 고정. [로봇 호출] / 도착 시 🔔[도착 확인](램프만 끔) / [다음 위치로 보내기] / [작업 종료]. 앱 `location` 빌드(설정: 서버 주소 + **슬롯 번호**, 슬롯→POI 매핑은 태블릿 ⚙ 또는 `/slots`).
- **관제 메인화면(Next.js `/monitoring`)** — 3D 모니터링 + 로봇별 원격제어(방향/잭/충전소복귀/시스템재시작/**작업 강제 종료**)
- **콘솔(`/api/dispatch/console`)** — 관리자용 범용 단말. 모든 POI 호출/예약/경유지출발/종료 + 로봇 사이드바 + [직접 제어]
- **로봇 부착 태블릿(`/api/dispatch/robot-tablet/{id}`)** — (선택) 콘솔 경유지 진행용 [확인]/[작업 종료]
- ⚠ 6/20~8/2 사이 콘솔 방식으로 바뀌면서 위치별 [다음]이 '경유지+확인 후 종료'로 깨져 있었음 → `send_next` 는 `send_route(confirm_each=False)` 로 복구(도착 시 awaiting_next, 그 위치 태블릿이 다음 지시). 콘솔 `/poi/{id}/route` 는 기존대로 경유지마다 [확인].

## VESA 운영 방식 (인터랙티브 배차 — 핵심)

**위치별 태블릿이 시작 트리거**. 관제 일괄 시작 없음. 작업자가 자기 위치 태블릿에서 호출/다음/종료를 직접 지시.

### 흐름
```
[충전소] 로봇 3대 idle
  ↓
[호출] 위치 A 태블릿에서 [로봇 호출] → 시스템이 가용 로봇 1대 선정(배터리 1순위)
  ↓
[픽업 1회] 선정 로봇: standby → align_with_rack → jack_up
  ↓
[이동] 위치 A로 이동 → 도착 (잭 유지)
  ↓
[다음 보내기] 위치 A 태블릿에서 비어있는 다른 위치 누름 → 이동 → 도착 (잭 유지)
  ↓
[루프] 그 위치 태블릿에서 다음 위치 누르거나 [종료]
  ↓
[종료] [작업 종료] → standby 복귀 → jack_down → 충전소 도킹
```

### 핵심 단순화
- **렉 없이(with_rack=False) 호출은 잭 동작 없음** (2026-10-23) — 출발 전 잭업+8초 대기, 종료 시 잭다운+8초 대기 모두 제거 → 호출 즉시 출발. 렉 포함은 기존대로(랙 리프트 후 8초 대기 필요).
- **align_with_rack 1회**, **jack_up 1회**, **jack_down 1회** (잭 모터 부하 최소화)
- 포지션 도착 = 잭 유지 상태로 대기 (작업자가 렉 위 화물만 처리)
- 잭 사이클(픽업/드롭오프마다 업/다운) **없음**

### 상태 머신 (`dispatch_sessions.status`)
- `starting` → `picking_up` → `moving` → `awaiting_next` ↔ (`moving` → `awaiting_confirm`) → `returning` → `completed`/`failed`
- `awaiting_next` : 호출 위치 도착, 콘솔에서 경유지 등록 대기
- `awaiting_confirm` : 경유지 도착, 로봇 태블릿/콘솔의 [확인] 대기 (확인 시 다음 경유지, 마지막이면 종료)
- `returning` 진입 후에는 모든 next/end 명령 **무시**

### 경유지(route) 흐름 (콘솔 운영)
1. 콘솔에서 도착한 로봇에 **경유지들을 순서대로 등록 + [출발]** (`POST /poi/{id}/route` body `{waypoints:[...]}`)
2. 각 경유지 도착 → `awaiting_confirm` → 로봇 태블릿(또는 콘솔)의 **[확인]**(`POST /robot/{robot_id}/confirm`)으로 다음 진행
3. 마지막 경유지 [확인] → 자동 종료(복귀). **(2026-11-30) 마지막 경유지 도착 타일의 [경유지 추가 — 계속 보내기]** 로 경유지를 더 등록하면 종료 대신 이어서 진행(`send_route` 가 `awaiting_confirm`+`worker.at_last_confirm` 일 때 `route_extend` 로 confirm_event 를 깨움). `send_route`는 출발 상태를 **동기적으로 먼저 반영**해 UI 롤백 방지

### POI 점유 / 동시성
- 3대 동시 운영. `dispatch_sessions.current_poi_id` + `target_poi_id`로 점유 추적
- 태블릿 그리드에서 다른 로봇 점유 POI는 비활성화 (백엔드도 한 번 더 검증)
- 호출 시 그 POI를 이미 다른 로봇이 점유 / 그쪽으로 이동 중이면 호출 거부
- `zone_guard.acquire_zones_for_move`, `poi_lock`은 기존 그대로 활용

### 로봇 자동 배정
- 가용 로봇 = 활성 워커 없음 (=충전소 대기) + `is_active=True` + `ip_address` 있음
- 우선순위: **`robot_status.battery_level` 내림차순 → robot_id 오름차순**
- 가용 로봇 0대면 호출 거부 (태블릿에 "가용 로봇 없음")

## 디렉토리 구조
- `BackEnd/` — FastAPI 백엔드
  - `app/routers/` — `auth, user, robot, map, alarm_log, activity_log, backup, log, jack_test, task, **dispatch**`
  - `app/models/` — SQLAlchemy 모델 (+ `dispatch.py`)
  - `app/crud/` — DB CRUD (+ `dispatch.py`)
  - `app/schemas/` — Pydantic (+ `dispatch.py`)
  - `app/services/` — `dispatch_service`(VESA 워커), `jack_service`, `scheduler`, `zone_guard`, `zone_lock`, `poi_lock`, `geometry`, `deadlock_monitor`, `thread_utils`, **`boot_recovery`**(부팅 후 자동 복구), `rack_detect_service`
  - `app/constants/` — `robot_types`(work_mode), `rack_specs`(랙 사이즈별 — S300/S600/LG/LG2, 맵 POI 기준 동적 전송)
  - `app/templates/` — `tablet.html`·`dispatch_tablet.html`(레거시 위치별), **`dispatch_console.html`**(범용 콘솔+로봇 사이드바+원격제어), **`dispatch_robot_tablet.html`**(로봇 부착 태블릿)
- `frontend/` — Next.js 프론트엔드
  - `app/monitoring/` — 3D 모니터링 (Three.js)
  - `app/map/` — 맵 관리
  - `app/robots/` — 로봇 관리
  - `app/tasks/`, `app/routes/`, `app/schedules/` — 레거시 자동 모드용 (VESA에서는 미사용)
- `TabletApp/` — Android WebView 셸 (`MainActivity.kt`). **앱 1.1(2026-11-30)**: 서버 접속 실패 시 설정 창(IP·슬롯) 자동 표시 + 10초 자동 재시도, 왼쪽 위 모서리 3초 누르기 / 태블릿 ⚙ → [📱 앱 설정] 으로 설정 열기 (현장 IP 변경 대응). flavor: **`location`**(위치별 → `/api/dispatch/tablet/{슬롯}`) / `console` / `robot`. 빌드: `gradlew assembleLocationDebug` (JDK17 `%LOCALAPPDATA%\jdk17`, SDK `%LOCALAPPDATA%\Android\Sdk`)
- `docker-compose.yml` — 배포용 Docker 설정
- `작업일지.md` — 일일 작업 기록 (최신순)

## VESA 신규 API

기본 prefix: `/api/dispatch`

### POI 기준 (신 운영 방식 — 위치별 태블릿)
| Method | Endpoint | 동작 |
|---|---|---|
| POST | `/poi/{poi_id}/call` | 그 POI로 가용 로봇 1대 호출 (배터리 1순위) |
| POST | `/poi/{poi_id}/next` | body `{next_poi_id}` — 그 POI에 있는 로봇을 비어있는 POI로 보냄 |
| POST | `/poi/{poi_id}/end` | 그 POI에 있는 로봇만 종료 (standby + 잭다운 + 충전소) |
| GET | `/poi/{poi_id}/status` | 그 POI의 상태 (empty/calling/arrived) + 가용 다음 POI + 가용 로봇 수 |
| GET | `/tablet/poi/{poi_id}` | **위치별 태블릿 HTML** (메인 페이지) |

### 콘솔 / 경유지 / 로봇 태블릿 (현행 운영)
| Method | Endpoint | 동작 |
|---|---|---|
| GET | `/console` | **범용 콘솔 HTML** (모든 POI + 로봇 사이드바 + 원격제어) |
| GET | `/console/status` | 콘솔 폴링 — POI 상태·점유·`reserved_poi_ids`·가용수 + **`robots`(사이드바)** |
| POST | `/poi/{poi_id}/call` | 가용 로봇 호출 (없으면 예약). body `{robot_type, with_rack}` |
| POST | `/poi/{poi_id}/route` | body `{waypoints:[...]}` — 경유지 등록 + 출발 |
| DELETE | `/poi/{poi_id}/reserve` | 대기 예약 취소 |
| GET | `/robot/{robot_id}/tablet-status` | 로봇 부착 태블릿 폴링 (현재/다음 경유지, 확인 가능 여부) |
| POST | `/robot/{robot_id}/confirm` | 로봇/콘솔 [확인] — 다음 경유지(마지막이면 종료) |
| POST | `/robot/{robot_id}/end` | 로봇 [작업 종료] — 복귀 시퀀스 |
| POST | `/robot/{robot_id}/arrival-ack` | 로봇 태블릿 [도착 확인] — 도착 램프·부저만 OFF (로봇 대기 유지). body `{poi_id}` |
| GET | `/robot-tablet/{robot_id}` | 로봇 부착 태블릿 HTML |

### 원격제어 (관제/콘솔 공통, `/api/robots/remote`)
| Method | Endpoint | 동작 |
|---|---|---|
| POST | `/control-mode/{ip}`, `/twist/{ip}`, `/twist-close/{ip}` | 원격 모드 전환 / 방향 조종 |
| POST | `/jack/{ip}/{jack_up\|jack_down}`, `/dock/{ip}`, `/return-to-standby/{ip}` | 잭 / 충전소·대기장소 복귀 |
| POST | `/cancel-move/{ip}`, `/stop-all/{ip}`, `/relocalize/{ip}` | 정지 / 시스템 재시작 |
| POST | **`/clear-dispatch/{ip}`** | **작업 강제 종료** — 로봇 이동 없이 배차 세션만 정리(로봇 즉시 가용) |

### 로봇/관제 기준 (모니터링/레거시)
| Method | Endpoint | 동작 |
|---|---|---|
| POST | `/start` | (레거시) body `[{robot_id, first_poi_id}]` — 직접 시작 |
| POST | `/{robot_id}/next`, `/{robot_id}/end` | 로봇 기준 명령 |
| GET | `/status` | 모든 활성 세션 + 점유 POI 목록 (관제용) |
| GET | `/{robot_id}/status`, `/{robot_id}/pois` | 로봇 단위 조회 |

## AutoXing 로봇 API (변경 없음)

### REST API
- 기본 URL: `http://{robot_ip}:8090/`
- 이동: `POST /chassis/moves` (type: standard, align_with_rack, to_unload_point, charge)
- 잭: `POST /services/jack_up`, `POST /services/jack_down`
- 맵: `GET/POST/PATCH/DELETE /maps/{id}`
- 현재 맵: `GET/POST /chassis/current-map`
- 설정: `GET/PATCH /system/settings/user`
- 서비스 재시작: `POST /services/restart_py_axbot`

### Shelves Point (필수)
- overlay에 POI `type="34"`, `subtype="rack"`으로 등록해야 `align_with_rack` 동작
- 필수 속성:
  ```json
  {
    "type": "34",
    "subtype": "rack",
    "shelvesState": "0",
    "hasFixedLegs": false,
    "dockViaDirection": "front",
    "mapOverlay": true
  }
  ```
- PATCH 후 `POST /chassis/current-map` 재선택으로 overlay 리로드

### rack.specs — 랙 정렬(align_with_rack) 매칭 파라미터
- 정의: `app/constants/rack_specs.py` (S300 / S600 / **LG** / **LG2**). 동기화 시 **그 맵의 standby/jack POI 가 가진 `rack_size` 종류만큼만** 로봇에 전송(`build_rack_specs_for_map`) — 여러 spec 이 뜨면 오매칭하므로 사용 사이즈만.
- POI 편집(프론트)에서 랙 위치(standby) 에 사이즈 선택: `S600/S300/LG/LG2` (`frontend/lib/types/map.ts`, `POIEditPopup.tsx`).

**핵심 원칙 — width/depth 는 "도면 치수"가 아니라 "라이다가 재는 다리 중심 간격(detected)"에 맞춘다.**
`Wrong rack size: detected(a,b), configed(c,d)` 오류는 spec 값이 실측과 안 맞을 때 발생 → **로그의 detected 값을 그대로 넣는다.** 검출이 흔들리면(캐스터 간섭 등) 관측 범위 중앙값 사용.

- `leg_shape`/`leg_size`/`foot_radius` : 다리 검출 기준. **실제 구조 다리 지름에 맞춰야** 옆 캐스터를 다리로 오인식 안 함(예 25mm → leg_size 0.025 / foot_radius 0.0125).
- `margin[4]` : 랙 풋프린트(장애물 제외 영역). 캐스터가 다리 밖으로 튀어나와 장애물로 잡히면 margin 을 키워 랙 일부로 포함(예 0.08).
- 중앙에 늘어진 체인 등 물리 간섭물은 소프트웨어로 못 거름 → 물리적으로 제거 필요.

LG2 실측 예 (2026-08): `width 0.64, depth 0.545(0.52~0.57 중앙), margin 0.08, leg_shape round, leg_size 0.025, foot_radius 0.0125`.

```json
{ "rack.specs": [{
  "width": 0.83, "depth": 0.87, "margin": [0.1,0.1,0.1,0.1],
  "alignment": "center", "alignment_margin_back": 0.02,
  "leg_shape": "other", "leg_size": 0.05, "foot_radius": 0.025,
  "cargo_to_jack_front_edge_min_distance": 0.05
}] }
```

### WebSocket 토픽
- `/detected_rack` — 랙 감지 상태
- `/jack_state` — 잭 상태 (jacking_up, jacking_down, hold)
- `/robot_model` — 로봇 풋프린트 (잭 업 시 확장)
- `/planning_state` — 이동 상태 (`is_waiting_for_dest`, `remaining_distance`)

## DB 구조 (rcs_vesa_db)

기존 18개 테이블 + VESA 신규 1개:

| 테이블 | 용도 |
|---|---|
| `robots` | 로봇 목록 (IP 등록, `charging_id`, `standby_id`, `max_speed`, `robot_type`) |
| `robot_status`, `robot_status_history` | 실시간/이력 상태 |
| `robot_maps` | 맵 메타데이터 (`area_id` 기준 활성 맵) |
| `map_pois` | POI (`poi_type`: general / standby / jack / charging) |
| `map_lines`, `map_polygons` | 라인, 폴리곤(zone 포함) |
| `businesses`, `areas` | 사업장, 영역(층) |
| `users`, `user_roles` | 사용자 |
| `activity_logs`, `alarm_logs` | 활동/알람 로그 |
| `task_routes`, `task_route_waypoints`, `scheduled_tasks`, `task_history` | 레거시 자동 모드용 (VESA 미사용, 데이터 보존) |
| **`dispatch_sessions`** | **VESA 인터랙티브 배차 세션 (상태 머신 영속)** |

## 개발 규칙
- **로봇 펌웨어 2.14.x 맵 저장 (2026-11-27)**: 매핑 결과 URL 이 host 없는 상대경로(`/mappings/7.png`) → `_replace_url_host` 가 `http://{로봇IP}:8090` 를 붙임. `download_url` 없음 + `/mappings/{id}/download` 는 `?promise=` 요구로 막힘 → `_build_map_data_from_pbstream` 이 pbstream(SQLite 형식)+png 로 예전 형식 JSON(carto_map/occupancy_grid) 생성. 이 carto_map 을 다른 2.14 로봇에 `POST /maps` 로 올려 맵 생성되는 것 확인.
- **백엔드 `--reload` 멈춤 해결(2026-10-23)**: 비데몬 AnyIO 워커 스레드가 종료 신호를 못 받아 `threading._shutdown` 에서 프로세스가 안 끝나던 문제(py-spy 확인). uvicorn 강제 종료 시 lifespan 종료 훅도 건너뛰므로 → `main.py` 상단에서 **AnyIO WorkerThread 를 데몬화**(근본 해결) + lifespan 끝 3초 `os._exit` 타이머(보조). 부하 중 reload 3회 연속 6~7초 내 복구 확인.
- 서버 일괄 실행/종료: 루트 `start_all.ps1`(백엔드·램프·프론트 각각 새 창, 이미 떠 있으면 건너뜀) / `stop_all.ps1`.
- 도착 감지 지연: 이동 완료 확인 `jack_service.POLL_INTERVAL` 0.5초(env `MOVE_POLL_SEC`, 예전 2초), 관제 도착 알림 폴링 1초.
- 백엔드 실행: `cd BackEnd; $env:DB_NAME="rcs_vesa_db"; python -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8000`
- 프론트엔드 실행: `cd frontend && npm run dev`
- Git 브랜치: `feature/backend_noah` → `dev`
- CSS @import 사용 금지 (Turbopack 호환 문제, globals.css에 인라인)
- POI world 좌표: DB에 `world_x`, `world_y` 저장 (pixel 좌표와 별도)
- 맵 동기화 시 overlay에 Shelves Point(type=34) 포함 필요

## 배포 가이드

### Docker 배포 (서버)
```bash
cd ~/RCS_Basic_VESA_ver
cat > .env << 'EOF'
SERVER_IP=서버IP
DB_PORT=3306
DB_USER=root
DB_PASSWORD=1234
DB_NAME=rcs_vesa_db
NEXT_PUBLIC_API_URL=http://서버IP:8002
EOF
docker-compose up -d --build
```

### rcs_basic_db → rcs_vesa_db 마이그레이션 (완료된 작업 기록)
```python
# 1) DB 복제 (스키마 + 데이터)
import pymysql
conn = pymysql.connect(host='192.168.0.21', user='root', password='1234', charset='utf8mb4')
cur = conn.cursor()
cur.execute("CREATE DATABASE rcs_vesa_db CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
cur.execute("USE rcs_basic_db"); cur.execute("SHOW TABLES")
tables = [r[0] for r in cur.fetchall()]
cur.execute("SET FOREIGN_KEY_CHECKS=0")
for t in tables:
    cur.execute(f"CREATE TABLE rcs_vesa_db.`{t}` LIKE rcs_basic_db.`{t}`")
    cur.execute(f"INSERT INTO rcs_vesa_db.`{t}` SELECT * FROM rcs_basic_db.`{t}`")
cur.execute("SET FOREIGN_KEY_CHECKS=1")
conn.commit()

# 2) FK 정의 복원 (CREATE TABLE LIKE는 FK를 미복사 — ALTER로 별도 추가)
#    information_schema.KEY_COLUMN_USAGE + REFERENTIAL_CONSTRAINTS 조인으로
#    rcs_basic_db의 FK 22개를 추출해서 rcs_vesa_db에 동일하게 ADD CONSTRAINT
```

### IP 변경 시
1. `.env`의 `SERVER_IP`와 `NEXT_PUBLIC_API_URL` 수정
2. `docker-compose down && docker rmi rcs_basic_vesa_ver_frontend && docker-compose build --no-cache frontend && docker-compose up -d`
3. 태블릿 앱 설정에서 서버 주소 변경

### 접속 주소
- 웹: `http://서버IP:3002`
- 백엔드 API: `http://서버IP:8002`
- 태블릿: **위치태블릿 앱(location)** 설정 → 서버 주소 `http://서버IP:8002`, **슬롯 번호** 입력 → `/api/dispatch/tablet/{슬롯}` 로드 (태블릿은 위치에 고정, 슬롯↔POI 매핑은 화면 ⚙)

## 최근 개발 반영 (2026-08)

### 콘솔 + 로봇 사이드바 원격제어
- `dispatch_console.html` : 우측에 등록 로봇 카드(온라인·배터리·상태) + [직접 제어] → 원격제어 모달(방향/잭/충전소·대기장소 복귀/시스템 재시작/**작업 강제 종료**). 관제 `RemoteControlModal.tsx` 와 동일 기능.
- `console/status` 응답에 `robots`(사이드바용) + `reserved_poi_ids`(미래 경유지 예약 배지용) 추가.
- 콘솔에서도 로봇 태블릿 [확인] 대행 가능(`awaiting_confirm` 타일에 [확인] 버튼).

### 작업 강제 종료 (force_clear)
- `dispatch_service.force_clear(robot_id)` + `_Worker.abort_flag` : 복귀(충전소) 시퀀스 **없이** 세션만 종료 → **로봇은 물리적으로 그대로**(잭·위치 유지), 워커 해제로 즉시 재사용.
- 엔드포인트 `POST /api/robots/remote/clear-dispatch/{ip}` — 관제·콘솔 원격제어 버튼. (충전소로 보내려면 '충전소 복귀' 별도)
- **(2026-11-30) 원격 '충전소 복귀'(`/remote/dock/{ip}`)는 배차 세션도 같이 마감**(`force_clear(status="completed")`) — 안 하면 충전소에 들어가도 RCS·태블릿에 '도착 대기 중'+점유로 남음. 위치별 태블릿 도착 화면은 **[🔋 충전소로 복귀] 버튼을 맨 위**에(위치 11개 그리드에 밀려 화면 밖으로 나가던 문제).

### 이동 실패·멈춤 대비 + 맵 저장 연결 유지 (2026-12-01, 서버 1.3)
- **맵 저장(`crud/map.save_map_elements`)은 POI 를 전부 지우고 새 id 로 다시 만든다** → FK 로 `tablet_slots`·`dispatch_reservations` 는 CASCADE 삭제, `lamp_configs`·`robots.charging_id`·배차 세션은 NULL. 실제로 서버에서 맵 저장 후 램프 11개·슬롯 10개·tr 충전소(C1 누락)가 끊김. → 지우기 전 `_snapshot_poi_links` 로 (행, POI 이름) 저장 → 새 POI 삽입 후 `_restore_poi_links` 로 같은 이름에 재연결.
- **이동 실패를 '도착'으로 처리하던 버그**: 경유지 루프에서 `_move_to_poi` 실패여도 current 를 목적지로 바꿔 '도착 대기'로 보였음 → 실패 시 출발 위치 그대로 `awaiting_next` + `last_error`(태블릿·콘솔 `move_error` 배너), 정상 도착 시 `_clear_error`.
- **이동 감시** (`_watch_stall`, `/tracked_pose` 정착 감지 스레드에 포함): 이동 명령 후 20초간 10cm 미만 이동 → "출발하지 않습니다", 출발 후 목적지 전 60초 정지 → "이동 중 멈춤". `worker.warning` → 태블릿·콘솔 `warning` 배너 + 알람 로그(DISPATCH_STALL). `safe_move` 는 실패해도 200회(≈17분) 재시도하므로 화면엔 '이동 중'만 보이던 문제 대응.
- **작업 강제 종료가 이동 중에도 즉시 동작**: `force_clear` 가 이동 중이면 `jack_service.stop_robot_job`(safe_move 루프 탈출) + `cancel_current_move`. 워커 except 에서 `abort_flag` 면 강제 정리로 마감. 태블릿 강제 제어 모달·경고 배너에 [작업 강제 종료] 추가.
- **호출 중복 방지**: `call_to_poi` 를 `_call_lock` 으로 직렬화 + 이미 이 위치로 오는/도착한 세션이 있으면 그 로봇 그대로 반환, 대기 예약 있으면 중복 예약 안 함 (태블릿 연타로 예약이 생겨 [충전소 복귀] 직후 로봇이 다시 불려오던 문제).
- POI 목록 자연 정렬(J1, J2 … J10, J11) — `routers/dispatch._natural_key` (1.2).
- **(1.4) 운행 안정성**: ① 작업 중 배터리 감시 `_battery_watch`(60초마다 WS `/battery_state`, 15% 미만 → `battery_warning` 태블릿·콘솔 주황 배너 + 알람 DISPATCH_BATT, 자동 복귀는 안 함) ② `dispatch_sessions.ended_at`·`reservations.fulfilled_at` 을 `datetime.now()`(KST)로 — 예전 utcnow 로 9시간 어긋남(서버 기존 5건 +9h 보정) ③ 파일 로그 `LOG_DIR`(서버 `~/besa-rcs/data/logs/backend.log`, 10MB×20 회전, 배포해도 유지) ④ 서버 crontab `@reboot` 백업 추가(새벽 3시엔 서버가 꺼져 있어 11/16 이후 일일 백업 없었음).
- **(1.5) 충전소 보호**: 맵 저장 시 로봇에 지정된 충전소 POI 가 빠지면 409 거부(오래 열어 둔 맵 화면으로 저장해 C1 이 두 번 사라짐) + 충전소 없는 로봇의 [충전소 복귀]는 `send_end` 가 거부(예전엔 아무 데도 안 가고 '완료').
- **충전소 진입 시 잭 무조건 다운** (사용자 필수 조건, 2026-12-01): `jack_service.ensure_jack_down` — WS `/jack_state.progress`(0=내려감) 읽어 이미 내려가 있으면 0.3초 만에 통과, 올라가 있거나 못 읽으면 jack_down 후 확인. 배차 복귀(`_return_to_standby_and_park`)·원격 `/remote/dock` 둘 다 적용.
- **도착 후 잭 질문 (B안, 2026-12-01)** — 위치별 태블릿, 렉 없이 모드만: 도착 → [🔔 도착 확인] → "잭을 올릴까요?" [⬆ 올리기]/[⬇ 안 올리기] → 그다음에야 다음 위치 선택 가능(`send_next` 가 도착 확인·잭 선택 전엔 409). 잭 올린 채 다음 위치 도착 시 `_on_arrived_jack` 이 **무조건 먼저 잭 다운** 후 다시 질문. API `POST /poi/{id}/jack {up}`, 상태 `jack_ask/jack_busy/jack_up`. 선택 후에도 "잭: 올라감 [⬇ 내리기]" 토글. [충전소 복귀]는 언제든 가능(잭 다운 보장). **현장에서 고객사가 필요 없다 하면 백엔드 환경변수 `JACK_PROMPT=0`** (질문·출발 제한만 꺼짐, 도착/충전소 잭 다운은 유지).
- **이동 취소 → 출발지로 되돌아가기 (2026-12-01)**: `dispatch_service.cancel_move` 가 `cancel_requested` + 로봇 `cancel_current_move` → safe_move 'cancelled' → 경유지 루프에서 `_return_to_origin`(출발지=current_poi 로 되돌아가 도착 처리·잭 다운·램프, 출발지를 다른 로봇이 쓰면 그 자리에 멈추고 `move_error`). 충전소→위치 호출 중 취소는 `end_flag` → 충전소 복귀. API `POST /poi/{id}/cancel-move`(오는 중 목적지 or 떠나는 중 출발지 둘 다), `/robot/{id}/cancel-move`. 태블릿: 오는 중 화면 [✋ 이동 취소 — J1(으)로 돌려보내기](`cancel_back_to`), 출발지 화면 "🚚 → J2 이동 중 [취소하고 되돌리기]"(`departing_target_name`), 콘솔 '오는 중' 타일 버튼. 예약 취소는 기존 [예약 취소].
- **[충전소로 복귀] 시 대기 예약 이어받기 (2026-12-01)**: 예전엔 충전소에 완전히 도킹 → 워커 종료 → `try_fulfill_reservations` 로 다시 출발(왕복 낭비). 이제 `send_end` 가 `end_by_user` 표시 → 메인 루프의 end 분기에서 `_continue_to_reservation_on_end`: 배터리 경고 없음·기준 이상 + 렉 모드 일치 + 점유 안 된 대기 예약(FIFO)이 있으면 `_take_next_reservation_if_continuable` 로 선점하고 바로 그 위치로 이동(도착 처리 동일), 실패·취소 시 예약 되돌리고 충전소로. `/poi/{id}/end` 응답 `message`("J4 예약이 기다리고 있어 충전소 대신 J4로…")를 태블릿 토스트로 표시. 강제 종료·호출 취소·이동 취소에는 적용 안 함.
- **배터리 저장 누락 수정 (2026-12-01)**: `robot_status` 를 아무도 채우지 않아(서버는 행 자체가 없었음) 호출 배터리 우선순위·20% 제외·예약 이어받기 배터리 확인이 전부 `None`=통과였음 → `dispatch_service.online_ips_cached` 의 라이브 조회 때 `_store_battery` 로 저장(boot_recovery 10초 점검 경로, 행 없으면 생성).
- **BESA 현장은 렉 없이 운영** → 태블릿 `RACK_CALL_ENABLED = false` 로 [렉 포함 호출] 버튼 숨김(코드는 유지).
- **태블릿 자동 새로고침**: 맵 저장으로 POI id 가 바뀌면 태블릿이 옛 POI_ID 로 '현재 위치 POI #979' 표시·엉뚱한 호출 → 10초마다 `/slots/{n}` 의 poi_id 와 `/tablet-version`(템플릿 mtime) 비교, 다르면 `location.reload()`.
- **서버 Wi-Fi(USB 동글 RTL88x2bu) 절전 해제**: `/etc/NetworkManager/conf.d/*powersave*` 가 `wifi.powersave = 3`(켜짐) + `s300` 프로필 default → 2(끔)로. ping 6~198ms 들쭉날쭉 → 평균 21ms·최대 70ms·손실 0.

### 경로 선(Virtual Track, 단방향/양방향) (2026-12-03, 배포 전)
- 맵 편집 툴바 **[↔ 경로 선]** — 포인트→포인트(빈 곳 클릭 시 경유 포인트 자동 생성) + 방향(→/←/↔). 선 클릭 → 편집 창(방향·주행 방식 `strict`·속도 `runSpeed`). DB `map_lines`(+`drive_strict`,`run_speed` — migration `001_map_lines_track_options.sql`).
- 동기화 시 `routers/map._build_track_overlay_features` 로 로봇 overlay 에 전송. **형식은 AutoXing 편집기로 그은 선을 로봇에서 읽어 확인**(`docs/autoxing_track_sample_map20.json`): `lineType "1"`=Track, `direction` 1=Forward(첫 점→끝 점)/3=Two-way, `driveType` "1"=Not strictly/"2"=Strictly, `runSpeed`, `detourRadius`. 역방향은 좌표를 뒤집어 Forward 로(direction 2 미검증). 경로 선은 **RCS 가 전부 관리**(동기화 때 로봇의 기존 track 제거 후 DB 기준으로).
- **가상벽 형식 수정**: AutoXing 가상벽 = `lineType "2"` (예전 RCS 는 `type "1"` 만 보내 로봇이 가상벽으로 인식 못 했을 가능성).
- 로봇이 선만 따라가려면 로봇 설정 `navigation.primary_planner` 를 `nav_fn` → **`graph`** 로 바꿔야 함(관련: `graph_planner.avoid_obstacles`, `no_reverse_penalty`). 아직 미변경 — 주행 테스트 때.
- ⚠ **AutoXing 편집기에서 로봇에 맵을 넣으면 클라우드의 옛 overlay 로 덮어씀** → 12/03 tp·tr 에서 J1~J11·C1·C2 가 사라짐 → RCS [동기화] 로 복구. AutoXing 편집기로 로봇 맵 저장 금지(필요 시 직후 RCS 동기화).

### 동기화·충전소 복귀 개선 (2026-12-04, 1.8)
- **가벼운 동기화**: `_sync_full_from_server` 가 로봇 맵별로 마지막에 보낸 지도 해시(`static/sync_state.json`, `_carto_hash`)를 기억 → 지도가 같으면 맵 PUT·로봇 재시작(2~3분, 포즈 리셋 위험) 없이 overlay PATCH + `_reselect_current_map_keep_pose` 만(method `light`, 수 초). 지도가 바뀌었거나 기록 없으면 기존 전체 교체. 프론트 `MapSyncModal` 은 `light`/`full_put` 이면 뒤이은 `sync-overlays` 생략(재시작 중 current-map 3회 실패하던 원인).
- 동기화 `effective_robot_map_id` 정의 순서 버그 수정(기존 오버레이 읽기가 매번 NameError).
- **원격 [충전소 복귀](`/remote/dock`)**: 예전엔 standard 이동 후 **무조건 8초 뒤 charge** → 멀리서 누르면 이동 중간에 charge 가 끼어들어 엉뚱한 방향(12/04 tr 이 J4 로 10m). 이제 standard 가 `succeeded` 일 때만 charge, 재클릭 시 이전 대기 무효(`_dock_gen`) + 남은 이동 취소.
- **[작업 강제 종료](`/remote/clear-dispatch`)**: 세션이 없어도 로봇에 남은 이동 + 대기 중 charge 까지 취소.
- 운영 교훈: J4 처럼 **가상벽에 1m 이내로 붙은 포인트는 로봇이 돌아 나오지 못해 멈춤** → 가상벽은 포인트에서 1.5m 이상.
- 12/04 새 맵 #21(BESAtest1, J1~J8·C1·C2) 로 전환 — 충전소(tp→C1 #1014, tr→C2 #1015)·램프 1~8·슬롯 1~8 재연결, 슬롯 9~11 삭제·램프 9~11 해제 (백업 `before_map21_relink_20261204_104732.sql.gz`). ⚠ **새 맵을 만들면 충전소·슬롯·램프 연결은 자동으로 안 옮겨감**.

### 경로 선 주행 테스트 결과 + RCS 교통 정리 (2026-12-04, 1.9)
- **최종 (12/04 오후): 로봇 graph planner + RCS 교통 정리(1.9.4) 로 운영** — tp·tr 모두 `navigation.primary_planner=graph`. nav_fn 은 `route_coordinates` 를 받아 저장만 하고 **무시**(지름길로 가로지름, detour 0 이어도 동일). graph 에선 RCS 가 준 우회 경로(J4→J5→J6→J7→J2)를 **선 따라 멈춤 없이** 주행(C2→J4 23초), J1→C1·J8→C2 도킹 성공, 계산 실패 없음. 왼쪽 가상벽 VW3 은 J5~J8 에서 0.78m 라 로봇이 0.2m/s 로 기어가서 삭제(남은 건 VW2).
- (오전) graph planner 단독 테스트 — RCS 교통 정리 없이: ① 로봇이 바라보는 방향으로 나가는 선이 없으면 `calculation_failed`(J4 위쪽 막다른 끝 — POI 방향을 아래로 바꿔 해결) ② 원인 불명 실패도 있음(J1→C1) ③ 선 밖 목적지 불가(`ending_point_not_in_ground` — 충전소까지 선 연결 필요) ④ **로봇끼리 비켜 가지 않음** — 한 줄 선에서 마주치면 0.8m 앞에서 교착, 목적지에 다른 로봇이 있으면 1.1m 앞에서 '도착'(succeeded) 처리.
- **`services/traffic.py`** — RCS 가 경로 선(`map_lines`) 그래프로 교통 정리: 먼저 출발한 로봇이 경로 포인트·선 예약 → 나중 로봇은 예약/정차 포인트를 피해 최단 경로(우회), 없으면(목적지 예약 중 등) 대기(태블릿 `warning` 배너 "🚦 …", 120초 넘으면 알람 DISPATCH_TRAFFIC). 경유 포인트 도착마다 지나온 구간 해제, 도착 시 그 포인트만 차지. 일직선(20° 미만 꺾임) 경유 포인트는 이동 명령 하나로 한 번에, 꺾이는 곳만 경유 명령. **(1.9.1) 경유 포인트에서 멈추지 않음** — `_pass_through` 가 `/tracked_pose` 로 경유 포인트 0.6m 이내에 들면 바로 다음 구간 명령(새 이동 명령이 진행 중 이동을 대체). **(1.9.2)** 0.6m→1.0m, **45° 이상 꺾이는 경유 포인트는 미리 꺾지 않고 포인트에서 다음 방향으로 제자리 회전 후 출발**(미리 꺾으면 공간 부족으로 0.9m 후진 — 로봇 `control.backward_movement_behavior=when_necessary`), 출발 전 60° 넘게 어긋나면 제자리 회전(`_face_toward` — nav_fn 은 보는 쪽으로 먼저 나감), 이동 중 8초 제자리면 같은 명령 재전송, **지나간 포인트 즉시 해제**(`_traffic_progress_watch`→`traffic.progress` — 위치로 경로상 구간을 찾아 포인트를 0.8m 지나면 해제, 예전엔 도착까지 경로 전체 점유로 2대 조합 34% 대기), **(1.9.3) 경로 전체를 이동 명령 하나로** — standard 이동에 `route_coordinates`("x1, y1, x2, y2, ...", 경로 포인트 좌표)+`detour_tolerance`(**0** — 0.5 면 경로 무시하고 대각선 지름길, env `ROUTE_DETOUR_M`) → 경유지마다 목표점(감속·지나침·J8 까지 갔다 되돌아옴) 없음. 로봇이 400 으로 거부하면 `create_move` 가 옵션 빼고 일반 이동으로 재시도. env `ROUTE_MOVE=0` 이면 예전 경유 방식. (1.9.4) 경로 방식에선 출발 전 회전 안 함 — `inplace_rotate` 를 줘도 돌지 않고 0.7m 직진(펌웨어 2.14.10). **원격(remote) 모드면 경고**(`REMOTE_MODE_MSG` — [직접 제어] 후 자동으로 안 돌아오면 모든 이동 명령을 받기만 하고 실행 안 함, 12/04 tr).
- 예: tp J1→J3 중 tr J4→J2 → 대기 → tp J3 도착 → tr J4→J5→J6→J7→J2 우회.
- `dispatch_service._move_to_poi` 가 모든 배차 이동에 적용(출발점: 차지 포인트→세션 current→충전소). 충전소 복귀(렉 없이)도 충전소까지 경유. 선 없는 맵·선에 안 이어진 출발/목적지는 예전처럼 바로 이동. 끄기: env `TRAFFIC=0`.
- 한계: 예약은 메모리(서버 재시작 시 awaiting_next 세션만 복구), [작업 강제 종료]된 로봇은 제자리에 있어도 점유로 안 잡음, 사람이 수동으로 옮긴 로봇은 모름.

### 점유 판정 규칙 (예약/호출 버그 수정)
- `crud/dispatch.occupied_poi_ids` : **떠나는 중인 로봇의 출발지 제외** — `returning` + **`moving` 이고 target 있음**(다른 POI로 이동 중이면 current 는 비워진 출발지). 이걸 안 빼면 방금 떠난 POI 호출/예약이 "점유중"으로 거부됨.

### 위치재조정 (relocalize) — 충전소 기준
- 충전소 POI 기준 포즈 = `position: [world_x + DOCKING_OFFSET·cos(yaw), world_y + DOCKING_OFFSET·sin(yaw), 0]`, **`ori = yaw`(POI 방향 그대로, 180° 뒤집지 않음)**. `DOCKING_OFFSET=0.3`.
- 이 펌웨어는 `GET /chassis/pose` 가 help 텍스트만 반환 → 현재 포즈는 **WS `/tracked_pose`**(`{pos:[x,y], ori}`)로 읽고, 설정은 `POST /chassis/pose`(`{position:[x,y,0], ori}`).
- 공용 함수 `boot_recovery.relocalize_with_check(robot_id)` (부팅 복구·동기화·수동 버튼 공용, `relocalize_robot_to_dock` 은 호환 래퍼). 수동: `POST /api/map/relocalize`.
- **(2026-10-23) 라이다 검증 위치재조정 — 충전소 POI 로 덮어쓰지 않음** (`services/pose_check.py`): 로봇 실시간 스캔(`/scan_matched_points2`)을 맵 이미지 벽에 겹쳐 '벽 일치율' 계산.
  ① 충전소 POI 가 로봇 영역 현재 맵 소속이 아니면 거부 ② 현재 위치 일치율 ≥70% 면 변경 없음(네트워크 순단을 부팅으로 착각한 boot_recovery 도 여기서 걸러짐) ③ 충전소 도킹 위치 ±60cm/±30° 탐색해 최적 위치 설정 ④ 최적도 <60% 면 설정 안 함.
  원인 실측: 맵17의 C1 충전소 포인트가 실제 충전기와 ~50cm 어긋나 있었고, 예전 방식은 그 오차를 그대로 로봇 위치에 주입(일치율 84% → 38%). 틀어진 위치(11%)에서 탐색 시 실제와 10cm/0° 이내로 복구 확인.

### 맵 원점 자동 보정(`_correct_map_grid_origin`) 가드 (2026-10-22)
- 버그: 매핑 결과가 로봇 맵으로 안 만들어져 `robot_map_id` 가 **예전 로봇 맵**에 연결되면, 맵 화면 열 때(`/api/map/default-map`) 보정이 예전 맵의 원점·그림으로 RCS 맵을 덮어씀 → 동기화가 틀린 원점을 로봇에 계속 전송("맵이 안 바뀜" + 좌표 13m 어긋남).
- 가드: ① 로봇 맵 `last_modified_time` < 매핑 `end_time` 이면 보정 안 함(다른 맵) ② 로봇 맵 그림이 RCS 저장 그림과 바이트 동일하면 보정 안 함(로봇이 RCS 데이터 그대로 보유 → RCS 원점이 기준, 동기화로 보내야 함).

### 부팅 후 자동 복구 (`boot_recovery.py`)
- 로봇 부팅(30초~1분)이 길어 부팅 직후 맵 미설정·위치 리셋되던 문제 대응.
- 10초 주기로 온라인 점검 → **오프라인→온라인 전환(부팅 완료)** 시: current-map 설정(안 맞을 때만) + 충전소 기준 위치재조정. **작업 중(활성 워커) 로봇 제외**(도킹 위치가 아닐 수 있음). `main.py` lifespan 에서 start/stop.
- 전제: **유휴 로봇 = 충전소 도킹 상태**.

### 동기화(sync) 위치 보존 + 맵 설정 안정화 (`routers/map.py`)
- `_reselect_current_map_keep_pose()` : current-map 재선택(overlay 리로드) 전 포즈 저장 → **설정 검증하며 최대 3회 재시도**(LTE 지연으로 맵 미설정 방지) → 포즈 복원.
- 동기화 후 **유휴(도킹) 로봇은 충전소 기준으로 자동 위치재조정**(작업 중 로봇은 저장/복원한 포즈 유지).

### POI 램프(경광등+부저) 연동 (2026-10)
- `server/` = 램프 보드(ESP32 릴레이) 제어 서버 — mDNS로 `vesa-lampN` 발견 + WSS 접속, REST `POST /boards/{name}/relays` (포트 8000, `server/fleet.yaml`). **보드와 같은 서브넷(192.168.30.x)에서 실행해야 mDNS 발견됨.**
- 램프 N번 = 보드 `vesa-lampN`. **현장 램프는 1·2번 채널을 같이 켜야 램프+부저 동작**(1번만 켜면 무반응 — 실측 확인) → `lamp_configs.channel=0`(ALL)이 기본. 설정은 DB `lamp_configs`(lamp_no, board_name, **ip_address**, channel, poi_id, is_enabled) — **DB가 램프 목록의 기준**(HeidiSQL로 직접 관리 가능). 램프 서버가 새 vesa-lampN 발견 시 행 자동 추가 + 빈 IP 자동 기입(기존 IP는 덮어쓰지 않고 불일치 시 화면 경고). 현재 램프 2대 — vesa-lamp1 @ 192.168.30.177 (channel 2 — 1·2번 릴레이가 엇갈려 배선돼 한쪽만 켜야 울림, 2026-10-29 실측), **vesa-lamp2 @ 192.168.30.178 (channel 2=2번 채널만)** — 보드마다 배선이 달라 새 램프는 1번만/2번만/동시를 각각 3초씩 켜 보고 울리는 쪽으로 `channel` 설정(2026-10-29 실측). 기존 DB엔 `ALTER TABLE lamp_configs ADD COLUMN ip_address VARCHAR(50) NULL AFTER board_name` 필요. **MAC 주소 `mac_address`**(2026-11-02 추가, 수동 기록 — IP가 바뀌어도 보드 식별용. PC `arp -a` 로 확인, PUT `{mac_address}` 는 `-`/`:`/붙여쓰기 모두 받아 `AA:BB:..` 로 정규화): `ALTER TABLE lamp_configs ADD COLUMN mac_address VARCHAR(17) NULL AFTER ip_address`.
- 동작: 로봇이 POI 도착 → 연결된 램프 ON / 그 POI를 떠날 때(다음 경유지 출발·종료·강제종료·예외) OFF. `dispatch_service._lamp_arrive/_lamp_leave` → `lamp_service`(단일 스레드 큐, 램프 서버 장애가 배차를 막지 않음).
- **로봇 태블릿 도착 알림**: 램프가 켜지면 `tablet-status.lamp_poi_id` 로 🔔 팝업 → **[도착 확인]**(`arrival-ack`) = 램프만 끔, 로봇은 그대로 대기. 이후 [확인 — 다음 위치로]로 출발. 앱은 WebView 라 재빌드 불필요(템플릿 `dispatch_robot_tablet.html`).
- **도착(정착) 감지 (2026-10-29 변경)**: 예전엔 목적지 0.15m 진입 순간 점등 → 로봇이 자리 잡느라 계속 움직이는 중에 울림. 지금은 `dispatch_service._watch_early_arrival` 이 `/tracked_pose` 로 **목적지 0.3m 이내에서 1초간 정지(1cm·1° 미만)** 를 감지하면 점등(멈추면 포즈가 안 와도 0.25초마다 판단), 못 잡으면 `succeeded` 시 `_lamp_arrive_once` 가 처리. 출발 직후 오탐 방지(한 번 0.5m 이상 멀어진 뒤에만). 태블릿 팝업·관제 알림은 램프 점등(lamp_on) 기준이라 같이 따라감. 배차 상태(awaiting_*) 전환은 기존대로 succeeded 후.
- 한 POI 에 램프 여러 대: `lamp_service._send_all` 이 보드별 명령을 **동시에** 전송(예전 순차 → 보드 응답 0.1~1초가 누적돼 [도착 확인] 후 1~2초 늦게 꺼짐, 2026-10-29). 도착/출발 작업 간 순서는 단일 `_executor` 가 보장.
- 서버 재시작 복구는 램프를 새로 켜지 않고 `lamp_service.adopt_lit` 로 실제 상태만 이어받음.
- [도착 확인] 후 램프 OFF 지연의 대부분은 **램프 보드(ESP32) Wi-Fi 절전** — 보드 명령 왕복 0.15~0.55초, 가끔 1.2초(ping 첫 패킷 0.26초→이후 0.05초). 근본 해결은 펌웨어 `WiFi.setSleep(false)`.
- **보드 이름 BESA 전환 (2026-10-29, 펌웨어 대기)**: 프로젝트명은 BESA 이나 램프 보드 **펌웨어가 `NAME vesa-lamp<1..64>` 만 허용**(`ERROR usage: NAME vesa-lamp<1..64>` 실측) → 보드·DB `board_name` 은 `vesa-lampN` 유지. 서버는 besa 준비 완료: RCS 정규식 `(besa|vesa)-lampN`, 램프 서버는 besa 이름 보드를 인증서 내 이름(`VESALAMP_TLS_NAME`, 기본 vesa-lamp1.local)으로 TLS 검증, DB 에 `besa-lampN` 으로 등록돼 있고 보드가 같은 번호 `vesa-lampN` 이면 자동으로 `NAME besa-lampN` 전송. → 펌웨어가 besa 이름을 허용하게 바뀌면 DB board_name 만 besa 로 바꾸면 보드까지 자동 전환.
- 램프 설정 화면: 보드 오프라인이면 자동으로 흐리게 + [켜기]/[끄기] 잠금(연결 포인트·사용은 설정 가능).
- RCS 설정 > **램프 설정** 탭에서 램프별 연결 포인트 선택·사용 여부·테스트 켜기/끄기. API `GET /api/lamps`, `PUT /api/lamps/{n}`, `POST /api/lamps/{n}/test`. **릴레이 직접 제어 프로그램**(2026-11-02, 사이트 아님): 루트 `램프_릴레이_제어.vbs` 더블클릭(콘솔 창 없이 실행, `.bat` 은 cmd 창이 잠깐 뜸). 보드별 릴레이 수 자동(fleet.yaml 등록 채널 수 — S3 1채널 보드는 1개) → `server/relay_tool.py`(tkinter, 표준 라이브러리만). 램프 서버(8000)에 직접 붙어 보드별 1번/2번 켜기·끄기, 1번/2번/동시 3초 테스트, 모두 끄기, 릴레이 상태 표시(2초 갱신), 명령·응답시간·실패 기록. 다른 램프 서버: `relay_tool.py http://IP:8000`.
- 백엔드 → 램프 서버 주소: 환경변수 `LAMP_API_URL` (기본 `http://127.0.0.1:8000`).
- **DB ↔ RCS ↔ 램프 서버 자동 동기화** (양방향, 10초 주기):
  - 램프 서버 → DB: 백엔드 `lamp_service.start_sync()`(lifespan) 가 `/boards` 를 읽어 새 vesa-lampN 을 `lamp_configs` 에 자동 등록 (화면 안 열어도 됨).
  - DB → 램프 서버: 램프 서버 `vesalamp/registry.py` 가 `GET /api/lamps/registry` 를 읽어 IP로 직접 접속(mDNS 안 닿는 망 대응). 행 삭제 시 접속 해제(mDNS로 발견된 보드는 유지).
  - **이름 검증**: 모든 보드가 인증서 공유 → IP 오타 시 다른 램프를 제어할 위험. 접속 직후 `STATUS` 의 `name=` 이 다르면 즉시 끊고 `error` 로 노출(RCS 화면 '연결 차단'), 같은 IP 재시도 안 함.
  - 램프 서버 환경변수: `VESALAMP_RCS_URL`(기본 http://127.0.0.1:8002, 빈 값=끔), `VESALAMP_BOARD_PORT`(5000), `VESALAMP_MDNS=0`(레지스트리만). 실행: `server/run_lamp.ps1`.

## 남은 작업

### VESA 모드 (완료)
- ~~`dispatch_sessions` 모델 + CRUD + 스키마~~
- ~~`dispatch_service` 워커 스레드 + threading.Event 기반 next/end~~
- ~~`/api/dispatch/*` 5개 엔드포인트~~
- ~~`dispatch_tablet.html` 태블릿 UI (POI 그리드, 점유 비활성, 2초 폴링)~~
- ~~서버 재시작 시 미완료 세션 복구 (`recover_on_startup`)~~
- ~~`interactive_relay` work_mode 추가~~
- ~~TabletApp URL 경로 `/api/dispatch/tablet/{id}`로 변경~~
- ~~`rcs_vesa_db` 마이그레이션 (18 테이블 + FK 22개 복원)~~

### VESA 모드 (미완료/테스트 필요)
- 3대 동시 운영 시 zone_guard / poi_lock 실전 충돌 시나리오 검증
- 태블릿 UI 실제 사용 후 UX 다듬기 (현재 폴링 2초 → 필요 시 WebSocket)
- 운영 중 작업자가 잘못된 POI를 누르는 경우의 백엔드 거부 로그/알림

### 프론트엔드 UI (미완료, 레거시 자동 모드용)
- 맵핑 시작 시 로봇 미연결 안내창
- 맵 저장 완료 후 해당 맵 자동 표시
- 영역 드롭다운 최신 선택

### Basic 정리 (선택 — VESA 분기됐으므로 우선순위 낮음)
- 레거시 라우터/페이지 정리 (`task`, `routes`, `schedules`) — 운영 안 쓰면 제거 검토
- 사이드바/타입에서 미사용 메뉴 정리
- ~~모니터링 좌측 하단 단일/배치 수동배차 패널 제거 (VESA에서 시작은 태블릿이 담당)~~ → `ActiveJobsPanel`만 유지
- ~~사이드바에서 "작업관리" 메뉴 제거~~ → 페이지 파일(`/tasks/page.tsx`)은 보존

## 미해결 이슈
- **LTE 유동 IP** — 로봇 라우터 WAN IP 가 재부팅마다 바뀜 → 실운영 전 고정 IP 또는 DDNS 필수. (매핑 등 대용량은 WiFi 권장)
- **뒷다리 검출 편차** — LG2 랙 뒷다리 근처 캐스터 간섭으로 depth 가 ±수 cm 흔들림. rack.specs 중앙값으로 완화하나 근본은 물리(캐스터 정리).
- `align_with_rack`에서 `rack_area_id` 사용 불가 (regionType 미확인 — AutoXing 문의 필요)
- `detectRackSize` REST API 없음 (SDK 전용 — AutoXing 문의 필요)
- 잭 다운 후 로봇 빠져나오기 시간 불확실 (고정 10초 대기 + 400 에러 시 5초 간격 재시도)
- `to_unload_point` J1 이동 미작동 이슈 확인 필요
- 맵 변경 시 경로 웨이포인트 POI ID 자동 매핑 필요 (레거시 자동 모드용 — VESA 영향 없음)

## 업무일지 양식

`작업일지.md`에 최신 날짜를 위쪽에 `## YYYY-MM-DD` 섹션으로 추가.

외부 보고용 양식:
```
Noah 일일 업무 보고 <YYYY.MM.DD>

1.RCS Basic VESA 모델 개발

- 작업 내용 1
- 작업 내용 2
- ...
```
