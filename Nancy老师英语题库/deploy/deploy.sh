#!/usr/bin/env bash
# =====================================================================
# Nancy 老师英语题库 · 一键生产部署脚本
#
# 功能：校验环境与 .env → 启动 Docker MySQL → 安装并启动 systemd 服务
#       → 本机健康检查 → 输出后续手动步骤（域名/HTTPS/建账号）
#
# 用法：在项目根目录执行  ./deploy/deploy.sh
# 注意：脚本会调用 sudo 写入 systemd unit，需要当前用户有 sudo 权限。
# =====================================================================
set -euo pipefail

# ---------- 路径与基础变量 ----------
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="teach-web"
ENV_FILE="${PROJECT_DIR}/.env"
UNIT_TEMPLATE="${PROJECT_DIR}/deploy/teach-web.service.example"
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"

# 运行服务的系统用户：优先取执行 sudo 的用户，避免以 root 跑应用
RUN_USER="${SUDO_USER:-$(id -un)}"

log()  { echo -e "\033[1;32m[部署]\033[0m $*"; }
warn() { echo -e "\033[1;33m[警告]\033[0m $*"; }
die()  { echo -e "\033[1;31m[失败]\033[0m $*" >&2; exit 1; }

# ---------- 1. 环境检查：docker / docker compose ----------
command -v docker >/dev/null 2>&1 || die "未检测到 docker，请先安装 Docker Engine（见 deploy/部署指南.md 第二节）"
docker compose version >/dev/null 2>&1 || die "未检测到 docker compose v2，请升级 Docker 或单独安装 compose 插件"
log "docker 与 docker compose 可用：$(docker --version | head -n1)"

# ---------- 2. 校验 .env 存在且包含必填项 ----------
[ -f "$ENV_FILE" ] || die "缺少 ${ENV_FILE}，请先执行 cp .env.example .env 并填写配置"
source_env() { set -a; . "$ENV_FILE"; set +a; }
source_env

MISSING=()
for KEY in MYSQL_ROOT_PASSWORD MYSQL_DB MYSQL_USER MYSQL_PASSWORD; do
  [ -n "${!KEY:-}" ] || MISSING+=("$KEY")
done
if [ "${#MISSING[@]}" -gt 0 ]; then
  die ".env 缺少必填项：${MISSING[*]}。请在 ${ENV_FILE} 中补齐后重试"
fi
log ".env 必填项齐全：MYSQL_ROOT_PASSWORD / MYSQL_DB / MYSQL_USER / MYSQL_PASSWORD"

# ---------- 3. 安全校验：弱密码 / AUTO_ADMIN 红线 ----------
WEAK=()
[ "$MYSQL_ROOT_PASSWORD" = "root123456" ]  && WEAK+=("MYSQL_ROOT_PASSWORD 仍为示例默认值 root123456")
[ "$MYSQL_ROOT_PASSWORD" = "请修改root密码" ] && WEAK+=("MYSQL_ROOT_PASSWORD 未修改")
[ "$MYSQL_PASSWORD" = "teach123456" ]      && WEAK+=("MYSQL_PASSWORD 仍为示例默认值 teach123456")
[ "$MYSQL_PASSWORD" = "请修改用户密码" ]   && WEAK+=("MYSQL_PASSWORD 未修改")
if [ "${#WEAK[@]}" -gt 0 ]; then
  warn "检测到弱密码，公网部署前必须改为 16 位以上强密码："
  for w in "${WEAK[@]}"; do warn "  - $w"; done
  die "请修改 .env 后重新执行本脚本"
fi
log "数据库密码已修改，非示例默认值"

if [ "${AUTO_ADMIN:-}" != "0" ]; then
  warn "AUTO_ADMIN=${AUTO_ADMIN:-未设置}：免登录管理员模式仅限本机使用！"
  warn "公网部署必须设 AUTO_ADMIN=0 并创建正式教师账号，否则任何人可打开网址直接获得管理员权限。"
  die "安全红线：请先在 .env 中设置 AUTO_ADMIN=0 再部署"
fi
log "AUTO_ADMIN=0 已确认，账号登录模式"

# ---------- 4. 启动 Docker MySQL 并等待健康 ----------
log "启动 MySQL 容器（docker compose up -d --wait）..."
docker compose -f "${PROJECT_DIR}/docker-compose.yml" up -d --wait
log "MySQL 容器已启动且健康检查通过"

# ---------- 5. 写入并启用 systemd 服务 ----------
[ -f "$UNIT_TEMPLATE" ] || die "缺少 unit 模板 ${UNIT_TEMPLATE}"
log "写入 systemd unit：${UNIT_PATH}（运行用户：${RUN_USER}）"
sed -e "s#/opt/teach-web#${PROJECT_DIR}#g" \
    -e "s/^User=.*/User=${RUN_USER}/" \
    -e "s/^Group=.*/Group=${RUN_USER}/" \
    "$UNIT_TEMPLATE" | sudo tee "$UNIT_PATH" >/dev/null

sudo systemctl daemon-reload
sudo systemctl enable --now "${SERVICE_NAME}.service"
log "systemd 服务 ${SERVICE_NAME} 已安装并启动（enable --now）"

# ---------- 6. 本机健康检查 ----------
log "健康检查 http://127.0.0.1:8765/ ..."
OK=0
for i in $(seq 1 15); do
  if curl -sf -o /dev/null "http://127.0.0.1:8765/"; then OK=1; break; fi
  sleep 2
done
[ "$OK" -eq 1 ] || die "应用未就绪，请查看日志：journalctl -u ${SERVICE_NAME} -n 50 --no-pager"
log "应用健康检查通过，服务已在 127.0.0.1:8765 就绪"

# ---------- 7. 后续手动步骤提示 ----------
cat <<EOF

========================================================
部署完成！后续请手动完成（详见 deploy/部署指南.md）：

  1. 域名解析：A 记录指向本服务器公网 IP
  2. Nginx 反代：复制 deploy/nginx.conf.example 到
     /etc/nginx/sites-available/ 并替换域名，nginx -t 后 reload
  3. HTTPS 证书：sudo certbot --nginx -d 你的域名
  4. 创建正式教师账号：打开 https://域名/ 注册第一个教师账号
  5. 配置每日备份 cron（backup_mysql.sh，每日 02:30）
  6. 防火墙只放行 22/80/443，MySQL 3307 不对公网开放

查看应用日志：journalctl -u ${SERVICE_NAME} -f
========================================================
EOF
