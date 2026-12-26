#!/bin/bash
# Agent 开发早报 → Surge 发布脚本
# 作用：构建静态站点并把 public/ 部署到 fde-news.surge.sh
# 用法：bash deploy_surge.sh
# Canonical runtime: Linux box (/home/box/projects/agent-morning-report)
set -e
cd "$(dirname "$0")"

# Ensure common user npm global bin is on PATH (surge often lands here)
export PATH="$HOME/.local/bin:$PATH"

# 0a. 模型排行榜数据（aihot.news/leaderboard → data/leaderboard.json）
#     1 小时内已成功抓过则跳过（避免与 PROMPT 第 5 步重复抓取）；失败不阻塞，保留上次数据继续部署。
#     设 SKIP_LEADERBOARD_FETCH=1 可完全跳过。
if [ "${SKIP_LEADERBOARD_FETCH:-0}" != "1" ]; then
  python3 fetch_leaderboard.py --max-age 3600 \
    || echo "[deploy] WARN: fetch_leaderboard.py 退出码 $?，沿用上次排行榜数据继续部署" >&2
fi

# 0b. 过去 48 小时热点（aihot.news/hot → data/hot.json）
#     同样 --max-age 3600；失败不阻塞。设 SKIP_HOT_FETCH=1 可跳过。
if [ "${SKIP_HOT_FETCH:-0}" != "1" ]; then
  python3 fetch_hot.py --max-age 3600 \
    || echo "[deploy] WARN: fetch_hot.py 退出码 $?，沿用上次热点数据继续部署" >&2
fi

# 0c. a16z AI 应用百强（每周一次）。距上次成功抓取不足 7 天则跳过；失败不阻塞，保留上次数据。
#     设 SKIP_APPS_FETCH=1 可完全跳过。
if [ "${SKIP_APPS_FETCH:-0}" != "1" ]; then
  python3 fetch_a16z_apps.py --max-age 604800 \
    || echo "[deploy] WARN: fetch_a16z_apps.py 退出码 $?，沿用上次应用榜数据继续部署" >&2
fi

# 1. 构建静态站点（reports/*.md → public/，含首页热点 + leaderboard.html + apps.html；构建本身不联网）
(python3 build_site.py || python build_site.py)

# 2. 载入 Surge 凭据（仅 token 即可，Surge 依 token 自动识别账号）
if [ -f .surge.env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.surge.env
  set +a
fi

DOMAIN="fde-news.surge.sh"

# 3. Resolve surge CLI (Linux PATH / npx; no Windows binary path)
if command -v surge >/dev/null 2>&1; then
  SURGE_CMD=(surge)
elif command -v npx >/dev/null 2>&1; then
  SURGE_CMD=(npx --yes surge)
else
  echo "ERROR: surge not found. Install with: npm i -g surge" >&2
  exit 1
fi

# 4. 部署
"${SURGE_CMD[@]}" --domain "$DOMAIN" ./public
echo "DEPLOYED_URL=https://$DOMAIN"
