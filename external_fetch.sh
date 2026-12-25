#!/usr/bin/env bash
# ============================================================
# DeepModeling 外部平台内容抓取 + 贡献者近况分析
#
# 1. 从 data/contributor_profiles.json 读每个贡献者的博客/知乎，
#    抓「链接 + 标题 + 摘要 + 时间」，落盘到 data/external_activities.db。
# 2. 对「社区活跃榜榜单成员」里的人，若有当天新增动向，调 LLM 生成近况分析。
#
# 知乎需要登录 Cookie（.zhihu.env）；LLM 用 .env 的 COMMUNITY_DEEPSEEK_*。
#
# 生产定时任务（北京时间）：凌晨抓一次，抓完立刻分析。
#   crontab 示例： 30 2 * * * cd ~/DeepModeling_contributors && ./external_fetch.sh
# ============================================================

set -u

cd "$(dirname "$0")"

PYTHON="$(pwd)/.venv/bin/python3.12"
export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1

mkdir -p logs
LOG="logs/external-fetch.log"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG"
}

# 知乎 Cookie：.zhihu.env 里是 ZHIHU_Z_C0=... 和 ZHIHU_D_C0=...
ZHIHU_COOKIE=""
if [ -f .zhihu.env ]; then
    source .zhihu.env
    if [ -n "${ZHIHU_Z_C0:-}" ] && [ -n "${ZHIHU_D_C0:-}" ]; then
        ZHIHU_COOKIE="z_c0=${ZHIHU_Z_C0}; d_c0=${ZHIHU_D_C0}"
    fi
fi
export ZHIHU_COOKIE

# DeepSeek 配置：只取 insight 需要的 key，不 source 整个 .env
# （.env 里有中文变量名，source 会触发 "command not found" 报错）
if [ -f .env ]; then
    for _k in COMMUNITY_DEEPSEEK_API_KEY COMMUNITY_DEEPSEEK_MODEL; do
        _v="$(grep "^${_k}=" .env | head -1 | cut -d= -f2-)"
        if [ -n "$_v" ]; then
            export "$_k=$_v"
        fi
    done
fi

log "=============================================="
log "start external fetch"

if "$PYTHON" -m contributors.external_fetch >> "$LOG" 2>&1; then
    log "external fetch ok"
else
    code=$?
    log "external fetch failed (non-fatal), exit ${code}"
fi

# 抓取后跑近况分析（有新增才触发 LLM，无新增不花钱）
log "start insight analysis"
if "$PYTHON" -m contributors.insight >> "$LOG" 2>&1; then
    log "insight analysis ok"
else
    code=$?
    log "insight analysis failed (non-fatal), exit ${code}"
fi