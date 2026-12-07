#!/usr/bin/env bash
# 서버 DB 매일 자동 백업 (cron 03:00) — backup/daily_YYYYMMDD.sql.gz, 14일 보관
# 배포 직전 백업(before_*)은 60일 보관
set -euo pipefail
cd "$(dirname "$0")"
set -a; . ./.env; set +a
mkdir -p backup
f="backup/daily_$(date +%Y%m%d).sql.gz"
mysqldump -u"${DB_USER:-root}" -p"$DB_PASSWORD" -h127.0.0.1 --single-transaction --routines "${DB_NAME:-rcs_vesa_db}" | gzip > "$f.tmp"
mv "$f.tmp" "$f"
find backup -name 'daily_*.sql.gz' -mtime +14 -delete
find backup -name 'before_*.sql.gz' -mtime +60 -delete
echo "$(date '+%F %T') 백업 완료 $f ($(du -h "$f" | cut -f1))"
