# DB 변경(migrations)

현장 서버 DB 는 **절대 노트북 DB 로 통째로 덮어쓰지 않는다**(현장 맵·POI·설정·이력 유실).
구조가 바뀌면 여기 SQL 파일을 추가 → `서버배포.ps1` 이 배포 때 자동 적용한다.

## 언제 필요한가
| 변경 | 필요? |
|---|---|
| 새 테이블 (새 모델 클래스) | 불필요 — 백엔드 시작 시 `create_all` 이 자동 생성 |
| 기존 테이블에 컬럼 추가/변경/삭제, 인덱스, 데이터 일괄 수정 | **필요** |

## 규칙
1. 파일 이름: `번호_설명.sql` — 번호 순서대로 적용된다. 예) `001_lamp_add_note.sql`, `002_robots_add_floor.sql`
2. **한 번 서버에 적용된 파일은 수정하지 말 것** — 이미 적용된 파일은 다시 실행되지 않는다. 고칠 게 있으면 새 번호로 추가.
3. 가능하면 **두 번 실행돼도 안전하게** 작성 (MariaDB 지원):
   ```sql
   ALTER TABLE lamp_configs ADD COLUMN IF NOT EXISTS note VARCHAR(200) NULL;
   ALTER TABLE lamp_configs DROP COLUMN IF EXISTS old_col;
   CREATE INDEX IF NOT EXISTS ix_robot_ip ON robots (ip_address);
   ```
4. 노트북 개발 DB 에도 같은 SQL 을 직접 실행해 둘 것 (개발 DB 는 자동 적용 안 됨).

## 동작
- 배포 시: **DB 백업** → 아직 적용 안 된 파일만 순서대로 실행 → `schema_migrations` 테이블에 기록 → 새 버전 실행
- 하나라도 실패하면 **새 버전을 띄우지 않고 멈춤** (이전 버전 계속 동작). 백업 파일: 서버 `~/besa-rcs/backup/before_<버전>_<시각>.sql.gz`
- 적용 이력 확인: `SELECT * FROM schema_migrations;`
- `-Rollback` 때는 DB 변경을 실행하지 않는다.
