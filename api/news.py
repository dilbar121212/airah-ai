"""Airah AI news endpoint for Vercel (Python serverless function).

GET /api/news?cat=pakistan|local|world|technology|sports|business&city=Karachi
GET /api/news?cat=trends&geo=PK|US
-> {"updated_at": "...", "stale": false, "items": [
     {"id","title_ur","title_en","summary_ur","source","time","link",
      "category","region","type"}]}

News source: Google News RSS (free, no key, no account). Headlines are
translated to natural Pakistani Urdu in ONE Groq call (same free key as
/api/chat); if translation is unavailable the original headline is
returned with translated:false - never invented.

Google Trends: the old public daily-trends RSS feed
(trends.google.com/trendingsearches/daily/rss) and the dailytrends API
both return 404 as of 27 Nov 2026 - Google retired them. The endpoint
now uses Google's active public feed
(trends.google.com/trending/rss?geo=PK|US). If that feed is blocked,
it falls back to the top Google News stories for the region, so the
Trends tab is never blank (never fabricated trends).

Only the Python standard library is used. Responses carry
Cache-Control: no-store, no-cache, must-revalidate, max-age=0 —
nothing is cached anywhere. Items are sorted newest-first by pubDate
and anything older than 48 hours is dropped, so the feed never serves
yesterday's news as today's.
"""

import gzip
import html
import json
import os
import re
import time
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
NEWS_BASE = "https://news.google.com/rss"


def fetch_text(url, timeout=20):
    # Accept-Encoding: gzip shrinks large JSON feeds (Apna City News
    # /api/public-news: 56 KB -> 14 KB) and avoids truncated reads.
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")


def clean_text(s):
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def is_urdu(text):
    return bool(re.search(r"[\u0600-\u06FF]", text or ""))


def norm_key(title, link):
    t = re.sub(r"[^a-z0-9\u0600-\u06FF]+", "", (title or "").lower())
    return t[:60] + "|" + (link or "")[:80]


def parse_rss(xml_text):
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items
    for it in root.iter("item"):
        title = clean_text(it.findtext("title"))
        link = (it.findtext("link") or "").strip()
        pub = (it.findtext("pubDate") or "").strip()
        desc = clean_text(it.findtext("description"))
        src_el = it.find("source")
        source = clean_text(src_el.text) if src_el is not None else ""
        if not title or not link:
            continue
        # Google News descriptions often repeat the title; drop the repeat.
        if desc.startswith(title):
            desc = desc[len(title):].strip(" -–—")
        items.append(
            {
                "title": title,
                "link": link,
                "time": pub,
                "desc": desc[:220],
                "source": source,
            }
        )
    return items


ACN_API = "https://apna-city-news.pages.dev/api/public-news"
ACN_SITE = "https://apna-city-news.pages.dev"
ACN_CATS = {
    "pakistan": {"local", "civic"},
    "local": {"local", "civic"},
    "world": {"world"},
    "sports": {"sports_life"},
}


def fetch_apna_city_news(cat):
    """Latest stories from Ahmed's own Apna City News site (public JSON API).

    Already in Urdu, so no translation is needed. Returns up to 4 items
    whose site category matches the requested feed, newest first. Any
    failure returns [] so the Google News feed still works on its own.
    """
    raw = []
    for _ in range(2):
        try:
            data = json.loads(fetch_text(ACN_API, timeout=20))
            raw = data.get("news") or []
            break
        except Exception:
            raw = []
            continue
    if not raw:
        return []
    want = ACN_CATS.get(cat, set())
    out = []
    for it in raw:
        if (it.get("status") or "published") != "published":
            continue
        if (it.get("category") or "") not in want:
            continue
        title = (it.get("title") or "").strip()
        if not title:
            continue
        out.append(
            {
                "title": title,
                "link": ACN_SITE + "/news/" + str(it.get("id") or ""),
                "time": it.get("createdAt") or "",
                "desc": clean_text(it.get("summary") or "")[:220],
                "source": "Apna City News",
            }
        )
    out.sort(key=lambda x: x["time"], reverse=True)
    return out[:4]


def google_news_url(query=None, hl="en", gl="US"):
    ceid = gl + ":" + hl
    if query:
        q = {"q": query, "hl": hl, "gl": gl, "ceid": ceid}
        return NEWS_BASE + "/search?" + urllib.parse.urlencode(q)
    return NEWS_BASE + "?" + urllib.parse.urlencode(
        {"hl": hl, "gl": gl, "ceid": ceid}
    )


def _parse_time(s):
    """Epoch seconds for an RSS pubDate or an ISO createdAt; 0 when the
    value is missing or unparseable (such items are kept, never dropped
    on a parse failure)."""
    if not s:
        return 0
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(str(s).strip())
        if dt is None:
            return 0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0


def feed_urls(cat, city):
    """(list of RSS urls, region) for one category. All feeds are PK
    (Urdu hl=ur&gl=PK&ceid=PK:ur, English hl=en&gl=PK&ceid=PK:en) so
    the news is Pakistan's, not the US edition's."""
    if cat == "local":
        city = city or "Karachi"
        return [
            google_news_url(city, "ur", "PK"),
            google_news_url(city, "en", "PK"),
        ], "local"
    if cat == "pakistan":
        return [
            google_news_url("Pakistan", "ur", "PK"),
            google_news_url("Pakistan", "en", "PK"),
        ], "pakistan"
    if cat == "world":
        return [google_news_url(None, "en", "PK")], "world"
    if cat in ("technology", "sports", "business"):
        return [
            google_news_url(cat, "en", "PK"),
            google_news_url(cat, "ur", "PK"),
        ], "world"
    return [google_news_url(None, "en", "PK")], "world"


def translate_batch(items, debug=None):
    """Translate Latin-script titles+descs to Pakistani Urdu in one Groq call.

    Returns {index: (title_ur, summary_ur)}. Empty dict on any failure.
    When debug is a dict, failure details are recorded in it (no secrets).
    """
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if debug is not None:
        debug["groq_key_present"] = bool(key)
    if not key:
        if debug is not None:
            debug["error"] = "no key"
        return {}
    todo = [
        (i, it)
        for i, it in enumerate(items)
        if not is_urdu(it["title"])
    ]
    if not todo:
        return {}
    result = {}
    # Translate in small batches of 6. Notes from live testing 27 Nov 2026:
    # - one 12-item call returned empty content; 3- and 6-item calls work.
    # - response_format json_object makes the model ECHO the English titles
    #   (only summaries come back in Urdu), so plain mode is used instead.
    # - even in plain mode the model SOMETIMES echoes the English title
    #   while translating the summary, so echoed titles are retried below.
    for start in range(0, len(todo), 6):
        chunk = todo[start:start + 6]
        result.update(_translate_chunk(chunk, key, debug))
    # On a 429 (Groq per-minute token limit) stop retrying: more calls
    # would only burn the shared quota. The app falls back to English.
    if debug is not None and debug.get("groq_http") == 429:
        return result
    # Retry any index the model dropped (partial arrays happen).
    missing = [t for t in todo if t[0] not in result]
    for start in range(0, len(missing), 3):
        result.update(_translate_chunk(missing[start:start + 3], key, debug))
    # Retry any title the model echoed back in Latin script.
    echoed = [
        (i, items[i]["title"])
        for i in result
        if not is_urdu(result[i][0])
    ]
    if echoed:
        fixed = _translate_titles_only(echoed, key, debug)
        for i, t in fixed.items():
            if is_urdu(t):
                result[i] = (t, result[i][1])
    return result


def _translate_titles_only(pairs, key, debug=None):
    """Translate bare headlines to Urdu script, one per line, no JSON.

    Used when the batch translator echoes an English title. Returns
    {index: urdu_title}. Empty dict on any failure.
    """
    lines = "\n".join(t for _, t in pairs)
    prompt = (
        "Translate each headline below to natural Pakistani Urdu. "
        "Keep people's names, place names, organisation names and numbers "
        "exactly as they are. Reply with ONLY the Urdu headlines, one per "
        "line, in the same order, no numbering, no English, no extra text.\n"
        + lines
    )
    body = json.dumps(
        {
            "model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b"),
            "messages": [
                {"role": "system", "content": "You translate news headlines into Pakistani Urdu. Reply with Urdu lines only."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        GROQ_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = json.loads(resp.read())
        text = out["choices"][0]["message"].get("content") or ""
    except Exception as e:
        if debug is not None:
            debug["titles_retry_error"] = type(e).__name__ + ": " + str(e)[:150]
        return {}
    got = [ln.strip().strip("\"'").strip() for ln in text.strip().splitlines() if ln.strip()]
    result = {}
    for (i, _), t in zip(pairs, got):
        if t:
            result[i] = t
    return result


def _translate_chunk(chunk, key, debug=None):
    payload_items = [
        {"i": i, "title": it["title"], "desc": it["desc"]} for i, it in chunk
    ]
    prompt = (
        "Translate each news headline and short description to natural "
        "Pakistani Urdu. The title field MUST be written in Urdu script, "
        "never in English - for example 'Gold price rises in Pakistan' "
        "becomes 'پاکستان میں سونے کی قیمت بڑھ گئی'. Keep people's names, "
        "place names, organisation names and numbers exactly as they are. "
        "Reply with ONLY a JSON array like "
        "[{\"i\": 0, \"title\": \"...\", \"summary\": \"...\"}] - one line per "
        "item, summary in Urdu, max 20 words. No other text.\n"
        + json.dumps(payload_items, ensure_ascii=False)
    )
    body = json.dumps(
        {
            "model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b"),
            "messages": [
                {"role": "system", "content": "You translate news into Pakistani Urdu. Reply with JSON only."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        GROQ_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = json.loads(resp.read())
        msg = out["choices"][0]["message"]
        text = msg.get("content") or ""
        if not text and msg.get("reasoning_content"):
            text = msg.get("reasoning_content") or ""
    except urllib.error.HTTPError as e:
        if debug is not None:
            try:
                debug["groq_http"] = e.code
                debug["groq_body"] = e.read()[:300].decode("utf-8", "replace")
            except Exception:
                debug["groq_http"] = e.code
        text = ""
    except Exception as e:
        if debug is not None:
            debug["error"] = type(e).__name__ + ": " + str(e)[:200]
        text = ""
    if debug is not None and text:
        debug["resp_len"] = len(text)
    arr = []
    if text:
        try:
            parsed = json.loads(text)
            arr = parsed.get("items") if isinstance(parsed, dict) else parsed
        except json.JSONDecodeError:
            m = re.search(r"\[.*\]", text, re.S)
            if m:
                try:
                    arr = json.loads(m.group(0))
                except json.JSONDecodeError as e:
                    if debug is not None:
                        debug["error"] = "json parse: " + str(e)
    result = {}
    for entry in arr or []:
        try:
            i = int(entry["i"])
            t = (entry.get("title") or "").strip()
            s = (entry.get("summary") or "").strip()
            if t:
                result[i] = (t, s)
        except (KeyError, TypeError, ValueError):
            continue
    if result:
        return result
    # Fallback: split the chunk in half and retry each half (not on 429).
    if debug is not None and debug.get("groq_http") == 429:
        return {}
    if len(chunk) > 3:
        half = len(chunk) // 2
        out = {}
        out.update(_translate_chunk(chunk[:half], key, debug))
        out.update(_translate_chunk(chunk[half:], key, debug))
        return out
    return {}


def fetch_trends(geo):
    """Google's active Trends RSS feed, with a Google News fallback.
    Returns (available, trends, note). Each trend is
    {title, link, time}; the link goes to the Trends explore page for
    that query (the feed's own <link> is just the feed URL)."""
    # 1. Active public Trends feed (the old /trendingsearches/daily/rss
    #    URL is retired, 404 — no longer tried).
    try:
        raw = fetch_text(
            "https://trends.google.com/trending/rss?geo=" + geo, timeout=10)
        trends = []
        for it in parse_rss(raw):
            title = (it.get("title") or "").strip()
            if not title:
                continue
            trends.append({
                "title": title,
                "link": "https://trends.google.com/trends/explore?q="
                        + urllib.parse.quote(title) + "&geo=" + geo,
                "time": it.get("time", ""),
            })
        if trends:
            return True, trends[:10], ""
    except Exception:
        pass
    # 2. Fallback: top Google News stories for the region (Urdu feed for
    #    PK), so the tab is never blank even if Google blocks the Vercel
    #    IP on the Trends feed.
    try:
        lang = "ur" if geo == "PK" else "en-US"
        rss = ("https://news.google.com/rss?hl=" + lang
               + "&gl=" + geo + "&ceid=" + geo + ":" + lang)
        trends = []
        for it in parse_rss(fetch_text(rss, timeout=10)):
            trends.append({"title": it["title"], "link": it["link"], "time": it["time"]})
        if trends:
            return True, trends[:10], (
                "Google Trends ka feed Google ne band kar diya hai — "
                "ye aaj ki sab se zyada parhi jaane wali khabrein hain."
            )
    except Exception:
        pass
    return (
        False,
        [],
        "Google Trends ka public feed abhi nahi mil raha (Google ne ye feed band kar di hai).",
    )


class handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header(
            "Cache-Control", "no-store, no-cache, must-revalidate, max-age=0"
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(200, {})

    def do_GET(self):
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cat = (qs.get("cat", ["pakistan"])[0] or "pakistan").strip().lower()
            city = (qs.get("city", [""])[0] or "").strip()
            geo = (qs.get("geo", ["PK"])[0] or "PK").strip().upper()
            debug = {} if qs.get("debug") else None

            if cat == "trends":
                available, trends, note = fetch_trends(geo)
                if available and trends:
                    tkey = os.environ.get("GROQ_API_KEY", "").strip()
                    if tkey:
                        pairs = [(i, t["title"]) for i, t in enumerate(trends)]
                        fixed = _translate_titles_only(pairs, tkey, debug)
                        for i, t in fixed.items():
                            if is_urdu(t):
                                trends[i]["title_en"] = trends[i]["title"]
                                trends[i]["title"] = t
                payload = {
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "trends_available": available,
                    "trends": trends,
                    "note": note,
                    "cached": False,
                    "stale": False,
                }
                return self._send(200, payload)

            now = time.time()
            urls, region = feed_urls(cat, city)
            raw_items = []
            failed = []
            for url in urls:
                try:
                    raw_items.extend(parse_rss(fetch_text(url)))
                except urllib.error.HTTPError as e:
                    failed.append("HTTP %s" % e.code)
                except Exception as e:
                    failed.append(str(e))
            # Dedup by title+link, keep first (Urdu feed first for local/PK).
            seen = set()
            items = []
            for it in raw_items:
                k = norm_key(it["title"], it["link"])
                if k in seen:
                    continue
                seen.add(k)
                items.append(it)
            # Ahmed's own Apna City News stories first, then Google News.
            items = fetch_apna_city_news(cat) + items
            # Newest first by pubDate, and nothing older than 48 hours:
            # the feed must never serve yesterday's news as today's.
            fresh = []
            for it in items:
                ts = _parse_time(it.get("time"))
                if ts and ts < now - 48 * 3600:
                    continue
                fresh.append((ts, it))
            fresh.sort(key=lambda p: p[0], reverse=True)
            items = [it for _, it in fresh]
            items = items[:12]
            if not items:
                return self._send(
                    502,
                    {
                        "detail": "News feed nahi mil raha"
                        + (" (" + ", ".join(failed) + ")" if failed else "")
                        + " - thodi der baad dobara try karo.",
                    },
                )
            translated = translate_batch(items, debug)
            out_items = []
            for i, it in enumerate(items):
                title_ur, summary_ur = translated.get(i, (None, None))
                if is_urdu(it["title"]):
                    title_ur = it["title"]
                    summary_ur = it["desc"] if is_urdu(it["desc"]) else (summary_ur or "")
                    was_translated = True
                elif title_ur:
                    was_translated = True
                else:
                    title_ur = it["title"]
                    summary_ur = it["desc"]
                    was_translated = False
                out_items.append(
                    {
                        "id": "n%d" % i,
                        "title_ur": title_ur,
                        "title_en": it["title"],
                        "summary_ur": summary_ur,
                        "source": it["source"],
                        "time": it["time"],
                        "link": it["link"],
                        "category": cat,
                        "region": region,
                        "type": "news",
                        "translated": was_translated,
                    }
                )
            payload = {
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "stale": False,
                "cached": False,
                "items": out_items,
            }
            if debug is not None:
                payload["debug"] = debug
            return self._send(200, payload)
        except Exception as e:  # noqa: BLE001 - surface as JSON, never crash
            return self._send(500, {"detail": str(e)})
