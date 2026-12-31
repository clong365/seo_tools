import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import clarity


SAMPLE_DEVICE_PAYLOAD = [
    {
        "metricName": "Traffic",
        "information": [
            {
                "Device": "Mobile",
                "totalSessionCount": 226,
                "totalBotSessionCount": 778,
                "distinctUserCount": 145,
                "pagesPerSessionPercentage": 4.106,
            },
            {
                "Device": "PC",
                "totalSessionCount": 100,
                "totalBotSessionCount": 200,
                "distinctUserCount": 90,
                "pagesPerSessionPercentage": 1.5,
            },
        ],
    },
    {
        "metricName": "EngagementTime",
        "information": [
            {"Device": "Mobile", "totalTime": 497, "activeTime": 337},
            {"Device": "PC", "totalTime": 85, "activeTime": 50},
        ],
    },
    {
        "metricName": "ScrollDepth",
        "information": [
            {"Device": "Mobile", "averageScrollDepth": 50.77},
            {"Device": "PC", "averageScrollDepth": 40.0},
        ],
    },
    {
        "metricName": "DeadClickCount",
        "information": [
            {"Device": "Mobile", "sessionsCount": 226, "sessionsWithMetricPercentage": 22.57, "subTotal": 225},
            {"Device": "PC", "sessionsCount": 100, "sessionsWithMetricPercentage": 3.0, "subTotal": 5},
        ],
    },
    {
        "metricName": "RageClickCount",
        "information": [
            {"Device": "Mobile", "sessionsCount": 226, "sessionsWithMetricPercentage": 0.0, "subTotal": 0},
        ],
    },
    {
        "metricName": "QuickbackClick",
        "information": [
            {"Device": "Mobile", "sessionsCount": 226, "sessionsWithMetricPercentage": 23.01, "subTotal": 147},
        ],
    },
    {
        "metricName": "ScriptErrorCount",
        "information": [
            {"Device": "Mobile", "sessionsCount": 226, "sessionsWithMetricPercentage": 0.0, "subTotal": 0},
        ],
    },
]


class TestParamsAndDims(unittest.TestCase):
    def test_normalize_dims_case_insensitive_and_multi(self):
        self.assertEqual(clarity.normalize_dims("device", "os"), ["Device", "OS"])
        self.assertEqual(clarity.normalize_dims("url"), ["URL"])
        self.assertEqual(clarity.normalize_dims("none"), [])

    def test_normalize_dims_rejects_invalid_and_duplicate(self):
        with self.assertRaises(ValueError):
            clarity.normalize_dims("UnknownDim")
        with self.assertRaises(ValueError):
            clarity.normalize_dims("Device", "device")
        with self.assertRaises(ValueError):
            clarity.normalize_dims("none", "Device")

    def test_build_params(self):
        self.assertEqual(
            clarity.build_params(days=1, dims=["Device", "Browser"]),
            {"numOfDays": "1", "dimension1": "Device", "dimension2": "Browser"},
        )
        self.assertEqual(clarity.build_params(days=3, dims=[]), {"numOfDays": "3"})
        with self.assertRaises(ValueError):
            clarity.build_params(days=7, dims=["Device"])


class TestParseInsights(unittest.TestCase):
    def test_device_parsing_separates_human_and_bot_sessions(self):
        summary, rows = clarity.parse_insights(SAMPLE_DEVICE_PAYLOAD, dims=["Device"])
        self.assertEqual(summary["human_sessions"], 326)
        self.assertEqual(summary["bot_sessions"], 978)
        self.assertEqual(summary["bot_share_pct"], 75.0)
        self.assertEqual(summary["distinct_users"], 235)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["label"], "Mobile")
        self.assertEqual(rows[0]["pages_per_session"], 4.11)
        self.assertEqual(rows[0]["active_time_sec"], 337)
        self.assertEqual(rows[0]["scroll_depth_pct"], 50.8)
        self.assertEqual(rows[0]["dead_click_pct"], 22.57)
        self.assertFalse(summary["truncated_warning"])

    def test_url_dimension_maps_capitalized_url_key_and_flags_truncation(self):
        url_rows = [
            {"Url": f"https://www.example.com/p/{i}", "totalSessionCount": 1, "totalBotSessionCount": 0,
             "distinctUserCount": 1, "pagesPerSessionPercentage": 1.0}
            for i in range(1000)
        ]
        payload = [{"metricName": "Traffic", "information": url_rows}]
        summary, rows = clarity.parse_insights(payload, dims=["URL"])
        self.assertTrue(summary["truncated_warning"])
        self.assertEqual(len(rows), 1000)
        self.assertTrue(rows[0]["label"].startswith("https://www.example.com/p/"))

    def test_unsegmented_none_dimension(self):
        payload = [
            {"metricName": "Traffic", "information": [
                {"totalSessionCount": 50, "totalBotSessionCount": 10, "distinctUserCount": 40, "pagesPerSessionPercentage": 2.5}
            ]},
            {"metricName": "ScrollDepth", "information": [{"averageScrollDepth": 62.3}]},
        ]
        summary, rows = clarity.parse_insights(payload, dims=[])
        self.assertEqual(summary["human_sessions"], 50)
        self.assertEqual(summary["scroll_depth_pct"], 62.3)
        self.assertEqual(rows[0]["label"], "total")

    def test_infer_dims_for_offline_file(self):
        summary, rows = clarity.parse_insights(SAMPLE_DEVICE_PAYLOAD, dims=None)
        self.assertEqual(summary["dims"], ["Device"])
        self.assertEqual(rows[0]["label"], "Mobile")


class TestFetchAndErrors(unittest.TestCase):
    def test_single_request_and_bearer_header(self):
        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = SAMPLE_DEVICE_PAYLOAD
        fake_sess = mock.Mock()
        fake_sess.get.return_value = fake_resp

        data = clarity.fetch_insights("secret-tok", days=2, dims=["Device"], session=fake_sess)
        self.assertEqual(len(data), len(SAMPLE_DEVICE_PAYLOAD))
        fake_sess.get.assert_called_once()
        _, kwargs = fake_sess.get.call_args
        self.assertEqual(kwargs["params"], {"numOfDays": "2", "dimension1": "Device"})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret-tok")

    def test_429_quota_error_message_mentions_10_per_day(self):
        fake_resp = mock.Mock(status_code=429, text="Too Many Requests")
        fake_sess = mock.Mock()
        fake_sess.get.return_value = fake_resp
        with self.assertRaises(RuntimeError) as ctx:
            clarity.fetch_insights("tok", days=1, dims=["Device"], session=fake_sess)
        self.assertIn("10 次", str(ctx.exception))

    def test_401_error_does_not_leak_token(self):
        fake_resp = mock.Mock(status_code=401, text="Unauthorized")
        fake_sess = mock.Mock()
        fake_sess.get.return_value = fake_resp
        with self.assertRaises(RuntimeError) as ctx:
            clarity.fetch_insights("super-secret-jwt-value", days=1, dims=["Device"], session=fake_sess)
        self.assertNotIn("super-secret-jwt-value", str(ctx.exception))


class TestOfflineCliAndTokenLoading(unittest.TestCase):
    def test_load_token_from_file_and_env(self):
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as tf:
            tf.write("  file-token-123 \n")
            path = tf.name
        try:
            self.assertEqual(clarity.load_token(key_arg=path), "file-token-123")
            with mock.patch.dict(os.environ, {"CLARITY_API_TOKEN": "env-token-456"}, clear=False):
                self.assertEqual(clarity.load_token(key_arg=None), "env-token-456")
        finally:
            os.unlink(path)

    def test_from_file_and_dry_run_make_zero_network_calls(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(SAMPLE_DEVICE_PAYLOAD, tf)
            path = tf.name
        try:
            buf = io.StringIO()
            with mock.patch.object(clarity.requests, "get", side_effect=AssertionError("must not call network")):
                with mock.patch("sys.argv", ["clarity.py", "--from-file", path]):
                    with redirect_stdout(buf):
                        clarity.main()
            out = buf.getvalue()
            self.assertIn("消耗 0 次配额", out)
            self.assertIn("Mobile", out)
            self.assertIn("50.8", out)

            buf2 = io.StringIO()
            with mock.patch.object(clarity.requests, "get", side_effect=AssertionError("must not call network")):
                with mock.patch("sys.argv", ["clarity.py", "--days", "1", "--dim", "Browser", "--dry-run"]):
                    with redirect_stdout(buf2):
                        clarity.main()
            out2 = buf2.getvalue()
            self.assertIn("DRY-RUN", out2)
            self.assertIn("dimension1=Browser", out2)
            self.assertIn("10 次", out2)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
