# Snazzy Boutique Listing Agent

A FastAPI service that automates creating draft Shopify product listings from clothing and accessory photos and videos stored in Google Cloud Storage (GCS).

## Key Capabilities

- **Multimodal Listing Extraction:** Analyzes item photos using Google Gemini (`gemini-flash-latest`) to extract structured product data (title, HTML description, brand, size, flat-lay measurements, material, department, target gender, Shopify taxonomy category, styling tags, resale price, and retail price).
- **AI-Driven Image Ordering & Sanitization:** Classifies each photo (`model`, `mannequin`, `flat`, `tag`, `other`) and view (`front`, `side`, `back`) to upload images in optimal listing order, while applying EXIF rotation, stripping hidden metadata/MPO layers, and downscaling oversized images to `<= 19.5 MP`.
- **Optional Google Sheets SKU Resolution:** Looks up live bag-to-SKU mappings from a Google Sheet and uses a deterministic Gemini (`temperature=0`) text matcher to assign an exact bag SKU without cross-type fallbacks.
- **Shopify Admin REST & GraphQL (`2026-04`) Integration:** Creates `draft` products, sets variant inventory and customs origin (`US`), resolves Shopify taxonomy categories and standard/custom metafields, publishes to all sales channels, uploads `.mov` videos via staged uploads, and provides catalog cleanup endpoints.
- **Push Notifications:** Sends per-item draft notifications (with progress, SKU status, and Shopify Admin link) and error alerts via Pushover.

---

## Architecture

```mermaid
flowchart TD
    Client["HTTP Client / Trigger (Optional ngrok)"] -->|"x-api-key Auth"| API["FastAPI App (main.py)"]
    API --> Orch["Listing Orchestrator (services/listing_service.py)"]

    Orch -->|"1. List media / 7. Clean & sign / 10. Move to listed/"| GCS["Google Cloud Storage (services/gcs.py)"]
    Orch -->|"2. Extract JSON / 6. Sort images"| Gemini["Google Gemini (services/gemini.py)"]
    Orch -->|"3. Resolve Bag SKU (Optional)"| SKU["SKU Matcher (services/sku.py)"]
    SKU -->|"Read A:D"| Sheets["Google Sheets API (services/sheets.py)"]
    SKU -->|"Match Bag (temp=0)"| Gemini

    Orch -->|"4-5, 8-9. Product, Inventory, Taxonomy, Media, Publish"| Shopify["Shopify Admin REST & GraphQL 2026-04 (services/shopify.py)"]
    Orch -->|"Draft Notification"| Pushover["Pushover API (services/notifications.py)"]
    API -->|"Error Notification"| Pushover
```

### End-to-End Listing Pipeline

When `POST /list-item/{folder_name}` or `POST /list-all-items` processes a folder (`process_folder_listing` in `services/listing_service.py`), it executes the following steps:

1. **Discover Media in GCS:** Lists all `.jpg`, `.jpeg`, and `.png` images (plus optional `.mov` videos) under `<folder_name>/` in the configured GCS bucket. Raises an error if no images are found.
2. **Extract Structured Listing Data:** Sends the images and `prompt.txt` (with an inline fallback in `services/gemini.py`) to `gemini-flash-latest` with `response_mime_type="application/json"`. Invalid JSON responses are retried up to 2 times (3 total attempts) before raising `InvalidLLMJsonError`.
3. **Resolve SKU *(Optional)*:** If `SKU_SPREADSHEET_ID` is configured, reads columns `A:D` from Google Sheets and runs a `temperature=0` text-only Gemini call (`services/sku.py`) to match the item to an exact Bag code using strict no-cross-type fallback rules. Unmatched items or lookup failures are non-fatal and recorded in the SKU status.
4. **Create Draft Shopify Product:** Fetches/refreshes a Shopify Admin OAuth token (`client_credentials`) and creates a `draft` product via REST (`shopifyapi`) with:
   - Structured HTML `body_html` (description, size, measurements, material, fit & features, style notes, shipping notice, optional retail price, and optional `SKU:<sku>`).
   - `vendor` set to `brand` and `tags` combining the 5 AI styling tags with `Preloved`, `Source: Preloved`, and department tags (`<department>`, `Department: <department>`).
   - A `Size` option and single variant priced at `round(suggested_price - 0.01, 2)` with `inventory_management="shopify"` and optional `sku`.
5. **Set Inventory, Customs, Taxonomy & Metafields (GraphQL `2026-04`):**
   - Sets available inventory quantity to `1` at the first active location (`inventorySetQuantities`) and sets country of origin to `US` (`inventoryItemUpdate`).
   - Resolves the standardized Shopify taxonomy category (`taxonomy.categories` search across full breadcrumb -> leaf -> title, excluding `Baby`, `Children`, and `Maternity` categories) and updates `product.category`.
   - Sets standard taxonomy metafields (`shopify.target-gender`, and `shopify.size` or `shopify.shoe-size`—skipping size for `bag`/`handbag` categories) plus custom metafields (`custom.retail_price`, `custom.department`, `custom.source`).
6. **Classify & Sort Images:** When 2 or more images are present, Gemini classifies each image's category and view and sorts them in posting priority:
   1. `model` (`front`, `side`, `back`)
   2. `mannequin` (`front`, `side`, `back`)
   3. `flat` (`front`, `back` — only when no `model` or `mannequin` photos exist)
   4. `tag`
   5. `other` (with `flat` `side` placed after `other` when no `model` or `mannequin` photos exist)

   Falls back to the original image order if classification fails.
7. **Sanitize, Resize & Attach Images:** For each ordered image, applies EXIF orientation, strips all hidden metadata/MPO layers, downscales proportionally if over `19.5 MP`, overwrites the blob in GCS as a clean JPEG (`quality=85`), and attaches it sequentially to the Shopify product using a 15-minute V4 cache-busted signed URL.
8. **Publish to Sales Channels:** Publishes the product to all available Shopify publications via `publishablePublish`.
9. **Upload Videos *(Optional)*:** If `.mov` files exist in the folder, downloads them from GCS and uploads them to Shopify using the two-step staged upload flow (`stagedUploadsCreate` -> multipart `POST` -> `productCreateMedia`).
10. **Archive Folder & Notify:** Moves all blobs from `<folder_name>/` to `listed/<folder_name>/` in GCS and sends a Pushover notification containing the item counter, product title, SKU line, and Shopify Admin URL.

### Batch Processing Behavior (`/list-all-items`)

- Runs in a background daemon thread guarded by an in-process `is_processing` flag (returns `"already_running"` if triggered while active).
- Uses a `ThreadPoolExecutor` sized by `LISTING_MAX_WORKERS` (default `1`, clamped `1..4`) so each folder runs end-to-end on a single worker thread.
- Discovers all top-level GCS folders excluding `listed/`, skipping any folder already in flight or failed earlier in the same run.
- Re-checks `get_pending_folders()` after each pass so newly uploaded folders are picked up.
- Stops dispatching further folders immediately if Gemini returns a `429` `RESOURCE_EXHAUSTED` error and sends a Pushover alert on per-folder errors.

---

## Project Structure

```text
.
├── main.py                    # FastAPI app, x-api-key auth, endpoints, background batch runner
├── config.py                  # .env loading, Shopify API version (2026-04), required config validation
├── prompt.txt                 # Primary Gemini prompt for structured listing extraction
├── requirements.txt           # Python dependencies
├── startup.txt                # Quick-start operational notes
├── preview_prompt.py          # CLI to test prompts against /preview-listing & write description_preview.md
├── tests/                     # Pytest unit & endpoint test suite (conftest.py + per-module tests)
├── evals/
│   ├── eval_image_order.py    # Read-only CLI to evaluate Gemini image ordering against GCS folders
│   ├── expected.json          # Expected ordered filenames for image-ordering evals
│   └── folders.txt            # Folder list input for eval runs
└── services/
    ├── __init__.py
    ├── listing_service.py     # Single-folder listing and preview orchestration
    ├── formatting.py          # Shared HTML product description formatter
    ├── gcs.py                 # GCS folder listing, Pillow EXIF/MPO cleaning & resizing, signed URLs, archiving
    ├── gemini.py              # Gemini JSON extraction (with retry) & image classification/ordering
    ├── shopify/               # Shopify Admin REST & GraphQL package
    │   ├── __init__.py        # Public re-exports
    │   ├── client.py          # OAuth token cache, REST session, GraphQL client & pagination
    │   ├── products.py        # Product/media creation, inventory, customs, channel publishing
    │   ├── taxonomy.py        # Standardized product category & metaobject/metafield resolution
    │   └── maintenance.py     # Catalog cleanup (archived deletion, unpublished publishing)
    ├── sheets.py              # Google Sheets API v4 readonly client for SKU bag mappings
    ├── sku.py                 # Gemini bag-to-SKU matching & Pushover SKU formatting
    └── notifications.py       # Pushover notification sender
```

---

## Prerequisites

- **Python 3.10+** (uses PEP 604 `X | None` union type hints; developed with Python 3.13).
- **Google Cloud Project:**
  - A GCS bucket with one top-level folder per inventory item containing `.jpg`, `.jpeg`, or `.png` images (and optional `.mov` videos).
  - A **Service Account JSON key** (`GOOGLE_APPLICATION_CREDENTIALS`) with GCS object read/write/delete permissions (service account credentials are required to generate V4 signed URLs for Shopify image ingestion).
  - *(Optional, for SKU resolution)* Google Sheets API enabled on the GCP project, with the target SKU spreadsheet shared (read-only) with the service account email.
- **Google Gemini API Key** (`GEMINI_API_KEY`).
- **Shopify Custom App:**
  - Configured for Admin API version `2026-04` using OAuth `client_credentials` (`SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET`).
  - Admin API scopes for products, inventory, locations, publications, files/media, and metaobjects/taxonomy.
  - Standard Shopify taxonomy metaobjects activated in Shopify Admin (`shopify--target-gender`, `shopify--size`, `shopify--shoe-size`).
- **Optional:**
  - Pushover user key and API token (`PUSHOVER_USER_KEY`, `PUSHOVER_API_TOKEN`) for mobile notifications.
  - `ngrok` for exposing the local server over HTTPS.

---

## Installation & Configuration

### 1. Clone and Install Dependencies

```bash
git clone <your-repo-url>
cd post-items

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure Environment Variables

`config.py` loads variables from `.env` via `python-dotenv` and validates required settings at startup (`validate_required_config()`).

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `GCS_BUCKET_NAME` | Yes | — | Name of the GCS bucket containing item folders |
| `GOOGLE_APPLICATION_CREDENTIALS` | Yes | — | Path to the GCP service account JSON key file |
| `SHOPIFY_SHOP_URL` | Yes | — | Shopify store domain or URL (e.g., `your-store.myshopify.com`) |
| `SHOPIFY_CLIENT_ID` | Yes | — | Shopify custom app client ID for OAuth `client_credentials` |
| `SHOPIFY_CLIENT_SECRET` | Yes | — | Shopify custom app client secret |
| `GEMINI_API_KEY` | Yes | — | Google Gemini API key |
| `API_AUTH_KEY` | Yes | — | Shared secret checked against the `x-api-key` request header |
| `PUSHOVER_USER_KEY` | No | `None` | Pushover user key for draft and error notifications |
| `PUSHOVER_API_TOKEN` | No | `None` | Pushover application API token |
| `SKU_SPREADSHEET_ID` | No | `None` | Google Spreadsheet ID for live SKU lookup (skips SKU resolution if unset) |
| `SKU_SHEET_NAME` | No | `Sheet1` | Worksheet/tab name inside the SKU spreadsheet |
| `LISTING_MAX_WORKERS` | No | `1` | Worker threads for `/list-all-items` batch processing (clamped `1..4`; start at `1`, increase to `2` when ready) |
| `UVICORN_RELOAD` | No | `false` | Set to `true` during development to enable Uvicorn auto-reload; keep `false` during production batches |
| `CLOUD_RUN_PROJECT_ID` | No | `None` | GCP project of the batch Cloud Run Job (Cloud Run deployments only) |
| `CLOUD_RUN_REGION` | No | `None` | Region of the batch Cloud Run Job (e.g., `us-central1`) |
| `CLOUD_RUN_JOB_NAME` | No | `None` | When all three `CLOUD_RUN_*` vars are set, `/list-all-items` triggers this Cloud Run Job instead of a local background thread |

Create a `.env` file in the project root:

```dotenv
GCS_BUCKET_NAME=your-inventory-bucket
GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account-key.json
SHOPIFY_SHOP_URL=your-store.myshopify.com
SHOPIFY_CLIENT_ID=your-shopify-client-id
SHOPIFY_CLIENT_SECRET=your-shopify-client-secret
GEMINI_API_KEY=your-gemini-api-key
API_AUTH_KEY=choose-a-strong-api-key

# Optional: Pushover Notifications
PUSHOVER_USER_KEY=your-pushover-user-key
PUSHOVER_API_TOKEN=your-pushover-api-token

# Optional: Google Sheets SKU Resolution
SKU_SPREADSHEET_ID=your-google-spreadsheet-id
SKU_SHEET_NAME=Sheet1
```

### 3. Google Sheet Layout *(Optional SKU Resolution)*

`services/sheets.py` reads range `A:D` from `SKU_SHEET_NAME`. Include a header row containing `Bag` and `Number` (with the full SKU in the column immediately following `Number`). If the full SKU cell is empty, it falls back to `{Bag}-{Number}`.

---

## Running the Server

Start the FastAPI server locally with Uvicorn (binds to `0.0.0.0:8000`; auto-reload is off unless `UVICORN_RELOAD=true`):

```bash
python3 main.py
```

*(Optional on macOS)* Expose the local server over HTTPS via `ngrok` while preventing sleep:

```bash
caffeinate ngrok http 8000
```

### Running on Google Cloud Run

The same container image (`Dockerfile`) runs as both:
- a **Cloud Run Service** (`uvicorn main:app`) serving the API, and
- a **Cloud Run Job** (`python batch_runner.py`) that processes all pending folders and exits (supports 30–60+ minute batches).

With `CLOUD_RUN_PROJECT_ID`, `CLOUD_RUN_REGION`, and `CLOUD_RUN_JOB_NAME` set on the Service, `POST /list-all-items` returns `already_running` if a job execution is active, otherwise starts a new execution and returns immediately. On Cloud Run, GCS V4 signed URLs are signed via the IAM `signBlob` API (the runtime service account needs `roles/iam.serviceAccountTokenCreator` on itself), so no JSON key file is required.

---

## API Reference

All endpoints require the `x-api-key` header matching `API_AUTH_KEY`. Requests without a valid key receive `403 Forbidden` (`{"detail": "Unauthorized"}`).

| Method & Path | Description |
| :--- | :--- |
| `POST /list-item/{folder_name}` | Synchronously processes one GCS folder and creates a draft Shopify listing. |
| `POST /list-all-items` | Queues all pending top-level GCS folders (excluding `listed/`) in a background thread. |
| `POST /preview-listing` | Runs Gemini extraction and optional SKU resolution for a folder with a custom prompt without writing to Shopify or moving GCS files. |
| `DELETE /archived-items?dry_run=true` | Lists (`dry_run=true`) or deletes (`dry_run=false`) all Shopify products with `ARCHIVED` status. |
| `POST /publish-unpublished-items?dry_run=true` | Lists (`dry_run=true`) or publishes (`dry_run=false`) all `ACTIVE` products currently on zero sales channels to all channels. |
| `POST /publish-cleanup?dry_run=true` | Runs unpublished-product publishing and archived-product deletion in parallel. |

### Example Requests

**List a single folder:**

```bash
curl -X POST http://localhost:8000/list-item/item-123 \
  -H "x-api-key: your-api-key"
```

**Queue all pending folders:**

```bash
curl -X POST http://localhost:8000/list-all-items \
  -H "x-api-key: your-api-key"
```

**Preview a listing prompt (no Shopify mutation):**

```bash
curl -X POST http://localhost:8000/preview-listing \
  -H "x-api-key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"folder_name": "item-123", "prompt": "Analyze these clothing images..."}'
```

**Run publish + archived cleanup (dry run first, then execute):**

```bash
curl -X POST "http://localhost:8000/publish-cleanup?dry_run=true" \
  -H "x-api-key: your-api-key"

curl -X POST "http://localhost:8000/publish-cleanup?dry_run=false" \
  -H "x-api-key: your-api-key"
```

---

## Prompt Testing, Evals & Maintenance

### Previewing Prompts (`preview_prompt.py`)

Test changes to `prompt.txt` against a GCS folder (including folders already under `listed/`) without posting to Shopify. On success, it prints the JSON response and renders the product description HTML to `description_preview.md`.

```bash
python3 preview_prompt.py --folder "listed/item-123" --prompt-file prompt.txt
```

Supported flags:
- `--folder` *(required)*: GCS folder path/name to analyze.
- `--prompt` / `--prompt-file`: Inline prompt text or path to a prompt file (mutually exclusive; one required).
- `--url`: Preview endpoint URL (default: `http://localhost:8000/preview-listing`).
- `--api-key`: API key for `x-api-key` (defaults to `API_AUTH_KEY` from environment/`.env`).
- `--timeout`: HTTP timeout in seconds (default: `60`).
- `--minimal`: Print only `product_data` on successful responses.

### Evaluating Image Ordering (`evals/eval_image_order.py`)

Evaluates Gemini's image classification and posting-order logic read-only against GCS folders without modifying blobs or calling Shopify:

```bash
python3 evals/eval_image_order.py \
  --folders-file evals/folders.txt \
  --expected evals/expected.json \
  --output evals/results.json
```

Supported flags:
- `--folders`: One or more `gs://<bucket>/<prefix>` links or bare folder names.
- `--folders-file`: Text file with one folder per line (`#` comments supported).
- `--expected`: JSON file mapping folder -> expected ordered list of filenames.
- `--prompt-file`: Optional custom classification prompt file.
- `--output`: Write JSON evaluation results to a file.

### Re-Processing a Listed Item

Because completed folders are moved to `listed/<folder_name>/`, move the folder back to the bucket root and trigger `/list-item/<folder_name>`:

```bash
gcloud storage mv gs://<your-bucket>/listed/<folder_name> gs://<your-bucket>/<folder_name>
```

---

## Testing

Run the test suite with `pytest`:

```bash
pytest -v
```

> **Note:** GCS initialization is lazy, so `pytest` runs without requiring external GCP service account credentials (required environment variables are mocked in `tests/conftest.py`).
