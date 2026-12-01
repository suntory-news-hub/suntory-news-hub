"""公開日の検証。

Google News RSS の日付は「Googleが記事を見つけた日」であり、古い記事が
再クロールされると最近の日付で配信されることがある（例：ウォーカープラスの
2009年の記事の画像ページが「昨日の記事」として出てくる）。

そこで記事ごとに元ページを開き、ページ自身が示す公開日を読み取って補正する。
  1. Google Newsのリンクを元記事のURLに変換（googlenewsdecoder）
  2. 元ページから公開日を抽出（構造化データ → metaタグ → <time>タグ の順）
  3. ページの公開日がRSSの日付より明らかに古ければ、そちらを採用

注意：ウォーカープラス等の meta[name=pubdate] は「閲覧時刻」が入るため使わない。
"""
import json
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from googlenewsdecoder import gnewsdecoder
except ImportError:  # ライブラリが無くても全体は止めない
    gnewsdecoder = None

JST = timezone(timedelta(hours=9))
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# ページの日付がRSSの日付よりこれ以上古ければ「古い記事の再配信」とみなす
STALE_THRESHOLD = timedelta(days=3)


# ----------------------------------------------------------------------
# 1. Google News → 元記事URL
# ----------------------------------------------------------------------
def resolve_url(gnews_url):
    if "news.google.com" not in gnews_url:
        return gnews_url
    if gnewsdecoder is None:
        return None
    try:
        r = gnewsdecoder(gnews_url, interval=0.3)
        if r.get("status") or r.get("success"):
            return r.get("decoded_url")
    except Exception:
        pass
    return None


# ----------------------------------------------------------------------
# 2. 元ページから公開日を抽出
# ----------------------------------------------------------------------
def _fetch(url, limit=600_000):
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "ja"})
    with urllib.request.urlopen(req, timeout=15) as res:
        raw = res.read(limit)
        charset = res.headers.get_content_charset() or "utf-8"
    for enc in (charset, "utf-8", "cp932", "euc-jp"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


_ISO_RE = re.compile(
    r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T\s](\d{1,2}):(\d{2})(?::(\d{2}))?)?"
    r"(Z|[+-]\d{2}:?\d{2})?")
_JA_RE = re.compile(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日(?:[^\d<]{0,6}?(\d{1,2})[:：時](\d{2}))?")


def _to_dt(text):
    """文字列から日時を1つ取り出す（タイムゾーン無しは日本時間とみなす）。"""
    if not text:
        return None
    m = _ISO_RE.search(text)
    if m:
        y, mo, d, hh, mm, ss, tz = m.groups()
        tzinfo = JST
        if tz:
            if tz == "Z":
                tzinfo = timezone.utc
            else:
                sign = 1 if tz[0] == "+" else -1
                tz = tz[1:].replace(":", "")
                tzinfo = timezone(sign * timedelta(hours=int(tz[:2]), minutes=int(tz[2:])))
        try:
            return datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0), tzinfo=tzinfo)
        except ValueError:
            return None
    m = _JA_RE.search(text)
    if m:
        y, mo, d, hh, mm = m.groups()
        try:
            return datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), tzinfo=JST)
        except ValueError:
            return None
    return None


def _jsonld_dates(html):
    out = []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        for m in re.finditer(r'"datePublished"\s*:\s*"([^"]+)"', block):
            out.append(m.group(1))
    return out


_META_KEYS = (
    "article:published_time", "og:article:published_time", "datePublished",
    "date", "publishdate", "publish-date", "dc.date", "dc.date.issued",
    "sailthru.date", "parsely-pub-date", "cxenseparse:recs:publishtime",
)


def _meta_dates(html):
    out = []
    for tag in re.findall(r"<meta\b[^>]+>", html, re.I):
        key = re.search(r'(?:property|name|itemprop)\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        val = re.search(r'content\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        if key and val and key.group(1).strip().lower() in _META_KEYS:
            out.append(val.group(1))
    return out


def _time_tag_dates(html):
    out = []
    for attrs, inner in re.findall(r"<time\b([^>]*)>(.*?)</time>", html, re.S | re.I)[:5]:
        dt = re.search(r'datetime\s*=\s*["\']([^"\']+)["\']', attrs, re.I)
        out.append(dt.group(1) if dt else re.sub(r"<[^>]+>", "", inner))
    return out


def extract_published(html):
    """ページが示す公開日を返す。見つからなければ None。"""
    for source in (_jsonld_dates, _meta_dates, _time_tag_dates):
        dates = [d for d in (_to_dt(x) for x in source(html)) if d and d.year >= 1995]
        if dates:
            return min(dates)
    return None


# ----------------------------------------------------------------------
# 3. 記事の日付を補正
# ----------------------------------------------------------------------
def verify(article, rss_date):
    """article を検証して補正後の日付を返す。

    article に realUrl / pageDate / verified を書き込む。
    rss_date は RSS 由来の日時（datetime）。
    """
    article["verified"] = True
    real = resolve_url(article["url"])
    if not real:
        return rss_date
    article["realUrl"] = real
    try:
        page_date = extract_published(_fetch(real))
    except Exception:
        return rss_date
    if not page_date:
        return rss_date
    article["pageDate"] = page_date.isoformat()
    if rss_date - page_date > STALE_THRESHOLD:
        article["rssDate"] = rss_date.isoformat()
        return page_date
    return rss_date


def verify_many(articles, parse_date, budget, deadline_sec=900):
    """未検証の記事を新しい順に最大 budget 件検証する。"""
    started = time.time()
    # verified が False の記事（今回新しく入ってきた記事）だけを確認する
    targets = [a for a in articles if a.get("verified") is False][:budget]
    fixed = done = 0
    for a in targets:
        if time.time() - started > deadline_sec:
            print(f"    時間切れのため残り{len(targets) - done}件は次回に確認")
            break
        done += 1
        before = parse_date(a["publishedAt"])
        after = verify(a, before)
        if after != before:
            a["publishedAt"] = after.isoformat()
            fixed += 1
            print(f"    日付補正: {before:%Y-%m-%d} → {after:%Y-%m-%d}  {a['title'][:40]}")
    return done, fixed
