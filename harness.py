"""クラファン事前集客の下書きを作り、L Harness に登録するプログラム。

- plan     : campaign.json から日程表・配信の下書き・必要な登録数・メニュー画像を作る(通信しない)
- register : 作った下書きを L Harness に登録する。既定は「何を登録するか」の表示だけ。--apply で実行

直したい物ごとの場所:
- 配信の文と送る日      templates/messages.md
- メニューの色と言葉    templates/menu.json
このプログラムの ALLOWED と Client は「送らない・予約しない」ための止めなので、緩めないでください。

このプログラムは配信を送らない・予約しない・メニューを全員に表示しない。
呼べる受付口は ALLOWED に並べたものだけで、それ以外は実行前に止める。
"""

import argparse
import io
import json
import math
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

WEEKDAYS = "月火水木金土日"
MENU_W, MENU_H = 2500, 843
MENU_SPLIT = 1540  # 左の大きいボタンの幅
MAX_IMAGE_BYTES = 1_000_000
DEFAULT_CONNECT = Path.home() / ".prelaunch-harness" / "connect.json"
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"  # 利用者が直してよい文と見た目
# メニューの受付口だけに付ける「どの LINE アカウントか」の指定
ACCOUNT_QUERY = r"(\?accountId=[A-Za-z0-9_.~%\-]+)?"

# 呼んでよい受付口。送信(/send)・メニューの全員表示(/default)・削除は入れない
ALLOWED = [
    ("GET", r"/api/line-accounts"),
    ("GET", r"/api/tags"),
    ("POST", r"/api/tags"),
    ("GET", r"/api/templates"),
    ("POST", r"/api/templates"),
    ("GET", r"/api/scenarios"),
    ("GET", r"/api/scenarios/[A-Za-z0-9_\-]+"),
    ("POST", r"/api/scenarios"),
    ("POST", r"/api/scenarios/[A-Za-z0-9_\-]+/steps"),
    ("GET", r"/api/broadcasts"),
    ("POST", r"/api/broadcasts"),
    ("GET", r"/api/rich-menus" + ACCOUNT_QUERY),
    ("POST", r"/api/rich-menus" + ACCOUNT_QUERY),
    ("POST", r"/api/rich-menus/[A-Za-z0-9_\-]+/image" + ACCOUNT_QUERY),
    ("POST", r"/api/images"),
]

REQUIRED = {
    "product_name": "商品名",
    "site_name": "販売するサイト名",
    "launch_at": "公開の日時(例 2027-01-12T12:00)",
    "signup_url": "会員登録の案内ページのURL",
    "teaser_url": "商品を紹介するページのURL",
    "project_url": "支援するページのURL(公開前は予定のURL)",
    "sns_url": "SNSかホームページのURL",
    "pain_scene": "困る場面(「朝の支度で」の形)",
    "pain": "困ること(「〜こと」の形)",
    "after_state": "使った後の様子(「〜こと」の形)",
    "features": "特徴(3つまで)",
    "proof": "確かめられる写真や数値",
    "story": "作った理由",
    "faq": "よくある質問と答え",
    "discount": "割引の内容",
}


class HarnessError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# ---------- 入力 ----------

def load_campaign(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise HarnessError(f"ファイルがありません: {path}")
    except UnicodeDecodeError:
        raise HarnessError("campaign.json は文字コードを UTF-8 にして保存してください")
    except json.JSONDecodeError as e:
        raise HarnessError(f"JSON の書き方に誤りがあります({e.lineno}行目)")
    if not isinstance(data, dict):
        raise HarnessError("campaign.json は { } で囲んだ形にしてください")
    # 空欄のまま残った行は、未記入として扱う
    if isinstance(data.get("features"), list):
        data["features"] = [x for x in data["features"] if not (isinstance(x, str) and not x.strip())]
    if isinstance(data.get("faq"), list):
        data["faq"] = [x for x in data["faq"]
                       if not (isinstance(x, dict) and not any(str(v).strip() for v in x.values()))]
    return data


def missing_fields(c):
    blank = lambda v: not v or (isinstance(v, str) and not v.strip())
    return [f"{k}({label})" for k, label in REQUIRED.items() if blank(c.get(k))]


def is_https_url(value):
    if not isinstance(value, str) or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return False
    try:
        parsed = urllib.parse.urlparse(value)
        return parsed.scheme == "https" and bool(parsed.hostname)
    except ValueError:
        return False


TEXT_KEYS = ("product_name", "brand_name", "site_name", "launch_at", "signup_url", "teaser_url", "project_url",
             "sns_url", "sns_name", "menu_title", "menu_photo", "pain_scene", "pain", "after_state", "proof",
             "story", "discount", "present", "behind_story", "progress_note", "update_note", "scenario_time",
             "broadcast_time", "sns_days")
SHORT_KEYS = ("product_name", "brand_name", "site_name", "sns_name", "menu_title")


def check_types(c):
    """書き方の誤りを、直し方の分かる文で止める。未記入はここでは見ない。"""
    for key in TEXT_KEYS:
        if c.get(key) is not None and not isinstance(c[key], str):
            raise HarnessError(f'{key} は "文字" の形で書いてください')
    for key in SHORT_KEYS:
        value = c.get(key) or ""
        if "\n" in value or len(value) > 60:
            raise HarnessError(f"{key} は改行なしで60文字までにしてください")
    if str(c.get("limit_count") or "").strip().isdigit():
        raise HarnessError('limit_count は "50個" のように、単位まで書いてください')
    features = c.get("features")
    if features and not (isinstance(features, list) and len(features) <= 3
                         and all(isinstance(x, str) and x.strip() for x in features)):
        raise HarnessError('features は ["特徴1", "特徴2", "特徴3"] の形で、3つまでにしてください')
    faq = c.get("faq")
    if faq and not (isinstance(faq, list) and all(
            isinstance(x, dict) and all(isinstance(x.get(k), str) and x[k].strip() for k in ("q", "a")) for x in faq)):
        raise HarnessError('faq は [{"q": "質問", "a": "答え"}] の形にしてください')
    minutes = c.get("notify_before_minutes")
    if minutes not in (None, ""):
        if not str(minutes).isdigit() or not 1 <= int(minutes) <= 1440:
            raise HarnessError("notify_before_minutes は 15 のように数字だけで書いてください(分)")
    if c.get("targets") is not None and not isinstance(c.get("targets"), dict):
        raise HarnessError("targets は { } で囲んだ形にしてください")
    sns_days(c)


def launch_datetime(c):
    value = str(c.get("launch_at", ""))
    try:
        if len(value) <= 10:
            raise ValueError("時刻がない")
        return datetime.fromisoformat(value)
    except ValueError:
        raise HarnessError("launch_at は 2027-01-12T12:00 の形で書いてください")


def jp_date(d):
    return f"{d.month}月{d.day}日({WEEKDAYS[d.weekday()]})"


def jp_time(d):
    return f"{d.hour}時" + (f"{d.minute}分" if d.minute else "")


# ---------- 下書き ----------

# 空欄なら、その言葉がある行ごと消す置き換え
OPTIONAL_WORDS = ("限定数", "プレゼント")
# 空欄なら、その言葉を書いた通ごと作らない言葉(話の材料が無い時に、中身のない文を送らないため)
SKIP_WORDS = ("開発の裏側", "制作の様子", "近況")


class SkipMessage(Exception):
    """材料が空欄の通。作らない。"""
WORD = re.compile(r"\{([^{}\n]*)\}")
# 見出しのつもりで書き間違えた行。1つだけの「#」にすぐ文字が続く形(ハッシュタグ)は文として扱う
BROKEN_HEADING = re.compile(r"^[ \t　]*(#{1,6}[ \t　]|#{2,}|＃)")
SEND_LINE = re.compile(r"^[ \t　]*送る[:：]")


def read_template(name):
    path = TEMPLATE_DIR / name
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise HarnessError(f"ファイルがありません: {path}")
    except UnicodeDecodeError:
        raise HarnessError(f"{name} は文字コードを UTF-8 にして保存してください")


def parse_timing(value, title):
    """「送る:」の後ろを (種類, 日数) にする。"""
    value = re.sub(r"\s", "", value)
    fixed = {"登録の直後": ("day", 0), "公開の直前": ("soon", 0), "公開の時刻": ("open", 0), "手動": ("manual", 0)}
    if value in fixed:
        return fixed[value]
    for pattern, kind, smallest in ((r"登録の(\d{1,3})日後", "day", 0), (r"公開の(\d{1,3})日前", "before", 1)):
        match = re.fullmatch(pattern, value)
        if match and int(match.group(1)) >= smallest:
            return kind, int(match.group(1))
    raise HarnessError(f"messages.md の「{title}」の「送る:」が読めません。"
                       "登録の直後 / 登録の○日後 / 公開の○日前 / 公開の直前 / 公開の時刻 / 手動 のどれかにしてください")


def load_templates():
    """templates/messages.md を1通ずつに分ける。"""
    result, titles = [], set()
    preamble, *sections = re.split(r"(?m)^## +", read_template("messages.md"))
    # 最初の見出しを書き間違えると、その1通が説明文の扱いになって黙って抜ける
    if any(SEND_LINE.match(line) for line in preamble.split("\n")):
        raise HarnessError("messages.md の最初の方に、見出しの無い「送る:」があります。名前の行は「## 名前」にしてください")
    for section in sections:
        lines = section.split("\n")
        title, rest = lines[0].strip(), lines[1:]
        while rest and not rest[0].strip():
            rest.pop(0)
        head = re.fullmatch(r"送る[:：](.+)", rest[0].strip()) if rest else None
        if not title or not head:
            raise HarnessError(f"messages.md の「{title}」は、次の行に「送る: …」を書いてください")
        body = "\n".join(rest[1:]).strip("\n")
        wrong = next((x for x in body.split("\n") if BROKEN_HEADING.match(x) or SEND_LINE.match(x)), None)
        if wrong is not None:
            raise HarnessError(f"messages.md の「{title}」の下に、見出しの書き間違いらしい行があります: "
                               f"{wrong.strip()[:30]}(名前の行は「## 名前」です)")
        if not body.strip():
            raise HarnessError(f"messages.md の「{title}」に文がありません")
        if title in titles:
            raise HarnessError(f"messages.md の名前「{title}」が重なっています(同じ名前は登録時に飛ばされます)")
        titles.add(title)
        result.append({"title": title, "timing": parse_timing(head.group(1), title), "body": body})
    if not result:
        raise HarnessError("messages.md に文がありません。「## 名前」で始めてください")
    return result


def fill_message(template, words, has_limit):
    """置き換えと、行ごとの出し分けをする。"""
    lines = []
    for line in template["body"].split("\n"):
        mark = re.match(r"\[([^\]\n]*限定[^\]\n]*)\]", line)
        if mark:
            if mark.group(1) not in ("限定数あり", "限定数なし"):
                raise HarnessError(f"messages.md の「{template['title']}」: [限定数あり] か [限定数なし] と書いてください")
            if (mark.group(1) == "限定数あり") != has_limit:
                continue
            line = line[mark.end():]
        # 閉じ忘れなどの記号が、そのまま届く文にならないようにする
        if re.search(r"[{}｛｝]", WORD.sub("", line)) or re.search(r"限定数(あり|なし)", line):
            raise HarnessError(f"messages.md の「{template['title']}」の記号を確かめてください。"
                               "波かっこは2つで1組、[限定数あり] は行の一番前に書きます")
        names = WORD.findall(line)
        unknown = [n for n in names if n not in words]
        if unknown:
            raise HarnessError(f"messages.md の「{template['title']}」に、使えない置き換え {{{unknown[0]}}} があります。"
                               "使えるもの: " + " ".join("{" + n + "}" for n in words))
        if any(n in SKIP_WORDS and not words[n] for n in names):
            raise SkipMessage()
        if any(n in OPTIONAL_WORDS and not words[n] for n in names):
            continue
        lines.append(WORD.sub(lambda m: words[m.group(1)], line))
    return "\n".join(lines).strip("\n")


def build_messages(c, skipped=None):
    """templates/messages.md から下書きを作る。

    day があるものは「登録して何日目」に送るシナリオ、when があるものは日付を決めて送る一斉配信。
    材料が空欄で作らなかった通の名前は、skipped(リスト)に足す。
    """
    check_types(c)
    launch = launch_datetime(c)
    before = int(c.get("notify_before_minutes") or 15)
    # 空欄は {…} の形で残し、黙って消さない
    value = lambda key, blank: str(c.get(key) or "").strip() or "{" + blank + "}"
    name = value("product_name", "商品名")
    limit = str(c.get("limit_count") or "").strip()
    words = {
        "商品名": name,
        "ブランド名": str(c.get("brand_name") or "").strip() or name,
        "販売サイト": value("site_name", "サイト名"),
        "公開月": str(launch.month),
        "公開日": jp_date(launch),
        "公開時刻": jp_time(launch),
        "何分前": str(before),
        "会員登録URL": value("signup_url", "会員登録の案内"),
        "商品ページURL": value("teaser_url", "商品を紹介するページ"),
        "プロジェクトURL": value("project_url", "ページのURL"),
        "困る場面": value("pain_scene", "場面"),
        "困ること": value("pain", "困ること"),
        "使った後": value("after_state", "使った後の様子"),
        "特徴": "\n".join(f"{i}. {f}" for i, f in enumerate(c.get("features") or ["{特徴}"], 1)),
        "確かめられる物": value("proof", "写真や数値"),
        "作った理由": value("story", "作った理由"),
        "よくある質問": "\n".join(f"Q. {x.get('q', '')}\nA. {x.get('a', '')}"
                             for x in c.get("faq") or [{"q": "{質問}", "a": "{答え}"}]),
        "割引": value("discount", "割引の内容"),
        "限定数": limit,
        "プレゼント": str(c.get("present") or "").strip(),
        "開発の裏側": str(c.get("behind_story") or "").strip(),
        "制作の様子": str(c.get("progress_note") or "").strip(),
        "近況": str(c.get("update_note") or "").strip(),
    }
    messages = []
    for template in load_templates():
        kind, days = template["timing"]
        try:
            text = fill_message(template, words, bool(limit))
        except SkipMessage:
            if skipped is not None:
                skipped.append(template["title"])
            continue
        if not text.strip():
            raise HarnessError(f"「{template['title']}」の中身が空になります")
        if len(text) > 5000:
            raise HarnessError(f"「{template['title']}」の文が長すぎます(LINE は5000文字まで)")
        when = {"day": None, "manual": None, "before": launch - timedelta(days=days),
                "soon": launch - timedelta(minutes=before), "open": launch}[kind]
        key = {"day": f"day{days}", "manual": "manual", "before": f"d{days}", "soon": "soon", "open": "open"}[kind]
        messages.append({"key": key, "when": when, "day": days if kind == "day" else None,
                         "manual": kind == "manual", "title": template["title"], "text": text})
    # 登録からの日数の順、日付の順、最後に手動で使う文
    return sorted(messages, key=lambda m: (m["manual"], m["day"] is None, m["day"] or 0, m["when"] or launch))


def calc_targets(c):
    """目指す着地額から必要な登録数と広告費を出す。目標か平均支援額が未定なら None。"""
    t = c.get("targets") or {}

    def number(key, default=None):
        value = t.get(key)
        if value is None or str(value).strip() == "":
            return default
        try:
            result = float(value)
        except (TypeError, ValueError):
            result = math.nan
        if not math.isfinite(result):
            raise HarnessError(f"targets の {key} は数字だけで書いてください(例: 3000000。「100万」やカンマは使えません)")
        return result

    goal, avg = number("goal_amount"), number("avg_amount")
    rate, mult = number("support_rate", 0.05), number("multiplier", 2.5)
    cost = number("cost_per_friend", 0.0)
    if goal is None or avg is None:
        return None
    if goal <= 0 or avg <= 0 or not 0 < rate <= 1 or mult <= 0:
        raise HarnessError("targets の数字を確かめてください(割合は 0.05 のように書きます)")
    # 小数の誤差で1人多くならないように丸めてから切り上げる
    up = lambda x: math.ceil(round(x, 6))
    self_amount = goal / mult
    supporters = up(self_amount / avg)
    friends = up(self_amount / avg / rate)
    return {
        "self_amount": round(self_amount),
        "supporters": supporters,
        "friends": friends,
        "ad_cost": round(friends * cost) if cost > 0 else None,
    }


def sns_name(c):
    return str(c.get("sns_name") or "SNS").strip()


def load_menu_style():
    """templates/menu.json の色と言葉を読む。"""
    try:
        style = json.loads(read_template("menu.json"))
        for key in ("accent_color", "dark_color"):
            if not re.fullmatch(r"#[0-9A-Fa-f]{6}", style[key]):
                raise HarnessError(f"menu.json の {key} は #F2C200 の形にしてください")
        for stage, names in (("before", ("main", "note", "product", "sns")), ("after", ("main", "note", "sns"))):
            for name in names:
                label = style[stage][name]
                longest = 14 if name == "main" else 30
                if not isinstance(label, str) or "\n" in label or len(label) > longest:
                    raise HarnessError(f"menu.json の {stage} の {name} は、改行なしで{longest}文字までにしてください")
                if name != "note" and not label.strip():
                    raise HarnessError(f"menu.json の {stage} の {name} が空です")
                left = [w for w in WORD.findall(label) if w not in ("販売サイト", "SNS名")]
                if left or re.search(r"[{}｛｝]", WORD.sub("", label)):
                    raise HarnessError(f"menu.json で使える置き換えは {{販売サイト}} と {{SNS名}} だけです")
    except json.JSONDecodeError as e:
        raise HarnessError(f"menu.json の書き方に誤りがあります({e.lineno}行目)")
    except (KeyError, TypeError):
        raise HarnessError("menu.json に必要な項目が足りません。配られた形に戻してから直してください")
    return style


def menu_words(c, label):
    return label.replace("{販売サイト}", str(c.get("site_name") or "")).replace("{SNS名}", sns_name(c))


def menu_definitions(c):
    """公開前と公開中の画面下メニュー。先頭(左の大きいボタン)が一番押してほしいもの。

    言葉は templates/menu.json、開くページはここで決める。
    """
    style = load_menu_style()
    link = lambda key: {"type": "uri", "uri": c.get(key, "")}
    button = lambda stage, name, key: (menu_words(c, style[stage][name]), link(key))
    return {
        "before": [button("before", "main", "signup_url"), button("before", "product", "teaser_url"),
                   button("before", "sns", "sns_url")],
        "after": [button("after", "main", "project_url"), button("after", "sns", "sns_url")],
    }


def menu_notes(c):
    """左の大きいボタンの下に添える一言。"""
    style = load_menu_style()
    return {stage: menu_words(c, style[stage]["note"]) for stage in ("before", "after")}


def text_color_on(background, ink="#16181B"):
    """背景が明るければ黒、暗ければ白の文字にする。"""
    r, g, b = (int(background[i:i + 2], 16) for i in (1, 3, 5))
    return ink if 0.299 * r + 0.587 * g + 0.114 * b > 140 else "#FFFFFF"


def photo_path(c, campaign_file):
    """商品写真は campaign.json と同じフォルダのファイルだけを使う。"""
    name = str(c.get("menu_photo") or "").strip()
    if not name:
        return None
    folder = Path(campaign_file).resolve().parent
    photo = (folder / name).resolve()
    if photo.parent != folder:
        raise HarnessError("menu_photo は、campaign.json と同じフォルダに置いたファイルの名前だけを書いてください")
    if not photo.is_file():
        raise HarnessError(f"menu_photo の画像がありません: {photo}")
    return photo


# ---------- メッセージに付ける画像 ----------

# 画像を付けるとよい通と、画像の中身の例。通の名前が templates/messages.md と合うものだけ案内に出す
IMAGE_SUGGESTIONS = {
    "登録2日後 商品の特徴": "特徴を3つ並べた図",
    "当日 開始": "商品の写真に「本日○時スタート」",
    "公開3日前 開始日時の告知": "開始の日時を大きく書いた画像",
    "登録直後 あいさつ": "プロジェクトの顔になる画像1枚",
    "登録3日後 作った理由": "作り手の写真",
    "登録7日後 開発の裏側": "試作や開発中の写真",
    "登録10日後 制作の様子": "制作中の写真",
}
IMAGE_WAITING = ("待ち", "画像待ち")
MAX_MESSAGE_IMAGE_BYTES = 1_000_000  # LINE の一覧に出る小さい画像の上限(同じ画像を両方に使うため、これが上限になる)
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
MAX_IMAGES_PER_MESSAGE = 5
FLEX_IMAGE_SIDE = 1024  # 押せる画像・横にめくる画像は、LINE の決まりでこの大きさまで
LINK_KEYS = ("signup_url", "teaser_url", "project_url", "sns_url")


def message_images(c, campaign_file, messages):
    """campaign.json の message_images を読み、通ごとに「付ける／待ち」を返す。

    書き方:
      "message_images": {
        "登録2日後 商品の特徴": "features.png",                         … 画像1枚
        "当日 開始": {"files": "start.png", "link": "project_url"},     … 押すとページが開く
        "登録直後 あいさつ": {"files": ["a.png", "b.png"]},             … 横にめくる
        "公開3日前 開始日時の告知": "待ち"                              … まだ画像がない
      }
    書かなかった通は、文章だけで送る。画像は campaign.json と同じフォルダのファイルだけを使う。
    """
    raw = c.get("message_images")
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise HarnessError('message_images は {"通の名前": "画像のファイル名"} の形で書いてください')
    by_title = {m["title"]: m for m in messages}
    folder = Path(campaign_file).resolve().parent if campaign_file else Path.cwd().resolve()
    result = {}
    for title, value in raw.items():
        if title not in by_title or by_title[title]["manual"]:
            names = "、".join(m["title"] for m in messages if not m["manual"])
            raise HarnessError(f"message_images の「{title}」は、画像を付けられる通ではありません。"
                               f"次のどれかの名前にしてください: {names}")
        link = ""
        if isinstance(value, dict):
            unknown = sorted(set(value) - {"files", "link"})
            if unknown or "files" not in value:
                raise HarnessError(f'message_images の「{title}」は {{"files": ファイル名, "link": 開くページ}} '
                                   "の形で書いてください")
            value, link = value["files"], value.get("link", "")
        if isinstance(value, str):
            if value.strip() in IMAGE_WAITING or value.strip() == "":
                result[title] = {"status": "待ち", "path": None}
                continue
            value = [value]
        if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
            raise HarnessError(f'message_images の「{title}」は "ファイル名" か "待ち" の形で書いてください')
        if len(value) > MAX_IMAGES_PER_MESSAGE:
            raise HarnessError(f"message_images の「{title}」の画像は {MAX_IMAGES_PER_MESSAGE} 枚までです")
        paths = [image_file(folder, title, v.strip()) for v in value]
        links = image_links(c, title, link, len(paths))
        info = {"status": "付ける", "path": paths[0], "paths": paths, "links": links}
        if len(paths) > 1 or any(x is not None for x in links):
            info["ratio"] = flex_ratio(title, paths)
        result[title] = info
    return result


def image_file(folder, title, value):
    """画像のファイル名を確かめて、場所を返す。"""
    path = (folder / value).resolve()
    if Path(value).name != value or path.parent != folder:
        raise HarnessError(f"message_images の「{title}」は、campaign.json と同じフォルダに置いた"
                           "ファイルの名前だけを書いてください")
    if path.suffix.lower() not in IMAGE_TYPES:
        raise HarnessError(f"message_images の「{title}」は、png か jpg の画像にしてください: {value}")
    if not path.is_file():
        raise HarnessError(f"message_images の「{title}」の画像がありません: {path}")
    if path.stat().st_size > MAX_MESSAGE_IMAGE_BYTES:
        raise HarnessError(f"message_images の「{title}」の画像が大きすぎます(1MB以下にしてください。LINE の上限です。小さくしてから入れ直してください): {value}")
    # 名前だけ png に変えた別の物を、途中の登録で断られて気づくことのないように、先頭の印を見る
    with path.open("rb") as f:
        head = f.read(8)
    is_png = head.startswith(b"\x89PNG\r\n\x1a\n")
    is_jpeg = head.startswith(b"\xff\xd8\xff")
    if not ((path.suffix.lower() == ".png" and is_png) or (path.suffix.lower() in (".jpg", ".jpeg") and is_jpeg)):
        raise HarnessError(f"message_images の「{title}」は、png か jpg の画像として読めません: {value}")
    return path


def image_links(c, title, link, count):
    """画像ごとの「押すと開くページ」。None は押しても何も起きない。"" はURLが未記入。"""
    values = link if isinstance(link, list) else [link] * count
    if len(values) != count:
        raise HarnessError(f"message_images の「{title}」の link を並べる時は、画像と同じ数にしてください")
    result = []
    for value in values:
        if not isinstance(value, str):
            raise HarnessError(f"message_images の「{title}」の link は、URL か項目の名前を書いてください")
        value = value.strip()
        if not value:
            result.append(None)
            continue
        url = str(c.get(value) or "").strip() if value in LINK_KEYS else value
        if url and not is_https_url(url):
            raise HarnessError(f"message_images の「{title}」の link は、https:// で始まるURLか、"
                               f"次の項目の名前にしてください: {'、'.join(LINK_KEYS)}")
        if len(url) > 1000:
            raise HarnessError(f"message_images の「{title}」の link のURLが長すぎます(1000文字まで)")
        result.append(url)
    return result


def open_picture(path):
    try:
        from PIL import Image
    except ImportError:
        raise HarnessError("pillow がありません。python -m pip install pillow を実行してください")
    try:
        picture = Image.open(path)
        picture.load()
    except Exception:  # 壊れた画像の失敗の形は、種類がまちまち
        raise HarnessError(f"画像「{Path(path).name}」を開けません。別の画像にしてください")
    return picture


def flex_ratio(title, paths):
    """横にめくる時は、1枚目の縦横の比にそろえる(ほかの画像は切らずに余白が付く)。"""
    sizes = [open_picture(p).size for p in paths]
    width, height = sizes[0]
    if height > width * 3:
        raise HarnessError(f"message_images の「{title}」の画像は細長すぎます(縦は横の3倍まで)")
    # LINE が受け付ける数の大きさに収まるよう、上げる画像と同じ縮め方をする
    scale = min(1, FLEX_IMAGE_SIDE / max(width, height))
    return f"{max(1, round(width * scale))}:{max(1, round(height * scale))}"


def menu_boxes(count):
    """ボタンの場所 (x, y, 幅, 高さ)。左に大きく1つ、残りは右に縦に並べる。"""
    boxes = [(0, 0, MENU_SPLIT, MENU_H)]
    rest = count - 1
    for n in range(rest):
        y = n * MENU_H // rest
        boxes.append((MENU_SPLIT, y, MENU_W - MENU_SPLIT, (n + 1) * MENU_H // rest - y))
    return boxes


def menu_payload(c, stage):
    buttons = menu_definitions(c)[stage]
    areas = [{"bounds": {"x": x, "y": y, "width": w, "height": h}, "action": action}
             for (x, y, w, h), (_, action) in zip(menu_boxes(len(buttons)), buttons)]
    label = "公開前" if stage == "before" else "公開中"
    return {
        "size": {"width": MENU_W, "height": MENU_H},
        "selected": False,
        "name": f"[{c.get('product_name', '')}] {label}",
        "chatBarText": "メニュー",
        "areas": areas,
    }


def find_font(explicit=None):
    candidates = [explicit] if explicit else [
        r"C:\Windows\Fonts\NotoSansJP-VF.ttf",
        r"C:\Windows\Fonts\YuGothB.ttc",
        r"C:\Windows\Fonts\meiryob.ttc",
        "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    ]
    for p in candidates:
        if p and Path(p).is_file():
            return p
    raise HarnessError("日本語の文字の形(フォント)が見つかりません。--font で場所を指定してください")


KATAKANA = re.compile(r"[ァ-ヶー]")
# 行の頭に置かない文字
NOT_AT_LINE_START = "んンぁぃぅぇぉっゃゅょァィゥェォッャュョー、。，．）)」』】・！？!?%％"


def split_two_lines(value, measure, width):
    """2行に分ける。幅に収まる分け方のうち、長さがそろうもの。収まらなければ末尾を … にする。"""
    for end in range(len(value), 1, -1):
        shown = value if end == len(value) else value[:end] + "…"
        pairs = []
        for i in range(1, len(shown)):
            first, second = shown[:i].rstrip(), shown[i:].lstrip()
            if not first or not second or second[0] in NOT_AT_LINE_START:
                continue
            if shown[i - 1].isascii() and shown[i - 1].isalnum() and shown[i].isascii() and shown[i].isalnum():
                continue  # 英単語や数字の途中では切らない
            if measure(first) <= width and measure(second) <= width:
                # カタカナの言葉の途中で切るのは、他に分け方がない時だけ
                inside = bool(KATAKANA.match(shown[i - 1]) and KATAKANA.match(shown[i]))
                pairs.append((inside, abs(measure(first) - measure(second)), [first, second]))
        if pairs:
            return min(pairs)[2]
    return [value]


def draw_menu(c, stage, path, font_path, photo=None):
    """左に商品写真(無ければ商品名)と一番のボタン、右に残りのボタン。知らせることがあれば返す。"""
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps
    except ImportError:
        raise HarnessError("画像を作る部品がありません。 python -m pip install pillow を実行してください")
    style = load_menu_style()
    ink, white, rule = "#16181B", "#FFFFFF", "#D5D7DA"
    accent, dark = style["accent_color"], style["dark_color"]
    on_accent, on_dark = text_color_on(accent), text_color_on(dark)
    band, split = 280, MENU_SPLIT
    top, cy = MENU_H - band, MENU_H - band // 2
    img = Image.new("RGB", (MENU_W, MENU_H), white)

    def font(size, weight):
        f = ImageFont.truetype(font_path, size)
        try:
            f.set_variation_by_name(weight)
        except (OSError, ValueError, AttributeError):
            pass  # 太さを選べない書体はそのまま使う
        return f

    def text(x, y, value, size, fill, width, weight="Bold", smallest=44):
        """幅に収まらないときは smallest まで小さくし、それでも長ければ2行にする。"""
        f = font(size, weight)
        while size > smallest and d.textlength(value, font=f) > width:
            size -= 4
            f = font(size, weight)
        lines = [value]
        if d.textlength(value, font=f) > width:
            lines = split_two_lines(value, lambda v: d.textlength(v, font=f), width)
        step = size * 1.3
        for n, part in enumerate(lines):
            d.text((x, y + (n - (len(lines) - 1) / 2) * step), part, font=f, fill=fill, anchor="lm")
        return lines[-1].endswith("…") and not value.endswith("…")

    def line(points, fill, width=14):
        d.line(points, fill=fill, width=width, joint="curve")

    def icon(kind, x, y, r, fill):
        if kind == "signup":
            d.ellipse([x - r * .38, y - r * .9, x + r * .22, y - r * .3], outline=fill, width=14)
            d.arc([x - r * .75, y - r * .12, x + r * .6, y + r * 1.2], 180, 360, fill=fill, width=14)
            line([(x + r * .72, y - r * .62), (x + r * .72, y - r * .02)], fill)
            line([(x + r * .42, y - r * .32), (x + r * 1.02, y - r * .32)], fill)
        elif kind == "product":
            corners = [(x, y - r), (x + r * .9, y - r * .5), (x + r * .9, y + r * .5), (x, y + r),
                       (x - r * .9, y + r * .5), (x - r * .9, y - r * .5)]
            line(corners + corners[:2], fill)
            line([corners[5], (x, y), corners[1]], fill)
            line([(x, y), corners[3]], fill)
        elif kind == "instagram":
            d.rounded_rectangle([x - r * .85, y - r * .85, x + r * .85, y + r * .85], r * .45, outline=fill, width=14)
            d.ellipse([x - r * .4, y - r * .4, x + r * .4, y + r * .4], outline=fill, width=14)
            d.ellipse([x + r * .42, y - r * .62, x + r * .62, y - r * .42], fill=fill)
        else:  # 特定のサービスに見えない地球の形
            d.ellipse([x - r * .9, y - r * .9, x + r * .9, y + r * .9], outline=fill, width=14)
            d.ellipse([x - r * .4, y - r * .9, x + r * .4, y + r * .9], outline=fill, width=14)
            line([(x - r * .9, y), (x + r * .9, y)], fill)

    d = ImageDraw.Draw(img)
    notices = []
    launch = launch_datetime(c)
    # 画像の中のかっこは、全角にそろえる
    day = jp_date(launch).replace("(", "（").replace(")", "）")
    sub = f"{day}{jp_time(launch)} 公開" if stage == "before" else "公開しました"
    if photo:
        strip = 130  # 写真があっても公開日は消さない
        try:
            with Image.open(photo) as source:
                picture = ImageOps.fit(ImageOps.exif_transpose(source).convert("RGB"), (split, top - strip))
        except OSError:
            raise HarnessError(f"menu_photo の画像が開けません: {photo}")
        img.paste(picture, (0, 0))
        d.rectangle([0, top - strip, split, top], fill=dark)
        text(110, top - strip // 2, sub, 68, on_dark, split - 220, "Medium")
    else:
        d.rectangle([0, 0, split, top], fill=dark)
        # 商品名は小さくしすぎず、長ければ2行にする
        title = str(c.get("menu_title") or c.get("product_name") or "")
        if text(110, 215, title, 128, on_dark, split - 220, smallest=84):
            notices.append("メニューの商品名が入りきらず、途中で切れています。"
                           'campaign.json の "menu_title" に短い名前を書いてください')
        text(110, 420, sub, 76, on_dark, split - 220, "Medium")

    buttons = menu_definitions(c)[stage]
    d.rectangle([0, top, split, MENU_H], fill=accent)
    icon("signup" if stage == "before" else "product", 190, cy, 92, on_accent)
    text(350, cy - 50, buttons[0][0], 108, on_accent, split - 560)
    text(354, cy + 62, menu_notes(c)[stage], 68, on_accent, split - 560, "Medium")
    ax = split - 110
    line([(ax - 55, cy - 52), (ax, cy), (ax - 55, cy + 52)], on_accent)

    sns_icon = "instagram" if sns_name(c).lower() == "instagram" else "web"
    kinds = ["product", sns_icon] if stage == "before" else [sns_icon]
    for kind, (x, y, w, h), (label, _) in zip(kinds, menu_boxes(len(buttons))[1:], buttons[1:]):
        # 右のボタンが1つだけの時は大きくする
        alone = len(buttons) == 2
        icon(kind, x + 180, y + h // 2, 104 if alone else 86, ink)
        text(x + 310, y + h // 2, label, 84 if alone else 70, ink, w - 340, smallest=62)
        if y:
            line([(x, y), (MENU_W, y)], rule, 6)
    line([(split, 0), (split, MENU_H)], rule, 6)

    img.save(path, optimize=True)
    if Path(path).stat().st_size > MAX_IMAGE_BYTES:
        # 写真で大きくなった時は色の数を減らして 1MB 以下にする
        img.quantize(colors=256).save(path, optimize=True)
    return notices


def clock_time(c, key, default):
    value = str(c.get(key) or default).strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
        raise HarnessError(f'{key} は "{default}" の形にしてください')
    return value


def scenario_time(c):
    """シナリオの2通目以降を送る時刻。"""
    return clock_time(c, "scenario_time", "19:00")


def broadcast_time(c):
    """日付で送る文の、送る時刻の目安。シナリオと同じ日に重なっても、時刻が離れるようにする。"""
    return clock_time(c, "broadcast_time", "12:00")


def warnings_for(c, messages, today=None):
    """止めはしないが、確かめてほしいこと。"""
    today = today or datetime.now()
    found = []
    samples = [k for k in ("signup_url", "teaser_url", "project_url", "sns_url")
               if "example.com" in str(c.get(k) or "")]
    if samples:
        found.append("見本の仮の URL が残っています: " + ", ".join(samples))
    if launch_datetime(c) < today:
        found.append("公開の日時が過ぎています。launch_at を確かめてください")
    else:
        past = [m["title"] for m in messages if m["when"] is not None and m["when"].date() < today.date()]
        if past:
            found.append("送る日が過ぎている文があります: " + "、".join(past))
    return found


def launch_day_tasks(c, manual):
    """公開した日に、利用者が管理画面でやること。plan.md と登録後の表示に使う。"""
    titles = "」「".join(m["title"] for m in manual)
    return [
        "- L Harness の「シナリオ配信」でシナリオを開き、1通目(あいさつ)の「編集」で「テンプレートを使う」を選び、"
        f"テンプレート「{titles}」を選んで「更新」を押す。公開後に友だち追加した人に「準備しています」と届かないようにするため",
        "- シナリオは止めない(止めると、途中の人への配信も止まります)",
        "- 「リッチメニュー」を「公開中」の方に切り替える",
        "- 商品を紹介するページ(teaser_url)の上の方に、プロジェクトページへのリンクを足す。"
        "登録2日後・10日後・14日後の文はこのページを案内するので、公開後に登録した人が申し込むページへ進めるようにするため",
    ]


def describe_images(info):
    """日程表に出す、画像の付け方の説明。"""
    text = "付ける(" + "、".join(p.name for p in info["paths"]) + ")"
    if len(info["paths"]) > 1:
        text += "。横にめくる"
    if any(x is not None for x in info["links"]):
        shown = ["なし" if x is None else (x.replace("|", "%7C") or "(未記入)") for x in info["links"]]
        if len(set(shown)) == 1:
            shown = shown[:1]
        text += "。押すと開く: " + "、".join(shown)
    return text


def render_image_section(messages, images):
    """どの通に画像を付けるか。付けない通も、付けると良さそうなら案内する。"""
    lines = ["", "## 通に付ける画像(文のあとに、画像を1通足します)", "",
             "| 通 | 画像 | おすすめ |", "|---|---|---|"]
    for m in [x for x in messages if not x["manual"]]:
        info = images.get(m["title"])
        if not info:
            state = "付けない"
        elif info["status"] == "付ける":
            state = describe_images(info)
        else:
            state = "画像待ち(文だけで送る)"
        hint = IMAGE_SUGGESTIONS.get(m["title"], "")
        lines.append(f"| {m['title']} | {state} | {hint} |")
    lines += ["", "- 付けるには campaign.json の message_images に、通の名前と画像のファイル名を書きます。"
                  "画像がまだなければ \"待ち\" と書きます",
              "- 押すとページが開く画像、横にめくる複数の画像(5枚まで)にもできます(書き方は README)",
              "- 画像ができたら、ファイル名に書き換えて、plan と register をやり直します"]
    return lines


# ---------- LINE の通数と一斉配信のリンク ----------

LINE_FREE_MESSAGES = 200      # LINE公式アカウント 無料プランの月の通数(2026年12月に公式の料金ページで確認)
LINE_LIGHT_MESSAGES = 5000    # 月5,000円(税別)のプランの月の通数


def messages_per_friend(messages, images):
    """友だち1人に送る通数。画像は別の1通として数える。あいさつは返信として数えられないことがあるが、多めに数える。"""
    count = 0
    for m in messages:
        if m["manual"]:
            continue
        count += 1
        if (images or {}).get(m["title"], {}).get("status") == "付ける":
            count += 1
    return count


def render_line_notes_section(messages, images):
    per_friend = messages_per_friend(messages, images)
    if per_friend == 0:
        return []
    lines = ["", "## LINE公式アカウントの通数(月の上限)", "",
             f"- 友だち1人に送る通数は最大{per_friend}通です(画像は1通と数えます。あいさつは返信として送られれば数えられない場合がありますが、多めに数えています)",
             f"- 全員に全部が同じ月に届くと仮定すると、無料プラン(月{LINE_FREE_MESSAGES}通)では約{LINE_FREE_MESSAGES // per_friend}人分、"
             f"月5,000円のプラン(月{LINE_LIGHT_MESSAGES:,}通)では約{LINE_LIGHT_MESSAGES // per_friend}人分で上限です(目安)",
             "- 上限を超えると、残りの配信はエラーになって届きません。友だちを集める前に、プランと人数を確かめてください",
             "- 料金と通数は変わることがあります。送る前に LINE 公式の料金ページ https://www.lycbiz.com/jp/service/line-official-account/plan/ を見てください",
             "", "## 一斉配信のリンク(友だちが500人を超えるとき)", "",
             "- L Harness は、日付で送る文(一斉配信)の宛先が500人を超えると、文の途中に目に見えない文字を1つ入れる作りです"
             "(2026年12月に公開されているプログラムで確認しました。実際の送信では確かめていません)",
             "- 入る場所によっては、文の中のリンクが開けなくなる恐れがあります。500人を超えそうなら、リンクは「押すと開く画像」"
             "(message_images の link)にも付けておき、送ったあとに、別の端末でもリンクが開けるか確かめてください"]
    return lines


# ---------- SNS の投稿予定 ----------

# 公開前に順に使う話題と、同じ材料を使う LINE の通(key)。None は LINE に対応する通がない話題
SNS_TOPICS = (
    ("使っている場面の写真", None),
    ("困る場面と悩み", "day1"),
    ("特徴と、それで何ができるか", "day2"),
    ("作った理由", "day3"),
    ("開発の裏側", "day7"),
    ("制作の様子", "day10"),
    ("買う前によく聞かれること", "day4"),
)
SNS_AFTER_TOPICS = ("使い方の紹介", "いただいた質問への答え")
# 公開の何日前に、どの告知を出すか。投稿予定の曜日でなくても出す
SNS_NOTICES = {7: "公開まであと1週間の告知", 3: "公開日時の告知", 1: "明日公開の告知", 0: "公開の告知"}
SNS_START_DAYS = 14   # 公開の何日前から(広告を出し始める日と同じ)
SNS_AFTER_DAYS = 7    # 公開の何日後まで


def sns_days(c):
    """SNS に投稿する曜日。空欄は火・金・日。"""
    value = str(c.get("sns_days") or "").strip() or "火,金,日"
    days = [x for x in re.split(r"[,、・\s]+", value) if x]
    if not days or any(x not in WEEKDAYS for x in days):
        raise HarnessError('sns_days は "火,金,日" のように、曜日の1文字をカンマで区切って書いてください')
    return {WEEKDAYS.index(x) for x in days}


def sns_schedule(c, messages):
    """公開前後の SNS の投稿予定。日付・話題・同じ材料の LINE の通 を返す(本文は作らない)。"""
    launch = launch_datetime(c).date()
    weekdays = sns_days(c)
    titles = {m["key"]: m["title"] for m in messages if not m["manual"]}
    # 材料が空欄で作らなかった通(開発の裏側など)の話題は使わない
    topics = [(name, titles.get(key, "")) for name, key in SNS_TOPICS if key is None or key in titles]
    rows, before, after = [], 0, 0
    for offset in range(-SNS_START_DAYS, SNS_AFTER_DAYS + 1):
        day = launch + timedelta(days=offset)
        if -offset in SNS_NOTICES:
            # 告知の日は、販売の話だけの投稿にする(気持ちを伝える投稿と混ぜない)
            line = titles.get({0: "open"}.get(-offset, f"d{-offset}"), "")
            rows.append((day, SNS_NOTICES[-offset], line))
        elif day.weekday() in weekdays:
            if offset < 0:
                name, line = topics[before % len(topics)]
                before += 1
            else:
                name, line = SNS_AFTER_TOPICS[after % len(SNS_AFTER_TOPICS)], ""
                after += 1
            rows.append((day, name, line))
    return rows


def render_sns_section(c, messages):
    lines = ["", "## SNS の投稿予定(本文は作りません)", "",
             "| 日付 | 話題 | 同じ材料を使う LINE の通 |", "|---|---|---|"]
    for day, name, line in sns_schedule(c, messages):
        lines.append(f"| {jp_date(day)} | {name} | {line} |")
    lines += ["", "- 公開前の投稿の行き先は、LINE の友だち追加だけにします(行き先が多いと迷って登録されにくい)",
              "- 気持ちを伝える投稿に、割引などの販売の話を混ぜません。販売の話は告知の日の投稿で伝えます",
              "- 投稿する曜日は campaign.json の sns_days で変えられます(空欄は火・金・日)",
              "- 投稿はご自身で、各 SNS の予約投稿の機能を使って入れてください"]
    return lines


def render_plan(c, messages, targets, skipped=(), images=None):
    launch = launch_datetime(c)
    lines = [f"# {c.get('product_name', '')} 事前集客の準備", "",
             f"公開: {launch.year}年{jp_date(launch)} {jp_time(launch)}", ""]
    warnings = warnings_for(c, messages)
    if warnings:
        lines += ["## 確かめてください", ""] + [f"- {w}" for w in warnings] + [""]
    missing = missing_fields(c)
    if missing:
        lines += ["## まだ決まっていないこと(決まるまで登録できません)", ""] + [f"- {m}" for m in missing] + [""]
    lines += ["## 日程", "", "| いつ(送る時刻の目安) | やること |", "|---|---|",
              f"| {jp_date(launch - timedelta(days=14))}ごろ | 広告を出し始める |"]
    for m in [x for x in messages if x["when"] is not None and not x["manual"]]:
        time = jp_time(m["when"]) if m["key"] in ("soon", "open") else broadcast_time(c)
        lines.append(f"| {jp_date(m['when'])} {time} | {m['title']} |")
    lines += ["", "## 登録した人に順に届くもの(シナリオ)", "", "| いつ | 内容 |", "|---|---|"]
    for m in [x for x in messages if x["day"] is not None and not x["manual"]]:
        when = "登録した直後" if m["day"] == 0 else f"{m['day']}日後の{scenario_time(c)}"
        lines.append(f"| {when} | {m['title']} |")
    manual = [x for x in messages if x["manual"]]
    lines += render_sns_section(c, messages)
    lines += render_image_section(messages, images or {})
    lines += render_line_notes_section(messages, images or {})
    if manual:
        lines += ["", f"## 公開した日({jp_date(launch)})にやること", ""] + launch_day_tasks(c, manual)
    if skipped:
        lines += ["", "## 項目が空欄なので、作っていない通", ""] + [f"- {t}" for t in skipped]
    lines += ["", "## 画面下のメニュー(押すと開くページ)", "", "| いつ | ボタン | 開くページ |", "|---|---|---|"]
    for stage, label in (("before", "公開前"), ("after", "公開中")):
        for button, action in menu_definitions(c)[stage]:
            lines.append(f"| {label} | {button} | {action['uri'] or '(未記入)'} |")
    if not targets:
        lines += ["", "## 必要な登録数(見積もり)", "",
                  "- 目標金額(goal_amount)か平均支援額(avg_amount)が未定なので、出していません"]
    if targets:
        lines += ["", "## 必要な登録数(見積もり)", "",
                  f"- 自力で作る額: {targets['self_amount']:,}円",
                  f"- 必要な支援者: {targets['supporters']:,}人",
                  f"- 必要な LINE 登録: {targets['friends']:,}人"]
        if targets["ad_cost"] is not None:
            lines.append(f"- 広告費の目安: {targets['ad_cost']:,}円")
    lines += ["", "## 文の下書き(送る前に読み直してください)", ""]
    for m in messages:
        lines += [f"### {m['title']}", "```", m["text"], "```", ""]
    return "\n".join(lines)


def cmd_plan(args):
    c = load_campaign(args.campaign)
    skipped = []
    messages = build_messages(c, skipped)
    images = message_images(c, args.campaign, messages)
    targets = calc_targets(c)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.md").write_text(render_plan(c, messages, targets, skipped, images), encoding="utf-8")
    font = find_font(args.font)
    photo = photo_path(c, args.campaign)
    notices = []
    for stage in menu_definitions(c):
        notices += draw_menu(c, stage, out / f"richmenu-{stage}.png", font, photo)
    print(f"作りました: {out / 'plan.md'} と メニュー画像2枚")
    for notice in warnings_for(c, messages) + sorted(set(notices)):
        print("確かめてください: " + notice)
    if skipped:
        print("項目が空欄なので、作っていない通: " + "、".join(skipped))
    waiting = [t for t, v in images.items() if v["status"] == "待ち"]
    if waiting:
        print("画像待ちの通(文だけで送ります): " + "、".join(waiting))
    manual = [m for m in messages if m["manual"]]
    if manual:
        print(f"公開した日({jp_date(launch_datetime(c))})にやること(out/plan.md にもあります):")
        print("\n".join(launch_day_tasks(c, manual)))
    missing = missing_fields(c)
    if missing:
        print("未記入: " + " / ".join(missing))


# ---------- 登録 ----------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """別の場所へ転送されると鍵も一緒に送られるため、転送は追わない。"""

    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, url, api_key):
        parsed = urllib.parse.urlparse(url)
        local = parsed.hostname in ("127.0.0.1", "localhost")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
            raise HarnessError("接続先は https:// で始まるURLにしてください")
        self.base = url.rstrip("/")
        self._key = api_key
        self._opener = urllib.request.build_opener(_NoRedirect)

    def call(self, method, path, body=None, raw=None, content_type="image/png"):
        if not any(method == m and re.fullmatch(p, path) for m, p in ALLOWED):
            raise HarnessError(f"このハーネスが呼べない操作です: {method} {path}")
        # 値が空でも、項目があるだけで断る
        if method == "POST" and path == "/api/broadcasts" and "scheduledAt" in (body or {}):
            raise HarnessError("日時の指定は予約になるため、このハーネスでは扱いません")
        # シナリオは止めた状態でしか作らない
        if method == "POST" and path == "/api/scenarios" and (body or {}).get("isActive") is not False:
            raise HarnessError("動いた状態のシナリオは作れません。このハーネスでは扱いません")
        # 利用者の鍵は表示しない。失敗時も状態の番号だけを出す
        headers = {"Authorization": f"Bearer {self._key}", "User-Agent": "prelaunch-harness"}
        data = None
        if raw is not None:
            data, headers["Content-Type"] = raw, content_type
        elif body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode("utf-8"), "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=30) as res:
                payload = json.loads(res.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            raise HarnessError(f"{method} {path} が失敗しました(状態 {e.code})", status=e.code)
        except (urllib.error.URLError, TimeoutError, OSError):
            raise HarnessError(f"{method} {path} で接続できませんでした")
        except ValueError:
            raise HarnessError(f"{method} {path} の返事を読めませんでした。接続先のURLを確かめてください")
        if not payload.get("success"):
            raise HarnessError(f"{method} {path} が成功になりませんでした")
        return payload.get("data")


def load_connection(path):
    # 中身には鍵があるので、どの失敗でも中身は表示しない
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        url, key = str(data["url"]).strip(), str(data["api_key"]).strip()
    except FileNotFoundError:
        raise HarnessError(f"接続の設定がありません: {path} (README の「接続の設定」を見てください)")
    except OSError:
        raise HarnessError("接続の設定ファイルを開けません。ファイルの権限を確かめてください")
    except ValueError:
        raise HarnessError("接続の設定の書き方に誤りがあります。README の見本と同じ形にしてください")
    except (KeyError, TypeError):
        raise HarnessError("接続の設定に url と api_key の両方を書いてください")
    if not url or not key:
        raise HarnessError("接続の設定の url か api_key が空です")
    return url, key


def registration_items(c, campaign_file=None):
    """L Harness に作るもの。同じ名前があれば作り直さない。"""
    name = c["product_name"]
    messages = build_messages(c)
    images = message_images(c, campaign_file, messages)
    picture = lambda title: images[title] if images.get(title, {}).get("status") == "付ける" else None
    items = []
    for source in ("広告", "SNS", "協力者"):
        items.append({"kind": "tag", "name": f"{name}:{source}"})
    steps = [{"day": m["day"], "title": m["title"], "text": m["text"], "image": picture(m["title"])}
             for m in messages if m["day"] is not None]
    # 手動で使う文は、テンプレートとして登録だけする(L Harness の画面で選んで使う)
    for m in messages:
        if m["manual"]:
            items.append({"kind": "template", "name": f"[{name}] {m['title']}", "text": m["text"]})
    if steps:
        items.append({"kind": "scenario", "name": f"[{name}] 事前集客シナリオ", "time": scenario_time(c),
                      "steps": steps})
    for m in [x for x in messages if x["when"] is not None]:
        items.append({"kind": "broadcast", "name": f"[{name}] {m['title']}", "text": m["text"]})
        if picture(m["title"]):
            # 画像は、文の下書きのすぐ後に送る別の下書きにする(送る時は2つを続けて送る)
            items.append({"kind": "broadcast", "name": f"[{name}] {m['title']}(画像)",
                          "image": picture(m["title"])})
    for stage in ("before", "after"):
        payload = menu_payload(c, stage)
        items.append({"kind": "menu", "name": payload["name"], "payload": payload, "stage": stage})
    return items


KINDS = {
    "tag": ("タグ", "/api/tags", "name"),
    "template": ("テンプレート", "/api/templates", "name"),
    "scenario": ("シナリオ(止めた状態)", "/api/scenarios", "name"),
    "broadcast": ("配信の下書き(日時なし)", "/api/broadcasts", "title"),
    "menu": ("画面下のメニュー(全員には出さない)", "/api/rich-menus", "name"),
}


def find_account_id(client, channel_id=None):
    """使う LINE アカウントを1つに決めて、L Harness 内の番号を返す。

    管理画面は選んでいるアカウントの配信だけを表示するので、番号を付けて登録する。
    返事には鍵が含まれることがあるため、名前と Channel ID 以外は表示しない。
    """
    # 無効にしたアカウントは数えない
    rows = [r for r in client.call("GET", "/api/line-accounts") or [] if r.get("isActive") is not False]
    if channel_id:
        rows = [r for r in rows if str(r.get("channelId")) == channel_id]
        if not rows:
            raise HarnessError(f"有効な LINE アカウントに Channel ID {channel_id} がありません。"
                               "管理画面の「LINEアカウント」で番号と「有効」を確かめてください")
    if len(rows) > 1:
        listed = "、".join(f"{r.get('name')}({r.get('channelId')})" for r in rows)
        raise HarnessError(f"LINE アカウントが複数あります。使う方を --channel-id 番号 で指定してください: {listed}")
    if not rows:
        # どこに入るか分からないまま、全員向けの下書きを作らない
        raise HarnessError("有効な LINE アカウントがありません。L Harness の「LINEアカウント」で追加するか、"
                           "「有効」にしてください")
    # basicId は L Harness が LINE に問い合わせて取る値。空なら、保存した番号や鍵で LINE を呼べていない
    if "basicId" in rows[0] and not rows[0]["basicId"]:
        raise HarnessError(
            "L Harness が LINE の公式アカウントの情報を読めていません。このままでは配信できないので、"
            f"何も登録せずに止めました(入っている Channel ID: {rows[0].get('channelId')})。\n"
            "- この番号が LINE Developers の「Messaging API」のチャネルのものか確かめてください。"
            "「LINEログイン」の番号を入れる間違いがよくあります\n"
            "- 番号は後から変えられません。正しい番号でアカウントを追加し直し、古い方の「有効」を切ります\n"
            "- 番号が合っていれば、アクセストークンを貼り直すか、少し待ってからやり直してください")
    if not rows[0].get("id"):
        raise HarnessError("L Harness の返事に LINE アカウントの番号がありません。何も登録せずに止めました")
    return rows[0]["id"]


def register(client, items, images, report=print, channel_id=None):
    """権限が足りない操作は飛ばして最後まで進め、できなかったものを返す。

    鍵の種類によって、配信の下書き(送信の権限が必要)やメニュー(持ち主かスタッフの鍵が必要)は
    断られる。下書きが作れないときは、同じ文をテンプレートとして残す。
    """
    try:
        account_id, account_known = find_account_id(client, channel_id), True
    except HarnessError as e:
        if e.status != 403:
            raise
        if channel_id:
            raise HarnessError("この鍵では LINE アカウントの情報を読めないため、--channel-id を確かめられません。"
                               "何も登録せずに止めました")
        account_id, account_known = None, False  # 分からなければ下書きは作らずテンプレートにする
    # メニューは、アカウントを指定しないと複数ある環境で断られる
    menu_query = "?accountId=" + urllib.parse.quote(account_id, safe="") if account_id else ""
    step_counts = {}
    incomplete = []
    existing = {}
    menu_error = ""  # メニューだけは LINE 側の都合で一覧が取れないことがある
    for kind, (_, path, field) in KINDS.items():
        if not account_known and kind in ("scenario", "broadcast", "menu"):
            existing[kind] = None  # アカウントごとの物は、どれか分からなければ作らない
            continue
        try:
            rows = client.call("GET", path + (menu_query if kind == "menu" else "")) or []
            if kind in ("broadcast", "scenario") and account_id:
                # 番号の無い下書きは管理画面に出ないので、あるとは数えない
                rows = [row for row in rows if row.get("lineAccountId") == account_id]
            existing[kind] = {row.get(field) for row in rows}
            if kind == "scenario":
                step_counts = {row.get(field): row.get("stepCount") for row in rows}
        except HarnessError as e:
            if kind == "menu" and e.status and e.status >= 500:
                menu_error = str(e)  # 配信の下書きなどは止めずに進める
            elif e.status != 403:
                raise
            existing[kind] = None
    skipped = []

    def create(kind, name, item, quiet=False):
        # quiet: 代わりにテンプレートで作る時は、呼んだ側が「テンプレートにしました」と1行で知らせるので、
        # ここでは「作りました」を出さない(同じ物が2回できたように読めるため)
        label, path, _ = KINDS[kind]
        if existing[kind] is None:
            return False
        if name in existing[kind]:
            count = step_counts.get(name) if kind == "scenario" else None
            total = step_total(item) if kind == "scenario" else 0
            if count is not None and count > total:
                # 画像を外した後などで、管理画面の通のほうが多い。直したい時に気づけるよう知らせるが、止めはしない
                report(f"あるので飛ばします。ただし管理画面の通({count}通)が、今回の登録内容({total}通)より多いです。"
                       f"画像を外した時などは、管理画面で消してから登録し直してください: {name}")
            elif count is not None and count < total:
                # 前の登録が途中で失敗した状態。黙って飛ばさない
                report(f"文が足りないシナリオがあります({count}/{total}通)。"
                       f"管理画面で消してから、もう一度実行してください: {name}")
                incomplete.append(dict(item, incomplete=True))
            else:
                report(f"あるので飛ばします: {label} {name}")
            return True
        try:
            if kind == "tag":
                client.call("POST", path, {"name": name})
            elif kind == "template":
                client.call("POST", path, {"name": name, "messageType": "text", "messageContent": item["text"]})
            elif kind == "scenario":
                create_scenario(client, item, account_id)
            elif kind == "broadcast":
                body = {"title": name, "messageType": "text",
                        "messageContent": item.get("text", ""), "targetType": "all"}
                if item.get("image"):
                    body["messageType"], body["messageContent"] = image_message(client, item["image"])
                if account_id:
                    body["lineAccountId"] = account_id
                made = client.call("POST", path, body) or {}
                # 下書きだと確かめられた時だけ先へ進む
                if made.get("status") != "draft" or made.get("scheduledAt") is not None:
                    raise HarnessError(f"配信「{name}」が下書きだと確かめられませんでした。すぐに管理画面の"
                                       "「一斉配信」で確かめて、予約を止めるか削除してください")
            else:
                create_menu(client, path, name, item["payload"], images[item["stage"]], menu_query)
        except HarnessError as e:
            if e.status != 403:
                raise
            existing[kind] = None
            return False
        if not quiet:
            report(f"作りました: {label} {name}")
        return True

    for item in items:
        kind, name = item["kind"], item["name"]
        if create(kind, name, item):
            continue
        if kind == "broadcast" and not item.get("image") and create("template", name, item, quiet=True):
            report(f"配信の下書きを作る権限がないので、テンプレートにしました: {name}")
            continue
        if kind == "scenario" and any(s.get("image") for s in item["steps"]):
            # テンプレートには画像を残せない。画像を黙って落として「できた」と言わない
            skipped.append(item)
            report(f"シナリオを作る権限がなく、画像付きの通があるので、テンプレートにせず作れませんでした: {name}")
            continue
        if kind == "scenario":
            saved = [create("template", f"[{name}] {s['title']}", s, quiet=True) for s in item["steps"]]
            if all(saved):
                report(f"シナリオを作る権限がないので、テンプレートにしました: {name}")
                continue
        skipped.append(item)
        reason = "L Harness 側のエラーで" if kind == "menu" and menu_error else "権限がないので"
        if not account_known and kind == "menu":
            reason = "どの LINE アカウントか分からないので"
        report(f"{reason}作れませんでした: {KINDS[kind][0]} {name}")
    if menu_error:
        report(f"メニューの一覧が取れませんでした: {menu_error}")
    return skipped + incomplete


def create_scenario(client, item, account_id):
    """友だち追加で始まるシナリオを、止めた状態で作る。動かすのは人が管理画面で行う。"""
    body = {"name": item["name"], "triggerType": "friend_add", "isActive": False,
            "deliveryMode": "absolute_time"}
    if account_id:
        body["lineAccountId"] = account_id
    scenario_id = (client.call("POST", "/api/scenarios", body) or {}).get("id", "")
    if not scenario_id:
        raise HarnessError("シナリオの番号が返りませんでした。管理画面で確かめて消してから再実行してください")
    # 文を入れる前に、本当に止まっているかを確かめる
    if (client.call("GET", f"/api/scenarios/{scenario_id}") or {}).get("isActive") is not False:
        raise HarnessError(f"シナリオ「{item['name']}」が止まった状態になっていません。"
                           "管理画面で止めるか消してください。文は入れていません")
    order = 0
    for step in item["steps"]:
        # 0日目の 00:00 は過ぎた時刻になるので、登録直後に送られる
        delivery = "00:00" if step["day"] == 0 else item["time"]
        order += 1
        client.call("POST", f"/api/scenarios/{scenario_id}/steps", {
            "stepOrder": order, "offsetDays": step["day"], "deliveryTime": delivery,
            "messageType": "text", "messageContent": step["text"]})
        if step.get("image"):
            # 文の次に、同じ日・同じ時刻で画像を1通足す
            order += 1
            kind, content = image_message(client, step["image"])
            client.call("POST", f"/api/scenarios/{scenario_id}/steps", {
                "stepOrder": order, "offsetDays": step["day"], "deliveryTime": delivery,
                "messageType": kind, "messageContent": content})


def step_total(item):
    """シナリオに入る通の数(画像は1通として数える)。"""
    return sum(2 if s.get("image") else 1 for s in item["steps"])


def upload_image(client, path, max_side=None):
    """画像を L Harness に上げて、URL を返す。max_side より大きい画像は縮めた写しを上げる。"""
    path = Path(path)
    data = path.read_bytes()
    if max_side:
        picture = open_picture(path)
        if max(picture.size) > max_side:
            kind = "PNG" if path.suffix.lower() == ".png" else "JPEG"
            picture.thumbnail((max_side, max_side))
            buffer = io.BytesIO()
            picture.save(buffer, kind)
            data = buffer.getvalue()
    uploaded = client.call("POST", "/api/images", raw=data, content_type=IMAGE_TYPES[path.suffix.lower()]) or {}
    url = uploaded.get("url")
    if not url or not is_https_url(url):
        raise HarnessError(f"画像「{path.name}」を上げたあと、URL が返りませんでした。管理画面で確かめてください")
    return url


def image_message(client, image):
    """画像の1通の (種類, 中身の JSON)。押せる画像と横にめくる画像は、LINE の flex という形で作る。"""
    if "ratio" not in image:
        url = upload_image(client, image["path"])
        return "image", json.dumps({"originalContentUrl": url, "previewImageUrl": url})
    bubbles = []
    for path, link in zip(image["paths"], image["links"]):
        hero = {"type": "image", "url": upload_image(client, path, FLEX_IMAGE_SIDE), "size": "full",
                "aspectRatio": image["ratio"], "aspectMode": "fit"}
        if link:
            hero["action"] = {"type": "uri", "label": "開く", "uri": link}
        bubbles.append({"type": "bubble", "size": "giga", "hero": hero})
    content = bubbles[0] if len(bubbles) == 1 else {"type": "carousel", "contents": bubbles}
    return "flex", json.dumps(content, ensure_ascii=False)


def create_menu(client, path, name, payload, image, query=""):
    menu_id = (client.call("POST", path + query, payload) or {}).get("richMenuId", "")
    if not menu_id:
        raise HarnessError(f"メニュー「{name}」の番号が返りませんでした。"
                           "作られた可能性があるので、管理画面で確かめて消してから再実行してください")
    try:
        client.call("POST", f"{path}/{menu_id}/image{query}", raw=image)
    except HarnessError as e:
        raise HarnessError(f"{e}。画像の無いメニュー「{name}」が残るので、管理画面で消してから再実行してください")


def announce_launch_day(c):
    """登録の後に、公開した日にやることをもう一度知らせる。"""
    manual = [m for m in build_messages(c) if m["manual"]]
    if manual:
        print(f"忘れないでください。公開した日({jp_date(launch_datetime(c))})にやること:")
        print("\n".join(launch_day_tasks(c, manual)))


def cmd_register(args):
    c = load_campaign(args.campaign)
    missing = missing_fields(c)
    if missing:
        raise HarnessError("未記入があるので登録しません: " + " / ".join(missing))
    for key in ("signup_url", "teaser_url", "project_url", "sns_url"):
        if not is_https_url(c[key]):
            raise HarnessError(f"{key} は https:// で始まる正しいURLにしてください(空白は入れない)")
    items = registration_items(c, args.campaign)
    images = {}
    photo = photo_path(c, args.campaign)
    message_pictures = []
    for item in items:
        for part in [item] + item.get("steps", []):
            if part.get("image"):
                message_pictures += part["image"]["paths"]
    sources = (Path(args.campaign), photo, TEMPLATE_DIR / "menu.json", TEMPLATE_DIR / "messages.md",
               *message_pictures)
    changed = max(p.stat().st_mtime for p in sources if p and p.is_file())
    # 確かめた plan.md と違う文や画像を登録しない
    for name in ("plan.md", "richmenu-before.png", "richmenu-after.png"):
        path = Path(args.out) / name
        if not path.is_file():
            raise HarnessError("日程表かメニュー画像がありません。先に plan を実行してください")
        if path.stat().st_mtime < changed:
            raise HarnessError("campaign.json・templates・写真を直した後に、plan をしていません。"
                               "もう一度 plan を実行して、out/plan.md を確かめてください")
    for stage in ("before", "after"):
        path = Path(args.out) / f"richmenu-{stage}.png"
        images[stage] = path.read_bytes()
        if len(images[stage]) > MAX_IMAGE_BYTES:
            raise HarnessError(f"{path.name} が大きすぎます(1MB以下にしてください)")
    if not args.apply:
        print("次のものを登録します(まだ何もしていません。実行するには --apply を付けます)")
        for item in items:
            print(f"- {KINDS[item['kind']][0]}: {item['name']}")
        print("メニューのボタンが開くページ:")
        for stage, label in (("before", "公開前"), ("after", "公開中")):
            for button, action in menu_definitions(c)[stage]:
                print(f"- {label} {button}: {action['uri']}")
        for notice in warnings_for(c, build_messages(c)):
            print("確かめてください: " + notice)
        return
    url, key = load_connection(args.connect)
    skipped = register(Client(url, key), items, images, channel_id=args.channel_id)
    announce_launch_day(c)
    unfinished = any(item.get("incomplete") for item in skipped)
    if unfinished:
        print("一部ができていません。上の内容を確かめてください。配信は送っていません。")
    elif skipped:
        print("登録が終わりました。ただし、作れなかったものがあります(上の表示を確かめてください)。配信は送っていません。")
    else:
        print("登録が終わりました。配信は送っていません。管理画面で内容を確かめてください。")
    if any(item["kind"] == "menu" for item in skipped):
        print(f"メニューは管理画面で登録してください。画像は {Path(args.out)} の中の2枚です。")
    return 1 if unfinished else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="クラファン事前集客の下書きを作って L Harness に登録する")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func in (("plan", cmd_plan), ("register", cmd_register)):
        p = sub.add_parser(name)
        p.add_argument("campaign", help="campaign.json の場所")
        p.add_argument("--out", default="out", help="作ったものの置き場")
        p.set_defaults(func=func)
        if name == "plan":
            p.add_argument("--font", help="日本語フォントの場所")
        else:
            p.add_argument("--apply", action="store_true", help="実際に登録する")
            p.add_argument("--connect", default=str(DEFAULT_CONNECT), help="接続の設定ファイル")
            p.add_argument("--channel-id", help="LINE アカウントが複数あるときに、使う方の Channel ID")
    args = parser.parse_args(argv)
    try:
        return args.func(args) or 0
    except HarnessError as e:
        print(f"止めました: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
