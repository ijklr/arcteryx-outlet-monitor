# Arc'teryx Outlet Backpack Monitor

A zero-dependency Python 3 + GitHub Actions monitor that checks [`outlet.arcteryx.com/us/en/c/packs`](https://outlet.arcteryx.com/us/en/c/packs) every 10 minutes and emails you via Gmail SMTP SSL when a real Arc'teryx backpack (**>40% off**) comes in stock (`InStock` or `LowStock`).

## How It Works

1. Fetches `https://outlet.arcteryx.com/us/en/c/packs` and parses `__NEXT_DATA__` (`props.pageProps.initialProductList`).
2. Filters for **real backpacks**: product name contains `"backpack"` or `"pack"`, excluding duffels, crossbodies, waist packs, slings, totes, accessories, organizers, stuff sacks, chalk bags, vests, avalanche airbags/LiTRIC, bouldering bags, and climbing-only sacks (Alpha FL/SL/AR, Konseal, Verro). Edit `EXCLUDE_KEYWORDS` at the top of `monitor.py` to customize.
3. Fetches each matching product page (`https://outlet.arcteryx.com/us/en/shop/<slug>`) and checks `__NEXT_DATA__` -> `props.pageProps.product` -> `variants` for `stockStatus` in `{"InStock", "LowStock"}` and discount strictly greater than `40%`, resolving color from `colourOptions` and size from `sizeOptions.options`.
4. Deduplicates alerts with `state.json`. The workflow only commits and pushes `state.json` when the set of qualifying in-stock variant IDs changes.

## Setup

### 1. Add GitHub Actions Secrets

Go to **Settings -> Secrets and variables -> Actions -> New repository secret**:

- `SMTP_USER` *(required)*: Your Gmail address (e.g. `you@gmail.com`).
- `SMTP_PASS` *(required)*: A 16-character [Gmail App Password](https://myaccount.google.com/apppasswords) (requires 2-Step Verification enabled on your Google account).
- `NOTIFY_TO` *(optional)*: Destination email address (or comma-separated list). Defaults to `SMTP_USER` if omitted.

### 2. Send a Test Email

Open **Actions -> Check Arc'teryx Outlet Packs -> Run workflow**, check **Send a test email to verify Gmail SMTP setup**, and click **Run workflow**.

## Local Testing

```bash
# Live dry-run (no emails sent, state.json untouched)
python3 monitor.py --dry-run

# Send a live test email locally
SMTP_USER="you@gmail.com" SMTP_PASS="your-app-password" python3 monitor.py --test-email
```
