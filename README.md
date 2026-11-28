# Backpack Deals Monitor (Arc'teryx + Multi-Brand High-End Lineup)

Zero-dependency Python 3 + GitHub Actions monitors that check top backpack makers every 10 minutes and email you via Gmail SMTP SSL **only when a rare, deep deal comes in stock**.

## Monitors & Thresholds

### 1. Arc'teryx US Outlet (`monitor.py` / `.github/workflows/check-packs.yml`)
- **Source:** [`outlet.arcteryx.com/us/en/c/packs`](https://outlet.arcteryx.com/us/en/c/packs) (`__NEXT_DATA__`)
- **Threshold:** strictly **> 40% off** (`InStock` or `LowStock`)
- **State file:** `state.json`
- **Schedule:** `*/10 * * * *`

### 2. Multi-Brand High-End Backpack Monitor (`brands_monitor.py` / `.github/workflows/check-brands.yml`)
- **State file:** `brands_state.json`
- **Schedule:** `5,15,25,35,45,55 * * * *` (every 10 minutes, staggered 5 min from Arc'teryx)

| Source / Brand | Threshold | Endpoint |
|---|---|---|
| **Patagonia, The North Face, Osprey, Cotopaxi** *(via Evo)* | **>= 60% off** | `evo.com` backpack/daypack/travel/sale collections |
| **Patagonia, The North Face, Osprey, Cotopaxi** *(via Sports Basement)* | **>= 60% off** | `shop.sportsbasement.com` daypack/travel/hiking collections |
| **Cotopaxi** | **>= 60% off** | `cotopaxi.com/collections/all-packs` |
| **Filson** | **>= 60% off** | `filson.com/collections/backpacks` |
| **Bellroy** | **>= 50% off** | `products.bellroy.com/v2/products` (live price vs official RRP) |
| **Black Ember** | **>= 50% off** | `blackember.com/products.json` |
| **WANDRD** | **>= 50% off** | `wandrd.com/collections/backpacks` |
| **Matador** | **>= 50% off** | `matadorequipment.com` backpack/travel/daypack collections |
| **Arc'teryx Veilance Outlet** | **>= 50% off** | `outlet.arcteryx.com/us/en/c/veilance` |
| **Evergoods** | **>= 40% off** | `evergoods.us/products.json` |
| **Peak Design** | **>= 40% off** | `peakdesign.com/collections/{backpacks,overstock}` |
| **DSPTCH** | **>= 40% off** | `dsptch.com/collections/packs` |
| **Sympl** | **>= 40% off** | `symplofficial.com/products.json` |
| **Tortuga** | **>= 40% off** | `tortugabackpacks.com/products.json` |
| **Mission Workshop** | **>= 35% off** | `missionworkshop.com` waterproof/cargo backpack collections |
| **DEFY** | **>= 35% off** | `defybags.com/collections/bags` (backpacks only) |
| **Inside Line Equipment (ILE)** | **>= 35% off** | `ilequipment.com/collections/backpacks` |
| **Rework** | **>= 35% off** | `reworkgear.com/products.json` |
| **Minaal** | **>= 35% off** | `minaal.com/products.json` |
| **Aer** | **>= 30% off** | `aersf.com/products.json` |
| **Able Carry** | **>= 30% off** | `ablecarry.com/products.json` |
| **Tom Bihn** | **>= 25% off** | `tombihn.com/collections/backpacks` |
| **Direct Watchlist** | **per-item** | Direct Shopify product URLs in `WATCHLIST_URLS` (starts with `evergoods.us/products/civic-bookbag-22l` >= 40% off) |

Edit `SOURCES`, `WATCHLIST_URLS`, or `EXCLUDE_KEYWORDS` at the top of `brands_monitor.py` (or `monitor.py`) to tune thresholds, add specific unlisted URLs, or edit exclusions.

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

# Filter to specific sources
python3 brands_monitor.py --dry-run --source bellroy --source evergoods

# Send a live test email locally
SMTP_USER="you@gmail.com" SMTP_PASS="your-app-password" python3 brands_monitor.py --test-email
```
