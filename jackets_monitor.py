#!/usr/bin/env python3
"""High-end jacket deals monitor for Men's M and Women's S (pure Python 3 stdlib).

Monitors technical shells, down/insulated jackets, fleeces/midlayers, and
heritage/urban jackets across:
  - Arc'teryx US Outlet & Veilance (Men's M & Women's S)
  - Evo, Sports Basement, Feathered Friends, Outdoor Gear Exchange (GearX),
    Ascent Outdoors, Neptune Mountaineering, and Next Adventure
  - Direct makers: Filson, Stio, Outdoor Research, Cotopaxi, Flylow, Mission Workshop

Uses strict per-brand discount thresholds so only rare, high-value deals alert.
Deduplicates via jackets_state.json and sends Gmail SMTP SSL emails.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import datetime as dt
import gzip
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
import zlib
from email.message import EmailMessage
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Configuration (edit target sizes, brand thresholds, or exclusions here)
# ---------------------------------------------------------------------------

DEFAULT_STATE_FILE = Path(__file__).resolve().parent / "jackets_state.json"

# Target sizes by gender
TARGET_SIZES: dict[str, set[str]] = {
    "mens": {
        "M",
        "MD",
        "MED",
        "MEDIUM",
        "M-REG",
        "M REG",
        "REG M",
        "M / REG",
        "M REGULAR",
        "REGULAR M",
        "MEN'S M",
        "MENS M",
    },
    "womens": {
        "S",
        "SM",
        "SMALL",
        "S-REG",
        "S REG",
        "REG S",
        "S / REG",
        "S REGULAR",
        "REGULAR S",
        "WOMEN'S S",
        "WOMENS S",
    },
}

GENDER_LABELS: dict[str, str] = {
    "mens": "Men's M",
    "womens": "Women's S",
}

# Strict per-brand minimum discount percentages (inclusive >=).
# Both direct stores and multi-brand retailers look up the normalized brand here.
BRAND_MIN_DISCOUNT: dict[str, float] = {
    # Cult small-batch down (almost never discounts)
    "feathered friends": 30.0,
    # Ultra-premium alpine / technical / urban outerwear
    "arc'teryx": 45.0,
    "arcteryx": 45.0,
    "arc'teryx veilance": 45.0,
    "norrona": 45.0,
    "norrøna": 45.0,
    "mission workshop": 45.0,
    # Top-tier outdoor & heritage (>= 60% off)
    "patagonia": 60.0,
    "filson": 60.0,
    # Solid non-top-tier technical / mixed outdoor (>= 65% off)
    "the north face": 65.0,
    "stio": 65.0,
    "rab": 65.0,
    "mammut": 65.0,
    "outdoor research": 65.0,
    "black diamond": 65.0,
    "flylow": 65.0,
    "flylow gear": 65.0,
    # Mid-tier / lifestyle / frequent-clearance outdoor (>= 70% off)
    "cotopaxi": 70.0,
    "mountain hardwear": 70.0,
    "helly hansen": 70.0,
    "marmot": 70.0,
}

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

HTTP_TIMEOUT_SECONDS = 20
HTTP_MAX_RETRIES = 3
SHOPIFY_PAGE_LIMIT = 250
SHOPIFY_MAX_PAGES = 6
MAX_CONCURRENT_SOURCES = 4

NEXT_DATA_RE = re.compile(
    r'<script[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclasses.dataclass(frozen=True)
class CollectionSpec:
    handle: str  # Shopify collection handle or Arc'teryx Outlet path
    gender: str  # "mens", "womens", or "auto"
    default_gender: str = ""  # Fallback when gender=="auto" and title omits gender
    require_keyword: str = ""  # "", "jacket" (jackets+fleeces), or "fleece" (fleeces only)


@dataclasses.dataclass(frozen=True)
class JacketSource:
    source_id: str
    display_name: str
    kind: str  # "shopify_collections" or "arcteryx_outlet"
    base_url: str
    collections: tuple[CollectionSpec, ...]
    fixed_brand: str = ""  # Non-empty for single-brand direct stores
    require_jacket_keyword: bool = False  # True for mixed apparel collections (e.g. Veilance)


SOURCES: tuple[JacketSource, ...] = (
    JacketSource(
        source_id="arcteryx_outlet",
        display_name="Arc'teryx US Outlet",
        kind="arcteryx_outlet",
        base_url="https://outlet.arcteryx.com",
        fixed_brand="Arc'teryx",
        collections=(
            CollectionSpec("us/en/c/mens/shell-jackets", gender="mens"),
            CollectionSpec("us/en/c/mens/insulated-jackets", gender="mens"),
            CollectionSpec("us/en/c/mens/fleece", gender="mens"),
            CollectionSpec("us/en/c/womens/shell-jackets", gender="womens"),
            CollectionSpec("us/en/c/womens/insulated-jackets", gender="womens"),
            CollectionSpec("us/en/c/womens/fleece", gender="womens"),
        ),
    ),
    JacketSource(
        source_id="arcteryx_veilance",
        display_name="Arc'teryx Veilance Outlet",
        kind="arcteryx_outlet",
        base_url="https://outlet.arcteryx.com",
        fixed_brand="Arc'teryx Veilance",
        require_jacket_keyword=True,
        collections=(
            CollectionSpec("us/en/c/veilance", gender="auto"),
        ),
    ),
    JacketSource(
        source_id="evo",
        display_name="Evo",
        kind="shopify_collections",
        base_url="https://www.evo.com",
        collections=(
            CollectionSpec("sale-mens-jackets", gender="mens"),
            CollectionSpec("mens-jackets", gender="mens"),
            CollectionSpec("mens-hoodies-sweatshirts", gender="mens", require_keyword="fleece"),
            CollectionSpec("sale-womens-jackets", gender="womens"),
            CollectionSpec("womens-jackets", gender="womens"),
            CollectionSpec("womens-hoodies-sweatshirts", gender="womens", require_keyword="fleece"),
            CollectionSpec("1-4-zip-fleece-pullovers", gender="auto"),
        ),
    ),
    JacketSource(
        source_id="sportsbasement",
        display_name="Sports Basement",
        kind="shopify_collections",
        base_url="https://shop.sportsbasement.com",
        collections=(
            CollectionSpec("mens-jackets", gender="mens"),
            CollectionSpec("mens-fleece", gender="mens"),
            CollectionSpec("womens-jackets", gender="womens"),
            CollectionSpec("womens-fleece", gender="womens"),
            CollectionSpec("fleece", gender="auto"),
        ),
    ),
    JacketSource(
        source_id="featheredfriends",
        display_name="Feathered Friends",
        kind="shopify_collections",
        base_url="https://featheredfriends.com",
        collections=(
            CollectionSpec("mens-down-jackets", gender="mens"),
            CollectionSpec("mens-hardshells", gender="mens"),
            CollectionSpec("mens-softshells", gender="mens"),
            CollectionSpec("mens-apparel", gender="mens", require_keyword="fleece"),
            CollectionSpec("womens-hardshells", gender="womens"),
            CollectionSpec("womens-softshells", gender="womens"),
            CollectionSpec("womens-apparel", gender="womens", require_keyword="fleece"),
            CollectionSpec("down-apparel", gender="auto", default_gender="mens"),
        ),
    ),
    JacketSource(
        source_id="gearx",
        display_name="Outdoor Gear Exchange",
        kind="shopify_collections",
        base_url="https://www.gearx.com",
        collections=(
            CollectionSpec("mens-jackets", gender="mens"),
            CollectionSpec("mens-fleece-tops", gender="mens"),
            CollectionSpec("womens-jackets", gender="womens"),
            CollectionSpec("womens-fleece-tops", gender="womens"),
        ),
    ),
    JacketSource(
        source_id="ascentoutdoors",
        display_name="Ascent Outdoors",
        kind="shopify_collections",
        base_url="https://ascentoutdoors.com",
        collections=(
            CollectionSpec("mens-jackets", gender="mens"),
            CollectionSpec("mens-fleece-jackets", gender="mens"),
            CollectionSpec("mens-sweaters-sweatshirts", gender="mens", require_keyword="fleece"),
            CollectionSpec("womens-jackets", gender="womens"),
            CollectionSpec("womens-fleece-jackets", gender="womens"),
            CollectionSpec("womens-sweaters-sweatshirts", gender="womens", require_keyword="fleece"),
        ),
    ),
    JacketSource(
        source_id="neptune",
        display_name="Neptune Mountaineering",
        kind="shopify_collections",
        base_url="https://neptunemountaineering.com",
        collections=(
            CollectionSpec("mens-outerwear", gender="mens"),
            CollectionSpec("mens-fleece", gender="mens"),
            CollectionSpec("womens-outerwear", gender="womens"),
            CollectionSpec("womens-fleece-jackets", gender="womens"),
        ),
    ),
    JacketSource(
        source_id="nextadventure",
        display_name="Next Adventure",
        kind="shopify_collections",
        base_url="https://www.nextadventure.net",
        collections=(
            CollectionSpec("c-snow-jackets", gender="auto"),
            CollectionSpec("c-puffy-jacket", gender="auto"),
            CollectionSpec("c-fleece-jacket", gender="auto"),
            CollectionSpec("c-shells-rain", gender="auto"),
            CollectionSpec("c-casual-jackets", gender="auto"),
        ),
    ),
    JacketSource(
        source_id="filson",
        display_name="Filson",
        kind="shopify_collections",
        base_url="https://www.filson.com",
        fixed_brand="Filson",
        collections=(
            CollectionSpec("outerwear", gender="auto", default_gender="mens"),
            CollectionSpec("fleece-jackets", gender="auto", default_gender="mens"),
            CollectionSpec("14-oz-heritage-fleece", gender="auto", default_gender="mens"),
            CollectionSpec("womens-outerwear", gender="womens"),
            CollectionSpec("womens-fleece-jackets", gender="womens"),
        ),
    ),
    JacketSource(
        source_id="stio",
        display_name="Stio",
        kind="shopify_collections",
        base_url="https://www.stio.com",
        fixed_brand="Stio",
        collections=(
            CollectionSpec("mens-jackets", gender="mens"),
            CollectionSpec("mens-fleece", gender="mens"),
            CollectionSpec("mens-midlayers", gender="mens", require_keyword="fleece"),
            CollectionSpec("womens-jackets", gender="womens"),
            CollectionSpec("womens-fleece", gender="womens"),
            CollectionSpec("womens-midlayers", gender="womens", require_keyword="fleece"),
        ),
    ),
    JacketSource(
        source_id="outdoorresearch",
        display_name="Outdoor Research",
        kind="shopify_collections",
        base_url="https://www.outdoorresearch.com",
        fixed_brand="Outdoor Research",
        collections=(
            CollectionSpec("mens-jackets", gender="mens"),
            CollectionSpec("mens-fleece", gender="mens"),
            CollectionSpec("womens-jackets", gender="womens"),
            CollectionSpec("womens-fleece", gender="womens"),
            CollectionSpec("fleece-collection", gender="auto"),
        ),
    ),
    JacketSource(
        source_id="cotopaxi",
        display_name="Cotopaxi",
        kind="shopify_collections",
        base_url="https://www.cotopaxi.com",
        fixed_brand="Cotopaxi",
        collections=(
            CollectionSpec("outerwear", gender="auto"),
            CollectionSpec("lightweight-fleece", gender="auto"),
            CollectionSpec("teca-fleece", gender="auto"),
            CollectionSpec("high-pile-fleece", gender="auto"),
        ),
    ),
    JacketSource(
        source_id="flylow",
        display_name="Flylow",
        kind="shopify_collections",
        base_url="https://flylowgear.com",
        fixed_brand="Flylow",
        collections=(
            CollectionSpec("mens-jackets", gender="mens"),
            CollectionSpec("mens-fleece", gender="mens"),
            CollectionSpec("mens-midlayers", gender="mens"),
            CollectionSpec("womens-jackets", gender="womens"),
            CollectionSpec("womens-fleece", gender="womens"),
            CollectionSpec("womens-midlayers", gender="womens"),
        ),
    ),
    JacketSource(
        source_id="missionworkshop",
        display_name="Mission Workshop",
        kind="shopify_collections",
        base_url="https://missionworkshop.com",
        fixed_brand="Mission Workshop",
        collections=(
            CollectionSpec("mens-jackets-outerwear", gender="mens"),
            CollectionSpec("mission-hoodies-sweaters", gender="mens", require_keyword="fleece"),
        ),
    ),
)

# Keywords identifying genuine technical/heritage fleeces in mixed hoodie/apparel collections
FLEECE_KEYWORDS: tuple[str, ...] = (
    "fleece",
    "polartec",
    "sherpa",
    "high-pile",
    "high pile",
    "microfleece",
    "micro-fleece",
    "synchilla",
    "snap-t",
    "better sweater",
    "micro-d",
    "micro d",
    "retro-x",
    "retro pile",
    "los gatos",
    "r1",
    "r2",
    "kyanite",
    "delta",
    "covert",
    "thermal pro",
    "power stretch",
    "powerstretch",
    "power grid",
    "grid",
    "warm1",
    "warm2",
    "warm3",
    "graviton",
    "nexus",
    "vigor",
    "turpin",
    "wilcox",
    "teca",
    "abrazo",
    "otero",
    "amado",
    "midlayer",
    "mid-layer",
    "zip neck",
    "zip-neck",
)

# Keywords confirming a jacket/outerwear/fleece item in mixed collections (like Veilance)
JACKET_KEYWORDS: tuple[str, ...] = (
    "jacket",
    "parka",
    "coat",
    "shell",
    "hoody",
    "hoodie",
    "anorak",
    "fleece",
    "cruiser",
    "trench",
    "bomber",
    "windbreaker",
    "pullover",
    "overshirt",
    "sweater",
    "blazer",
    "down",
    "insulated",
    "smock",
)

# Excluded only when the item is NOT a fleece (keeps Patagonia R1 Air Crew, Synchilla Crew, etc.)
NON_FLEECE_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "crew neck",
    "crewneck",
    "mockneck",
)

# Easy-to-edit exclusion keywords matched as exact whole words/phrases (case-insensitive)
EXCLUDE_KEYWORDS: tuple[str, ...] = (
    # Non-jacket / non-fleece clothing
    "vest",
    "vests",
    "gilet",
    "gilets",
    "pant",
    "pants",
    "bib",
    "bibs",
    "shorts",
    "skort",
    "skorts",
    "skirt",
    "skirts",
    "dress",
    "dresses",
    "tight",
    "tights",
    "legging",
    "leggings",
    "jogger",
    "joggers",
    "t-shirt",
    "t-shirts",
    "tee",
    "tees",
    "polo",
    "polos",
    "tank",
    "tanks",
    "henley",
    "sun hoody",
    "sun hoodie",
    "capilene",
    "cardigan",
    "base layer",
    "baselayer",
    "onesie",
    "jumpsuit",
    "overall",
    "overalls",
    # Accessories & gear (including fleece bags/slings/hats/gloves)
    "beanie",
    "beanies",
    "hat",
    "hats",
    "cap",
    "caps",
    "headband",
    "ear warmer",
    "glove",
    "gloves",
    "mitt",
    "mitts",
    "mitten",
    "mittens",
    "sock",
    "socks",
    "boot",
    "boots",
    "bootie",
    "booties",
    "shoe",
    "shoes",
    "slipper",
    "slippers",
    "gaiter",
    "gaiters",
    "balaclava",
    "scarf",
    "belt",
    "belts",
    "bag",
    "bags",
    "sling",
    "slings",
    "tote",
    "totes",
    "fanny",
    "hip pack",
    "waist pack",
    "crossbody",
    "cross-body",
    "pouch",
    "pouches",
    "backpack",
    "backpacks",
    "duffel",
    "duffle",
    "blanket",
    "sleeping bag",
    "pillow",
    "comforter",
    "tent",
    "bivy",
    "nikwax",
    "tech wash",
    "down wash",
    "gift card",
    "rental",
    # Kids / youth / teen / used
    "teen",
    "teens",
    "youth",
    "kid",
    "kids",
    "kid's",
    "kids'",
    "junior",
    "juniors",
    "jr",
    "jr.",
    "boy",
    "boys",
    "boy's",
    "boys'",
    "girl",
    "girls",
    "girl's",
    "girls'",
    "toddler",
    "infant",
    "baby",
    "dog",
    "used",
    "pre-owned",
    "preowned",
    "consignment",
    "refurbished",
    "secondhand",
    "second-hand",
    "demo",
)

# Reject pre-owned / consignment / rental / demo items tagged on Shopify stores
EXCLUDED_TAG_RE = re.compile(
    r"(?<!\w)(?:used|pre-owned|preowned|consignment|secondhand|second-hand|refurbished|rental|demo)(?!\w)",
    re.IGNORECASE,
)

MENS_RE = re.compile(r"\b(?:men'?s|m's)\b", re.IGNORECASE)
WOMENS_RE = re.compile(r"\b(?:women'?s|w's)\b", re.IGNORECASE)
W_PREFIX_RE = re.compile(r"^w\s+", re.IGNORECASE)
M_PREFIX_RE = re.compile(r"^m\s+", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class JacketDeal:
    state_key: str  # "<source_id>:<gender>:<variant_id>"
    source_id: str
    source_name: str
    brand: str
    gender: str  # "mens" or "womens"
    product_name: str
    colour: str
    size: str
    url: str
    price: float
    compare_at_price: float
    discount_pct: float
    min_discount_pct: float
    stock_status: str = "InStock"
    image_url: str = ""

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "source_name": self.source_name,
            "brand": self.brand,
            "gender": self.gender,
            "product_name": self.product_name,
            "colour": self.colour,
            "size": self.size,
            "url": self.url,
            "price": self.price,
            "compare_at_price": self.compare_at_price,
            "discount_pct": self.discount_pct,
            "stock_status": self.stock_status,
            "image_url": self.image_url,
        }


# ---------------------------------------------------------------------------
# Brand, gender, size, and jacket/fleece filtering
# ---------------------------------------------------------------------------


def normalize_brand(vendor: str) -> str:
    cleaned = re.sub(r"[®™]", "", vendor or "").strip().lower()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def resolve_brand_threshold(source: JacketSource, vendor: str) -> tuple[str, float | None]:
    """Return (display_brand, min_discount_pct or None if brand is not tracked)."""
    if source.fixed_brand:
        key = normalize_brand(source.fixed_brand)
        return source.fixed_brand, BRAND_MIN_DISCOUNT.get(key)

    key = normalize_brand(vendor)
    if key in BRAND_MIN_DISCOUNT:
        display = re.sub(r"[®™]", "", vendor or "").strip()
        return display, BRAND_MIN_DISCOUNT[key]
    return vendor, None


def resolve_genders(
    col: CollectionSpec,
    title: str,
    tags: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Determine which target gender(s) ('mens' and/or 'womens') a product applies to."""
    has_w = bool(WOMENS_RE.search(title) or W_PREFIX_RE.search(title))
    has_m = bool(MENS_RE.search(title) or M_PREFIX_RE.search(title))

    if not has_w and not has_m and tags:
        tags_lower = {str(t).strip().lower() for t in tags if t is not None}
        if tags_lower & {"women's", "womens", "women"}:
            has_w = True
        if tags_lower & {"men's", "mens", "men"}:
            has_m = True

    if col.gender == "mens":
        if has_w and not has_m:
            return []
        return ["mens"]

    if col.gender == "womens":
        if has_m and not has_w:
            return []
        return ["womens"]

    # col.gender == "auto"
    if has_w and not has_m:
        return ["womens"]
    if has_m and not has_w:
        return ["mens"]
    if "unisex" in title.lower():
        return ["mens", "womens"]
    if col.default_gender:
        return [col.default_gender]
    return []


def is_fleece_title(title_lower: str) -> bool:
    """Return True if title matches a known fleece / technical midlayer keyword."""
    cleaned = re.sub(r"[®™]", "", title_lower)
    return any(re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", cleaned) for kw in FLEECE_KEYWORDS)


def is_eligible_jacket(
    source: JacketSource,
    title: str,
    tags: list[str] | tuple[str, ...] = (),
    col: CollectionSpec | None = None,
) -> tuple[bool, str]:
    title_lower = title.strip().lower()
    if not title_lower:
        return False, "empty title"

    for tag in tags:
        tag_str = str(tag or "").strip()
        if tag_str and EXCLUDED_TAG_RE.search(tag_str):
            return False, f"excluded by tag '{tag_str}'"

    fleece_match = is_fleece_title(title_lower)

    # Reject standalone shirts (while keeping "overshirt" / "shirt jacket" / "jac-shirt" / "fleece shirt")
    if (
        re.search(r"\bshirt\b", title_lower)
        and "shirt jacket" not in title_lower
        and "overshirt" not in title_lower
        and "jac-shirt" not in title_lower
        and "fleece shirt" not in title_lower
    ):
        return False, "excluded shirt"

    if not fleece_match:
        for kw in NON_FLEECE_EXCLUDE_KEYWORDS:
            if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", title_lower):
                return False, f"excluded by non-fleece keyword '{kw}'"

    for kw in EXCLUDE_KEYWORDS:
        if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", title_lower):
            return False, f"excluded by keyword '{kw}'"

    req_kw = (col.require_keyword if col is not None else "") or (
        "jacket" if source.require_jacket_keyword else ""
    )
    if req_kw == "fleece" and not fleece_match:
        return False, "missing fleece keyword"
    if req_kw == "jacket" and not (fleece_match or any(kw in title_lower for kw in JACKET_KEYWORDS)):
        return False, "missing jacket/fleece keyword"

    return True, ""


def size_matches_gender(size_str: str, gender: str) -> bool:
    norm = re.sub(r"\s+", " ", (size_str or "").strip().upper())
    return norm in TARGET_SIZES.get(gender, set())


def _extract_shopify_colour_size(prod: dict[str, Any], var: dict[str, Any]) -> tuple[str, str]:
    """Extract (colour, size) cleanly from Shopify options + variant fields."""
    size_pos: int | None = None
    colour_pos: int | None = None

    for opt in prod.get("options") or []:
        if not isinstance(opt, dict):
            continue
        name = str(opt.get("name") or "").strip().lower()
        pos = opt.get("position")
        if pos not in (1, 2, 3):
            continue
        if "size" in name:
            size_pos = pos
        elif "color" in name or "colour" in name:
            colour_pos = pos

    size_val = str(var.get(f"option{size_pos}") or "").strip() if size_pos else ""
    colour_val = str(var.get(f"option{colour_pos}") or "").strip() if colour_pos else ""

    if not size_val:
        # Fallback: inspect tokens split by "/" in variant title
        tokens = [t.strip() for t in str(var.get("title") or "").split("/") if t.strip()]
        for tok in reversed(tokens):
            if size_matches_gender(tok, "mens") or size_matches_gender(tok, "womens"):
                size_val = tok
                break
        if not colour_val and tokens:
            other = [t for t in tokens if t != size_val]
            colour_val = " / ".join(other)

    return colour_val or "Standard", size_val


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def fetch_text(url: str) -> str:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Cache-Control": "no-cache",
    }

    last_err: Exception | None = None
    for attempt in range(1, HTTP_MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                raw = resp.read()
                encoding = (resp.headers.get("Content-Encoding") or "").lower().strip()
                if encoding == "gzip":
                    raw = gzip.decompress(raw)
                elif encoding == "deflate":
                    try:
                        raw = zlib.decompress(raw)
                    except zlib.error:
                        raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code < 500 and exc.code != 429:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc

        if attempt < HTTP_MAX_RETRIES:
            backoff = attempt * 1.5
            print(
                f"  [WARN] Fetch attempt {attempt}/{HTTP_MAX_RETRIES} failed for {url}: {last_err}; retrying in {backoff:.1f}s",
                file=sys.stderr,
            )
            time.sleep(backoff)

    raise RuntimeError(f"Failed to fetch {url} after {HTTP_MAX_RETRIES} attempts: {last_err}") from last_err


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Store scrapers
# ---------------------------------------------------------------------------


def _fetch_shopify_paginated(base_endpoint: str) -> list[dict[str, Any]]:
    products: list[dict[str, Any]] = []
    for page in range(1, SHOPIFY_MAX_PAGES + 1):
        sep = "&" if "?" in base_endpoint else "?"
        url = f"{base_endpoint}{sep}limit={SHOPIFY_PAGE_LIMIT}&page={page}"
        raw = fetch_text(url)
        data = json.loads(raw)
        batch = data.get("products") if isinstance(data, dict) else None
        if not isinstance(batch, list):
            raise RuntimeError(f"Unexpected Shopify JSON schema at {url}")
        if not batch:
            break
        products.extend(p for p in batch if isinstance(p, dict))
        if len(batch) < SHOPIFY_PAGE_LIMIT:
            break
        time.sleep(0.12)
    return products


def _scan_shopify_source(source: JacketSource) -> tuple[dict[str, JacketDeal], int, int]:
    matches: dict[str, JacketDeal] = {}
    seen_prod_gender: set[tuple[Any, str]] = set()
    eligible_products = 0
    checked_variants = 0

    for col in source.collections:
        endpoint = f"{source.base_url.rstrip('/')}/collections/{col.handle}/products.json"
        try:
            products = _fetch_shopify_paginated(endpoint)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            raise

        for prod in products:
            title = str(prod.get("title") or "").strip()
            handle = str(prod.get("handle") or "").strip().lstrip("/")
            if not title or not handle:
                continue

            brand, min_disc = resolve_brand_threshold(source, str(prod.get("vendor") or ""))
            if min_disc is None:
                continue

            tags = prod.get("tags") or ()
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split(",") if t.strip()]

            ok, _ = is_eligible_jacket(source, title, tags=tags, col=col)
            if not ok:
                continue

            genders = resolve_genders(col, title, tags=tags)
            if not genders:
                continue

            default_img = ""
            images = prod.get("images") or []
            if isinstance(images, list) and images and isinstance(images[0], dict):
                default_img = str(images[0].get("src") or "").strip()

            pid = prod.get("id") or handle
            for gender in genders:
                if (pid, gender) in seen_prod_gender:
                    continue
                seen_prod_gender.add((pid, gender))
                eligible_products += 1

                for var in prod.get("variants") or []:
                    if not isinstance(var, dict):
                        continue
                    colour, size = _extract_shopify_colour_size(prod, var)
                    if not size_matches_gender(size, gender):
                        continue

                    checked_variants += 1
                    if not var.get("available"):
                        continue

                    var_id = str(var.get("id") or "").strip()
                    price = _to_float(var.get("price"))
                    compare_at = _to_float(var.get("compare_at_price"))
                    if not var_id or price is None or compare_at is None or price <= 0 or compare_at <= price:
                        continue

                    raw_discount = (compare_at - price) / compare_at * 100.0
                    if round(raw_discount, 2) < min_disc:
                        continue

                    state_key = f"{source.source_id}:{gender}:{var_id}"
                    if state_key in matches:
                        continue

                    var_img = default_img
                    feat_img = var.get("featured_image")
                    if isinstance(feat_img, dict) and feat_img.get("src"):
                        var_img = str(feat_img["src"]).strip()

                    matches[state_key] = JacketDeal(
                        state_key=state_key,
                        source_id=source.source_id,
                        source_name=source.display_name,
                        brand=brand,
                        gender=gender,
                        product_name=title,
                        colour=colour,
                        size=size,
                        url=f"{source.base_url.rstrip('/')}/products/{handle}?variant={var_id}",
                        price=price,
                        compare_at_price=compare_at,
                        discount_pct=round(raw_discount, 1),
                        min_discount_pct=min_disc,
                        stock_status="InStock",
                        image_url=var_img,
                    )

    return matches, eligible_products, checked_variants


def _scan_arcteryx_outlet(source: JacketSource) -> tuple[dict[str, JacketDeal], int, int]:
    matches: dict[str, JacketDeal] = {}
    eligible_products = 0
    checked_variants = 0
    seen_slug_gender: set[tuple[str, str]] = set()
    product_cache: dict[str, tuple[dict[str, Any], str]] = {}

    brand, min_disc = resolve_brand_threshold(source, source.fixed_brand)
    if min_disc is None:
        return matches, 0, 0

    for col in source.collections:
        cat_url = f"{source.base_url.rstrip('/')}/{col.handle.lstrip('/')}"
        page_html = fetch_text(cat_url)
        m = NEXT_DATA_RE.search(page_html)
        if not m:
            raise RuntimeError(f"Could not find __NEXT_DATA__ on {cat_url}")
        data = json.loads(m.group(1))
        items = data.get("props", {}).get("pageProps", {}).get("initialProductList") or []
        if isinstance(items, str):
            items = json.loads(items)

        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            slug = str(item.get("slug") or "").strip().lstrip("/")
            if not name or not slug:
                continue

            ok, _ = is_eligible_jacket(source, name, col=col)
            if not ok:
                continue

            genders = resolve_genders(col, name)
            if not genders:
                continue

            needed_genders = [g for g in genders if (slug, g) not in seen_slug_gender]
            if not needed_genders:
                continue

            if slug in product_cache:
                prod, prod_url = product_cache[slug]
            else:
                prod_url = f"{source.base_url.rstrip('/')}/us/en/shop/{slug}"
                time.sleep(0.15)
                try:
                    prod_html = fetch_text(prod_url)
                except Exception as exc:  # noqa: BLE001
                    print(f"  [WARN] Failed to fetch {prod_url}: {exc}", file=sys.stderr)
                    continue
                pm = NEXT_DATA_RE.search(prod_html)
                if not pm:
                    continue
                pdata = json.loads(pm.group(1))
                prod = pdata.get("props", {}).get("pageProps", {}).get("product")
                if isinstance(prod, str):
                    prod = json.loads(prod)
                if not isinstance(prod, dict):
                    continue
                product_cache[slug] = (prod, prod_url)

            colour_labels: dict[str, str] = {}
            colour_images: dict[str, str] = {}
            for c in prod.get("colourOptions") or []:
                if not isinstance(c, dict) or "id" not in c:
                    continue
                cid = str(c["id"])
                if c.get("label"):
                    colour_labels[cid] = str(c["label"])
                img = c.get("image")
                if isinstance(img, dict) and img.get("url"):
                    colour_images[cid] = str(img["url"])
                elif isinstance(c.get("heroImage"), dict):
                    himg = c["heroImage"].get("image")
                    if isinstance(himg, dict) and himg.get("url"):
                        colour_images[cid] = str(himg["url"])

            size_labels = {
                str(s["value"]): str(s.get("label") or "")
                for s in ((prod.get("sizeOptions") or {}).get("options") or [])
                if isinstance(s, dict) and "value" in s
            }
            prod_price = _to_float(prod.get("price"))
            prod_disc = _to_float(prod.get("discountPrice"))
            prod_name = str(prod.get("name") or name).strip()

            for gender in needed_genders:
                seen_slug_gender.add((slug, gender))
                eligible_products += 1

                for v in prod.get("variants") or []:
                    if not isinstance(v, dict):
                        continue
                    size_str = size_labels.get(str(v.get("sizeId") or ""), "")
                    if not size_matches_gender(size_str, gender):
                        continue

                    checked_variants += 1
                    stock_status = str(v.get("stockStatus") or "")
                    if stock_status not in {"InStock", "LowStock"}:
                        continue

                    vid = str(v.get("id") or "").strip()
                    price = _to_float(v.get("discountPrice"))
                    if price is None:
                        price = prod_disc
                    compare_at = _to_float(v.get("price"))
                    if compare_at is None:
                        compare_at = prod_price
                    if not vid or price is None or compare_at is None or price <= 0 or compare_at <= price:
                        continue

                    raw_discount = (compare_at - price) / compare_at * 100.0
                    if round(raw_discount, 2) < min_disc:
                        continue

                    cid = str(v.get("colourId") or "")
                    colour = colour_labels.get(cid) or cid or "Unknown"
                    state_key = f"{source.source_id}:{gender}:{vid}"
                    matches[state_key] = JacketDeal(
                        state_key=state_key,
                        source_id=source.source_id,
                        source_name=source.display_name,
                        brand=brand,
                        gender=gender,
                        product_name=prod_name,
                        colour=colour,
                        size=size_str,
                        url=prod_url,
                        price=price,
                        compare_at_price=compare_at,
                        discount_pct=round(raw_discount, 1),
                        min_discount_pct=min_disc,
                        stock_status=stock_status,
                        image_url=colour_images.get(cid, ""),
                    )

    return matches, eligible_products, checked_variants


def scan_source(source: JacketSource) -> tuple[dict[str, JacketDeal], int, int]:
    if source.kind == "shopify_collections":
        return _scan_shopify_source(source)
    if source.kind == "arcteryx_outlet":
        return _scan_arcteryx_outlet(source)
    raise ValueError(f"Unsupported source kind: {source.kind}")


# ---------------------------------------------------------------------------
# State management (jackets_state.json)
# ---------------------------------------------------------------------------


def load_state(state_path: Path) -> tuple[set[str], dict[str, dict[str, Any]]]:
    if not state_path.exists():
        return set(), {}

    with state_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    if isinstance(data, list):
        return {str(v) for v in data}, {}
    if not isinstance(data, dict):
        return set(), {}

    ids = {str(v) for v in (data.get("in_stock_variant_ids") or [])}
    variants = data.get("variants") if isinstance(data.get("variants"), dict) else {}
    return ids, variants


def save_state(state_path: Path, variants_by_key: dict[str, dict[str, Any]]) -> None:
    sorted_keys = sorted(variants_by_key.keys())
    payload = {
        "in_stock_variant_ids": sorted_keys,
        "variants": {k: variants_by_key[k] for k in sorted_keys},
    }
    state_path.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Email notifications (Gmail SMTP SSL)
# ---------------------------------------------------------------------------


def _get_smtp_config() -> tuple[str, str, list[str]]:
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    notify_to_raw = os.environ.get("NOTIFY_TO", "").strip()

    if not smtp_user:
        raise RuntimeError("Missing required environment variable: SMTP_USER")
    if not smtp_pass:
        raise RuntimeError("Missing required environment variable: SMTP_PASS")

    if notify_to_raw:
        recipients = [addr.strip() for addr in notify_to_raw.split(",") if addr.strip()]
    else:
        recipients = [smtp_user]

    if not recipients:
        raise RuntimeError("No email recipients configured (NOTIFY_TO and SMTP_USER are empty)")

    return smtp_user, smtp_pass, recipients


def _send_email(subject: str, plain_body: str, html_body: str) -> None:
    smtp_user, smtp_pass, recipients = _get_smtp_config()

    msg = EmailMessage()
    msg["From"] = f"Jacket & Fleece Deals Monitor <{smtp_user}>"
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30, context=context) as server:
        server.login(smtp_user, smtp_pass)
        server.send_message(msg, from_addr=smtp_user, to_addrs=recipients)

    print(f"Sent email to {', '.join(recipients)} | Subject: {subject}")


def _format_price(amount: float) -> str:
    return f"${amount:,.2f}"


def send_jacket_alerts(new_deals: list[JacketDeal]) -> None:
    """Send a grouped plain-text + HTML alert email separated into Men's M and Women's S."""
    sorted_deals = sorted(
        new_deals,
        key=lambda d: (d.gender, -d.discount_pct, d.brand.lower(), d.product_name.lower()),
    )

    mens_deals = [d for d in sorted_deals if d.gender == "mens"]
    womens_deals = [d for d in sorted_deals if d.gender == "womens"]

    if len(sorted_deals) == 1:
        item = sorted_deals[0]
        glabel = GENDER_LABELS.get(item.gender, item.gender)
        subject = (
            f"[Jacket/Fleece Deal — {glabel}] {item.brand} {item.product_name} — "
            f"{_format_price(item.price)} ({item.discount_pct:.0f}% off)!"
        )
    else:
        parts = []
        if mens_deals:
            parts.append(f"Men's M: {len(mens_deals)}")
        if womens_deals:
            parts.append(f"Women's S: {len(womens_deals)}")
        subject = f"[Jacket & Fleece Deals] {len(sorted_deals)} New Deals ({', '.join(parts)})!"

    checked_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    plain_lines = [
        f"High-End Jacket & Fleece Deals Alert ({len(sorted_deals)} new deal(s))",
        f"Checked at: {checked_at}",
        "",
    ]
    for gender_key, section_deals in (("mens", mens_deals), ("womens", womens_deals)):
        if not section_deals:
            continue
        plain_lines.append(f"=== {GENDER_LABELS[gender_key]} ({len(section_deals)}) ===")
        for item in section_deals:
            plain_lines.extend(
                [
                    f"- [{item.brand}] {item.product_name} ({item.colour} / {item.size})",
                    f"  Price: {_format_price(item.price)} (was {_format_price(item.compare_at_price)} — {item.discount_pct:.1f}% off, cutoff >={item.min_discount_pct:g}%)",
                    f"  Store: {item.source_name} | Status: {item.stock_status}",
                    f"  Link: {item.url}",
                ]
            )
        plain_lines.append("")
    plain_body = "\n".join(plain_lines)

    html_sections: list[str] = []
    for gender_key, section_deals in (("mens", mens_deals), ("womens", womens_deals)):
        if not section_deals:
            continue
        badge_bg = "#dbeafe" if gender_key == "mens" else "#fce7f3"
        badge_fg = "#1e40af" if gender_key == "mens" else "#9d174d"
        cards: list[str] = []
        for item in section_deals:
            img_html = ""
            if item.image_url:
                img_html = (
                    f'<td style="width:90px;vertical-align:top;padding-right:12px;">'
                    f'<a href="{html.escape(item.url)}">'
                    f'<img src="{html.escape(item.image_url)}" alt="{html.escape(item.product_name)}" '
                    f'width="82" style="border-radius:6px;display:block;border:1px solid #e5e7eb;" />'
                    f"</a></td>"
                )
            cards.append(
                '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
                'style="border:1px solid #e5e7eb;border-radius:8px;padding:12px;margin-bottom:10px;">'
                "<tr>"
                f"{img_html}"
                '<td style="vertical-align:top;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;">'
                f'<div style="font-size:15px;font-weight:700;margin-bottom:4px;">'
                f'<a href="{html.escape(item.url)}" style="color:#111827;text-decoration:none;">'
                f"{html.escape(item.product_name)}</a></div>"
                f'<div style="font-size:13px;color:#4b5563;margin-bottom:6px;">'
                f'<span style="background:{badge_bg};color:{badge_fg};padding:2px 7px;border-radius:999px;font-size:11px;font-weight:600;">'
                f"{html.escape(GENDER_LABELS[gender_key])}</span> &nbsp;"
                f"<strong>{html.escape(item.brand)}</strong> &middot; {html.escape(item.colour)} &middot; "
                f"via {html.escape(item.source_name)}</div>"
                f'<div style="font-size:14px;margin-bottom:8px;">'
                f'<strong style="color:#b91c1c;">{_format_price(item.price)}</strong> '
                f'<span style="color:#6b7280;text-decoration:line-through;">{_format_price(item.compare_at_price)}</span> '
                f'<span style="background:#dcfce7;color:#166534;padding:2px 7px;border-radius:999px;font-size:12px;font-weight:600;">'
                f"{item.discount_pct:.1f}% off</span></div>"
                f'<a href="{html.escape(item.url)}" '
                'style="display:inline-block;background:#111827;color:#ffffff;text-decoration:none;'
                'padding:6px 12px;border-radius:6px;font-size:12px;font-weight:600;">View Deal</a>'
                "</td></tr></table>"
            )
        html_sections.append(
            f'<h3 style="margin:18px 0 8px 0;font-size:15px;border-bottom:1px solid #e5e7eb;padding-bottom:4px;">'
            f"{html.escape(GENDER_LABELS[gender_key])} ({len(section_deals)})</h3>"
            f"{''.join(cards)}"
        )

    html_body = (
        '<html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;'
        'color:#111827;max-width:660px;margin:0 auto;padding:16px;">'
        f'<h2 style="margin:0 0 6px 0;">High-End Jacket &amp; Fleece Deals Alert ({len(sorted_deals)} new)</h2>'
        f'<p style="margin:0 0 12px 0;color:#4b5563;font-size:13px;">Checked {html.escape(checked_at)}</p>'
        f"{''.join(html_sections)}"
        "</body></html>"
    )

    _send_email(subject, plain_body, html_body)


def send_test_email(
    source_stats: list[tuple[JacketSource, int, int, int, str]],
    current_deals: list[JacketDeal],
) -> None:
    checked_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    subject = "[Jacket & Fleece Deals] Test Email — Men's M & Women's S Monitor is Active"

    stats_plain = "\n".join(
        f"  - {src.display_name}: "
        + (f"ERROR: {err}" if err else f"{el_p} jackets/fleeces checked ({cv} M/S variants), {mc} deal(s)")
        for src, el_p, cv, mc, err in source_stats
    )
    deals_plain = (
        "\n".join(
            f"  - [{GENDER_LABELS[d.gender]}] {d.brand} {d.product_name} ({d.colour}): "
            f"{_format_price(d.price)} / {_format_price(d.compare_at_price)} ({d.discount_pct:.1f}% off) via {d.source_name} — {d.url}"
            for d in sorted(current_deals, key=lambda x: (-x.discount_pct, x.product_name.lower()))[:30]
        )
        if current_deals
        else "  (none currently matching strict thresholds)"
    )

    plain_body = (
        "Your High-End Jacket & Fleece Deals Monitor (Men's M & Women's S) is up and running!\n\n"
        f"Checked at: {checked_at}\n\n"
        f"Monitored stores ({len(source_stats)}):\n{stats_plain}\n\n"
        f"Currently matching in-stock deals ({len(current_deals)} total):\n{deals_plain}\n"
    )

    stats_html = "".join(
        f"<li><strong>{html.escape(src.display_name)}</strong>: "
        + (
            f'<span style="color:#b91c1c;">ERROR: {html.escape(err)}</span>'
            if err
            else f"{el_p} jackets checked ({cv} M/S variants), <strong>{mc}</strong> matching deal(s)"
        )
        + "</li>"
        for src, el_p, cv, mc, err in source_stats
    )
    deals_html = (
        "".join(
            f'<li>[{html.escape(GENDER_LABELS[d.gender])}] <strong>{html.escape(d.brand)}</strong> '
            f'<a href="{html.escape(d.url)}">{html.escape(d.product_name)}</a> ({html.escape(d.colour)}) — '
            f"<strong>{_format_price(d.price)}</strong> ({d.discount_pct:.1f}% off, via {html.escape(d.source_name)})</li>"
            for d in sorted(current_deals, key=lambda x: (-x.discount_pct, x.product_name.lower()))[:30]
        )
        if current_deals
        else "<li><em>None currently matching strict thresholds</em></li>"
    )

    html_body = (
        '<html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;'
        'color:#111827;max-width:660px;margin:0 auto;padding:16px;">'
        '<h2 style="margin:0 0 8px 0;">High-End Jacket Monitor — Test Email</h2>'
        f'<p style="color:#4b5563;font-size:13px;">Tracking Men\'s M &amp; Women\'s S &middot; Checked {html.escape(checked_at)}</p>'
        f"<h3>Monitored Stores ({len(source_stats)})</h3><ul>{stats_html}</ul>"
        f"<h3>Currently Matching In-Stock Deals ({len(current_deals)})</h3><ul>{deals_html}</ul>"
        "</body></html>"
    )

    _send_email(subject, plain_body, html_body)


# ---------------------------------------------------------------------------
# Main workflow
# ---------------------------------------------------------------------------


def _scan_one(source: JacketSource) -> tuple[JacketSource, dict[str, JacketDeal], int, int, str]:
    try:
        matches, eligible_products, checked_variants = scan_source(source)
        return source, matches, eligible_products, checked_variants, ""
    except Exception as exc:  # noqa: BLE001
        return source, {}, 0, 0, str(exc)


def run_monitor(
    *,
    state_path: Path = DEFAULT_STATE_FILE,
    dry_run: bool = False,
    test_email: bool = False,
    sources: tuple[JacketSource, ...] = SOURCES,
) -> int:
    current_matches: dict[str, JacketDeal] = {}
    failed_sources: set[str] = set()
    source_stats: list[tuple[JacketSource, int, int, int, str]] = []

    workers = max(1, min(MAX_CONCURRENT_SOURCES, len(sources)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_scan_one, sources))

    for source, matches, eligible_products, checked_variants, err in results:
        print(f"Checking {source.display_name}...")
        if err:
            print(f"  [ERROR] {source.display_name} failed: {err}", file=sys.stderr)
            failed_sources.add(source.source_id)
            source_stats.append((source, 0, 0, 0, err))
            continue

        source_stats.append((source, eligible_products, checked_variants, len(matches), ""))
        print(
            f"  Scanned {eligible_products} jacket listing(s) ({checked_variants} M/S variant(s)) "
            f"-> {len(matches)} qualifying in-stock deal(s)"
        )
        for deal in sorted(matches.values(), key=lambda d: (d.gender, -d.discount_pct, d.product_name.lower())):
            print(
                f"    [MATCH] [{GENDER_LABELS[deal.gender]}] {deal.brand} | {deal.product_name} ({deal.colour} / {deal.size}) | "
                f"{_format_price(deal.price)} (was {_format_price(deal.compare_at_price)}, "
                f"{deal.discount_pct:.1f}% off, cutoff >={deal.min_discount_pct:g}%) | {deal.url}"
            )
            current_matches[deal.state_key] = deal

    if sources and len(failed_sources) == len(sources):
        raise RuntimeError("All jacket sources failed to fetch; aborting without modifying state.")

    if test_email:
        if dry_run:
            print("[DRY-RUN] Would send test email via Gmail SMTP SSL (not sending in --dry-run mode).")
            return 0
        send_test_email(source_stats, list(current_matches.values()))
        return 0

    prev_keys, prev_variants = load_state(state_path)

    effective_variants: dict[str, dict[str, Any]] = {
        key: deal.to_state_dict() for key, deal in current_matches.items()
    }
    for key in prev_keys:
        if key not in effective_variants:
            prev_meta = prev_variants.get(key) or {}
            src_id = prev_meta.get("source_id") or (key.split(":", 1)[0] if ":" in key else "")
            if src_id in failed_sources:
                effective_variants[key] = prev_meta

    effective_keys = set(effective_variants.keys())
    new_keys = effective_keys - prev_keys
    removed_keys = prev_keys - effective_keys

    print(
        f"Summary: {len(current_matches)} qualifying in-stock deal(s) | "
        f"{len(new_keys)} new | {len(removed_keys)} no longer matching."
    )

    if new_keys:
        new_deals = [current_matches[k] for k in sorted(new_keys) if k in current_matches]
        if dry_run:
            print(f"[DRY-RUN] Would send 1 grouped alert email for {len(new_deals)} new jacket deal(s).")
        else:
            send_jacket_alerts(new_deals)

    if effective_keys != prev_keys:
        if dry_run:
            print(
                f"[DRY-RUN] In-stock jacket deal IDs changed ({len(prev_keys)} -> {len(effective_keys)}); "
                f"skipping write to {state_path}."
            )
        else:
            save_state(state_path, effective_variants)
            print(f"Updated {state_path} with {len(effective_keys)} in-stock deal ID(s).")
    else:
        print("In-stock jacket deal IDs unchanged; jackets_state.json not modified.")

    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor high-end jacket deals for Men's M and Women's S."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run a live check without sending emails or modifying jackets_state.json.",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Run a live check and send a Gmail SMTP test email without modifying jackets_state.json.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help=f"Path to jackets_state.json (default: {DEFAULT_STATE_FILE}).",
    )
    parser.add_argument(
        "--source",
        action="append",
        help="Optional source_id filter (repeatable, e.g. --source arcteryx_outlet --source evo).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    selected_sources = SOURCES
    if args.source:
        wanted = {s.strip().lower() for s in args.source}
        selected_sources = tuple(s for s in SOURCES if s.source_id in wanted)
        if not selected_sources:
            valid = ", ".join(s.source_id for s in SOURCES)
            print(f"ERROR: No matching --source found. Valid IDs: {valid}", file=sys.stderr)
            return 2

    try:
        return run_monitor(
            state_path=args.state_file,
            dry_run=args.dry_run,
            test_email=args.test_email,
            sources=selected_sources,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
