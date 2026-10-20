#!/usr/bin/env python3
"""每日历史快照 — GA4 / GSC 效果 / GSC sitemap 计数 / CF 边缘状态码 / /md/ 429 /
DeepSeek 可见性面板 入本地 SQLite（共享版）。

GSC Coverage 与 GA4 Realtime 无历史可查，本工具每天落一份快照到本地库，
供跨日对比（coverage.py 管 GSC Coverage 手动导出，本脚本管 API 可查的源）。

用法:
    .venv/bin/python snapshot.py run                      # 快照昨天（默认）
    .venv/bin/python snapshot.py run --date 2026-10-11    # 补/刷指定日（幂等，同日重跑覆盖）

存储: ~/projects/seo/data/snapshots.db（仓外；--db 或 SEO_SNAPSHOT_DB 可改）。
代理: cron 环境没有交互 shell 的代理变量，Google 源必须走代理——启动时读
~/.config/seo-tools/proxy.env（KEY=VALUE，setdefault 语义不覆盖已有环境变量）；
CF 源保持直连口径（trust_env=False，不吃注入的代理）+ 超时重试一次。
cron 口径: 退出码 0=全部源成功；任一源失败=该源数据不写、其余照写，
stderr 打 `FAIL <源>: <错误>` 且退出码 1 —— 监控按退出码非零告警即可。
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import time
from urllib.parse import urlsplit

import requests

import cf
import config
import ga
import gsc

DEFAULT_DB = os.environ.get("SEO_SNAPSHOT_DB", "~/projects/seo/data/snapshots.db")
GA4_METRICS = ["screenPageViews", "engagedSessions", "sessions", "activeUsers"]
TW_PREFIX = "/zh-tw/"  # 简繁分组口径：路径前缀即语言版本
# cron 环境没有交互 shell 的代理变量；Google 源必须走代理，故启动时从这里补
PROXY_ENV_FILE = os.environ.get("SEO_PROXY_ENV", "~/.config/seo-tools/proxy.env")


def load_env_file(path):
    """读 KEY=VALUE env 文件 → dict。缺文件/注释/空行容忍；支持 export 前缀与引号。"""
    out = {}
    try:
        with open(os.path.expanduser(path)) as f:
            lines = f.readlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if k.strip():
            out[k.strip()] = v
    return out


def apply_env_file(path=PROXY_ENV_FILE):
    """setdefault 语义注入 env 文件：已存在的环境变量（交互 shell/crontab 行内 env）优先。"""
    for k, v in load_env_file(path).items():
        os.environ.setdefault(k, v)


def direct_cf_session():
    """CF 口径=直连更稳：trust_env=False，不吃 apply_env_file 注入的代理变量。"""
    s = requests.Session()
    s.trust_env = False
    return s

SCHEMA = """
CREATE TABLE IF NOT EXISTS ga4_daily (
  date TEXT NOT NULL,
  section TEXT NOT NULL,          -- cn=简体页（非 /zh-tw/ 前缀）| tw=繁体页
  screen_page_views INTEGER NOT NULL,
  engaged_sessions INTEGER NOT NULL,
  sessions INTEGER NOT NULL,
  active_users INTEGER NOT NULL,
  PRIMARY KEY (date, section)
);
CREATE TABLE IF NOT EXISTS gsc_daily (
  date TEXT NOT NULL,
  site TEXT NOT NULL,
  clicks REAL NOT NULL,
  impressions REAL NOT NULL,
  ctr REAL NOT NULL,
  position REAL NOT NULL,
  PRIMARY KEY (date, site)
);
CREATE TABLE IF NOT EXISTS cf_edge_daily (
  date TEXT NOT NULL,
  status INTEGER NOT NULL,
  count INTEGER NOT NULL,
  PRIMARY KEY (date, status)
);
CREATE TABLE IF NOT EXISTS cf_md429_daily (
  date TEXT NOT NULL,
  host TEXT NOT NULL,
  count INTEGER NOT NULL,
  PRIMARY KEY (date, host)
);
CREATE TABLE IF NOT EXISTS sitemap_daily (
  date TEXT NOT NULL,
  site TEXT NOT NULL,
  sitemap TEXT NOT NULL,
  type TEXT NOT NULL,             -- GSC contents.type，如 WEB
  submitted INTEGER NOT NULL,
  indexed INTEGER NOT NULL,
  PRIMARY KEY (date, site, sitemap, type)
);
CREATE TABLE IF NOT EXISTS ds_visibility (
  run_date TEXT NOT NULL,
  keyword TEXT NOT NULL,
  variant TEXT NOT NULL,          -- bare=周检三层 | site_weekly=周检 site: 守卫 | site=月度索引召回诊断 | bare_ext=基线长尾全量
  hit INTEGER NOT NULL,           -- 目标域是否出现在结果里 0/1
  position INTEGER,               -- 最佳命中排位（1 起；未命中 NULL）
  rerank_score REAL,
  authority INTEGER,
  url TEXT,
  title TEXT,
  pub_date TEXT,
  results_total INTEGER NOT NULL,
  tier TEXT NOT NULL DEFAULT '',  -- G=守卫盘 | B=增长探测 | Q=问句 | brand=品牌词；''=非周检行
  PRIMARY KEY (run_date, keyword, variant)
);
CREATE TABLE IF NOT EXISTS ds_run_log (
  run_date TEXT NOT NULL,
  variant TEXT NOT NULL,
  requested INTEGER NOT NULL,     -- 实际发起请求数
  billable INTEGER NOT NULL,      -- 计费口径=HTTP 200 且 results 非空
  failed INTEGER NOT NULL,
  PRIMARY KEY (run_date, variant)
);
CREATE TABLE IF NOT EXISTS coverage_summary (
  date TEXT NOT NULL,
  bucket TEXT NOT NULL,           -- GSC issue 名，如 "Page with redirect"
  severity TEXT NOT NULL,         -- critical | non_critical
  source TEXT,
  validation TEXT,
  pages INTEGER NOT NULL,
  PRIMARY KEY (date, bucket)
);
CREATE TABLE IF NOT EXISTS coverage_urls (
  date TEXT NOT NULL,
  bucket TEXT NOT NULL,
  url TEXT NOT NULL,
  last_crawled TEXT,
  PRIMARY KEY (date, bucket, url)
);
"""


def open_db(path=DEFAULT_DB):
    """打开（必要时建库建表）并返回连接。目录不存在会自动创建。"""
    path = os.path.expanduser(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    # 迁移：2026-10-18 前建的 ds_visibility 没有 tier 列（三层跟踪集重构时加）
    cols = [r[1] for r in conn.execute("PRAGMA table_info(ds_visibility)")]
    if "tier" not in cols:
        conn.execute("ALTER TABLE ds_visibility ADD COLUMN tier TEXT NOT NULL DEFAULT ''")
        conn.commit()
    return conn


def resolve_date(value):
    """--date 缺省=昨天；给了必须是 YYYY-MM-DD。"""
    if value is None:
        return (dt.date.today() - dt.timedelta(days=1)).isoformat()
    return dt.date.fromisoformat(value).isoformat()  # 格式不对抛 ValueError


# ---------- GA4 ----------

def build_ga4_body(date, section):
    """runReport 请求体：单日、按简繁页路径前缀过滤。

    GA4 language 维度不分简繁，
    用 pagePath 前缀 /zh-tw/ 切——tw=前缀命中，cn=前缀不命中。
    """
    path_filter = {"filter": {"fieldName": "pagePath",
                              "stringFilter": {"matchType": "BEGINS_WITH",
                                               "value": TW_PREFIX}}}
    if section == "tw":
        dim_filter = path_filter
    elif section == "cn":
        dim_filter = {"notExpression": path_filter}
    else:
        raise ValueError(f"未知 section: {section!r}（只认 cn/tw）")
    return {
        "dateRanges": [{"startDate": date, "endDate": date}],
        "metrics": [{"name": m} for m in GA4_METRICS],
        "dimensionFilter": dim_filter,
    }


def ga4_section_values(resp):
    """runReport 响应 → {指标名: int}；无行（当日无流量）时全 0。"""
    _, metrics, rows = ga.format_rows(resp)
    vals = {m: 0 for m in GA4_METRICS}
    if rows:
        for name, v in zip(metrics, rows[0][1]):
            vals[name] = int(float(v or 0))
    return vals


def store_ga4(conn, date, section, values):
    conn.execute(
        "INSERT OR REPLACE INTO ga4_daily"
        " (date, section, screen_page_views, engaged_sessions, sessions, active_users)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (date, section, values["screenPageViews"], values["engagedSessions"],
         values["sessions"], values["activeUsers"]))


def fetch_ga4(conn, date, token, property_id):
    for section in ("cn", "tw"):
        r = requests.post(f"{ga.BASE}/properties/{property_id}:runReport",
                          headers={"Authorization": f"Bearer {token}"},
                          json=build_ga4_body(date, section), timeout=ga.TIMEOUT)
        r.raise_for_status()
        store_ga4(conn, date, section, ga4_section_values(r.json()))


# ---------- GSC ----------

def store_gsc(conn, date, site, row):
    conn.execute(
        "INSERT OR REPLACE INTO gsc_daily (date, site, clicks, impressions, ctr, position)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (date, site, row.get("clicks", 0), row.get("impressions", 0),
         row.get("ctr", 0), row.get("position", 0)))


def fetch_gsc(conn, date, token, site):
    """查 [date-3, date] 小窗口，按行自带日期入库。

    GSC 数据滞后 2-3 天，只查单日会让 cron 每天快照的「昨天」永远落空；
    带 3 天回看窗口，滞后的行在后续运行里幂等补齐。
    """
    start = (dt.date.fromisoformat(date) - dt.timedelta(days=3)).isoformat()
    resp = gsc.query_analytics(token, site, start, date, dimensions=["date"])
    for row in resp.get("rows", []):
        store_gsc(conn, row.get("keys", [date])[0], site, row)


# ---------- GSC sitemap 收录计数 ----------

def parse_sitemap_entries(resp):
    """sitemaps.list 响应 → [(sitemap路径, type, submitted, indexed)]。

    sitemap 索引文件本身没有 contents（计数挂在各子 sitemap 上），跳过；
    submitted/indexed 在响应里是字符串数字。
    """
    rows = []
    for e in resp.get("sitemap", []):
        for c in e.get("contents", []):
            rows.append((e.get("path", ""), c.get("type", "?"),
                         int(c.get("submitted", 0)), int(c.get("indexed", 0))))
    return rows


def store_sitemaps(conn, date, site, rows):
    conn.executemany(
        "INSERT OR REPLACE INTO sitemap_daily"
        " (date, site, sitemap, type, submitted, indexed) VALUES (?, ?, ?, ?, ?, ?)",
        [(date, site, sm, t, sub, idx) for sm, t, sub, idx in rows])


def fetch_sitemaps(conn, date, token, site):
    """每个 sitemap 的 submitted 计数 + 收录占位按日入库。

    ⚠️ contents[].indexed 已被 Google 废弃、恒为 0（Go 客户端文档原话
    "Indexed: Deprecated; do not use"，2026-10-17 实测确认）——列保留仅因
    评估时的表结构约定，有效信号是 submitted 趋势；收录率趋势在 API 侧没有
    便宜路径（勘误见仓外评估报告 gsc-inspection-eval-20261017.md）。
    配额近零（sitemaps 类与 Inspection 分开计）。
    """
    url = gsc.SITEMAPS_URL.format(site=gsc.quote(site, safe=""))
    r = gsc.api(token, "GET", url)
    r.raise_for_status()
    store_sitemaps(conn, date, site, parse_sitemap_entries(r.json()))


# ---------- CF 边缘 ----------

def store_cf_edge(conn, date, by_status):
    for status, count in by_status.items():
        conn.execute(
            "INSERT OR REPLACE INTO cf_edge_daily (date, status, count) VALUES (?, ?, ?)",
            (date, int(status), int(count)))


def _cf_query(token, query, attempts=2):
    """CF 查询：直连 session + 超时重试一次（cron 场景一次误超时就漏一天）。"""
    session = direct_cf_session()
    for i in range(attempts):
        try:
            return cf.run_query(token, query, session=session)
        except requests.Timeout:
            if i == attempts - 1:
                raise
    raise AssertionError("unreachable")


def fetch_cf_edge(conn, date, token, zone):
    resp = _cf_query(token, cf.build_edge_query(zone, date, date, eyeball=True))
    store_cf_edge(conn, date, cf.extract_edge_rows(resp).get(date, {}))


def store_cf_md429(conn, date, by_host):
    for host, count in by_host.items():
        conn.execute(
            "INSERT OR REPLACE INTO cf_md429_daily (date, host, count) VALUES (?, ?, ?)",
            (date, host, int(count)))


def fetch_cf_md429(conn, date, token, zone):
    """/md/ 路径 429 日计数（搜索上线配套监控，正常应≈0；判读口径见 AGENTS.md）。"""
    resp = _cf_query(token, cf.build_md429_query(zone, date))
    store_cf_md429(conn, date, cf.extract_md429_rows(resp))


# ---------- DeepSeek 可见性面板 ----------
# spec 见仓外文档（2026-10-18 定稿）。计费=$0.75/1000 次成功请求
# （HTTP 200 且 results 非空才算钱，空结果/失败免费），count=50 拉满不加价。

DS_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
DS_ENV_FILE = "~/.config/seo-tools/deepseek.env"
DS_RAW_DIR = "~/projects/seo/data/ds-visibility"
DS_BRAND_KEYWORD = "显密文库"
DS_KEYWORDS = [
    # 品牌（1）
    "显密文库",
    # 经名（15）
    "金刚经", "心经", "楞严经", "法华经", "华严经", "阿弥陀经", "地藏经", "维摩诘经",
    "圆觉经", "药师经", "坛经", "百喻经", "杂阿含经", "大般涅槃经", "金光明经",
    # 概念（12）
    "空性", "菩提心", "四圣谛", "十二因缘", "六度", "中观", "唯识", "净土", "禅宗",
    "密宗", "因果", "轮回",
    # 人物（8）
    "印光法师", "弘一法师", "虚云老和尚", "太虚大师", "多识仁波切", "谈锡永", "陈兵",
    "广超法师",
    # GSC 实证长尾（8）
    "准提咒感应", "药师佛感应", "掌中解脱", "禅诗三百首", "燃指供佛", "三事求加",
    "罗云忍辱经", "杂阿含经白话译解",
    # 站点定位（2）
    "佛经白话文", "佛经在线阅读",
]


# Tier G 60 词清单锁死在基线原始 JSON（不入仓——变了就没法比），按基线清单顺序三批轮换
DS_TIER_G_FILE = "~/projects/seo/data/ds-visibility/2026-10-18-bare_ext.json"
DS_TIER_G_EPOCH_MONDAY = dt.date(2026, 10, 19)  # 基线后首个周一=批 0
DS_TIER_B = [
    # 经名 6 + 概念 4 + 人物 3 + 站点定位 2（当前命中≈0，任何新命中都是增长信号）
    "金刚经", "心经", "楞严经", "法华经", "华严经", "药师经",
    "空性", "菩提心", "净土", "因果",
    "印光法师", "多识仁波切", "谈锡永",
    "佛经白话文", "佛经在线阅读",
]
DS_TIER_Q = [
    # 问句形态（实验槽位，每季度可换词，换词记录进仓外 spec）
    "金刚经白话文在线阅读", "心经白话解释", "什么是空性", "学佛入门推荐", "楞严经白话",
    "佛经全文免费阅读", "佛教网站推荐", "四圣谛是什么意思", "轮回是真的吗",
    "禅宗和净土宗的区别",
]


def load_tier_g(path=DS_TIER_G_FILE):
    """读 Tier G 60 词（基线 bare_ext 原始 JSON，按清单顺序）。缺文件必须吵——
    守卫盘清单是锁死的比对基准，静默降级等于守卫失灵。"""
    p = os.path.expanduser(path)
    try:
        with open(p) as f:
            raw = json.load(f)
    except OSError as ex:
        raise RuntimeError(f"Tier G 清单读不了: {p}: {ex}")
    return [e["keyword"] for e in raw]


def ds_weekly_set(date, tier_g_words):
    """周检 46 词 = Tier G 当周批 20（周次 mod 3 轮换）+ B 15 + Q 10 + 品牌 1。

    返回 [(keyword, tier)]。周次以基线后首个周一为 epoch，跨年连续。
    """
    d = dt.date.fromisoformat(date)
    monday = d - dt.timedelta(days=d.weekday())
    weeks = (monday - DS_TIER_G_EPOCH_MONDAY).days // 7
    batch = weeks % 3
    g = tier_g_words[batch * 20:(batch + 1) * 20]
    return ([(kw, "G") for kw in g]
            + [(kw, "B") for kw in DS_TIER_B]
            + [(kw, "Q") for kw in DS_TIER_Q]
            + [(DS_BRAND_KEYWORD, "brand")])


class DsBillingStop(RuntimeError):
    """402 余额耗尽：整轮停跑（逐词继续只是白烧重试），走 cron 告警链路上报。"""


def ds_api_key(path=DS_ENV_FILE):
    """从 env 文件读 key（DEEPSEEK_API_KEY=...）。key 不落日志不落仓。"""
    return load_env_file(path).get("DEEPSEEK_API_KEY")


def ds_due(date, variant):
    """例行门控：bare/site_weekly=每周一；site=每月 18 号起最近的周一（与首发基线 10-18 对齐）。"""
    d = dt.date.fromisoformat(date)
    if variant in ("bare", "site_weekly"):
        return d.weekday() == 0
    if variant == "site":
        return d.weekday() == 0 and 18 <= d.day <= 24
    raise ValueError(f"未知 variant: {variant!r}")


def ds_parse_hit(results, domain):
    """results[] → (hit, position, 命中条)。host 精确或子域匹配（含 www / zh-tw 路径）。"""
    for i, r in enumerate(results):
        host = (urlsplit(r.get("url") or "").hostname or "").lower()
        if host == domain or host.endswith("." + domain):
            return 1, i + 1, r
    return 0, None, None


def ds_search(session, key, query, sleep=time.sleep, max_attempts=4):
    """POST /v1/tools/search。返回 {"results": [...], "billable": bool}。

    计费纪律：billable = 200 且 results 非空；408/429/5xx 指数退避重试；
    402 → DsBillingStop（停跑）；其他 4xx 不重试直接 RuntimeError。
    错误消息只带状态码与响应体片段，绝不带 key。
    """
    for attempt in range(max_attempts):
        r = session.post(DS_SEARCH_URL,
                         headers={"Authorization": f"Bearer {key}"},
                         json={"query": query, "count": 50, "need_content": False},
                         timeout=30)
        if r.status_code == 200:
            results = r.json().get("results", [])
            return {"results": results, "billable": bool(results)}
        if r.status_code == 402:
            raise DsBillingStop("DeepSeek 余额不足（402），面板停跑")
        if r.status_code in (408, 429) or r.status_code >= 500:
            if attempt < max_attempts - 1:
                sleep(min(2 ** attempt * 2, 30))
                continue
            raise RuntimeError(f"HTTP {r.status_code} 重试 {max_attempts} 次仍失败")
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    raise AssertionError("unreachable")


def run_ds_panel(conn, run_date, keywords, variant, domain,
                 search_fn=None, raw_dir=None, tier_map=None):
    """跑一批关键词并入库。返回 {requested, billable, failed, hits}。

    tier_map: {keyword: tier}（G/B/Q/brand），缺省 ''。单词失败记数继续跑；
    DsBillingStop 先落 run_log 再抛出（停跑但账要留）。
    """
    tier_map = tier_map or {}
    if search_fn is None:
        key = ds_api_key()
        if not key:
            raise RuntimeError(f"缺 DEEPSEEK_API_KEY：{DS_ENV_FILE}")
        session = direct_cf_session()  # 同 CF 口径：国内服务先试直连（trust_env=False）
        search_fn = lambda q: ds_search(session, key, q)  # noqa: E731

    stats = {"requested": 0, "billable": 0, "failed": 0, "hits": 0}
    raw = []
    try:
        for kw in keywords:
            query = kw if variant == "bare" else f"site:{domain} {kw}"
            stats["requested"] += 1
            try:
                out = search_fn(query)
            except DsBillingStop:
                raise
            except Exception as ex:
                stats["failed"] += 1
                raw.append({"keyword": kw, "query": query, "error": str(ex)})
                continue
            stats["billable"] += 1 if out["billable"] else 0
            results = out["results"]
            hit, pos, best = ds_parse_hit(results, domain)
            stats["hits"] += hit
            conn.execute(
                "INSERT OR REPLACE INTO ds_visibility (run_date, keyword, variant, hit,"
                " position, rerank_score, authority, url, title, pub_date, results_total,"
                " tier) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_date, kw, variant, hit, pos,
                 best.get("rerank_score") if best else None,
                 best.get("authority") if best else None,
                 best.get("url") if best else None,
                 best.get("title") if best else None,
                 best.get("date") if best else None,
                 len(results), tier_map.get(kw, "")))
            raw.append({"keyword": kw, "query": query, "hit": hit, "position": pos,
                        "billable": out["billable"], "results": results})
    finally:
        conn.execute(
            "INSERT OR REPLACE INTO ds_run_log (run_date, variant, requested, billable, failed)"
            " VALUES (?, ?, ?, ?, ?)",
            (run_date, variant, stats["requested"], stats["billable"], stats["failed"]))
        conn.commit()
    if raw_dir:
        d = os.path.expanduser(raw_dir)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"{run_date}-{variant}.json"), "w") as f:
            json.dump(raw, f, ensure_ascii=False, indent=1)
    return stats


def panel_report(conn, run_date, variant):
    """一轮的聚合（分层口径）：Tier G 守卫数（position=1 才算守住）/ 品牌词排位 /
    Tier B+Q 命中数与明细。fail_alerts=须走 cron FAIL 链路上报的（守卫词掉 top1、
    品牌词掉出前 50），**只挂 site: 前缀变体**（site_weekly/site）——G 锁单基线是
    site: 查询（position 1=索引存在性），bare 裸词天然 0 top1，挂守卫会每周误报；
    bare 侧品牌掉出降级为 notes 记档（同名实体干扰是已知项）。"""
    guard = variant in ("site_weekly", "site")
    cur = {r[0]: r for r in conn.execute(
        "SELECT keyword, hit, position, rerank_score, authority, tier FROM ds_visibility"
        " WHERE run_date=? AND variant=?", (run_date, variant))}
    prev_date = conn.execute(
        "SELECT MAX(run_date) FROM ds_visibility WHERE run_date<? AND variant=?",
        (run_date, variant)).fetchone()[0]
    prev = {}
    if prev_date:
        prev = {r[0]: r for r in conn.execute(
            "SELECT keyword, hit, position, rerank_score, authority, tier FROM ds_visibility"
            " WHERE run_date=? AND variant=?", (prev_date, variant))}

    rep = {"date": run_date, "variant": variant, "prev_date": prev_date,
           "fail_alerts": [], "notes": []}

    g_rows = {kw: r for kw, r in cur.items() if r[5] == "G"}
    if g_rows:
        guarded = {kw: r for kw, r in g_rows.items() if r[1] and r[2] == 1}
        dropped = sorted((kw, r[2]) for kw, r in g_rows.items() if kw not in guarded)
        rep["tier_g"] = {"total": len(g_rows), "guarded": len(guarded),
                         "dropped": dropped}
        if guard:
            for kw, pos in dropped:
                rep["fail_alerts"].append(
                    f"守卫词「{kw}」掉出 top1（现 {'未命中' if pos is None else f'position {pos}'}）")

    brand = cur.get(DS_BRAND_KEYWORD)
    if brand:
        prev_brand = prev.get(DS_BRAND_KEYWORD)
        rep["brand"] = {"position": brand[2],
                        "prev_position": prev_brand[2] if prev_brand else None}
        if not brand[1]:
            if guard:
                rep["fail_alerts"].append(f"品牌词「{DS_BRAND_KEYWORD}」掉出 DeepSeek 前 50")
            else:
                rep["notes"].append(f"品牌词「{DS_BRAND_KEYWORD}」bare 变体掉出前 50"
                                    "（同名实体干扰为已知项，记档不告警）")
        elif prev_brand and prev_brand[1] and brand[2] < prev_brand[2]:
            rep["notes"].append(
                f"品牌词升位 {prev_brand[2]} → {brand[2]}")

    bq = {kw: r for kw, r in cur.items() if r[5] in ("B", "Q")}
    rep["bq"] = {"hits": sum(1 for r in bq.values() if r[1]),
                 "detail": sorted((kw, r[5], r[2]) for kw, r in bq.items() if r[1])}
    prev_bq_hits = sum(1 for r in prev.values() if r[5] in ("B", "Q") and r[1]) if prev else None
    rep["prev_bq_hits"] = prev_bq_hits
    return rep


def print_panel_report(rep):
    print(f"\n  DeepSeek 可见性（{rep['date']} {rep['variant']}）：")
    if "tier_g" in rep:
        g = rep["tier_g"]
        print(f"    Tier G 守卫 {g['guarded']}/{g['total']}"
              + (f"，掉出 top1: {', '.join(kw for kw, _ in g['dropped'])}" if g["dropped"]
                 else "，全守住"))
    if "brand" in rep:
        b = rep["brand"]
        pos = b["position"] if b["position"] else "未命中"
        print(f"    品牌词 position {pos}"
              + (f"（上轮 {b['prev_position']}）" if b["prev_position"] else ""))
    if "bq" in rep:
        q = rep["bq"]
        line = f"    Tier B/Q 命中 {q['hits']}"
        if rep.get("prev_bq_hits") is not None:
            line += f"（上轮 {rep['prev_bq_hits']}）"
        print(line)
        for kw, tier, pos in q["detail"][:15]:
            print(f"      + [{tier}] {kw} position {pos}")
    for n in rep["notes"]:
        print(f"    记档: {n}")
    for a in rep["fail_alerts"]:
        print(f"  ALERT ds_visibility: {a}", file=sys.stderr)


# ---------- 编排 ----------

def run_snapshot(date, db_path, fetchers):
    """按 fetchers={源名: fn(conn, date)} 逐源执行；单源失败不拖垮其余源。

    返回 [(源名, 异常), ...]，空列表=全部成功。同日重跑覆盖（各 store 均 upsert）。
    """
    conn = open_db(db_path)
    failures = []
    try:
        for name, fn in fetchers.items():
            try:
                fn(conn, date)
                conn.commit()
                print(f"  OK   {name}")
            except Exception as ex:
                conn.rollback()
                failures.append((name, ex))
                print(f"  FAIL {name}: {ex}", file=sys.stderr)
    finally:
        conn.close()
    return failures


def build_fetchers(args):
    """按配置构造三源 fetcher；缺哪个配置就在执行时由对应源报错（不连累其他源）。"""
    key_path = os.path.expanduser(args.key)

    def google_token():
        return gsc.get_token(key_path)

    def do_gsc(conn, date):
        site = gsc.choose_site(gsc.list_sites(google_token()), args.site)
        if not site:
            raise RuntimeError("未配 gsc_site（或 --site 不在可访问列表）")
        fetch_gsc(conn, date, google_token(), site)

    def do_gsc_sitemaps(conn, date):
        site = gsc.choose_site(gsc.list_sites(google_token()), args.site)
        if not site:
            raise RuntimeError("未配 gsc_site（或 --site 不在可访问列表）")
        fetch_sitemaps(conn, date, google_token(), site)

    def do_ga4(conn, date):
        prop = config.require("ga_property", "GA_PROPERTY", args.property)
        fetch_ga4(conn, date, ga.get_token(key_path), prop)

    def do_cf(conn, date):
        zone = config.require("cf_zone", "CF_ZONE", args.zone)
        cf_key = os.path.expanduser(args.cf_key)
        token = open(cf_key).read().strip()
        fetch_cf_edge(conn, date, token, zone)

    def do_cf_md429(conn, date):
        zone = config.require("cf_zone", "CF_ZONE", args.zone)
        cf_key = os.path.expanduser(args.cf_key)
        token = open(cf_key).read().strip()
        fetch_cf_md429(conn, date, token, zone)

    def do_ds(conn, date):
        mode = args.ds
        if mode == "off":
            return
        domain = gsc.normalize_site(
            config.resolve("gsc_site", "GSC_SITE", args.site)
            or config.require("origin", "ORIGIN"))
        variants = [v for v in ("bare", "site_weekly", "site")
                    if mode in ("all", v) or (mode == "auto" and ds_due(date, v))]
        extra = _ds_extra_keywords(args.ds_extra_csv) if args.ds_extra_csv else []
        if not variants and not extra:
            print("  (ds_visibility: 今日无例行档，跳过——bare/site_weekly=每周一，"
                  "site=每月18号起最近周一)")
            return
        alerts = []
        kw_tiers = (ds_weekly_set(date, load_tier_g())
                    if ("bare" in variants or "site_weekly" in variants) else None)
        for v in variants:
            if v == "bare":
                run_ds_panel(conn, date, [kw for kw, _ in kw_tiers], v, domain,
                             raw_dir=DS_RAW_DIR, tier_map=dict(kw_tiers))
            elif v == "site_weekly":
                # 周检第二变体小集：G 当周批 20 + 品牌词，site: 前缀=索引存在性守卫
                # 口径（与 G 锁单基线一致）；守卫告警只挂这个变体。与 site 月诊
                # （旧 46 词集）用独立 variant 区分，ds_run_log 对账行不互撞。
                guard = [(kw, t) for kw, t in kw_tiers if t in ("G", "brand")]
                run_ds_panel(conn, date, [kw for kw, _ in guard], v, domain,
                             raw_dir=DS_RAW_DIR, tier_map=dict(guard))
            else:  # site: 月度诊断用原 46 词集（与首发基线 100% 命中率可比）
                run_ds_panel(conn, date, DS_KEYWORDS, v, domain, raw_dir=DS_RAW_DIR)
            rep = panel_report(conn, date, v)
            print_panel_report(rep)
            alerts.extend(rep["fail_alerts"])
        if extra:  # 首发基线用：GSC top60 实证查询词（去重后）按裸查询补跑。
            # 用独立 variant=bare_ext：同 run_date 同 variant 会互相覆盖 ds_run_log
            # 对账行，且把补跑词混进 46 词跟踪集的命中率聚合与环比 movers。
            run_ds_panel(conn, date, extra, "bare_ext", domain, raw_dir=DS_RAW_DIR)
        if alerts:
            # 数据已落库（run_ds_panel 内部 commit）；raise 走 FAIL 链路上报
            raise RuntimeError("守卫告警: " + "；".join(alerts))

    return {"gsc": do_gsc, "gsc_sitemaps": do_gsc_sitemaps,
            "ga4": do_ga4, "cf": do_cf, "cf_md429": do_cf_md429,
            "ds_visibility": do_ds}


def _ds_extra_keywords(csv_path):
    """GSC  Queries 导出 CSV → 去重 top60 词表（剔除已在 46 词跟踪集里的）。"""
    import csv
    with open(os.path.expanduser(csv_path), encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    out = []
    for r in rows[1:]:  # 跳表头
        kw = (r[0] if r else "").strip()
        if kw and kw not in DS_KEYWORDS and kw not in out:
            out.append(kw)
        if len(out) >= 60:
            break
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="快照指定日（默认昨天），幂等可重跑")
    run.add_argument("--date", default=None, help="YYYY-MM-DD，默认昨天")
    run.add_argument("--db", default=DEFAULT_DB, help="SQLite 路径")
    run.add_argument("--key", default=os.environ.get("GOOGLE_APPLICATION_CREDENTIALS",
                                                     gsc.DEFAULT_KEY))
    run.add_argument("--cf-key", default=os.environ.get("CF_API_TOKEN", cf.DEFAULT_KEY))
    run.add_argument("--site", default=None, help="GSC 资源（默认读 sites.json）")
    run.add_argument("--property", default=None, help="GA4 属性 ID（默认读 sites.json）")
    run.add_argument("--zone", default=None, help="CF zone ID（默认读 sites.json）")
    run.add_argument("--ds", choices=["auto", "off", "bare", "site_weekly", "site", "all"],
                     default="auto",
                     help="DeepSeek 可见性面板：auto=按档（bare+site_weekly 每周一 / "
                          "site 每月18号起最近周一），off=关闭，其余=强制跑对应变体")
    run.add_argument("--ds-extra-csv", default=None,
                     help="首发基线用：GSC Queries 导出 CSV，去重 top60 按裸查询补跑")
    args = ap.parse_args()

    if args.cmd == "run":
        apply_env_file()  # cron 环境无代理变量：Google 源必须走代理，从 env 文件补
        try:
            date = resolve_date(args.date)
        except ValueError:
            sys.exit(f"--date 必须是 YYYY-MM-DD: {args.date!r}")
        db_path = os.path.expanduser(args.db)
        print(f"=== 快照 {date} → {db_path} ===")
        failures = run_snapshot(date, db_path, build_fetchers(args))
        if failures:
            sys.exit(1)


if __name__ == "__main__":
    main()
