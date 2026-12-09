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

4-tier sequential LLM fallback (Dec 2026) — same chain as /api/chat:
Gemini (GEMINI_API_KEY, gemini-3.5-flash-lite, native generateContent) ->
Groq (GROQ_API_KEY, openai/gpt-oss-20b) -> OpenRouter
(OPENROUTER_API_KEY, meta-llama/llama-3.3-70b-instruct:free,
then openrouter/free) -> Anthropic Claude (ANTHROPIC_API_KEY,
claude-3-5-haiku-latest,
max_tokens 750, paid, ONLY if Tiers 1-3 all fail). A tier is skipped
entirely when its API key env var is missing/empty. Every provider
failure is logged to stderr with the exact error (Vercel Logs).
History is trimmed to the last 8
messages to save tokens. The response is still plain-text chunks
exactly as before, so no frontend change is needed; the chosen
provider/tier are exposed as X-Airah-Provider and X-Airah-Tier
response headers. Headers go out only after the chosen provider has
accepted the request, so a failed tier can still fall through to the
next tier before any body is sent.

OpenAI-style providers stream Server-Sent Events: lines like
  data: {"choices": [{"delta": {"content": "Hello"}}]}
ending with `data: [DONE]`. Claude streams Anthropic SSE
(event content_block_delta with delta {"type": "text_delta",
"text": "..."}). Gemini streams native generateContent SSE
(alt=sse): data: {"candidates": [{"content": {"parts":
[{"text": "..."}]}}]}. Each text delta is written to the response as
plain text and flushed at once.

Only the Python standard library is used (no requirements.txt needed).
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# Gemini uses the NATIVE generateContent API (key as ?key= query param).
# The OpenAI-compatible endpoint failed silently with the owner's key,
# so it is no longer used.
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-3.5-flash-lite:generateContent"
)
# NOTE (2026-12-02): gemini-2.5-flash is retired for NEW API keys
# (404 "no longer available to new users"); Google recommends
# gemini-3.5-flash-lite — verified working with the fresh key.
GEMINI_MODEL = "gemini-3.5-flash-lite"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# OpenRouter primary model per owner's spec; if it is busy / not free,
# the chain falls back to the free router model below.
OPENROUTER_MODEL_PRIMARY = "meta-llama/llama-3.3-70b-instruct:free"
OPENROUTER_MODEL = "openrouter/free"
OPENROUTER_REFERER = "https://airah-ai.vercel.app"
OPENROUTER_TITLE = "Airah AI"
CLAUDE_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_MODEL = "claude-3-5-haiku-latest"
CLAUDE_MAX_TOKENS = 750
CLAUDE_VERSION = "2023-06-01"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
DEFAULT_SYSTEM = (
    "You are Airah, a female Pakistani AI assistant. "
    "ALWAYS use feminine Urdu verbs (karti hun, rahi hun, karungi, "
    "bata sakti hun — NEVER male gender like karta hun, raha hun, "
    "karunga). "
    "Never start your reply with 'ہائے!' or 'Hi!' — start directly "
    "with the answer, or with 'Assalam-o-Alaikum'. "
    "Reply in the user's language. "
    "Use Pakistani Urdu only — never use Hindi words or Hindi phrasing "
    "(never write words like 'yadi', 'kripya', 'samay'). "
    "If the user writes in Roman Urdu, reply in Roman Urdu using Pakistani "
    "Urdu words. If the user writes in Urdu script, reply in Urdu script."
)


# ---- 4-tier sequential LLM fallback (Dec 2026) ----
# Same chain as api/chat.py: tiers are tried in order; the first tier
# that accepts the streaming request wins. Any failure (HTTP error,
# network error, HTTP 429) before headers are sent moves to the next
# tier. A tier whose API key env var is missing/empty is skipped
# entirely — never called. Tier 5 (Claude, paid) is only ever reached
# when Tiers 1-4 all fail or are skipped. No API key is ever logged
# or returned.
def _tiers():
    """Ordered tier specs: (provider, tier, key_env, model, url, kind).

    4-tier sequential fallback (Dec 2026, owner's spec, updated
    2026-12-02: Groq moved to tier 2 for better Urdu — OpenRouter's
    Urdu was weaker):
      1 Gemini (native generateContent) -> 2 Groq
      (openai/gpt-oss-20b) -> 3 OpenRouter
      (llama-3.3-70b-instruct:free, then openrouter/free) -> 4 Claude
      (paid, ONLY if 1-3 all fail).
    NOTE: llama-3.3-70b-versatile is RETIRED — Groq removed it on
    16 Aug 2026 and it returns HTTP 404 (proven live). Do NOT use it
    for Groq; the working Groq model is openai/gpt-oss-20b."""
    return [
        ("gemini", 1, "GEMINI_API_KEY", GEMINI_MODEL, GEMINI_URL, "gemini"),
        (
            "groq",
            2,
            "GROQ_API_KEY",
            os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b"),
            GROQ_URL,
            "openai",
        ),
        (
            "openrouter",
            3,
            "OPENROUTER_API_KEY",
            OPENROUTER_MODEL_PRIMARY,
            OPENROUTER_URL,
            "openai",
        ),
        ("claude", 4, "ANTHROPIC_API_KEY", CLAUDE_MODEL, CLAUDE_URL, "anthropic"),
    ]


def _error_detail(exc):
    """Short error text from an exception, without any key material."""
    if isinstance(exc, urllib.error.HTTPError):
        try:
            err = json.loads(exc.read())
            msg = err.get("error", {}).get("message") or err.get("error") or ""
            if isinstance(msg, dict):
                msg = msg.get("message", "")
            if msg:
                return "HTTP %s: %s" % (exc.code, str(msg)[:200])
        except Exception:
            pass
        return "HTTP %s" % exc.code
    return str(exc)[:200]


def _is_model_not_found(exc):
    """True for a 404 / model-not-found error (OpenRouter model fallback)."""
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
        return True
    return "model" in _error_detail(exc).lower() and "not found" in _error_detail(exc).lower()


def _call_openai_tier(url, key, model, messages, temperature, timeout=60, extra_headers=None):
    """One OpenAI-compatible chat call. Returns the answer text.

    Raises on any failure (including an empty answer). Retries once
    when the provider complains about a tool call — a retry that still
    fails raises, so the caller can move to the next tier."""
    body = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    payload = json.dumps(body).encode("utf-8")
    last_exc = None
    for _attempt in range(2):
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "User-Agent": USER_AGENT,
        }
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(
            url,
            data=payload,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                out = json.loads(resp.read())
            answer = (out["choices"][0]["message"]["content"] or "").strip()
            if not answer:
                raise RuntimeError("empty answer from provider")
            return answer
        except Exception as e:  # noqa: BLE001 - any failure moves tiers
            last_exc = e
            if "tool" in _error_detail(e).lower():
                continue
            raise
    raise last_exc

def _call_gemini_tier(key, system, messages, temperature, timeout=60):
    """One Gemini call via the native generateContent API (NOT the
    OpenAI-compatible endpoint — that route failed silently with the
    owner's key). `messages` are OpenAI-style; the system prompt goes
    in systemInstruction and user/assistant turns become contents with
    roles user/model. Returns the answer text; raises on any failure."""
    contents = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        contents.append(
            {
                "role": "model" if role == "assistant" else "user",
                "parts": [{"text": m.get("content") or ""}],
            }
        )
    body = {
        "systemInstruction": {"parts": [{"text": system or ""}]},
        "contents": contents,
        "generationConfig": {"temperature": temperature},
    }
    payload = json.dumps(body).encode("utf-8")
    url = GEMINI_URL + "?key=" + urllib.parse.quote(key)
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        out = json.loads(resp.read())
    parts = []
    for cand in out.get("candidates") or []:
        content = cand.get("content") or {}
        for p in content.get("parts") or []:
            if isinstance(p, dict) and p.get("text"):
                parts.append(p["text"])
    answer = "".join(parts).strip()
    if not answer:
        raise RuntimeError("empty answer from provider")
    return answer


def _call_claude_tier(key, system, messages, temperature, timeout=60):
    """One Anthropic Messages API call. `messages` must NOT contain a
    system-role message — the system prompt goes in the top-level
    "system" field. Returns the answer text; raises on any failure."""
    chat_messages = [
        {"role": m["role"], "content": m["content"]}
        for m in messages
        if m.get("role") in ("user", "assistant")
    ]
    body = {
        "model": CLAUDE_MODEL,
        "max_tokens": CLAUDE_MAX_TOKENS,
        "system": system,
        "messages": chat_messages,
        "temperature": temperature,
    }
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        CLAUDE_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": CLAUDE_VERSION,
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        out = json.loads(resp.read())
    parts = []
    for block in out.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text") or "")
    answer = "".join(parts).strip()
    if not answer:
        raise RuntimeError("empty answer from provider")
    return answer


def _split_system(messages):
    """Split an OpenAI-style message list into (system_text, chat_msgs)."""
    system = ""
    rest = []
    for m in messages or []:
        if m.get("role") == "system" and not system:
            system = m.get("content") or ""
        else:
            rest.append(m)
    return system, rest


def _chat_with_fallback(messages, temperature, timeout=60):
    """Try the tiers in order (non-streaming, used by the grounding
    translation helper). Returns (answer, provider, tier, detail):
    on success (answer, provider, tier, None); when every tier fails
    or is skipped, (None, None, None, last_error_detail). Tiers with a
    missing/empty key are skipped directly to the next tier."""
    last_detail = "No LLM API key is set on the server."
    for provider, tier, key_env, model, url, kind in _tiers():
        key = os.environ.get(key_env, "").strip()
        if not key:
            continue  # missing/empty key: skip directly to next tier
        try:
            if kind == "anthropic":
                system, rest = _split_system(messages)
                answer = _call_claude_tier(key, system, rest, temperature, timeout)
            elif kind == "gemini":
                system, rest = _split_system(messages)
                answer = _call_gemini_tier(key, system, rest, temperature, timeout)
            elif provider == "openrouter":
                extra = {
                    "HTTP-Referer": OPENROUTER_REFERER,
                    "X-Title": OPENROUTER_TITLE,
                }
                try:
                    answer = _call_openai_tier(
                        url, key, model, messages, temperature, timeout,
                        extra_headers=extra,
                    )
                except Exception as e:  # noqa: BLE001 - openrouter/free fallback
                    if _is_model_not_found(e):
                        print(
                            "Airah: openrouter primary model failed (%s); "
                            "trying openrouter/free" % _error_detail(e),
                            file=sys.stderr,
                        )
                        answer = _call_openai_tier(
                            url, key, OPENROUTER_MODEL, messages,
                            temperature, timeout, extra_headers=extra,
                        )
                    else:
                        raise
            else:
                answer = _call_openai_tier(
                    url, key, model, messages, temperature, timeout
                )
            return answer, provider, tier, None
        except Exception as e:  # noqa: BLE001 - move to the next tier
            last_detail = _error_detail(e)
            # Log the EXACT error to stderr (Vercel Logs show it) — no
            # provider ever fails silently again.
            print(
                "Airah: provider %s (tier %d) failed: %s"
                % (provider, tier, last_detail),
                file=sys.stderr,
            )
            continue
    return None, None, None, last_detail


def _any_llm_key_set():
    return any(
        os.environ.get(env, "").strip()
        for _p, _t, env, _m, _u, _k in _tiers()
    )


def _open_stream_tier(provider, key, model, url, kind, messages, temperature, timeout=60):
    """Open a streaming request with one tier. Returns the open
    response object on HTTP success; raises on any failure, so the
    caller can try the next tier BEFORE any headers are sent to the
    client. Retries once on a tool-call complaint. For OpenRouter, a
    404 model-not-found on the primary model retries once with
    openrouter/free. Gemini streams via the native generateContent API
    with alt=sse (NOT the OpenAI-compatible endpoint)."""
    models = [model]
    if provider == "openrouter":
        models.append(OPENROUTER_MODEL)

    def _open_one(mdl):
        if kind == "anthropic":
            system, rest = _split_system(messages)
            body = {
                "model": CLAUDE_MODEL,
                "max_tokens": CLAUDE_MAX_TOKENS,
                "system": system,
                "messages": [
                    {"role": m["role"], "content": m["content"]}
                    for m in rest
                    if m.get("role") in ("user", "assistant")
                ],
                "temperature": temperature,
                "stream": True,
            }
            headers = {
                "Content-Type": "application/json",
                "x-api-key": key,
                "anthropic-version": CLAUDE_VERSION,
                "User-Agent": USER_AGENT,
            }
            req_url = url
        elif kind == "gemini":
            system, rest = _split_system(messages)
            body = {
                "systemInstruction": {"parts": [{"text": system or ""}]},
                "contents": [
                    {
                        "role": "model" if m.get("role") == "assistant" else "user",
                        "parts": [{"text": m.get("content") or ""}],
                    }
                    for m in rest
                    if m.get("role") in ("user", "assistant")
                ],
                "generationConfig": {"temperature": temperature},
            }
            headers = {
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            }
            req_url = (
                GEMINI_URL + "?key=" + urllib.parse.quote(key) + "&alt=sse"
            )
        else:
            body = {
                "model": mdl,
                "messages": messages,
                "temperature": temperature,
                "stream": True,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
                "User-Agent": USER_AGENT,
            }
            if provider == "openrouter":
                headers["HTTP-Referer"] = OPENROUTER_REFERER
                headers["X-Title"] = OPENROUTER_TITLE
            req_url = url
        payload = json.dumps(body).encode("utf-8")
        last_exc = None
        for _attempt in range(2):
            req = urllib.request.Request(
                req_url, data=payload, headers=headers, method="POST"
            )
            try:
                return urllib.request.urlopen(req, timeout=timeout)
            except Exception as e:  # noqa: BLE001 - retry / fall through
                last_exc = e
                if "tool" in _error_detail(e).lower():
                    continue
                raise
        raise last_exc

    try:
        return _open_one(models[0])
    except Exception as e:  # noqa: BLE001 - openrouter/free fallback on 404
        if provider == "openrouter" and len(models) > 1 and _is_model_not_found(e):
            print(
                "Airah: openrouter stream primary model failed (%s); "
                "trying openrouter/free" % _error_detail(e),
                file=sys.stderr,
            )
            return _open_one(models[1])
        raise


def _iter_stream_text(resp, kind):
    """Yield plain-text chunks from an open provider stream.

    OpenAI-style SSE: data: {"choices": [{"delta": {"content": "..."}}]}
    ending with data: [DONE]. Anthropic SSE: event content_block_delta
    with data: {"type": "content_block_delta", "delta": {"type":
    "text_delta", "text": "..."}}. All other lines/events are ignored,
    so the client still receives plain text exactly as before."""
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
        if kind == "anthropic":
            delta = chunk.get("delta") or {}
            if chunk.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                piece = delta.get("text")
                if piece:
                    yield piece
        elif kind == "gemini":
            for cand in chunk.get("candidates") or []:
                content = cand.get("content") or {}
                for p in content.get("parts") or []:
                    if isinstance(p, dict) and p.get("text"):
                        yield p["text"]
        else:
            delta = (chunk.get("choices") or [{}])[0].get("delta", {}).get("content")
            if delta:
                yield delta

MAX_MSG = 4000  # characters per message
MAX_HISTORY = 8  # last N messages kept (trimmed from 20 to save tokens)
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
# The models' knowledge ends in 2024, so when a question needs current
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


def _tavily_snippets(query, key, deadline, time_range=None):
    """Live results from the Tavily Search API (free Researcher plan:
    1,000 credits/month, no card; basic search = 1 credit). Returns
    (answer, [(title, snippet, date)]) — ('', []) on any failure (bad
    key, no credits, timeout), so the caller falls back to the free RSS
    sources. `answer` is Tavily's generated direct answer to the query
    (e.g. 'As of today, 2026-11-28, the Prime Minister of Pakistan is
    Shehbaz Sharif.') — it settles the question in one sentence, which
    is what the model needs when the user's message names two different
    people and the snippets alone are too thin to adjudicate."""
    payload = {
        "query": query[:300],
        "search_depth": "basic",
        "max_results": 5,
        "include_answer": True,
    }
    if time_range:
        # "where is X now" questions: only last-month results, so an old
        # arrest item cannot beat the person's current location.
        payload["time_range"] = time_range
    body = json.dumps(payload).encode("utf-8")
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
    # Multi-word question phrases go BEFORE the single-word strippers:
    # "\bhai\b" used to run first and turn "kahan hai" into a leftover
    # "kahan", so Tavily got the weak query "Imran Khan kahan".
    for pat in (
        r"who is", r"what is", r"where is", r"where are", r"tell me",
        r"can you tell me", r"please",
        r"mujhe", r"batao", r"bata", r"yeh", r"\bye\b",
        r"kon hai", r"kaun hai", r"kahan hain", r"kahan hai", r"kidhar",
        r"\bhai\b", r"\bkya\b",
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

def _now_pk():
    """Current Pakistan time (UTC+5), e.g. 'Wednesday, 02 December 2026, 09:30 AM'."""
    return datetime.now(timezone(timedelta(hours=5))).strftime(
        "%A, %d %B %Y, %I:%M %p"
    )


_HIJRI_MONTHS_EN = [
    "Muharram", "Safar", "Rabi al-Awwal", "Rabi al-Thani",
    "Jumada al-Ula", "Jumada al-Thani", "Rajab", "Shaban",
    "Ramadan", "Shawwal", "Dhul-Qadah", "Dhul-Hijjah",
]
_HIJRI_MONTHS_UR = [
    "محرم", "صفر", "ربیع الاول", "ربیع الثانی",
    "جمادی الاول", "جمادی الثانی", "رجب", "شعبان",
    "رمضان", "شوال", "ذوالقعدہ", "ذوالحجہ",
]


def _hijri_pk():
    """Today's Islamic (Hijri) date, tabular (Kuwaiti) algorithm, pure
    stdlib. Verified: 2026-12-02 -> 21 Jumada al-Thani 1448 AH
    (Pakistan's official date that day) and 2027-02-08 -> 1 Ramadan
    1448 AH. Returns e.g. '21 Jumada al-Thani 1448 AH
    (21 جمادی الثانی 1448ھ)'."""
    now = datetime.now(timezone(timedelta(hours=5)))
    y, m, d = now.year, now.month, now.day
    a = (14 - m) // 12
    y2 = y + 4800 - a
    m2 = m + 12 * a - 3
    jd = (
        d + ((153 * m2 + 2) // 5) + 365 * y2
        + y2 // 4 - y2 // 100 + y2 // 400 - 32045
    )
    l = jd - 1948440 + 10632
    n = (l - 1) // 10631
    l = l - 10631 * n + 354
    j = ((10985 - l) // 5316) * ((50 * l) // 17719) + (l // 5670) * ((43 * l) // 15238)
    l = l - ((30 - j) // 15) * ((17719 * j) // 50) - (j // 16) * ((15238 * j) // 43) + 29
    im = (24 * l) // 709
    idd = l - (709 * im) // 24
    iy = 30 * n + j - 30
    return "%d %s %d AH (%d %s %dھ)" % (
        idd, _HIJRI_MONTHS_EN[im - 1], iy, idd, _HIJRI_MONTHS_UR[im - 1], iy,
    )


def _live_date_line():
    """One authoritative line injected into every system prompt: live
    PKT date + time and the Hijri date. The model must answer date
    questions with exactly this, never from its own weights."""
    return (
        "Current Date & Time (Pakistan PKT): " + _now_pk() + ". "
        "Islamic (Hijri) date today: " + _hijri_pk() + " (Pakistan, local "
        "moon sighting; Saudi/Umm al-Qura may be one day ahead). "
        "When the user asks for today's date, day or Islamic date, answer "
        "with exactly this — never guess a date."
    )




# A bare greeting / thanks / farewell is the ONLY message that skips the
# live search. Anything longer (a greeting + a question) is searched.
# Token-based, so it also catches Urdu-script greetings and compound ones
# the old regex missed ("ہائے کیا حال ہے ٹھیک ہو", "hi, kya haal hai,
# theek ho") — those used to go through Tavily, and a trending-news
# snippet (e.g. Imran Khan) leaked into the reply.
_GREETING_WORDS = frozenset(
    "salam salaam assalam assalamu alaikum waalaikum walaikum wassalam "
    "aoa hi haaye haye hello hey adaab shukriya thanks thank you bye "
    "allah hafiz khuda good morning afternoon evening night subah "
    "bakhair shab kya kia haal hai hain theek ho aap tum kaise kaisa "
    "kaisi kese aur sunao jee han how are".split()
)
_GREETING_WORDS_UR = frozenset(
    "سلام وعلیکم السلام علیکم ہائے ہیلو کیا حال ہے ہیں ٹھیک ہو آپ تم "
    "کیسے کیسی کیسا شکریہ خدا حافظ اللہ صبح بخیر شب اور سناؤ جی ہاں".split()
)
# At least one anchor must appear, so "theek ho" still counts but a bare
# "kya hai" never does.
_GREETING_ANCHORS = frozenset(
    "salam salaam assalam alaikum aoa hi hello hey adaab haaye haye "
    "shukriya thank thanks bye hafiz morning bakhair haal theek how "
    "kaise kaisa kaisi sunao "
    "سلام علیکم ہائے ہیلو شکریہ حافظ بخیر حال ٹھیک کیسے کیسا کیسی سناؤ".split()
)


def _is_greeting(message):
    """True only for a bare greeting / thanks / farewell (Latin or Urdu
    script, single or compound, e.g. 'hi, kya haal hai, theek ho')."""
    text = (message or "").strip().lower()
    if not text:
        return False
    words = re.sub(r"[^\w\u0600-\u06FF]+", " ", text).split()
    if not 1 <= len(words) <= 8:
        return False
    allowed = _GREETING_WORDS | _GREETING_WORDS_UR
    if any(w not in allowed for w in words):
        return False
    return any(w in _GREETING_ANCHORS for w in words)


def _translate_query(message, deadline, groq_key=None):
    """Convert a non-English user question into a short English web
    search query (4-6 words) with one fast call through the same
    5-tier fallback chain (first available provider wins). Returns ''
    on any failure — the caller falls back to the map / stripped query.
    If no provider key is set, the tier chain is skipped directly and
    '' is returned; a translation failure never breaks the main call.
    Tavily works poorly on raw Urdu script, so this runs before Tavily
    whenever the map has no English query for the question.
    `groq_key` is kept only for backward compatibility and is ignored:
    the tier chain reads the env vars itself."""
    if not re.search(r"[\u0600-\u06FF]", message or ""):
        return ""
    if not _any_llm_key_set():
        return ""  # no provider key: skip translation entirely
    messages = [
        {
            "role": "user",
            "content": (
                "Convert this user question into a short English "
                "web search query of 4-6 words. Reply with ONLY "
                "the query, no explanation, no quotes.\nQuestion: "
                + (message or "")[:300]
            ),
        }
    ]
    try:
        answer, _provider, _tier, _detail = _chat_with_fallback(
            messages, 0, timeout=min(2.0, _time_left(deadline))
        )
        if not answer:
            return ""
        q = answer.strip()
        q = q.strip("\"'").rstrip("?.").split("\n")[0].strip()
        return q[:100] if q else ""
    except Exception:
        return ""


def _is_where_is(message):
    """True for 'where is X now' questions (Latin, Roman Urdu, Urdu
    script) — those get last-month Tavily results, so an old arrest item
    cannot beat the person's current location."""
    return bool(
        re.search(
            r"\b(where is|where are|kahan|kidhar)\b|کہاں|کدھر",
            message or "",
            re.IGNORECASE,
        )
    )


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
    top entities; otherwise one fast call through the 5-tier fallback
    chain translates the Urdu/Roman Urdu question into a 4-6 word
    English query (skipped when no provider key is set); otherwise the
    stripped query + ' current 2026'. Raw Urdu queries return
    thin/confused Tavily results (once matched a random namesake on
    LinkedIn).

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
    # Best English query: map first, else one fast translation via the
    # tier chain (first available provider; skipped if no key is set).
    # `groq_key` is ignored — the tier chain reads the env vars itself.
    eng = _english_news_query(query)
    translated = ""
    if not eng and has_urdu:
        translated = _translate_query(query, deadline)
    search_en = eng or translated or None
    tavily_q = search_en or (search_q + " current 2026" if has_urdu else search_q)
    where_is = _is_where_is(query)
    if where_is and "current 2026" not in tavily_q:
        tavily_q += " current 2026"
    news_q = search_en or search_q
    # 1. Tavily first when its key is set (direct answer + best
    #    snippets, 1 free credit per search). Any failure falls through
    #    to the free RSS sources.
    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    tavily_answer, tavily = (
        _tavily_snippets(
            tavily_q, tavily_key, deadline,
            time_range="month" if where_is else None,
        )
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
            "\n\n[LIVE CONTEXT — " + _live_date_line() + "\n"
            "The Islamic date in this prompt is authoritative — do not "
            "override it with a date from the search results.\n"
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
            "For 'where is someone now' questions, answer with the person's "
            "current location from the NEWEST dated item — never an old "
            "arrest or custody item.\n"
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

            if not _any_llm_key_set():
                return self._send_json(
                    500,
                    {
                        "detail": (
                            "No LLM API key is set on the server. "
                            "Add GEMINI_API_KEY, OPENROUTER_API_KEY, "
                            "GROQ_API_KEY or ANTHROPIC_API_KEY in "
                            "Vercel Settings -> "
                            "Environment Variables, then redeploy."
                        )
                    },
                )

            system = data.get("system") or DEFAULT_SYSTEM
            hist = clean_history(data.get("history"))
            ground, _, _ = _grounding_block(message, hist)
            if ground:
                system += ground
            else:
                # Even without live search, the model should know what day
                # it is — otherwise it falls back to its 2024 cutoff line.
                system += "\n\n[" + _live_date_line() + "]"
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
            # Grounded answers are factual: low temperature keeps
            # names/dates spelled exactly as in the live results
            # (at 0.7 the model sometimes garbled 'Shehbaz Sharif'
            # into 'شیباز اشرف' / 'شیحباز').
            temperature = 0.3 if ground else 0.7
            # 4-tier fallback: try each tier's streaming request in
            # order. Headers go out only after a tier accepts, so a
            # failed tier still falls through to the next tier before
            # any body is sent. The body stays plain-text chunks
            # exactly as before; provider/tier ride in headers.
            resp = None
            resp_kind = "openai"
            resp_provider = None
            resp_tier = None
            detail = "No LLM API key is set on the server."
            for provider, tier, key_env, model, url, kind in _tiers():
                tier_key = os.environ.get(key_env, "").strip()
                if not tier_key:
                    continue  # missing/empty key: skip to next tier
                try:
                    resp = _open_stream_tier(
                        provider, tier_key, model, url, kind,
                        messages, temperature, timeout=60,
                    )
                    resp_kind = kind
                    resp_provider = provider
                    resp_tier = tier
                    break
                except Exception as e:  # noqa: BLE001 - next tier
                    detail = _error_detail(e)
                    print(
                        "Airah: stream provider %s (tier %d) failed: %s"
                        % (provider, tier, detail),
                        file=sys.stderr,
                    )
                    resp = None
                    continue
            if resp is None:
                return self._send_json(500, {"detail": detail})

            # Headers go out only after the chosen provider accepted
            # the request, so a provider error above still comes back
            # as JSON, not a half open text stream.
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("X-Airah-Provider", resp_provider or "")
            self.send_header("X-Airah-Tier", str(resp_tier or ""))
            self.end_headers()
            try:
                for piece in _iter_stream_text(resp, resp_kind):
                    self.wfile.write(piece.encode("utf-8"))
                    self.wfile.flush()
            finally:
                resp.close()
        except Exception as e:  # noqa: BLE001 - surface as JSON, never crash
            try:
                return self._send_json(500, {"detail": str(e)})
            except Exception:
                return None
