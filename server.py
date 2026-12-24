"""
比特王新聞網 — 新聞自動更新＋網站伺服器
==========================================
用法：
  python server.py          啟動網站（http://localhost:5520），並且每 10 分鐘自動抓一次新聞
  python server.py --once   只抓一次新聞、存成 news.json 就結束（之後放到網路上時會用到）

新聞來源（各家公開提供的 RSS 新聞訂閱）：
  聯合報（主要）、ETtoday 新聞雲、中央社、TechNews 科技新報、非凡新聞（財經）
本站只顯示「標題＋摘要＋圖片」，並附上原文連結，完整內容請讀者到原網站閱讀。
"""
import hashlib
import html
import http.server
import json
import os
import re
import socketserver
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "news.json")
CACHE = os.path.join(ROOT, ".cache_images.json")
PORT = int(os.environ.get("PORT", 5520))
REFRESH_MIN = 10          # 幾分鐘更新一次
PER_CATEGORY = 24         # 每個分類保留幾則
TW = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) BitKingNews/1.0"}

# ---------- 比特王 YouTube 頻道 ----------
YT_CHANNEL_ID = "UCJHq28mKJowPCGQ0WDIDU9A"   # Bit King比特王出任務
YT_FEEDS = [                                   # 兩種官方訂閱網址輪流試
    "https://www.youtube.com/feeds/videos.xml?channel_id=" + YT_CHANNEL_ID,
    "https://www.youtube.com/feeds/videos.xml?playlist_id=UU" + YT_CHANNEL_ID[2:],
]

# ---------- 每個分類要抓哪些來源 ----------
# 以有內文的來源為主；聯合報系只有標題和連結，每類只放幾則（見 LINK_MAX）
# 其他來源：台視、ETtoday、中央社、風傳媒、經濟日報、科技新報、非凡新聞
# （依站長要求不收：民視、自由時報、三立、壹新聞、蘋果、新頭殼）
FB = "https://feeds.feedburner.com/"
TTV = "https://www.ttv.com.tw/rss/RSSHandler.ashx?d=news&t="
STORM = "https://www.storm.mg/api/getRss/channel_id/"
MAIN_SOURCE = "聯合報"
# 聯合報系聲明內容不得用於 AI：只放標題和連結，不留摘要、圖片，也不交給 AI 寫報導
LINK_ONLY = {"聯合報", "經濟日報"}
LINK_MAX = {"politics": 3, "world": 3}   # 只有標題的新聞，每類最多幾則（全站合計約 20 則）
LINK_MAX_DEFAULT = 2                     # 沒寫在上面的分類
FRESH_HOURS = 48                         # 先選這段時間內的新聞，不夠才用更舊的
PER_SOURCE = 6            # 其他每個來源每類最多幾則，讓各家平均出現

# 聯合報「即時新聞」各分類的編號
UDN = {"politics": [1], "society": [2], "world": [5, 4], "finance": [6, 10],
       "life": [9], "sports": [7], "ent": [8], "tech": [13]}
UDN_HEALTH_PATH = "/story/7266/"   # 聯合報生活類裡的「健康」文章，改放到健康分類

FEEDS = {
    "politics": [("台視", TTV + "A"), ("ETtoday", FB + "ettoday/news"), ("中央社", FB + "rsscna/politics"), ("風傳媒", STORM + "7")],
    "society":  [("台視", TTV + "C"), ("中央社", FB + "rsscna/social")],
    "world":    [("台視", TTV + "G"), ("ETtoday", FB + "ettoday/global"), ("中央社", FB + "rsscna/intworld"), ("風傳媒", STORM + "10")],
    "finance":  [("非凡新聞", "https://news.ustv.com.tw/feed"), ("台視", TTV + "B"), ("經濟日報", "https://money.udn.com/rssfeed/news/1001/5590?ch=money"),
                 ("ETtoday", FB + "ettoday/finance"), ("中央社", FB + "rsscna/finance")],
    "tech":     [("ETtoday", FB + "ettoday/teck3c"), ("中央社", FB + "rsscna/technology"), ("科技新報", "https://technews.tw/feed/")],
    "life":     [("台視", TTV + "P"), ("ETtoday", FB + "ettoday/lifestyle"), ("中央社", FB + "rsscna/lifehealth"), ("風傳媒", STORM + "5")],
    "health":   [("台視", TTV + "Z"), ("ETtoday", FB + "ettoday/health")],
    "sports":   [("台視", TTV + "J"), ("ETtoday", FB + "ettoday/sport"), ("中央社", FB + "rsscna/sport")],
    "ent":      [("台視", TTV + "F"), ("ETtoday", FB + "ettoday/star"), ("中央社", FB + "rsscna/stars")],
    "travel":   [("ETtoday", FB + "ettoday/travel")],
}

# 有些網站的安全憑證格式較舊，放寬「嚴格檢查」但仍然驗證憑證
_ctx = ssl.create_default_context()
if hasattr(ssl, "VERIFY_X509_STRICT"):
    _ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT


def fetch(url, timeout=15):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx) as r:
        return r.read().decode("utf-8", "ignore")


def clean(s):
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s or "", flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(html.unescape(s))
    return re.sub(r"\s+", " ", s).strip()


def tag(block, name):
    m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", block, re.S)
    return m.group(1) if m else ""


def parse_time(s):
    s = clean(s)
    try:                                            # 例如 2026-11-08T18:15:05+08:00
        d = datetime.fromisoformat(s)
        return (d if d.tzinfo else d.replace(tzinfo=TW)).astimezone(TW)
    except ValueError:
        pass
    s = re.sub(r",(?=\S)", ", ", s)
    try:
        d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=TW)
        return d.astimezone(TW)
    except Exception:
        return datetime.now(TW)


def summarize(text, n=150):
    text = re.sub(r"^（中央社[^）]{0,40}）", "", text)        # 去掉「（中央社記者…電）」開頭
    text = re.sub(r"^首次上稿\s*[\d:]+\s*(更新時間\s*[\d:]+)?\s*", "", text)  # 自由時報的時間標記
    text = re.sub(r"\s*\[(…|\.\.\.)\]\s*$", "", text)
    text = re.sub(r"(…|\.\.\.)+$", "", text).strip(" …")
    return text if len(text) <= n else text[:n].rstrip() + "…"


def parse_feed(cat, source, url):
    try:
        xml = fetch(url)
    except Exception as e:
        print(f"  ✗ {source} {cat} 抓取失敗：{e}")
        return []
    items = []
    for block in re.findall(r"<item[\s>].*?</item>", xml, re.S):
        title = clean(tag(block, "title"))
        link = clean(tag(block, "link"))
        if link.startswith("/") and "storm.mg" in url:          # 風傳媒給的是相對網址
            link = "https://www.storm.mg/article" + link.split("?")[0]
        if not title or not link:
            continue
        raw_desc = tag(block, "description")
        raw_desc = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", raw_desc, flags=re.S)
        img = ""
        m = (re.search(r'<img[^>]+src="([^"]+)"', html.unescape(raw_desc))
             or re.search(r'<media:content[^>]+url="([^"]+)"', block)
             or re.search(r'<enclosure[^>]+url="([^"]+\.(?:jpe?g|png|webp)[^"]*)"', block))
        if m:
            img = m.group(1)
        if "ettoday.net/images" in img:            # ETtoday 換成高解析度版本
            img = re.sub(r"/[a-z](\d+\.(?:jpe?g|png))$", r"/e\1", img)
        desc = clean(raw_desc)
        desc = re.sub(r"\s*(閱讀全文|看更多|More)\s*$", "", desc)
        t = parse_time(tag(block, "pubDate"))
        items.append({
            "id": hashlib.md5(link.encode()).hexdigest()[:10],
            "cat": cat,
            "title": title,
            "summary": summarize(desc),
            "source": source,
            "link": link,
            "time": t.strftime("%Y-%m-%d %H:%M"),
            "img": img,
        })
    print(f"  ✓ {source:<5} {cat:<9} {len(items)} 則")
    return items


def parse_udn(cat, cate_id, pages=2):
    """聯合報即時新聞列表（聯合新聞網公開的新聞列表資料）"""
    items = []
    for page in range(1, pages + 1):
        url = f"https://udn.com/api/more?page={page}&id=&channelId=1&cate_id={cate_id}&type=breaknews"
        try:
            data = json.loads(fetch(url))
        except Exception as e:
            print(f"  ✗ 聯合報 {cat} 第{page}頁抓取失敗：{e}")
            break
        for x in data.get("lists", []):
            path = (x.get("titleLink") or "").split("?")[0]
            title = clean(x.get("title"))
            if not path or not title:
                continue
            link = path if path.startswith("http") else "https://udn.com" + path
            c = "health" if cat == "life" and UDN_HEALTH_PATH in path else cat
            t = (x.get("time") or {}).get("date", "")[:16] or datetime.now(TW).strftime("%Y-%m-%d %H:%M")
            items.append({
                "id": hashlib.md5(link.encode()).hexdigest()[:10],
                "cat": c,
                "title": title,
                "summary": summarize(clean(x.get("paragraph"))),
                "source": "聯合報",
                "link": link,
                "time": t,
                "img": x.get("url") or "",
            })
        if data.get("end") and page >= pages:
            break
    print(f"  ✓ 聯合報   {cat:<9} {len(items)} 則")
    return items


def fetch_videos():
    """比特王頻道最新影片（YouTube 官方公開的頻道訂閱，最多 15 支）"""
    xml, err = None, ""
    for attempt in range(6):                        # YouTube 偶爾會暫時失敗，多試幾次
        try:
            xml = fetch(YT_FEEDS[attempt % len(YT_FEEDS)])
            if "<entry>" in xml:
                break
            err = "內容沒有影片"
        except Exception as e:
            err = str(e)
        time.sleep(2 + attempt * 2)
    if not xml or "<entry>" not in xml:
        vids = fetch_videos_page()
        if vids:
            print(f"  ✓ 比特王頻道（頻道頁）{len(vids)} 支影片")
            return vids
        print(f"  ✗ 比特王頻道 抓取失敗（{err}），改用備援影片清單")
        return None
    vids = []
    for block in re.findall(r"<entry>.*?</entry>", xml, re.S):
        vid = clean(tag(block, "yt:videoId"))
        if not vid:
            continue
        views = re.search(r'<media:statistics views="(\d+)"', block)
        vids.append({
            "id": vid,
            "title": clean(tag(block, "title")),
            "time": parse_time(tag(block, "published")).strftime("%Y-%m-%d %H:%M"),
            "views": int(views.group(1)) if views else 0,
            "desc": summarize(clean(tag(block, "media:description")), 120),
        })
    print(f"  ✓ 比特王頻道 {len(vids)} 支影片")
    return vids


def _num(text):
    """「17萬」「1.2萬」「3,456」「170K」「1.2M」→ 數字"""
    t = (text or "").replace(",", "").strip()
    m = re.search(r"([\d.]+)\s*(萬|億|K|M|B)?", t, re.I)
    if not m:
        return 0
    n = float(m.group(1))
    mult = {"萬": 1e4, "億": 1e8, "K": 1e3, "M": 1e6, "B": 1e9}.get((m.group(2) or "").upper() if m.group(2) not in ("萬", "億") else m.group(2), 1)
    return int(n * mult)


def _ago_to_time(text):
    """「12 小時前」「3 天前」「2 hours ago」→ 大約的發布時間"""
    t = (text or "").lower()
    m = re.search(r"(\d+)\s*(秒|分鐘|小時|天|週|個月|年|second|minute|hour|day|week|month|year)", t)
    now = datetime.now(TW)
    if not m:
        return now.strftime("%Y-%m-%d %H:%M")
    n, u = int(m.group(1)), m.group(2)
    secs = {"秒": 1, "second": 1, "分鐘": 60, "minute": 60, "小時": 3600, "hour": 3600, "天": 86400, "day": 86400,
            "週": 604800, "week": 604800, "個月": 2592000, "month": 2592000, "年": 31536000, "year": 31536000}[u]
    return (now - timedelta(seconds=n * secs)).strftime("%Y-%m-%d %H:%M")


def fetch_videos_page():
    """備用方法：讀取頻道「影片」頁面上的公開資料"""
    url = f"https://www.youtube.com/channel/{YT_CHANNEL_ID}/videos"
    try:
        req = urllib.request.Request(url, headers={**UA, "Accept-Language": "zh-TW,zh;q=0.9"})
        with urllib.request.urlopen(req, timeout=20, context=_ctx) as r:
            page = r.read().decode("utf-8", "ignore")
        m = re.search(r"var ytInitialData = (\{.*?\});</script>", page, re.S)
        data = json.loads(m.group(1))
    except Exception as e:
        print(f"  ✗ 頻道頁讀取失敗：{e}")
        return None
    found = []

    def walk(o):
        if isinstance(o, dict):
            if "lockupViewModel" in o:
                found.append(o["lockupViewModel"])
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    vids = []
    for l in found:
        if l.get("contentType") != "LOCKUP_CONTENT_TYPE_VIDEO" or not l.get("contentId"):
            continue
        try:
            md = l["metadata"]["lockupMetadataViewModel"]
            parts = [p["text"]["content"] for row in md["metadata"]["contentMetadataViewModel"]["metadataRows"]
                     for p in row.get("metadataParts", []) if "text" in p]
        except Exception:
            continue
        vids.append({
            "id": l["contentId"],
            "title": clean(md.get("title", {}).get("content", "")),
            "time": _ago_to_time(parts[1] if len(parts) > 1 else ""),
            "views": _num(parts[0] if parts else ""),
            "desc": "",
        })
    return vids[:15] or None


# ---------- 比特王 Facebook 粉專貼文 ----------
# 需要「粉專存取憑證」：放在 GitHub 的秘密設定 FB_PAGE_TOKEN，
# 或在自己電腦上存成這個資料夾裡的 .fb_token 檔（這個檔不會上傳）
GRAPH = "https://graph.facebook.com/v27.0"


def fb_token():
    t = os.environ.get("FB_PAGE_TOKEN", "").strip()
    if not t:
        try:
            t = open(os.path.join(ROOT, ".fb_token"), encoding="utf-8").read().strip()
        except Exception:
            t = ""
    return t


def fetch_fb_posts():
    token = fb_token()
    if not token:
        return None
    url = (f"{GRAPH}/me/posts?fields=id,message,full_picture,permalink_url,created_time,status_type"
           f"&limit=15&access_token={urllib.parse.quote(token)}")
    try:
        data = json.loads(fetch(url))
    except Exception as e:
        # 不把網址印出來，避免憑證出現在紀錄裡
        print(f"  ✗ 比特王 FB 抓取失敗：{type(e).__name__} {getattr(e, 'code', '')}")
        return None
    posts = []
    for x in data.get("data", []):
        text = clean(x.get("message", ""))
        img = x.get("full_picture", "")
        if not text and not img:
            continue
        try:
            t = datetime.fromisoformat(x["created_time"].replace("+0000", "+00:00")).astimezone(TW)
        except Exception:
            t = datetime.now(TW)
        posts.append({
            "id": x.get("id", ""),
            "text": text[:300],
            "img": img,
            "link": x.get("permalink_url", ""),
            "time": t.strftime("%Y-%m-%d %H:%M"),
        })
    print(f"  ✓ 比特王 FB {len(posts)} 則貼文")
    return posts


# ---------- 比特王報導（AI 根據新聞標題與摘要，用自己的話重新整理） ----------
# 使用 Google Gemini 免費額度。金鑰放在 GitHub 秘密設定 GEMINI_API_KEY；沒有金鑰就不會呼叫 AI。
# 免費額度有每分鐘、每天的次數上限，所以每次更新只寫少量、每則之間稍等，額度用完就停，下次再繼續。
MODEL_FLASH = "gemini-3.8-flash"        # 品質較好：用在政治新聞（比特王的重點）
MODEL_LITE = "gemini-3.5-flash-lite"    # 經濟型：用在其他新聞
FLASH_CATS = {"politics"}               # 哪些分類用 Flash
GEMINI_MODELS = [MODEL_LITE, MODEL_FLASH]
# 免費額度（每個型號）：每分鐘 15 次、每天 500 次
AI_MAX_PER_RUN = int(os.environ.get("AI_MAX") or 10)   # 每次更新最多寫幾則（手動補寫時可以臨時調高）
AI_GAP_SECONDS = 4.5           # 每則之間間隔幾秒（每分鐘最多約 13 次，不超過上限）
# 省額度的分配方式：只寫「看得到、有人會點」的新聞
#   重點分類：整個分類的新聞都寫（首頁上的先寫）
#   主要分類：只寫首頁上最顯眼的那則（輪播大圖、分類頭條大卡）
#   其他分類（冷門）：不寫 AI 報導，只顯示原始新聞摘要
AI_KEY_CATS = {"politics", "world"}
AI_MAIN_CATS = {"society", "finance", "tech"}
AI_DAILY_LIMIT = 450           # 每個型號每天最多用幾次（免費上限 500，留一點備用）
RUNS_PER_DAY = 96              # 約每 15 分鐘更新一次 → 一天約 96 次，額度平均分到每一次
PACIFIC = timezone(timedelta(hours=-8))   # Google 免費額度在美國西岸時間半夜 12 點（台灣下午 4 點）重新計算
AI_SYSTEM = """你是「公正新聞」的新聞編輯。你會收到一則新聞的標題、摘要與原始媒體名稱。
請用你自己的話，寫一篇約 {長度} 字的繁體中文報導，幫讀者看懂這則新聞：
1. 先用一兩句話說清楚發生了什麼事。
2. 再說明相關的背景，以及這件事為什麼重要、可能帶來什麼影響。
規則：
- 只能根據提供的內容陳述事實，不可以編造裡面沒有的數字、日期、人名、職稱、引言或細節；內容不夠就寫短一點，不要為了湊字數說空話。
- 誰說的、誰主張的要寫清楚，單一方的說法不可以寫成已經證實的事實；還沒發生的事不可以寫成已經發生。
- 數字、日期、金額、百分比、番號一律照原文用阿拉伯數字（例如 24日、69%、584旅），不要改寫成國字。
- 不要逐句改寫或照抄原文，要用自己的結構與文字重新說明；引號只能用在原文裡真的有的原話。
- 一定要用台灣慣用的繁體中文。
- 語氣客觀、清楚、口語好讀；段落之間空一行；不要加標題、不要列點符號、不要用 Markdown 符號。
- 只輸出報導本文。"""


def previous_reports():
    """沿用之前已經寫好的報導（本機的 news.json 與正式網站上的），避免重複呼叫 AI"""
    old = {}
    for src in ("local", "live"):
        try:
            data = json.load(open(OUT, encoding="utf-8")) if src == "local" else json.loads(fetch(LIVE_SITE))
            for a in data.get("articles", []):
                if a.get("report"):
                    old.setdefault(a["id"], a["report"])
        except Exception:
            pass
    return old


def previous_usage(today):
    """今天（Google 的計算日）已經用了幾次 AI：從本機與正式網站的 news.json 讀，取較大的"""
    best = {}
    for src in ("local", "live"):
        try:
            data = json.load(open(OUT, encoding="utf-8")) if src == "local" else json.loads(fetch(LIVE_SITE))
            u = data.get("aiUsage") or {}
            if u.get("date") == today:
                for k, v in u.items():
                    if k != "date":
                        best[k] = max(best.get(k, 0), int(v))
        except Exception:
            pass
    return best


class QuotaUsedUp(Exception):
    pass


# 讓 AI 看原文再寫，才寫得長又不會亂編。只有這幾家可以；抓不到就照舊只用摘要寫短的
FULL_SOURCES = {"ETtoday", "中央社", "風傳媒", "台視"}
BODY = (r'(?s)<section[^>]*article-content__editor.*?</section>', r'(?s)<div class="story"[^>]*>.*?<!--/',
        r'(?s)<div class="paragraph">.*?</div>', r'(?s)<div[^>]*id="CMS_wrapper".*?</div>',
        r'(?s)<div[^>]*id="newscontent".*?</div>', r'(?s)<article.*?</article>')
BODY_CUT = ("相關報導", "版權所有", "更多文章", "延伸閱讀", "不得轉載", "下載APP", "點我加入", "訂閱", "隱私權規範", "影片來源",
            "一手新聞", "守護新聞自由", "使用人工智慧的資訊", "想掌握全球大事", "歡迎追蹤", "相關：", "編輯／")


def full_text(it):
    """原文內文（只給 AI 參考，不會存檔或放上網站）"""
    if it["source"] not in FULL_SOURCES:
        return ""
    try:
        h = re.sub(r"(?s)<(script|style|figure)[ >].*?</\1>", "", fetch(it["link"], timeout=12))
    except Exception as e:
        print(f"  ・{it['source']} 原文抓不到（{type(e).__name__}），這則改用摘要寫")
        return ""
    for pat in BODY:
        m = re.search(pat, h)
        if not m:
            continue
        ps = [clean(p) for p in re.findall(r"(?s)<p[^>]*>(.*?)</p>", m.group(0))]
        ps = [p for p in ps if len(p) > 12 and p[0] not in "▲▼‧●►★" and not any(c in p for c in BODY_CUT)]
        t = "\n".join(ps)
        if len(t) > 100:
            return real_dates(t[:4000], it["time"])
    return ""


def real_dates(text, t):
    """把「今天、昨天、明天」換成幾月幾號（引號內不動），免得隔天看差一天"""
    d = datetime.strptime(t[:10], "%Y-%m-%d")
    m = re.match(r"（中央社[^）]{0,20}?(\d{1,2})日[^）]{0,10}電", text)     # 中央社照電頭的日期算
    if m:
        d = next((d - timedelta(k) for k in range(4) if (d - timedelta(k)).day == int(m.group(1))), d)

    def one(x):
        if not x.startswith("「"):
            for w, k, z in (("今天", 0, ""), ("昨天", -1, ""), ("昨日", -1, ""), ("明天", 1, ""), ("昨晚", -1, "晚間"), ("今晚", 0, "晚間")):
                x = x.replace(w, f"{(d + timedelta(k)).month}月{(d + timedelta(k)).day}日{z}")
        return x
    return "".join(one(x) for x in re.split(r"(「[^」]*」)", text))


def drop_unsupported(text, src):
    """刪掉含有「原文沒有的數字或引言」的句子"""
    half = lambda s: "".join(chr(ord(c) - 0xFEE0) if "！" <= c <= "～" else c for c in s)
    nums = lambda s: set(re.findall(r"\d+(?:\.\d+)?", re.sub(r"(?<=\d),(?=\d)", "", half(s))))
    bare = lambda s: re.sub(r"\W", "", half(s))
    have, whole, paras, cut = nums(src), bare(src), [], 0
    for para in text.split("\n"):
        good = ""
        for i, s in enumerate(re.findall(r"(?:「[^」]*」|[^。！？])+[。！？]*", para)):
            if nums(s) <= have and all(bare(q) in whole for q in re.findall(r"「([^」]{7,})」", s)):
                good += s
            else:
                cut += 1
                if not i and not "".join(paras).strip():      # 開頭第一句被刪，後面會沒頭沒尾 → 整篇重寫
                    return ""
        paras.append(good)
    if cut:
        print(f"  ・刪掉 {cut} 句原文沒有的數字或引言")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(paras)).strip()


def gemini_write(key, model, it, again=False):
    src = full_text(it)
    size = "400" if len(src) >= 500 else "300" if len(src) >= 300 else "200"
    prompt = f"新聞標題：{it['title']}\n原始媒體：{it['source']}\n發布時間：{it['time']}\n" + \
             (f"原始新聞內容：\n{src}" if src else f"新聞摘要：{it['summary']}")
    config = {"maxOutputTokens": 4096, "temperature": 0.7}
    if model == MODEL_FLASH:
        config["thinkingConfig"] = {"thinkingLevel": "low"}     # 寫新聞不需要想太久，比較快
    body = json.dumps({
        "systemInstruction": {"parts": [{"text": AI_SYSTEM.replace("{長度}", size)}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": config,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=body, method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=60 if model == MODEL_FLASH else 35, context=_ctx) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise QuotaUsedUp()
        raise
    cand = (data.get("candidates") or [{}])[0]
    if cand.get("finishReason") not in (None, "STOP"):
        return None
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    text = re.sub(r"[*#`]+", "", text)              # 去掉 AI 偶爾加的符號
    d = datetime.strptime(it["time"][:10], "%Y-%m-%d")     # 原文寫「昨晚」「明早」，報導寫成幾號也算對
    near = " ".join(f"{(d + timedelta(k)).month}月{(d + timedelta(k)).day}日" for k in (-1, 0, 1))
    checked = drop_unsupported(text, f"{it['title']}\n{it['summary']}\n{it['time']}\n{near}\n{src}")
    if not checked and not again:
        print("  ・開頭有原文沒有的內容，重寫一次")
        time.sleep(AI_GAP_SECONDS)
        return gemini_write(key, model, it, again=True)
    text = checked
    print(f"  ・{it['source']} {it['id']}：原文 {len(src)} 字 → 報導 {len(text)} 字")
    return text if len(text) >= 80 else None


OUR_REPORTS = os.path.join(ROOT, "our-reports.json")
OUR_KEEP_HOURS = 12            # 自己寫的長稿，在分類裡至少留這麼久（一般新聞幾小時就被擠掉）


def add_our_reports(final):
    """放進自己寫好、審過的長稿：取代 AI 短稿；新聞已被擠出清單的，上架 12 小時內補回來"""
    try:
        ours = json.load(open(OUR_REPORTS, encoding="utf-8"))["items"]
    except Exception:
        return {}
    cut = (datetime.now(TW) - timedelta(hours=OUR_KEEP_HOURS)).strftime("%Y-%m-%d %H:%M")
    have = {it["id"] for it in final}
    ours = [o for o in ours if o.get("report") and o.get("source") not in LINK_ONLY]
    final.extend({k: o.get(k, "") for k in ("id", "cat", "title", "summary", "source", "link", "time", "img")}
                 for o in ours if o["id"] not in have and (o.get("on") or o["time"]) >= cut)   # on＝上架時間
    return {o["id"]: o["report"] for o in ours}


def write_reports(final):
    old = previous_reports() | add_our_reports(final)
    for it in final:
        if it["id"] in old and it["source"] not in LINK_ONLY:
            it["report"] = old[it["id"]]
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        print(f"  ・比特王報導：沒有 Gemini 金鑰，沿用舊報導 {sum(1 for it in final if it.get('report'))} 則")
        return None
    # 照網站首頁的排法，找出首頁上最顯眼的新聞（輪播大圖＋各分類的頭條大卡）
    newest = sorted(final, key=lambda x: x["time"], reverse=True)
    cats = []
    for it in newest:
        if it["cat"] not in cats:
            cats.append(it["cat"])
    slides = [x for c, n in (("politics", 5), ("world", 3))      # 跟 app.js 首頁輪播一致
              for x in [y for y in newest if y["cat"] == c and y.get("img")][:n]]
    used_ids = {x["id"] for x in slides}
    headline = set(used_ids)
    home_key = set()
    for c in cats:
        lst = [x for x in newest if x["cat"] == c and x["id"] not in used_ids]
        if lst:
            big = next((x for x in lst if x.get("img")), lst[0])
            headline.add(big["id"])
            if c in AI_KEY_CATS:
                home_key.update(x["id"] for x in [y for y in lst if y.get("img")][:9])
    home_key.update(x["id"] for x in slides if x["cat"] in AI_KEY_CATS)

    def rank(it):                                   # 數字越小越先寫；None＝不寫
        if it["source"] in LINK_ONLY:
            return None
        if it["cat"] in AI_KEY_CATS:
            return 0 if it["id"] in home_key else 2
        if it["cat"] in AI_MAIN_CATS and it["id"] in headline:
            return 1
        return None
    todo = [it for it in newest if not it.get("report") and rank(it) is not None]

    # 每天的額度平均分配：今天還剩多少次 ÷ 今天還剩幾次更新
    now = datetime.now(PACIFIC)
    today = now.strftime("%Y-%m-%d")
    usage = previous_usage(today)
    left_runs = max(1, int((24 * 60 - (now.hour * 60 + now.minute)) / (24 * 60) * RUNS_PER_DAY))
    left = AI_DAILY_LIMIT - usage.get(MODEL_LITE, 0)          # Lite 是主力，用它來算
    allow = min(AI_MAX_PER_RUN, max(0, -(-left // left_runs)))   # 無條件進位
    if os.environ.get("AI_MAX"):                               # 手動補寫：照指定數量（但不超過今天剩下的）
        allow = min(AI_MAX_PER_RUN, max(0, left))
    need = sorted(todo, key=rank)[:allow]
    print(f"  ・比特王報導：待寫 {len(todo)} 則（重點首頁 {sum(1 for it in todo if rank(it) == 0)}、"
          f"主要頭條 {sum(1 for it in todo if rank(it) == 1)}、重點其他 {sum(1 for it in todo if rank(it) == 2)}）；"
          f"今天已用 {usage.get(MODEL_LITE, 0)}/{AI_DAILY_LIMIT}，這次寫 {len(need)} 則")
    dead = set()                                        # 這次更新中已經不能用（額度用完等）的型號
    fails = {}                                          # 各型號這次更新忙碌／逾時的次數
    done, used = 0, {}
    for i, it in enumerate(need):
        if i:
            time.sleep(AI_GAP_SECONDS)
        # 政治新聞先用 Flash、其他先用 Lite；用不了就換另一個
        order = [MODEL_FLASH, MODEL_LITE] if it["cat"] in FLASH_CATS else [MODEL_LITE, MODEL_FLASH]
        models = [m for m in order if m not in dead]
        models = [m for m in models if usage.get(m, 0) < AI_DAILY_LIMIT]
        if not models:
            print("  ・比特王報導：今天的免費額度都用完，明天再繼續")
            break
        for m in models:
            usage[m] = usage.get(m, 0) + 1                 # 不論成功與否，都算用掉一次
            try:
                text = gemini_write(key, m, it)
                if text:
                    it["report"] = text
                    done += 1
                    used[m] = used.get(m, 0) + 1
                break
            except QuotaUsedUp:                          # 這個型號額度用完 → 換另一個
                print(f"  ・{m} 免費額度暫時用完，改用另一個")
                dead.add(m)
            except urllib.error.HTTPError as e:
                if e.code in (400, 403, 404):          # 這個型號不能用 → 換另一個
                    try:
                        why = json.loads(e.read().decode("utf-8")).get("error", {})
                        why = f"{why.get('status', '')} {why.get('message', '')[:160]}"
                    except Exception:
                        why = ""
                    print(f"  ・{m} 無法使用（{e.code}）{why}，改用另一個")
                    dead.add(m)
                else:                                    # 伺服器忙碌（5xx）→ 同一則改用另一個型號
                    print(f"  ・{m} 忙碌（{e.code}），這則改用另一個")
                    fails[m] = fails.get(m, 0) + 1
            except Exception as e:                       # 逾時等 → 同一則改用另一個型號
                print(f"  ・{m} 回應太慢（{type(e).__name__}），這則改用另一個")
                fails[m] = fails.get(m, 0) + 1
            if fails.get(m, 0) >= 2 and m not in dead:  # 這次更新連續出問題兩次，先不用它
                print(f"  ・{m} 這次更新暫停使用")
                dead.add(m)
    print(f"  ✓ 比特王報導：新寫 {done} 則（{'、'.join(f'{k} {v} 則' for k, v in used.items()) or '無'}），"
          f"共 {sum(1 for it in final if it.get('report'))} 則有報導")
    return {"date": today, **usage}


VIDEO_BACKUP = os.path.join(ROOT, "videos-backup.json")
LIVE_SITE = "https://beckwang888.github.io/bitking-news/news.json"


def backup_videos():
    """抓不到 YouTube 時：依序改用 上次的 news.json → 正式網站目前的清單 → 備援清單檔"""
    cands = []
    try:
        cands.append(json.load(open(OUT, encoding="utf-8")).get("videos", []))
    except Exception:
        pass
    try:
        cands.append(json.loads(fetch(LIVE_SITE)).get("videos", []))
    except Exception:
        pass
    try:
        cands.append(json.load(open(VIDEO_BACKUP, encoding="utf-8")))
    except Exception:
        pass
    # 選「最新一支影片時間最晚」的那份
    cands = [c for c in cands if c]
    if not cands:
        return []
    best = max(cands, key=lambda c: max(v.get("time", "") for v in c))
    print(f"  ↺ 使用備援影片清單（{len(best)} 支）")
    return best


def find_cover(link):
    """沒有附圖的新聞，到原文頁面找封面圖（og:image）"""
    try:
        page = fetch(link, timeout=10)[:200000]
    except Exception:
        return ""
    # 各網站寫法不同（單／雙引號、大小寫），都要認得
    m = (re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', page, re.I)
         or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', page, re.I))
    img = html.unescape(m.group(1)) if m else ""
    if "pic_fb" in img or "logo" in img.lower() or "default" in img.lower():
        return ""                                   # 網站預設圖不算
    return img


def link_only(it):
    """只放標題連結的來源：把摘要、圖片、報導拿掉"""
    if it.get("source") in LINK_ONLY:
        it["summary"] = it["img"] = ""
        it.pop("report", None)
    return it


def build():
    started = time.time()
    print(f"[{datetime.now(TW):%H:%M:%S}] 開始抓新聞…")
    jobs = [(parse_feed, (c, s, u)) for c, lst in FEEDS.items() for s, u in lst]
    jobs += [(parse_udn, (c, cid)) for c, ids in UDN.items() for cid in ids]
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda j: j[0](*j[1]), jobs))

    by_cat = {c: [] for c in FEEDS}
    for items in results:
        for it in items:
            by_cat[it["cat"]].append(link_only(it))

    seen, final = set(), []
    for cat, items in by_cat.items():
        items.sort(key=lambda x: x["time"], reverse=True)
        uniq = []
        for it in items:
            key = re.sub(r"\W", "", it["title"])[:18]
            if key in seen:
                continue
            seen.add(key)
            uniq.append(it)
        # 只有標題的（聯合報系）放少量，其餘名額給有內文的來源，再依時間排序
        fresh = (datetime.now(TW) - timedelta(hours=FRESH_HOURS)).strftime("%Y-%m-%d %H:%M")
        links = [x for x in uniq if x["source"] in LINK_ONLY]
        links.sort(key=lambda x: x["source"] != MAIN_SOURCE)       # 聯合報優先，其次經濟日報
        main = links[:LINK_MAX.get(cat, LINK_MAX_DEFAULT)]
        must = [x for x in uniq if x["source"] == "非凡新聞"][:6]
        # 其他來源：每家最多 PER_SOURCE 則，依時間先後挑，讓各家平均出現
        per, others = {}, []
        for x in uniq:
            if x["source"] in LINK_ONLY or x["source"] == "非凡新聞" or x["time"] < fresh:
                continue
            if per.get(x["source"], 0) < PER_SOURCE:
                per[x["source"]] = per.get(x["source"], 0) + 1
                others.append(x)
        kept = main + must + others[:max(0, PER_CATEGORY - len(main) - len(must))]
        if len(kept) < PER_CATEGORY:                # 還不夠時，用其他來源補滿（依時間，新的先）
            extra = [x for x in uniq if x not in kept and x["source"] not in LINK_ONLY]
            kept += extra[:PER_CATEGORY - len(kept)]
        kept.sort(key=lambda x: x["time"], reverse=True)
        final.extend(kept)

    # 補封面圖（記住找過的，下次不用再找）
    try:
        cache = json.load(open(CACHE, encoding="utf-8"))
    except Exception:
        cache = {}
    need = [it for it in final if it["source"] not in LINK_ONLY and not it["img"] and not cache.get(it["link"])]   # 上次沒找到的也再試一次
    if need:
        with ThreadPoolExecutor(8) as ex:
            for it, img in zip(need, ex.map(lambda x: find_cover(x["link"]), need)):
                cache[it["link"]] = img
    for it in final:
        if not it["img"] and it["source"] not in LINK_ONLY:
            it["img"] = cache.get(it["link"], "")
    keep = {it["link"] for it in final}
    cache = {k: v for k, v in cache.items() if k in keep}
    json.dump(cache, open(CACHE, "w", encoding="utf-8"), ensure_ascii=False)

    if not final:
        print("  ⚠ 這次沒有抓到任何新聞（可能是網路問題），保留舊資料。")
        return
    ai_usage = write_reports(final)
    videos = fetch_videos()
    if videos:
        try:                                        # 存一份備援清單，下次抓不到時使用
            json.dump(videos, open(VIDEO_BACKUP, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        except Exception:
            pass
    else:
        videos = backup_videos()
    fbposts = fetch_fb_posts()
    if fbposts is None:                             # 沒有憑證或這次失敗：沿用上次的貼文
        try:
            fbposts = json.loads(fetch(LIVE_SITE)).get("fbposts", [])
        except Exception:
            fbposts = []
    data = {"updated": datetime.now(TW).strftime("%Y-%m-%d %H:%M:%S"), "articles": final, "videos": videos,
            "fbposts": fbposts, "aiUsage": ai_usage,
            "channel": "https://www.youtube.com/channel/" + YT_CHANNEL_ID}
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)
    try:
        update_pulse([it for items in results for it in items], final)
    except Exception as e:
        print(f"  ✗ 輿情分析統計失敗：{type(e).__name__} {e}")
    with_img = sum(1 for it in final if it["img"])
    print(f"  完成：共 {len(final)} 則（{with_img} 則有圖），花了 {time.time() - started:.0f} 秒")


# ---------- 輿情分析：累積過去 24 小時的新聞，計算排行榜與熱度 ----------
POOL = os.path.join(ROOT, "pool.json")
PULSE = os.path.join(ROOT, "pulse.json")
LIVE_POOL = "https://beckwang888.github.io/bitking-news/pool.json"


def update_pulse(all_items, final):
    import pulse
    pool = {}
    for src in ("live", "local"):                   # 先拿之前累積的（正式網站、本機）
        try:
            old = json.loads(fetch(LIVE_POOL)) if src == "live" else json.load(open(POOL, encoding="utf-8"))
            for it in old.get("items", []):
                pool[it["id"]] = link_only(it)
        except Exception:
            pass
    for it in all_items:                            # 再加上這次抓到的全部新聞
        pool[it["id"]] = {k: it.get(k, "") for k in ("id", "cat", "title", "source", "link", "img", "time")} | \
                         {"summary": it.get("summary", "")[:160]}
    cutoff = (datetime.now(TW) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    items = [it for it in pool.values() if it["time"] >= cutoff]
    with open(POOL, "w", encoding="utf-8") as f:
        json.dump({"items": items}, f, ensure_ascii=False, separators=(",", ":"))

    res = pulse.build_pulse(items)
    shown = {it["id"] for it in final if it["source"] not in LINK_ONLY}   # 站內有內文的才開站內，其他直接開原文
    for key in ("taiwan", "world", "ai"):
        for c in res[key]:
            c["onsite"] = c["id"] in shown
    for lst in res["camps"].values():
        for c in lst:
            c["onsite"] = c["id"] in shown
    res["updated"] = datetime.now(TW).strftime("%Y-%m-%d %H:%M")
    res["since"] = cutoff
    with open(PULSE, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, separators=(",", ":"))
    print(f"  ✓ 輿情分析：過去 24 小時累積 {len(items)} 則新聞")


def loop():
    while True:
        time.sleep(REFRESH_MIN * 60)
        try:
            build()
        except Exception as e:
            print("  更新失敗：", e)


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def end_headers(self):
        if self.path.startswith("/news.json"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass
    if "--once" in sys.argv:
        build()
        sys.exit(0)
    threading.Thread(target=build, daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer(("", PORT), Handler) as httpd:
        print(f"比特王新聞網已啟動：http://localhost:{PORT}　（每 {REFRESH_MIN} 分鐘自動更新新聞，關閉此視窗即停止）")
        httpd.serve_forever()
