import asyncio
import logging
import threading

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel

from config import API_AUTH_KEY
from services.gcs import get_pending_folders
from services.gemini import InvalidLLMJsonError
from services.notifications import send_pushover
from services.listing_service import process_folder_listing, preview_folder_listing_data
from services.shopify import delete_archived_products, publish_unpublished_active_products

app = FastAPI(title="Snazzy Boutique Listing Agent")

class PromptExperimentRequest(BaseModel):
    folder_name: str
    prompt: str

is_processing = False

async def process_folders_in_background(folders: list[str]):
    global is_processing
    try:
        current_folders = folders
        stop_processing = False
        while current_folders and not stop_processing:
            total_folders = len(current_folders)
            for idx, folder_name in enumerate(current_folders, start=1):
                try:
                    await process_folder_listing(folder_name, item_index=idx, total_items=total_folders)
                except Exception as e:
                    error_msg = str(e)
                    logger.error(f"Error listing {folder_name}: {e}", exc_info=True)
                    try:
                        send_pushover(f"❌ Error listing {folder_name}: {error_msg}")
                    except Exception as pe:
                        logger.error(f"Failed to send pushover notification: {pe}", exc_info=True)
                    
                    if "429" in error_msg and "RESOURCE_EXHAUSTED" in error_msg:
                        logger.error("Resource exhausted (429) encountered. Stopping further folder processing.")
                        stop_processing = True
                        break
                finally:
                    logger.info(f"{idx}/{len(current_folders)} folder '{folder_name}' processed")
            if stop_processing:
                break
            current_folders = get_pending_folders()
    finally:
        is_processing = False

# --- API Endpoints ---

@app.post("/list-item/{folder_name}")
async def list_item(folder_name: str, x_api_key: str = Header(None)):
    # 1. Simple Auth Check
    if x_api_key != API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")
    try:
        result = await process_folder_listing(folder_name)
        return result

    except Exception as e:
        logger.error(f"Error listing {folder_name}: {e}", exc_info=True)
        error_msg = str(e)
        send_pushover(f"❌ Error listing {folder_name}: {error_msg}")
        return {"status": "error", "error_msg": error_msg}

@app.post("/list-all-items")
async def list_all_items(x_api_key: str = Header(None)):
    # 1. Simple Auth Check
    if x_api_key != API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")

    global is_processing
    if is_processing:
        return {
            "status": "already_running",
            "message": "A background task is already processing folders. Please try again later.",
            "processed": 0,
        }

    folders = get_pending_folders()
    logger.info(f"Found {len(folders)} folders to process")
    if not folders:
        return {"status": "success", "message": "No pending folders found.", "processed": 0}

    is_processing = True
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

@app.post("/preview-listing")
async def preview_listing(payload: PromptExperimentRequest, x_api_key: str = Header(None)):
    # 1. Simple Auth Check
    if x_api_key != API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")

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

@app.delete("/archived-items")
async def delete_archived_items(dry_run: bool = True, x_api_key: str = Header(None)):
    # 1. Simple Auth Check
    if x_api_key != API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")

    try:
        result = await asyncio.to_thread(delete_archived_products, dry_run)
        return {"status": "success", "dry_run": dry_run, **result}
    except Exception as e:
        logger.error(f"Error deleting archived items: {e}", exc_info=True)
        return {"status": "error", "error_msg": str(e)}

@app.post("/publish-unpublished-items")
async def publish_unpublished_items(dry_run: bool = True, x_api_key: str = Header(None)):
    # 1. Simple Auth Check
    if x_api_key != API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")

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

@app.post("/publish-cleanup")
async def publish_cleanup(dry_run: bool = True, x_api_key: str = Header(None)):
    # 1. Simple Auth Check
    if x_api_key != API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized")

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


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

