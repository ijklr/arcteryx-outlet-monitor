#!/usr/bin/env python3
"""Multi-brand backpack deals monitor (pure Python 3 standard library).

Monitors:
  - Patagonia & The North Face via Evo and Sports Basement (>= 60% off)
  - Evergoods (>= 40% off)
  - Aer (>= 30% off)
  - Able Carry (>= 30% off)
  - Peak Design (>= 40% off)
  - Black Ember (>= 50% off)

Deduplicates alerts via brands_state.json and sends grouped plain-text + HTML
alerts over Gmail SMTP SSL (smtp.gmail.com:465).
"""

from __future__ import annotations

import argparse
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
# Configuration (edit thresholds, stores, or exclusions here)
# ---------------------------------------------------------------------------

DEFAULT_STATE_FILE = Path(__file__).resolve().parent / "brands_state.json"

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

HTTP_TIMEOUT_SECONDS = 20
HTTP_MAX_RETRIES = 3
SHOPIFY_PAGE_LIMIT = 250
SHOPIFY_MAX_PAGES = 8

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclasses.dataclass(frozen=True)
class SourceConfig:
    source_id: str
    display_name: str
    kind: str  # "shopify_all", "shopify_collections", or "peakdesign_remix"
    base_url: str
    min_discount_pct: float  # Inclusive threshold (>= min_discount_pct)
    collections: tuple[str, ...] = ()
    allowed_vendors: tuple[str, ...] = ()  # Empty = accept all vendors from store
    allowed_product_types: tuple[str, ...] = ()  # Empty = use title/tag/exclusion rules
    required_tags: tuple[str, ...] = ()  # If non-empty, product tags must contain at least one
    allow_empty_product_type_with_pack: bool = False
    require_backpack_word: bool = False


# Easy-to-edit per-source thresholds & endpoints
SOURCES: tuple[SourceConfig, ...] = (
    SourceConfig(
        source_id="evo",
        display_name="Evo (Patagonia & The North Face)",
        kind="shopify_collections",
        base_url="https://www.evo.com",
        min_discount_pct=60.0,
        collections=("backpacks", "daypacks", "travel-backpacks", "sale-backpacks"),
        allowed_vendors=("patagonia", "the north face"),
    ),
    SourceConfig(
        source_id="sportsbasement",
        display_name="Sports Basement (Patagonia & The North Face)",
        kind="shopify_collections",
        base_url="https://shop.sportsbasement.com",
        min_discount_pct=60.0,
        collections=("daypacks", "travel-backpacks", "backpacking-and-hiking-backpacks"),
        allowed_vendors=("patagonia", "the north face"),
    ),
    SourceConfig(
        source_id="evergoods",
        display_name="Evergoods",
        kind="shopify_all",
        base_url="https://evergoods.us",
        min_discount_pct=40.0,
        allowed_product_types=("backpack",),
    ),
    SourceConfig(
        source_id="aer",
        display_name="Aer",
        kind="shopify_all",
        base_url="https://aersf.com",
        min_discount_pct=30.0,
        allowed_product_types=("backpacks",),
        allow_empty_product_type_with_pack=True,
    ),
    SourceConfig(
        source_id="ablecarry",
        display_name="Able Carry",
        kind="shopify_all",
        base_url="https://ablecarry.com",
        min_discount_pct=30.0,
        allowed_product_types=("backpack",),
    ),
    SourceConfig(
        source_id="peakdesign",
        display_name="Peak Design",
        kind="peakdesign_remix",
        base_url="https://www.peakdesign.com",
        min_discount_pct=40.0,
        collections=("backpacks", "overstock"),
        require_backpack_word=True,
    ),
    SourceConfig(
        source_id="blackember",
        display_name="Black Ember",
        kind="shopify_all",
        base_url="https://blackember.com",
        min_discount_pct=50.0,
        required_tags=("backpack",),
    ),
)

# Easy-to-edit exclusion keywords matched case-insensitively at word start.
EXCLUDE_KEYWORDS: tuple[str, ...] = (
    # Non-backpack bag styles
    "crossbody",
    "cross-body",
    "cross body",
    "waist pack",
    "waistpack",
    "hip pack",
    "hippack",
    "fanny",
    "sling",
    "tote",
    "totepack",
    "shoulder bag",
    "bucket bag",
    "field bag",
    "mini bag",
    "briefcase",
    "suitcase",
    "roller",
    "wheeled",
    # Accessories, organizers, pouches, cubes, camera hardware
    "accessory",
    "accessories",
    "organizer",
    "organiser",
    "packing cube",
    "cube",
    "pouch",
    "dopp",
    "wallet",
    "clutch",
    "strap",
    "sticker",
    "patch",
    "gift card",
    "stuff sack",
    "dry sack",
    "chalk bag",
    "rain cover",
    "raincover",
    "hip belt",
    "bottle holder",
    # Vests & avalanche airbags
    "vest",
    "airbag",
    "litric",
    "avalanche",
    # Kids / youth / used / display items
    "kid's",
    "kids'",
    "kids",
    "youth",
    "little kids",
    "refugito",
    "used",
    "display model",
)

# Product types to always skip even inside multi-brand backpack collections
EXCLUDED_PRODUCT_TYPES = {"airbags", "accessories", "gift card", "gift-card", "slings", "duffels", "totes"}


@dataclasses.dataclass(frozen=True)
class DealMatch:
    state_key: str  # Stable deduplication key: "<source_id>:<variant_id>"
    source_id: str
    source_name: str
    brand: str
    product_name: str
    variant_label: str
    url: str
    price: float
    compare_at_price: float
    discount_pct: float
    min_discount_pct: float
    image_url: str = ""

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "source_name": self.source_name,
            "brand": self.brand,
            "product_name": self.product_name,
            "variant_label": self.variant_label,
            "url": self.url,
            "price": self.price,
            "compare_at_price": self.compare_at_price,
            "discount_pct": self.discount_pct,
            "image_url": self.image_url,
        }


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------


def _matches_exclude_keyword(title_lower: str) -> str | None:
    # Exclude standalone duffels, while allowing true gym/travel backpacks like
    # Aer "Duffel Pack 3" and TNF "Refractor Duffel Pack".
    if re.search(r"\bduff(?:el|le)\b", title_lower) and "duffel pack" not in title_lower and "duffle pack" not in title_lower:
        return "duffel"

    for kw in EXCLUDE_KEYWORDS:
        if re.search(rf"\b{re.escape(kw)}", title_lower):
            return kw
    return None


def check_product_eligible(
    source: SourceConfig,
    title: str,
    product_type: str = "",
    vendor: str = "",
    tags: list[str] | tuple[str, ...] = (),
) -> tuple[bool, str]:
    """Return (is_eligible, skip_reason) for a product under a given source."""
    title_clean = title.strip()
    title_lower = title_clean.lower()
    ptype_lower = product_type.strip().lower()
    vendor_lower = vendor.strip().lower()
    tags_lower = {str(t).strip().lower() for t in tags if t is not None}

    if not title_lower:
        return False, "empty title"

    if source.allowed_vendors and vendor_lower not in source.allowed_vendors:
        return False, f"vendor '{vendor}' not in allowed list"

    if ptype_lower in EXCLUDED_PRODUCT_TYPES:
        return False, f"excluded product_type '{product_type}'"

    if source.required_tags and not any(t.lower() in tags_lower for t in source.required_tags):
        return False, f"missing required tag from {source.required_tags}"

    if source.allowed_product_types:
        if ptype_lower in source.allowed_product_types:
            pass
        elif source.allow_empty_product_type_with_pack and not ptype_lower and "pack" in title_lower:
            pass
        else:
            return False, f"product_type '{product_type}' not in {source.allowed_product_types}"

    if source.require_backpack_word and "backpack" not in title_lower:
        return False, "missing 'backpack' in title"

    excluded_kw = _matches_exclude_keyword(title_lower)
    if excluded_kw:
        return False, f"excluded by keyword '{excluded_kw}'"

    return True, ""


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def fetch_text(url: str) -> str:
    """Fetch text/JSON from URL with retries and gzip/deflate decoding."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json,text/html,application/xhtml+xml,*/*;q=0.8",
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
        time.sleep(0.15)
    return products


def _extract_shopify_deals(
    source: SourceConfig,
    products: list[dict[str, Any]],
) -> tuple[dict[str, DealMatch], int, int]:
    """Return (matches_by_state_key, eligible_product_count, checked_variant_count)."""
    matches: dict[str, DealMatch] = {}
    eligible_products = 0
    checked_variants = 0

    # Deduplicate Shopify product objects by product id first
    unique_products: dict[Any, dict[str, Any]] = {}
    for prod in products:
        pid = prod.get("id") or prod.get("handle")
        if pid is not None and pid not in unique_products:
            unique_products[pid] = prod

    # Sort so non-"combined" individual listings win if Able Carry shares variant IDs
    ordered_products = sorted(
        unique_products.values(),
        key=lambda p: ("combined" in [str(t).lower() for t in (p.get("tags") or [])], str(p.get("handle") or "")),
    )

    for prod in ordered_products:
        title = str(prod.get("title") or "").strip()
        handle = str(prod.get("handle") or "").strip().lstrip("/")
        product_type = str(prod.get("product_type") or "").strip()
        vendor = str(prod.get("vendor") or source.display_name).strip()

        tags = prod.get("tags") or ()
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]

        ok, _ = check_product_eligible(
            source,
            title,
            product_type=product_type,
            vendor=vendor,
            tags=tags,
        )
        if not ok or not handle:
            continue

        eligible_products += 1
        default_img = ""
        images = prod.get("images") or []
        if isinstance(images, list) and images and isinstance(images[0], dict):
            default_img = str(images[0].get("src") or "").strip()

        for var in prod.get("variants") or []:
            if not isinstance(var, dict):
                continue
            checked_variants += 1

            if not var.get("available"):
                continue

            var_id = str(var.get("id") or "").strip()
            if not var_id:
                continue

            price = _to_float(var.get("price"))
            compare_at = _to_float(var.get("compare_at_price"))
            if price is None or compare_at is None or price <= 0 or compare_at <= price:
                continue

            raw_discount = (compare_at - price) / compare_at * 100.0
            if round(raw_discount, 2) < source.min_discount_pct:
                continue

            state_key = f"{source.source_id}:{var_id}"
            if state_key in matches:
                continue

            var_title = str(var.get("title") or "").strip()
            if var_title.lower() == "default title":
                var_title = "Standard"

            var_img = default_img
            feat_img = var.get("featured_image")
            if isinstance(feat_img, dict) and feat_img.get("src"):
                var_img = str(feat_img["src"]).strip()

            product_url = f"{source.base_url.rstrip('/')}/products/{handle}?variant={var_id}"
            matches[state_key] = DealMatch(
                state_key=state_key,
                source_id=source.source_id,
                source_name=source.display_name,
                brand=vendor,
                product_name=title,
                variant_label=var_title,
                url=product_url,
                price=price,
                compare_at_price=compare_at,
                discount_pct=round(raw_discount, 1),
                min_discount_pct=source.min_discount_pct,
                image_url=var_img,
            )

    return matches, eligible_products, checked_variants


def _extract_peakdesign_deals(source: SourceConfig) -> tuple[dict[str, DealMatch], int, int]:
    """Parse Peak Design's embedded window.__remixContext Storefront JSON."""
    matches: dict[str, DealMatch] = {}
    seen_handles: set[str] = set()
    eligible_products = 0
    checked_variants = 0

    decoder = json.JSONDecoder()

    def walk_products(obj: Any, acc: list[dict[str, Any]]) -> None:
        if isinstance(obj, dict):
            variants = obj.get("variants")
            if (
                isinstance(variants, dict)
                and isinstance(variants.get("nodes"), list)
                and "title" in obj
                and "handle" in obj
            ):
                acc.append(obj)
            for val in obj.values():
                walk_products(val, acc)
        elif isinstance(obj, list):
            for item in obj:
                walk_products(item, acc)

    for col in source.collections:
        col_url = f"{source.base_url.rstrip('/')}/collections/{col}"
        page_html = fetch_text(col_url)
        marker = "window.__remixContext = "
        idx = page_html.find(marker)
        if idx == -1:
            raise RuntimeError(f"Could not find window.__remixContext on {col_url}")
        data, _ = decoder.raw_decode(page_html, idx + len(marker))

        found_products: list[dict[str, Any]] = []
        walk_products(data, found_products)

        for prod in found_products:
            handle = str(prod.get("handle") or "").strip().lstrip("/")
            title = str(prod.get("title") or "").strip()
            if not handle or handle in seen_handles:
                continue
            seen_handles.add(handle)

            ok, _ = check_product_eligible(source, title, vendor="Peak Design")
            if not ok:
                continue

            eligible_products += 1
            for node in (prod.get("variants") or {}).get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                checked_variants += 1

                if not node.get("availableForSale"):
                    continue

                raw_id = str(node.get("id") or "").strip()
                var_id = raw_id.rsplit("/", 1)[-1] if "/" in raw_id else raw_id
                if not var_id:
                    continue

                price = _to_float((node.get("price") or {}).get("amount"))
                compare_at = _to_float((node.get("compareAtPrice") or {}).get("amount"))
                if price is None or compare_at is None or price <= 0 or compare_at <= price:
                    continue

                raw_discount = (compare_at - price) / compare_at * 100.0
                if round(raw_discount, 2) < source.min_discount_pct:
                    continue

                state_key = f"{source.source_id}:{var_id}"
                if state_key in matches:
                    continue

                var_title = str(node.get("title") or "").strip()
                if not var_title or var_title.lower() == "default title":
                    var_title = "Standard"

                img_url = ""
                img = node.get("image")
                if isinstance(img, dict) and img.get("url"):
                    img_url = str(img["url"]).strip()

                matches[state_key] = DealMatch(
                    state_key=state_key,
                    source_id=source.source_id,
                    source_name=source.display_name,
                    brand="Peak Design",
                    product_name=title,
                    variant_label=var_title,
                    url=f"{source.base_url.rstrip('/')}/products/{handle}",
                    price=price,
                    compare_at_price=compare_at,
                    discount_pct=round(raw_discount, 1),
                    min_discount_pct=source.min_discount_pct,
                    image_url=img_url,
                )

    return matches, eligible_products, checked_variants


def scan_source(source: SourceConfig) -> tuple[dict[str, DealMatch], int, int]:
    """Scan a single configured source and return (matches, eligible_products, checked_variants)."""
    if source.kind == "shopify_all":
        products = _fetch_shopify_paginated(f"{source.base_url.rstrip('/')}/products.json")
        return _extract_shopify_deals(source, products)

    if source.kind == "shopify_collections":
        all_products: list[dict[str, Any]] = []
        for col in source.collections:
            batch = _fetch_shopify_paginated(
                f"{source.base_url.rstrip('/')}/collections/{col}/products.json"
            )
            all_products.extend(batch)
        return _extract_shopify_deals(source, all_products)

    if source.kind == "peakdesign_remix":
        return _extract_peakdesign_deals(source)

    raise ValueError(f"Unsupported source kind: {source.kind}")


# ---------------------------------------------------------------------------
# State management (brands_state.json)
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
    msg["From"] = f"Backpack Deals Monitor <{smtp_user}>"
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


def send_deals_alert(new_deals: list[DealMatch]) -> None:
    """Send a grouped plain-text + HTML alert email for newly qualifying deals."""
    sorted_deals = sorted(
        new_deals,
        key=lambda d: (d.source_name.lower(), -d.discount_pct, d.product_name.lower(), d.variant_label.lower()),
    )

    if len(sorted_deals) == 1:
        item = sorted_deals[0]
        subject = (
            f"[Backpack Deal] {item.brand} {item.product_name} — "
            f"{_format_price(item.price)} ({item.discount_pct:.0f}% off)!"
        )
    else:
        brands = sorted({d.brand for d in sorted_deals})
        brand_summary = ", ".join(brands[:3]) + (f" +{len(brands) - 3} more" if len(brands) > 3 else "")
        subject = f"[Backpack Deals] {len(sorted_deals)} New Deals ({brand_summary})!"

    checked_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Group by source_name
    grouped: dict[str, list[DealMatch]] = {}
    for deal in sorted_deals:
        grouped.setdefault(deal.source_name, []).append(deal)

    plain_lines = [
        f"Multi-Brand Backpack Deals Alert ({len(sorted_deals)} new deal(s))",
        f"Checked at: {checked_at}",
        "",
    ]
    for source_name, items in grouped.items():
        thresh = items[0].min_discount_pct
        plain_lines.append(f"=== {source_name} (>={thresh:g}% off) ===")
        for item in items:
            plain_lines.extend(
                [
                    f"- {item.product_name} ({item.variant_label})",
                    f"  Brand: {item.brand} | Price: {_format_price(item.price)} (was {_format_price(item.compare_at_price)} — {item.discount_pct:.1f}% off)",
                    f"  Link: {item.url}",
                ]
            )
        plain_lines.append("")
    plain_body = "\n".join(plain_lines)

    html_sections: list[str] = []
    for source_name, items in grouped.items():
        thresh = items[0].min_discount_pct
        cards: list[str] = []
        for item in items:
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
                f'<div style="font-size:15px;font-weight:700;margin-bottom:3px;">'
                f'<a href="{html.escape(item.url)}" style="color:#111827;text-decoration:none;">'
                f"{html.escape(item.product_name)}</a></div>"
                f'<div style="font-size:13px;color:#4b5563;margin-bottom:5px;">'
                f"{html.escape(item.brand)} &middot; {html.escape(item.variant_label)}</div>"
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
            f"{html.escape(source_name)} <span style=\"color:#6b7280;font-weight:400;font-size:13px;\">(&ge;{thresh:g}% off)</span></h3>"
            f"{''.join(cards)}"
        )

    html_body = (
        '<html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;'
        'color:#111827;max-width:660px;margin:0 auto;padding:16px;">'
        f'<h2 style="margin:0 0 6px 0;">Backpack Deals Alert ({len(sorted_deals)} new)</h2>'
        f'<p style="margin:0 0 12px 0;color:#4b5563;font-size:13px;">Checked {html.escape(checked_at)}</p>'
        f"{''.join(html_sections)}"
        "</body></html>"
    )

    _send_email(subject, plain_body, html_body)


def send_test_email(
    source_stats: list[tuple[SourceConfig, int, int, int, str]],
    current_deals: list[DealMatch],
) -> None:
    """Send a diagnostic test email summarizing all monitored brands and live deals."""
    checked_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    subject = "[Backpack Deals] Test Email — Multi-Brand Monitor is Active"

    stats_plain = "\n".join(
        f"  - {src.display_name} (>={src.min_discount_pct:g}% off): "
        + (f"ERROR: {err}" if err else f"{el_p} backpacks checked, {match_cnt} matching deal(s)")
        for src, el_p, _, match_cnt, err in source_stats
    )
    deals_plain = (
        "\n".join(
            f"  - [{d.source_name}] {d.product_name} ({d.variant_label}): "
            f"{_format_price(d.price)} / {_format_price(d.compare_at_price)} ({d.discount_pct:.1f}% off) — {d.url}"
            for d in sorted(current_deals, key=lambda x: (-x.discount_pct, x.product_name.lower()))[:25]
        )
        if current_deals
        else "  (none currently matching thresholds)"
    )

    plain_body = (
        "Your Multi-Brand Backpack Deals Monitor is up and running!\n\n"
        f"Checked at: {checked_at}\n\n"
        f"Monitored sources:\n{stats_plain}\n\n"
        f"Currently matching in-stock deals ({len(current_deals)} total):\n{deals_plain}\n"
    )

    stats_html = "".join(
        f"<li><strong>{html.escape(src.display_name)}</strong> (&ge;{src.min_discount_pct:g}% off): "
        + (
            f'<span style="color:#b91c1c;">ERROR: {html.escape(err)}</span>'
            if err
            else f"{el_p} backpacks checked, <strong>{match_cnt}</strong> matching deal(s)"
        )
        + "</li>"
        for src, el_p, _, match_cnt, err in source_stats
    )
    deals_html = (
        "".join(
            f'<li>[{html.escape(d.source_name)}] <a href="{html.escape(d.url)}">{html.escape(d.product_name)}</a> '
            f"({html.escape(d.variant_label)}) — <strong>{_format_price(d.price)}</strong> "
            f"({d.discount_pct:.1f}% off)</li>"
            for d in sorted(current_deals, key=lambda x: (-x.discount_pct, x.product_name.lower()))[:25]
        )
        if current_deals
        else "<li><em>None currently matching thresholds</em></li>"
    )

    html_body = (
        '<html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;'
        'color:#111827;max-width:660px;margin:0 auto;padding:16px;">'
        '<h2 style="margin:0 0 8px 0;">Multi-Brand Backpack Monitor — Test Email</h2>'
        f'<p style="color:#4b5563;font-size:13px;">Checked {html.escape(checked_at)}</p>'
        f"<h3>Monitored Sources</h3><ul>{stats_html}</ul>"
        f"<h3>Currently Matching In-Stock Deals ({len(current_deals)})</h3><ul>{deals_html}</ul>"
        "</body></html>"
    )

    _send_email(subject, plain_body, html_body)


# ---------------------------------------------------------------------------
# Main workflow
# ---------------------------------------------------------------------------


def run_monitor(
    *,
    state_path: Path = DEFAULT_STATE_FILE,
    dry_run: bool = False,
    test_email: bool = False,
    sources: tuple[SourceConfig, ...] = SOURCES,
) -> int:
    current_matches: dict[str, DealMatch] = {}
    failed_sources: set[str] = set()
    source_stats: list[tuple[SourceConfig, int, int, int, str]] = []

    for source in sources:
        print(f"Checking {source.display_name} (>={source.min_discount_pct:g}% off)...")
        try:
            matches, eligible_products, checked_variants = scan_source(source)
        except Exception as exc:  # noqa: BLE001
            print(f"  [ERROR] {source.display_name} failed: {exc}", file=sys.stderr)
            failed_sources.add(source.source_id)
            source_stats.append((source, 0, 0, 0, str(exc)))
            continue

        source_stats.append((source, eligible_products, checked_variants, len(matches), ""))
        print(
            f"  Scanned {eligible_products} eligible backpack(s) ({checked_variants} variant(s)) "
            f"-> {len(matches)} qualifying in-stock deal(s)"
        )
        for deal in sorted(matches.values(), key=lambda d: (-d.discount_pct, d.product_name.lower())):
            print(
                f"    [MATCH] {deal.brand} | {deal.product_name} ({deal.variant_label}) | "
                f"{_format_price(deal.price)} (was {_format_price(deal.compare_at_price)}, "
                f"{deal.discount_pct:.1f}% off) | {deal.url}"
            )
            current_matches[deal.state_key] = deal

    if sources and len(failed_sources) == len(sources):
        raise RuntimeError("All sources failed to fetch; aborting without modifying state.")

    if test_email:
        if dry_run:
            print("[DRY-RUN] Would send test email via Gmail SMTP SSL (not sending in --dry-run mode).")
            return 0
        send_test_email(source_stats, list(current_matches.values()))
        return 0

    prev_keys, prev_variants = load_state(state_path)

    # Preserve previously known deals for any source that failed transiently
    # so temporary network issues don't cause duplicate alerts on the next run.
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
            print(f"[DRY-RUN] Would send 1 grouped alert email for {len(new_deals)} new deal(s).")
        else:
            send_deals_alert(new_deals)

    if effective_keys != prev_keys:
        if dry_run:
            print(
                f"[DRY-RUN] In-stock deal IDs changed ({len(prev_keys)} -> {len(effective_keys)}); "
                f"skipping write to {state_path}."
            )
        else:
            save_state(state_path, effective_variants)
            print(f"Updated {state_path} with {len(effective_keys)} in-stock deal ID(s).")
    else:
        print("In-stock deal IDs unchanged; brands_state.json not modified.")

    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor multi-brand backpack deals (Patagonia/TNF via Evo & Sports Basement, Evergoods, Aer, Able Carry, Peak Design, Black Ember)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run a live check without sending emails or modifying brands_state.json.",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Run a live check and send a Gmail SMTP test email without modifying brands_state.json.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help=f"Path to brands_state.json (default: {DEFAULT_STATE_FILE}).",
    )
    parser.add_argument(
        "--source",
        action="append",
        help="Optional source_id filter (repeatable, e.g. --source evergoods --source aer).",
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
