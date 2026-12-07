#!/usr/bin/env bash
# 서버배포.ps1 이 서버에서 실행하는 교체 단계: DB 백업 → DB 변경(migrations) 적용 → 새 버전 실행
#   bash server_update.sh <버전> [--skip-migrations]
# DB 변경이 하나라도 실패하면 새 버전을 띄우지 않고 멈춘다 (이전 버전이 계속 동작).
set -euo pipefail
cd "$(dirname "$0")"

VERSION_ARG="${1:?버전 필요}"
SKIP_MIGRATIONS="${2:-}"

set -a; . ./.env; set +a
DB_USER="${DB_USER:-root}"
DB_NAME="${DB_NAME:-rcs_vesa_db}"
db() { mysql -u"$DB_USER" -p"$DB_PASSWORD" -h127.0.0.1 "$@"; }

if db -e "use \`$DB_NAME\`" 2>/dev/null; then
  # 1) 백업
  bk="backup/before_${VERSION_ARG}_$(date +%Y%m%d_%H%M%S).sql.gz"
  mysqldump -u"$DB_USER" -p"$DB_PASSWORD" -h127.0.0.1 --single-transaction --routines "$DB_NAME" | gzip > "$bk"
  echo "DB 백업: $bk ($(du -h "$bk" | cut -f1))"

  # 2) DB 변경 적용 — migrations/*.sql 중 아직 적용 안 된 것만, 파일 이름 순서대로
  if [ "$SKIP_MIGRATIONS" != "--skip-migrations" ]; then
    db "$DB_NAME" -e "CREATE TABLE IF NOT EXISTS schema_migrations (
        filename VARCHAR(200) NOT NULL PRIMARY KEY,
        applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
      ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
    applied=0
    shopt -s nullglob
    for f in $(printf '%s\n' migrations/*.sql | sort); do
      name="$(basename "$f")"
      done_cnt="$(db -N "$DB_NAME" -e "SELECT COUNT(*) FROM schema_migrations WHERE filename='${name//\'/}'")"
      [ "$done_cnt" = "0" ] || continue
      echo "DB 변경 적용: $name"
      if ! db "$DB_NAME" < "$f"; then
        echo "DB 변경 실패: $name — 새 버전 실행 중단 (이전 버전 유지). 복원용 백업: $bk" >&2
        exit 1
      fi
      db "$DB_NAME" -e "INSERT INTO schema_migrations (filename) VALUES ('${name//\'/}')"
      applied=$((applied + 1))
    done
    echo "DB 변경: 새로 적용 ${applied}건"
  else
    echo "DB 변경: 되돌리기라 생략"
  fi
else
  echo "DB $DB_NAME 없음 — 백업·DB 변경 생략 (백엔드가 시작하며 테이블 생성)"
fi

# 3) 새 버전 실행
docker compose up -d --remove-orphans
