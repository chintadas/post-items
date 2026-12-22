"""Cloud Run Job entrypoint: processes all pending GCS folders, then exits.

Run locally with: python3 batch_runner.py
"""
import asyncio
import logging
import sys

from main import process_folders_in_background
from services.gcs import get_pending_folders

logger = logging.getLogger("batch_runner")


def main() -> int:
    # TODO: Handle SIGTERM (sent by Cloud Run when the job hits --task-timeout or is cancelled).
    # Set the batch stop_event so no new folders start, and send a Pushover alert such as
    # "⚠️ Batch job timed out, N folders still pending" so a timeout is never silent.
    # Note: a folder mid-processing at shutdown may leave a Shopify draft without being moved
    # to listed/, which would cause a duplicate draft on the next run.
    folders = get_pending_folders()
    if not folders:
        logger.info("No pending folders found. Exiting.")
        return 0

    logger.info(f"Batch job starting for {len(folders)} folder(s): {folders}")
    asyncio.run(process_folders_in_background(folders))
    logger.info("Batch job finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
