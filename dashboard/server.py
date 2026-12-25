"""看板 Web 服务：标准库 http.server，零新增依赖。

路由表：
    GET /                          主看板 HTML
    GET /yearly                    年度排行页 HTML
    GET /assets/<name>             静态资源（logo、favicon）
    GET /api/summary?from=&to=&days=     KPI 数字
    GET /api/repos?from=&to=&days=       各仓库计数
    GET /api/contributors?from=&to=&days=&limit=  贡献者排行（PR/Issue 作者）
    GET /api/timeline?from=&to=&days=    按天聚合，喂热力图
    GET /api/events?from=&to=&days=&kind=&repo=&limit=  事件流明细
    GET /api/repo-list             仓库下拉选项（全表 distinct，与时间无关）
    GET /api/meta                  数据更新日期（页脚说明用）
    GET /api/yearly?repo=          年度全量排行（读 CSV，无时间参数）
    GET /api/report?type=&date=    日报/周报/月报（读 report-delivery 存档）
    GET /api/honors?month=YYYY-MM|year=YYYY  趣味奖项（月榜/年榜、排除 bot，PR/Issue 口径）
    GET /api/contributor?login=         贡献者个人页数据（头像/指标/站外账号/最近动态）
    GET /contributor/<login>            贡献者个人页（HTML）
    POST /api/contributor/reanalyze?login=  手动重新分析单个贡献者（有成本，需显式触发）

除 /api/repo-list 和 /api/yearly 外，所有 /api/* 都接受 repo= 参数按仓库筛选。

events.db 只读连接，每请求新建。数据库路径、CSV 路径通过命令行参数或
环境变量传入，默认相对当前工作目录（跟 contributors 包同级运行）。
"""
import argparse
import html as html_mod
import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import queries

CST = timezone(timedelta(hours=8))

REPORT_DIR = os.environ.get("REPORT_DIR", "./data/report-delivery")

STATIC_DIR = Path(__file__).parent / "static"

DB_PATH = os.environ.get("EVENTS_DB", "./data/events.db")
YEARLY_CSV = os.environ.get("YEARLY_CSV", "./output/daily/summary.csv")
# 年度排行的仓库筛选要逐仓库明细，summary.csv 只有跨仓库汇总行，拆不开
YEARLY_BY_REPO_CSV = os.environ.get(
    "YEARLY_BY_REPO_CSV", "./output/daily/by_repo.csv")
# 贡献者个人档案（站外账号/简介）。人工维护，键是 GitHub login（大小写不敏感）。
PROFILES_PATH = os.environ.get("CONTRIBUTOR_PROFILES", "./data/contributor_profiles.json")
# 外部平台内容流（博客 RSS / 知乎动态），由 external_fetch.py 抓取落盘
EXTERNAL_DB = os.environ.get("EXTERNAL_DB", "./data/external_activities.db")


def _events_for_request(qs: dict) -> list:
    """取时间窗内的事件，并统一应用 repo 筛选。

    过滤放在这里而不是各聚合函数里：summary/repos/contributors/timeline 全都
    经过这个入口，一处过滤就能让整页数据跟着下拉框走，不用每个 API 各写一遍。
    """
    days = qs.get("days", [None])[0]
    from_ = qs.get("from", [None])[0]
    to_ = qs.get("to", [None])[0]
    repo = qs.get("repo", [None])[0]
    start, end = queries.parse_range(days, from_, to_)
    conn = queries.open_readonly(DB_PATH)
    try:
        events = queries.query_events(conn, start, end)
    finally:
        conn.close()
    return queries.filter_by_repo(events, repo)


def _all_for_request(qs: dict) -> dict:
    """一次读事件，算全所有面板：summary/repos/contributors/timeline/events。

    原先 5 个接口各走一遍 _events_for_request（各全表读 + 过滤），数据涨到
    2 万行后每次切换 5 份重复扫表。合并成一个 /api/all，同一份 events 出全量。
    """
    events = _events_for_request(qs)
    kind = qs.get("kind", [None])[0]
    repo = qs.get("repo", [None])[0]
    limit = int(qs.get("limit", [20])[0])
    return {
        "summary": queries.summary(events),
        "repos": queries.repo_breakdown(events),
        # 贡献者排行取全量：展开/收起在前端切片，避免点展开再发一趟请求
        "contributors": queries.contributor_ranking(events, 0),
        "timeline": queries.timeline(events),
        "timeline_by_repo": queries.timeline_by_repo(events),
        "events": queries.event_stream(events, kind, repo, limit),
    }


def _report_for_request(qs: dict) -> dict:
    """右栏 GitHub 战报：type=daily/weekly/monthly，date=所选日（东八区）。

    优先读飞书推送时落盘的 report-delivery 存档（含 LLM 精选故事）；
    存档缺失时回退到 events.db 实时结构化聚合（不精选、不含 LLM 故事）。
    """
    type_ = qs.get("type", ["daily"])[0]
    date_ = qs.get("date", [None])[0]
    if not date_:
        date_ = datetime.now(CST).date().isoformat()

    archive = _load_report_archive(type_, date_)
    if archive is None:
        # 所选日/周/月的存档还没生成（含未来日期）：往前找最近一份已生成的存档，
        # 避免掉进又长又旧的结构化全列举。只有更早的历史、连一份旧存档都没有时
        # 才回退到实时聚合。
        archive = _load_latest_archive_before(type_, date_)
    if archive is not None:
        # 告诉前端实际展示的是哪一期，让选择器对齐（否则月报显示 11 月、
        # 下拉框还停在 12 月）
        archive["display_date"] = _display_date(type_, archive["archive_date"])
        return archive

    # 回退：实时聚合（旧格式，仅极早历史或无任何存档时）
    start, end = queries.report_range(type_, date_)
    conn = queries.open_readonly(DB_PATH)
    try:
        events = queries.query_events(conn, start, end)
    finally:
        conn.close()
    rep = queries.report(events)
    rep.update({"type": type_, "date": date_,
                "start": start.isoformat(), "end": end.isoformat()})
    return rep


def _honors_for_request(qs: dict) -> dict:
    """趣味奖项：month=YYYY-MM（月榜）或 year=YYYY（年榜，自然年，东八区），
    统计该时段 PR/Issue 事件，排除 bot。两者都缺省用当前月。year 优先。
    """
    year = qs.get("year", [None])[0]
    if year:
        y = int(year)
        start_dt = datetime(y, 1, 1, tzinfo=CST)
        end_dt = datetime(y + 1, 1, 1, tzinfo=CST)
        period = {"year": year}
    else:
        month = qs.get("month", [None])[0]
        if not month:
            month = datetime.now(CST).strftime("%Y-%m")
        y, m = (int(x) for x in month.split("-"))
        start_dt = datetime(y, m, 1, tzinfo=CST)
        if m == 12:
            end_dt = datetime(y + 1, 1, 1, tzinfo=CST)
        else:
            end_dt = datetime(y, m + 1, 1, tzinfo=CST)
        period = {"month": month}

    start = start_dt.astimezone(timezone.utc)
    end = end_dt.astimezone(timezone.utc)

    repo = qs.get("repo", [None])[0]
    conn = queries.open_readonly(DB_PATH)
    try:
        events = queries.query_events(conn, start, end)
    finally:
        conn.close()
    events = queries.filter_by_repo(events, repo)
    res = queries.honors(events)
    res.update(period)
    return res


def _load_profiles() -> dict:
    """读贡献者个人档案（站外账号/简介）。文件不存在或损坏返回空 dict。"""
    p = Path(PROFILES_PATH)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _contributor_for_request(qs: dict) -> dict:
    """个人页数据：login → 头像/指标/站外账号/最近动态。

    累计 PR/issue 用 events.db 全历史，commit 用年度 CSV 的近一年口径
    （两套口径不统一，前端分别标注）。
    """
    login = qs.get("login", [None])[0]
    if not login:
        return {"error": "缺 login 参数"}

    conn = queries.open_readonly(DB_PATH)
    try:
        events = queries.query_events(conn,
                                      datetime(1970, 1, 1, tzinfo=timezone.utc),
                                      datetime.now(timezone.utc) + timedelta(days=1))
    finally:
        conn.close()

    act = queries.contributor_activity(events, login)
    commits = queries.contributor_commits(queries.read_yearly_csv(YEARLY_CSV), login)
    gh_monthly = queries.monthly_activity(events, login)

    # 档案：键大小写不敏感查找
    profile = {}
    login_l = login.casefold()
    profiles = _load_profiles()
    for k, v in profiles.items():
        if str(k).casefold() == login_l:
            profile = v if isinstance(v, dict) else {}
            break

    return {
        "login": login,
        "github_url": f"https://github.com/{login}",
        "avatar_url": f"https://github.com/{login}.png",
        "stats": {
            "pr_merged": act["pr_merged"],
            "pr_created": act["pr_created"],
            "issue_created": act["issue_created"],
            "commits": commits,          # 近一年口径，可能为 None
            "repo_count": act["repo_count"],
        },
        "profile": profile,
        "timeline": act["timeline"],
        "external": _external_for_request(login),
        "activity": {"github": gh_monthly, "external": _external_monthly(login)},
    }


def _external_for_request(login: str) -> dict:
    """外部平台内容流（博客 RSS / 知乎），供个人页「博客/知乎卡片」渲染。

    数据由 external_fetch.py 抓取落盘，这里只读；库不存在/没抓到返回空结构，
    不该让个人页报错。
    """
    result = {"blog": [], "zhihu_stats": None, "zhihu": []}
    p = Path(EXTERNAL_DB)
    if not p.is_file():
        return result
    try:
        from contributors.external_store import ExternalStore
    except Exception:  # noqa: BLE001
        return result
    try:
        store = ExternalStore(EXTERNAL_DB)
        try:
            acts = store.activities_for(login, limit=30)
            zhihu_stats = store.zhihu_stats_for(login)
            insight = store.insight_for(login)
        finally:
            store.close()
    except Exception:  # noqa: BLE001 - SQLite 打不开不该拖垮个人页
        return result

    return {
        "blog": [a for a in acts if a["platform"] == "blog"],
        "zhihu": [a for a in acts if a["platform"] == "zhihu"],
        "zhihu_stats": zhihu_stats,
        "insight": insight,
    }


def _external_monthly(login: str) -> list:
    """外部平台（知乎/博客）按月聚合的活跃度，用于个人页折线图。

    从 external_activities.db 读该 login 的全部 activities（量小），按
    published_ts 归月。库不存在/空返回空列表。
    """
    p = Path(EXTERNAL_DB)
    if not p.is_file():
        return []
    try:
        from contributors.external_store import ExternalStore
    except Exception:  # noqa: BLE001
        return []
    try:
        store = ExternalStore(EXTERNAL_DB)
        try:
            acts = store.activities_for(login, limit=1000)
        finally:
            store.close()
    except Exception:  # noqa: BLE001
        return []

    by_month: dict = {}
    for a in acts:
        ts = a.get("published_ts", 0) or 0
        if not ts:
            continue
        m = datetime.fromtimestamp(ts, tz=CST).strftime("%Y-%m")
        by_month[m] = by_month.get(m, 0) + 1
    return [{"month": m, "count": n} for m, n in sorted(by_month.items())]


def _archive_date(type_: str, date_: str) -> str:
    """存档文件名里的日期：weekly 取所在周「下一个周一」，monthly 取「下月 1 号」，daily 原样。

    周报/月报都在「期结束后」生成、统计上一期：
    - weekly：下周一生成上一周（如 12-21 的文件统计 12-14~12-20）
    - monthly：次月 1 号生成上一月（如 12-01 的文件统计 11-01~11-30）
    故用户选 date 想看的「包含 date 的那一期」，其存档文件名是：
    周报 = 所在周的下一个周一；月报 = 所在月的次月 1 号。
    """
    d = datetime.strptime(date_, "%Y-%m-%d").date()
    if type_ == "weekly":
        monday = d - timedelta(days=d.weekday())
        return (monday + timedelta(days=7)).isoformat()
    if type_ == "monthly":
        next_first = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
        return next_first.isoformat()
    return date_


def _load_archive_file(path: Path) -> dict | None:
    """读单个存档文件，把飞书卡片解析成 HTML。不含 type/date，由调用方补。"""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    card = (data.get("payload") or {}).get("card")
    if not card:
        return None
    title = (card.get("header") or {}).get("title", {}).get("content", "")
    # 文件名里的日期是「生成日」（weekly=周一、monthly=次月1号），从 stem 解析出来
    archive_date = path.stem.split("-", 1)[1]
    return {"from_archive": True, "title": title, "html": _card_to_html(card),
            "archive_date": archive_date}


def _display_date(type_: str, archive_date: str) -> str:
    """把存档文件名日期反推成「前端选择器应对齐的日期」（YYYY-MM-DD）。

    weekly 文件名是「生成日」= 统计周的下一周一，统计的是它之前那周，
    所以对齐到统计周的周一（生成日 - 7 天）；monthly 文件名是次月 1 号、
    统计上月，所以对齐到上月 1 号；daily 原样。
    """
    d = datetime.strptime(archive_date, "%Y-%m-%d").date()
    if type_ == "weekly":
        return (d - timedelta(days=7)).isoformat()
    if type_ == "monthly":
        prev = d.replace(day=1) - timedelta(days=1)
        return prev.replace(day=1).isoformat()
    return archive_date


def _load_report_archive(type_: str, date_: str) -> dict | None:
    """读目标日期对应的存档（含 LLM 精选故事）。缺失时返回 None。"""
    path = Path(REPORT_DIR) / f"{type_}-{_archive_date(type_, date_)}.json"
    res = _load_archive_file(path)
    if res is not None:
        res["type"] = type_
        res["date"] = date_
    return res


def _load_latest_archive_before(type_: str, date_: str) -> dict | None:
    """目标日期存档缺失时，往前找该 type 下最近一份已生成的存档。

    存档文件名是 _archive_date 的映射值（ISO 日期，字符串升序即时间升序），
    所以取「文件名日期 <= 目标日期」里最大的一份即可。
    """
    target = _archive_date(type_, date_)
    prefix = f"{type_}-"
    try:
        entries = list(Path(REPORT_DIR).glob(prefix + "*.json"))
    except OSError:
        return None
    best_path, best_key = None, None
    for p in entries:
        name = p.name
        if not name.endswith(".json"):
            continue
        key = name[len(prefix):-len(".json")]
        if key <= target and (best_key is None or key > best_key):
            best_key, best_path = key, p
    if best_path is None:
        return None
    res = _load_archive_file(best_path)
    if res is not None:
        res["type"] = type_
        res["date"] = date_
    return res


def _card_to_html(card: dict) -> str:
    title = (card.get("header") or {}).get("title", {}).get("content", "")
    parts = [f'<div class="r-head">{html_mod.escape(title)}</div>']
    # elements 位置两种：日报在 card.body.elements（column_set 故事组），
    # 周报/月报在 card.elements（单个大 markdown）。
    if isinstance(card.get("body"), dict) and "elements" in card["body"]:
        parts.append(_render_card_node(card["body"]["elements"]))
    else:
        parts.append(_render_card_node(card.get("elements", [])))
    return "".join(parts)


def _render_card_node(node) -> str:
    if isinstance(node, dict):
        tag = node.get("tag")
        if tag == "markdown":
            return "<div>" + _md_to_html(node.get("content", "")) + "</div>"
        if tag == "div":
            return "<div>" + _md_to_html((node.get("text") or {}).get("content", "")) + "</div>"
        if tag == "hr":
            return "<hr>"
        if tag == "column_set":
            inner = "".join(_render_card_node(c) for c in node.get("columns", []))
            return f'<div class="r-story">{inner}</div>'
        if tag == "column":
            return "".join(_render_card_node(e) for e in node.get("elements", []))
        parts = []
        for k, v in node.items():
            if k in ("tag", "text"):
                continue
            if isinstance(v, (dict, list)):
                parts.append(_render_card_node(v))
        return "".join(parts)
    if isinstance(node, list):
        return "".join(_render_card_node(i) for i in node)
    return ""


def _md_to_html(s: str) -> str:
    """lark_md → HTML：先整体转义，再恢复 **bold** 与 [text](url)，换行转 <br>。"""
    s = html_mod.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)",
               r'<a href="\2" target="_blank" rel="noopener">\1</a>', s)
    return s.replace("\n", "<br>")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 默认把每条请求打到 stderr，看板是内部工具，日志噪音没意义

    def do_POST(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        path = parsed.path

        try:
            if path == "/api/contributor/reanalyze":
                login = qs.get("login", [None])[0]
                if not login:
                    self._error(400, "缺 login 参数")
                    return
                self._reanalyze(login)
            else:
                self._error(404, "not found")
        except Exception as exc:  # noqa: BLE001
            self._error(500, str(exc))

    def _reanalyze(self, login: str) -> None:
        """手动触发单个人重新分析：先写「待更新」标记并立即返回，后台线程分析。

        前端拿到返回后刷新，看到 requested_at 非空 → 按钮变「已请求更新」；
        后台线程分析完成（save_insight 清标记 + 更新 generated_at）后，用户再
        刷新看到新日期 + 按钮恢复。这样既不阻塞请求，又满足「刷新仍是已请求」。
        """
        try:
            from contributors.external_store import ExternalStore
            from contributors.insight import analyze_one
        except Exception:  # noqa: BLE001
            self._json({"ok": False, "error": "insight 模块不可用"})
            return

        # 1. 写「待更新」标记（立即生效，前端刷新可见）
        try:
            store = ExternalStore(EXTERNAL_DB)
            store.init_schema()
            try:
                store.set_requested(login)
            finally:
                store.close()
        except Exception:  # noqa: BLE001
            self._json({"ok": False, "error": "写入请求失败"})
            return

        # 2. 后台线程分析（旧的 request_reanalyze 逻辑拆分到此）
        def _work():
            try:
                analyze_one(DB_PATH, EXTERNAL_DB, login)
            except Exception as exc:  # noqa: BLE001
                print(f"[reanalyze] {login} 后台分析异常: {exc}")

        threading.Thread(target=_work, daemon=True).start()
        self._json({"ok": True, "requested": True})

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        path = parsed.path

        try:
            if path == "/" or path == "/index.html":
                self._serve_static("index.html", "text/html; charset=utf-8")
            elif path == "/yearly":
                self._serve_static("yearly.html", "text/html; charset=utf-8")
            elif path.startswith("/assets/"):
                self._serve_asset(path[len("/assets/"):])
            elif path == "/api/all":
                self._json(_all_for_request(qs))
            elif path == "/api/summary":
                self._json(queries.summary(_events_for_request(qs)))
            elif path == "/api/repos":
                self._json(queries.repo_breakdown(_events_for_request(qs)))
            elif path == "/api/contributors":
                limit = int(qs.get("limit", [10])[0])
                self._json(queries.contributor_ranking(_events_for_request(qs), limit))
            elif path == "/api/timeline":
                self._json(queries.timeline(_events_for_request(qs)))
            elif path == "/api/events":
                kind = qs.get("kind", [None])[0]
                repo = qs.get("repo", [None])[0]
                limit = int(qs.get("limit", [50])[0])
                events = _events_for_request(qs)
                self._json(queries.event_stream(events, kind, repo, limit))
            elif path == "/api/meta":
                self._json({
                    "updated_at": queries.data_updated_at(
                        YEARLY_BY_REPO_CSV, DB_PATH),
                })
            elif path == "/api/report":
                self._json(_report_for_request(qs))
            elif path == "/api/honors":
                self._json(_honors_for_request(qs))
            elif path == "/api/contributor":
                self._json(_contributor_for_request(qs))
            elif path.startswith("/contributor/"):
                self._serve_static("contributor.html", "text/html; charset=utf-8")
            elif path == "/api/repo-list":
                conn = queries.open_readonly(DB_PATH)
                try:
                    self._json(queries.repo_list(conn))
                finally:
                    conn.close()
            elif path == "/api/yearly":
                repo = qs.get("repo", [None])[0]
                rows = queries.read_yearly_by_repo(YEARLY_BY_REPO_CSV)
                if not rows:
                    # by_repo.csv 缺失时退回旧数据源，至少「全部仓库」还能看
                    self._json(queries.read_yearly_csv(YEARLY_CSV))
                else:
                    self._json({
                        "repos": queries.yearly_repo_options(rows),
                        "rows": queries.aggregate_yearly(rows, repo),
                    })
            else:
                self._not_found()
        except FileNotFoundError:
            self._error(500, "数据库或数据文件不存在，检查 EVENTS_DB/YEARLY_CSV 路径")
        except Exception as exc:  # noqa: BLE001 - 看板对外只暴露简短错误
            self._error(500, str(exc))

    def _serve_static(self, name: str, content_type: str):
        p = STATIC_DIR / name
        if not p.exists():
            self._not_found()
            return
        body = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_asset(self, name: str):
        """静态资源（logo、favicon）。只允许 assets/ 下的白名单后缀，且解析后的
        真实路径必须仍在 assets/ 内——否则 /assets/../../etc/passwd 这类请求
        能把服务器上任意文件读出去。看板是公网可访问的，这道校验不能省。
        """
        allowed = {".png": "image/png", ".jpg": "image/jpeg",
                   ".jpeg": "image/jpeg", ".svg": "image/svg+xml",
                   ".ico": "image/x-icon", ".webp": "image/webp"}
        assets_dir = (STATIC_DIR / "assets").resolve()
        target = (assets_dir / name).resolve()
        if not target.is_file() or target.suffix.lower() not in allowed:
            self._not_found()
            return
        if assets_dir not in target.parents:      # 目录穿越拦截
            self._not_found()
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", allowed[target.suffix.lower()])
        self.send_header("Content-Length", str(len(body)))
        # logo 极少变，缓存一天省掉每次刷新的重复请求
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _not_found(self):
        self._error(404, "not found")

    def _error(self, code: int, message: str):
        body = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    global DB_PATH, YEARLY_CSV, YEARLY_BY_REPO_CSV
    p = argparse.ArgumentParser(description="DeepModeling 贡献看板")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--events-db", default=DB_PATH)
    p.add_argument("--yearly-csv", default=YEARLY_CSV)
    p.add_argument("--yearly-by-repo-csv", default=YEARLY_BY_REPO_CSV)
    args = p.parse_args()
    DB_PATH = args.events_db
    YEARLY_CSV = args.yearly_csv
    YEARLY_BY_REPO_CSV = args.yearly_by_repo_csv

    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    print(f"dashboard listening on :{args.port}  db={DB_PATH}  yearly_csv={YEARLY_CSV}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
