#!/usr/bin/env python3
"""Arc'teryx Outlet backpack restock monitor (>40% off).

Uses only the Python 3 standard library. Parses __NEXT_DATA__ from the
Arc'teryx US Outlet packs listing and individual product pages, filters for
real backpacks (>40% off and InStock/LowStock), deduplicates via state.json,
and sends alerts over Gmail SMTP SSL (smtp.gmail.com:465).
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
# Configuration (edit here to tune filtering or thresholds)
# ---------------------------------------------------------------------------

CATEGORY_URL = "https://outlet.arcteryx.com/us/en/c/packs"
PRODUCT_URL_TEMPLATE = "https://outlet.arcteryx.com/us/en/shop/{slug}"
DEFAULT_STATE_FILE = Path(__file__).resolve().parent / "state.json"

MIN_DISCOUNT_PCT = 40.0  # Must be strictly greater than 40% off (> 40%)
IN_STOCK_STATUSES = {"InStock", "LowStock"}

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

HTTP_TIMEOUT_SECONDS = 25
HTTP_MAX_RETRIES = 3
PRODUCT_FETCH_DELAY_SECONDS = 0.25

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# Product name must contain at least one of these (case-insensitive substring).
INCLUDE_KEYWORDS: tuple[str, ...] = (
    "backpack",
    "pack",
)

# Easy-to-edit exclusion keywords matched case-insensitively at a word start
# against the product name (e.g. "duffle" matches "Duffle" and "Duffles",
# "alpha fl" matches "Alpha FL 20 Backpack").
EXCLUDE_KEYWORDS: tuple[str, ...] = (
    # Duffels
    "duffel",
    "duffle",
    # Crossbodies, waist packs, slings, totes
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
    # Accessories, organizers, stuff sacks, chalk bags
    "accessory",
    "accessories",
    "organizer",
    "organiser",
    "packing cube",
    "pouch",
    "stuff sack",
    "dry sack",
    "compression sack",
    "chalk bag",
    "chalk",
    "rain cover",
    "raincover",
    # Vests
    "vest",
    # Avalanche airbags / LiTRIC
    "litric",
    "avalanche",
    "airbag",
    "zip-on",
    "zip on",
    "base unit",
    # Bouldering & crag/rope bags
    "bouldering",
    "boulder",
    "crag bag",
    "rope bag",
    "crash pad",
    # Climbing-only sacks
    "alpha fl",
    "alpha sl",
    "alpha ar",
    "konseal",
    "verro",
)

NEXT_DATA_RE = re.compile(
    r'<script[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)


@dataclasses.dataclass(frozen=True)
class VariantMatch:
    variant_id: str
    product_name: str
    slug: str
    url: str
    colour: str
    size: str
    price: float
    discount_price: float
    discount_pct: float
    stock_status: str
    image_url: str = ""

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "product_name": self.product_name,
            "slug": self.slug,
            "url": self.url,
            "colour": self.colour,
            "size": self.size,
            "price": self.price,
            "discount_price": self.discount_price,
            "discount_pct": self.discount_pct,
            "stock_status": self.stock_status,
            "image_url": self.image_url,
        }


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------


def check_real_backpack(name: str) -> tuple[bool, str]:
    """Return (is_real_backpack, skip_reason)."""
    name_lower = name.strip().lower()
    if not name_lower:
        return False, "empty product name"

    if not any(kw in name_lower for kw in INCLUDE_KEYWORDS):
        return False, "missing 'backpack'/'pack'"

    for kw in EXCLUDE_KEYWORDS:
        if re.search(rf"\b{re.escape(kw)}", name_lower):
            return False, f"excluded by keyword '{kw}'"

    return True, ""


def is_real_backpack(name: str) -> bool:
    """Return True if the product name matches a real Arc'teryx backpack."""
    ok, _ = check_real_backpack(name)
    return ok


# ---------------------------------------------------------------------------
# HTTP & __NEXT_DATA__ parsing
# ---------------------------------------------------------------------------


def fetch_html(url: str) -> str:
    """Fetch a webpage with retries and gzip/deflate decoding."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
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
            # Do not retry client errors other than 429 Too Many Requests.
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


def extract_next_data(page_html: str, url: str) -> dict[str, Any]:
    """Extract and decode the __NEXT_DATA__ JSON blob from HTML."""
    match = NEXT_DATA_RE.search(page_html)
    if not match:
        raise RuntimeError(f"Could not find __NEXT_DATA__ script tag on {url}")
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid __NEXT_DATA__ JSON on {url}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected __NEXT_DATA__ root type on {url}: {type(data).__name__}")
    return data


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build_colour_map(colour_options: Any) -> tuple[dict[str, str], dict[str, str]]:
    """Return (colour_id -> label, colour_id -> image_url) from colourOptions."""
    labels: dict[str, str] = {}
    images: dict[str, str] = {}

    if isinstance(colour_options, dict):
        options = colour_options.get("options") or []
    elif isinstance(colour_options, list):
        options = colour_options
    else:
        options = []

    for opt in options:
        if not isinstance(opt, dict):
            continue
        label = str(opt.get("label") or "").strip()
        image_url = ""
        img = opt.get("image")
        if isinstance(img, dict) and img.get("url"):
            image_url = str(img["url"])
        else:
            hero = opt.get("heroImage")
            if isinstance(hero, dict):
                hero_img = hero.get("image")
                if isinstance(hero_img, dict) and hero_img.get("url"):
                    image_url = str(hero_img["url"])

        for key_field in ("id", "value"):
            raw_key = opt.get(key_field)
            if raw_key is not None and str(raw_key):
                key = str(raw_key)
                if label:
                    labels[key] = label
                if image_url:
                    images[key] = image_url

    return labels, images


def _build_size_map(size_options: Any) -> dict[str, str]:
    """Return size_id -> label from sizeOptions.options."""
    sizes: dict[str, str] = {}

    if isinstance(size_options, dict):
        options = size_options.get("options") or []
    elif isinstance(size_options, list):
        options = size_options
    else:
        options = []

    for opt in options:
        if not isinstance(opt, dict):
            continue
        label = str(opt.get("label") or "").strip()
        for key_field in ("value", "id"):
            raw_key = opt.get(key_field)
            if raw_key is not None and str(raw_key) and label:
                sizes[str(raw_key)] = label

    return sizes


def fetch_category_products(category_url: str = CATEGORY_URL) -> list[dict[str, Any]]:
    """Fetch initialProductList from the outlet packs category page."""
    page_html = fetch_html(category_url)
    next_data = extract_next_data(page_html, category_url)
    page_props = next_data.get("props", {}).get("pageProps", {})
    products = page_props.get("initialProductList")
    if isinstance(products, str):
        products = json.loads(products)
    if not isinstance(products, list):
        raise RuntimeError(
            f"Expected props.pageProps.initialProductList list on {category_url}, got {type(products).__name__}"
        )
    return [p for p in products if isinstance(p, dict)]


def fetch_product_details(slug: str) -> tuple[dict[str, Any], str]:
    """Fetch and parse props.pageProps.product for a given product slug."""
    clean_slug = slug.lstrip("/")
    product_url = PRODUCT_URL_TEMPLATE.format(slug=clean_slug)
    page_html = fetch_html(product_url)
    next_data = extract_next_data(page_html, product_url)
    page_props = next_data.get("props", {}).get("pageProps", {})
    product = page_props.get("product")
    if isinstance(product, str):
        product = json.loads(product)
    if not isinstance(product, dict):
        raise RuntimeError(
            f"Expected props.pageProps.product object on {product_url}, got {type(product).__name__}"
        )
    return product, product_url


def inspect_product_variants(
    product: dict[str, Any],
    slug: str,
    product_url: str,
    min_discount_pct: float = MIN_DISCOUNT_PCT,
) -> tuple[list[VariantMatch], list[dict[str, Any]]]:
    """Parse variants for a product and return (qualifying_matches, all_parsed_variants)."""
    product_name = str(product.get("name") or slug).strip()
    colour_labels, colour_images = _build_colour_map(product.get("colourOptions"))
    size_labels = _build_size_map(product.get("sizeOptions"))

    product_price = _to_float(product.get("price"))
    product_discount_price = _to_float(product.get("discountPrice"))
    variants = product.get("variants") or []

    matches: list[VariantMatch] = []
    all_variants: list[dict[str, Any]] = []

    for variant in variants:
        if not isinstance(variant, dict):
            continue

        variant_id = str(variant.get("id") or "").strip()
        stock_status = str(variant.get("stockStatus") or "").strip()

        price = _to_float(variant.get("price"))
        if price is None:
            price = product_price

        discount_price = _to_float(variant.get("discountPrice"))
        if discount_price is None:
            discount_price = product_discount_price

        if (
            price is not None
            and price > 0
            and discount_price is not None
            and 0 <= discount_price < price
        ):
            raw_discount_pct = (price - discount_price) / price * 100.0
        else:
            raw_discount_pct = 0.0

        # Use round(..., 4) to avoid floating-point artifacts on exact 40.0% discounts.
        qualifies_discount = round(raw_discount_pct, 4) > min_discount_pct
        discount_pct = round(raw_discount_pct, 1)

        colour_id = str(variant.get("colourId") or "").strip()
        colour = colour_labels.get(colour_id, "")
        if not colour:
            alt_views = variant.get("colourAlternateViews")
            if isinstance(alt_views, list) and alt_views and isinstance(alt_views[0], dict):
                colour = str(alt_views[0].get("colourLabel") or "").strip()
        if not colour:
            colour = colour_id or "Unknown"

        size_id = str(variant.get("sizeId") or "").strip()
        size = size_labels.get(size_id) or size_id or "Unknown"

        image_url = colour_images.get(colour_id, "")
        if not image_url:
            alt_views = variant.get("colourAlternateViews")
            if isinstance(alt_views, list) and alt_views and isinstance(alt_views[0], dict):
                image_url = str(alt_views[0].get("url") or "").strip()

        qualifies = (
            bool(variant_id)
            and stock_status in IN_STOCK_STATUSES
            and qualifies_discount
        )

        summary = {
            "variant_id": variant_id,
            "colour": colour,
            "size": size,
            "price": price,
            "discount_price": discount_price,
            "discount_pct": discount_pct,
            "stock_status": stock_status,
            "qualifies": qualifies,
        }
        all_variants.append(summary)

        if qualifies and price is not None and discount_price is not None:
            matches.append(
                VariantMatch(
                    variant_id=variant_id,
                    product_name=product_name,
                    slug=slug,
                    url=product_url,
                    colour=colour,
                    size=size,
                    price=price,
                    discount_price=discount_price,
                    discount_pct=discount_pct,
                    stock_status=stock_status,
                    image_url=image_url,
                )
            )

    return matches, all_variants


# ---------------------------------------------------------------------------
# State management (state.json)
# ---------------------------------------------------------------------------


def load_state(state_path: Path) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Load previous in-stock variant IDs and optional metadata from state.json."""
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


def save_state(state_path: Path, variants_by_id: dict[str, dict[str, Any]]) -> None:
    """Persist sorted in-stock variant IDs and variant summaries deterministically."""
    sorted_ids = sorted(variants_by_id.keys())
    payload = {
        "in_stock_variant_ids": sorted_ids,
        "variants": {vid: variants_by_id[vid] for vid in sorted_ids},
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
    msg["From"] = f"Arc'teryx Outlet Monitor <{smtp_user}>"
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


def send_restock_alert(
    new_matches: list[VariantMatch],
    min_discount_pct: float = MIN_DISCOUNT_PCT,
) -> None:
    """Send an email alert for newly in-stock qualifying backpacks."""
    sorted_matches = sorted(
        new_matches,
        key=lambda m: (-m.discount_pct, m.product_name.lower(), m.colour.lower(), m.size.lower()),
    )

    if len(sorted_matches) == 1:
        item = sorted_matches[0]
        subject = (
            f"[Arc'teryx Outlet] {item.product_name} ({item.colour}) — "
            f"{_format_price(item.discount_price)} ({item.discount_pct:.0f}% off) {item.stock_status}!"
        )
    else:
        subject = (
            f"[Arc'teryx Outlet] {len(sorted_matches)} Backpacks "
            f"(>{min_discount_pct:g}% off) In Stock!"
        )

    checked_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    plain_lines = [
        f"Arc'teryx US Outlet Backpack Alert (>{min_discount_pct:g}% off)",
        f"Checked at: {checked_at}",
        "",
    ]
    for item in sorted_matches:
        plain_lines.extend(
            [
                f"- {item.product_name}",
                f"  Price: {_format_price(item.discount_price)} (was {_format_price(item.price)} — {item.discount_pct:.1f}% off)",
                f"  Colour: {item.colour} | Size: {item.size} | Status: {item.stock_status}",
                f"  Variant ID: {item.variant_id}",
                f"  Link: {item.url}",
                "",
            ]
        )
    plain_lines.append(f"All outlet packs: {CATEGORY_URL}")
    plain_body = "\n".join(plain_lines)

    html_cards: list[str] = []
    for item in sorted_matches:
        status_bg = "#fef3c7" if item.stock_status == "LowStock" else "#dcfce7"
        status_fg = "#92400e" if item.stock_status == "LowStock" else "#166534"
        img_html = ""
        if item.image_url:
            img_html = (
                f'<td style="width:96px;vertical-align:top;padding-right:14px;">'
                f'<a href="{html.escape(item.url)}">'
                f'<img src="{html.escape(item.image_url)}" alt="{html.escape(item.product_name)}" '
                f'width="88" style="border-radius:6px;display:block;border:1px solid #e5e7eb;" />'
                f"</a></td>"
            )
        html_cards.append(
            '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
            'style="border:1px solid #e5e7eb;border-radius:8px;padding:14px;margin-bottom:12px;">'
            "<tr>"
            f"{img_html}"
            '<td style="vertical-align:top;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;">'
            f'<div style="font-size:16px;font-weight:700;margin-bottom:4px;">'
            f'<a href="{html.escape(item.url)}" style="color:#111827;text-decoration:none;">'
            f"{html.escape(item.product_name)}</a></div>"
            f'<div style="font-size:15px;margin-bottom:6px;">'
            f'<strong style="color:#b91c1c;">{_format_price(item.discount_price)}</strong> '
            f'<span style="color:#6b7280;text-decoration:line-through;">{_format_price(item.price)}</span> '
            f'<span style="color:#111827;font-weight:600;">({item.discount_pct:.1f}% off)</span></div>'
            f'<div style="font-size:13px;color:#374151;margin-bottom:8px;">'
            f"Colour: <strong>{html.escape(item.colour)}</strong> &nbsp;|&nbsp; "
            f"Size: <strong>{html.escape(item.size)}</strong> &nbsp;|&nbsp; "
            f'<span style="background:{status_bg};color:{status_fg};padding:2px 7px;border-radius:999px;font-weight:600;">'
            f"{html.escape(item.stock_status)}</span></div>"
            f'<div style="font-size:12px;color:#6b7280;margin-bottom:8px;">Variant ID: {html.escape(item.variant_id)}</div>'
            f'<a href="{html.escape(item.url)}" '
            'style="display:inline-block;background:#111827;color:#ffffff;text-decoration:none;'
            'padding:7px 14px;border-radius:6px;font-size:13px;font-weight:600;">View on Arc\'teryx Outlet</a>'
            "</td></tr></table>"
        )

    html_body = (
        '<html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;'
        'color:#111827;max-width:640px;margin:0 auto;padding:16px;">'
        f'<h2 style="margin:0 0 6px 0;">Arc\'teryx Outlet Backpack Restock Alert</h2>'
        f'<p style="margin:0 0 16px 0;color:#4b5563;font-size:13px;">'
        f"Real backpacks &gt;{min_discount_pct:g}% off &middot; Checked {html.escape(checked_at)}</p>"
        f"{''.join(html_cards)}"
        f'<p style="font-size:12px;color:#6b7280;margin-top:16px;">'
        f'Browse all packs: <a href="{html.escape(CATEGORY_URL)}">{html.escape(CATEGORY_URL)}</a></p>'
        "</body></html>"
    )

    _send_email(subject, plain_body, html_body)


def send_test_email(
    total_listed: int,
    checked_backpacks: list[str],
    current_matches: list[VariantMatch],
    min_discount_pct: float = MIN_DISCOUNT_PCT,
) -> None:
    """Send a diagnostic test email confirming Gmail SMTP and live scraping work."""
    checked_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    subject = "[Arc'teryx Outlet] Test Email — Monitor is Active"

    checked_list_plain = (
        "\n".join(f"  - {name}" for name in checked_backpacks)
        if checked_backpacks
        else "  (none currently listed)"
    )
    matches_plain = (
        "\n".join(
            f"  - {m.product_name} ({m.colour}, {m.size}): "
            f"{_format_price(m.discount_price)} / {_format_price(m.price)} "
            f"({m.discount_pct:.1f}% off, {m.stock_status}) — {m.url}"
            for m in current_matches
        )
        if current_matches
        else f"  (none currently in stock >{min_discount_pct:g}% off)"
    )

    plain_body = (
        "Your Arc'teryx Outlet backpack monitor is up and running!\n\n"
        f"Checked at: {checked_at}\n"
        f"Category URL: {CATEGORY_URL}\n"
        f"Discount filter: >{min_discount_pct:g}% off\n"
        f"Total products on /c/packs: {total_listed}\n"
        f"Real backpacks inspected ({len(checked_backpacks)}):\n"
        f"{checked_list_plain}\n\n"
        f"Currently qualifying in-stock variants ({len(current_matches)}):\n"
        f"{matches_plain}\n"
    )

    checked_html = (
        "".join(f"<li>{html.escape(name)}</li>" for name in checked_backpacks)
        if checked_backpacks
        else "<li><em>None currently listed</em></li>"
    )
    matches_html = (
        "".join(
            f'<li><a href="{html.escape(m.url)}">{html.escape(m.product_name)}</a> '
            f"({html.escape(m.colour)}, {html.escape(m.size)}) — "
            f"<strong>{_format_price(m.discount_price)}</strong> "
            f"({m.discount_pct:.1f}% off, {html.escape(m.stock_status)})</li>"
            for m in current_matches
        )
        if current_matches
        else f"<li><em>None currently in stock &gt;{min_discount_pct:g}% off</em></li>"
    )

    html_body = (
        '<html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;'
        'color:#111827;max-width:640px;margin:0 auto;padding:16px;">'
        '<h2 style="margin:0 0 8px 0;">Arc\'teryx Outlet Monitor — Test Email</h2>'
        "<p>Your GitHub Actions monitor and Gmail SMTP configuration are working.</p>"
        '<ul style="line-height:1.6;">'
        f"<li><strong>Checked at:</strong> {html.escape(checked_at)}</li>"
        f'<li><strong>Category URL:</strong> <a href="{html.escape(CATEGORY_URL)}">{html.escape(CATEGORY_URL)}</a></li>'
        f"<li><strong>Discount threshold:</strong> &gt;{min_discount_pct:g}% off</li>"
        f"<li><strong>Total products on /c/packs:</strong> {total_listed}</li>"
        "</ul>"
        f"<h3>Real backpacks inspected ({len(checked_backpacks)})</h3>"
        f"<ul>{checked_html}</ul>"
        f"<h3>Currently qualifying in-stock variants ({len(current_matches)})</h3>"
        f"<ul>{matches_html}</ul>"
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
    min_discount_pct: float = MIN_DISCOUNT_PCT,
) -> int:
    print(f"Fetching category page: {CATEGORY_URL}")
    products = fetch_category_products(CATEGORY_URL)
    print(f"Found {len(products)} products on category page.")

    seen_slugs: set[str] = set()
    real_backpacks: list[tuple[str, str]] = []

    for prod in products:
        name = str(prod.get("name") or "").strip()
        slug = str(prod.get("slug") or "").strip().lstrip("/")
        ok, reason = check_real_backpack(name)
        if not ok:
            print(f"  [SKIP] {name or slug} ({reason})")
            continue
        if not slug:
            print(f"  [SKIP] {name} (missing slug)")
            continue
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        real_backpacks.append((name, slug))

    print(f"Checking {len(real_backpacks)} real backpack product page(s)...")

    current_matches: dict[str, VariantMatch] = {}
    checked_names: list[str] = []
    failed_slugs: set[str] = set()

    for idx, (listing_name, slug) in enumerate(real_backpacks):
        if idx > 0 and PRODUCT_FETCH_DELAY_SECONDS > 0:
            time.sleep(PRODUCT_FETCH_DELAY_SECONDS)

        try:
            product, product_url = fetch_product_details(slug)
        except Exception as exc:  # noqa: BLE001
            print(f"  [ERROR] Failed to fetch {listing_name} ({slug}): {exc}", file=sys.stderr)
            failed_slugs.add(slug)
            continue

        product_name = str(product.get("name") or listing_name).strip()
        checked_names.append(f"{product_name} ({slug})")
        matches, all_variants = inspect_product_variants(
            product, slug, product_url, min_discount_pct=min_discount_pct
        )
        print(f"  [CHECK] {product_name} ({product_url}) — {len(all_variants)} variant(s)")
        for v in all_variants:
            price_str = _format_price(v["price"]) if v["price"] is not None else "N/A"
            sale_str = (
                _format_price(v["discount_price"]) if v["discount_price"] is not None else "N/A"
            )
            flag = " [MATCH]" if v["qualifies"] else ""
            print(
                f"    - {v['variant_id']} | {v['colour']} | {v['size']} | "
                f"{sale_str} (was {price_str}, {v['discount_pct']:.1f}% off) | "
                f"{v['stock_status']}{flag}"
            )

        for match in matches:
            current_matches[match.variant_id] = match

    if real_backpacks and len(failed_slugs) == len(real_backpacks):
        raise RuntimeError("All real backpack product page fetches failed; aborting without modifying state.")

    if test_email:
        if dry_run:
            print("[DRY-RUN] Would send test email via Gmail SMTP SSL (not sending in --dry-run mode).")
            return 0
        send_test_email(
            total_listed=len(products),
            checked_backpacks=checked_names,
            current_matches=list(current_matches.values()),
            min_discount_pct=min_discount_pct,
        )
        return 0

    prev_ids, prev_variants = load_state(state_path)

    # Preserve previously known in-stock variants for any product page that failed
    # transiently so a temporary scrape error does not cause duplicate alerts later.
    effective_variants: dict[str, dict[str, Any]] = {
        vid: match.to_state_dict() for vid, match in current_matches.items()
    }
    for vid in prev_ids:
        if vid not in effective_variants:
            prev_meta = prev_variants.get(vid) or {}
            if prev_meta.get("slug") in failed_slugs:
                effective_variants[vid] = prev_meta

    effective_ids = set(effective_variants.keys())
    new_ids = effective_ids - prev_ids
    removed_ids = prev_ids - effective_ids

    print(
        f"Summary: {len(current_matches)} qualifying in-stock variant(s) | "
        f"{len(new_ids)} new | {len(removed_ids)} no longer in stock."
    )

    if new_ids:
        new_matches = [current_matches[vid] for vid in sorted(new_ids) if vid in current_matches]
        if dry_run:
            print(f"[DRY-RUN] Would send alert email for {len(new_matches)} newly in-stock variant(s):")
            for item in new_matches:
                print(
                    f"  * {item.product_name} ({item.colour}, {item.size}) — "
                    f"{_format_price(item.discount_price)} ({item.discount_pct:.1f}% off, {item.stock_status}) {item.url}"
                )
        else:
            send_restock_alert(new_matches, min_discount_pct=min_discount_pct)

    if effective_ids != prev_ids:
        if dry_run:
            print(
                f"[DRY-RUN] In-stock variant IDs changed ({sorted(prev_ids)} -> {sorted(effective_ids)}); "
                f"skipping write to {state_path}."
            )
        else:
            save_state(state_path, effective_variants)
            print(f"Updated {state_path} with {len(effective_ids)} in-stock variant ID(s).")
    else:
        print("In-stock variant IDs unchanged; state.json not modified.")

    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor Arc'teryx US Outlet for real backpacks (>40% off) in stock."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run a live check without sending emails or modifying state.json.",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Run a live check and send a Gmail SMTP test email without modifying state.json.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help=f"Path to state.json (default: {DEFAULT_STATE_FILE}).",
    )
    parser.add_argument(
        "--min-discount",
        type=float,
        default=MIN_DISCOUNT_PCT,
        help=f"Strict minimum discount percent (default: {MIN_DISCOUNT_PCT}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run_monitor(
            state_path=args.state_file,
            dry_run=args.dry_run,
            test_email=args.test_email,
            min_discount_pct=args.min_discount,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
