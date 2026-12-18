"""通信先は手元の偽物。本物の L Harness での確認は別に必要。"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import harness  # noqa: E402


def sample():
    return json.loads((ROOT / "campaign.example.json").read_text(encoding="utf-8"))


class Fake(BaseHTTPRequestHandler):
    calls = []
    store = {}
    uploads = []

    def log_message(self, *args):
        pass

    def _reply(self, status, data):
        body = json.dumps({"success": status < 400, "data": data}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # (方法, 受付口) を入れると、権限不足(403)を返す
    forbidden = set()

    queries = []

    def _path(self):
        """受付口の名前と、その後ろの指定(?...)を分ける。"""
        path, _, query = self.path.partition("?")
        if query:
            Fake.queries.append((self.command, path, query))
        return path

    def do_GET(self):
        path = self._path()
        Fake.calls.append(("GET", path, None))
        if ("GET", path) in Fake.forbidden:
            return self._reply(403, None)
        self._reply(200, Fake.store.get(path, []))

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.loads(raw) if self.headers.get("Content-Type") == "application/json" else None
        path = self._path()
        Fake.calls.append(("POST", path, body))
        if ("POST", path) in Fake.forbidden:
            return self._reply(403, None)
        if path == "/api/images":
            Fake.uploads.append(self.headers.get("Content-Type"))
            return self._reply(201, {"url": "https://example.com/images/abc.png"})
        if body is not None:
            Fake.store.setdefault(path, []).append(body)
        if path == "/api/scenarios":
            Fake.store["/api/scenarios/sc1"] = {"isActive": body.get("isActive"), "steps": []}
        self._reply(201, {"richMenuId": "richmenu-abc123", "id": "sc1", "status": "draft", "scheduledAt": None})


class PlanTest(unittest.TestCase):
    def test_schedule_dates_and_weekdays(self):
        m = {x["key"]: x for x in harness.build_messages(sample())}
        self.assertEqual(harness.jp_date(m["open"]["when"]), "1月12日(火)")
        self.assertEqual(harness.jp_date(m["d3"]["when"]), "1月9日(土)")
        self.assertEqual(harness.jp_time(m["soon"]["when"]), "11時45分")
        self.assertEqual(list(m), ["day0", "day1", "day2", "day3", "day4", "day7", "day10", "day14",
                                   "d7", "d3", "d1", "soon", "open", "manual"])
        self.assertEqual([x["day"] for x in m.values() if x["day"] is not None], [0, 1, 2, 3, 4, 7, 10, 14])
        self.assertTrue(m["manual"]["manual"] and m["manual"]["when"] is None)

    def test_targets(self):
        self.assertEqual(harness.calc_targets(sample()),
                         {"self_amount": 1200000, "supporters": 80, "friends": 1600, "ad_cost": 480000})

    def test_no_limit_means_no_scarcity_claim(self):
        c = sample()
        c["limit_count"] = ""
        text = "\n".join(x["text"] for x in harness.build_messages(c))
        self.assertNotIn("限りがあります", text)
        self.assertNotIn("までです", text)

    def test_missing_fields_are_reported(self):
        c = sample()
        del c["signup_url"]
        self.assertTrue(any(x.startswith("signup_url") for x in harness.missing_fields(c)))

    def test_menu_areas_fill_the_image_without_overlap(self):
        for stage, count in (("before", 3), ("after", 2)):
            areas = [a["bounds"] for a in harness.menu_payload(sample(), stage)["areas"]]
            self.assertEqual(len(areas), count)
            self.assertEqual(sum(a["width"] * a["height"] for a in areas), harness.MENU_W * harness.MENU_H)
            self.assertEqual((areas[0]["width"], areas[0]["height"]), (harness.MENU_SPLIT, harness.MENU_H))

    def test_menu_links_follow_the_stage(self):
        uris = lambda stage: [a["action"]["uri"] for a in harness.menu_payload(sample(), stage)["areas"]]
        c = sample()
        self.assertEqual(uris("before"), [c["signup_url"], c["teaser_url"], c["sns_url"]])
        self.assertEqual(uris("after"), [c["project_url"], c["sns_url"]])

    def test_long_names_break_into_two_lines(self):
        measure = len  # 1文字を幅1として数える
        self.assertEqual(harness.split_two_lines("公式ホームページを見る", measure, 8), ["公式ホームページ", "を見る"])
        for first, second in (harness.split_two_lines("チタン製のたためるキャンプ用焚き火台プロ", measure, 12),
                              harness.split_two_lines("GREEN FUNDING OFFICIAL PAGE", measure, 16)):
            self.assertNotIn(second[0], harness.NOT_AT_LINE_START)
            self.assertLessEqual(max(len(first), len(second)), 16)
        self.assertEqual(harness.split_two_lines("チタン製ソロキャンプ用", measure, 9), ["チタン製", "ソロキャンプ用"])
        long = harness.split_two_lines("あ" * 60, measure, 10)
        self.assertEqual(len(long), 2)
        self.assertTrue(long[1].endswith("…"))
        self.assertLessEqual(len(long[1]), 10)

    def test_menu_with_photo_stays_under_size_limit(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            # 色が細かく変わる写真は PNG が大きくなる
            Image.effect_noise((1600, 900), 90).convert("RGB").save(Path(d) / "photo.jpg")
            c = sample()
            c["menu_photo"] = "photo.jpg"
            (Path(d) / "c.json").write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(harness.main(["plan", str(Path(d) / "c.json"), "--out", d]), 0)
            self.assertLess((Path(d) / "richmenu-before.png").stat().st_size, harness.MAX_IMAGE_BYTES)

    def test_plan_writes_files(self):
        with tempfile.TemporaryDirectory() as d:
            code = harness.main(["plan", str(ROOT / "campaign.example.json"), "--out", d])
            self.assertEqual(code, 0)
            for name in ("plan.md", "richmenu-before.png", "richmenu-after.png"):
                self.assertTrue((Path(d) / name).is_file(), name)
            self.assertLess((Path(d) / "richmenu-before.png").stat().st_size, harness.MAX_IMAGE_BYTES)


class InputTest(unittest.TestCase):
    def test_blank_values_stay_visible(self):
        c = sample()
        c["signup_url"], c["project_url"] = "", ""
        text = "\n".join(x["text"] for x in harness.build_messages(c))
        self.assertIn("{会員登録の案内}", text)
        self.assertIn("{ページのURL}", text)

    def test_every_dated_message_names_the_product(self):
        for m in harness.build_messages(sample()):
            if m["when"] is not None:
                self.assertIn(sample()["product_name"], m["text"], m["title"])

    def test_wrong_values_are_explained(self):
        for key, value, word in (("launch_at", "2027-01-12", "launch_at"), ("limit_count", "50", "単位"),
                                 ("product_name", ["a"], "product_name"), ("sns_name", "a\nb", "改行")):
            c = dict(sample(), **{key: value})
            with self.assertRaisesRegex(harness.HarnessError, word):
                harness.build_messages(c)

    def test_targets_with_blank_options(self):
        c = sample()
        c["targets"] = {"goal_amount": 1000000, "avg_amount": 10000, "cost_per_friend": "", "support_rate": ""}
        self.assertEqual(harness.calc_targets(c)["friends"], 800)
        self.assertIsNone(harness.calc_targets(c)["ad_cost"])
        c["targets"]["goal_amount"] = "100万"
        with self.assertRaisesRegex(harness.HarnessError, "数字だけ"):
            harness.calc_targets(c)
        c["targets"] = {}
        self.assertIn("未定なので", harness.render_plan(c, harness.build_messages(c), None))

    def test_blank_rows_and_other_encodings(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text(json.dumps({"features": [""], "faq": [{"q": "", "a": ""}]}), encoding="utf-8")
            loaded = harness.load_campaign(path)
            self.assertEqual((loaded["features"], loaded["faq"]), ([], []))
            path.write_bytes('{"product_name": "焚き火台"}'.encode("cp932"))
            with self.assertRaisesRegex(harness.HarnessError, "UTF-8"):
                harness.load_campaign(path)

    def test_line_message_count_and_link_notes(self):
        c = sample()
        messages = harness.build_messages(c)
        base = len([m for m in messages if not m["manual"]])
        self.assertEqual(harness.messages_per_friend(messages, {}), base)
        # 画像を付ける通は、別の1通として数える。「待ち」は数えない
        images = {messages[0]["title"]: {"status": "付ける"}, messages[1]["title"]: {"status": "待ち"}}
        self.assertEqual(harness.messages_per_friend(messages, images), base + 1)
        plan = harness.render_plan(c, messages, None)
        self.assertIn("## LINE公式アカウントの通数(月の上限)", plan)
        self.assertIn(f"最大{base}通", plan)
        self.assertIn(f"約{200 // base}人分", plan)
        self.assertIn("500人を超える", plan)

    def test_sns_schedule(self):
        c = sample()
        c["launch_at"] = "2027-01-12T12:00"   # 火曜
        messages = harness.build_messages(c)
        rows = harness.sns_schedule(c, messages)
        by_day = {d.isoformat(): (name, line) for d, name, line in rows}
        # 告知の4日は、曜日に関係なく告知だけ
        self.assertEqual(by_day["2027-01-05"][0], "公開まであと1週間の告知")
        self.assertEqual(by_day["2027-01-09"][0], "公開日時の告知")
        self.assertEqual(by_day["2027-01-11"][0], "明日公開の告知")
        self.assertEqual(by_day["2027-01-12"][0], "公開の告知")
        # 公開2週間前の最初の投稿日(火・金・日)から、話題を順に使う
        self.assertEqual(rows[0][0].isoformat(), "2026-12-29")
        self.assertEqual(rows[0][1], "使っている場面の写真")
        self.assertEqual(by_day["2027-01-01"][0], "困る場面と悩み")
        self.assertTrue(by_day["2027-01-01"][1])   # 同じ材料の LINE の通の名前が入る
        # 公開後は使い方と質問
        self.assertEqual(by_day["2027-01-15"][0], "使い方の紹介")
        self.assertTrue(all(d.isoformat() <= "2027-01-19" for d, _, _ in rows))
        self.assertIn("## SNS の投稿予定", harness.render_plan(c, messages, None))
        # 曜日を変えられる
        c["sns_days"] = "月、木"
        days = {d.weekday() for d, name, _ in harness.sns_schedule(c, messages) if "告知" not in name}
        self.assertEqual(days, {0, 3})
        c["sns_days"] = "　 "   # 空白だけは空欄と同じ
        self.assertEqual(harness.sns_days(c), {1, 4, 6})
        c["sns_days"] = "火曜"
        with self.assertRaisesRegex(harness.HarnessError, "sns_days"):
            harness.build_messages(c)

    def test_sns_schedule_skips_topics_without_material(self):
        c = sample()
        c["behind_story"] = ""
        c["sns_days"] = "月,火,水,木,金,土,日"
        names = [name for _, name, _ in harness.sns_schedule(c, harness.build_messages(c))]
        self.assertNotIn("開発の裏側", names)
        self.assertIn("制作の様子", names)

    def test_plan_shows_links_and_warnings(self):
        c = sample()
        messages = harness.build_messages(c)
        plan = harness.render_plan(c, messages, None)
        self.assertIn(c["teaser_url"], plan)
        self.assertIn(c["sns_url"], plan)
        later = harness.datetime(2027, 2, 1)
        self.assertTrue(any("過ぎています" in w for w in harness.warnings_for(c, messages, later)))
        self.assertTrue(any("仮の URL" in w for w in harness.warnings_for(c, messages, later)))

    def test_photo_outside_the_folder_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("../x.png", str(ROOT / "LICENSE")):
                with self.assertRaisesRegex(harness.HarnessError, "同じフォルダ"):
                    harness.photo_path({"menu_photo": name}, Path(d) / "c.json")

    def test_old_menu_images_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            names = ("plan.md", "richmenu-before.png", "richmenu-after.png")
            run = lambda: harness.main(["register", str(ROOT / "campaign.example.json"), "--out", d])
            for name in names:
                (Path(d) / name).write_bytes(b"png")
            self.assertEqual(run(), 0)
            for name in names:  # 日程表や画像のどれかが古ければ止める
                os.utime(Path(d) / name, (1, 1))
                self.assertEqual(run(), 1, name)
                os.utime(Path(d) / name)


class TemplateTest(unittest.TestCase):
    """利用者が templates/ を直した場合。"""

    def setUp(self):
        self.original = harness.TEMPLATE_DIR
        self.temp = tempfile.TemporaryDirectory()
        shutil.copytree(self.original, Path(self.temp.name) / "templates")
        harness.TEMPLATE_DIR = Path(self.temp.name) / "templates"

    def tearDown(self):
        harness.TEMPLATE_DIR = self.original
        self.temp.cleanup()

    def change(self, name, old, new):
        path = harness.TEMPLATE_DIR / name
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new, 1), encoding="utf-8")

    def add(self, title, timing, body):
        path = harness.TEMPLATE_DIR / "messages.md"
        path.write_text(path.read_text(encoding="utf-8") + f"\n## {title}\n送る: {timing}\n\n{body}\n",
                        encoding="utf-8")

    def test_edited_and_added_messages_are_registered(self):
        self.change("messages.md", "気になることは、このトークに送ってください。", "なんでも聞いてください。")
        self.add("登録6日後 使い方", "登録の６日後", "{商品名}の使い方です。\n\n写真もご覧ください。")
        self.add("公開7日前 予告", "公開の7日前", "あと1週間です。")
        items = harness.registration_items(sample())
        steps = [i for i in items if i["kind"] == "scenario"][0]["steps"]
        self.assertIn("なんでも聞いてください。", steps[0]["text"])
        self.assertEqual([s["day"] for s in steps], [0, 1, 2, 3, 4, 6, 7, 10, 14])
        self.assertIn("\n\n写真もご覧ください。", [x for x in steps if x["day"] == 6][0]["text"])
        drafts = [i["name"] for i in items if i["kind"] == "broadcast"]
        self.assertTrue(any(x.endswith("公開7日前 予告") for x in drafts))

    def test_mistakes_are_explained(self):
        for old, new, word in (("昨日の続きで、{商品名}の工夫をお伝えします。", "昨日の続きで、{商品}の工夫です。", "使えない置き換え"),
                               ("送る: 登録の1日後", "送る: 明日", "送る"),
                               ("## 登録2日後 商品の特徴", "## 登録1日後 悩みへの共感", "重なって"),
                               ("[限定数あり]{割引}", "[限定あり]{割引}", "限定数あり")):
            original = (harness.TEMPLATE_DIR / "messages.md").read_text(encoding="utf-8")
            self.change("messages.md", old, new)
            with self.assertRaisesRegex(harness.HarnessError, word):
                harness.build_messages(sample())
            (harness.TEMPLATE_DIR / "messages.md").write_text(original, encoding="utf-8")

    def test_broken_headings_and_marks_stop(self):
        cases = [("## 登録直後 あいさつ", "# 登録直後 あいさつ", "見出し"),
                 ("## 登録2日後 商品の特徴", "### 登録2日後 商品の特徴", "書き間違い"),
                 ("## 登録2日後 商品の特徴", "##登録2日後 商品の特徴", "書き間違い"),
                 ("## 登録2日後 商品の特徴", "登録2日後 商品の特徴", "書き間違い"),
                 ("昨日の続きで、{商品名}の工夫をお伝えします。", "昨日の続きで、{商品名の工夫をお伝えします。", "記号"),
                 ("昨日の続きで、{商品名}の工夫をお伝えします。", "昨日の続きで、｛商品名｝の工夫をお伝えします。", "記号"),
                 ("[限定数なし]{割引}", " [限定数なし]{割引}", "記号"),
                 ("[限定数なし]{割引}", "[限定数なし{割引}", "記号")]
        path = harness.TEMPLATE_DIR / "messages.md"
        original = path.read_text(encoding="utf-8")
        start = original.index("\n## ")
        for old, new, word in cases:
            self.assertIn(old, original[start:])
            path.write_text(original[:start] + original[start:].replace(old, new, 1), encoding="utf-8")
            with self.assertRaisesRegex(harness.HarnessError, word, msg=new):
                harness.build_messages(sample())
        path.write_text(original.replace("{作った理由}\n", "{作った理由}\n#クラファン\n", 1), encoding="utf-8")
        self.assertIn("#クラファン", "".join(m["text"] for m in harness.build_messages(sample())))

    def test_messages_without_material_are_not_made(self):
        c = sample()
        for key in ("behind_story", "progress_note", "update_note"):
            c[key] = ""
        skipped = []
        titles = [m["title"] for m in harness.build_messages(c, skipped)]
        self.assertEqual(len(titles), 11)  # 材料のいらない通と、手動の1通
        self.assertEqual(len(skipped), 3)
        self.assertNotIn("登録7日後 開発の裏側", titles)
        self.assertIn("作っていない通", harness.render_plan(c, harness.build_messages(c), None, skipped))
        c["behind_story"] = "試作は3回作り直しました。"
        self.assertIn("登録7日後 開発の裏側", [m["title"] for m in harness.build_messages(c)])

    def test_launch_day_reminder_is_shown(self):
        c = sample()
        messages = harness.build_messages(c)
        plan = harness.render_plan(c, messages, None)
        self.assertIn("公開した日(1月12日(火))にやること", plan)
        self.assertIn("公開後 あいさつ", plan)
        self.assertIn("止めない", plan)

    def test_manual_message_is_saved_as_a_template_only(self):
        items = harness.registration_items(sample())
        manual = [i for i in items if i["kind"] == "template"]
        self.assertEqual([i["name"].split("] ")[1] for i in manual], ["公開後 あいさつ"])
        self.assertIn("公開中", manual[0]["text"])
        self.assertNotIn("公開後 あいさつ", [s["title"] for i in items if i["kind"] == "scenario" for s in i["steps"]])
        self.assertNotIn("公開後 あいさつ", [i["name"] for i in items if i["kind"] == "broadcast"])

    def test_no_scenario_when_all_removed(self):
        path = harness.TEMPLATE_DIR / "messages.md"
        text = path.read_text(encoding="utf-8")
        path.write_text(text[:text.index("\n## ") + 1] + "## 予告\n送る: 公開の3日前\n\nもうすぐです。\n", encoding="utf-8")
        kinds = [i["kind"] for i in harness.registration_items(sample())]
        self.assertNotIn("scenario", kinds)
        self.assertEqual(kinds.count("broadcast"), 1)

    def test_menu_words_and_colors_can_change(self):
        self.change("menu.json", '"会員登録のしかた"', '"先に会員登録"')
        self.change("menu.json", "#F2C200", "#1D3A8A")
        self.assertEqual(harness.menu_definitions(sample())["before"][0][0], "先に会員登録")
        self.assertEqual(harness.text_color_on("#1D3A8A"), "#FFFFFF")
        self.assertEqual(harness.text_color_on("#F2C200"), "#16181B")
        out = Path(self.temp.name) / "m.png"
        harness.draw_menu(sample(), "before", out, harness.find_font())
        from PIL import Image
        self.assertEqual(Image.open(out).convert("RGB").getpixel((20, harness.MENU_H - 20)), (29, 58, 138))

    def test_menu_mistakes_are_explained(self):
        for old, new, word in (("#F2C200", "yellow", "accent_color"), ("{SNS名}を見る", "{SNS}を見る", "置き換え"),
                               ('"main": "会員登録のしかた",', '', "足りません")):
            original = (harness.TEMPLATE_DIR / "menu.json").read_text(encoding="utf-8")
            self.change("menu.json", old, new)
            with self.assertRaisesRegex(harness.HarnessError, word):
                harness.menu_definitions(sample())
            (harness.TEMPLATE_DIR / "menu.json").write_text(original, encoding="utf-8")


class SafetyTest(unittest.TestCase):
    def test_send_default_delete_are_blocked(self):
        client = harness.Client("https://example.invalid", "dummy")
        for method, path in (("POST", "/api/broadcasts/1/send"), ("POST", "/api/rich-menus/x/default"),
                             ("DELETE", "/api/rich-menus/x"), ("PUT", "/api/scenarios/x"),
                             ("POST", "/api/friends/1/messages")):
            with self.assertRaisesRegex(harness.HarnessError, "呼べない操作"):
                client.call(method, path)

    def test_scheduled_broadcast_is_blocked(self):
        client = harness.Client("https://example.invalid", "dummy")
        for value in ("2027-01-01T00:00:00+09:00", None, "", 0, False):
            with self.assertRaisesRegex(harness.HarnessError, "予約"):
                client.call("POST", "/api/broadcasts", {"scheduledAt": value})

    def test_wrong_input_stops_with_a_message(self):
        for key, value in (("features", "文字だけ"), ("features", ["a", "b", "c", "d"]),
                           ("faq", ["文字だけ"]), ("faq", [{"q": 1, "a": ["x"]}]), ("notify_before_minutes", "15分"), ("targets", [1])):
            c = sample()
            c[key] = value
            with self.assertRaises(harness.HarnessError, msg=key):
                harness.build_messages(c)

    def test_bad_urls(self):
        for url in ("https://", "http://example.com", "https://exa mple.com", "https://example.com\n", ""):
            self.assertFalse(harness.is_https_url(url), url)
        self.assertTrue(harness.is_https_url("https://example.com/a?b=1"))

    def test_plain_http_is_refused(self):
        with self.assertRaises(harness.HarnessError):
            harness.Client("http://example.com", "dummy")


class Redirect(BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        Redirect.hits.append(self.path)
        self.send_response(302)
        self.send_header("Location", "/elsewhere")
        self.end_headers()


class KeyLeakTest(unittest.TestCase):
    def test_redirect_is_not_followed_and_key_is_not_shown(self):
        Redirect.hits = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = harness.Client(f"http://127.0.0.1:{server.server_port}", "SECRET-VALUE")
            with self.assertRaises(harness.HarnessError) as caught:
                client.call("GET", "/api/tags")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(Redirect.hits, ["/api/tags"])
        self.assertNotIn("SECRET-VALUE", str(caught.exception))


class RegisterTest(unittest.TestCase):
    def setUp(self):
        Fake.calls, Fake.store, Fake.forbidden, Fake.queries = [], {}, set(), []
        Fake.store["/api/line-accounts"] = [{"id": "acc1"}]
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.client = harness.Client(f"http://127.0.0.1:{self.server.server_port}", "dummy")
        self.images = {"before": b"png", "after": b"png"}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def posts(self):
        return [x for x in Fake.calls if x[0] == "POST"]

    def test_registers_drafts_only(self):
        harness.register(self.client, harness.registration_items(sample()), self.images, report=lambda _: None)
        paths = [p for _, p, _ in self.posts()]
        self.assertEqual(paths.count("/api/tags"), 3)
        self.assertEqual(paths.count("/api/templates"), 1)  # 公開後あいさつ(手動で使う文)
        self.assertEqual(paths.count("/api/scenarios"), 1)
        self.assertEqual(paths.count("/api/scenarios/sc1/steps"), 8)
        self.assertEqual(paths.count("/api/broadcasts"), 5)
        self.assertEqual(paths.count("/api/rich-menus"), 2)
        self.assertFalse([p for p in paths if p.endswith("/send") or p.endswith("/default")])
        for _, path, body in self.posts():
            if path == "/api/broadcasts":
                self.assertNotIn("scheduledAt", body)

    def test_limited_key_falls_back_and_finishes(self):
        # 送信の権限が無く、メニューも操作できない鍵
        Fake.forbidden = {("POST", "/api/broadcasts"), ("GET", "/api/rich-menus"), ("GET", "/api/scenarios")}
        items = harness.registration_items(sample())
        skipped = harness.register(self.client, items, self.images, report=lambda _: None)
        self.assertEqual([x["kind"] for x in skipped], ["menu", "menu"])
        paths = [p for _, p, _ in self.posts()]
        self.assertEqual(paths.count("/api/templates"), 14)  # シナリオ8通 + 下書き5本 + 手動1通
        self.assertEqual(paths.count("/api/broadcasts"), 1)  # 1回断られたら、それ以上は試さない
        self.assertEqual(paths.count("/api/rich-menus"), 0)
        Fake.calls = []
        harness.register(self.client, items, self.images, report=lambda _: None)
        self.assertEqual([p for _, p, _ in self.posts() if p == "/api/templates"], [])

    def test_fallback_to_template_is_reported_once(self):
        # 代わりにテンプレートで作った物は「テンプレートにしました」の1行だけ。「作りました」と2回読めないように
        Fake.forbidden = {("POST", "/api/broadcasts"), ("GET", "/api/rich-menus"), ("GET", "/api/scenarios")}
        lines = []
        harness.register(self.client, harness.registration_items(sample()), self.images, report=lines.append)
        fallback = [l for l in lines if "テンプレートにしました" in l]
        self.assertTrue(fallback)
        made_templates = [l for l in lines if l.startswith("作りました: テンプレート")]
        self.assertEqual(len(made_templates), 1)  # 手動で使う文(公開後あいさつ)だけ

    def test_other_errors_still_stop(self):
        class Broken:
            def call(self, method, path, body=None, raw=None):
                raise harness.HarnessError("失敗", status=500)

        with self.assertRaises(harness.HarnessError):
            harness.register(Broken(), harness.registration_items(sample()), self.images, report=lambda _: None)

    def test_drafts_belong_to_the_line_account(self):
        # 番号の無い下書きが残っていても、番号を付けて作り直す
        items = harness.registration_items(sample())
        Fake.store["/api/broadcasts"] = [{"title": i["name"]} for i in items if i["kind"] == "broadcast"]
        harness.register(self.client, items, self.images, report=lambda _: None)
        bodies = [b for _, p, b in self.posts() if p == "/api/broadcasts"]
        self.assertEqual([b["lineAccountId"] for b in bodies], ["acc1"] * 5)

    def test_disabled_accounts_are_ignored(self):
        Fake.store["/api/line-accounts"] = [{"id": "old", "isActive": False}, {"id": "acc1", "isActive": True}]
        self.assertEqual(harness.find_account_id(self.client), "acc1")

    def test_scenario_is_created_stopped_with_days(self):
        harness.register(self.client, harness.registration_items(sample()), self.images, report=lambda _: None)
        made = [b for _, p, b in self.posts() if p == "/api/scenarios"][0]
        self.assertIs(made["isActive"], False)
        self.assertEqual((made["triggerType"], made["lineAccountId"]), ("friend_add", "acc1"))
        steps = [b for _, p, b in self.posts() if p.endswith("/steps")]
        self.assertEqual([(s["offsetDays"], s["deliveryTime"]) for s in steps],
                         [(0, "00:00"), (1, "19:00"), (2, "19:00"), (3, "19:00"), (4, "19:00"),
                          (7, "19:00"), (10, "19:00"), (14, "19:00")])

    def test_active_scenario_gets_no_messages(self):
        client = self.client

        class StaysActive:
            def call(self, method, path, body=None, raw=None):
                if method == "GET" and path == "/api/scenarios/sc1":
                    return {"isActive": True}
                return client.call(method, path, body, raw)

        with self.assertRaisesRegex(harness.HarnessError, "止まった状態"):
            harness.register(StaysActive(), harness.registration_items(sample()), self.images,
                             report=lambda _: None)
        self.assertFalse([p for _, p, _ in self.posts() if p.endswith("/steps")])

    def test_active_scenario_request_is_blocked(self):
        for body in ({}, {"isActive": True}, {"isActive": None}):
            with self.assertRaisesRegex(harness.HarnessError, "動いた状態"):
                self.client.call("POST", "/api/scenarios", body)

    def test_wrong_channel_id_stops_before_creating_anything(self):
        # 「LINEログイン」の番号を入れた環境では、basicId が空で返る
        Fake.store["/api/line-accounts"] = [{"id": "acc1", "name": "x", "channelId": "222", "basicId": None}]
        with self.assertRaisesRegex(harness.HarnessError, "Messaging API"):
            harness.register(self.client, harness.registration_items(sample()), self.images,
                             report=lambda _: None)
        self.assertEqual(self.posts(), [])

    def test_two_accounts_need_a_choice(self):
        Fake.store["/api/line-accounts"] = [{"id": "a1", "name": "本番", "channelId": "111", "basicId": "@a"},
                                            {"id": "a2", "name": "テスト", "channelId": "222", "basicId": "@b"}]
        items = harness.registration_items(sample())
        with self.assertRaisesRegex(harness.HarnessError, "--channel-id.*本番\\(111\\)"):
            harness.register(self.client, items, self.images, report=lambda _: None)
        self.assertEqual(self.posts(), [])
        with self.assertRaisesRegex(harness.HarnessError, "999"):
            harness.register(self.client, items, self.images, report=lambda _: None, channel_id="999")
        harness.register(self.client, items, self.images, report=lambda _: None, channel_id="222")
        self.assertEqual({b["lineAccountId"] for _, p, b in self.posts() if p == "/api/broadcasts"}, {"a2"})
        # メニューの一覧・作成・画像にも、選んだアカウントを指定する
        menu_calls = [(m, q) for m, p, q in Fake.queries if p.startswith("/api/rich-menus")]
        self.assertEqual({q for _, q in menu_calls}, {"accountId=a2"})
        self.assertEqual(len(menu_calls), 5)

    def test_no_active_account_creates_nothing(self):
        for rows in ([], [{"id": "old", "isActive": False}]):
            Fake.store["/api/line-accounts"] = rows
            with self.assertRaisesRegex(harness.HarnessError, "有効な LINE アカウントがありません"):
                harness.register(self.client, harness.registration_items(sample()), self.images,
                                 report=lambda _: None)
        self.assertEqual(self.posts(), [])

    def test_unknown_account_creates_only_shared_things(self):
        # アカウント一覧だけが読めない鍵。メニューの受付口は開いていても作らない
        Fake.forbidden = {("GET", "/api/line-accounts")}
        skipped = harness.register(self.client, harness.registration_items(sample()), self.images,
                                   report=lambda _: None)
        self.assertEqual({p for _, p, _ in self.posts()}, {"/api/tags", "/api/templates"})
        self.assertEqual([x["kind"] for x in skipped], ["menu", "menu"])

    def test_channel_id_that_cannot_be_checked_stops(self):
        Fake.forbidden = {("GET", "/api/line-accounts")}
        with self.assertRaisesRegex(harness.HarnessError, "確かめられません"):
            harness.register(self.client, harness.registration_items(sample()), self.images,
                             report=lambda _: None, channel_id="222")
        self.assertEqual(self.posts(), [])

    def test_broadcast_that_is_not_a_draft_stops(self):
        client = self.client

        class Scheduled:
            def call(self, method, path, body=None, raw=None):
                result = client.call(method, path, body, raw)
                return {"status": "scheduled"} if (method, path) == ("POST", "/api/broadcasts") else result

        with self.assertRaisesRegex(harness.HarnessError, "下書きだと確かめられません"):
            harness.register(Scheduled(), harness.registration_items(sample()), self.images,
                             report=lambda _: None)
        self.assertEqual([p for _, p, _ in self.posts()].count("/api/broadcasts"), 1)

    def test_broadcast_reply_without_status_stops(self):
        client = self.client

        class NoStatus:
            def call(self, method, path, body=None, raw=None):
                result = client.call(method, path, body, raw)
                return {"id": "b1"} if (method, path) == ("POST", "/api/broadcasts") else result

        with self.assertRaisesRegex(harness.HarnessError, "下書きだと確かめられません"):
            harness.register(NoStatus(), harness.registration_items(sample()), self.images,
                             report=lambda _: None)

    def test_account_without_id_creates_nothing(self):
        Fake.store["/api/line-accounts"] = [{"channelId": "111", "basicId": "@a"}]
        with self.assertRaisesRegex(harness.HarnessError, "番号がありません"):
            harness.register(self.client, harness.registration_items(sample()), self.images,
                             report=lambda _: None)
        self.assertEqual(self.posts(), [])

    def test_half_made_scenario_is_reported(self):
        items = harness.registration_items(sample())
        name = [i for i in items if i["kind"] == "scenario"][0]["name"]
        Fake.store["/api/scenarios"] = [{"name": name, "lineAccountId": "acc1", "stepCount": 2}]
        lines = []
        skipped = harness.register(self.client, items, self.images, report=lines.append)
        self.assertTrue(any(x.get("incomplete") for x in skipped))
        self.assertTrue(any("文が足りないシナリオ" in x and "2/8" in x for x in lines))
        self.assertFalse([p for _, p, _ in self.posts() if p.startswith("/api/scenarios")])

    def test_menu_list_error_does_not_stop_drafts(self):
        # LINE 側の都合でメニューの一覧だけが 500 になる場合
        client = self.client

        class MenuDown:
            def call(self, method, path, body=None, raw=None):
                if path.startswith("/api/rich-menus"):
                    raise harness.HarnessError("一覧が失敗", status=500)
                return client.call(method, path, body, raw)

        skipped = harness.register(MenuDown(), harness.registration_items(sample()), self.images,
                                   report=lambda _: None)
        self.assertEqual([x["kind"] for x in skipped], ["menu", "menu"])
        self.assertEqual([p for _, p, _ in self.posts()].count("/api/broadcasts"), 5)

    def test_second_run_creates_nothing(self):
        items = harness.registration_items(sample())
        harness.register(self.client, items, self.images, report=lambda _: None)
        Fake.calls = []
        harness.register(self.client, items, self.images, report=lambda _: None)
        self.assertEqual(self.posts(), [])

    def test_dry_run_does_not_touch_network_or_connection(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("plan.md", "richmenu-before.png", "richmenu-after.png"):
                (Path(d) / name).write_bytes(b"png")
            code = harness.main(["register", str(ROOT / "campaign.example.json"), "--out", d,
                                 "--connect", str(Path(d) / "none.json")])
        self.assertEqual(code, 0)
        self.assertEqual(Fake.calls, [])


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 16


class MessageImageTest(unittest.TestCase):
    """通に付ける画像(文のあとに、画像を1通足す)。"""

    def setUp(self):
        Fake.calls, Fake.store, Fake.forbidden, Fake.queries, Fake.uploads = [], {}, set(), [], []
        Fake.store["/api/line-accounts"] = [{"id": "acc1"}]
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.client = harness.Client(f"http://127.0.0.1:{self.server.server_port}", "dummy")
        self.dir = tempfile.mkdtemp()
        self.campaign = Path(self.dir) / "campaign.json"
        (Path(self.dir) / "features.png").write_bytes(PNG)
        (Path(self.dir) / "start.jpg").write_bytes(JPEG)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def campaign_with(self, images):
        c = sample()
        c["message_images"] = images
        return c

    def images_of(self, c):
        return harness.message_images(c, self.campaign, harness.build_messages(c))

    def test_no_setting_means_text_only(self):
        self.assertEqual(self.images_of(sample()), {})

    def test_waiting_and_attached(self):
        got = self.images_of(self.campaign_with({"登録2日後 商品の特徴": "features.png", "当日 開始": "待ち"}))
        self.assertEqual(got["登録2日後 商品の特徴"]["status"], "付ける")
        self.assertEqual(got["当日 開始"], {"status": "待ち", "path": None})

    def test_unknown_title_and_manual_message_are_refused(self):
        for title in ("存在しない通", "公開後 あいさつ"):
            with self.assertRaises(harness.HarnessError) as ctx:
                self.images_of(self.campaign_with({title: "features.png"}))
            self.assertIn("次のどれかの名前", str(ctx.exception))

    def test_bad_files_are_refused(self):
        (Path(self.dir) / "doc.pdf").write_bytes(b"x")
        (Path(self.dir) / "big.png").write_bytes(b"x" * (harness.MAX_MESSAGE_IMAGE_BYTES + 1))
        for name in ("missing.png", "doc.pdf", "big.png", "../outside.png"):
            with self.assertRaises(harness.HarnessError):
                self.images_of(self.campaign_with({"当日 開始": name}))
        self.assertEqual(harness.MAX_MESSAGE_IMAGE_BYTES, 1_000_000)  # LINE の小さい画像の上限
        with self.assertRaisesRegex(harness.HarnessError, "1MB以下"):
            self.images_of(self.campaign_with({"当日 開始": "big.png"}))

    def test_absolute_path_and_disguised_files_are_refused(self):
        (Path(self.dir) / "fake.png").write_bytes(b"not an image")  # 名前だけ png
        (Path(self.dir) / "wrong.jpg").write_bytes(PNG)  # 拡張子と中身が違う
        absolute = str(Path(self.dir) / "features.png")
        for name in (absolute, "sub/../features.png", "fake.png", "wrong.jpg"):
            with self.assertRaises(harness.HarnessError):
                self.images_of(self.campaign_with({"当日 開始": name}))

    def test_existing_scenario_with_more_steps_is_reported_not_skipped_silently(self):
        c = self.campaign_with({"登録2日後 商品の特徴": "待ち"})
        items = harness.registration_items(c, self.campaign)
        scenario_name = [i for i in items if i["kind"] == "scenario"][0]["name"]
        Fake.store["/api/scenarios"] = [{"name": scenario_name, "lineAccountId": "acc1", "stepCount": 9}]
        said = []
        harness.register(self.client, items, {"before": b"p", "after": b"p"}, report=said.append)
        self.assertTrue([s for s in said if "多いです" in s])
        self.assertFalse([p for x, p, _ in Fake.calls if x == "POST" and p == "/api/scenarios"])

    def test_scenario_with_images_is_not_downgraded_to_templates(self):
        Fake.forbidden = {("POST", "/api/scenarios"), ("GET", "/api/scenarios")}
        c = self.campaign_with({"登録2日後 商品の特徴": "features.png"})
        items = harness.registration_items(c, self.campaign)
        said = []
        skipped = harness.register(self.client, items, {"before": b"p", "after": b"p"}, report=said.append)
        self.assertIn("scenario", [x["kind"] for x in skipped])
        self.assertTrue([s for s in said if "画像付き" in s])
        self.assertEqual(Fake.uploads, [])  # 画像は上げていない

    def test_waiting_adds_no_image_to_registration(self):
        c = self.campaign_with({"登録2日後 商品の特徴": "待ち"})
        items = harness.registration_items(c, self.campaign)
        scenario = [i for i in items if i["kind"] == "scenario"][0]
        self.assertEqual(harness.step_total(scenario), 8)

    def test_scenario_gets_image_step_after_text_with_same_time(self):
        c = self.campaign_with({"登録2日後 商品の特徴": "features.png"})
        items = harness.registration_items(c, self.campaign)
        harness.register(self.client, items, {"before": b"p", "after": b"p"}, report=lambda _: None)
        steps = [b for x, p, b in Fake.calls if x == "POST" and p.endswith("/steps")]
        self.assertEqual(len(steps), 9)
        types = [s["messageType"] for s in steps]
        i = types.index("image")
        self.assertEqual(types[i - 1], "text")
        self.assertEqual((steps[i]["offsetDays"], steps[i]["deliveryTime"]),
                         (steps[i - 1]["offsetDays"], steps[i - 1]["deliveryTime"]))
        self.assertEqual([s["stepOrder"] for s in steps], list(range(1, 10)))
        content = json.loads(steps[i]["messageContent"])
        self.assertEqual(content["originalContentUrl"], "https://example.com/images/abc.png")
        self.assertEqual(Fake.uploads, ["image/png"])

    def test_broadcast_image_is_a_separate_draft(self):
        c = self.campaign_with({"当日 開始": "start.jpg"})
        items = harness.registration_items(c, self.campaign)
        harness.register(self.client, items, {"before": b"p", "after": b"p"}, report=lambda _: None)
        bodies = [b for x, p, b in Fake.calls if x == "POST" and p == "/api/broadcasts"]
        self.assertEqual(len(bodies), 6)
        image = [b for b in bodies if b["messageType"] == "image"][0]
        self.assertTrue(image["title"].endswith("当日 開始(画像)"))
        self.assertEqual((image["targetType"], image["lineAccountId"]), ("all", "acc1"))
        self.assertNotIn("scheduledAt", image)
        self.assertEqual(Fake.uploads, ["image/jpeg"])
        self.assertFalse([p for x, p, _ in Fake.calls if p.endswith("/send")])

    def real_png(self, name, size):
        from PIL import Image
        Image.new("RGB", size, (40, 40, 40)).save(Path(self.dir) / name, "PNG")

    def register_and_steps(self, images):
        items = harness.registration_items(self.campaign_with(images), self.campaign)
        harness.register(self.client, items, {"before": b"p", "after": b"p"}, report=lambda _: None)
        return [b for x, p, b in Fake.calls if x == "POST" and p.endswith("/steps")]

    def test_link_makes_a_tappable_image(self):
        self.real_png("a.png", (1200, 600))
        steps = self.register_and_steps({"登録2日後 商品の特徴": {"files": "a.png", "link": "project_url"}})
        flex = [s for s in steps if s["messageType"] == "flex"]
        self.assertEqual(len(flex), 1)
        content = json.loads(flex[0]["messageContent"])
        self.assertEqual(content["type"], "bubble")
        self.assertEqual(content["hero"]["action"]["uri"], sample()["project_url"])
        self.assertEqual(content["hero"]["aspectRatio"], "1024:512")

    def test_two_files_make_a_carousel_with_own_links(self):
        self.real_png("a.png", (800, 400))
        self.real_png("b.png", (400, 400))
        steps = self.register_and_steps({"登録2日後 商品の特徴": {
            "files": ["a.png", "b.png"], "link": ["https://example.com/x", ""]}})
        content = json.loads([s for s in steps if s["messageType"] == "flex"][0]["messageContent"])
        self.assertEqual(content["type"], "carousel")
        heroes = [b["hero"] for b in content["contents"]]
        self.assertEqual(heroes[0]["action"]["uri"], "https://example.com/x")
        self.assertNotIn("action", heroes[1])
        self.assertEqual({h["aspectRatio"] for h in heroes}, {"800:400"})
        self.assertEqual(len(Fake.uploads), 2)

    def test_broadcast_draft_can_be_flex(self):
        self.real_png("a.png", (800, 400))
        c = self.campaign_with({"当日 開始": {"files": "a.png", "link": "project_url"}})
        harness.register(self.client, harness.registration_items(c, self.campaign),
                         {"before": b"p", "after": b"p"}, report=lambda _: None)
        flex = [b for x, p, b in Fake.calls if x == "POST" and p == "/api/broadcasts" and b["messageType"] == "flex"]
        self.assertEqual(len(flex), 1)
        self.assertEqual(json.loads(flex[0]["messageContent"])["hero"]["action"]["uri"], c["project_url"])
        self.assertNotIn("scheduledAt", flex[0])

    def test_large_picture_is_shrunk_only_for_flex(self):
        from PIL import Image
        self.real_png("a.png", (2000, 1000))
        sent = []

        class Spy:
            def call(self, method, path, raw=None, content_type=None):
                sent.append(Image.open(io.BytesIO(raw)).size)
                return {"url": "https://example.com/a.png"}

        harness.upload_image(Spy(), Path(self.dir) / "a.png", harness.FLEX_IMAGE_SIDE)
        harness.upload_image(Spy(), Path(self.dir) / "a.png")
        self.assertEqual(sent, [(1024, 512), (2000, 1000)])

    def test_bad_link_count_and_shape_are_refused(self):
        self.real_png("a.png", (800, 400))
        self.real_png("tall.png", (100, 400))
        for value in ({"files": "a.png", "link": "http://example.com"},
                      {"files": "a.png", "link": ["https://example.com", ""]},
                      {"files": ["a.png"] * 6}, {"files": []}, {"link": "project_url"},
                      {"files": "a.png", "url": "https://example.com"},
                      {"files": "tall.png", "link": "project_url"},
                      {"files": "a.png", "link": "https://example.com/" + "a" * 1000}):
            with self.assertRaises(harness.HarnessError, msg=str(value)):
                self.images_of(self.campaign_with({"当日 開始": value}))

    def test_plan_shows_swipe_and_link(self):
        self.real_png("a.png", (800, 400))
        c = self.campaign_with({"当日 開始": {"files": ["a.png", "a.png"], "link": "project_url"}})
        text = harness.render_plan(c, harness.build_messages(c), None, [], self.images_of(c))
        self.assertIn("横にめくる", text)
        self.assertIn("押すと開く: " + c["project_url"], text)

    def test_plan_lists_every_message_with_hints(self):
        c = self.campaign_with({"登録2日後 商品の特徴": "features.png", "当日 開始": "待ち"})
        messages = harness.build_messages(c)
        text = harness.render_plan(c, messages, None, [], self.images_of(c))
        self.assertIn("付ける(features.png)", text)
        self.assertIn("画像待ち", text)
        self.assertIn("特徴を3つ並べた図", text)

    def test_stale_check_includes_message_images(self):
        import time
        c = self.campaign_with({"当日 開始": "start.jpg"})
        self.campaign.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
        out = Path(self.dir) / "out"
        out.mkdir()
        for name in ("plan.md", "richmenu-before.png", "richmenu-after.png"):
            (out / name).write_bytes(b"png")
        time.sleep(0.05)
        (Path(self.dir) / "start.jpg").write_bytes(JPEG + b"2")  # plan の後に画像を差し替えた
        with self.assertRaises(harness.HarnessError) as ctx:
            harness.cmd_register(type("A", (), {"campaign": str(self.campaign), "out": str(out),
                                                "apply": False, "connect": "x", "channel_id": None})())
        self.assertIn("plan", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
