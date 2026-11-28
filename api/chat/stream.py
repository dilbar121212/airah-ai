"""Airah AI streaming chat endpoint for Vercel (Python serverless function).

POST /api/chat/stream  {"message": "...", "language": "ur|en|auto",
                        "history": [{"role": "user"|"assistant", "content": "..."}]}
-> plain-text chunks (no JSON), as the provider generates them.

Same body and same history/limit rules as /api/chat (Nov 2026 upgrade).
The frontend tries this endpoint first and falls back to /api/chat when
it is unavailable, so an older client keeps working.

Live grounding: same as /api/chat — EVERY message except a bare greeting
is searched first (no keyword filter), the query is translated to
English when needed, and Tavily's answer + snippets are injected with
today's date and a strict use-the-live-results rule (see api/chat.py).

Rate limit: same Upstash rule as /api/chat (20 requests / 60s per IP,
fail-open without env vars); over the limit the endpoint answers 429
with {"detail": "rate_limited"}.

Groq streams Server-Sent Events: lines like
  data: {"choices": [{"delta": {"content": "Hello"}}]}
ending with `data: [DONE]`. Each text delta is written to the response
and flushed at once.

Only the Python standard library is used (no requirements.txt needed).
"""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
DEFAULT_SYSTEM = (
    "You are Airah, a helpful multilingual personal AI assistant. "
    "Reply in the user's language. "
    "Use Pakistani Urdu only — never use Hindi words or Hindi phrasing "
    "(never write words like 'yadi', 'kripya', 'samay'). "
    "If the user writes in Roman Urdu, reply in Roman Urdu using Pakistani "
    "Urdu words. If the user writes in Urdu script, reply in Urdu script."
)

MAX_MSG = 4000  # characters per message
MAX_HISTORY = 20  # last N messages kept
RATE_LIMIT = 20  # requests per window, per IP
RATE_WINDOW = 60  # seconds


def clean_history(history):
    out = []
    for m in (history or [])[-MAX_HISTORY:]:
        role = m.get("role") if isinstance(m, dict) else None
        text = str(m.get("content", ""))[:MAX_MSG] if isinstance(m, dict) else ""
        if role in ("user", "assistant") and text.strip():
            out.append({"role": role, "content": text})
    return out


def clean_message(message):
    return str(message or "").strip()[:MAX_MSG]


# ---- Live web search grounding (Nov 2026) ----
# Groq's model knowledge ends in 2024, so when a question needs current
# info we fetch fresh snippets and inject them into the system prompt.
# Fail-open: any search error just means no grounding (old behaviour).
# Only the Python standard library is used (no new dependencies).
# (Same helper as api/chat.py — the two endpoints stay self-contained.)

# Words that mark a message as a follow-up to something said before
# ('us ka data hai?', 'aur batao', 'last wala sawal') — bare 'aur' is
# deliberately NOT here: it starts too many fresh requests.
FOLLOWUP_RE = re.compile(
    r"last|pehle wala|upar wala|aur batao|detail|phir|"
    r"us ka|is ka|uska|iska|"
    r"لاسٹ|پہلے والا|اوپر والا|اور بتاؤ|مزید|تفصیل|پھر|اس کا|اس کے",
    re.IGNORECASE,
)
# for Urdu-script queries under en-PK, so retry in English when needed).
_EN_NEWS_MAP = (
    ("وزیراعظم", "Prime Minister of Pakistan"),
    ("وزیر اعظم", "Prime Minister of Pakistan"),
    ("پی ایم", "Prime Minister of Pakistan"),
    ("پرائم منسٹر", "Prime Minister of Pakistan"),
    ("صدر", "President of Pakistan"),
    ("سونا", "gold price Pakistan"),
    ("ڈالر", "dollar rate Pakistan"),
    ("پیٹرول", "petrol price Pakistan"),
    ("موسم", "Pakistan weather"),
    ("کرکٹ", "Pakistan cricket"),
    ("الیکشن", "Pakistan election"),
    ("خبر", "Pakistan news"),
    ("khabar", "Pakistan news"),
    ("khabrein", "Pakistan news"),
    ("khabren", "Pakistan news"),
    ("sona", "gold price Pakistan"),
    ("sone", "gold price Pakistan"),
    ("wazir-e-azam", "Prime Minister of Pakistan"),
    ("wazireazam", "Prime Minister of Pakistan"),
    ("wazir azam", "Prime Minister of Pakistan"),
    # Whereabouts of public figures: an Urdu name query returns thin /
    # confused Tavily results (it once matched a random namesake on
    # LinkedIn), so map the top names to English 'whereabouts' queries.
    ("عمران خان", "Imran Khan whereabouts current 2026"),
    ("نواز شریف", "Nawaz Sharif whereabouts current 2026"),
    ("مریم نواز", "Maryam Nawaz current 2026"),
    ("بلاول بھٹو", "Bilawal Bhutto current 2026"),
)

GROUNDING_BUDGET = 5.0  # seconds, total, for all live lookups
WIKI_UA = "AirahAI/1.0 (contact: silkylineai@gmail.com)"
TAVILY_URL = "https://api.tavily.com/search"


def _tavily_snippets(query, key, deadline):
    """Live results from the Tavily Search API (free Researcher plan:
    1,000 credits/month, no card; basic search = 1 credit). Returns
    (answer, [(title, snippet, date)]) — ('', []) on any failure (bad
    key, no credits, timeout), so the caller falls back to the free RSS
    sources. `answer` is Tavily's generated direct answer to the query
    (e.g. 'As of today, 2026-11-28, the Prime Minister of Pakistan is
    Shehbaz Sharif.') — it settles the question in one sentence, which
    is what the model needs when the user's message names two different
    people and the snippets alone are too thin to adjudicate."""
    body = json.dumps(
        {
            "query": query[:300],
            "search_depth": "basic",
            "max_results": 5,
            "include_answer": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        TAVILY_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_time_left(deadline)) as resp:
            data = json.loads(resp.read())
    except Exception:
        return "", []
    answer = (data.get("answer") or "").strip()
    out = []
    for r in (data.get("results") or [])[:4]:
        title = (r.get("title") or "").strip()
        content = (r.get("content") or "").strip()
        if not title or not content:
            continue
        pub = (r.get("published_date") or "").strip()[:10]
        out.append((title, content[:300], pub))
    return answer[:600], out


def _fetch_text(url, timeout, ua):
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _time_left(deadline):
    return max(1.0, deadline - time.time())


def _search_query(message):
    """Strip question words so the message becomes a search query
    ('Who is the current Prime Minister of Pakistan?' ->
    'current Prime Minister of Pakistan')."""
    q = message or ""
    for pat in (
        r"who is", r"what is", r"where is", r"where are", r"tell me",
        r"can you tell me", r"please",
        r"mujhe", r"batao", r"bata", r"yeh", r"\bye\b", r"\bhai\b", r"\bkya\b",
        r"kon hai", r"kaun hai", r"kahan hai", r"kahan hain", r"kidhar",
        r"مجھے", r"یہ", r"بتاؤ", r"بتائو", r"کون ہے", r"کیا ہے", r"\bہے\b",
        r"کہاں", r"کدھر", r"\bہیں\b", r"ٹائم", r"\bاس\b", r"اچھا",
        r"کہ", r"\bوہ\b", r"\bنام\b", r"\?", r"؟",
    ):
        q = re.sub(pat, " ", q, flags=re.IGNORECASE)
    q = re.sub(r"\s+", " ", q).strip()
    return q or message


def _news_snippets(query, deadline):
    """Top Google News RSS items (free, no key). Returns
    [(title, snippet, pubDate)] — [] on any failure."""
    q = urllib.parse.quote_plus(query[:200])
    if query.strip().lower() == "pakistan news":
        # Generic 'latest news' request: the search feed ranks by relevance
        # and can surface years-old items, so use the top-stories feed.
        url = "https://news.google.com/rss?hl=en-PK&gl=PK&ceid=PK:en"
    else:
        url = ("https://news.google.com/rss/search?q=" + q
               + "&hl=en-PK&gl=PK&ceid=PK:en")
    try:
        data = _fetch_text(url, _time_left(deadline), USER_AGENT)
        root = ET.fromstring(data)
    except Exception:
        return []
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        pub = (item.findtext("pubDate") or "").strip()[:16]
        desc = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
        desc = re.sub(r"\s+", " ", desc).strip()
        out.append((title, desc[:300], pub))
        if len(out) >= 4:
            break
    return out


def _english_news_query(message):
    low = message.lower()
    for key, eng in _EN_NEWS_MAP:
        if re.search(r"[\u0600-\u06FF]", key):
            # Urdu-script key: plain substring match.
            if key.lower() in low:
                return eng
        elif re.search(r"\b" + re.escape(key.lower()) + r"\b", low):
            # Latin key: whole-word match (so 'sona' never fires on 'persona').
            return eng
    return None


def _wiki_snippets(message, deadline):
    """One Wikipedia summary (ur.wikipedia.org for Urdu-script questions,
    en.wikipedia.org otherwise). Returns [(title, extract)]."""
    base = ("ur.wikipedia.org" if re.search(r"[\u0600-\u06FF]", message)
            else "en.wikipedia.org")
    q = urllib.parse.quote_plus(message[:200])
    try:
        data = json.loads(_fetch_text(
            "https://" + base + "/w/api.php?action=query&list=search"
            "&srsearch=" + q + "&format=json&srlimit=1",
            _time_left(deadline), WIKI_UA))
        hits = (data.get("query") or {}).get("search") or []
        if not hits:
            return []
        title = hits[0].get("title") or ""
        if not title:
            return []
        t = urllib.parse.quote(title.replace(" ", "_"))
        s = json.loads(_fetch_text(
            "https://" + base + "/api/rest_v1/page/summary/" + t,
            _time_left(deadline), WIKI_UA))
    except Exception:
        return []
    extract = (s.get("extract") or "").strip()
    return [(title, extract[:600])] if extract else []


def _today_pk():
    return datetime.now(timezone(timedelta(hours=5))).strftime("%A, %d %B %Y")


# A bare greeting / thanks / farewell is the ONLY message that skips the
# live search. Anything longer (a greeting + a question) is searched.
_GREETING_RE = re.compile(
    r"^\s*(salam|assalamu?\s+alaikum|aoa|hi+|hello+|hey+|adaab|"
    r"shukriya|thanks?|thank\s+you|bye+|allah\s+hafiz|khuda\s+hafiz|"
    r"good\s+(morning|afternoon|evening|night)|subah\s+bakhair|"
    r"shab\s+bakhair|kya\s+haal\s+hai|kia\s+haal\s+hai|how\s+are\s+you)"
    r"[\s.!?]*$",
    re.IGNORECASE,
)


def _is_greeting(message):
    """True only for a bare greeting / thanks / farewell."""
    return bool(_GREETING_RE.match(message or ""))


def _translate_query(message, groq_key, deadline):
    """Convert a non-English user question into a short English web
    search query (4-6 words) with one fast Groq call. Returns '' on any
    failure — the caller falls back to the map / stripped query. Tavily
    works poorly on raw Urdu script, so this runs before Tavily whenever
    the map has no English query for the question."""
    if not groq_key or not re.search(r"[\u0600-\u06FF]", message or ""):
        return ""
    body = json.dumps(
        {
            "model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b"),
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Convert this user question into a short English "
                        "web search query of 4-6 words. Reply with ONLY "
                        "the query, no explanation, no quotes.\nQuestion: "
                        + (message or "")[:300]
                    ),
                }
            ],
            "temperature": 0,
            # gpt-oss-20b is a reasoning model: with max_tokens=40 the
            # reply is all reasoning and content comes back empty, so
            # give it room (200) and keep reasoning short (low).
            "reasoning_effort": "low",
            "max_tokens": 200,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        GROQ_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + groq_key,
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            req, timeout=min(2.0, _time_left(deadline))
        ) as resp:
            out = json.loads(resp.read())
        q = (out["choices"][0]["message"]["content"] or "").strip()
        q = q.strip("\"'").rstrip("?.").split("\n")[0].strip()
        return q[:100] if q else ""
    except Exception:
        return ""


def _grounding_block(message, history=None, groq_key=None):
    """Fresh-context block for the system prompt + (source, query used),
    as (block, source, query) — ('', 'none', None) when no grounding ran.

    Search policy (Nov 2026, owner's strict rule): ALWAYS search first,
    for every message except a bare greeting / thanks / farewell. No
    keyword guessing — the old trigger list missed real questions
    ('Imran Khan kahan hain' had no trigger word, so it got a
    hallucinated 'London' answer with no search at all). A follow-up
    ('aur batao', 'last wala sawal') reuses the last non-greeting user
    question as the search query.

    The search query sent to Tavily is ALWAYS English: the map covers the
    top entities; otherwise one fast Groq call translates the Urdu/Roman
    Urdu question into a 4-6 word English query; otherwise the stripped
    query + ' current 2026'. Raw Urdu queries return thin/confused Tavily
    results (once matched a random namesake on LinkedIn).

    `source` is 'tavily' | 'news' | 'wiki' | 'none'; /api/chat returns it
    as `grounding_source`, plus `tavily_key_loaded` (bool, never the key)
    and the exact `search_query`, so a live test can prove which source
    ran and what was searched.

    `history` is the cleaned conversation history (list of {role, content}).
    A follow-up reuses the last non-greeting user question — otherwise the
    model answers a follow-up from its 2024 weights even though the
    previous turn was grounded (the LIVE CONTEXT block lives only in that
    turn's system prompt, never in the history the app sends)."""
    msg = message or ""
    if _is_greeting(msg):
        return "", "none", None
    query = None
    if history and FOLLOWUP_RE.search(msg):
        users = [m for m in (history or [])
                 if isinstance(m, dict) and m.get("role") == "user"]
        for m in reversed(users[-6:]):
            text = str(m.get("content") or "")
            if text and not _is_greeting(text):
                query = text
                break
    if query is None:
        query = msg
    deadline = time.time() + GROUNDING_BUDGET
    lines = []
    source = "none"
    query_used = None
    search_q = _search_query(query)
    has_urdu = bool(re.search(r"[\u0600-\u06FF]", search_q))
    # Best English query: map first, else one fast Groq translation.
    eng = _english_news_query(query)
    translated = ""
    if not eng and has_urdu and groq_key:
        translated = _translate_query(query, groq_key, deadline)
    search_en = eng or translated or None
    tavily_q = search_en or (search_q + " current 2026" if has_urdu else search_q)
    news_q = search_en or search_q
    # 1. Tavily first when its key is set (direct answer + best
    #    snippets, 1 free credit per search). Any failure falls through
    #    to the free RSS sources.
    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    tavily_answer, tavily = (
        _tavily_snippets(tavily_q, tavily_key, deadline)
        if tavily_key
        else ("", [])
    )
    if tavily_answer:
        lines.append("- (Tavily direct answer) " + tavily_answer)
    for title, desc, pub in tavily[:4]:
        lines.append("- (Tavily, %s) %s — %s" % (pub or "live", title, desc))
    if lines:
        source = "tavily"
        query_used = tavily_q
    if not lines:
        # 2. Free Google News RSS (no key needed).
        news = _news_snippets(news_q, deadline)
        if not news and news_q != search_q:
            news = _news_snippets(search_q, deadline)
        for title, desc, pub in news[:4]:
            lines.append("- (News, %s) %s — %s" % (pub, title, desc))
        if lines:
            source = "news"
            query_used = news_q
    if time.time() < deadline:
        for title, extract in _wiki_snippets(search_q, deadline)[:1]:
            lines.append("- (Wikipedia: %s) %s" % (title, extract))
            if source == "none":
                source = "wiki"
                query_used = search_q
    if not lines:
        return "", "none", None
    return (
        (
            "\n\n[LIVE CONTEXT — today is " + _today_pk() + " (Pakistan time).\n"
            "You MUST answer directly using the LIVE WEB SEARCH RESULTS "
            "provided below. NEVER tell the user to 'check news websites or "
            "social media'. NEVER say your knowledge is limited to 2024. "
            "Answer in the user's language (Urdu / Roman Urdu / English). "
            "If the conversation history says something different, trust these "
            "live results — the history may contain an old or wrong answer. "
            "Correct it, do not repeat it. "
            "Write personal names in Urdu script using their standard Pakistani "
            "spelling (e.g. Shehbaz Sharif = شہباز شریف, Asif Ali Zardari = "
            "آصف علی زرداری). "
            "If the results conflict, prefer the most recent dated item.\n"
            + "\n".join(lines) + "]"
        ),
        source,
        query_used,
    )


def _client_ip(handler):
    return (
        (handler.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        or "unknown"
    )


def is_limited(ip):
    """True when this IP passed RATE_LIMIT requests in the current window.

    Upstash Redis REST (free tier). Fail-open: without env vars, or on any
    error, returns False. Upstash returns INCR results as strings, so the
    count is cast to int before comparing.
    """
    url = os.environ.get("UPSTASH_REDIS_REST_URL", "").strip()
    tok = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not tok:
        return False
    key = "rl:%s:%d" % (ip, int(time.time() // RATE_WINDOW))
    try:
        payload = json.dumps([["INCR", key], ["EXPIRE", key, RATE_WINDOW]]).encode(
            "utf-8"
        )
        req = urllib.request.Request(
            url.rstrip("/") + "/pipeline",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + tok,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            out = json.loads(resp.read())
        return int(out[0].get("result", 0)) > RATE_LIMIT
    except Exception:
        return False


class handler(BaseHTTPRequestHandler):
    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send_json(200, {})

    def do_POST(self):
        try:
            if is_limited(_client_ip(self)):
                return self._send_json(429, {"detail": "rate_limited"})
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return self._send_json(400, {"detail": "Invalid JSON body"})
            message = clean_message(data.get("message"))
            if not message:
                return self._send_json(400, {"detail": "message is required"})

            key = os.environ.get("GROQ_API_KEY", "").strip()
            if not key:
                return self._send_json(
                    500,
                    {
                        "detail": (
                            "GROQ_API_KEY is not set on the server. "
                            "Add it in Vercel Settings -> Environment Variables, "
                            "then redeploy."
                        )
                    },
                )

            system = data.get("system") or DEFAULT_SYSTEM
            hist = clean_history(data.get("history"))
            ground, _, _ = _grounding_block(message, hist, key)
            if ground:
                system += ground
            else:
                # Even without live search, the model should know what day
                # it is — otherwise it falls back to its 2024 cutoff line.
                system += "\n\n[Today is " + _today_pk() + " (Pakistan time).]"
            # When live results are present, drop the model's own earlier
            # turns from the history sent to the LLM: a stale/wrong
            # assistant answer in history anchors the reply and beats the
            # live results (observed live: a Kakar answer already in the
            # chat made the model repeat Kakar even with Shehbaz Sharif
            # in the grounding block, and even after the user corrected
            # it). User turns stay, so follow-ups keep their referent.
            hist_for_llm = hist
            if ground:
                hist_for_llm = [m for m in hist if m["role"] != "assistant"]
            messages = (
                [{"role": "system", "content": system}]
                + hist_for_llm
                + [{"role": "user", "content": message}]
            )
            payload = json.dumps(
                {
                    "model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b"),
                    "messages": messages,
                    # Grounded answers are factual: low temperature keeps
                    # names/dates spelled exactly as in the live results
                    # (at 0.7 the model sometimes garbled 'Shehbaz Sharif'
                    # into 'شیباز اشرف' / 'شیحباز').
                    "temperature": 0.3 if ground else 0.7,
                    "stream": True,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                GROQ_URL,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + key,
                    "User-Agent": USER_AGENT,
                },
                method="POST",
            )
            # Groq's gpt-oss model sometimes answers a plain chat call
            # with a tool call instead of text ('Tool choice is none, but
            # model called a tool', HTTP 400) — retry once; the retry
            # almost always returns a normal stream.
            resp = None
            detail = None
            for _attempt in range(2):
                try:
                    resp = urllib.request.urlopen(req, timeout=60)
                    break
                except urllib.error.HTTPError as e:
                    try:
                        err = json.loads(e.read())
                        detail = err.get("error", {}).get("message", str(e))
                    except Exception:
                        detail = str(e)
                    if "tool" not in detail.lower():
                        break
            if resp is None:
                return self._send_json(500, {"detail": detail})

            # Headers go out only after Groq accepted the request, so a
            # provider error above still comes back as JSON, not a half
            # open text stream.
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.end_headers()
            try:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", "ignore").strip()
                    if not text.startswith("data:"):
                        continue
                    data_str = text[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    delta = (
                        (chunk.get("choices") or [{}])[0]
                        .get("delta", {})
                        .get("content")
                    )
                    if delta:
                        self.wfile.write(delta.encode("utf-8"))
                        self.wfile.flush()
            finally:
                resp.close()
        except Exception as e:  # noqa: BLE001 - surface as JSON, never crash
            try:
                return self._send_json(500, {"detail": str(e)})
            except Exception:
                return None
