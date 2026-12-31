#!/bin/bash
cd "$(dirname "$0")"

# 读取 .env
if [ -f .env ]; then
  set -a
  . ./.env
  set +a
fi

URL="http://127.0.0.1:8765"

if curl -s -m 1 "$URL" >/dev/null 2>&1; then
  echo "题库服务已经在运行，正在打开浏览器..."
  open "$URL"
  exit 0
fi

if [ "$DB_ENGINE" = "mysql" ]; then
  if ! docker info >/dev/null 2>&1; then
    echo "Docker 尚未启动，正在启动 Docker Desktop..."
    open -a Docker
    for i in $(seq 1 30); do
      docker info >/dev/null 2>&1 && break
      sleep 2
    done
    if ! docker info >/dev/null 2>&1; then
      echo "无法连接 Docker，请先手动启动 Docker Desktop 后重试。"
      exit 1
    fi
  fi
  echo "正在启动 MySQL 数据库容器..."
  docker compose up -d db
  for i in $(seq 1 40); do
    if docker compose exec -T db mysqladmin ping -h 127.0.0.1 -u root -p"$MYSQL_ROOT_PASSWORD" --silent >/dev/null 2>&1; then
      break
    fi
    sleep 2
  done
  echo "正在检查并迁移原有题库数据..."
  python3 migrate_sqlite_to_mysql.py
fi

echo "正在启动 Nancy 老师英语题库（默认管理员，无需登录）..."
echo "打开地址：$URL"
(sleep 1; open "$URL" >/dev/null 2>&1 &)
python3 server.py
