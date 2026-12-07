# Construction AI Estimation

Automated quantity take-off and cost estimation from construction PDF drawings.

Upload a plan, and the engine reads the drawing, finds the structural elements
(columns, beams, slabs, walls), recovers the reinforcement schedule, measures
real-world quantities, prices them against a rate card, and hands back a BOQ
with downloadable CSV and PDF reports.

> **Version 2.0.0** — rewritten around exact PDF vector parsing. The engine no
> longer relies on a trained object detector to do the take-off (see
> [Honest limitations](#honest-limitations)).

---

## Contents

- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Web UI](#web-ui)
- [Large uploads with Cloudflare R2](#large-uploads-with-cloudflare-r2)
- [CLI](#cli)
- [Using uploads as training data](#using-uploads-as-training-data)
- [HTTP API](#http-api)
- [Rate card](#rate-card)
- [Configuration](#configuration)
- [Accuracy and limitations](#accuracy-and-limitations)
- [Project layout](#project-layout)
- [Testing](#testing)
- [Deployment (Render / Docker)](#deployment-render)

---

## Quick start

**Requirements:** Python 3.10+ on Windows, Linux or macOS.

```bash
git clone <repo-url>
cd Construction-AI-estimation-main

python -m venv .venv
.venv\Scripts\activate        # Windows
source .venv/bin/activate     # Linux / macOS

pip install -r requirements.txt

# 1. sanity check the engine on a generated sample drawing
python tools/selftest.py

# 2. start the web UI
python main.py --serve
```

Open <http://127.0.0.1:8000>, drop in a PDF, press **Analyse drawing**.

No system-level dependencies: PDF rendering uses **PyMuPDF** (a pure wheel), so
Poppler/ImageMagick are *not* needed.

The core install is deliberately small — the engine needs no deep-learning
framework. If you want to train or run the optional YOLO detector, install the
extra (it pulls in torch, ~2 GB):

```bash
pip install ultralytics torch torchvision
```

---

## How it works

Real construction drawings are CAD exports, so the PDF already contains the
exact geometry and text of every line. v2 reads that directly instead of
guessing from pixels.

```
PDF ──► PyMuPDF ──► vector geometry ──► classification ──► quantities ──► BOQ
             │            (lines, rects, text)      (column/beam/slab/wall)
             │
             └──► raster fallback (OpenCV) for scanned / image-only pages
```

### 1. Ingest — `src/pdf_processor.py`
Each page is parsed twice over:

| Channel | What it gives | When it is used |
|---|---|---|
| **Vector** (`page.get_drawings()`, `page.get_text("words")`) | Exact line segments, stroke widths, rectangles, and every text run with its position | Always — this is the primary source |
| **Raster** (page rendered to an image) | Pixels | Only for pages with no usable vector content (`cv_mode: auto`) |

Rendering is capped at `max_render_dimension` (5200 px) so an A1 sheet at
300 DPI (~70 megapixels) stays workable. The vision pass then works at
`cv_max_dimension` (2200 px).

### 2. Scale — `src/blueprint/scale.py`
The denominator is resolved from, in order of trust:

1. **Title block / notes** — `SCALE 1:100`, `SCALE - 1:50`, and the US
   conventions `SCALE 1/4" = 1'-0"` (1:48), `SCALE 1/8" = 1'-0"` (1:96) and
   `SCALE 1" = 50'` (1:600). A stacked fraction extracted as `SCALE 1 4"` is
   read as 1/4". Reading `1/4` as the denominator would inflate every area by
   ~144×, so imperial forms are parsed before metric ones.
2. **Dimension lines** — a labelled dimension matched against the line it
   annotates, cross-checked against the sheet size
3. **Graphical scale bar** — a bar of known length
4. **Manual override** — the `Drawing scale` dropdown in the UI, or `--scale`
   on the CLI

Noisy results are snapped to a conventional scale (a bar measured at 23.5 is
1:25); values far from every convention are rejected as measurement noise.
Consolidation (`consolidate_scales`) takes the **modal** title-block scale across
the set — a 1:600 site plan does not define the 1:48 architectural sheets — and
records which method won, so the report always states its own provenance.

Two kinds of sheet are read for their schedule text but produce no quantities:

- **`SCALE: NTS`** (not to scale) — there is no scale to price against.
- **Elevations / sections / details** — a wall seen edge-on is a line, not a
  footprint. Disable with `pdf_processing.plan_sheets_only: false`.


### 3. Element detection — `src/blueprint/elements.py`
Vector geometry is classified by shape and drafting convention:

- **Columns** — closed small rectangles, or a dense cluster of coincident lines
- **Beams** — heavy strokes along grid/zone edges
- **Slabs** — large enclosed zones, merged where a zone is split by a beam
- **Walls** — parallel double lines (`convention: double-line`)

Two rules keep annotation panels out of the take-off:

- **Annotation panel detection** (`find_annotation_panels`) — clusters of dense
  text (title blocks, BBS tables, legends) are masked out before measuring.
- **Stroke-width rules** — thin strokes are grid/axis references, heavy strokes
  on a zone edge are beams.

### 4. Reinforcement — `src/blueprint/schedule.py`
If the drawing contains a **bar bending schedule**, it is parsed directly
(`MEMBER | DIA | LENGTH | NOS | SPACING`) and is treated as authoritative
steel. If no schedule exists, steel is derived from the concrete volume using
the per-member reinforcement ratios in `config.yaml`.

### 5. Quantities & BOQ — `src/estimator.py`, `src/rates.py`, `src/pricing.py`
Measured geometry becomes quantities (m³ concrete, m² formwork, m³ masonry,
t reinforcement). Legacy markets are priced against the INR rate card in
`config.yaml` and a market multiplier. JSON-backed markets (`uk_london`,
`uae_dubai`) are priced against grade-aware rate cards under
`src/rate_markets/`, with overhead, profit, contingency and tax applied in a
fixed order. An optional display total can be converted to USD/INR/GBP/AED
with daily FX; the BOQ itself always stays in the market currency.

### 6. Reports — `src/report.py`, `src/annotate.py`
- `estimate.csv` — full BOQ, quantities, rates, amounts, totals
- `estimate.pdf` — formatted report with the annotated drawing
- Annotated page images — every detected element outlined and labelled by type

---

## Web UI

```bash
python main.py --serve --host 127.0.0.1 --port 8000
```

- Drag-and-drop or browse for a PDF (limit configurable; default 80 MB locally,
  100 MB when Cloudflare R2 is configured)
- Optional **project name**, **drawing scale** (leave on *Auto*), **rate market**,
  and **display currency**
- Opt-in **training-use consent** checkbox, off by default — see
  [Consent](#consent)
- Live progress: parsing → scale & elements → quantities → reports
- Results tabs: **BOQ**, **Reinforcement schedule**, **Annotated drawings**,
  **Assumptions**
- Download the CSV and PDF reports

---

## Large uploads with Cloudflare R2

Vercel Functions reject request bodies above **4.5 MB**, so a 100 MB drawing
can never be posted through Flask on Vercel. The app therefore supports an
optional **direct-to-R2** path:

```
Browser ──presigned PUT──► Cloudflare R2
                              │
                              ▼
                     POST /api/analyse
                              │
                     download to /tmp
                              │
                     run the pipeline
                              │
                     upload CSV/PDF/pages back to R2
                              │
                     redirect downloads to presigned GET URLs
```

The browser never sends the PDF to Vercel. Flask only receives a tiny JSON
request with the R2 object key. When R2 is not configured the app falls back to
the normal multipart upload, so local development is unchanged.

### 1. Create the bucket and token

1. In the Cloudflare dashboard, open **R2** and create a bucket, e.g.
   `construction-ai`.
2. Create an **R2 API token** with **Object Read & Write** access to that
   bucket. Note the **Access Key ID** and **Secret Access Key**.
3. Your S3 endpoint is:

   ```
   https://<ACCOUNT_ID>.r2.cloudflarestorage.com
   ```

### 2. Set the environment variables

```bash
R2_BUCKET=construction-ai
R2_ENDPOINT=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
R2_REGION=auto
R2_ACCESS_KEY_ID=...
R2_SECRET_ACCESS_KEY=...
```

Optional:

```bash
R2_PREFIX=construction-ai          # key prefix inside the bucket
CAE_MAX_UPLOAD_MB=100              # browser/server upload cap
CAE_STORAGE_ENABLED=false          # disable R2 even when credentials exist
CAE_R2_UPLOAD_TTL=3600             # presigned PUT lifetime (seconds)
CAE_R2_DOWNLOAD_TTL=3600           # presigned GET lifetime (seconds)
```

A `.env.example` is included at the repo root as a reference. Export the
variables in your shell, load them with a dotenv tool, or set them in your
host's environment-variable dashboard.

### 3. Configure the bucket CORS policy

The browser needs to `PUT` directly to R2 from your app's origin. In the R2
bucket settings, add a CORS policy like:

```json
[
  {
    "AllowedOrigins": [
      "https://your-app.vercel.app",
      "http://127.0.0.1:8000",
      "http://localhost:8000"
    ],
    "AllowedMethods": ["PUT", "GET", "HEAD"],
    "AllowedHeaders": ["*"],
    "ExposeHeaders": ["ETag"],
    "MaxAgeSeconds": 3600
  }
]
```

Without this policy the upload fails with a browser CORS error, even though the
presigned URL itself is valid.

### 4. Redeploy

On Vercel, add the same variables in **Project → Settings → Environment
Variables** and redeploy. The UI automatically switches to the R2 path and shows
the 100 MB limit. `/health` reports `"storage": "r2"`.

### How it behaves

| Endpoint | Purpose |
|---|---|
| `POST /api/upload-url` | Validates name/size, returns a presigned R2 PUT URL |
| `POST /api/analyse` | Checks the object, downloads it, starts the job |
| `GET /api/download/<id>/<csv\|pdf>` | Redirects to a presigned R2 GET URL |
| `GET /api/page/<id>/<page>` | Redirects to the annotated page in R2 |

The uploaded object is deleted from R2 after it is downloaded to the worker.
Reports and annotated pages are uploaded to `outputs/<job_id>/` so downloads do
not hit Vercel's 4.5 MB response limit.

### Limits and caveats

- Default upload cap is **100 MB** (`storage.max_upload_mb`). Raise it if your
  R2 plan and Vercel function duration can handle the processing.
- R2 itself allows objects up to 5 TB, but this app's processing is the real
  limit: Vercel Hobby allows **300 s** per function and **2 GB** RAM; Pro allows
  **800 s** and **4 GB**.
- For large multi-page sets, cap the work:

  ```bash
  CAE_MAX_PAGES=10
  CAE_DPI=100
  CAE_MAX_RENDER_DIMENSION=2000
  CAE_CV_MAX_DIMENSION=1400
  CAE_MAX_CONCURRENT_JOBS=1
  ```

- **The presign endpoint is unauthenticated by default.** Put the app behind
  authentication, add rate limiting, and configure an R2 lifecycle rule to
  expire abandoned `uploads/` objects and old `outputs/` reports. Otherwise
  anyone can fill your bucket.
- The declared size is checked before presigning, and the actual object size is
  re-checked with `head_object` before analysis; oversized objects are deleted.
  The presigned PUT itself does not enforce the cap at the edge, so an abuser
  can still spend upload bandwidth. Auth and rate limiting are the real fix.
- R2's free tier includes 10 GB-month of storage, 1M Class A operations and
  10M Class B operations; egress is free. See Cloudflare's current pricing.
- If the R2 upload fails, check the bucket CORS policy first. The UI reports
  the HTTP status from R2.

---

## CLI

```bash
# analyse a drawing and print the BOQ
python main.py --pdf drawing.pdf --name "Block A"

# override scale and rate market
python main.py --pdf drawing.pdf --scale 50 --market gcc

# use a JSON-backed market and show the total in USD
python main.py --pdf drawing.pdf --market uk_london --display-currency USD

# start the web UI
python main.py --serve --host 0.0.0.0 --port 8000

# train the (optional) YOLO detector
python main.py --train

# run detection on a single image with trained weights
python main.py --infer page.png

# turn past jobs into a YOLO dataset
python main.py --export-dataset

# delete jobs older than the retention window
python main.py --prune --days 7 --dry-run
```

Outputs land in `output/estimates/<job_id>/`:

```
output/estimates/<job_id>/
├── <job_id>_estimate.csv
├── <job_id>_estimate.pdf
├── manifest.json          # source PDF hash + every detected box
├── page_001_annotated.jpg
└── result.json
```

---

## Using uploads as training data

Every job writes a **manifest** (`output/estimates/<job_id>/manifest.json`) and
those manifests can be compiled into a YOLO dataset with one command. This is
the only supported way to grow the corpus: the app itself never phones home.

### Where an upload goes

| Path | Contents |
|---|---|
| `data/uploads/<job_id>_<name>.pdf` | The original file, exactly as uploaded |
| `data/processed_images/<job_id>_<name>_NNN.jpg` | Rendered page rasters |
| `output/estimates/<job_id>/` | Estimate CSV/PDF, `result.json`, `manifest.json` |
| `data/dataset/` | Exported YOLO corpus (images, labels, `dataset.yaml`) |

The web API mints `<job_id>` and passes it into the pipeline, so the upload,
the page rasters and the output folder all share one handle.

### The manifest

```jsonc
{
  "schema": 1,
  "job_id": "39a388233469",
  "created_at": "2026-10-22T20:58:02Z",
  "consent": true,                 // may this drawing be used for training?
  "source": { "filename": "plan.pdf", "sha256": "ec8eaf…", "bytes": 3693 },
  "pages": [
    {
      "index": 0,
      "image_name": "39a388233469_plan_000.jpg",
      "width_pt": 1683.78, "height_pt": 2383.937,   // PDF space
      "px_width": 3673, "px_height": 5200,          // raster space
      "scale": { "ratio": 100, "method": "text" },
      "elements": [
        { "kind": "column", "source": "vector", "confidence": 0.7,
          "bbox_pt": [109.13, 2209.61, 117.64, 2218.11],
          "length_mm": 300.0, "width_mm": 300.0 }
      ]
    }
  ]
}
```

Boxes are stored in **PDF points**, not pixels, so they stay valid if you
re-render at a different resolution. `px_width`/`px_height` record the actual
raster size so normalisation is exact even when the pixmap rounds.

### Export

```bash
python main.py --export-dataset                       # all jobs
python main.py --export-dataset --clean               # wipe first
python main.py --export-dataset --require-consent     # only consented jobs
python main.py --export-dataset --kinds column,beam   # subset of classes
python main.py --export-dataset --tile-size 0         # whole pages, no tiling
```

It writes the standard Ultralytics layout:

```
data/dataset/
├── dataset.yaml
├── images/{train,val,test}/
└── labels/{train,val,test}/
```

`python main.py --train` then picks it up unchanged. The exporter deliberately
does **not** import ultralytics or torch, so you can build a dataset on a
machine that cannot train.

### Why the export tiles the pages

An A1 sheet rendered at 5200 px wide, downscaled to the trainer's 960 px input,
shrinks a 2 px rebar line to under half a pixel — the model cannot learn what it
cannot see. Exporting 1024 px tiles (128 px overlap) keeps thin elements at
native resolution. Boxes are clipped to each tile; a box is kept if at least
`min_visible` (35%) of its area survives, otherwise it is counted as dropped and
discarded rather than labelled with a misleading fragment.

### Degenerate boxes

Beams and grid lines are drawn as single lines, so their stored box has **zero
thickness** (`y1 == y2`). The annotation overlay hides this by stroking every
rectangle with a minimum line width, but a zero-area box is not a trainable
label. The exporter pads such boxes to `min_thickness_px` (4 px) on the thin
axis and reports how many it padded. Concrete volumes are unaffected — those
come from `length_mm`/`width_mm`, not from the raster box.

### Splits never leak

The train/val/test split is applied **per job**, not per image. Splitting per
tile would put near-identical overlapping crops of the same drawing on both
sides of the fence and inflate the metrics. `tools/dataset_test.py` fails if any
job appears in more than one split.

With only a couple of drawings the hash can put every job in one split, so the
exporter rebalances enough jobs to leave `train` (and `val`) non-empty and says
so in its report.

### Empty tiles

Tiles with no elements are mostly discarded, but a deterministic
`background_ratio` share (10%) is kept as negative examples — a model that never
sees an empty region learns to hallucinate columns in margins. Keeping *all*
empty tiles would bury the positives instead.

### Consent

The upload form has an opt-in checkbox (off by default) that is stored as
`consent` in the manifest. `dataset.require_consent` / `--require-consent`
restricts exports to drawings that were explicitly opted in. Analysis and
estimation always run; consent only governs training use.

### Retention

```bash
python main.py --prune --days 7 --dry-run   # what would go
python main.py --prune --days 7             # delete it
```

Drawings are client-confidential, so the default window is 7 days. Pruning
removes the upload, the rendered pages and the estimate folder — including the
manifest, so pruned jobs leave the corpus too. On Render the disk is ephemeral
anyway; retention matters for self-hosted deployments.

---

## HTTP API

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/` | Web UI |
| `GET` | `/health` | Liveness + engine version |
| `GET` | `/api/markets` | Available rate markets and their display labels |
| `POST` | `/api/upload` | Upload a PDF (`multipart/form-data`), returns a job id |
| `POST` | `/api/upload-url` | Return a presigned R2 PUT URL for a large PDF |
| `POST` | `/api/analyse` | Analyse a PDF already uploaded to R2 |
| `GET` | `/api/job/<job_id>` | Poll job status and progress |
| `GET` | `/api/result/<job_id>` | Full result payload |
| `GET` | `/api/download/<job_id>/<csv\|pdf>` | Download a report (redirects to R2 when configured) |
| `GET` | `/api/page/<job_id>/<page_no>` | Annotated page image (redirects to R2 when configured) |

```bash
# Local / self-hosted direct upload
curl -F "file=@drawing.pdf" -F "project_name=Block A" -F "market=india_urban" \
     http://127.0.0.1:8000/api/upload

# JSON-backed market with an optional display-currency total
curl -F "file=@drawing.pdf" -F "market=uk_london" -F "display_currency=USD" \
     http://127.0.0.1:8000/api/upload

# Large upload through R2: ask for a URL, PUT the file, then analyse the key
curl -X POST http://127.0.0.1:8000/api/upload-url \
     -H "Content-Type: application/json" \
     -d '{"filename":"drawing.pdf","size":104857600}'
# -> {"job_id":"...","key":"...","upload_url":"https://...","expires_in":3600}
curl -X PUT "<upload_url>" -H "Content-Type: application/pdf" --data-binary @drawing.pdf
curl -X POST http://127.0.0.1:8000/api/analyse \
     -H "Content-Type: application/json" \
     -d '{"job_id":"...","key":"...","market":"uk_london","display_currency":"USD"}'
```

`/api/upload` remains the fallback when R2 is not configured. On Vercel it is
still limited to 4.5 MB; use the R2 endpoints for larger drawings.

---

## Rate card

There are two compatible pricing paths:

1. **Legacy markets** — rates are **₹ (INR)** in `config.yaml` and are adapted
   by a market multiplier. Edit them freely; they are the only thing standing
   between a drawing and a quote.
2. **JSON rate markets** — `uk_london` and `uae_dubai` live under
   `src/rate_markets/`. Each card has its own currency, grade system, markups,
   contingency and tax. Add another market by copying one of the JSON files,
   giving it a new `key`, and renaming the file to match.

### Legacy material rates

| Item | Rate | Unit |
|---|---|---|
| Concrete M20 / M25 / M30 / M35 | 6,500 / 7,200 / 7,900 / 8,600 | ₹/m³ |
| Steel Fe415 / Fe500 / Fe550 | 66,000 / 72,000 / 78,000 | ₹/tonne |
| Formwork — slab / beam / column / wall | 520 / 640 / 700 / 560 | ₹/m² |
| Brick masonry in cement mortar 1:5 | 5,400 | ₹/m³ |

### Legacy market multipliers

| Market | Multiplier |
|---|---|
| `india_urban` | 1.00 |
| `india_rural` | 0.88 |
| `gcc` (Gulf) | 1.26 |
| `msec` (Middle East / Africa) | 1.08 |
| `international` | 1.85 |

### JSON rate markets

| Market | Label | Currency | Grade system | Markups |
|---|---|---|---|---|
| `uk_london` | UK - London | GBP (£) | UK | 12% overhead + 8% profit + 5% contingency + 20% VAT |
| `uae_dubai` | UAE - Dubai / Abu Dhabi | AED | Gulf | 10% overhead + 10% profit + 5% contingency + 5% VAT |

The shipped rates are explicitly marked `"rates_status": "placeholder"` and
the estimate carries a warning banner. Replace them with validated local
quotes before using the output commercially.

Grade mapping (`src/grade_map.json`) converts the drawing's source grades to
the market's system for pricing only — for example `M25 -> C20/25` in the UK
and `Fe500 -> B500B` in the UK/Gulf. It is **not** a structural substitution;
a structural engineer must confirm grades on real projects.

### Display currency

The BOQ and reports always stay in the market currency. The optional display
currency (`USD`, `INR`, `GBP`, `AED`) converts only the final total using a
daily-cached FX rate. If the FX lookup fails, the estimate is still produced
and a warning is shown. Gulf display rates use approximate USD pegs when the
public FX source does not publish them.

### Geometric assumptions

| Assumption | Default | Config key |
|---|---|---|
| Storey height | 3.0 m | `estimation.storey_height_m` |
| Slab thickness | 125 mm | `estimation.slab_thickness_mm` |
| Beam | 230 × 450 mm | `estimation.beam_width_mm` / `beam_depth_mm` |
| Column | 300 mm | `estimation.column_size_mm` |
| Wall thickness | 230 mm | `estimation.wall_thickness_mm` |
| Wall type | masonry | `estimation.wall_type` (`masonry` \| `rcc`) |
| Cover | 40 mm | `estimation.cover_mm` |

Every assumption actually used is listed in the **Assumptions** tab of the UI
and in the generated PDF, so an estimate is never silently guessed.

---

## Configuration

Everything is driven by `config.yaml` at the repo root — no hard-coded values
in the pipeline. The most useful knobs:

```yaml
pdf_processing:
  dpi: 300                  # render resolution
  max_render_dimension: 5200
  cv_mode: "auto"           # auto | always | off
  cv_max_dimension: 2200

scale:
  default: 100              # fallback when nothing is detected
  detect_from_text: true

estimation:
  wall_type: "masonry"
  steel_ratio_kg_per_m3: {slab: 80, beam: 110, column: 160, ...}

rates:
  market: "india_urban"
  currency: "INR"
  currency_symbol: "₹"

deployment:
  api_port: 8000
  upload_limit_mb: 80

storage:
  enabled: true
  max_upload_mb: 100       # R2 direct-upload cap

dataset:
  tile_size: 1024           # YOLO export tile size (0 = whole pages)
  tile_overlap: 128
  min_thickness_px: 4       # pad zero-width/height (single-line) boxes
  background_ratio: 0.1     # share of empty tiles kept as negatives
  split: {train: 70, val: 15, test: 15}   # applied per job
  require_consent: false    # true = export only opted-in drawings
  retention_days: 7         # used by --prune
```

---

## Accuracy and limitations

### Honest limitations

- **There is no trained object-detection model in this repository.** The YOLO
  path is wired end-to-end (training script, dataset YAML, inference CLI), but
  `models/yolo_weights/best.pt` and a labelled dataset are **not** included,
  so the YOLO branch is inactive by default. The take-off is carried by the
  vector-geometry engine and the reinforcement-schedule parser, which is more
  accurate on real CAD exports anyway. You can build a corpus from your own
  uploads — see [Using uploads as training data](#using-uploads-as-training-data).
- **OCR is not enabled.** Tesseract is not installed; scanned pages therefore
  rely on the OpenCV vision pass, which is considerably weaker than the vector
  path. Vector PDFs are strongly recommended.
- **Scale detection is the single biggest source of error.** If the drawing has
  no title block, no dimension lines and no scale bar, the fallback
  `scale.default` is used and the estimate will be wrong by the square of the
  scale error. Check the reported scale before trusting the numbers.
- **A multi-sheet set is summed sheet by sheet.** If a floor plan, a foundation
  plan and a roof framing plan all describe the same house, uploading all three
  counts it three times. Upload the single plan sheet you want priced, or read
  the per-sheet breakdown and add up only the sheets that apply. Elevations,
  sections, details and `NTS` sheets are skipped automatically.
- **Quantities are geometric, not a substitute for a bill of quantities.** The
  engine measures what is drawn. It does not know about openings, drips, laps,
  wastage, water tanks, staircases, or builder's openings.
- **Formwork** is derived from member surface areas, not from a bar-schedule
  count of shuttering panels.
- **A single plan sheet describes one floor.** Multi-storey buildings are
  estimated for the geometry present on the drawing; storey count is read from
  the notes and used for wall/masonry height, not to multiply the structure.

### Typical confidence

The engine reports a confidence score. Roughly:

| Confidence | Meaning |
|---|---|
| **High (≥ 70%)** | Scale was confirmed and a reinforcement schedule was found |
| **Medium (45–70%)** | Scale detected from a single source, or steel derived from ratios |
| **Low (< 45%)** | Scale fell back to the default, or the vision pass was used on a scan |

Always review the **Assumptions** and **Annotated drawings** tabs before
relying on a number.

---

## Project layout

```
Construction-AI-estimation-main/
├── main.py                    # CLI entry point
├── config.yaml                # single source of truth for every knob
├── requirements.txt
├── render.yaml                # Render Blueprint (deploy config)
├── Procfile                   # gunicorn start command
├── Dockerfile                 # production container image
├── .dockerignore              # keeps the build context small
├── .python-version            # pins Python 3.11.9
├── .gitattributes             # normalises line endings to LF
├── .env.example               # R2 / large-upload environment template
├── src/
│   ├── config.py              # config loading + path resolution
│   ├── pdf_processor.py       # PyMuPDF page parsing (vector + raster)
│   ├── blueprint/
│   │   ├── models.py          # Element / RebarItem / PageAnalysis dataclasses
│   │   ├── vector.py          # segment/rect extraction, paper-mm conversion
│   │   ├── scale.py           # scale detection + consolidation
│   │   ├── schedule.py        # BBS / reinforcement schedule parsing
│   │   ├── elements.py        # geometry → element classification
│   │   ├── cv_elements.py     # OpenCV fallback for scanned pages
│   │   └── detector.py        # hybrid orchestrator
│   ├── estimator.py           # BOQ maths
│   ├── rates.py               # legacy rate card + market multipliers
│   ├── pricing.py             # JSON rate-market pricing engine
│   ├── pricing_adapter.py     # bridges EstimateResult to market pricing
│   ├── fx.py                  # daily-cached display-currency conversion
│   ├── grade_map.json         # source grade -> UK/Gulf/US pricing grades
│   ├── rate_markets/          # JSON rate cards (uk_london, uae_dubai, schema)
│   ├── report.py              # CSV + PDF reports
│   ├── annotate.py            # drawing overlays
│   ├── dataset.py             # manifests, YOLO export, retention
│   ├── pipeline.py            # job orchestration
│   ├── deployment.py          # Flask API
│   ├── storage.py             # optional Cloudflare R2 presigned uploads
│   └── yolo_trainer.py        # optional YOLO training
├── tests/
│   └── test_pricing.py        # grade mapping, totals, units, FX, adapter
├── web/
│   ├── templates/index.html
│   └── static/{css,js}/
├── tools/
│   ├── selftest.py            # 24 end-to-end engine checks
│   ├── apitest.py             # API smoke tests
│   ├── dataset_test.py        # validates the exported YOLO corpus
│   └── make_sample_drawing.py # generates a known-answer A1 test drawing
├── data/                      # uploads, rendered pages, dataset (git-ignored)
└── output/                    # estimates and reports (git-ignored)
```

---

## Testing

```bash
python -m unittest discover -s tests -v  # pricing: grades, totals, units, FX, adapter
python tools/selftest.py    # engine: parsing, detection, quantities, totals
python tools/apitest.py     # HTTP API: upload, poll, result, downloads
python tools/dataset_test.py # exported YOLO corpus: labels, bounds, splits
```

`tools/dataset_test.py` is the guard rail for anything you might train on. It
re-derives every label row and fails on a malformed line, a class id outside
`names`, a normalised value outside `[0, 1]`, a box that escapes its frame, a
degenerate (zero-area) box, an image without a label file, a label without an
image, or a job that appears in more than one split.

`tools/selftest.py` builds a synthetic A1 drawing with a known layout (a 4 × 3
column grid, 6 rooms, 7 grid beams, and an 8-row reinforcement schedule) and
asserts the engine reproduces the hand-verified quantities:

| Quantity | Expected |
|---|---|
| Columns / slabs / walls / beams | 12 / 6 / 8 / 7 |
| Concrete | 36.05 m³ |
| Reinforcement | 2.574 t (4 diameter groups) |
| Formwork | 350.1 m² |
| Masonry | 49.68 m³ |

---

## Deployment (Render)

The repo ships with everything Render needs:

| File | Purpose |
|---|---|
| `render.yaml` | One-click Blueprint: build command, start command, health check, env vars |
| `Procfile` | `web: gunicorn src.deployment:app ...` for non-Blueprint deploys |
| `.python-version` | Pins Python 3.12 (Vercel supports 3.12+; Render overrides with `PYTHON_VERSION=3.11.9`) |
| `Dockerfile` | Optional container image (Render, Railway, Fly, any VPS) |
| `gunicorn` | Listing in `requirements.txt` (installs on Windows too, so local setup is unaffected) |

### 1. Push to GitHub

Render deploys from a Git repo:

```bash
git init
git add .
git commit -m "Construction AI Estimation v2.0.0"
git branch -M main
git remote add origin https://github.com/<you>/<repo>.git
git push -u origin main
```

### 2. Deploy

**Blueprint (recommended)** — Render Dashboard → **New → Blueprint** → pick the
repo. Render reads `render.yaml` and configures everything automatically,
including `healthCheckPath: /health`.

**Manual** — Render Dashboard → **New → Web Service** → pick the repo, then:

| Setting | Value |
|---|---|
| Runtime | Python 3 |
| Build command | `pip install --upgrade pip && pip install -r requirements.txt` |
| Start command | `gunicorn src.deployment:app --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT` |
| Health check path | `/health` |

No environment variables are required — `PORT` is injected by Render and read
by the app. To enable large uploads on Render too, add the R2 variables from
[Large uploads with Cloudflare R2](#large-uploads-with-cloudflare-r2).

### Vercel

The repo includes a `pyproject.toml` that points Vercel at the Flask instance:

```toml
[tool.vercel]
entrypoint = "src.deployment:app"
```

Vercel detects the Flask framework from `requirements.txt` / `pyproject.toml`,
installs the dependencies, and routes every request to that app. `vercel.json`
raises the function timeout to the Hobby maximum (300 s) and bundles
`config.yaml` plus the `web/` templates and static files.

When the `VERCEL` environment variable is present, the app automatically moves
its writable directories (`data/`, `output/`, `logs/`) under `/tmp` because the
deployed project folder is read-only.

Vercel's serverless limits still apply, so treat it as a demo host rather than
the production target:

| Limit | Consequence |
|---|---|
| 4.5 MB request body | Only affects the direct `/api/upload` fallback; use R2 for larger PDFs |
| 4.5 MB response body | Reports/pages are stored in R2 and downloaded via redirect when R2 is configured |
| 300 s function duration | Large multi-page sets time out mid-analysis (Pro: 800 s) |
| Ephemeral `/tmp` | Results and job state disappear when the instance is recycled |
| No shared memory | A later poll can hit a different instance and return 404; the inline response avoids this for R2 jobs |

With **Cloudflare R2** configured, the browser uploads the PDF directly to R2,
so the 4.5 MB request-body limit no longer applies and reports are downloaded
from R2 instead of through the function. See
[Large uploads with Cloudflare R2](#large-uploads-with-cloudflare-r2). Without
R2, the upload endpoint runs the job inline on Vercel (serverless freezes
background threads after the response) and returns the estimate with the upload
response. For real workloads use Render or the Docker image, which keep one
long-lived process and a persistent disk for the duration of the job.

### Docker

Prefer a container? The `Dockerfile` is a `python:3.11-slim` image that runs
as an unprivileged user (uid 10001), installs only `libgomp1` + `libglib2.0-0`
(the OpenCV/NumPy runtime deps), and serves with gunicorn:

```bash
docker build -t construction-ai .
docker run --rm -p 8000:8000 construction-ai
# http://127.0.0.1:8000
```

| Build arg / env | Default | Meaning |
|---|---|---|
| `PORT` | `8000` | Bind port; Render injects its own |
| `WEB_THREADS` | `8` | gunicorn `--threads` — raise this to scale |
| `WEB_TIMEOUT` | `120` | gunicorn worker timeout (seconds) |

`--workers` is **hard-locked to 1** inside the image. Setting an environment
variable cannot override it, because multi-worker state splitting would break
job polling (see below).

To use the image on Render, swap the `runtime: python` service in `render.yaml`
for the commented `runtime: docker` block at the bottom of that file.

> **Not built in this repo's CI.** No Docker daemon was available on the
> authoring machine, so the image is validated by static inspection only
> (instruction parsing, `COPY` sources, `CMD` expansion, health-check payload
> compilation). Run `docker build` once on your machine before trusting it in
> production.

### The `--workers 1` rule

Job state lives in memory (`_jobs` dict) and on the instance's local disk
(`output/estimates/<job_id>/`). Running **more than one worker would split that
state**, so a poll request could hit a worker that has never heard of the job.
Keep `--workers 1` and scale with `--threads` instead.

### Free-tier notes

- **Cold starts.** The free plan spins the instance down after ~15 minutes of
  inactivity; the next request takes ~30–60 s while the container boots.
- **Memory is the real limit.** The free plan has 512 MB. An 18-page A1 set
  rendered at the default 5200 px peaked at **594 MB** and was OOM-killed
  mid-job: the upload connection dropped, the page went blank and `health`
  stopped answering until the instance came back. `render.yaml` therefore sets
  `CAE_MAX_RENDER_DIMENSION=2400` and `CAE_DPI=144` on the free plan, which
  brings the same drawing to **387 MB**. That is still above the 2200 px the CV
  pass consumes, so analysis quality is unchanged — only the annotated overlay
  is softer. Raise them on a paid plan.
- **One job at a time.** `deployment.max_concurrent_jobs` (default 1) queues
  analyses instead of running them together, because two concurrent jobs
  multiply peak memory. A queued job reports *"Waiting for a free worker"*.
- **Ephemeral disk.** `data/` and `output/` are wiped on every deploy/restart,
  so in-flight and past jobs disappear — **including their manifests**. That
  means the live app cannot accumulate a training corpus: uploads are only
  exportable on a machine where the disk persists. Run the estimator locally
  for anything you plan to train on, and download the CSV/PDF while the result
  is on screen.
- **512 MB RAM.** Fine for single-sheet drawings. Very large multi-page PDFs
  may need a paid plan (raise `pdf_processing.cv_max_dimension` down /
  `max_render_dimension` down to reduce memory).
- **No trained model.** `yolo_available` is `false`; the vector + schedule
  engine handles the take-off. See [Honest limitations](#honest-limitations).

### Tuning without editing config.yaml

Any deployment can override the memory-relevant knobs with environment
variables, which take precedence over `config.yaml`:

| Variable | Config key | Free-plan value |
|---|---|---|
| `CAE_DPI` | `pdf_processing.dpi` | `144` |
| `CAE_MAX_RENDER_DIMENSION` | `pdf_processing.max_render_dimension` | `2400` |
| `CAE_MAX_PAGES` | `pdf_processing.max_pages` | — |
| `CAE_CV_MAX_DIMENSION` | `pdf_processing.cv_max_dimension` | — |
| `CAE_CV_MODE` | `pdf_processing.cv_mode` | — |
| `CAE_QUALITY` | `pdf_processing.quality` | — |
| `CAE_UPLOAD_LIMIT_MB` | `deployment.upload_limit_mb` | — |
| `CAE_MAX_CONCURRENT_JOBS` | `deployment.max_concurrent_jobs` | `1` |
| `CAE_STORAGE_ENABLED` | `storage.enabled` | `true` |
| `CAE_R2_BUCKET` | `storage.bucket` | — |
| `CAE_R2_ENDPOINT` | `storage.endpoint` | — |
| `CAE_R2_REGION` | `storage.region` | `auto` |
| `CAE_R2_PREFIX` | `storage.prefix` | `construction-ai` |
| `CAE_MAX_UPLOAD_MB` | `storage.max_upload_mb` | `100` |
| `CAE_R2_UPLOAD_TTL` | `storage.upload_url_ttl_seconds` | `3600` |
| `CAE_R2_DOWNLOAD_TTL` | `storage.download_url_ttl_seconds` | `3600` |

R2 credentials use their own names: `R2_ACCESS_KEY_ID` and
`R2_SECRET_ACCESS_KEY`. They are read directly by `src/storage.py` and are never
written to `config.yaml`.

`CAE_WRITABLE_ROOT` is a separate switch: it moves `data/`, `output/`,
`logs/` and the other writable directories under the given path. Vercel does
this automatically (`/tmp/construction-ai`) because the deployed project
folder is read-only.

Applied overrides are logged at startup
(`Config overridden by environment: CAE_DPI=144 -> pdf_processing.dpi`), so you
can confirm what the running instance actually used.

### Verify a deploy

```bash
curl https://<your-app>.onrender.com/health
# {"status":"ok","version":"2.0.0","yolo_available":false,...}
```

Then open the URL, drop in a PDF, and confirm the BOQ renders.

---

## License

MIT — see [LICENSE](LICENSE).
