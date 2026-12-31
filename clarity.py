#!/usr/bin/env python3
"""Microsoft Clarity Data Export API 复查 — Bearer Token 只读（共享版）。

⚠️ 配额限制：Clarity Data Export API 调用限制为每天每个项目 10 次，
时间窗口仅支持最近 1 / 2 / 3 天，单次最多返回 1,000 行且不支持分页。
本脚本每次运行严格只发 1 次 HTTP 请求；建议配合 --save 保存原始 JSON，
后续用 --from-file 本地反复分析（消耗 0 次配额）。

用法:
    .venv/bin/python clarity.py                                 # 近 3 天按 Device（1 次请求）
    .venv/bin/python clarity.py --days 1 --dim Browser          # 近 1 天按浏览器
    .venv/bin/python clarity.py --days 3 --dim Device --dim2 OS # 单次请求双维交叉
    .venv/bin/python clarity.py --days 3 --dim none             # 不拆维度，全项目汇总
    .venv/bin/python clarity.py --days 3 --dim Device --save out.json
    .venv/bin/python clarity.py --from-file out.json            # 本地离线解析（0 次请求）
    .venv/bin/python clarity.py --days 3 --dim Device --json    # 输出原始 JSON（可接 jq）
    .venv/bin/python clarity.py --days 3 --dim Device --dry-run # 预览请求，不发网络请求

Token 放 ~/.config/seo-tools/clarity-api-token.txt（或在环境变量 CLARITY_API_TOKEN 中提供）。
"""
import argparse
import json
import os
import sys

import requests

API_URL = "https://www.clarity.ms/export-data/api/v1/project-live-insights"
DEFAULT_KEY = "~/.config/seo-tools/clarity-api-token.txt"
TIMEOUT = 60

VALID_DIMS = (
    "Browser",
    "Device",
    "Country",
    "OS",
    "Source",
    "Medium",
    "Campaign",
    "Channel",
    "URL",
)

# Clarity 查询参数名用 URL，但返回 JSON 行里的键名为 Url
DIM_RESPONSE_KEYS = {
    "URL": "Url",
}

FRICTION_METRICS = (
    ("DeadClickCount", "dead_click_pct", "dead_click_count"),
    ("RageClickCount", "rage_click_pct", "rage_click_count"),
    ("QuickbackClick", "quickback_pct", "quickback_count"),
    ("ExcessiveScroll", "excessive_scroll_pct", "excessive_scroll_count"),
    ("ScriptErrorCount", "script_error_pct", "script_error_count"),
    ("ErrorClickCount", "error_click_pct", "error_click_count"),
)


def _num(val):
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def load_token(key_arg=None, env_var="CLARITY_API_TOKEN"):
    """解析 Bearer Token：--key 文件路径 > 环境变量（支持原始 token 或路径）> 默认文件。"""
    if key_arg:
        p = os.path.expanduser(key_arg)
        if not os.path.exists(p):
            sys.exit(
                f"找不到 Clarity token 文件: {p}\n"
                f"请在 Clarity 后台 Settings → Data Export 生成 API token 并写入该文件，"
                f"或通过环境变量 {env_var} 传入。"
            )
        token = open(p, encoding="utf-8").read().strip()
        if not token:
            sys.exit(f"Clarity token 文件为空: {p}")
        return token

    env_val = (os.environ.get(env_var) or "").strip()
    if env_val:
        expanded = os.path.expanduser(env_val)
        if os.path.isfile(expanded):
            token = open(expanded, encoding="utf-8").read().strip()
            if token:
                return token
        return env_val

    default_path = os.path.expanduser(DEFAULT_KEY)
    if not os.path.exists(default_path):
        sys.exit(
            f"找不到 Clarity token 文件: {default_path}\n"
            f"请在 Clarity 后台 Settings → Data Export 生成 API token 并写入该文件，"
            f"或通过 --key / 环境变量 {env_var} 提供。"
        )
    token = open(default_path, encoding="utf-8").read().strip()
    if not token:
        sys.exit(f"Clarity token 文件为空: {default_path}")
    return token


def normalize_dims(dim1="Device", dim2=None, dim3=None):
    """校验并规范化 0~3 个维度参数。dim1='none' 表示不分组汇总。"""
    raw = [dim1, dim2, dim3]
    if dim1 and str(dim1).lower() == "none":
        if dim2 or dim3:
            raise ValueError("--dim none 不能与 --dim2 / --dim3 同时使用")
        return []

    canonical = {d.lower(): d for d in VALID_DIMS}
    out = []
    for idx, d in enumerate(raw, 1):
        if d is None or str(d).strip() == "":
            continue
        key = str(d).strip().lower()
        if key == "none":
            continue
        if key not in canonical:
            raise ValueError(
                f"不支持的维度 dimension{idx}={d!r}。可选值: {', '.join(VALID_DIMS)} 或 none"
            )
        norm = canonical[key]
        if norm in out:
            raise ValueError(f"维度重复: {norm}")
        out.append(norm)
    return out


def build_params(days=3, dims=None):
    """构造 project-live-insights 查询参数（单次请求）。"""
    if days not in (1, 2, 3):
        raise ValueError("numOfDays 仅支持 1、2 或 3（Clarity API 限制）")
    params = {"numOfDays": str(days)}
    for idx, dim in enumerate(dims or (), 1):
        if idx > 3:
            raise ValueError("Clarity API 单次请求最多支持 3 个维度")
        params[f"dimension{idx}"] = dim
    return params


def fetch_insights(token, days=3, dims=None, timeout=TIMEOUT, session=None):
    """执行严格 1 次 Clarity Data Export API 请求并返回原始 JSON 列表。"""
    params = build_params(days=days, dims=dims)
    get = (session or requests).get
    try:
        r = get(
            API_URL,
            params=params,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=timeout,
        )
    except requests.RequestException as ex:
        raise RuntimeError(f"Clarity API 网络错误: {type(ex).__name__}") from None

    if r.status_code == 429:
        raise RuntimeError(
            "Clarity API 返回 429：已达到每日每个项目 10 次调用上限，请次日再试"
            "（或用 --from-file 读取此前 --save 保存的本地快照）。"
        )
    if r.status_code in (401, 403):
        raise RuntimeError(
            f"Clarity API 返回 {r.status_code}：token 无效、已过期或不属于目标项目。"
        )
    if r.status_code >= 400:
        raise RuntimeError(f"Clarity API HTTP {r.status_code}: {r.text[:240]}")

    try:
        data = r.json()
    except ValueError:
        raise RuntimeError("Clarity API 返回内容不是合法 JSON") from None
    if not isinstance(data, list):
        raise RuntimeError("Clarity API 返回结构异常（预期为指标数组）")
    return data


def _extract_dim_values(row, dims):
    """从指标行提取维度值元组（兼容 URL -> Url 等大小写差异）。"""
    if not dims:
        return ("total",)
    lower_map = {k.lower(): v for k, v in row.items()}
    vals = []
    for d in dims:
        resp_key = DIM_RESPONSE_KEYS.get(d, d)
        if resp_key in row:
            vals.append(str(row[resp_key]))
        elif d in row:
            vals.append(str(row[d]))
        elif d.lower() in lower_map:
            vals.append(str(lower_map[d.lower()]))
        else:
            vals.append("?")
    return tuple(vals)


def _infer_dims_from_payload(raw_metrics):
    """从离线 JSON 文件中自动推断维度列名（--from-file 时使用）。"""
    known_resp_keys = {DIM_RESPONSE_KEYS.get(d, d).lower(): d for d in VALID_DIMS}
    found = []
    for entry in raw_metrics:
        for row in entry.get("information") or []:
            for k in row.keys():
                lk = k.lower()
                if lk in known_resp_keys and known_resp_keys[lk] not in found:
                    found.append(known_resp_keys[lk])
            if found:
                return found
    return found


def parse_insights(raw_metrics, dims=None):
    """解析 Clarity 原始指标数组 → (summary_dict, rows_list)。

    字段口径（实测核对）：
    - Traffic.totalSessionCount = 已剔除机器人的真人会话数（与摩擦指标 sessionsCount 一致）
    - Traffic.totalBotSessionCount = 独立计数的机器人会话数（与前者相加才是总会话）
    - Traffic.pagesPerSessionPercentage = 原始「页/会话」均值（非百分比）
    """
    if not isinstance(raw_metrics, list):
        raise ValueError("Clarity 响应须为 JSON 数组")

    if dims is None:
        dims = _infer_dims_from_payload(raw_metrics)

    metric_map = {}
    for entry in raw_metrics:
        if isinstance(entry, dict) and entry.get("metricName") and isinstance(entry.get("information"), list):
            metric_map[entry["metricName"]] = entry["information"]

    buckets = {}

    def ensure(key_tuple):
        if key_tuple not in buckets:
            buckets[key_tuple] = {
                "dims": key_tuple,
                "label": " · ".join(key_tuple),
                "human_sessions": 0,
                "bot_sessions": 0,
                "distinct_users": 0,
                "pages_per_session": 0.0,
                "total_time_sec": 0,
                "active_time_sec": 0,
                "scroll_depth_pct": 0.0,
                "dead_click_pct": 0.0,
                "dead_click_count": 0,
                "rage_click_pct": 0.0,
                "rage_click_count": 0,
                "quickback_pct": 0.0,
                "quickback_count": 0,
                "excessive_scroll_pct": 0.0,
                "excessive_scroll_count": 0,
                "script_error_pct": 0.0,
                "script_error_count": 0,
                "error_click_pct": 0.0,
                "error_click_count": 0,
            }
        return buckets[key_tuple]

    for row in metric_map.get("Traffic", []):
        b = ensure(_extract_dim_values(row, dims))
        b["human_sessions"] = round(_num(row.get("totalSessionCount")))
        b["bot_sessions"] = round(_num(row.get("totalBotSessionCount")))
        b["distinct_users"] = round(_num(row.get("distinctUserCount")))
        b["pages_per_session"] = round(_num(row.get("pagesPerSessionPercentage")), 2)

    for row in metric_map.get("EngagementTime", []):
        b = ensure(_extract_dim_values(row, dims))
        b["total_time_sec"] = round(_num(row.get("totalTime")))
        b["active_time_sec"] = round(_num(row.get("activeTime")))

    for row in metric_map.get("ScrollDepth", []):
        b = ensure(_extract_dim_values(row, dims))
        b["scroll_depth_pct"] = round(_num(row.get("averageScrollDepth")), 1)

    for metric_name, pct_key, cnt_key in FRICTION_METRICS:
        for row in metric_map.get(metric_name, []):
            b = ensure(_extract_dim_values(row, dims))
            if not b["human_sessions"] and row.get("sessionsCount"):
                b["human_sessions"] = round(_num(row.get("sessionsCount")))
            b[pct_key] = round(_num(row.get("sessionsWithMetricPercentage")), 2)
            b[cnt_key] = round(_num(row.get("subTotal")))

    rows = sorted(
        buckets.values(),
        key=lambda r: (r["human_sessions"], r["bot_sessions"], r["label"]),
        reverse=True,
    )

    total_human = sum(r["human_sessions"] for r in rows)
    total_bot = sum(r["bot_sessions"] for r in rows)
    total_all = total_human + total_bot
    total_users = sum(r["distinct_users"] for r in rows)

    def weighted(field, digits=1):
        if total_human <= 0:
            return 0.0
        val = sum(r[field] * r["human_sessions"] for r in rows) / total_human
        return round(val, digits)

    summary = {
        "dims": list(dims),
        "row_count": len(rows),
        "truncated_warning": any(len(v) >= 1000 for v in metric_map.values()),
        "human_sessions": total_human,
        "bot_sessions": total_bot,
        "bot_share_pct": round((total_bot / total_all) * 100, 1) if total_all > 0 else 0.0,
        "distinct_users": total_users,
        "pages_per_session": weighted("pages_per_session", 2),
        "total_time_sec": round(weighted("total_time_sec", 0)),
        "active_time_sec": round(weighted("active_time_sec", 0)),
        "scroll_depth_pct": weighted("scroll_depth_pct", 1),
        "dead_click_pct": weighted("dead_click_pct", 2),
        "rage_click_pct": weighted("rage_click_pct", 2),
        "quickback_pct": weighted("quickback_pct", 2),
        "excessive_scroll_pct": weighted("excessive_scroll_pct", 2),
        "script_error_pct": weighted("script_error_pct", 2),
        "error_click_pct": weighted("error_click_pct", 2),
    }
    return summary, rows


def fmt_duration(seconds):
    s = round(_num(seconds))
    if s < 60:
        return f"{s}s"
    m, rem = divmod(s, 60)
    return f"{m}m{rem:02d}s"


def print_report(summary, rows, header_note="", limit=20):
    dims_desc = " × ".join(summary["dims"]) if summary["dims"] else "全项目汇总"
    print(f"=== Microsoft Clarity（维度: {dims_desc}）===")
    if header_note:
        print(f"  {header_note}")
    if summary.get("truncated_warning"):
        print("  ⚠️  返回行数触及单次 1,000 行上限（无分页），各指标可能独立截断，请谨慎判读高基数维度。")

    print(
        f"  真人会话 {summary['human_sessions']:,} | 拦截机器 {summary['bot_sessions']:,} "
        f"({summary['bot_share_pct']:.1f}%) | 去重用户 {summary['distinct_users']:,} | "
        f"页/会话 {summary['pages_per_session']:.2f}"
    )
    print(
        f"  活跃阅读 {fmt_duration(summary['active_time_sec'])} / 总停留 {fmt_duration(summary['total_time_sec'])} | "
        f"滚动深度 {summary['scroll_depth_pct']:.1f}%"
    )
    print(
        f"  摩擦率: 无效点击 {summary['dead_click_pct']:.2f}% | 愤怒连点 {summary['rage_click_pct']:.2f}% | "
        f"秒退 {summary['quickback_pct']:.2f}% | 脚本报错 {summary['script_error_pct']:.2f}%"
    )

    if not rows:
        print("\n  (无数据)")
        return

    print()
    print(
        f"  {'维度值':26} {'真人':>7} {'机器':>7} {'用户':>7} {'页/次':>6} "
        f"{'活跃':>7} {'滚动%':>6} {'无效%':>6} {'愤怒%':>6} {'秒退%':>6} {'报错%':>6}"
    )
    print("  " + "-" * 102)
    shown = rows[:limit]
    for r in shown:
        label = r["label"]
        if len(label) > 26:
            label = label[:23] + "..."
        print(
            f"  {label:26} {r['human_sessions']:>7,} {r['bot_sessions']:>7,} {r['distinct_users']:>7,} "
            f"{r['pages_per_session']:>6.2f} {fmt_duration(r['active_time_sec']):>7} "
            f"{r['scroll_depth_pct']:>6.1f} {r['dead_click_pct']:>6.1f} "
            f"{r['rage_click_pct']:>6.2f} {r['quickback_pct']:>6.1f} {r['script_error_pct']:>6.2f}"
        )
    if len(rows) > limit:
        print(f"  … 仅展示前 {limit} 行（共 {len(rows)} 行，可调 --limit）")


def main():
    ap = argparse.ArgumentParser(
        description=(
            "Microsoft Clarity Data Export API 只读复查工具。"
            "注意：API 调用限制为每天每个项目 10 次，窗口仅支持 1/2/3 天，每次运行严格只发 1 次请求。"
        )
    )
    ap.add_argument("--key", default=None, help=f"Clarity token 文件路径（默认读 CLARITY_API_TOKEN 或 {DEFAULT_KEY}）")
    ap.add_argument("--days", type=int, choices=[1, 2, 3], default=3, help="统计窗口天数（1/2/3，默认 3）")
    ap.add_argument("--dim", default="Device", help=f"第一维度（默认 Device；可选 {', '.join(VALID_DIMS)} 或 none）")
    ap.add_argument("--dim2", default=None, help="可选第二维度（与 --dim 在同一次请求内交叉）")
    ap.add_argument("--dim3", default=None, help="可选第三维度（与 --dim/--dim2 在同一次请求内交叉）")
    ap.add_argument("--limit", type=int, default=20, help="表格最多打印行数（默认 20）")
    ap.add_argument("--timeout", type=int, default=TIMEOUT, help=f"HTTP 超时秒数（默认 {TIMEOUT}，URL 等高基数维度建议 ≥60）")
    ap.add_argument("--json", action="store_true", dest="as_json", help="输出原始 JSON 到 stdout（便于保存或管道给 jq）")
    ap.add_argument("--save", default=None, help="将原始响应 JSON 保存到指定文件，方便后续 --from-file 零配额复读")
    ap.add_argument("--from-file", default=None, help="从本地 JSON 文件离线解析（不发网络请求，消耗 0 次配额）")
    ap.add_argument("--dry-run", action="store_true", help="仅打印将要请求的 URL 与参数，不实际发起调用（消耗 0 次配额）")
    args = ap.parse_args()

    try:
        dims = normalize_dims(args.dim, args.dim2, args.dim3)
    except ValueError as ex:
        sys.exit(f"参数错误: {ex}")

    if args.from_file:
        path = os.path.expanduser(args.from_file)
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as ex:
            sys.exit(f"无法读取本地 JSON {path}: {ex}")
        if args.as_json:
            print(json.dumps(raw, ensure_ascii=False, indent=2))
            return
        # 若用户未显式覆盖默认 --dim，自动从离线文件推断实际维度
        inferred_dims = None if (args.dim == "Device" and not args.dim2 and not args.dim3) else dims
        summary, rows = parse_insights(raw, dims=inferred_dims)
        print_report(summary, rows, header_note=f"来源: 本地文件 {path}（消耗 0 次配额）", limit=args.limit)
        return

    params = build_params(days=args.days, dims=dims)
    if args.dry_run:
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        print(f"DRY-RUN GET {API_URL}?{qs}")
        print("说明：正式运行将消耗 1 次配额（Clarity API 调用限制为每天每个项目 10 次）。")
        return

    token = load_token(args.key)
    try:
        raw = fetch_insights(token, days=args.days, dims=dims, timeout=args.timeout)
    except Exception as ex:
        sys.exit(str(ex))

    if args.save:
        save_path = os.path.expanduser(args.save)
        parent = os.path.dirname(save_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(save_path, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False, indent=2)

    if args.as_json:
        print(json.dumps(raw, ensure_ascii=False, indent=2))
        return

    summary, rows = parse_insights(raw, dims=dims)
    note = f"窗口: 近 {args.days} 天（本次消耗 1 次配额；API 限制每天每项目 10 次）"
    if args.save:
        note += f" · 已保存至 {args.save}"
    print_report(summary, rows, header_note=note, limit=args.limit)


if __name__ == "__main__":
    main()
