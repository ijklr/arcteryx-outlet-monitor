# Gear Deals Monitor (Backpacks + High-End Jackets)

Zero-dependency Python 3 + GitHub Actions monitors that check top outdoor and boutique makers every 10 minutes and email you via Gmail SMTP SSL **only when a rare, deep deal comes in stock**.

## Monitors & Thresholds

### 1. Arc'teryx US Outlet Backpacks (`monitor.py` / `.github/workflows/check-packs.yml`)
- **Source:** [`outlet.arcteryx.com/us/en/c/packs`](https://outlet.arcteryx.com/us/en/c/packs) (`__NEXT_DATA__`)
- **Threshold:** strictly **> 40% off** (`InStock` or `LowStock`)
- **State file:** `state.json`
- **Schedule:** `*/10 * * * *`

### 2. Multi-Brand High-End Backpacks (`brands_monitor.py` / `.github/workflows/check-brands.yml`)
- **State file:** `brands_state.json`
- **Schedule:** `5,15,25,35,45,55 * * * *` (staggered 5 min from Arc'teryx packs)

| Source / Brand | Threshold | Endpoint |
|---|---|---|
| **Multi-Brand US Outdoor Retailers** *(Evo, Sports Basement, Outdoor Gear Exchange, Ascent Outdoors, Neptune Mountaineering, Next Adventure)* | **per-brand: Peak Design/Evergoods/Arc'teryx >= 45%, Bellroy/Black Ember/WANDRD/Matador >= 50%, Patagonia/TNF/Osprey/Cotopaxi/Filson >= 60%** | `evo.com`, `shop.sportsbasement.com`, `gearx.com`, `ascentoutdoors.com`, `neptunemountaineering.com`, `nextadventure.net` |
| **Cotopaxi** | **>= 60% off** | `cotopaxi.com/collections/all-packs` |
| **Filson** | **>= 60% off** | `filson.com/collections/backpacks` |
| **Bellroy** | **>= 50% off** | `products.bellroy.com/v2/products` (live price vs official RRP) |
| **Black Ember** | **>= 50% off** | `blackember.com/products.json` |
| **WANDRD** | **>= 50% off** | `wandrd.com/collections/backpacks` |
| **Matador** | **>= 50% off** | `matadorequipment.com` backpack/travel/daypack collections |
| **Arc'teryx Veilance Outlet** | **>= 50% off** | `outlet.arcteryx.com/us/en/c/veilance` |
| **Evergoods** | **>= 45% off** | `evergoods.us/products.json` |
| **Peak Design** | **>= 45% off** | `peakdesign.com/collections/{backpacks,overstock}` |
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
| **Direct Watchlist** | **per-item** | Direct Shopify product URLs in `WATCHLIST_URLS` (starts with `evergoods.us/products/civic-bookbag-22l` >= 45% off) |

### 3. High-End Jackets & Fleeces — Men's `M` & Women's `S` (`jackets_monitor.py` / `.github/workflows/check-jackets.yml`)
- **Styles:** Technical shells, down/insulated jackets & parkas, fleeces (full-zip, half-zip, pullovers, hoodies, and fleece crews like R1/R2, Kyanite/Delta/Covert, Synchilla, Better Sweater, Polartec/Sherpa), and heritage/urban jackets (vests, kids'/teen, cotton tees/crewnecks, sun hoodies, base layers, pants, bags, and used/pre-owned/consignment items excluded).
- **Sizes:** Exact **Men's M** and **Women's S** (clearly separated and badged in alert emails).
- **Stores:** Arc'teryx US Outlet & Veilance, Evo, Sports Basement, Feathered Friends, Outdoor Gear Exchange (`gearx.com`), Ascent Outdoors, Neptune Mountaineering, Next Adventure, Filson, Stio, Outdoor Research, Cotopaxi, Flylow, and Mission Workshop.
- **State file:** `jackets_state.json`
- **Schedule:** `2,12,22,32,42,52 * * * *`

| Brand Tier | Brands | Threshold |
|---|---|---|
| **Cult Small-Batch Down** | Feathered Friends | **>= 30% off** |
| **Ultra-Premium Alpine / Urban** | Arc'teryx, Arc'teryx Veilance, Norrøna, Mission Workshop | **>= 45% off** |
| **Top-Tier Outdoor & Heritage** | Patagonia, Filson | **>= 60% off** |
| **Non-Top-Tier Technical / Mixed** | The North Face, Stio, Rab, Mammut, Outdoor Research, Black Diamond, Flylow | **>= 65% off** |
| **Mid-Tier / Lifestyle / Clearance** | Cotopaxi, Mountain Hardwear, Helly Hansen, Marmot | **>= 70% off** |

Edit `SOURCES`, `BRAND_MIN_DISCOUNT`, `TARGET_SIZES`, `WATCHLIST_URLS`, or `EXCLUDE_KEYWORDS` at the top of each script to customize.

## Setup

### 1. Add GitHub Actions Secrets

Go to **Settings -> Secrets and variables -> Actions -> New repository secret**:

- `SMTP_USER` *(required)*: Your Gmail address (e.g. `you@gmail.com`).
- `SMTP_PASS` *(required)*: A 16-character [Gmail App Password](https://myaccount.google.com/apppasswords) (requires 2-Step Verification enabled on your Google account).
- `NOTIFY_TO` *(optional)*: Destination email address (or comma-separated list). Defaults to `SMTP_USER` if omitted.

All three workflows share the same secrets.

### 2. Send a Test Email

Open **Actions**, choose any workflow, click **Run workflow**, check **Send a test email**, and run.

## Local Testing

```bash
# Live dry-runs (no emails sent, state files untouched)
python3 monitor.py --dry-run
python3 brands_monitor.py --dry-run
python3 jackets_monitor.py --dry-run
```
