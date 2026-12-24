#!/usr/bin/env bash
# 从这台 Mac 把 store-daily 同步到局域网 VPS，并在那边重建容器。
# 用法：
#   ./scripts/sync_to_vps.sh                  # 只同步代码，不覆盖远端库（默认）
#   VPS_USER=ubuntu ./scripts/sync_to_vps.sh
#   ./scripts/sync_to_vps.sh --no-db          # 同上，显式不覆盖库
#   ./scripts/sync_to_vps.sh --with-db        # 用本机库覆盖远端（本机必须是最新生产库）
#   ./scripts/sync_to_vps.sh --setup-only     # 只拷文件，不 docker compose
#
# 2026-09-01：本机 data/store_daily.db 是过期测试库，裸跑脚本曾把生产库盖掉。
# 以后日常部署只推代码。真要推库必须显式 --with-db。

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
SYNC_DB=0
SETUP_ONLY=0
SNAPSHOT_DB=""
cleanup_snapshot() {
  if [[ -n "${SNAPSHOT_DB}" && -f "${SNAPSHOT_DB}" ]]; then
    rm -f -- "${SNAPSHOT_DB}"
  fi
}
trap cleanup_snapshot EXIT

for arg in "$@"; do
  case "$arg" in
    --no-db) SYNC_DB=0 ;;
    --with-db) SYNC_DB=1 ;;
    --setup-only) SETUP_ONLY=1 ;;
    *)
      echo "未知参数: $arg" >&2
      exit 1
      ;;
  esac
done

# 生产只跑 main。测试分支（如 feat/province-advance-invoice）只对测试实例，
# 误推到生产会换掉业务口径（例如 12 月全省版的「顺差让利不再自动入垫资」）。
CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo '')"
if [[ "$CURRENT_BRANCH" != "main" && "${ALLOW_BRANCH:-0}" != "1" ]]; then
  echo "当前分支是 ${CURRENT_BRANCH:-未知}，不是生产分支 main——已拦住，不往生产推。" >&2
  echo "测试分支请走测试实例；确实要推这个分支：ALLOW_BRANCH=1 ./scripts/sync_to_vps.sh" >&2
  exit 1
fi

# 部署门禁：lint + 类型 + 测试全过才推。约 75 秒。
echo "→ 部署前检查"
PY="./.venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="python3"
fi
"$PY" -m pytest -q
if [ -x "./.venv/bin/ruff" ]; then
  ./.venv/bin/ruff check . || exit 1
elif command -v ruff >/dev/null 2>&1; then
  ruff check . || exit 1
else
  echo "  (未装 ruff，跳过)"
fi
if [ -x "./.venv/bin/mypy" ]; then
  ./.venv/bin/mypy || exit 1
elif command -v mypy >/dev/null 2>&1; then
  mypy || exit 1
else
  echo "  (未装 mypy，跳过)"
fi

if [[ ! -f .env ]]; then
  echo "本机还没有 .env，先从示例生成一个（请再改 STORE_DAILY_SECRET）：" >&2
  cp .env.example .env
  SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  if [[ "$(uname)" == "Darwin" ]]; then
    sed -i '' "s/STORE_DAILY_SECRET=replace-with-random-secret/STORE_DAILY_SECRET=${SECRET}/" .env
  else
    sed -i "s/STORE_DAILY_SECRET=replace-with-random-secret/STORE_DAILY_SECRET=${SECRET}/" .env
  fi
  echo "已写入 .env（密钥已随机生成）。" >&2
fi

# 命令行/环境变量优先于 .env（否则 .env 里的 VPS_HOST 会盖掉灾备机地址）
_OVERR_VPS_HOST="${VPS_HOST-}"
_OVERR_VPS_USER="${VPS_USER-}"
_OVERR_VPS_DIR="${VPS_DIR-}"
_OVERR_VPS_SSH_PORT="${VPS_SSH_PORT-}"
_OVERR_CADDY_PORT="${CADDY_PORT-}"

set -a
# shellcheck disable=SC1091
. ./.env
set +a

VPS_HOST="${_OVERR_VPS_HOST:-${VPS_HOST:-}}"
VPS_USER="${_OVERR_VPS_USER:-${VPS_USER:-root}}"
VPS_DIR="${_OVERR_VPS_DIR:-${VPS_DIR:-/opt/store-daily}}"
VPS_SSH_PORT="${_OVERR_VPS_SSH_PORT:-${VPS_SSH_PORT:-22}}"
CADDY_PORT="${_OVERR_CADDY_PORT:-${CADDY_PORT:-8099}}"
if [[ -z "${VPS_HOST}" ]]; then
  echo "请在 .env 或环境变量里设置 VPS_HOST" >&2
  exit 1
fi

REMOTE="${VPS_USER}@${VPS_HOST}"
SSH=(ssh -o ConnectTimeout=12 -o BatchMode=yes -p "${VPS_SSH_PORT}")
RSYNC_SSH="ssh -o ConnectTimeout=12 -o BatchMode=yes -p ${VPS_SSH_PORT}"
echo "同步到 ${REMOTE}:${VPS_DIR} (ssh ${VPS_SSH_PORT})"
if [[ "${SYNC_DB}" == "1" ]]; then
  echo "⚠ 将用本机 data/store_daily.db 覆盖远端生产库。本机必须是最新生产快照，否则会冲掉线上数据。" >&2
else
  echo "只同步代码，不覆盖远端库（默认）。真要推库：./scripts/sync_to_vps.sh --with-db"
fi
chmod +x scripts/write_version.sh
./scripts/write_version.sh

"${SSH[@]}" "${REMOTE}" "mkdir -p '${VPS_DIR}/data' '${VPS_DIR}/scripts' '${VPS_DIR}/caddy'"

# A live WAL database must never be copied as just its main file.  Ask SQLite's
# backup API for a consistent temporary image, then rsync that image only.
if [[ "${SYNC_DB}" == "1" ]]; then
  SNAPSHOT_DB="$(mktemp "${ROOT}/data/.sync_snapshot.XXXXXX.db")"
  python3 - "${ROOT}/data/store_daily.db" "${SNAPSHOT_DB}" <<'PY'
import sqlite3, sys
source, target = sys.argv[1:]
with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
    src.backup(dst)
PY
  chmod 600 "${SNAPSHOT_DB}"
fi

RSYNC=(
  rsync -az --delete
  -e "${RSYNC_SSH}"
  --exclude '.venv/'
  --exclude '__pycache__/'
  --exclude '.pytest_cache/'
  --exclude '.ruff_cache/'
  --exclude '.git/'
  --exclude '.DS_Store'
  --exclude 'data/*.db'
  --exclude 'data/*.db-shm'
  --exclude 'data/*.db-wal'
  --exclude 'data/backups/'
  --exclude 'data/uploads/'
  --exclude 'app/stores_seed_local.py'
  --filter 'P app/stores_seed_local.py'
  --exclude 'app/stores_v5_seed.py'
  --filter 'P app/stores_v5_seed.py'
)

SYNC_SOURCES=(./app ./caddy ./scripts ./tests \
  Dockerfile docker-compose.yml docker-entrypoint.sh requirements.txt wsgi.py README.md VERSION .gitignore)
"${RSYNC[@]}" \
  "${SYNC_SOURCES[@]}" \
  Dockerfile docker-compose.yml docker-entrypoint.sh requirements.txt wsgi.py README.md VERSION .gitignore \
  "${REMOTE}:${VPS_DIR}/"

# .env 属于每台机器自己：只在远端还没有时用它初始化，之后一律以服务端为准。
# 2026-09-21 事故：这里无条件 rsync .env，把服务端手改的 STORE_DAILY_SECURE=0
# 盖回本机的 1，明文 HTTP 下登录 Cookie 被浏览器丢弃 → 所有人都登不进去。
if "${SSH[@]}" "${REMOTE}" "test -f '${VPS_DIR}/.env'"; then
  echo "远端 .env 保持不动（以服务端为准，不再覆盖）"
else
  echo "远端还没有 .env，用本机这份初始化一次"
  rsync -az -e "${RSYNC_SSH}" .env "${REMOTE}:${VPS_DIR}/.env"
fi

if [[ "${SYNC_DB}" == "1" ]]; then
  rsync -az -e "${RSYNC_SSH}" --chmod=F600 "${SNAPSHOT_DB}" "${REMOTE}:${VPS_DIR}/data/store_daily.db" \
    || rsync -az -e "${RSYNC_SSH}" "${SNAPSHOT_DB}" "${REMOTE}:${VPS_DIR}/data/store_daily.db"
fi

# docs 可选
if [[ -d docs ]]; then
  rsync -az -e "${RSYNC_SSH}" docs/ "${REMOTE}:${VPS_DIR}/docs/"
fi

if [[ "${SETUP_ONLY}" == "1" ]]; then
  echo "文件已拷完。到 VPS 上执行："
  echo "  ssh -p ${VPS_SSH_PORT} ${REMOTE}"
  echo "  cd ${VPS_DIR} && ./scripts/deploy_vps.sh"
  exit 0
fi

"${SSH[@]}" "${REMOTE}" "cd '${VPS_DIR}' && chmod +x scripts/*.sh && ./scripts/deploy_vps.sh"
echo
# 部署后把完整 git 历史推送到 offsite 备份机（代码灾备）。
# 备份机（手机）可能休眠/换隐私 MAC 不可达：灾备失败不应拦住后面的 VERSION 自动提交。
if ! ./scripts/backup_code.sh; then
  echo "警告: 代码灾备推送未完成（备份机不可达？），部署本身不受影响" >&2
fi

# 部署成功后自动提交 VERSION 保留痕迹，保持工作区干净。
# 只提交 VERSION；代码改动仍需你手动提交（部署前）。
if git rev-parse --git-dir >/dev/null 2>&1 \
   && ! git diff --quiet VERSION \
   && git rev-parse --verify HEAD >/dev/null 2>&1; then
  VERLINE="$(sed -n '1p' VERSION | tr -d '\r')"
  git add VERSION
  if git -c user.name='pi-deploy' -c user.email='pi-deploy@local' \
       commit --no-verify -q -m "升版本 ${VERLINE}（部署后自动提交）"; then
    echo "→ 已自动提交 VERSION: ${VERLINE}"
  else
    echo "  (VERSION 自动提交失败，见上)" >&2
    exit 1
  fi
else
  echo "  (VERSION 无改动或不在 git 仓库，跳过自动提交)"
fi
PORT="${CADDY_PORT:-8099}"
echo "目标机本机健康检查: ssh -p ${VPS_SSH_PORT} ${REMOTE} curl -s http://127.0.0.1:${PORT}/health"
echo "若 CADDY_BIND=0.0.0.0 可试: http://${VPS_HOST}:${PORT}"
