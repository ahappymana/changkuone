# -*- coding: utf-8 -*-
"""
复述练习室 · 云端每日抓取
读取 sources.json 里的 RSS / JSON 源，抓取最新文章，生成 articles.json。
只用 Python 标准库，无需 pip install。
由 .github/workflows/daily.yml 每天定时运行。
"""
import json
import os
import re
import sys
import html
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_FILE = os.path.join(BASE_DIR, "articles.json")
SRC_FILE = os.path.join(BASE_DIR, "sources.json")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"
TZ = timezone(timedelta(hours=8))
MAX_PER_SOURCE = 6      # 每个源最多取几条
MAX_TOTAL = 30          # 输出文件里最多保留几条
MIN_SUMMARY = 140        # 摘要太短的（多是快讯）不适合复述，丢弃
SUMMARY_LIMIT = 700     # 摘要保留上限（字符）
KEEP_DAYS = 3           # 保留最近几天的文章，保证每天都有 5 篇可推
TIMEOUT = 20

# 快讯 / 公告 / 榜单类不适合口语复述，按标题过滤
BLOCK_WORDS = [
    "早报", "晚报", "日报", "简讯", "快讯", "速递", "播报", "盘前", "盘中", "收盘",
    "盘点", "榜单", "排行榜", "图集", "直播", "预告", "招聘", "招募", "报名", "抽奖",
    "开售", "预售", "降价", "促销",
    "索赔", "回购", "重整", "涨停", "跌停", "减持", "增持", "罚单", "停牌", "问询",
    "招股", "公告", "财报", "净利润", "营收", "中标", "签约",
]


# ---------- 网络 ----------
def http_get(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, application/json, text/xml, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    for enc in ("utf-8", "utf-8-sig", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


# ---------- 文本清洗 ----------
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"[ \t\u00a0\u3000]+")
NOISE = [
    "阅读全文", "阅读原文", "点击查看", "点击阅读", "查看原文", "原文链接",
    "责任编辑", "本文来自", "扫码关注", "未经授权", "转载请联系", "关注我们",
]


def clean(text):
    if not text:
        return ""
    t = html.unescape(text)
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", t)
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", t)
    t = TAG_RE.sub(" ", t)
    t = html.unescape(t)
    t = WS_RE.sub(" ", t)
    lines = []
    for ln in t.split("\n"):
        ln = ln.strip()
        if not ln:
            continue
        for n in NOISE:
            if n in ln and len(ln) < 40:
                ln = ""
                break
        if ln:
            lines.append(ln)
    t = " ".join(lines)
    t = re.sub(r"\s{2,}", " ", t).strip()
    return t


def truncate(text, limit):
    """按句子截断，尽量不在半句断掉。"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in ("。", "！", "？", "；", ".", "!", "?"):
        idx = cut.rfind(sep)
        if idx > limit * 0.6:
            return cut[: idx + 1]
    return cut.rstrip() + "…"


def to_date(value):
    if not value:
        return ""
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return dt.astimezone(TZ).strftime("%Y-%m-%d")
    except Exception:
        pass
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", value)
    if m:
        return "%s-%s-%s" % m.groups()
    return ""


def norm_url(u):
    if not u:
        return ""
    u = u.strip()
    if u.startswith("//"):
        u = "https:" + u
    u = re.sub(r"[?#].*$", "", u)
    return u.rstrip("/")


def blocked(title, summary):
    """碎片化 / 公告类内容不适合复述。"""
    t = title or ""
    for w in BLOCK_WORDS:
        if w in t:
            return True
    if t.count("｜") >= 2 or t.count("|") >= 2:   # 「早报｜A/B/C」这类拼盘标题
        return True
    if summary.count("。") == 0 and summary.count("！") == 0 and summary.count("？") == 0:
        return True
    for junk in ("欢迎关注", "微信公众号", "扫码", "点击查看", "查看全文", "未经授权"):
        if junk in summary and len(summary) < 220:
            return True
    return False


def pick_text(elem, names):
    for name in names:
        for tag in (name, "{http://www.w3.org/2005/Atom}" + name,
                    "{http://purl.org/rss/1.0/modules/content/}" + name):
            node = elem.find(tag)
            if node is not None:
                if node.text and node.text.strip():
                    return node.text
                if node.attrib.get("href"):
                    return node.attrib["href"]
    return ""


def child_text(elem, name):
    node = elem.find(name)
    if node is None:
        node = elem.find("{http://www.w3.org/2005/Atom}" + name)
    if node is None:
        return ""
    return (node.text or "").strip()


# ---------- 解析 ----------
def parse_feed(xml_text, source):
    items = []
    try:
        root = ET.fromstring(xml_text.encode("utf-8", "ignore"))
    except ET.ParseError:
        # 有些源头部带 BOM 或非法字符，去掉再试
        xml_text = re.sub(r"^[^<]*", "", xml_text)
        try:
            root = ET.fromstring(xml_text.encode("utf-8", "ignore"))
        except Exception:
            return items

    nodes = root.iter("item")
    is_atom = False
    if not list(root.iter("item")):
        nodes = root.iter("{http://www.w3.org/2005/Atom}entry")
        is_atom = True

    for it in nodes:
        title = clean(child_text(it, "title"))
        if is_atom:
            link = ""
            for ln in it.findall("{http://www.w3.org/2005/Atom}link"):
                if ln.attrib.get("rel", "alternate") == "alternate":
                    link = ln.attrib.get("href", "")
                    break
            if not link:
                link = pick_text(it, ["link", "id"])
            body = pick_text(it, ["content", "summary"])
            date = to_date(child_text(it, "published") or child_text(it, "updated"))
        else:
            link = clean(child_text(it, "link")) or pick_text(it, ["guid"])
            body = pick_text(it, ["description", "encoded", "content"])
            date = to_date(child_text(it, "pubDate") or child_text(it, "date"))

        summary = truncate(clean(body), SUMMARY_LIMIT)
        if not title or not link:
            continue
        if len(summary) < source.get("min_summary", MIN_SUMMARY) or blocked(title, summary):
            continue
        items.append({
            "title": title[:120],
            "url": norm_url(link),
            "summary": summary,
            "date": date or datetime.now(TZ).strftime("%Y-%m-%d"),
            "source": source.get("name", ""),
            "cat": source.get("cat", "社会"),
        })
        if len(items) >= MAX_PER_SOURCE:
            break
    return items


def parse_sina(text, source):
    """新浪滚动接口：JSON，字段 title/url/intro/ctime。"""
    items = []
    try:
        data = json.loads(text)
    except Exception:
        return items
    rows = (((data.get("result") or {}).get("data")) or [])
    for row in rows:
        title = clean(row.get("title", ""))
        url = row.get("url") or row.get("wapurl") or ""
        summary = truncate(clean(row.get("intro", "") or row.get("summary", "")), SUMMARY_LIMIT)
        date = to_date(str(row.get("ctime", "")))
        if not title or not url:
            continue
        if len(summary) < source.get("min_summary", MIN_SUMMARY) or blocked(title, summary):
            continue
        items.append({
            "title": title[:120],
            "url": norm_url(url),
            "summary": summary,
            "date": date or datetime.now(TZ).strftime("%Y-%m-%d"),
            "source": source.get("name", ""),
            "cat": source.get("cat", "社会"),
        })
        if len(items) >= MAX_PER_SOURCE:
            break
    return items


# ---------- 主流程 ----------
def load_sources():
    with open(SRC_FILE, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg.get("sources", [])


def load_existing():
    if not os.path.exists(OUT_FILE):
        return []
    try:
        with open(OUT_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("articles", [])
    except Exception:
        return []


def main():
    sources = load_sources()
    fresh, errors = [], []

    for src in sources:
        if not src.get("enabled", True):
            continue
        url = src.get("url", "")
        try:
            text = http_get(url)
            if src.get("type") == "sina":
                got = parse_sina(text, src)
            else:
                got = parse_feed(text, src)
            print("[OK]   %-16s %d 条" % (src.get("name", url), len(got)))
            fresh.extend(got)
        except urllib.error.HTTPError as e:
            errors.append("%s: HTTP %s" % (src.get("name", url), e.code))
            print("[FAIL] %-16s HTTP %s" % (src.get("name", url), e.code))
        except Exception as e:
            errors.append("%s: %s" % (src.get("name", url), e.__class__.__name__))
            print("[FAIL] %-16s %s" % (src.get("name", url), e))

    # 新旧合并：按 url 去重，新的优先
    merged, seen = [], set()
    for art in fresh + load_existing():
        key = norm_url(art.get("url", "")) or art.get("title", "")
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(art)

    # 只保留最近 KEEP_DAYS 天
    limit_day = (datetime.now(TZ) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    merged = [a for a in merged if (a.get("date") or "") >= limit_day]
    merged.sort(key=lambda a: a.get("date", ""), reverse=True)
    merged = merged[:MAX_TOTAL]

    payload = {
        "updated": datetime.now(TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "count": len(merged),
        "errors": errors,
        "articles": merged,
    }
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    print("\n合计 %d 条已写入 articles.json" % len(merged))
    if not merged:
        print("警告：一条都没抓到，请检查 sources.json 里的源。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
