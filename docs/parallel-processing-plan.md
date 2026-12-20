# Parallel Folder Processing Implementation Plan

A phased plan to enable parallel folder processing in `/list-all-items` (starting with **2 threads**, with a path to **3**) while keeping the existing single-threaded pipeline reliable at every step.

Phases 1–3 keep execution strictly single-threaded while eliminating shared-state races, reducing Shopify API pressure, and adding rate-limit resilience. Phase 4 introduces the configurable worker pool behind `LISTING_MAX_WORKERS` (rolling out at `1`, then flipping to `2`).

> **Why threads instead of `asyncio.gather()`?**
> Although `process_folder_listing`, `analyze_images_via_vlm`, and `sort_images_for_posting` are `async def`, nearly all I/O and CPU work inside them is synchronous (`download_images`, `client.models.generate_content`, `requests.post`, Pillow resizing, `shopifyapi` REST calls, `move_folder_to_listed`). Additionally, `shopifyapi` stores session state in `threading.local()`, so each folder must execute end-to-end on a single worker thread via `ThreadPoolExecutor`.

## Progress Summary

| Phase | Title | Threads | Status | Goal |
| :--- | :--- | :---: | :---: | :--- |
| Phase 1 | Thread-Safety Foundations & Guardrails | 1 | Done | Fix shared-state races, add thread/folder logging, prevent duplicate/infinite folder processing |
| Phase 2 | Shopify Session Reuse & Static Lookup Caching | 1 | Done (unit-tested) | Reuse OAuth token and cache static Shopify/GCP metadata to cut per-folder API calls |
| Phase 3 | Rate-Limit & Transient-Error Resilience | 1 | Done | Backoff/retry on Shopify 429/`THROTTLED`/`401`/`5xx` and standardize Gemini `429` detection |
| Phase 4 | Configurable 2-Thread Batch Execution | 1 -> 2 | Done (default `1`, tested at `2`) | Parallelize `/list-all-items` behind `LISTING_MAX_WORKERS` with safe cancellation and rollback |
| Phase 5 | Scaling to 3 Threads & Cleanup *(Optional)* | 2 -> 3 | Not started | Test 3 workers, optionally migrate REST calls to GraphQL, harden server reload behavior |

---

## Phase 1: Thread-Safety Foundations & Guardrails *(1 thread, zero behavior change)*

**Goal:** Eliminate shared-state races, make logs traceable per thread/folder, and prevent duplicate or infinite folder processing—before any parallelism is enabled.

### Tasks

- [x] **Lock lazy GCS singletons** (`services/gcs.py`)
  - Add a module-level `_gcs_lock = threading.Lock()` protecting initialization of `_storage_client` and `_buckets[resolved_name]` in `get_storage_client()` / `get_bucket()`.
- [x] **Make logs thread- and folder-traceable** (`main.py`, `services/listing_service.py`)
  - Update the logging format in `main.py` to include `%(threadName)s`:
    `%(asctime)s [%(levelname)s] [%(threadName)s] %(name)s - %(message)s`
  - Include `folder_name` in key start, finish, and error log lines in `services/listing_service.py` so interleaved logs stay readable.
- [x] **Add process-wide folder coordination** (`main.py`)
  - Guard `is_processing` with a `threading.Lock()`.
  - Track `in_flight_folders: set[str]` protected by that lock so `/list-item/{folder_name}` and `/list-all-items` cannot process the same folder concurrently (return an `"already_processing"` response if already in flight).
  - Track `failed_folders: set[str]` per `/list-all-items` run and exclude them from subsequent `get_pending_folders()` passes inside the `while` loop so a permanently failing folder does not loop infinitely.

### Verification

- [x] Add unit tests for:
  - Concurrent `get_bucket()` initialization under `_gcs_lock`.
  - `/list-item/{folder_name}` rejection when that folder is already in flight.
  - Failed folders not being re-queued across `get_pending_folders()` passes in `/list-all-items`.
- [x] Run `pytest -v` and confirm a normal `/list-all-items` run behaves identically.

---

## Phase 2: Shopify Session Reuse & Static Lookup Caching *(1 thread, cuts API traffic)*

**Goal:** Cut per-folder Shopify API calls roughly in half and stop hitting Shopify's OAuth endpoint on every item. This speeds up the single-threaded pipeline immediately and creates headroom for 2–3 threads.

### Tasks

- [x] **Reuse the cached Shopify OAuth token for REST sessions** (`services/shopify/client.py`, `services/shopify/products.py`)
  - Add `activate_shopify_session(force_refresh: bool = False)` that calls `get_shopify_access_token(force_refresh=force_refresh)` and activates `shopify.ShopifyResource` on the calling thread.
  - Keep `activate_shopify_session_with_fresh_token()` as a thin wrapper calling `activate_shopify_session(force_refresh=True)` for backwards compatibility.
  - Update `create_draft_product()` in `services/shopify/products.py` to call `activate_shopify_session(force_refresh=False)`.
- [x] **Cache static Shopify store metadata with a thread-safe TTL (e.g., 15 minutes)** (`services/shopify/products.py`, `services/shopify/taxonomy.py`)
  - **Primary location GID** (`set_inventory_quantity()` in `services/shopify/products.py`): cache the first active location ID. *(Bonus: switch this lookup to GraphQL `locations(first: 1)` so it does not depend on `shopifyapi` REST state.)*
  - **Publications list** (`fetch_publications()` in `services/shopify/products.py`): cache with TTL plus an optional `use_cache: bool = True` parameter.
  - **Metaobject lists by type** (`resolve_metaobject_gid()` in `services/shopify/taxonomy.py`): cache the `nodes` list per `type_name` (`shopify--target-gender`, `shopify--size`, `shopify--shoe-size`) with TTL.
  - Provide a `clear_shopify_caches()` helper for clean test isolation.
- [x] **Reuse GCP credentials in the Google Sheets client** (`services/sheets.py`)
  - Cache `google.auth.default(scopes=SHEETS_READONLY_SCOPES)` credentials under a lock instead of re-initializing credentials on every item.
  - Keep each `AuthorizedSession` request thread-safe and keep reading live sheet values per item so manual SKU sheet edits take effect immediately.

### Verification

- [x] Add cache reset fixture in `tests/conftest.py` so existing Shopify tests remain isolated.
- [x] Add unit tests verifying cache hits, TTL expiry, and thread-safe concurrent access.
- [x] Run `pytest -v`.
- [ ] Smoke-test 2–3 real folders and confirm identical Shopify drafts, inventory, taxonomy, metafields, and sales channels.

---

## Phase 3: Rate-Limit & Transient-Error Resilience *(1 thread)*

**Goal:** Ensure concurrent throttling from Shopify or Gemini triggers clean backoff/retry instead of silently dropping product images or aborting half-built products.

### Tasks

- [x] **Add retry/backoff to Shopify GraphQL** (`services/shopify/client.py`)
  - Update `run_graphql_query()` to retry up to 3 times with exponential backoff + jitter (honoring `Retry-After` if present) on:
    - HTTP `429` and transient `502`, `503`, `504`.
    - GraphQL top-level errors where `extensions.code == "THROTTLED"`.
  - Keep the existing single-retry HTTP `401` token refresh.
- [x] **Add a thread-safe REST retry helper for `shopifyapi`** (`services/shopify/client.py`, `services/shopify/products.py`)
  - Add `run_shopify_rest_with_retry(operation)` catching:
    - `pyactiveresource.connection.UnauthorizedAccess` (`401`): refresh token once, re-activate session on the current thread, retry.
    - `pyactiveresource.connection.ClientError` with HTTP `429` or `ServerError` (`502`, `503`, `504`): sleep with backoff + jitter (respecting `Retry-After`) and retry.
  - Wrap `create_draft_product()` and `attach_product_image()` saves with `run_shopify_rest_with_retry()`.
- [x] **Standardize Gemini quota-exhausted detection** (`services/gemini.py`, `main.py`)
  - Extract a shared `is_resource_exhausted_error(exc: Exception) -> bool` helper so `429` / `RESOURCE_EXHAUSTED` detection is not duplicated.
  - Keep `sort_images_for_posting()` falling back to original image order on normal failures, while optionally surfacing/signaling quota exhaustion rather than silently hammering Gemini on subsequent folders.

### Verification

- [x] Add unit tests (with `time.sleep` patched) simulating HTTP `429`, GraphQL `THROTTLED`, `UnauthorizedAccess` (`401`), and `ServerError` (`503`) for both GraphQL and REST helpers, confirming retry recovery and bounded failure.
- [x] Run `pytest -v`.

---

## Phase 4: Configurable 2-Thread Batch Execution *(Ship at `1`, then flip to `2`)*

**Goal:** Enable parallel folder processing in `/list-all-items` with safe cancellation, monotonic progress reporting, and an instant rollback knob.

### Tasks

- [x] **Add worker-count config** (`config.py`, `README.md`)
  - Add `LISTING_MAX_WORKERS = max(1, min(int(os.getenv("LISTING_MAX_WORKERS", "1")), 4))`.
  - Start with default `1` during initial rollout, then set `LISTING_MAX_WORKERS=2` in `.env` (and optionally change the default to `2` once proven).
  - Document `LISTING_MAX_WORKERS` in `README.md`.
- [x] **Parallelize `process_folders_in_background()`** (`main.py`)
  - Replace the sequential `for` loop with `concurrent.futures.ThreadPoolExecutor(max_workers=config.LISTING_MAX_WORKERS, thread_name_prefix="listing-worker")`.
  - Run one complete folder lifecycle per worker thread via `asyncio.run(process_folder_listing(...))` so `shopifyapi` thread-local session state stays pinned to that thread.
  - Use a shared `stop_event = threading.Event()`:
    - Workers check `stop_event.is_set()` before starting a folder and exit early if triggered.
    - On Gemini `429 RESOURCE_EXHAUSTED` (via `is_resource_exhausted_error`), set `stop_event`, cancel unstarted futures (`future.cancel()`), and exit the outer `while` re-scan loop.
  - Use a lock-protected completion counter (`completed_count`) so Pushover messages report monotonic progress (`1/10`, `2/10`, ...) regardless of which folder finishes first.
  - Release each folder from `in_flight_folders` in a `finally` block; record failed folders in `failed_folders` so the next `get_pending_folders()` pass only picks up newly arrived folders.
- [x] **Update and expand tests** (`tests/test_api.py`)
  - Keep deterministic sequential assertions tested with `LISTING_MAX_WORKERS=1`.
  - Add parallel tests with `LISTING_MAX_WORKERS=2`:
    - Prove two folders execute concurrently (using `threading.Barrier(2)`).
    - Verify `stop_event` stops queued folders after `429 RESOURCE_EXHAUSTED` and does not re-call `get_pending_folders()`.
    - Verify failed folders are not endlessly retried while newly arrived folders still get picked up.

### Rollout Checklist

- [x] Deploy with `LISTING_MAX_WORKERS=1` and run a normal batch to confirm zero regressions.
- [x] Set `LISTING_MAX_WORKERS=2` and run a small test batch (4–6 folders, including one with a video if applicable).
- [x] Inspect results and logs for:
  - Shopify `429` / `THROTTLED` retry counts
  - Gemini `429` errors
  - Peak RAM usage and wall-clock speedup
  - Pushover progress alerts
  - Shopify Admin drafts (confirm all images attached in order and folders moved to `listed/`)

---

## Phase 5 *(Optional Follow-Up)*: Scaling to 3 Threads & Removing `shopifyapi` REST Quirks

Only proceed after 2 threads runs cleanly across multiple real batches.

### Tasks

- [ ] **Test `LISTING_MAX_WORKERS=3`** and compare throughput vs. Gemini TPM, Shopify throttling, and peak memory.
- [ ] **Migrate remaining REST writes to GraphQL** (`services/shopify/products.py`)
  - Migrate `create_draft_product()` and `attach_product_image()` from `shopifyapi` REST (`pyactiveresource`) to Shopify Admin GraphQL (`productCreate` + `productCreateMedia`).
  - Removes the last thread-local/global REST session quirks and consolidates all Shopify traffic onto `run_graphql_query()`.
- [x] **Disable Uvicorn auto-reload during production batches** (`main.py`)
  - Gate `reload=True` behind an env flag so saving a file cannot kill 2–3 in-flight daemon threads mid-listing.
