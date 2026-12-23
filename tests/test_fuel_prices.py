"""Offline tests: parsing both sources, change detection, the email, and the
generate/send flow with the network and SMTP replaced."""
import csv
import json
import os
import smtplib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fuel_price_emailer as fpe  # noqa: E402

PLX_PAYLOAD = {
    "Objects": [
        {"Title": "Dầu DO 0,05S mức 2", "Zone1Price": 22180, "Zone2Price": 22620,
         "DIsplayOrder": 5, "LastModified": "2026-12-18T08:00:00Z"},
        {"Title": "Xăng E10 RON 95 mức 5", "Zone1Price": 20340, "Zone2Price": 20740,
         "DIsplayOrder": 1, "LastModified": "2026-12-18T08:05:00Z"},
        {"Title": "Xăng E5 RON 92 mức 2", "Zone1Price": "17.340", "Zone2Price": "17.680",
         "DIsplayOrder": 3, "LastModified": "2026-12-18T08:01:00Z"},
        {"Title": "Tin tức", "Zone1Price": None},
        {"Title": "Xăng E10 RON 95 mức 5", "Zone1Price": 1, "Zone2Price": 1},
    ]
}

WEBGIA_HTML = """
<html><body>
<table><tr><th>Ngoại tệ</th><th>Mua</th></tr><tr><td>USD</td><td>25.000</td></tr></table>
<table class="table">
 <thead><tr><th>Sản phẩm</th><th>Vùng 1</th><th>Vùng 2</th></tr></thead>
 <tbody>
  <tr><th>Xăng E10 RON 95 mức 5</th><td>20.340</td><td>20.740</td></tr>
  <tr><td>Xăng E5 RON 92 mức 2</td><td>17.340</td><td>17.680</td></tr>
  <tr><th>Dầu hỏa 2-K</th><td>21.690</td><td>22.120</td></tr>
  <tr><td colspan="3">Đơn vị: đồng / lít</td></tr>
 </tbody>
</table></body></html>
"""

ITEMS = [
    {"name": "Xăng E10 RON 95 mức 5", "zone1": 20340, "zone2": 20740},
    {"name": "Xăng E5 RON 92 mức 2", "zone1": 17340, "zone2": 17680},
    {"name": "Dầu DO 0,05S mức 2", "zone1": 22180, "zone2": 22620},
]


class ParsePriceTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(fpe.parse_price("20.340"), 20340)
        self.assertEqual(fpe.parse_price("20,340"), 20340)
        self.assertEqual(fpe.parse_price(20340), 20340)
        self.assertEqual(fpe.parse_price(20340.0), 20340)
        self.assertEqual(fpe.parse_price("20.340,00"), 20340)
        self.assertEqual(fpe.parse_price("20340 đ"), 20340)

    def test_rejects_non_prices(self):
        for raw in (None, "", "—", 0, 12, "999", True, 1_000_000):
            self.assertIsNone(fpe.parse_price(raw), raw)


class SourceParsingTests(unittest.TestCase):
    def test_petrolimex_feed(self):
        items, as_of = fpe.parse_plx_payload(PLX_PAYLOAD)
        self.assertEqual([i["name"] for i in items],
                         ["Xăng E10 RON 95 mức 5", "Xăng E5 RON 92 mức 2", "Dầu DO 0,05S mức 2"])
        self.assertEqual(items[1], {"name": "Xăng E5 RON 92 mức 2", "zone1": 17340, "zone2": 17680})
        self.assertEqual(as_of, "2026-12-18T08:05:00Z")

    def test_petrolimex_feed_empty(self):
        self.assertEqual(fpe.parse_plx_payload({}), ([], None))
        self.assertEqual(fpe.parse_plx_payload(None), ([], None))

    def test_webgia_table(self):
        items = fpe.parse_webgia_html(WEBGIA_HTML)
        self.assertEqual(items, [
            {"name": "Xăng E10 RON 95 mức 5", "zone1": 20340, "zone2": 20740},
            {"name": "Xăng E5 RON 92 mức 2", "zone1": 17340, "zone2": 17680},
            {"name": "Dầu hỏa 2-K", "zone1": 21690, "zone2": 22120},
        ])

    def test_webgia_without_table(self):
        self.assertEqual(fpe.parse_webgia_html("<html><p>Bảo trì</p></html>"), [])

    def test_falls_back_to_webgia(self):
        with mock.patch.object(fpe, "fetch_from_petrolimex", side_effect=RuntimeError("down")), \
             mock.patch.object(fpe, "fetch_from_webgia", return_value=(ITEMS, None, "webgia")):
            items, as_of, label = fpe.fetch_prices()
        self.assertEqual((items, label), (ITEMS, "webgia"))

    def test_all_sources_failing_raises(self):
        with mock.patch.object(fpe, "fetch_from_petrolimex", side_effect=RuntimeError("a")), \
             mock.patch.object(fpe, "fetch_from_webgia", side_effect=RuntimeError("b")):
            with self.assertRaises(RuntimeError):
                fpe.fetch_prices()


class ChangeTests(unittest.TestCase):
    def test_compare(self):
        previous = {"Xăng E10 RON 95 mức 5": {"zone1": 20020, "zone2": 20420},
                    "Xăng E5 RON 92 mức 2": {"zone1": 17340, "zone2": 17680},
                    "Dầu hỏa 2-K": {"zone1": 21690, "zone2": 22120}}
        rows, removed = fpe.compare(previous, ITEMS)
        self.assertEqual((rows[0]["d1"], rows[0]["d2"]), (320, 320))
        self.assertEqual((rows[1]["d1"], rows[1]["d2"]), (0, 0))
        self.assertTrue(rows[2]["new"])
        self.assertIsNone(rows[2]["d1"])
        self.assertEqual(removed, ["Dầu hỏa 2-K"])

    def test_compare_first_run_marks_nothing_new(self):
        rows, removed = fpe.compare(None, ITEMS)
        self.assertFalse(any(r["new"] for r in rows))
        self.assertEqual(removed, [])

    def test_has_changed(self):
        same = fpe.as_price_map(ITEMS)
        self.assertFalse(fpe.has_changed(same, ITEMS))
        self.assertTrue(fpe.has_changed(None, ITEMS))
        changed = dict(same, **{"Xăng E5 RON 92 mức 2": {"zone1": 17000, "zone2": 17680}})
        self.assertTrue(fpe.has_changed(changed, ITEMS))


class EmailTests(unittest.TestCase):
    def test_subject_for_a_rise(self):
        rows, _ = fpe.compare({"Xăng E10 RON 95 mức 5": {"zone1": 20020, "zone2": 20420}}, ITEMS[:1])
        subject = fpe.build_subject(rows, False, "18/12/2026")
        self.assertEqual(subject, "Giá xăng dầu tăng: E10 RON 95-5 +320 (18/12/2026)")

    def test_subject_mixed_and_many(self):
        prev = {"Xăng E10 RON 95 mức 5": {"zone1": 20020, "zone2": 20420},
                "Xăng E5 RON 92 mức 2": {"zone1": 17500, "zone2": 17800},
                "Dầu DO 0,05S mức 2": {"zone1": 22000, "zone2": 22400}}
        rows, _ = fpe.compare(prev, ITEMS)
        subject = fpe.build_subject(rows, False, "18/12/2026")
        self.assertTrue(subject.startswith("Giá xăng dầu điều chỉnh: E10 RON 95-5 +320, E5 RON 92-2 −160"))
        self.assertIn("(+1 loại khác)", subject)

    def test_first_email(self):
        rows, removed = fpe.compare(None, ITEMS)
        subject, html, text = fpe.build_email(rows, removed, True, "21/12/2026", "15:05 18/12/2026", "Petrolimex")
        self.assertEqual(subject, "Giá xăng dầu Petrolimex hiện tại (21/12/2026)")
        self.assertIn("20.340", html)
        self.assertIn("Vùng 2 17.680", text)
        self.assertIn("làm mốc", text)

    def test_change_email_escapes_and_lists_removed(self):
        prev = {"Xăng E10 RON 95 mức 5": {"zone1": 20020, "zone2": 20420}, "<Cũ>": {"zone1": 9000, "zone2": None}}
        rows, removed = fpe.compare(prev, ITEMS[:1])
        _, html, text = fpe.build_email(rows, removed, False, "18/12/2026", "15:05 18/12/2026", "Petrolimex")
        self.assertIn("▲ +320", html)
        self.assertIn("&lt;Cũ&gt;", html)
        self.assertNotIn("<Cũ>", html)
        self.assertIn("Vùng 1 20.340 (+320)", text)

    def test_as_of_in_local_time(self):
        tz = fpe.ZoneInfo("Asia/Ho_Chi_Minh")
        self.assertEqual(fpe.format_as_of("2026-12-18T08:05:00Z", tz), "15:05 18/12/2026")
        self.assertEqual(fpe.format_as_of(None, tz), "không rõ")


class FlowTests(unittest.TestCase):
    """generate/send in a temporary folder, with no network or SMTP."""

    def setUp(self):
        self.old_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"GMAIL_ADDRESS": "bot@example.com",
                                                "GMAIL_APP_PASSWORD": "x",
                                                "FUEL_RECIPIENT": "a@example.com, b@example.com"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def generate(self, items):
        with mock.patch.object(fpe, "fetch_prices", return_value=(items, "2026-12-18T08:05:00Z", "Petrolimex")):
            fpe.cmd_generate()

    def send(self):
        smtp = mock.MagicMock()
        with mock.patch.object(smtplib, "SMTP_SSL", return_value=smtp):
            fpe.cmd_send()
        return smtp.__enter__.return_value

    def test_first_run_then_unchanged_then_changed(self):
        self.generate(ITEMS)
        self.assertTrue(os.path.exists("email/meta.json"))
        server = self.send()
        server.send_message.assert_called_once()
        self.assertEqual(server.send_message.call_args.kwargs["to_addrs"], ["a@example.com", "b@example.com"])
        self.assertEqual(fpe.load_json("state/last_sent.json"), fpe.as_price_map(ITEMS))
        self.assertIn("sent_at", fpe.load_json("latest.json"))

        # Same prices: no email, no new history rows.
        self.generate(ITEMS)
        self.assertFalse(os.path.exists("email/meta.json"))
        server = self.send()
        server.send_message.assert_not_called()

        # A price change: an email and new history rows.
        changed = [dict(ITEMS[0], zone1=20660, zone2=21070)] + ITEMS[1:]
        self.generate(changed)
        with open("email/subject.txt", encoding="utf-8") as f:
            self.assertIn("tăng", f.read())
        with open("history.csv", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[-3]["price"], "20660")
        status = fpe.load_json("docs/latest.json")
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["prices"][0]["zone1"], 20660)

    def test_history_chart_in_the_email(self):
        self.generate(ITEMS)
        with open("email/body.html", encoding="utf-8") as f:
            self.assertIn("Chưa đủ lịch sử", f.read())  # first day: words only
        self.send()
        with open("history.csv", "w", encoding="utf-8") as f:
            f.write("timestamp,product,price,price_zone2\n"
                    f"2026-12-01 15:00,{ITEMS[0]['name']},{ITEMS[0]['zone1'] - 500},\n")
        with mock.patch.object(fpe, "CHART_DAYS", 36500):
            self.generate([dict(ITEMS[0], zone1=ITEMS[0]["zone1"] + 100)] + ITEMS[1:])
        with open("email/body.txt", encoding="utf-8") as f:
            self.assertIn("Biểu đồ giá Vùng 1:\n- " + ITEMS[0]["name"], f.read())
        msg = self.send().send_message.call_args.args[0]
        self.assertEqual(msg.get_content_type(), "multipart/related")
        self.assertTrue(msg["Subject"] and msg["To"])
        self.assertEqual([p["Content-ID"] for p in msg.walk() if p.get_content_type() == "image/png"], ["<fuelchart>"])

    def test_status_page_chart_on_every_run(self):
        with open("history.csv", "w", encoding="utf-8") as f:
            f.write("timestamp,product,price,price_zone2\n"
                    f"2026-12-01 15:00,{ITEMS[0]['name']},{ITEMS[0]['zone1'] - 500},\n")
        with mock.patch.object(fpe, "CHART_DAYS", 36500):
            self.generate(ITEMS)
            data = fpe.load_json("docs/chart.json")
            self.assertEqual(data["panels"][0]["title"], ITEMS[0]["name"])
            self.assertTrue(data["panels"][0]["step"])
            self.assertIn("Giá vùng 1", data["caption"])
            self.send()
            # No change, no email: the page chart is still kept up to date.
            os.remove("docs/chart.json")
            self.generate(ITEMS)
            self.assertFalse(os.path.exists("email/meta.json"))
            self.assertTrue(os.path.exists("docs/chart.json"))

    def test_unsent_change_is_kept_until_it_goes_out(self):
        # Without the Gmail secrets nothing is sent, so every run keeps the email ready.
        self.generate(ITEMS)
        self.generate(ITEMS)
        self.assertTrue(os.path.exists("email/meta.json"))
        self.assertIsNone(fpe.load_json("state/last_sent.json"))

    def test_first_run_can_be_silent(self):
        with mock.patch.dict(os.environ, {"SEND_ON_FIRST_RUN": "false"}):
            self.generate(ITEMS)
        self.assertFalse(os.path.exists("email/meta.json"))
        self.assertEqual(fpe.load_json("state/last_sent.json"), fpe.as_price_map(ITEMS))

    def test_source_outage_records_status_and_keeps_prices(self):
        self.generate(ITEMS)
        with mock.patch.object(fpe, "fetch_prices", side_effect=RuntimeError("All fuel price sources failed")):
            fpe.cmd_generate()
        status = fpe.load_json("docs/latest.json")
        self.assertEqual(status["status"], "fuel price source unavailable")
        self.assertEqual(len(status["prices"]), 3)
        self.assertFalse(os.path.exists("email/meta.json"))

    def test_send_needs_secrets_when_there_is_an_email(self):
        self.generate(ITEMS)
        with mock.patch.dict(os.environ, {"FUEL_RECIPIENT": ""}):
            with self.assertRaises(SystemExit):
                fpe.cmd_send()

    def test_status_file_has_no_per_run_timestamp(self):
        self.generate(ITEMS)
        with open("docs/latest.json", encoding="utf-8") as f:
            first = f.read()
        self.generate(ITEMS)
        with open("docs/latest.json", encoding="utf-8") as f:
            self.assertEqual(f.read(), first)
        self.assertTrue(json.loads(first)["last_change_at"])


if __name__ == "__main__":
    unittest.main()
