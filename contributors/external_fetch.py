"""抓取外部平台公开内容：博客 RSS + 知乎（统计数/动态）。

只抓「链接 + 标题 + 摘要 + 时间」，不存正文，量小、去重后落 external_store。
知乎需要登录 Cookie（见 .zhihu.env），从环境变量 ZHIHU_COOKIE 读；
Cookie 缺失时跳过知乎、只抓博客，不该让整个任务失败。

依赖：全都标准库。Atom/RSS 用 xml.etree 解析，不引 feedparser。
"""
import json
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html import unescape

# profiles.json 路径：与同一个上级 data 目录相邻
PROFILES_PATH = os.path.join(os.path.dirname(__file__), "..", "data",
                             "contributor_profiles.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _read_profiles() -> dict:
    p = PROFILES_PATH
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _get(url: str, cookie: str = "", timeout: int = 20, referer: str = ""):
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def _strip_html(s: str) -> str:
    """摘掉摘要里的 HTML 标签，留下纯文本。"""
    s = re.sub(r"<[^>]+>", "", s or "")
    s = unescape(s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------- 博客 RSS ----------------

def _discover_rss(blog_home: str) -> str:
    """从博客主页 RSS 的 atom.xml 优先，失败退回 rss.xml。"""
    base = blog_home.rstrip("/")
    candidates = [f"{base}/atom.xml", f"{base}/rss.xml",
                  f"{base}/feed.xml", f"{base}/rss2.xml"]
    for c in candidates:
        try:
            _get(c)
            return c
        except Exception:
            continue
    return ""


def fetch_blog(login: str, blog_home: str) -> list:
    """抓某人的博客 RSS，返回条目列表。找不到 RSS 返回空列表。"""
    rss = _discover_rss(blog_home)
    if not rss:
        return []
    xml_text = _get(rss)
    root = ET.fromstring(xml_text)

    # Atom feed（njzjz.win 是 Atom）
    items = []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries = root.findall("a:entry", ns) or root.findall("entry")
    if entries:
        for e in entries:
            title = (e.findtext("a:title", "", ns) or e.findtext("title", "") or "").strip()
            # 显式 is not None，不要用 `or` 判断 Element 真假——Python 3.12 下
            # Element.__bool__ 有 DeprecationWarning，`a or b` 会得到错误结果。
            ln = e.find("a:link", ns)
            if ln is None:
                ln = e.find("link")
            link = ln.get("href", "") if ln is not None else ""
            summary = (e.findtext("a:summary", "", ns) or e.findtext("summary", "") or "")
            updated = (e.findtext("a:updated", "", ns) or e.findtext("updated", "") or "")
            published = (e.findtext("a:published", "", ns) or e.findtext("published", "") or updated)
            items.append({"kind": "post", "title": title, "excerpt": _strip_html(summary)[:300],
                          "url": link, "published_at": published,
                          "published_ts": _ts(published)})
        return items

    # RSS 2.0 feed
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = (it.findtext("description") or "").strip()
        pub = (it.findtext("pubDate") or "").strip()
        items.append({"kind": "post", "title": title, "excerpt": _strip_html(desc)[:300],
                      "url": link, "published_at": pub, "published_ts": _ts(pub)})
    return items


def _ts(s: str) -> int:
    """把各平台的时间串尽量转成 unix 时间戳（秒），失败返回 0。"""
    if not s:
        return 0
    if isinstance(s, (int, float)):
        return int(s)
    s = str(s).strip()
    # 纯数字 = unix 秒 / 毫秒
    if re.fullmatch(r"\d{9,11}", s):
        return int(s)
    if re.fullmatch(r"\d{13}", s):
        return int(s) // 1000
    # 剥掉毫秒 .000 和尾随的 Z/点号，归一成秒级 ISO
    s = re.sub(r"\.\d+", "", s)
    s = s.replace("Z", "").rstrip(".")
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return 0


# ---------------- 知乎 ----------------

def _zhihu_url_token(url: str) -> str:
    m = re.search(r"zhihu\.com/people/([^/?]+)", url)
    return m.group(1) if m else ""


def fetch_zhihu(login: str, zhihu_url: str, cookie: str) -> tuple:
    """抓知乎统计数 + 动态，返回 (stats_dict, activities_list)。失败返回空。"""
    token = _zhihu_url_token(zhihu_url)
    if not token or not cookie:
        return {}, []
    referer = zhihu_url

    # 统计数
    inc = ("answer_count,articles_count,columns_count,question_count,"
           "zvideo_count,pins_count,follower_count")
    stats = {}
    try:
        body = _get(f"https://www.zhihu.com/api/v4/members/{token}?include={inc}",
                    cookie=cookie, referer=referer)
        d = json.loads(body)
        stats = {
            "name": d.get("name", ""),
            "headline": d.get("headline", ""),
            "answer_count": d.get("answer_count", 0),
            "articles_count": d.get("articles_count", 0),
            "columns_count": d.get("columns_count", 0),
            "question_count": d.get("question_count", 0),
            "zvideo_count": d.get("zvideo_count", 0),
            "pins_count": d.get("pins_count", 0),
            "follower_count": d.get("follower_count", 0),
        }
    except Exception as e:  # noqa: BLE001 - 抓取失败不能中断整体
        print(f"[zhihu stats] {login} 失败: {e}")

    # 动态列表
    acts = []
    try:
        body2 = _get(f"https://www.zhihu.com/api/v3/moments/{token}/activities"
                     f"?limit=30&desktop=true", cookie=cookie, referer=referer)
        data2 = json.loads(body2)
        for it in data2.get("data", []):
            tgt = it.get("target", {})
            kind = tgt.get("type", "")
            if kind == "article":
                act = {"kind": "article", "title": tgt.get("title", ""),
                       "excerpt": _strip_html(tgt.get("excerpt", ""))[:300],
                       "url": tgt.get("url", ""),
                       "published_ts": int(tgt.get("created", 0) or 0)}
            elif kind == "answer":
                q = tgt.get("question", {})
                q_title = q.get("title", "") if isinstance(q, dict) else ""
                # answer 的 id 在 tgt.id；问题 id 在 question.id
                aid = tgt.get("id", 0)
                qid = q.get("id", 0) if isinstance(q, dict) else 0
                url = f"https://www.zhihu.com/question/{qid}/answer/{aid}"
                act = {"kind": "answer", "title": q_title,
                       "excerpt": _strip_html(tgt.get("excerpt", ""))[:300],
                       "url": url,
                       "published_ts": int(tgt.get("created_time", 0) or 0)}
            elif kind == "pin":
                content = tgt.get("content", [])
                text = ""
                if isinstance(content, list) and content:
                    text = content[0].get("content", "") if isinstance(content[0], dict) else ""
                pid = tgt.get("id", 0)
                url = f"https://www.zhihu.com/pin/{pid}"
                act = {"kind": "pin", "title": _strip_html(text)[:60],
                       "excerpt": _strip_html(text)[:300], "url": url,
                       "published_ts": int(tgt.get("created", 0) or 0)}
            else:
                continue
            # 时间显示串：unix -> ISO
            if act["published_ts"]:
                act["published_at"] = datetime.fromtimestamp(
                    act["published_ts"], tz=timezone.utc).isoformat()
            acts.append(act)
    except Exception as e:  # noqa: BLE001
        print(f"[zhihu activities] {login} 失败: {e}")

    return stats, acts


# ---------------- 主入口 ----------------

def run_all(db_path: str = "./data/external_activities.db") -> None:
    """遍历 profiles，抓每个配置了博客/知乎的人的跨平台内容，落盘。"""
    profiles = _read_profiles()
    if not profiles:
        print("无 profiles 配置，跳过")
        return

    cookie = os.environ.get("ZHIHU_COOKIE", "")

    from .external_store import ExternalStore
    store = ExternalStore(db_path)
    store.init_schema()
    try:
        for login, cfg in profiles.items():
            # 博客
            blog = cfg.get("blog", "")
            if blog:
                try:
                    items = fetch_blog(login, blog)
                    if items:
                        n = store.upsert_activities(login, "blog", items)
                        print(f"[blog] {login}: 抓到 {len(items)} 条，新增 {n}")
                except Exception as e:  # noqa: BLE001
                    print(f"[blog] {login} 失败: {e}")

            # 知乎
            zhihu = cfg.get("zhihu", "")
            if zhihu and cookie:
                stats, acts = fetch_zhihu(login, zhihu, cookie)
                if stats:
                    store.upsert_zhihu_stats(login, stats)
                    print(f"[zhihu] {login}: 统计数已存 "
                          f"(回答{stats['answer_count']} 文章{stats['articles_count']})")
                if acts:
                    n = store.upsert_activities(login, "zhihu", acts)
                    print(f"[zhihu] {login}: 抓到 {len(acts)} 条动态，新增 {n}")
            elif zhihu and not cookie:
                print(f"[zhihu] {login}: 跳过（无 ZHIHU_COOKIE）")
    finally:
        store.close()


if __name__ == "__main__":
    run_all()