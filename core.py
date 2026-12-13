"""
CostProof core pipeline.

Given a free-text buying question, this module:
  1. searches the live web (TinySearch)
  2. reads the pages it found (TinyFetch)
  3. sends an agent to read the pricing pages that need real navigation (TinyAgent)
  4. captures a visual receipt of the top page (TinyBrowser)
  5. starts a price watcher so the answer stays current (TinyMonitor)

Every stage emits an event so the UI can stream what is happening.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

from tinyfish import TinyFish

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
SHOTS_DIR = os.path.join(HERE, "static", "shots")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(SHOTS_DIR, exist_ok=True)

CACHE_FILE = os.path.join(DATA_DIR, "cache.json")
RUNS_FILE = os.path.join(DATA_DIR, "runs.json")
MONITORS_FILE = os.path.join(DATA_DIR, "monitors.json")
USAGE_FILE = os.path.join(DATA_DIR, "usage.json")

CACHE_TTL_SECONDS = int(os.environ.get("COSTPROOF_CACHE_TTL", "86400"))
MAX_VENDORS = int(os.environ.get("COSTPROOF_MAX_VENDORS", "3"))
MAX_AGENTS = int(os.environ.get("COSTPROOF_MAX_AGENTS", "2"))
MAX_STORED_MONITORS = int(os.environ.get("COSTPROOF_MAX_MONITORS", "20"))
AGENT_DEADLINE = int(os.environ.get("COSTPROOF_AGENT_DEADLINE", "300"))
DAILY_LIVE_RUNS = int(os.environ.get("COSTPROOF_DAILY_RUNS", "6"))
WALLET_FLOOR = float(os.environ.get("COSTPROOF_WALLET_FLOOR", "1.5"))

BROWSER_BASE = "https://api.browser.tinyfish.ai"

BAD_DOMAINS = {
    "g2.com", "capterra.com", "trustradius.com", "getapp.com", "softwareadvice.com",
    "reddit.com", "quora.com", "youtube.com", "medium.com", "wikipedia.org",
    "linkedin.com", "facebook.com", "x.com", "twitter.com", "instagram.com",
    "pcmag.com", "forbes.com", "nerdwallet.com", "bankrate.com", "producthunt.com",
    "techradar.com", "tomshardware.com", "cnet.com", "zdnet.com", "businessinsider.com",
}

MONEY_RE = re.compile(
    r"(?:US\s?\$|\$|€|£|MXN\s?)\s?\d[\d,.]*(?:\s?(?:/|per)\s?[A-Za-z0-9\- ]{0,18})?"
    r"|\d[\d,.]*\s?(?:USD|EUR|GBP|MXN)",
    re.IGNORECASE,
)

STOPWORDS = {
    "the", "a", "an", "for", "of", "to", "in", "on", "with", "and", "or", "best",
    "cheap", "cheapest", "price", "pricing", "plans", "plan", "cost", "compare",
    "comparison", "review", "reviews", "vs", "top", "small", "business", "team",
    "my", "your", "our", "how", "much", "does", "do", "is", "are", "what",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _save_json(path: str, value) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False)
    os.replace(tmp, path)


_usage_lock = threading.Lock()


def usage_today() -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    data = _load_json(USAGE_FILE, {})
    count = int((data.get(today) or {}).get("count", 0))
    left = max(0, DAILY_LIVE_RUNS - count) if DAILY_LIVE_RUNS > 0 else None
    return {"date": today, "count": count, "limit": DAILY_LIVE_RUNS, "left": left}


def _wallet_balance() -> float | None:
    """Read the prepaid balance so the demo can stop before it runs dry.

    Uses the public wallet endpoint with the server-side key. Any failure is
    ignored: a monitoring blip must never take the demo down.
    """
    key = _api_key()
    if not key:
        return None
    try:
        import urllib.request

        req = urllib.request.Request(
            "https://agent.tinyfish.ai/v1/wallet",
            headers={"X-API-Key": key, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return float(payload.get("available_balance"))
    except Exception:
        return None


def _reserve_live_run() -> int:
    """Count a live run against today's budget before spending anything.

    The public demo runs on a small prepaid wallet, so a hard daily cap keeps a
    stranger with a script from draining it. Cached replays never touch this.
    """
    with _usage_lock:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        data = _load_json(USAGE_FILE, {})
        count = int((data.get(today) or {}).get("count", 0))
        if DAILY_LIVE_RUNS > 0 and count >= DAILY_LIVE_RUNS:
            raise RuntimeError(
                "The live-run budget for today is spent. Every comparison already made still "
                "replays from cache for free — try one of the examples, or come back tomorrow."
            )
        balance = _wallet_balance()
        if balance is not None and balance < WALLET_FLOOR:
            raise RuntimeError(
                "The demo wallet is almost empty, so live runs are paused to keep cached "
                "comparisons online. Try one of the examples; they replay for free."
            )
        data[today] = {"count": count + 1, "last_at": _now()}
        # Keep a week of counters, nothing else.
        for key in sorted(data)[:-7]:
            data.pop(key, None)
        _save_json(USAGE_FILE, data)
        return count + 1


def _api_key() -> str:
    key = os.environ.get("TINYFISH_API_KEY", "").strip()
    if key:
        return key
    fallback = os.path.join(HERE, "..", "giftcard-engine", "out", "tinyfish-apikey.txt")
    try:
        with open(fallback, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


_client_lock = threading.Lock()
_client = None


def client() -> TinyFish:
    global _client
    with _client_lock:
        if _client is None:
            key = _api_key()
            if not key:
                raise RuntimeError("TINYFISH_API_KEY is not set")
            _client = TinyFish(api_key=key)
        return _client


def _get(obj, *path, default=None):
    cur = obj
    for name in path:
        if cur is None:
            return default
        if isinstance(cur, dict):
            cur = cur.get(name)
        else:
            cur = getattr(cur, name, None)
    return default if cur is None else cur


def _domain(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _tokens(text: str) -> list[str]:
    words = re.findall(r"[a-zA-Z0-9]{3,}", (text or "").lower())
    return [w for w in words if w not in STOPWORDS]


def _cache_key(query: str, region: str, vendors: list[str]) -> str:
    raw = json.dumps([query.strip().lower(), region.upper(), sorted(v.lower() for v in vendors)], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


# --------------------------------------------------------------------------- #
# Stage 1: search
# --------------------------------------------------------------------------- #

def search_web(query: str, region: str, vendors: list[str]) -> tuple[list[dict], list[str]]:
    queries: list[str] = []
    if vendors:
        queries.extend(f"{v} {query} pricing official site" for v in vendors)
    else:
        queries.append(f"{query} pricing plans official site")
        queries.append(f"{query} official pricing")

    collected: list[dict] = []
    errors: list[str] = []
    seen_urls = set()

    for q in queries[:3]:
        try:
            res = client().search.query(q, location=region or "US", language="en")
            for item in _get(res, "results", default=[]) or []:
                url = _get(item, "url", default="") or ""
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                collected.append(
                    {
                        "title": _get(item, "title", default="") or "",
                        "url": url,
                        "snippet": _get(item, "snippet", default="") or "",
                        "site": _get(item, "site_name", default="") or _domain(url),
                        "query": q,
                    }
                )
        except Exception as exc:
            errors.append(f"search failed for '{q}': {exc}")

    return collected, errors


SUB_DOMAINS = {"www", "legal", "blog", "support", "help", "docs", "app", "community", "trust", "security", "status", "www2"}


def brand_key(url: str) -> str:
    host = _domain(url)
    parts = host.split(".")
    while len(parts) > 2 and parts[0] in SUB_DOMAINS:
        parts = parts[1:]
    if len(parts) >= 3 and parts[-2] in {"co", "com", "net", "org"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _looks_legal(url: str, title: str) -> bool:
    blob = f"{url} {title}".lower()
    if re.search(r"legal\.|/legal|/terms|/agreement|/dpa|/privacy|/security|/catalog|service-limits|service_limits|product-and-services", blob):
        return True
    return False


def pick_pages(query: str, vendors: list[str], results: list[dict], limit: int = MAX_VENDORS) -> list[dict]:
    q_tokens = set(_tokens(query))
    vendor_tokens = {v.lower(): set(_tokens(v)) for v in vendors}
    scored: list[tuple[float, dict]] = []

    for item in results:
        url = item["url"]
        dom = _domain(url)
        if not dom or dom in BAD_DOMAINS or any(dom.endswith("." + bad) for bad in BAD_DOMAINS):
            continue
        if _looks_legal(url, item.get("title", "")):
            continue
        hay = f"{item.get('title','')} {item.get('snippet','')} {url}".lower()
        score = 0.0
        if re.search(r"/pricing|/plans|/precios|/preco", url.lower()):
            score += 5
        elif re.search(r"pricing|plans|precios|preço", url.lower()):
            score += 2
        if re.search(r"pricing|plans|precios", item.get("title", "").lower()):
            score += 2
        overlap = q_tokens & set(_tokens(hay))
        score += min(3, len(overlap) * 0.6)
        product = q_tokens - {"team", "person", "people", "users", "user", "tool", "tools", "software",
                              "service", "services", "platform", "shop", "company", "side", "project"}
        product = {t for t in product if not t.isdigit()}
        product_hits = product & set(_tokens(f"{url} {item.get('title','')}"))
        score += min(3.5, len(product_hits) * 1.75)
        for vendor, vtoks in vendor_tokens.items():
            if not vendor:
                continue
            if vendor.split()[0] in brand_key(url):
                score += 6
            elif vtoks & set(_tokens(hay)):
                score += 1
        # Aggregators where the whole site is about pricing comparisons are
        # rarely the official source. Push them down unless the buyer named them.
        named = any(v and v.split()[0] in dom for v in vendor_tokens)
        if not named and re.search(r"pricing|compare|comparison|alternatives|reviews?|versus|vs", dom):
            score -= 6
        if not named and re.search(r"/guides?/|/blog/|/resources?/|/articles?/", url.lower()):
            score -= 4
        if re.search(r"\bvs\b|\bversus\b|alternative", item.get("title", "").lower()):
            score -= 3
        if item.get("snippet"):
            score += 0.4
        scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)

    picked: list[dict] = []
    used_brands: set[str] = set()

    # Give every named vendor one shot at its best official page first.
    for vendor, vtoks in vendor_tokens.items():
        if not vendor:
            continue
        official = []
        mentions = []
        for score, item in scored:
            hay = f"{item.get('title','')} {item.get('snippet','')} {item['url']}".lower()
            if vendor.split()[0] in brand_key(item["url"]):
                official.append((score, item))
            elif vtoks & set(_tokens(hay)):
                mentions.append((score, item))
        pool = official or mentions
        best = max(pool, key=lambda pair: pair[0]) if pool else None
        if best:
            brand = brand_key(best[1]["url"])
            if brand in used_brands:
                continue
            used_brands.add(brand)
            chosen = dict(best[1])
            chosen["score"] = round(best[0], 2)
            picked.append(chosen)
            if len(picked) >= limit:
                return picked

    for score, item in scored:
        brand = brand_key(item["url"])
        if brand in used_brands:
            continue
        # When the buyer names vendors, every page must belong to one of them.
        # A random pricing aggregator is not a substitute for the official page.
        if vendor_tokens and not any(v and v.split()[0] in brand for v in vendor_tokens):
            continue
        used_brands.add(brand)
        chosen = dict(item)
        chosen["score"] = round(score, 2)
        picked.append(chosen)
        if len(picked) >= limit:
            break
    return picked


# --------------------------------------------------------------------------- #
# Stage 2: fetch
# --------------------------------------------------------------------------- #

def fetch_pages(pages: list[dict]) -> tuple[list[dict], list[str]]:
    errors: list[str] = []
    if not pages:
        return [], errors
    try:
        res = client().fetch.get_contents(
            [p["url"] for p in pages],
            format="markdown",
            ttl=0,
        )
    except Exception as exc:
        return [dict(p, text="", fetch_error=str(exc)) for p in pages], [f"fetch failed: {exc}"]

    by_url = {}
    for item in _get(res, "results", default=[]) or []:
        url = _get(item, "url", default="") or ""
        by_url[url] = {
            "text": _get(item, "text", default="") or "",
            "title": _get(item, "title", default="") or "",
            "final_url": _get(item, "final_url", default="") or url,
            "latency_ms": _get(item, "latency_ms", default=None),
        }
    for err in _get(res, "errors", default=[]) or []:
        errors.append(str(err))

    out = []
    for page in pages:
        info = by_url.get(page["url"], {})
        merged = dict(page)
        merged.update(info)
        out.append(merged)
    return out, errors


def price_signals(text: str, limit: int = 6) -> list[str]:
    signals: list[str] = []
    seen = set()
    for match in MONEY_RE.finditer(text or ""):
        start = max(0, match.start() - 70)
        end = min(len(text), match.end() + 90)
        snippet = re.sub(r"\s+", " ", text[start:end]).strip()
        snippet = snippet.replace("|", " ").strip()
        if not snippet or snippet in seen:
            continue
        seen.add(snippet)
        signals.append(snippet[:180])
        if len(signals) >= limit:
            break
    return signals


# --------------------------------------------------------------------------- #
# Stage 3: agent extraction
# --------------------------------------------------------------------------- #

AGENT_SCHEMA = {
    "type": "object",
    "properties": {
        "vendor": {"type": "string"},
        "plans": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "monthly_usd": {"type": "number", "nullable": True},
                    "annual_usd": {"type": "number", "nullable": True},
                    "unit": {"type": "string"},
                    "notes": {"type": "string"},
                },
                "required": ["name", "monthly_usd", "unit"],
            },
        },
        "hidden_fees": {"type": "array", "items": {"type": "string"}},
        "free_tier": {"type": "string"},
        "source_note": {"type": "string"},
    },
    "required": ["vendor", "plans"],
}


def parse_seats(query: str, default: int = 10) -> int:
    """Read the team size the buyer mentions ('5-person studio', 'team of 12')."""
    text = (query or "").lower()
    patterns = (
        r"(\d{1,4})\s*[-\s]?\s*(?:person|people|users?|seats?|employees?|staff|members?)",
        r"team\s+of\s+(\d{1,4})",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        try:
            seats = int(match.group(1))
        except (TypeError, ValueError):
            continue
        if 1 <= seats <= 5000:
            return seats
    return default


def _agent_goal(query: str, page: dict, seats: int = 10) -> str:
    return (
        "You are on the official pricing page of a vendor a small business is considering. "
        f"The buyer is asking: '{query}'. "
        "Extract every publicly listed plan on this page for the main product this page is "
        "pricing. If the page also advertises a different, separate product (for example a "
        "cheaper sibling brand on a CRM pricing page), ignore those plans entirely — they are "
        "not the product the buyer is comparing. For each plan report its name, the "
        "monthly price in USD as a number (convert only if the currency is explicit), the "
        "annual price as a number when shown, the billing unit exactly as stated "
        "(for example 'per user / month', 'per workspace / month', 'per 1,000 emails'), and a "
        "short note with the included limits. If the page has a contact, volume, or usage "
        "selector (dropdown, slider, calculator), set it to the smallest paid tier that fits a "
        f"{seats}-person small business — for email tools use 500 contacts, for seat-based tools use "
        f"{seats} users — and say so in the note. Report the monthly price for that selected tier. "
        "Also list hidden or extra fees (setup, overage, minimum seats, annual-only billing), "
        "and whether a free tier exists. "
        "Only report prices that are visible on this page. Never invent a plan. If the page "
        "shows no prices, return an empty plans list and explain why in source_note."
    )


def run_agent(query: str, page: dict, seats: int = 10) -> dict:
    started = time.time()
    try:
        res = client().agent.run(
            url=page["final_url"] if page.get("final_url") else page["url"],
            goal=_agent_goal(query, page, seats),
            output_schema=AGENT_SCHEMA,
        )
        status = str(_get(res, "status", default=""))
        result = _get(res, "result", default=None)
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except Exception:
                pass
        if not isinstance(result, dict):
            result = {}
        error = _get(res, "error", default=None)
        return {
            "status": status,
            "result": result,
            "error": str(error) if error else None,
            "seconds": round(time.time() - started, 1),
        }
    except Exception as exc:
        return {"status": "FAILED", "result": {}, "error": str(exc), "seconds": round(time.time() - started, 1)}


def _num(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "")
        match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
        if match:
            try:
                return float(match.group(0))
            except ValueError:
                return None
    return None


def normalize_agent(query: str, page: dict, agent: dict, seats: int = 10) -> dict:
    raw = agent.get("result") or {}
    plans_in = raw.get("plans") if isinstance(raw.get("plans"), list) else []
    plans = []
    for plan in plans_in[:12]:
        if not isinstance(plan, dict):
            continue
        name = str(plan.get("name") or "").strip()
        if not name:
            continue
        unit = str(plan.get("unit") or "").strip()
        monthly = _num(plan.get("monthly_usd"))
        annual = _num(plan.get("annual_usd"))
        notes = str(plan.get("notes") or "").strip()
        plans.append(
            {
                "name": name[:80],
                "monthly_usd": monthly,
                "annual_usd": annual,
                "unit": unit[:80],
                "notes": notes[:240],
                "at_usage": _cost_at_usage(monthly, unit, seats),
            }
        )

    priced = [p for p in plans if p["monthly_usd"] and p["monthly_usd"] > 0]
    entry = min(priced, key=lambda p: p["monthly_usd"]) if priced else None
    hidden = raw.get("hidden_fees") if isinstance(raw.get("hidden_fees"), list) else []

    return {
        "vendor": str(raw.get("vendor") or page.get("site") or _domain(page["url"]))[:80],
        "domain": _domain(page.get("final_url") or page["url"]),
        "url": page.get("final_url") or page["url"],
        "title": page.get("title") or "",
        "plans": plans,
        "entry_price": entry["monthly_usd"] if entry else None,
        "entry_plan": entry["name"] if entry else None,
        "entry_unit": entry["unit"] if entry else "",
        "at_usage": entry["at_usage"] if entry else None,
        "hidden_fees": [str(x)[:160] for x in hidden[:6]],
        "free_tier": str(raw.get("free_tier") or "")[:160],
        "source_note": str(raw.get("source_note") or "")[:240],
        "signals": price_signals(page.get("text", "")),
        "agent_status": agent.get("status"),
        "agent_seconds": agent.get("seconds"),
        "agent_error": agent.get("error"),
        "checked_at": _now(),
        "source": "agent",
    }


def _cost_at_usage(monthly: float | None, unit: str, seats: int) -> float | None:
    if monthly is None:
        return None
    text = (unit or "").lower()
    if re.search(r"user|seat|member|agent|editor|employee", text):
        return round(monthly * seats, 2)
    return round(monthly, 2)


def heuristic_vendor(query: str, page: dict) -> dict:
    signals = price_signals(page.get("text", ""), limit=8)
    brand = _domain(page.get("final_url") or page["url"]).split(".")[0]
    return {
        "vendor": brand.replace("-", " ").title() if brand else (page.get("site") or ""),
        "domain": _domain(page.get("final_url") or page["url"]),
        "url": page.get("final_url") or page["url"],
        "title": page.get("title") or "",
        "plans": [],
        "entry_price": None,
        "entry_plan": None,
        "entry_unit": "",
        "at_usage": None,
        "hidden_fees": [],
        "free_tier": "",
        "source_note": "Pricing extracted from page text; agent pass skipped to control cost.",
        "signals": signals,
        "agent_status": "SKIPPED",
        "agent_seconds": None,
        "agent_error": None,
        "checked_at": _now(),
        "source": "heuristic",
    }


# --------------------------------------------------------------------------- #
# Stage 4: browser screenshot (visual receipt)
# --------------------------------------------------------------------------- #

def _ws_screenshot(cdp_url: str, out_path: str) -> bool:
    import websocket

    ws = websocket.create_connection(cdp_url, timeout=25)
    try:
        msg_id = 0
        pending = {}

        def send(method, params=None, session=None):
            nonlocal msg_id
            msg_id += 1
            payload = {"id": msg_id, "method": method, "params": params or {}}
            if session:
                payload["sessionId"] = session
            ws.send(json.dumps(payload))
            return msg_id

        def wait_for(target_id, timeout=20):
            deadline = time.time() + timeout
            while time.time() < deadline:
                ws.settimeout(max(0.5, deadline - time.time()))
                raw = ws.recv()
                data = json.loads(raw)
                if data.get("id") == target_id:
                    return data
            return None

        targets = wait_for(send("Target.getTargets"), 10) or {}
        page_target = None
        for info in (targets.get("result", {}).get("targetInfos") or []):
            if info.get("type") == "page":
                page_target = info.get("targetId")
                break
        if not page_target:
            return False

        attach = wait_for(send("Target.attachToTarget", {"targetId": page_target, "flatten": True}), 10) or {}
        session = attach.get("result", {}).get("sessionId")
        if not session:
            return False

        wait_for(send("Page.enable", session=session), 10)
        time.sleep(3)
        shot = wait_for(send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}, session=session), 20) or {}
        data = shot.get("result", {}).get("data")
        if not data:
            return False
        with open(out_path, "wb") as fh:
            fh.write(base64.b64decode(data))
        return True
    finally:
        try:
            ws.close()
        except Exception:
            pass


def capture_receipt(url: str, run_id: str) -> tuple[str | None, str | None]:
    session = None
    try:
        session = client().browser.sessions.create(url=url, timeout_seconds=90)
        session_id = _get(session, "session_id", default=None)
        cdp_url = _get(session, "cdp_url", default=None)
        if not cdp_url:
            return None, "no cdp url"
        name = f"{run_id}-{_domain(url).replace('.', '-') or 'page'}.png"
        out_path = os.path.join(SHOTS_DIR, name)
        ok = _ws_screenshot(cdp_url, out_path)
        if ok:
            return f"/static/shots/{name}", None
        return None, "screenshot failed"
    except Exception as exc:
        return None, str(exc)[:240]
    finally:
        sid = _get(session, "session_id", default=None) if session is not None else None
        if sid:
            try:
                import requests

                requests.delete(f"{BROWSER_BASE}/{sid}", headers={"X-API-Key": _api_key()}, timeout=15)
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# Stage 5: monitor
# --------------------------------------------------------------------------- #

def start_monitor(vendor: dict) -> dict | None:
    try:
        created = client().monitors.create(
            "fetch",
            {"url": vendor["url"], "format": "markdown"},
            "0 9 * * *",
            name=f"CostProof · {vendor['domain']}"[:100],
            purpose="A plan name, price, included limit, or fee changes",
        )
        mid = _get(created, "monitor", "id", default=None) or _get(created, "id", default=None)
        if not mid:
            return None
        record = {
            "id": mid,
            "vendor": vendor["vendor"],
            "domain": vendor["domain"],
            "url": vendor["url"],
            "cron": "0 9 * * *",
            "created_at": _now(),
            "status": "active",
        }
        monitors = _load_json(MONITORS_FILE, [])
        monitors.append(record)
        while len(monitors) > MAX_STORED_MONITORS:
            old = monitors.pop(0)
            try:
                client().monitors.cancel(old["id"])
            except Exception:
                pass
        _save_json(MONITORS_FILE, monitors)
        return record
    except Exception as exc:
        return {"error": str(exc)[:240]}


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def run_pipeline(query: str, region: str = "US", vendors: list[str] | None = None, emit=None, force: bool = False) -> dict:
    emit = emit or (lambda event: None)
    vendors = [v.strip() for v in (vendors or []) if v.strip()]
    query = (query or "").strip()
    if not query:
        raise ValueError("query is required")

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + hashlib.md5((query + str(time.time())).encode()).hexdigest()[:5]
    seats = parse_seats(query)
    key = _cache_key(query, region, vendors)
    cache = _load_json(CACHE_FILE, {})
    cached = cache.get(key)
    if cached and not force and (time.time() - cached.get("_ts", 0) < CACHE_TTL_SECONDS):
        result = cached["result"]
        result["cached"] = True
        result["run_id"] = run_id
        result["seats"] = seats
        emit({"type": "stage", "stage": "cache", "status": "done", "message": "Replaying a comparison checked recently."})
        emit({"type": "done", "result": result})
        return result

    _reserve_live_run()
    emit({"type": "stage", "stage": "search", "status": "running", "message": "Searching the live web for official pricing pages."})
    search_started = time.time()
    results, search_errors = search_web(query, region, vendors)
    pages = pick_pages(query, vendors, results)
    emit(
        {
            "type": "stage",
            "stage": "search",
            "status": "done" if pages else "warning",
            "seconds": round(time.time() - search_started, 1),
            "count": len(results),
            "message": f"{len(results)} results, {len(pages)} official pricing pages selected.",
            "pages": pages,
            "errors": search_errors[:4],
        }
    )
    if not pages:
        result = {
            "run_id": run_id,
            "query": query,
            "region": region,
            "seats": seats,
            "vendors_requested": vendors,
            "vendors": [],
            "pages": [],
            "monitor": None,
            "screenshot": None,
            "errors": search_errors + ["No official pricing page found. Try naming the vendors."],
            "checked_at": _now(),
            "cached": False,
        }
        emit({"type": "done", "result": result})
        return result

    emit({"type": "stage", "stage": "fetch", "status": "running", "message": f"Reading {len(pages)} pricing pages."})
    fetch_started = time.time()
    fetched, fetch_errors = fetch_pages(pages)
    emit(
        {
            "type": "stage",
            "stage": "fetch",
            "status": "done",
            "seconds": round(time.time() - fetch_started, 1),
            "count": len(fetched),
            "pages": [{"url": p.get("final_url") or p["url"], "title": p.get("title"), "chars": len(p.get("text") or "")} for p in fetched],
            "errors": fetch_errors[:4],
            "message": f"{sum(len(p.get('text') or '') for p in fetched):,} characters read.",
        }
    )

    agent_targets = fetched[:MAX_AGENTS]
    emit(
        {
            "type": "stage",
            "stage": "agent",
            "status": "running",
            "count": len(agent_targets),
            "message": f"An agent is reading {len(agent_targets)} pricing page(s) in a real browser.",
        }
    )
    agent_started = time.time()
    agent_results: dict[str, dict] = {}

    def work(page):
        return page["url"], run_agent(query, page, seats)

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(agent_targets)))
    futures = {pool.submit(work, page): page for page in agent_targets}
    done, not_done = concurrent.futures.wait(futures, timeout=AGENT_DEADLINE)
    for future in done:
        try:
            url, outcome = future.result(timeout=2)
            agent_results[url] = outcome
        except Exception as exc:
            emit({"type": "log", "message": f"agent error: {exc}"})
    if not_done:
        emit({"type": "log", "message": f"{len(not_done)} agent(s) passed the {AGENT_DEADLINE}s deadline; their pages fall back to page text."})
    # Do not block the response on a slow browser run; its result is discarded.
    pool.shutdown(wait=False, cancel_futures=True)

    normalized: list[dict] = []
    for page in fetched:
        if page["url"] in agent_results:
            vendor = normalize_agent(query, page, agent_results[page["url"]], seats)
        else:
            vendor = heuristic_vendor(query, page)
        normalized.append(vendor)

    emit(
        {
            "type": "stage",
            "stage": "agent",
            "status": "done",
            "seconds": round(time.time() - agent_started, 1),
            "count": len(agent_targets),
            "message": "Pricing extracted and normalized.",
            "vendors": [{"vendor": v["vendor"], "plans": len(v["plans"]), "status": v["agent_status"]} for v in normalized],
        }
    )

    vendors_sorted = sorted(
        normalized,
        key=lambda v: (v["at_usage"] is None, v["at_usage"] if v["at_usage"] is not None else 10**9),
    )

    if vendors_sorted:
        top = vendors_sorted[0]
        emit({"type": "stage", "stage": "browser", "status": "running", "message": f"Capturing a visual receipt of {top['domain']}."})
        shot, shot_error = capture_receipt(top["url"], run_id)
        emit({"type": "stage", "stage": "browser", "status": "done" if shot else "warning", "screenshot": shot, "error": shot_error, "message": "Visual receipt captured." if shot else "Screenshot skipped."})
    else:
        shot = None

    monitor = None
    if vendors_sorted:
        emit({"type": "stage", "stage": "monitor", "status": "running", "message": "Starting a daily price watcher."})
        monitor = start_monitor(vendors_sorted[0])
        emit(
            {
                "type": "stage",
                "stage": "monitor",
                "status": "done" if monitor and not monitor.get("error") else "warning",
                "monitor": monitor,
                "message": "Watcher active." if monitor and not monitor.get("error") else "Watcher could not start.",
            }
        )
    result = {
        "run_id": run_id,
        "query": query,
        "region": region,
        "seats": seats,
        "vendors_requested": vendors,
        "vendors": vendors_sorted,
        "pages": [{"url": p.get("final_url") or p["url"], "title": p.get("title"), "score": p.get("score")} for p in pages],
        "monitor": monitor if monitor and not monitor.get("error") else None,
        "screenshot": shot,
        "errors": search_errors + fetch_errors,
        "checked_at": _now(),
        "cached": False,
    }

    cache[key] = {"_ts": time.time(), "result": result}
    _save_json(CACHE_FILE, cache)
    runs = _load_json(RUNS_FILE, {})
    runs[run_id] = result
    _save_json(RUNS_FILE, {k: runs[k] for k in list(runs)[-60:]})
    emit({"type": "done", "result": result})
    return result
