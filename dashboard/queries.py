"""看板数据查询：只读 SQLite 连接 + 内存聚合。

不复用 EventStore：它的 __init__ 会 init_schema()（写库、可能 ALTER TABLE）、
_quarantine_if_corrupt()（损坏时改名重建空库），且连接没设
check_same_thread=False。看板是只读的，不该写，也不该跟每天跑的 fetch 任务
抢写锁或触发误判。这里用 sqlite3.connect(..., mode=ro) 另开只读连接，每请求
新建（本地文件开销可忽略）。

event_time 时区格式不统一（commit 混杂 Z 结尾与 +08:00 偏移，PR/issue 全是
Z）。字符串比较排序会排错，所以查出来后一律用 datetime.fromisoformat 解析
成 aware datetime 再比较/排序，不依赖 SQL 层面的字符串边界。
"""
import csv
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

CST = timezone(timedelta(hours=8))

try:
    # 复用日报的排除名单，避免两处各维护一份而慢慢跑偏
    from contributors.repos import EXCLUDED_REPOS
except Exception:  # noqa: BLE001
    # contributors 包依赖 requests，看板本身只用标准库。真缺了也不该起不来，
    # 退回硬编码同一份内容（与 repos.py:EXCLUDED_REPOS 保持一致）。
    # 保持 dict 而非 set：两条路径类型一致，将来若有人按 key 取排除理由，
    # 回退路径不会变成 TypeError。看板只用 in 判断，value 留空即可。
    EXCLUDED_REPOS = {".github": "", "lammps": ""}

try:
    # 趣味奖项要排除机器人（否则第一名是 njzjz-bot / dependabot / copilot）。
    # identity.py 只依赖 re + typing，纯标准库，看板引它不会拖进 requests。
    from contributors.identity import is_bot as _is_bot, is_ai_assistant as _is_ai
except Exception:  # noqa: BLE001
    # 兜底：identity 缺了不该让看板起不来，退回同一条硬规则（与 identity 一致：
    # 只认 [bot] 后缀 + 显式黑名单，禁止子串匹配）。
    _BOT_BLOCKLIST = {"njzjz-bot", "dependabot", "dependabot-preview",
                      "renovate", "renovate-bot", "codecov", "codecov-io",
                      "pre-commit-ci", "github-actions", "web-flow",
                      "deepmodeling-bot"}
    _AI_LOGINS = {"copilot", "copilot-swe-agent", "copilot-pull-request-reviewer",
                  "claude", "devin-ai-integration", "cursoragent", "codex"}

    def _is_bot(login, name="", email=""):  # noqa: ARG001
        for c in (login, name):
            if c:
                low = c.strip().lower()
                if low.endswith("[bot]") or low in _BOT_BLOCKLIST:
                    return True
        return False

    def _is_ai(login, name=""):  # noqa: ARG001
        for c in (login, name):
            if c and c.strip().lower() in _AI_LOGINS:
                return True
        return False


@dataclass
class EventRow:
    kind: str
    repo: str
    number: Optional[int]
    sha: Optional[str]
    title: str
    url: str
    author_login: Optional[str]
    event_time: str
    event_dt: datetime
    state: Optional[str]


def _parse_time(iso: str) -> Optional[datetime]:
    """统一解析成 aware UTC datetime。解析失败返回 None（调用方过滤掉）。

    Z 结尾不是 fromisoformat 原生支持的写法（3.11 之前），统一换成 +00:00。
    """
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


def open_readonly(path: str) -> sqlite3.Connection:
    """只读打开事件库。文件不存在时 sqlite3 的 mode=ro 会直接报错，符合预期
    （看板没有数据就该显式失败，不该静默建一个空库）。
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def query_events(conn: sqlite3.Connection, start: datetime, end: datetime) -> list:
    """取全表事件，按 Python 侧解析后的 event_time 落在 [start, end) 内的。

    全表拉取而非 SQL WHERE 过滤：event_time 的字符串比较不可靠（时区格式
    不统一），必须解析后再比较。数据量 1.7 万行/9MB，整表读入内存可忽略不计，
    参见规划文档「没有的（要自己写）」一节。
    """
    rows = conn.execute(
        "SELECT kind, repo, number, sha, title, url, author_login, "
        "event_time, state FROM events"
    ).fetchall()
    out = []
    for r in rows:
        if r["repo"] in EXCLUDED_REPOS:
            continue  # .github 是组织元仓库，日报已排除，看板口径保持一致
        dt = _parse_time(r["event_time"])
        if dt is None or not (start <= dt < end):
            continue
        out.append(EventRow(
            kind=r["kind"], repo=r["repo"], number=r["number"], sha=r["sha"],
            title=r["title"], url=r["url"], author_login=r["author_login"],
            event_time=r["event_time"], event_dt=dt, state=r["state"],
        ))
    out.sort(key=lambda e: e.event_dt)
    return out


def parse_range(days: Optional[str], from_: Optional[str], to_: Optional[str],
                now: Optional[datetime] = None) -> tuple:
    """把 URL 参数解析成 UTC 半开区间 [start, end)。

    优先级：from/to > days > 默认 30 天。from/to 是 YYYY-MM-DD（东八区
    自然日，含两端），转换成 UTC 时按东八区日界算，避免比如 to=2026-09-04
    实际只包含到 UTC 前一天 16:00 就把当天事件切掉了。
    """
    ref = now or datetime.now(timezone.utc)

    if from_ or to_:
        end_day = _parse_day(to_) if to_ else ref.astimezone(CST).date()
        start_day = _parse_day(from_) if from_ else end_day - timedelta(days=29)
        start = datetime(start_day.year, start_day.month, start_day.day,
                         tzinfo=CST).astimezone(timezone.utc)
        end = (datetime(end_day.year, end_day.month, end_day.day, tzinfo=CST)
              + timedelta(days=1)).astimezone(timezone.utc)
        return start, end

    n = int(days) if days else 30
    end = ref
    start = end - timedelta(days=n)
    return start, end


def _parse_day(s: str):
    return datetime.strptime(s, "%Y-%m-%d").date()


def summary(events: list) -> dict:
    """KPI 行：总事件数、活跃贡献者、PR 合并率、活跃仓库数。

    活跃贡献者只含 author_login 非空的事件（PR/issue 作者），commit 在
    events.db 里没有作者，规划文档「坑 1」——UI 侧要标注这个口径限制。
    """
    authors = set()
    repos = set()
    pr_created = pr_merged = 0
    for ev in events:
        if ev.author_login:
            authors.add(ev.author_login)
        if ev.repo:
            repos.add(ev.repo)
        if ev.kind == "pr":
            pr_created += 1
            if ev.state == "merged":
                pr_merged += 1
    return {
        "total_events": len(events),
        "active_contributors": len(authors),
        "active_repos": len(repos),
        "pr_created": pr_created,
        "pr_merged": pr_merged,
        "pr_merge_rate": round(pr_merged / pr_created, 3) if pr_created else None,
    }


def report_range(type_: str, date_: str) -> tuple:
    """战报日期范围（东八区自然日）。

    daily    = 所选日 00:00 ~ 次日 00:00
    weekly   = 所选日所在周（周一 00:00 ~ 下周一 00:00）
    monthly  = 所选日所在月（1 号 00:00 ~ 次月 1 号 00:00）
    """
    d = _parse_day(date_)
    if type_ == "weekly":
        monday = d - timedelta(days=d.weekday())
        start_day, end_day = monday, monday + timedelta(days=7)
    elif type_ == "monthly":
        start_day = d.replace(day=1)
        if d.month == 12:
            end_day = d.replace(year=d.year + 1, month=1, day=1)
        else:
            end_day = d.replace(month=d.month + 1, day=1)
    else:  # daily
        start_day, end_day = d, d + timedelta(days=1)
    start = datetime(start_day.year, start_day.month, start_day.day,
                     tzinfo=CST).astimezone(timezone.utc)
    end = datetime(end_day.year, end_day.month, end_day.day,
                   tzinfo=CST).astimezone(timezone.utc)
    return start, end


def report(events: list) -> dict:
    """GitHub 战报聚合：PR（合并/新建）与 issue 分区，附 commit 数、人数、仓库数。

    结构对齐 notify/digest.py 的 Digest 概念（不含 AI 社区故事），供右栏
    日报/周报/月报直接渲染。
    """
    commit_count = 0
    merged_prs, opened_prs, issues = [], [], []
    authors: set = set()
    repos: set = set()
    for ev in events:
        if ev.author_login:
            authors.add(ev.author_login)
        if ev.repo:
            repos.add(ev.repo)
        if ev.kind == "commit":
            commit_count += 1
        elif ev.kind == "pr":
            item = {"repo": ev.repo, "number": ev.number, "title": ev.title,
                    "url": ev.url, "author": ev.author_login or "",
                    "state": ev.state or ""}
            (merged_prs if ev.state == "merged" else opened_prs).append(item)
        elif ev.kind == "issue":
            issues.append({"repo": ev.repo, "number": ev.number, "title": ev.title,
                           "url": ev.url, "author": ev.author_login or ""})
    return {
        "commit_count": commit_count,
        "merged_prs": merged_prs,
        "opened_prs": opened_prs,
        "issues": issues,
        "contributors": len(authors),
        "repos": len(repos),
    }


def repo_breakdown(events: list) -> list:
    """各仓库的 commit/pr/issue 计数，按总量降序。"""
    by_repo: dict = {}
    for ev in events:
        row = by_repo.setdefault(ev.repo, {"repo": ev.repo, "commit": 0, "pr": 0, "issue": 0})
        row[ev.kind] = row.get(ev.kind, 0) + 1
    out = list(by_repo.values())
    out.sort(key=lambda r: -(r["commit"] + r["pr"] + r["issue"]))
    return out


def contributor_ranking(events: list, limit: int = 10) -> list:
    """贡献者排行（只含 PR/Issue 作者，commit 无作者，见模块开头说明）。

    limit <= 0 表示不截断，返回全部——看板的「展开全部」要一次拿到完整名单，
    在前端切片，省得点一次展开再发一趟请求。
    """
    by_author: dict = {}
    for ev in events:
        if not ev.author_login:
            continue
        by_author[ev.author_login] = by_author.get(ev.author_login, 0) + 1
    ranked = sorted(by_author.items(), key=lambda kv: (-kv[1], kv[0]))
    if limit > 0:
        ranked = ranked[:limit]
    return [{"login": login, "count": n} for login, n in ranked]


HONOR_DEFS = [
    {"key": "active", "label": "最活跃", "desc": "PR + Issue 事件总数",
     "fields": ("pr_created", "pr_merged", "issue_created")},
    {"key": "pr_author", "label": "PR 达人", "desc": "新开 PR 数",
     "fields": ("pr_created",)},
    {"key": "pr_merger", "label": "合入达人", "desc": "PR 被合入数",
     "fields": ("pr_merged",)},
    {"key": "issue_helper", "label": "热心 Issue", "desc": "新开 Issue 数",
     "fields": ("issue_created",)},
]


def honors(events: list, top_n: int = 3) -> dict:
    """按月/年聚合的趣味奖项（排除 bot 与 AI 助手）。

    口径：PR/Issue 事件（commit 在 events.db 里作者基本缺失，模块开头说明过）。
    PR 的 state == "merged" 记为「合入」，其余状态（open 等）记为「新开」。
    每个上榜者额外附带活跃项目（按事件数降序前若干 + 项目总数），前端卡片用。
    """
    by_author: dict = {}
    for ev in events:
        login = ev.author_login
        if not login:
            continue
        if _is_bot(login) or _is_ai(login):
            continue
        rec = by_author.setdefault(login, {
            "pr_created": 0, "pr_merged": 0, "issue_created": 0,
            "repos": {},
        })
        if ev.kind == "pr":
            if ev.state == "merged":
                rec["pr_merged"] += 1
            else:
                rec["pr_created"] += 1
            if ev.repo:
                rec["repos"][ev.repo] = rec["repos"].get(ev.repo, 0) + 1
        elif ev.kind == "issue":
            rec["issue_created"] += 1
            if ev.repo:
                rec["repos"][ev.repo] = rec["repos"].get(ev.repo, 0) + 1

    def projects(login):
        reps = by_author[login]["repos"]
        ranked = sorted(reps.items(), key=lambda kv: (-kv[1], kv[0]))
        return [{"repo": r, "count": n} for r, n in ranked]

    awards = []
    for hd in HONOR_DEFS:
        def score(login):
            return sum(by_author[login][f] for f in hd["fields"])
        ranked = sorted(((login, score(login)) for login in by_author),
                        key=lambda kv: (-kv[1], kv[0]))[:top_n]
        awards.append({
            "key": hd["key"], "label": hd["label"], "desc": hd["desc"],
            "top": [{"login": login, "value": v,
                     "github_url": f"https://github.com/{login}",
                     "avatar_url": f"https://github.com/{login}.png",
                     "projects": projects(login),
                     "project_total": len(by_author[login]["repos"])}
                    for login, v in ranked],
        })
    return {"awards": awards}


def timeline(events: list) -> list:
    """按天（东八区自然日）聚合的事件数，喂热力图。"""
    by_day: dict = {}
    for ev in events:
        day = ev.event_dt.astimezone(CST).date().isoformat()
        by_day[day] = by_day.get(day, 0) + 1
    return [{"date": d, "count": n} for d, n in sorted(by_day.items())]


def timeline_by_repo(events: list, top_n: int = 8) -> dict:
    """按天 × 仓库聚合事件数，喂「各软件活跃度对比」多折线图。

    只取事件数最多的 top_n 个仓库各画一条线，其余合并为「其他」，
    避免几十个仓库糊成一片。
    """
    days = sorted({ev.event_dt.astimezone(CST).date().isoformat() for ev in events})
    by_repo_total: dict = {}
    by_day_repo: dict = {}
    for ev in events:
        day = ev.event_dt.astimezone(CST).date().isoformat()
        repo = ev.repo or "未知"
        by_repo_total[repo] = by_repo_total.get(repo, 0) + 1
        by_day_repo.setdefault(day, {})[repo] = by_day_repo.get(day, {}).get(repo, 0) + 1

    top = [r for r, _ in sorted(by_repo_total.items(), key=lambda kv: -kv[1])[:top_n]]
    rest = [r for r in by_repo_total if r not in top]

    series = [{"repo": r, "counts": [by_day_repo.get(d, {}).get(r, 0) for d in days]}
              for r in top]
    if rest:
        series.append({"repo": "其他",
                       "counts": [sum(by_day_repo.get(d, {}).get(r, 0) for r in rest)
                                  for d in days]})
    return {"dates": days, "series": series}


def event_stream(events: list, kind: Optional[str] = None,
                 repo: Optional[str] = None, limit: int = 50) -> list:
    """事件流明细，新的在前，可按类型/仓库筛选。"""
    filtered = events
    if kind:
        filtered = [e for e in filtered if e.kind == kind]
    if repo:
        filtered = [e for e in filtered if e.repo == repo]
    filtered = sorted(filtered, key=lambda e: e.event_dt, reverse=True)[:limit]
    return [{
        "kind": e.kind, "repo": e.repo, "number": e.number, "title": e.title,
        "url": e.url, "author_login": e.author_login, "event_time": e.event_time,
        "state": e.state,
    } for e in filtered]


def read_yearly_csv(path: str) -> list:
    """读年度全量排行（output/daily/summary.csv），含 commit 作者。

    这份 CSV 每次运行整表重写，固定"过去一年"窗口，没有时间参数可筛选
    （规划文档「取数决策」）。repo 字段为空表示这是跨仓库汇总行
    （output.py:summarize 的产出），看板只需要这些汇总行。

    这里不过滤 EXCLUDED_REPOS，不是遗漏：summary.csv 只含汇总行，没有
    按仓库的粒度可供过滤，而汇总数字是从 kept 仓库累加来的，抓取层已经
    把被排除的仓库挡掉了。若哪天给这份 CSV 加上分仓库行，这里要补过滤。
    """
    p = Path(path)
    if not p.exists():
        return []
    rows = []
    with p.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if row.get("repo"):
                continue
            rows.append(row)
    return rows


def repo_list(conn: sqlite3.Connection) -> list:
    """下拉框的仓库选项：全表 distinct repo，与时间范围无关。

    刻意不复用 repo_breakdown（那个只含当前时间窗内有事件的仓库）——选项列表
    跟着范围变会让用户选中的仓库在切换日期后突然消失，选项应当是稳定的全集。
    """
    rows = conn.execute(
        "SELECT DISTINCT repo FROM events WHERE repo IS NOT NULL AND repo != '' "
        "ORDER BY repo COLLATE NOCASE"
    ).fetchall()
    return [r["repo"] for r in rows if r["repo"] not in EXCLUDED_REPOS]


def filter_by_repo(events: list, repo: Optional[str]) -> list:
    """按仓库过滤事件。repo 为空/None 表示不过滤（全部仓库）。"""
    if not repo:
        return events
    return [e for e in events if e.repo == repo]


# 年度排行按仓库筛选时要累加的计数列。其余列（name/email/github_url 等）是
# 贡献者属性，取首次出现的值即可，不参与累加。
_YEARLY_NUM_COLS = (
    "commits", "commits_loose", "commits_not_in_upstream",
    "pr_created", "pr_merged", "pr_reviewed",
    "issue_created", "issue_commented",
)


def read_yearly_by_repo(path: str) -> list:
    """读年度「贡献者×仓库」逐行明细（output/daily/by_repo.csv）。

    summary.csv 里只有跨仓库汇总行（repo 为空），没法按仓库拆——所以年度排行
    的仓库筛选改读 by_repo.csv。已验证两份 CSV 口径一致：by_repo 按 login 累加
    后与 summary 的 450 个贡献者逐列完全相等，因此「全部仓库」用累加结果替代
    summary.csv 不会让现有数字发生变化。
    """
    p = Path(path)
    if not p.exists():
        return []
    rows = []
    with p.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if not row.get("repo"):
                continue  # 防御：这份文件正常不含汇总行
            if row["repo"] in EXCLUDED_REPOS:
                continue
            rows.append(row)
    return rows


def yearly_repo_options(rows: list) -> list:
    """年度排行下拉框的仓库选项，按名字排序。"""
    return sorted({r["repo"] for r in rows if r.get("repo")}, key=str.lower)


def aggregate_yearly(rows: list, repo: Optional[str] = None,
                     include_anonymous: bool = False) -> list:
    """把逐行明细按 login 聚合成排行。repo 为空表示全部仓库（跨仓库累加）。

    以 login 为聚合键；login 为空的行（只有邮箱身份、无 GitHub 账号）用
    name+email 兜底，避免全部挤进同一个空键里互相覆盖。

    `include_anonymous` 默认 False：by_repo.csv 里有 83 个只有邮箱、没有 GitHub
    账号的 commit 作者，而 summary.csv（页面原先的数据源）把这些行整个丢掉了。
    默认排除是为了让「全部仓库」与改版前的数字逐列一致（已验证 450 人全等），
    不因为换数据源而悄悄改变口径。想连匿名作者一起看时再置 True。
    """
    if repo:
        rows = [r for r in rows if r.get("repo") == repo]
    if not include_anonymous:
        rows = [r for r in rows if r.get("login")]

    merged: dict = {}
    for r in rows:
        key = r.get("login") or f"\x00{r.get('name', '')}|{r.get('email', '')}"
        cur = merged.get(key)
        if cur is None:
            cur = {
                "login": r.get("login", ""),
                "name": r.get("name", ""),
                "email": r.get("email", ""),
                "github_url": r.get("github_url", ""),
                "is_bot": r.get("is_bot", ""),
                "is_ai_assistant": r.get("is_ai_assistant", ""),
            }
            for c in _YEARLY_NUM_COLS:
                cur[c] = 0
            merged[key] = cur
        for c in _YEARLY_NUM_COLS:
            try:
                cur[c] += int(r.get(c) or 0)
            except (TypeError, ValueError):
                pass  # 脏数据不该让整个排行 500，跳过这一格

    out = list(merged.values())
    out.sort(key=lambda r: (-r["commits"], (r["login"] or r["name"] or "").lower()))
    return out


def data_updated_at(csv_path: str, db_path: str) -> Optional[str]:
    """数据更新时间（东八区 YYYY-MM-DD），给页脚说明用。

    取 by_repo.csv 的 mtime——它是每晚 fetch 成功后重写的，比库里最后一条
    event_time 更能代表"这份数据跑到哪天了"（事件时间只反映最后一次有人提交，
    仓库安静几天不代表看板没更新）。CSV 不在时退回数据库文件的 mtime。
    """
    for p in (csv_path, db_path):
        try:
            ts = Path(p).stat().st_mtime
        except OSError:
            continue
        return datetime.fromtimestamp(ts, tz=CST).date().isoformat()


def contributor_activity(events: list, login: str) -> dict:
    """某位贡献者的活动画像：累计指标 + 全量动态。

    口径：
    - 累计 PR/issue = events.db 全历史（commit 作者缺失，见模块开头说明）；
    - 动态时间线 = 该人的全部 PR/issue/commit 事件，新的在前。
      动态量级不大（最活跃者约 600 条），一次全量返回，时间/类型筛选放前端
      本地做，避免每次切筛选都发请求；同时 time 字段带出 ISO 供前端按日期算。
    """
    login_l = login.casefold()
    mine = [e for e in events if e.author_login and e.author_login.casefold() == login_l]

    pr_created = pr_merged = issue_created = 0
    active_repos: set = set()
    for e in mine:
        if e.repo:
            active_repos.add(e.repo)
        if e.kind == "pr":
            if e.state == "merged":
                pr_merged += 1
            else:
                pr_created += 1
        elif e.kind == "issue":
            issue_created += 1

    timeline = []
    for e in sorted(mine, key=lambda x: x.event_dt, reverse=True):
        timeline.append({
            "kind": e.kind, "repo": e.repo, "number": e.number,
            "title": e.title, "url": e.url, "state": e.state,
            "event_time": e.event_time,
            # 东八区日期，前端时间筛选（本月/本年）直接按字符串前缀比较
            "day": e.event_dt.astimezone(CST).date().isoformat(),
        })

    return {
        "pr_created": pr_created, "pr_merged": pr_merged,
        "issue_created": issue_created, "repo_count": len(active_repos),
        "timeline": timeline,
    }


def monthly_activity(events: list, login: str) -> list:
    """某贡献者按月（东八区）聚合的 GitHub PR/issue 活跃度，用于个人页折线图。

    只含 PR/issue 事件（commit 作者缺失，模块开头说明过）。返回按月份升序
    的 [{"month":"YYYY-MM","count":N}]。只统计该 login 的事件。
    """
    login_l = login.casefold()
    by_month: dict = {}
    for ev in events:
        if not ev.author_login or ev.author_login.casefold() != login_l:
            continue
        if ev.kind not in ("pr", "issue"):
            continue
        m = ev.event_dt.astimezone(CST).strftime("%Y-%m")
        by_month[m] = by_month.get(m, 0) + 1
    return [{"month": m, "count": n} for m, n in sorted(by_month.items())]


def contributor_commits(yearly_rows: list, login: str) -> Optional[int]:
    """从年度 CSV（summary.csv 汇总行）取某人的近一年 commit 数。

    summary.csv 是「滚动一年」窗口、每晚整表重写，所以这个数是实时更新的
    近一年累计，不是全历史（见 read_yearly_csv 说明）。找不到返回 None。
    """
    login_l = login.casefold()
    for r in yearly_rows:
        if (r.get("login") or "").casefold() == login_l:
            try:
                return int(r.get("commits") or 0)
            except (TypeError, ValueError):
                return None
    return None
    return None
