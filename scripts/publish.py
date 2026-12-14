"""
配信スクリプト
1. out/episode_YYYYMMDD.mp3 を Vercel Blob にアップロード(REST API, SDK不要)
2. feed/feed.xml (podcast RSS) に新しい<item>を追加して更新・アップロード

Spotifyへは一度だけ Spotify for Podcasters でこのRSSのURLを登録しておけば、
以降はこのスクリプトがfeed.xmlを更新するたびに自動で新エピソードが反映される。

必要な環境変数:
  BLOB_READ_WRITE_TOKEN   Vercelプロジェクトの Storage > Blob で発行するトークン
  PODCAST_TITLE, PODCAST_DESCRIPTION, PODCAST_AUTHOR (任意、未設定ならデフォルト値)
  PODCAST_IMAGE_URL, PODCAST_EMAIL (任意、Spotify登録に必須のカバーアート/オーナーメール)

注意:
  Vercel BlobのアップロードURLは各blobごとに一意のURL(ランダムsuffix付き)が
  返ってくる仕様のため、feed.xmlの<enclosure>にはアップロードAPIのレスポンスに
  含まれる実際のurlをそのまま使う。
  (Vercel Blob REST APIの仕様は変更される可能性があるため、初回実行時にエラーが出たら
   https://vercel.com/docs/vercel-blob の最新のREST API仕様を確認して調整すること)

使い方:
  python scripts/publish.py
"""
import datetime
import json
import os
from pathlib import Path
from email.utils import format_datetime
from xml.etree import ElementTree as ET
from xml.dom import minidom

import requests

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"
FEED_DIR = ROOT / "feed"
FEED_PATH = FEED_DIR / "feed.xml"

BLOB_API_BASE = "https://blob.vercel-storage.com"
BLOB_TOKEN = os.environ["BLOB_READ_WRITE_TOKEN"]

SOURCE_REPO_URL = "https://github.com/shunpedesu/gunma-saitama-radio"

PODCAST_TITLE = os.environ.get("PODCAST_TITLE", "ラジオ・グンマサイタマ")
PODCAST_DESCRIPTION = os.environ.get(
    "PODCAST_DESCRIPTION",
    "群馬・埼玉のローカルネタを、毎朝いちばんにお届けするAIラジオ番組。\n"
    "群馬推しの「からっ風太郎」と埼玉推しの「ねぎ坊主」が、その日の地元ニュースや"
    "あるあるネタ、方言まじりの小話を、ゆるい掛け合いでお送りします。上毛かるた、"
    "温泉、お祭り、道の駅——ニュースにはならない小さな話題こそ、この番組の主役。\n"
    "1話はたったの3〜5分。朝の支度や通勤・通学、家事や作業のおともにどうぞ。"
    "フォローしておくと、毎朝あたらしい放送が自動で届きます。\n\n"
    "制作：チームグンマサイタマゲーム（群馬と埼玉を“遊び場”にするインディーゲームチーム）。\n"
    "台本・音声はすべてAI(Claude + VOICEVOX)が自動生成しています。"
    f"制作の裏側やソースコードはこちら: {SOURCE_REPO_URL}",
)
PODCAST_AUTHOR = os.environ.get("PODCAST_AUTHOR", "チームグンマサイタマゲーム")
# Spotify for Podcasters登録に必須: カバーアート画像URL・オーナーメールアドレス
PODCAST_IMAGE_URL = os.environ.get(
    "PODCAST_IMAGE_URL", "https://5ybxfsckz1vzcfwz.public.blob.vercel-storage.com/cover.png"
)
PODCAST_EMAIL = os.environ.get("PODCAST_EMAIL", "shunuehara888@gmail.com")

# feed.xmlを新規作成する場合・既存ファイルを読み込む場合の両方で
# itunes:プレフィックスのタグを正しくシリアライズできるよう、
# モジュール読み込み時に必ず名前空間を登録しておく
ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ET.register_namespace("itunes", ITUNES_NS)


def upload_to_blob(pathname, file_path, content_type):
    """Vercel Blob REST APIでファイルをアップロードし、公開URLを返す"""
    with open(file_path, "rb") as f:
        data = f.read()
    resp = requests.put(
        f"{BLOB_API_BASE}/{pathname}",
        headers={
            "Authorization": f"Bearer {BLOB_TOKEN}",
            "x-api-version": "7",
            "x-content-type": content_type,
            # 同じファイル名で毎日上書きしたい場合はaddRandomSuffixをfalseにする
            "x-add-random-suffix": "0",
        },
        data=data,
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json()["url"]


def upload_episode(key, episode_path):
    pathname = f"episodes/episode_{key}.mp3"
    return upload_to_blob(pathname, episode_path, "audio/mpeg")


# 日次エピソードの音声の保持日数。これより古い回の音声は Blob から消す(feed.xmlには残す)。
# Vercel Blob(Hobby: 1GB)が埋まらないようにするため(2026-12-14 追加)。
# 特別編(episodes/episode_special-*.mp3)は対象外で、ずっと残す。
RETENTION_DAYS = int(os.environ.get("EPISODE_RETENTION_DAYS", "30"))


def list_episode_blobs():
    """episodes/ 配下のblob一覧を返す(ページングに対応)"""
    blobs, cursor = [], None
    while True:
        params = {"prefix": "episodes/", "limit": "1000"}
        if cursor:
            params["cursor"] = cursor
        resp = requests.get(
            BLOB_API_BASE,
            headers={"Authorization": f"Bearer {BLOB_TOKEN}", "x-api-version": "7"},
            params=params,
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        blobs.extend(data.get("blobs", []))
        if not data.get("hasMore"):
            return blobs
        cursor = data.get("cursor")


def prune_old_episodes(today):
    """保持日数を過ぎた日次エピソードを Blob から削除する(feed.xml の item は残す)。
    ファイル名の日付(episode_YYYYMMDD.mp3)で判定する。
    削除に失敗しても配信自体は止めない(次回また試す)。
    """
    cutoff = today - datetime.timedelta(days=RETENTION_DAYS)
    try:
        blobs = list_episode_blobs()
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] blob一覧の取得に失敗したため古い回の削除をスキップ: {e}")
        return
    old_urls = []
    for b in blobs:
        name = b["pathname"].rsplit("/", 1)[-1]
        stem = name.removeprefix("episode_").removesuffix(".mp3")
        if len(stem) != 8 or not stem.isdigit():
            continue  # 特別編などは残す
        try:
            ep_date = datetime.datetime.strptime(stem, "%Y%m%d").date()
        except ValueError:
            continue
        if ep_date < cutoff:
            old_urls.append(b["url"])
    if not old_urls:
        print(f"[OK] {RETENTION_DAYS}日より古い回はありません")
        return

    # feed.xml の item は残す(Spotifyは音声を自前でコピー保持しているため、
    # RSSに残しておけばSpotify上のアーカイブは消えない。2026-12-14 しゅんぺさん判断)。
    # ※Apple Podcasts等、Vercelから直接再生するアプリでは古い回は再生不可になる。

    # Blob から削除(100件ずつ)
    for i in range(0, len(old_urls), 100):
        resp = requests.post(
            f"{BLOB_API_BASE}/delete",
            headers={
                "Authorization": f"Bearer {BLOB_TOKEN}",
                "x-api-version": "7",
                "content-type": "application/json",
            },
            data=json.dumps({"urls": old_urls[i : i + 100]}),
            timeout=60,
        )
        if not resp.ok:
            print(f"[WARN] blob削除に失敗: {resp.status_code} {resp.text[:200]}")
            return
    print(f"[OK] {RETENTION_DAYS}日より古い回を{len(old_urls)}件削除しました")


def _itag(name):
    """itunes:接頭辞つきタグの完全修飾名を返す。
    ET.parse()で既存feed.xmlを読み込んだ場合、既存のitunes:*要素は
    '{namespace-uri}name' という完全修飾タグ名に解決される。新規追加する
    要素も同じ完全修飾名で作らないと、シリアライズ時にprefixが
    正しく対応付けられず 'unbound prefix' エラーになる。
    """
    return f"{{{ITUNES_NS}}}{name}"


def add_required_channel_tags(channel, channel_link):
    """Spotify for Podcasters登録に必要なitunes:image / itunes:owner / itunes:category等を追加"""
    ET.SubElement(channel, _itag("image"), {"href": PODCAST_IMAGE_URL})
    image = ET.SubElement(channel, "image")
    ET.SubElement(image, "url").text = PODCAST_IMAGE_URL
    ET.SubElement(image, "title").text = PODCAST_TITLE
    ET.SubElement(image, "link").text = channel_link
    owner = ET.SubElement(channel, _itag("owner"))
    ET.SubElement(owner, _itag("name")).text = PODCAST_AUTHOR
    ET.SubElement(owner, _itag("email")).text = PODCAST_EMAIL
    ET.SubElement(channel, _itag("explicit")).text = "false"
    ET.SubElement(channel, _itag("category"), {"text": "Leisure"})


def ensure_required_channel_tags(tree, channel_link):
    """既存feed.xmlに必須タグが無い場合(初回移行時など)は追加で補う"""
    channel = tree.getroot().find("channel")
    if channel.find(_itag("image")) is None:
        add_required_channel_tags(channel, channel_link)


def sync_channel_description(channel):
    """<description>を毎回PODCAST_DESCRIPTIONの現在値で上書きする。
    文言を変更した際に既存feed.xmlにも反映されるようにするため、
    新規作成時だけでなく既存feed.xml読み込み時にも呼び出す。
    """
    desc = channel.find("description")
    if desc is None:
        desc = ET.SubElement(channel, "description")
    desc.text = PODCAST_DESCRIPTION


def load_or_create_feed(channel_link):
    if FEED_PATH.exists():
        tree = ET.parse(FEED_PATH)
        channel = tree.getroot().find("channel")
        ensure_required_channel_tags(tree, channel_link)
        sync_channel_description(channel)
        return tree
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = PODCAST_TITLE
    ET.SubElement(channel, "description").text = PODCAST_DESCRIPTION
    ET.SubElement(channel, "language").text = "ja"
    ET.SubElement(channel, _itag("author")).text = PODCAST_AUTHOR
    ET.SubElement(channel, "link").text = channel_link
    add_required_channel_tags(channel, channel_link)
    return ET.ElementTree(rss)


def add_episode_item(tree, date_str, title, audio_url, file_size, script_summary):
    channel = tree.getroot().find("channel")
    item = ET.Element("item")
    ET.SubElement(item, "title").text = title
    ET.SubElement(item, "description").text = script_summary
    # Apple Podcasts等はitunes:summaryを概要として表示するため同じ本文を入れておく
    ET.SubElement(item, _itag("summary")).text = script_summary
    ET.SubElement(item, "pubDate").text = format_datetime(
        datetime.datetime.now(datetime.timezone.utc)
    )
    # guidはVercel Blobが返す実際のURL(内容が変わらない限り不変のキーとして使う)
    ET.SubElement(item, "guid").text = audio_url
    ET.SubElement(
        item,
        "enclosure",
        {"url": audio_url, "length": str(file_size), "type": "audio/mpeg"},
    )
    # 既存itemの先頭(直後)に挿入して新着順を維持
    channel.insert(list(channel).index(channel.find("link")) + 1, item)


def prettify(tree):
    rough = ET.tostring(tree.getroot(), encoding="utf-8")
    return minidom.parseString(rough).toprettyxml(indent="  ")


def main():
    # ファイル名キー: EPISODE_ID があればそれ(特別編)、無ければ当日日付
    key = os.environ.get("EPISODE_ID", "").strip() or datetime.date.today().strftime("%Y%m%d")
    date_str = datetime.date.today().strftime("%Y%m%d")  # タイトル表示の日付は常に実日付
    episode_path = OUT_DIR / f"episode_{key}.mp3"
    script_path = OUT_DIR / f"script_{key}.json"

    with open(script_path, encoding="utf-8") as f:
        script = json.load(f)
    date_disp = f"{date_str[:4]}/{date_str[4:6]}/{date_str[6:]}"
    episode_title = script.get("episode_title", "").strip()
    if script.get("special"):
        # 特別編は日付を付けず、指定タイトルをそのまま使う
        title = episode_title or script["station_name"]
    elif episode_title:
        # AIが考えたキャッチーなタイトル + 番組名/日付を併記
        title = f"{episode_title}【{script['station_name']} {date_disp}】"
    else:
        # タイトル生成に失敗した場合の日付ベースのフォールバック
        title = f"{script['station_name']} {date_disp}"
    # 各回の概要: AIが生成した約200字のepisode_summaryを優先。
    # 無い場合(旧フォーマットや生成失敗時)は従来どおり先頭2セリフで代用する。
    summary = (script.get("episode_summary") or "").strip()
    if not summary:
        summary = " / ".join(line["text"] for line in script["lines"][:2])
    # 導線リンク(特別編など)がある場合は概要欄の末尾に追記して、リスナーがタップで飛べるようにする
    link = (script.get("episode_link") or "").strip()
    if link:
        summary = f"{summary}\n\n▶ ゲームはこちら（ブラウザですぐ遊べます）: {link}"

    audio_url = upload_episode(key, episode_path)
    file_size = episode_path.stat().st_size

    FEED_DIR.mkdir(exist_ok=True)
    # feed.xmlの<link>はブランドの入口として使うだけなので、audio_urlのドメインを仮利用
    tree = load_or_create_feed(channel_link=audio_url.rsplit("/", 1)[0])
    add_episode_item(tree, date_str, title, audio_url, file_size, summary)
    prune_old_episodes(datetime.date.today())

    with open(FEED_PATH, "w", encoding="utf-8") as f:
        f.write(prettify(tree))

    # feed.xml自体もVercel Blobにアップロードして公開
    # x-add-random-suffix=0 により毎回同じURL(feed.xml)を上書きできる
    feed_url = upload_to_blob("feed.xml", FEED_PATH, "application/rss+xml")

    print(f"[OK] published: {audio_url}")
    print(f"[OK] feed updated: {feed_url}")
    print("[NOTE] 初回公開時はこのfeed_urlをSpotify for Podcastersに登録してください")


if __name__ == "__main__":
    main()
