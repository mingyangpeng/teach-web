#!/bin/bash
# 一键备份 Docker MySQL 数据库（保留最近 14 份）
cd "$(dirname "$0")" || exit 1
set -a
[ -f .env ] && . ./.env
set +a

DB="${MYSQL_DB:-teach_web}"
STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p backups
OUT="backups/${DB}-${STAMP}.sql"

if ! docker compose exec -T db mysqldump -u root -p"$MYSQL_ROOT_PASSWORD" \
  --single-transaction --default-character-set=utf8mb4 --routines --triggers "$DB" > "$OUT"; then
  rm -f "$OUT"
  echo "备份失败，请确认 Docker 数据库容器正在运行。"
  exit 1
fi

echo "备份完成：$OUT（$(wc -c < "$OUT") 字节）"
ls -1t backups/${DB}-*.sql | tail -n +15 | xargs -r rm -f
