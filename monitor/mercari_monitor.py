#!/usr/bin/env python3
"""
Mercari Monitor — API rewrite (curl-cffi + DPoP, no Selenium)

Architecture:
- Direct JSON API calls to api.mercari.jp instead of browser scraping
- curl-cffi impersonates Chrome TLS fingerprint to pass Cloudflare
- DPoP (ES256 ECDSA) for Mercari API authentication
- asyncio + semaphores instead of ThreadPoolExecutor
- Paginate per search until a known item ID is hit (cursor-based dedup)
- Cold-start priming cycle seeds seen_ids without posting
"""

import asyncio, json, os, re, sys, time, uuid, base64, threading
from datetime import datetime
from pathlib import Path

import requests
try:
    from deep_translator import GoogleTranslator
    _TRANSLATE_AVAILABLE = True
except ImportError:
    _TRANSLATE_AVAILABLE = False

from curl_cffi.requests import AsyncSession
from cryptography.hazmat.primitives.asymmetric.ec import generate_private_key, SECP256R1
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec as _ec

# ── Paths / env ───────────────────────────────────────────────────────────────

_here       = os.path.dirname(os.path.abspath(__file__))
DATA_DIR    = os.environ.get("DATA_DIR", _here)
CONFIG_PATH = os.path.join(DATA_DIR, "mercari_config.json")
SEEN_FILE   = os.path.join(DATA_DIR, "seen_ids.json")
BOT_TOKEN   = os.environ.get("MERCARI_BOT_TOKEN", "")

# ── Tuning ────────────────────────────────────────────────────────────────────

SEARCH_SEM    = 15   # concurrent search API calls
PRODUCT_SEM   = 10   # concurrent product-detail calls
CYCLE_SLEEP   = 15   # target seconds between cycle starts
MAX_PAGES     = 3    # pages of SORT_SCORE per normal cycle  (6 items/page → 18 max)
CREATED_PAGES = 3    # pages of SORT_CREATED_TIME per normal cycle (catches recently repriced)
PRIMING_PAGES = 3    # pages per sort during cold-start priming
PAGE_SIZE     = 6

# Discord mention targets
LUNANURAH_ID = "239515401640345601"

# ── Mercari API ───────────────────────────────────────────────────────────────

SEARCH_URL  = "https://api.mercari.jp/v2/entities:search"
PRODUCT_URL = (
    "https://api.mercari.jp/items/get?id={id}"
    "&include_item_attributes=true"
    "&include_non_ui_item_attributes=true"
    "&country_code=US"
)

_BASE_HEADERS = {
    "accept":             "application/json, text/plain, */*",
    "accept-language":    "ja",
    "origin":             "https://jp.mercari.com",
    "referer":            "https://jp.mercari.com/",
    "sec-ch-ua":          '"Google Chrome";v="136", "Chromium";v="136", "Not)A;Brand";v="24"',
    "sec-ch-ua-mobile":   "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest":     "empty",
    "sec-fetch-mode":     "cors",
    "sec-fetch-site":     "cross-site",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/136.0.0.0 Safari/537.36"
    ),
    "x-country-code": "US",
    "x-platform":     "web",
}

# ── DPoP signer ───────────────────────────────────────────────────────────────

def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

def _i2b(n: int) -> bytes:
    return n.to_bytes(32, "big")


class DPoPSigner:
    def __init__(self):
        self._priv = generate_private_key(SECP256R1())
        pub = self._priv.public_key().public_numbers()
        self.jwk = {
            "crv": "P-256", "kty": "EC",
            "x": _b64u(_i2b(pub.x)), "y": _b64u(_i2b(pub.y)),
        }
        self.uuid = str(uuid.uuid4())

    def token(self, url: str, method: str) -> str:
        hdr = _b64u(json.dumps(
            {"typ": "dpop+jwt", "alg": "ES256", "jwk": self.jwk},
            separators=(",", ":"),
        ).encode())
        pay = _b64u(json.dumps(
            {"iat": int(time.time()), "jti": str(uuid.uuid4()),
             "htu": url, "htm": method.upper(), "uuid": self.uuid},
            separators=(",", ":"),
        ).encode())
        msg = f"{hdr}.{pay}".encode()
        der = self._priv.sign(msg, _ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        return f"{hdr}.{pay}.{_b64u(_i2b(r) + _i2b(s))}"


# ── Config watcher ────────────────────────────────────────────────────────────

class ConfigWatcher:
    """Reloads mercari_config.json when the file changes (bot writes it)."""

    def __init__(self):
        self._lock     = threading.Lock()
        self._searches = []
        self._channels = {}
        self._mtime    = 0.0
        self.reload()

    def reload(self):
        try:
            with open(CONFIG_PATH, encoding="utf-8-sig") as f:
                data = json.load(f)
            searches, channels = [], {}
            for s in data.get("searches", []):
                if not s.get("enabled", True):
                    continue
                searches.append(s)
                g, c = s.get("group"), s.get("channel_id")
                if g and c:
                    channels[g] = str(c)
            with self._lock:
                self._searches = searches
                self._channels = channels
                self._mtime    = os.path.getmtime(CONFIG_PATH)
            print(f"[config] {len(searches)} searches, {len(channels)} channels")
        except Exception as e:
            print(f"[config] reload error: {e}")

    def check(self):
        try:
            m = os.path.getmtime(CONFIG_PATH)
            if m > self._mtime:
                print("[config] change detected, reloading")
                self.reload()
        except Exception:
            pass

    @property
    def searches(self):
        with self._lock:
            return list(self._searches)

    @property
    def channels(self):
        with self._lock:
            return dict(self._channels)


# ── Seen IDs (dedup cache) ────────────────────────────────────────────────────

seen_ids: set = set()


def load_seen():
    global seen_ids
    try:
        with open(SEEN_FILE) as f:
            seen_ids = set(json.load(f))
        print(f"[seen] loaded {len(seen_ids)} IDs")
    except FileNotFoundError:
        print("[seen] no cache file — will prime on startup")
    except Exception as e:
        print(f"[seen] load error: {e}")


def save_seen():
    try:
        with open(SEEN_FILE, "w") as f:
            json.dump(list(seen_ids), f)
    except Exception as e:
        print(f"[seen] save error: {e}")


# ── Discord ───────────────────────────────────────────────────────────────────

_disc_locks: dict = {}   # channel_id -> asyncio.Lock
_disc_last:  dict = {}   # channel_id -> last_send_timestamp
_DISC_MIN   = 1.1        # minimum seconds between sends to the same channel


def _channel_lock(channel_id: str) -> asyncio.Lock:
    if channel_id not in _disc_locks:
        _disc_locks[channel_id] = asyncio.Lock()
    return _disc_locks[channel_id]


def _do_post(channel_id: str, payload: dict):
    """Sync Discord REST call — runs in thread executor."""
    url  = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    hdrs = {"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"}
    for attempt in range(4):
        try:
            r = requests.post(url, json=payload, headers=hdrs, timeout=10)
            if r.status_code in (200, 201, 204):
                return
            if r.status_code == 429:
                wait = float(r.headers.get("Retry-After", min(2 ** attempt, 16)))
                print(f"[discord] 429 on {channel_id}, sleeping {wait:.1f}s")
                time.sleep(wait)
            else:
                print(f"[discord] HTTP {r.status_code} on {channel_id}: {r.text[:120]}")
                if attempt < 3:
                    time.sleep(2 ** attempt)
        except Exception as e:
            print(f"[discord] error: {e}")
            if attempt < 3:
                time.sleep(2 ** attempt)


async def send_discord(channel_id: str, payload: dict):
    lock = _channel_lock(channel_id)
    async with lock:
        now  = asyncio.get_event_loop().time()
        wait = _DISC_MIN - (now - _disc_last.get(channel_id, 0.0))
        if wait > 0:
            await asyncio.sleep(wait)
        _disc_last[channel_id] = asyncio.get_event_loop().time()
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _do_post, channel_id, payload)


# ── Filters ───────────────────────────────────────────────────────────────────

_COLOR_KW = {
    "brown_color":  ["ブラウン","茶","ベージュ","キャメル","モカ","チョコ","brown","beige","camel","mocha","tan"],
    "black_color":  ["ブラック","黒","くろ","black"],
    "white_color":  ["ホワイト","白","white"],
    "pink_color":   ["ピンク","pink"],
    "pastel_color": ["パステル","淡","薄","ペール","ラベンダー","ミント","pale","pastel","lavender","mint"],
}


def name_passes_filter(name: str, filter_cfg: dict) -> bool:
    """Name-based pre-filter. Price check for under_50_usd happens later."""
    ft = filter_cfg.get("type", "no_filter")
    if ft == "no_filter" or ft == "under_50_usd":
        return True
    if ft in _COLOR_KW:
        n = name.lower()
        return any(k.lower() in n for k in _COLOR_KW[ft])
    if ft == "keyword_filter":
        kw = filter_cfg.get("keyword") or ""
        kws = filter_cfg.get("keywords") or ([kw] if kw else [])
        if isinstance(kws, str):
            kws = [kws]
        n = name.lower()
        return any(k.lower() in n for k in kws)
    return True  # unknown filter type — let through


def filter_label(filter_cfg: dict) -> str:
    ft = filter_cfg.get("type", "no_filter")
    labels = {
        "no_filter":    "No Filter",
        "black_color":  "Black Color",
        "brown_color":  "Brown Color",
        "white_color":  "White Color",
        "pink_color":   "Pink Color",
        "pastel_color": "Pastel Color",
        "under_50_usd": "Under $50 USD",
    }
    if ft in labels:
        return labels[ft]
    if ft == "keyword_filter":
        kw = filter_cfg.get("keyword") or str(filter_cfg.get("keywords", ""))
        return f"Keyword: {kw}"
    return ft


def translate(text: str) -> str:
    """Translate Japanese text to English. Returns original on failure."""
    if not _TRANSLATE_AVAILABLE or not text or not text.strip():
        return ""
    try:
        result = GoogleTranslator(source="ja", target="en").translate(text[:500])
        return result or ""
    except Exception:
        return ""


# ── Helpers ───────────────────────────────────────────────────────────────────

def fromjapan_link(item_id: str):
    if not re.match(r"^m\d+$", item_id):
        return None
    return (
        "https://www.fromjapan.co.jp/japan/en/special/order/confirm/"
        f"https%3A%2F%2Fjp.mercari.com%2Fitem%2F{item_id}/N_1"
    )


def should_mention(group: str, usd):
    if group == "lgb_stigmata_he_gn" and usd is not None and usd <= 100.0:
        return LUNANURAH_ID
    if group == "alice_auaa" and usd is not None and usd <= 70.0:
        return LUNANURAH_ID
    return None


def fmt_price(price_jpy: int, price_usd) -> str:
    jpy = f"¥{price_jpy:,}"
    if price_usd is not None:
        return f"{jpy} (${price_usd:.2f} USD)"
    return f"{jpy} (~${price_jpy / 152:.0f} USD)"


def item_photo(item: dict, detail_photos=None) -> str:
    """Best available photo URL. detail_photos is list of URL strings from product API."""
    if detail_photos:
        return detail_photos[0]
    search_photos = item.get("photos", [])
    if search_photos:
        uri = search_photos[0].get("uri", "")
        return uri.replace("/webp/", "/orig/")
    thumbs = item.get("thumbnails", [])
    return thumbs[0] if thumbs else ""


# Embed sidebar colours per filter type
_EMBED_COLORS = {
    "no_filter":     0x5865F2,  # Discord blurple
    "black_color":   0x23272A,  # near-black
    "brown_color":   0x8B4513,  # saddle brown
    "white_color":   0xC8C8C8,  # light grey
    "pink_color":    0xFF91A4,  # pink
    "pastel_color":  0xB39DDB,  # lavender
    "under_50_usd":  0x57F287,  # green (good deal)
    "keyword_filter":0xFEE75C,  # yellow
}


def build_payload(item: dict, cfg: dict, filter_type: str, filter_display: str,
                  price_usd, photo_url: str,
                  title_en: str = "", description_en: str = "") -> dict:
    """Build the full Discord API message payload (embed + optional mention)."""
    item_id   = item.get("id", "")
    name      = item.get("name", "")
    price_jpy = int(item.get("price", 0) or 0)
    group     = cfg.get("group", "")
    term      = cfg.get("term", "")
    brand     = (item.get("itemBrand") or {}).get("name", "")
    size      = (item.get("itemSize") or {}).get("name", "")
    created   = int(item.get("created", 0) or 0)
    item_url  = f"https://jp.mercari.com/item/{item_id}"
    fj        = fromjapan_link(item_id)
    mention   = should_mention(group, price_usd)
    color     = _EMBED_COLORS.get(filter_type, 0x5865F2)

    # Embed description: English title (italic) + translated description
    desc_parts = []
    if title_en:
        desc_parts.append(f"*{title_en}*")
    if description_en:
        snippet = description_en[:200].rstrip()
        if len(description_en) > 200:
            snippet += "..."
        desc_parts.append(snippet)
    embed_desc = "\n\n".join(desc_parts)

    # Inline fields — Discord shows up to 3 side by side
    fields = []
    fields.append({"name": "Price",  "value": fmt_price(price_jpy, price_usd), "inline": True})
    if brand:
        fields.append({"name": "Brand",  "value": brand, "inline": True})
    if size:
        fields.append({"name": "Size",   "value": size,  "inline": True})
    if created:
        fields.append({"name": "Listed", "value": f"<t:{created}:R>\n<t:{created}:f>", "inline": True})

    # Links field
    links = f"[Mercari]({item_url})"
    if fj:
        links += f" · [FromJapan]({fj})"
    fields.append({"name": "Links", "value": links, "inline": False})

    search_label = term or (f"Brand:{cfg.get('brand_id')}" if cfg.get("brand_id") else "")
    embed = {
        "color":       color,
        "author":      {"name": f"🛒 {group.upper()} | MERCARI"},
        "title":       name[:256],
        "url":         item_url,
        "description": embed_desc or None,
        "fields":      fields,
        "footer":      {"text": f"Search: {search_label}  ·  Filter: {filter_display}"},
    }
    if photo_url:
        embed["image"] = {"url": photo_url}

    # Remove None description so Discord doesn't complain
    if embed["description"] is None:
        del embed["description"]

    payload: dict = {"embeds": [embed]}
    if mention:
        payload["content"] = f"<@{mention}>"

    return payload


# ── API calls ─────────────────────────────────────────────────────────────────

async def api_search(session, signer, keyword: str, page_token: str, sem,
                     sort: str = "SORT_SCORE", brand_ids: list = None):
    async with sem:
        dpop = signer.token(SEARCH_URL, "POST")
        body = {
            "userId": "", "pageSize": PAGE_SIZE, "pageToken": page_token,
            "searchSessionId": uuid.uuid4().hex,
            "source": "BaseSerp", "indexRouting": "INDEX_ROUTING_UNSPECIFIED",
            "thumbnailTypes": [],
            "searchCondition": {
                "keyword": keyword, "excludeKeyword": "",
                "sort": sort, "order": "ORDER_DESC",
                "status": [],
                "sizeId": [], "categoryId": [],
                "brandId": brand_ids if brand_ids else [],
                "sellerId": [],
                "priceMin": 0, "priceMax": 0, "itemConditionId": [],
                "shippingPayerId": [], "shippingFromArea": [], "shippingMethod": [],
                "colorId": [], "hasCoupon": False, "attributes": [], "itemTypes": [],
                "skuIds": [], "shopIds": [], "excludeShippingMethodIds": [],
            },
            "serviceFrom": "suruga", "withItemBrand": True, "withItemSize": True,
            "withItemPromotions": True, "withItemSizes": True, "withShopname": False,
            "useDynamicAttribute": True, "withOfferPricePromotion": True,
            "withAuction": True, "laplaceDeviceUuid": signer.uuid,
        }
        label = f"brand:{brand_ids}" if brand_ids else f"'{keyword}'"
        try:
            r = await session.post(
                SEARCH_URL,
                json=body,
                headers={**_BASE_HEADERS, "dpop": dpop, "content-type": "application/json"},
                timeout=25,
            )
            if r.status_code == 200:
                d = r.json()
                return d.get("items", []), d.get("nextPageToken", "")
            if r.status_code == 429:
                print(f"[search] 429 rate-limit for {label}")
            else:
                print(f"[search] HTTP {r.status_code} for {label}")
        except Exception as e:
            print(f"[search] error for {label}: {e}")
        return [], ""


async def api_product(session, signer, item_id: str, sem):
    """Fetch product detail for exact USD price. Returns data dict or None."""
    url = PRODUCT_URL.format(id=item_id)
    async with sem:
        dpop = signer.token(url, "GET")
        try:
            r = await session.get(url, headers={**_BASE_HEADERS, "dpop": dpop}, timeout=25)
            if r.status_code == 200:
                return r.json().get("data", {})
            if r.status_code != 400:  # 400 = BEYOND/shop items, not an error
                print(f"[product] HTTP {r.status_code} for {item_id}")
        except Exception as e:
            print(f"[product] error for {item_id}: {e}")
        return None


# ── Phase-based cycle ─────────────────────────────────────────────────────────
#
# Phase 1 — COLLECT: All keyword sweeps + brand-ID sweeps run concurrently.
#   Each new item lands in cycle_results exactly once (cycle_seen gates dupes).
#   seen_ids is read-only here — no writes until Phase 3.
#
# Phase 2 — ROUTE+POST: For each unique item, determine every (channel, filter)
#   target, fetch product detail ONCE, translate ONCE, post to each channel.
#   Brand-ID items fan out to ALL configs sharing that brand_id.
#   Keyword items route to the specific config(s) that found them.
#   posted_this_cycle dedupes (item_id, channel_id) within the cycle.
#
# Phase 3 — COMMIT: seen_ids.update(cycle_results), save.


async def _collect_keyword(session, signer, cfg: dict, search_sem,
                           cycle_seen: set, cycle_results: dict, cycle_sources: dict,
                           post: bool):
    """Keyword sweep for one config. Populates cycle_results / cycle_sources."""
    keyword       = cfg.get("term", "")
    max_pages     = MAX_PAGES     if post else PRIMING_PAGES
    created_pages = CREATED_PAGES if post else PRIMING_PAGES

    # Optional brand scoping. A generic keyword (e.g. "sleeveless mini dress")
    # matches every brand and floods the channel. When an entry opts in with
    # scope_to_brand + a brand_id, send both together so the search returns only
    # that brand's matching items (Mercari's API intersects keyword AND brandId).
    kw_brand_ids = ([cfg["brand_id"]]
                    if cfg.get("scope_to_brand") and cfg.get("brand_id")
                    else None)

    for sort, pages, stop_on_known in [
        ("SORT_SCORE",        max_pages,     True),
        ("SORT_CREATED_TIME", created_pages, False),
    ]:
        page_token = ""
        for _ in range(pages):
            items, next_token = await api_search(session, signer, keyword, page_token,
                                                 search_sem, sort, brand_ids=kw_brand_ids)
            if not items:
                break
            should_stop = False
            for item in items:
                iid = item.get("id", "")
                if not iid:
                    continue
                if iid in seen_ids or iid in cycle_seen:
                    if stop_on_known:
                        should_stop = True
                        break
                    continue
                cycle_seen.add(iid)
                if item.get("status") == "ITEM_STATUS_ON_SALE":
                    if iid not in cycle_results:
                        cycle_results[iid] = item
                        cycle_sources[iid] = {"brand_ids": set(), "kw_cfgs": []}
                    if cfg not in cycle_sources[iid]["kw_cfgs"]:
                        cycle_sources[iid]["kw_cfgs"].append(cfg)
            if should_stop or not next_token:
                break
            page_token = next_token


async def _collect_brand(session, signer, brand_id: int, search_sem,
                         cycle_seen: set, cycle_results: dict, cycle_sources: dict,
                         post: bool):
    """Brand-ID sweep. Populates cycle_results / cycle_sources."""
    max_pages     = MAX_PAGES     if post else PRIMING_PAGES
    created_pages = CREATED_PAGES if post else PRIMING_PAGES

    for sort, pages, stop_on_known in [
        ("SORT_SCORE",        max_pages,     True),
        ("SORT_CREATED_TIME", created_pages, False),
    ]:
        page_token = ""
        for _ in range(pages):
            items, next_token = await api_search(session, signer, "", page_token,
                                                 search_sem, sort,
                                                 brand_ids=[brand_id])
            if not items:
                break
            should_stop = False
            for item in items:
                iid = item.get("id", "")
                if not iid:
                    continue
                if iid in seen_ids or iid in cycle_seen:
                    if stop_on_known:
                        should_stop = True
                        break
                    continue
                cycle_seen.add(iid)
                if item.get("status") == "ITEM_STATUS_ON_SALE":
                    if iid not in cycle_results:
                        cycle_results[iid] = item
                        cycle_sources[iid] = {"brand_ids": set(), "kw_cfgs": []}
                    cycle_sources[iid]["brand_ids"].add(brand_id)
            if should_stop or not next_token:
                break
            page_token = next_token


async def _route_and_post_all(session, signer, cycle_results: dict, cycle_sources: dict,
                               brand_to_cfgs: dict, product_sem):
    """Phase 2: route every collected item to its qualifying channels and post."""

    posted_this_cycle: set = set()  # (item_id, channel_id)

    async def post_item(iid: str, item: dict):
        sources   = cycle_sources[iid]
        name      = item.get("name", "")
        price_jpy = int(item.get("price", 0) or 0)

        # Build deduplicated target cfgs: brand fan-out first, then keyword sources
        target_cfgs  = []
        seen_cfg_ids: set = set()
        for bid in sources["brand_ids"]:
            for cfg in brand_to_cfgs.get(bid, []):
                cid = cfg.get("id")
                if cid not in seen_cfg_ids:
                    target_cfgs.append(cfg)
                    seen_cfg_ids.add(cid)
        for cfg in sources["kw_cfgs"]:
            cid = cfg.get("id")
            if cid not in seen_cfg_ids:
                target_cfgs.append(cfg)
                seen_cfg_ids.add(cid)

        if not target_cfgs:
            return

        # Name + rough-price pre-filter to avoid fetching product detail unnecessarily
        seen_channels: set = set()
        pre_filtered = []  # [(cfg, filter_cfg, channel_id)]
        for cfg in target_cfgs:
            filter_cfg  = cfg.get("filter", {})
            filter_type = filter_cfg.get("type", "no_filter")
            channel_id  = str(cfg.get("channel_id", "")) if cfg.get("channel_id") else None
            if not channel_id or channel_id in seen_channels:
                continue
            if (iid, channel_id) in posted_this_cycle:
                continue
            if not name_passes_filter(name, filter_cfg):
                continue
            if filter_type == "under_50_usd" and price_jpy > 9150:
                continue
            pre_filtered.append((cfg, filter_cfg, channel_id))
            seen_channels.add(channel_id)

        if not pre_filtered:
            return

        # Fetch product detail once per item
        pd            = await api_product(session, signer, iid, product_sem)
        price_usd     = None
        detail_photos = None
        description   = ""
        if pd:
            conv          = pd.get("converted_price") or {}
            price_usd     = conv.get("price")
            detail_photos = pd.get("photos") or None
            description   = pd.get("description", "") or ""
        if price_usd is None:
            price_usd = price_jpy / 152.0

        # Translate once per item
        title_en, desc_en = await asyncio.gather(
            asyncio.get_event_loop().run_in_executor(None, translate, name),
            asyncio.get_event_loop().run_in_executor(None, translate, description),
        )

        photo = item_photo(item, detail_photos)

        for cfg, filter_cfg, channel_id in pre_filtered:
            filter_type = filter_cfg.get("type", "no_filter")
            if filter_type == "under_50_usd" and price_usd > 50.0:
                continue
            f_label = filter_label(filter_cfg)
            if filter_type == "under_50_usd":
                f_label = f"Under $50 (${price_usd:.2f})"
            payload = build_payload(item, cfg, filter_type, f_label, price_usd, photo,
                                    title_en, desc_en)
            group = cfg.get("group", "")
            print(f"[post] [{group}] {iid}  {name[:60]}")
            await send_discord(channel_id, payload)
            posted_this_cycle.add((iid, channel_id))

    await asyncio.gather(*[post_item(iid, item) for iid, item in cycle_results.items()])


# ── Cycle runner ──────────────────────────────────────────────────────────────

async def run_cycle(searches: list, signer, post: bool):
    search_sem  = asyncio.Semaphore(SEARCH_SEM)
    product_sem = asyncio.Semaphore(PRODUCT_SEM)

    # Phase 1 — collect
    cycle_seen    = set()
    cycle_results = {}  # item_id → item data
    cycle_sources = {}  # item_id → {"brand_ids": set(), "kw_cfgs": list}

    # One brand-ID sweep per unique brand_id found in the config.
    # scope_to_brand entries are keyword-driven (their brand_id only narrows
    # their OWN keyword search, see _collect_keyword). They must NOT be brand
    # fan-out targets, or the full brand catalogue would flood their channel and
    # defeat the scoping. Their brand still triggers a sweep if another normal
    # entry shares it; if none does, no full sweep runs for it — which is right.
    brand_to_cfgs: dict = {}
    for cfg in searches:
        bid = cfg.get("brand_id")
        if bid and not cfg.get("scope_to_brand"):
            brand_to_cfgs.setdefault(bid, []).append(cfg)

    async with AsyncSession(impersonate="chrome136") as session:
        tasks = []
        for cfg in searches:
            if cfg.get("term", "").strip():
                tasks.append(_collect_keyword(session, signer, cfg, search_sem,
                                              cycle_seen, cycle_results, cycle_sources, post))
        for bid in brand_to_cfgs:
            tasks.append(_collect_brand(session, signer, bid, search_sem,
                                        cycle_seen, cycle_results, cycle_sources, post))
        await asyncio.gather(*tasks)

        # Phase 2 — route and post (skipped in priming mode)
        if post and cycle_results:
            await _route_and_post_all(session, signer, cycle_results, cycle_sources,
                                      brand_to_cfgs, product_sem)

    # Phase 3 — commit
    seen_ids.update(cycle_results.keys())


# ── Entry point ───────────────────────────────────────────────────────────────

async def main():
    if not BOT_TOKEN:
        print("WARNING: MERCARI_BOT_TOKEN not set — Discord posts will fail")

    load_seen()
    config = ConfigWatcher()
    signer = DPoPSigner()

    # Cold-start: prime seen_ids so we don't flood old listings
    if not seen_ids:
        print(f"[startup] Cold start — priming {len(config.searches)} searches "
              f"({PRIMING_PAGES} pages each), no posts")
        t0 = time.time()
        await run_cycle(config.searches, signer, post=False)
        save_seen()
        print(f"[startup] Primed {len(seen_ids)} IDs in {time.time()-t0:.1f}s")
    else:
        print(f"[startup] Resumed with {len(seen_ids)} known IDs")

    # Main monitoring loop
    cycle = 0
    while True:
        cycle += 1
        config.check()
        searches = config.searches

        t0 = time.time()
        try:
            await run_cycle(searches, signer, post=True)
        except Exception as e:
            print(f"[cycle {cycle}] unhandled error: {e}")

        save_seen()
        elapsed = time.time() - t0
        print(f"[cycle {cycle}] {elapsed:.1f}s  seen={len(seen_ids)}")

        sleep = max(1.0, CYCLE_SLEEP - elapsed)
        await asyncio.sleep(sleep)


if __name__ == "__main__":
    asyncio.run(main())
