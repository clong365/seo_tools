import datetime as dt
import os
import sqlite3
import tempfile
import unittest

import requests

import snapshot


class TestSchema(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "sub", "snapshots.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_open_db_creates_parent_dir_and_is_idempotent(self):
        conn = snapshot.open_db(self.db)
        conn.close()
        conn = snapshot.open_db(self.db)  # 第二次不应报错
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("ga4_daily", tables)
        self.assertIn("gsc_daily", tables)
        self.assertIn("cf_edge_daily", tables)
        self.assertIn("cf_md429_daily", tables)
        conn.close()


class TestGa4Body(unittest.TestCase):
    def test_tw_uses_pagepath_begins_with_filter(self):
        body = snapshot.build_ga4_body("2026-10-11", "tw")
        self.assertEqual(body["dateRanges"],
                         [{"startDate": "2026-10-11", "endDate": "2026-10-11"}])
        names = [m["name"] for m in body["metrics"]]
        self.assertIn("screenPageViews", names)
        self.assertIn("engagedSessions", names)
        f = body["dimensionFilter"]["filter"]
        self.assertEqual(f["fieldName"], "pagePath")
        self.assertEqual(f["stringFilter"]["matchType"], "BEGINS_WITH")
        self.assertEqual(f["stringFilter"]["value"], "/zh-tw/")

    def test_cn_is_negation_of_tw(self):
        body = snapshot.build_ga4_body("2026-10-11", "cn")
        inner = body["dimensionFilter"]["notExpression"]["filter"]
        self.assertEqual(inner["stringFilter"]["value"], "/zh-tw/")

    def test_unknown_section_rejected(self):
        with self.assertRaises(ValueError):
            snapshot.build_ga4_body("2026-10-11", "hk")


class TestGa4Values(unittest.TestCase):
    def test_extracts_ints_from_report_response(self):
        resp = {
            "dimensionHeaders": [],
            "metricHeaders": [{"name": n} for n in
                              ["screenPageViews", "engagedSessions", "sessions", "activeUsers"]],
            "rows": [{"dimensionValues": [],
                      "metricValues": [{"value": v} for v in ["120", "98", "110", "80"]]}],
        }
        self.assertEqual(snapshot.ga4_section_values(resp),
                         {"screenPageViews": 120, "engagedSessions": 98,
                          "sessions": 110, "activeUsers": 80})

    def test_empty_rows_gives_zeros(self):
        resp = {"dimensionHeaders": [], "metricHeaders": [], "rows": []}
        vals = snapshot.ga4_section_values(resp)
        self.assertEqual(vals["engagedSessions"], 0)


class TestStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = snapshot.open_db(os.path.join(self.tmp.name, "s.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_store_gsc_upsert_overwrites_same_date(self):
        row = {"clicks": 3, "impressions": 100, "ctr": 0.03, "position": 12.5}
        snapshot.store_gsc(self.conn, "2026-10-11", "sc-domain:example.com", row)
        snapshot.store_gsc(self.conn, "2026-10-11", "sc-domain:example.com",
                           {"clicks": 5, "impressions": 120, "ctr": 0.04, "position": 11.0})
        rows = list(self.conn.execute(
            "SELECT clicks, impressions FROM gsc_daily WHERE date='2026-10-11'"))
        self.assertEqual(rows, [(5, 120)])

    def test_fetch_gsc_backfills_lagged_window(self):
        """GSC 数据滞后 2-3 天：fetch 要查 [date-3, date] 窗口并按行自带日期入库。"""
        from unittest import mock
        resp = {"rows": [
            {"keys": ["2026-10-09"], "clicks": 1, "impressions": 10, "ctr": 0.1, "position": 5},
            {"keys": ["2026-10-10"], "clicks": 2, "impressions": 20, "ctr": 0.1, "position": 6},
        ]}
        with mock.patch.object(snapshot.gsc, "query_analytics",
                               return_value=resp) as q:
            snapshot.fetch_gsc(self.conn, "2026-10-11", "tok", "site")
        self.assertEqual(q.call_args.args[2:4], ("2026-10-08", "2026-10-11"))
        dates = [r[0] for r in self.conn.execute(
            "SELECT date FROM gsc_daily ORDER BY date")]
        self.assertEqual(dates, ["2026-10-09", "2026-10-10"])

    def test_store_ga4_upsert_overwrites_same_date_section(self):
        vals = {"screenPageViews": 10, "engagedSessions": 8, "sessions": 9, "activeUsers": 7}
        snapshot.store_ga4(self.conn, "2026-10-11", "cn", vals)
        vals["engagedSessions"] = 9
        snapshot.store_ga4(self.conn, "2026-10-11", "cn", vals)
        rows = list(self.conn.execute(
            "SELECT engaged_sessions FROM ga4_daily WHERE date='2026-10-11' AND section='cn'"))
        self.assertEqual(rows, [(9,)])

    def test_store_cf_edge_upsert_per_status(self):
        snapshot.store_cf_edge(self.conn, "2026-10-11", {200: 1000, 404: 30})
        snapshot.store_cf_edge(self.conn, "2026-10-11", {200: 1200, 301: 50})
        rows = dict(self.conn.execute(
            "SELECT status, count FROM cf_edge_daily WHERE date='2026-10-11'"))
        self.assertEqual(rows, {200: 1200, 301: 50, 404: 30})

    def test_store_cf_md429_upsert_per_host(self):
        snapshot.store_cf_md429(self.conn, "2026-10-11", {"a.example.com": 3})
        snapshot.store_cf_md429(self.conn, "2026-10-11",
                                {"a.example.com": 5, "b.example.com": 2})
        rows = dict(self.conn.execute(
            "SELECT host, count FROM cf_md429_daily WHERE date='2026-10-11'"))
        self.assertEqual(rows, {"a.example.com": 5, "b.example.com": 2})


class TestRunSnapshot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "s.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_partial_failure_returns_failures_and_keeps_successes(self):
        def ok_gsc(conn, date):
            snapshot.store_gsc(conn, date, "example.com",
                               {"clicks": 1, "impressions": 2, "ctr": 0.5, "position": 3})

        def bad_ga4(conn, date):
            raise RuntimeError("boom")

        failures = snapshot.run_snapshot(
            "2026-10-11", self.db, {"gsc": ok_gsc, "ga4": bad_ga4})
        self.assertEqual([name for name, _ in failures], ["ga4"])
        conn = sqlite3.connect(self.db)
        rows = list(conn.execute("SELECT clicks FROM gsc_daily WHERE date='2026-10-11'"))
        conn.close()
        self.assertEqual(rows, [(1,)])

    def test_default_date_is_yesterday(self):
        self.assertEqual(snapshot.resolve_date(None),
                         (dt.date.today() - dt.timedelta(days=1)).isoformat())
        self.assertEqual(snapshot.resolve_date("2026-10-01"), "2026-10-01")
        with self.assertRaises(ValueError):
            snapshot.resolve_date("10/01")


class TestProxyEnvFile(unittest.TestCase):
    """cron 环境没有代理变量：snapshot.py 自己读 env 文件补（setdefault 语义）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, text):
        p = os.path.join(self.tmp.name, "proxy.env")
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_parses_key_value_skips_comments_and_blanks(self):
        p = self._write("# 注释\n\nhttps_proxy=http://127.0.0.1:7897\n"
                        "https_proxy=http://later-wins\nexport FOO=bar\n")
        self.assertEqual(snapshot.load_env_file(p),
                         {"https_proxy": "http://later-wins", "FOO": "bar"})

    def test_strips_optional_quotes(self):
        p = self._write('https_proxy="http://127.0.0.1:7897"\n')
        self.assertEqual(snapshot.load_env_file(p)["https_proxy"],
                         "http://127.0.0.1:7897")

    def test_missing_file_is_empty(self):
        self.assertEqual(snapshot.load_env_file(
            os.path.join(self.tmp.name, "nope.env")), {})

    def test_apply_never_overrides_existing_env(self):
        from unittest import mock
        p = self._write("https_proxy=http://from-file:1\nNEW_KEY=from-file\n")
        with mock.patch.dict(os.environ, {"https_proxy": "http://from-env:2"},
                             clear=False):
            os.environ.pop("NEW_KEY", None)
            snapshot.apply_env_file(p)
            self.assertEqual(os.environ["https_proxy"], "http://from-env:2")
            self.assertEqual(os.environ["NEW_KEY"], "from-file")
            os.environ.pop("NEW_KEY", None)

    def test_direct_cf_session_bypasses_env_proxy(self):
        s = snapshot.direct_cf_session()
        self.assertIsInstance(s, requests.Session)
        self.assertFalse(s.trust_env)  # CF 口径=直连更稳，不吃注入的代理变量


class TestSitemapsSource(unittest.TestCase):
    """第五源：sitemaps.list 的 submitted/indexed 收录计数（近零配额，日级趋势）。"""

    RESP = {"sitemap": [
        {"path": "https://example.com/sitemap.xml", "lastSubmitted": "2026-10-01T00:00:00Z",
         "isPending": False, "isSitemapsIndex": True, "warnings": "0", "errors": "0"},
        {"path": "https://example.com/sitemap-cn.xml", "errors": "0", "warnings": "1",
         "contents": [{"type": "WEB", "submitted": "120740", "indexed": "110000"}]},
        {"path": "https://example.com/sitemap-tw.xml", "errors": "0", "warnings": "0",
         "contents": [{"type": "WEB", "submitted": "124792", "indexed": "99482"}]},
    ]}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = snapshot.open_db(os.path.join(self.tmp.name, "s.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_parse_skips_index_entries_without_contents(self):
        rows = snapshot.parse_sitemap_entries(self.RESP)
        self.assertEqual(rows, [
            ("https://example.com/sitemap-cn.xml", "WEB", 120740, 110000),
            ("https://example.com/sitemap-tw.xml", "WEB", 124792, 99482),
        ])

    def test_store_upsert_overwrites_same_day(self):
        rows = snapshot.parse_sitemap_entries(self.RESP)
        snapshot.store_sitemaps(self.conn, "2026-10-17", "example.com", rows)
        snapshot.store_sitemaps(self.conn, "2026-10-17", "example.com",
                                [("https://example.com/sitemap-cn.xml", "WEB", 120740, 111111)])
        got = list(self.conn.execute(
            "SELECT sitemap, submitted, indexed FROM sitemap_daily"
            " WHERE date='2026-10-17' ORDER BY sitemap"))
        self.assertEqual(got, [("https://example.com/sitemap-cn.xml", 120740, 111111),
                               ("https://example.com/sitemap-tw.xml", 124792, 99482)])

    def test_fetch_sitemaps_end_to_end(self):
        from unittest import mock
        resp = mock.Mock()
        resp.json.return_value = self.RESP
        with mock.patch.object(snapshot.gsc, "api", return_value=resp) as api:
            snapshot.fetch_sitemaps(self.conn, "2026-10-17", "tok", "example.com")
        self.assertEqual(api.call_args.args[1], "GET")
        self.assertIn("sitemaps", api.call_args.args[2])
        n = self.conn.execute(
            "SELECT COUNT(*) FROM sitemap_daily WHERE date='2026-10-17'").fetchone()[0]
        self.assertEqual(n, 2)


class TestDeepSeek(unittest.TestCase):
    """第六源 ds_visibility：DeepSeek Search API 可见性面板（spec 见仓外文档）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = snapshot.open_db(os.path.join(self.tmp.name, "s.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # --- 命中解析 ---

    def test_parse_hit_finds_first_matching_position(self):
        results = [
            {"url": "https://other.com/x", "rerank_score": 2.0, "authority": 3},
            {"url": "https://example.com/a/", "rerank_score": 1.2, "authority": 2,
             "title": "t", "date": "2026-01-01"},
        ]
        hit, pos, best = snapshot.ds_parse_hit(results, "example.com")
        self.assertEqual((hit, pos), (1, 2))
        self.assertEqual(best["url"], "https://example.com/a/")

    def test_parse_hit_matches_www_and_subpath(self):
        results = [{"url": "https://www.example.com/zh-tw/p01/", "rerank_score": 0.5,
                    "authority": 1}]
        hit, pos, _ = snapshot.ds_parse_hit(results, "example.com")
        self.assertEqual((hit, pos), (1, 1))

    def test_parse_hit_miss(self):
        hit, pos, best = snapshot.ds_parse_hit(
            [{"url": "https://other.com/x"}], "example.com")
        self.assertEqual((hit, pos, best), (0, None, None))

    # --- 请求层：计费/重试/停跑 ---

    def _resp(self, status, results=None):
        from unittest import mock
        r = mock.Mock()
        r.status_code = status
        r.json.return_value = {"results": results or []}
        r.text = ""
        return r

    def test_search_429_retries_with_backoff_then_succeeds(self):
        from unittest import mock
        sess = mock.Mock()
        sess.post.side_effect = [self._resp(429), self._resp(200, [{"url": "u"}])]
        sleeps = []
        out = snapshot.ds_search(sess, "KEY", "金刚经", sleep=sleeps.append)
        self.assertEqual(out["billable"], True)  # 200 且非空才算钱
        self.assertEqual(len(out["results"]), 1)
        self.assertTrue(sleeps)  # 确实退避了

    def test_search_empty_results_not_billable(self):
        from unittest import mock
        sess = mock.Mock()
        sess.post.return_value = self._resp(200, [])
        out = snapshot.ds_search(sess, "KEY", "冷门词")
        self.assertEqual(out["billable"], False)  # 空结果免费
        self.assertEqual(out["results"], [])

    def test_search_402_stops_run(self):
        from unittest import mock
        sess = mock.Mock()
        sess.post.return_value = self._resp(402)
        with self.assertRaises(snapshot.DsBillingStop):
            snapshot.ds_search(sess, "KEY", "金刚经", sleep=lambda s: None)

    def test_search_other_4xx_no_retry(self):
        from unittest import mock
        sess = mock.Mock()
        sess.post.return_value = self._resp(400)
        with self.assertRaises(RuntimeError):
            snapshot.ds_search(sess, "KEY", "x", sleep=lambda s: None)
        self.assertEqual(sess.post.call_count, 1)  # 不重试

    # --- 面板执行 ---

    def test_run_panel_stores_rows_and_billing_log(self):
        def fake_search(query):
            if query == "命中词":
                return {"results": [{"url": "https://example.com/a/", "rerank_score": 1.8,
                                     "authority": 3, "title": "t", "date": None}],
                        "billable": True}
            return {"results": [], "billable": False}  # 空结果免费

        stats = snapshot.run_ds_panel(self.conn, "2026-10-19", ["命中词", "未命中词"],
                                      "bare", "example.com", search_fn=fake_search,
                                      tier_map={"命中词": "G", "未命中词": "B"})
        row = self.conn.execute(
            "SELECT hit, position, rerank_score, authority, url, results_total, tier"
            " FROM ds_visibility WHERE keyword='命中词'").fetchone()
        self.assertEqual(row, (1, 1, 1.8, 3, "https://example.com/a/", 1, "G"))
        miss = self.conn.execute(
            "SELECT hit, position, results_total, tier FROM ds_visibility WHERE keyword='未命中词'"
        ).fetchone()
        self.assertEqual(miss, (0, None, 0, "B"))
        log = self.conn.execute(
            "SELECT requested, billable, failed FROM ds_run_log"
            " WHERE run_date='2026-10-19' AND variant='bare'").fetchone()
        self.assertEqual(log, (2, 1, 0))  # 请求 2 次，只对非空那次付账
        self.assertEqual(stats["hits"], 1)

    def test_site_weekly_queries_use_site_prefix_and_carry_tier(self):
        """守卫变体=site: 前缀查询（与 G 锁单基线的索引存在性口径一致），且 tier 落库。"""
        queries = []

        def fake_search(query):
            queries.append(query)
            return {"results": [{"url": "https://example.com/a/", "rerank_score": 1.8,
                                 "authority": 3, "title": "t", "date": None}],
                    "billable": True}

        snapshot.run_ds_panel(self.conn, "2026-10-19", ["G1"], "site_weekly",
                              "example.com", search_fn=fake_search,
                              tier_map={"G1": "G"})
        self.assertEqual(queries, ["site:example.com G1"])
        row = self.conn.execute(
            "SELECT hit, position, tier FROM ds_visibility"
            " WHERE variant='site_weekly'").fetchone()
        self.assertEqual(row, (1, 1, "G"))
        log = self.conn.execute(
            "SELECT requested, billable FROM ds_run_log"
            " WHERE run_date='2026-10-19' AND variant='site_weekly'").fetchone()
        self.assertEqual(log, (1, 1))  # 独立对账行，不覆盖 bare/site

    def test_run_panel_402_aborts_whole_run(self):
        def search_402(query):
            raise snapshot.DsBillingStop("余额不足")

        with self.assertRaises(snapshot.DsBillingStop):
            snapshot.run_ds_panel(self.conn, "2026-10-19", ["a", "b"], "bare",
                                  "example.com", search_fn=search_402)

    def test_run_panel_keyword_error_counted_not_fatal(self):
        def flaky(query):
            if query == "bad":
                raise RuntimeError("HTTP 400")
            return {"results": [], "billable": False}

        stats = snapshot.run_ds_panel(self.conn, "2026-10-19", ["ok", "bad"], "bare",
                                      "example.com", search_fn=flaky)
        self.assertEqual(stats["failed"], 1)
        log = self.conn.execute("SELECT requested, failed FROM ds_run_log").fetchone()
        self.assertEqual(log, (2, 1))

    # --- 门控 ---

    def test_due_bare_on_monday(self):
        self.assertTrue(snapshot.ds_due("2026-10-19", "bare"))   # 周一
        self.assertFalse(snapshot.ds_due("2026-10-20", "bare"))  # 周二

    def test_due_site_on_baseline_aligned_monday(self):
        # 与首发基线（10-18）对齐：每月 18 号起最近的周一
        self.assertTrue(snapshot.ds_due("2026-10-19", "site"))   # 周一，day=19 ∈ 18..24
        self.assertFalse(snapshot.ds_due("2026-10-12", "site"))  # 周一但 day=12
        self.assertFalse(snapshot.ds_due("2026-10-26", "site"))  # 周一但 day=26
        self.assertFalse(snapshot.ds_due("2026-10-21", "site"))  # day=21 但周三

    def test_due_site_weekly_every_monday(self):
        # 守卫变体与 bare 同档：每周一（与 site 月诊的 18 号起最近周一区分开）
        self.assertTrue(snapshot.ds_due("2026-10-19", "site_weekly"))
        self.assertFalse(snapshot.ds_due("2026-10-20", "site_weekly"))
        self.assertTrue(snapshot.ds_due("2026-10-26", "site_weekly"))  # 非月诊周一也跑

    # --- Tier G 清单与轮换 ---

    def _tier_g_file(self, n=60):
        import json
        p = os.path.join(self.tmp.name, "bare_ext.json")
        with open(p, "w") as f:
            json.dump([{"keyword": f"G{i}"} for i in range(n)], f)
        return p

    def test_tier_g_loads_baseline_order(self):
        words = snapshot.load_tier_g(self._tier_g_file())
        self.assertEqual(len(words), 60)
        self.assertEqual(words[:3], ["G0", "G1", "G2"])

    def test_tier_g_missing_file_fails_loudly(self):
        with self.assertRaises(RuntimeError):
            snapshot.load_tier_g(os.path.join(self.tmp.name, "nope.json"))

    def test_weekly_set_rotates_tier_g_batches(self):
        words = [f"G{i}" for i in range(60)]
        w1 = snapshot.ds_weekly_set("2026-10-19", words)  # 首个周一=批 0
        w2 = snapshot.ds_weekly_set("2026-10-26", words)
        w3 = snapshot.ds_weekly_set("2026-11-02", words)
        w4 = snapshot.ds_weekly_set("2026-11-09", words)  # 回到批 0
        self.assertEqual(len(w1), 46)  # 20 G + 15 B + 10 Q + 1 品牌
        g = lambda s: [kw for kw, t in s if t == "G"]
        self.assertEqual(g(w1), words[0:20])
        self.assertEqual(g(w2), words[20:40])
        self.assertEqual(g(w3), words[40:60])
        self.assertEqual(g(w4), words[0:20])
        self.assertIn((snapshot.DS_BRAND_KEYWORD, "brand"), w1)

    # --- 聚合与告警（分层口径） ---

    def _insert(self, rows):
        self.conn.executemany(
            "INSERT INTO ds_visibility (run_date, keyword, variant, hit, position,"
            " rerank_score, authority, url, title, pub_date, results_total, tier)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def test_tier_g_drop_from_top1_is_fail_alert(self):
        # 守卫语义只挂 site: 变体（锁单基线=site: 前缀查询，position 1=索引存在性）
        self._insert([
            ("2026-10-19", "G1", "site_weekly", 1, 1, 1.6, 3, "u", "t", None, 50, "G"),
            ("2026-10-19", "G2", "site_weekly", 0, None, None, None, None, None, None,
             50, "G"),
            ("2026-10-19", "显密文库", "site_weekly", 1, 1, 1.6, 1, "u", "t", None, 50,
             "brand"),
        ])
        rep = snapshot.panel_report(self.conn, "2026-10-19", "site_weekly")
        self.assertEqual(rep["tier_g"]["guarded"], 1)
        self.assertEqual(rep["tier_g"]["total"], 2)
        self.assertEqual([kw for kw, _ in rep["tier_g"]["dropped"]], ["G2"])
        self.assertTrue(any("G2" in a for a in rep["fail_alerts"]))

    def test_brand_out_of_top50_alerts_on_site_weekly(self):
        self._insert([
            ("2026-10-12", "显密文库", "site_weekly", 1, 5, 1.6, 1, "u", "t", None, 50,
             "brand"),
            ("2026-10-19", "显密文库", "site_weekly", 0, None, None, None, None, None,
             None, 50, "brand"),
        ])
        rep = snapshot.panel_report(self.conn, "2026-10-19", "site_weekly")
        self.assertTrue(any("品牌词" in a for a in rep["fail_alerts"]))

    def test_bare_never_fail_alerts_replay_20261019(self):
        """10-19 首跑真实形态回放：bare G 5/20 命中但 0 top1、品牌 bare 未命中
        （裸词天然 0 top1=实态），site: 变体 46/46 全 top1 索引完好。新口径下
        bare 不得产生 FAIL 告警（品牌掉出降级记档），site_weekly 全守住不告警。"""
        rows = []
        for i in range(20):
            if i < 5:  # 5/20 命中但都不在 top1
                rows.append(("2026-10-19", f"G{i}", "bare", 1, 4 + i, 1.0, 1, "u", "t",
                             None, 50, "G"))
            else:
                rows.append(("2026-10-19", f"G{i}", "bare", 0, None, None, None, None,
                             None, None, 50, "G"))
        rows.append(("2026-10-19", "显密文库", "bare", 0, None, None, None, None, None,
                     None, 50, "brand"))
        rows += [("2026-10-19", f"G{i}", "site_weekly", 1, 1, 1.6, 3, "u", "t", None,
                  50, "G") for i in range(20)]
        rows.append(("2026-10-19", "显密文库", "site_weekly", 1, 1, 1.6, 3, "u", "t",
                     None, 50, "brand"))
        self._insert(rows)

        bare = snapshot.panel_report(self.conn, "2026-10-19", "bare")
        self.assertEqual(bare["fail_alerts"], [])  # bare 只作趋势，永不 FAIL
        self.assertTrue(any("品牌词" in n for n in bare["notes"]))  # 品牌掉出只记档

        sw = snapshot.panel_report(self.conn, "2026-10-19", "site_weekly")
        self.assertEqual(sw["fail_alerts"], [])
        self.assertEqual((sw["tier_g"]["guarded"], sw["tier_g"]["total"]), (20, 20))
        self.assertEqual(sw["brand"]["position"], 1)

    def test_brand_position_up_is_note_not_alert(self):
        self._insert([
            ("2026-10-12", "显密文库", "bare", 1, 5, 1.6, 1, "u", "t", None, 50, "brand"),
            ("2026-10-19", "显密文库", "bare", 1, 3, 1.6, 1, "u", "t", None, 50, "brand"),
        ])
        rep = snapshot.panel_report(self.conn, "2026-10-19", "bare")
        self.assertEqual(rep["fail_alerts"], [])
        self.assertTrue(any("品牌词" in n for n in rep["notes"]))

    # --- schema 迁移 ---

    def test_open_db_migrates_old_ds_visibility_without_tier(self):
        old_db = os.path.join(self.tmp.name, "old.db")
        c = sqlite3.connect(old_db)
        c.execute("CREATE TABLE ds_visibility (run_date TEXT, keyword TEXT, variant TEXT,"
                  " hit INTEGER, position INTEGER, rerank_score REAL, authority INTEGER,"
                  " url TEXT, title TEXT, pub_date TEXT, results_total INTEGER,"
                  " PRIMARY KEY (run_date, keyword, variant))")
        c.execute("INSERT INTO ds_visibility VALUES ('2026-10-18','显密文库','bare',1,3,"
                  "1.67,1,'u','t',NULL,50)")
        c.commit()
        c.close()
        conn = snapshot.open_db(old_db)  # 重开应补 tier 列且不丢旧行
        cols = [r[1] for r in conn.execute("PRAGMA table_info(ds_visibility)")]
        self.assertIn("tier", cols)
        row = conn.execute("SELECT keyword, tier FROM ds_visibility").fetchone()
        self.assertEqual(row, ("显密文库", ""))
        conn.close()

    def test_baseline_extra_keywords_use_separate_variant(self):
        """首发基线的 GSC top60 补跑必须用独立 variant（bare_ext）：

        同 variant=bare 同 run_date 会把 ds_run_log 对账行 INSERT OR REPLACE 互相覆盖，
        且把 106 词混进「命中率 x/46」聚合与下周环比 movers。
        """
        import argparse
        from unittest import mock
        csv_path = os.path.join(self.tmp.name, "q.csv")
        with open(csv_path, "w") as f:
            f.write("Top queries,Clicks\n金刚经,9\n新词甲,5\n新词乙,3\n")  # 金刚经在跟踪集，应去重
        args = argparse.Namespace(key="k", cf_key="c", site="example.com", property=None,
                                  zone=None, ds="all", ds_extra_csv=csv_path)
        fetchers = snapshot.build_fetchers(args)
        calls = []
        with mock.patch.object(snapshot, "run_ds_panel",
                               side_effect=lambda c, d, kws, v, dom, raw_dir=None,
                               tier_map=None: calls.append((v, list(kws),
                                                            dict(tier_map or {})))):
            fetchers["ds_visibility"](self.conn, "2026-10-18")
        variants = [c[0] for c in calls]
        self.assertEqual(variants, ["bare", "site_weekly", "site", "bare_ext"])
        self.assertEqual(len(calls[0][1]), 46)       # bare 三层 46 词照旧
        sw_kws, sw_tiers = calls[1][1], calls[1][2]  # site_weekly=G 当周批 20+品牌 1
        self.assertEqual(len(sw_kws), 21)
        self.assertEqual(set(sw_tiers.values()), {"G", "brand"})
        self.assertEqual(sw_tiers[snapshot.DS_BRAND_KEYWORD], "brand")
        self.assertEqual(calls[2][1], snapshot.DS_KEYWORDS)  # site 月诊仍用原 46 词集
        self.assertEqual(calls[3][1], ["新词甲", "新词乙"])

    # --- 聚合与告警（分层口径） ---


if __name__ == "__main__":
    unittest.main()
