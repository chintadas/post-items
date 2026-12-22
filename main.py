import asyncio
import concurrent.futures
import logging
import secrets
import threading

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(threadName)s] %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Header
from pydantic import BaseModel

import config
from config import API_AUTH_KEY
from services.gcs import get_pending_folders
from services.cloud_run_jobs import has_active_job_execution, trigger_job_execution
from services.gemini import InvalidLLMJsonError, is_resource_exhausted_error
from services.notifications import send_pushover
from services.listing_service import process_folder_listing, preview_folder_listing_data
from services.shopify import delete_archived_products, publish_unpublished_active_products

app = FastAPI(title="Snazzy Boutique Listing Agent")

class PromptExperimentRequest(BaseModel):
    folder_name: str
    prompt: str

is_processing = False
_processing_lock = threading.Lock()
_job_trigger_lock = threading.Lock()
in_flight_folders: set[str] = set()


def _try_acquire_folder(folder_name: str) -> bool:
    """Marks a folder as in flight if not already being processed."""
    with _processing_lock:
        if folder_name in in_flight_folders:
            return False
        in_flight_folders.add(folder_name)
        return True


def _release_folder(folder_name: str) -> None:
    """Removes a folder from the in-flight set."""
    with _processing_lock:
        in_flight_folders.discard(folder_name)


async def process_folders_in_background(folders: list[str]):
    global is_processing
    failed_folders: set[str] = set()
    failed_lock = threading.Lock()
    stop_event = threading.Event()
    max_workers = max(1, config.LISTING_MAX_WORKERS)

    def _run_one_folder(
        folder_name: str,
        idx: int,
        total_folders: int,
        completed_counter: list[int],
    ) -> None:
        if stop_event.is_set():
            logger.info(
                f"Skipping folder '{folder_name}' ({idx}/{total_folders}): stopping due to earlier quota exhaustion."
            )
            return
        if not _try_acquire_folder(folder_name):
            logger.info(
                f"Skipping folder '{folder_name}' ({idx}/{total_folders}): already being processed."
            )
            return
        try:
            asyncio.run(process_folder_listing(folder_name, item_index=idx, total_items=total_folders))
        except Exception as e:
            with failed_lock:
                failed_folders.add(folder_name)
            error_msg = str(e)
            if is_resource_exhausted_error(e):
                logger.error("Resource exhausted (429) encountered. Stopping further folder processing.")
                stop_event.set()
            logger.error(f"Error listing {folder_name}: {e}", exc_info=True)
            try:
                send_pushover(f"❌ Error listing {folder_name}: {error_msg}")
            except Exception as pe:
                logger.error(f"Failed to send pushover notification: {pe}", exc_info=True)
        finally:
            _release_folder(folder_name)
            with failed_lock:
                completed_counter[0] += 1
                completed = completed_counter[0]
            logger.info(f"{completed}/{total_folders} folder '{folder_name}' processed")

    try:
        current_folders = folders
        while current_folders and not stop_event.is_set():
            total_folders = len(current_folders)
            completed_counter = [0]
            logger.info(
                f"Processing batch of {total_folders} folder(s) with max_workers={max_workers}."
            )
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="listing-worker",
            ) as executor:
                futures = [
                    executor.submit(_run_one_folder, folder_name, idx, total_folders, completed_counter)
                    for idx, folder_name in enumerate(current_folders, start=1)
                ]
                for future in concurrent.futures.as_completed(futures):
                    if not future.cancelled():
                        future.result()
                    if stop_event.is_set():
                        for pending in futures:
                            pending.cancel()
            if stop_event.is_set():
                break
            with failed_lock:
                excluded = set(failed_folders)
            current_folders = [f for f in get_pending_folders() if f not in excluded]
    finally:
        with _processing_lock:
            is_processing = False

# --- API Endpoints ---

def _trigger_batch_job() -> dict:
    """Starts the Cloud Run batch Job unless one is already active. Serialized so rapid
    repeat taps from the iOS Shortcut cannot start two executions."""
    project_id = config.CLOUD_RUN_PROJECT_ID
    region = config.CLOUD_RUN_REGION
    job_name = config.CLOUD_RUN_JOB_NAME
    with _job_trigger_lock:
        try:
            if has_active_job_execution(project_id, region, job_name):
                return {
                    "status": "already_running",
                    "message": "A batch job is already running. Please try again later.",
                    "processed": 0,
                }

            folders = get_pending_folders()
            logger.info(f"Found {len(folders)} folders to process")
            if not folders:
                return {"status": "success", "message": "No pending folders found.", "processed": 0}

            execution_name = trigger_job_execution(project_id, region, job_name)
        except Exception as e:
            logger.error(f"Error triggering batch job '{job_name}': {e}", exc_info=True)
            send_pushover(f"❌ Error starting batch job: {e}")
            return {"status": "error", "error_msg": str(e), "processed": 0}

    return {
        "status": "success",
        "message": f"Successfully queued up {len(folders)} folders for processing",
        "processed": len(folders),
        "execution": execution_name,
    }

def verify_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Validates the shared x-api-key header against configured API_AUTH_KEY."""
    if x_api_key is None or not API_AUTH_KEY or not secrets.compare_digest(x_api_key, API_AUTH_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized")


api_router = APIRouter(dependencies=[Depends(verify_api_key)])


@api_router.post("/list-item/{folder_name}")
async def list_item(folder_name: str):
    if not _try_acquire_folder(folder_name):
        return {
            "status": "already_processing",
            "message": f"Folder '{folder_name}' is already being processed.",
        }
    try:
        result = await process_folder_listing(folder_name)
        return result

    except Exception as e:
        logger.error(f"Error listing {folder_name}: {e}", exc_info=True)
        error_msg = str(e)
        send_pushover(f"❌ Error listing {folder_name}: {error_msg}")
        return {"status": "error", "error_msg": error_msg}
    finally:
        _release_folder(folder_name)

@api_router.post("/list-all-items")
async def list_all_items():
    if config.cloud_run_job_mode_enabled():
        return await asyncio.to_thread(_trigger_batch_job)

    global is_processing
    with _processing_lock:
        if is_processing:
            return {
                "status": "already_running",
                "message": "A background task is already processing folders. Please try again later.",
                "processed": 0,
            }
        is_processing = True

    try:
        folders = get_pending_folders()
    except Exception:
        with _processing_lock:
            is_processing = False
        raise

    logger.info(f"Found {len(folders)} folders to process")
    if not folders:
        with _processing_lock:
            is_processing = False
        return {"status": "success", "message": "No pending folders found.", "processed": 0}

    thread = threading.Thread(
        target=lambda: asyncio.run(process_folders_in_background(folders)),
        daemon=True,
    )
    thread.start()

    return {
        "status": "success",
        "message": f"Successfully queued up {len(folders)} folders for processing",
        "processed": len(folders),
    }

@api_router.post("/preview-listing")
async def preview_listing(payload: PromptExperimentRequest):
    try:
        return await preview_folder_listing_data(
            folder_name=payload.folder_name,
            prompt=payload.prompt,
        )
    except Exception as e:
        logger.error(f"Error previewing folder {payload.folder_name}: {e}", exc_info=True)
        if isinstance(e, InvalidLLMJsonError):
            return {"status": "error", "error_msg": str(e), "raw_response": e.raw_response}
        return {"status": "error", "error_msg": str(e)}

@api_router.delete("/archived-items")
async def delete_archived_items(dry_run: bool = True):
    try:
        result = await asyncio.to_thread(delete_archived_products, dry_run)
        return {"status": "success", "dry_run": dry_run, **result}
    except Exception as e:
        logger.error(f"Error deleting archived items: {e}", exc_info=True)
        return {"status": "error", "error_msg": str(e)}

@api_router.post("/publish-unpublished-items")
async def publish_unpublished_items(dry_run: bool = True):
    try:
        result = await asyncio.to_thread(publish_unpublished_active_products, dry_run)
        return {"status": "success", "dry_run": dry_run, **result}
    except Exception as e:
        logger.error(f"Error publishing unpublished items: {e}", exc_info=True)
        return {"status": "error", "error_msg": str(e)}

def _format_action_outcome(
    action_name: str,
    result: object,
    count_key: str,
    past_verb: str,
    dry_run: bool,
) -> tuple[dict, str]:
    """Formats a single parallel Shopify action result into a payload dict and summary fragment."""
    if isinstance(result, BaseException):
        logger.error(f"Error during {action_name} in publish-cleanup: {result}", exc_info=result)
        return {"status": "error", "error_msg": str(result)}, f"{action_name} failed: {result}"

    failed = result.get("failed") or []
    action_status = "partial_error" if failed else "success"
    summary = (
        f"would {action_name} {result.get('found', 0)}"
        if dry_run
        else f"{result.get(count_key, 0)} {past_verb}"
    )
    if failed:
        summary = f"{summary} ({len(failed)} failed)"

    return {"status": action_status, **result}, summary

@api_router.post("/publish-cleanup")
async def publish_cleanup(dry_run: bool = True):
    publish_res, delete_res = await asyncio.gather(
        asyncio.to_thread(publish_unpublished_active_products, dry_run),
        asyncio.to_thread(delete_archived_products, dry_run),
        return_exceptions=True,
    )

    publish_payload, publish_summary = _format_action_outcome(
        "publish", publish_res, "published", "published", dry_run
    )
    delete_payload, delete_summary = _format_action_outcome(
        "delete", delete_res, "deleted", "deleted", dry_run
    )

    statuses = {publish_payload["status"], delete_payload["status"]}
    if statuses == {"success"}:
        overall_status = "success"
    elif statuses == {"error"}:
        overall_status = "error"
    else:
        overall_status = "partial_error"

    return {
        "status": overall_status,
        "dry_run": dry_run,
        "message": f"{publish_summary}, {delete_summary}",
        "publish": publish_payload,
        "delete": delete_payload,
    }


app.include_router(api_router)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=config.UVICORN_RELOAD)

