# Backpack Deals Monitor (Arc'teryx + Multi-Brand)

Zero-dependency Python 3 + GitHub Actions monitors that check top backpack makers every 10 minutes and email you via Gmail SMTP SSL when qualifying deals come in stock.

## Monitors & Thresholds

### 1. Arc'teryx US Outlet (`monitor.py` / `.github/workflows/check-packs.yml`)
- **Source:** [`outlet.arcteryx.com/us/en/c/packs`](https://outlet.arcteryx.com/us/en/c/packs) (`__NEXT_DATA__`)
- **Threshold:** strictly **> 40% off** (`InStock` or `LowStock`)
- **State file:** `state.json`
- **Schedule:** `*/10 * * * *`

### 2. Multi-Brand Backpack Monitor (`brands_monitor.py` / `.github/workflows/check-brands.yml`)
- **State file:** `brands_state.json`
- **Schedule:** `5,15,25,35,45,55 * * * *` (every 10 minutes, staggered 5 min from Arc'teryx)

| Source / Brand | Threshold | Endpoint |
|---|---|---|
| **Patagonia & The North Face** *(via Evo)* | **>= 60% off** | `evo.com` backpack/daypack/travel/sale collections |
| **Patagonia & The North Face** *(via Sports Basement)* | **>= 60% off** | `shop.sportsbasement.com` daypack/travel/hiking collections |
| **Evergoods** | **>= 40% off** | `evergoods.us/products.json` |
| **Aer** | **>= 30% off** | `aersf.com/products.json` |
| **Able Carry** | **>= 30% off** | `ablecarry.com/products.json` |
| **Peak Design** | **>= 40% off** | `peakdesign.com/collections/{backpacks,overstock}` |
| **Black Ember** | **>= 50% off** | `blackember.com/products.json` |

Edit `SOURCES` or `EXCLUDE_KEYWORDS` at the top of `brands_monitor.py` (or `monitor.py`) to tune thresholds or exclusions.

## Setup

### 1. Add GitHub Actions Secrets

Go to **Settings -> Secrets and variables -> Actions -> New repository secret**:

- `SMTP_USER` *(required)*: Your Gmail address (e.g. `you@gmail.com`).
- `SMTP_PASS` *(required)*: A 16-character [Gmail App Password](https://myaccount.google.com/apppasswords) (requires 2-Step Verification enabled on your Google account).
- `NOTIFY_TO` *(optional)*: Destination email address (or comma-separated list). Defaults to `SMTP_USER` if omitted.

Both workflows share the same secrets.

### 2. Send a Test Email

Open **Actions**, choose either **Check Arc'teryx Outlet Packs** or **Check Multi-Brand Backpack Deals**, click **Run workflow**, check **Send a test email**, and run.

## Local Testing

```bash
# Live dry-runs (no emails sent, state files untouched)
python3 monitor.py --dry-run
python3 brands_monitor.py --dry-run

# Send a live test email locally
SMTP_USER="you@gmail.com" SMTP_PASS="your-app-password" python3 brands_monitor.py --test-email
```
