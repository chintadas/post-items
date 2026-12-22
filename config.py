import os
from dotenv import load_dotenv

load_dotenv()

GCS_BUCKET_NAME = os.getenv("GCS_BUCKET_NAME")
SHOPIFY_SHOP_URL = os.getenv("SHOPIFY_SHOP_URL")
SHOPIFY_CLIENT_ID = os.getenv("SHOPIFY_CLIENT_ID")
SHOPIFY_CLIENT_SECRET = os.getenv("SHOPIFY_CLIENT_SECRET")
SHOPIFY_API_VERSION = "2026-04"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
PUSHOVER_USER_KEY = os.getenv("PUSHOVER_USER_KEY")
PUSHOVER_API_TOKEN = os.getenv("PUSHOVER_API_TOKEN")
API_AUTH_KEY = os.getenv("API_AUTH_KEY")
SKU_SPREADSHEET_ID = os.getenv("SKU_SPREADSHEET_ID")
SKU_SHEET_NAME = os.getenv("SKU_SHEET_NAME", "Sheet1")
LISTING_MAX_WORKERS = max(1, min(int(os.getenv("LISTING_MAX_WORKERS", "1")), 4))
UVICORN_RELOAD = os.getenv("UVICORN_RELOAD", "false").lower() == "true"

# Optional: when all three are set, /list-all-items triggers this Cloud Run Job
# instead of running the batch in a local background thread.
CLOUD_RUN_PROJECT_ID = os.getenv("CLOUD_RUN_PROJECT_ID")
CLOUD_RUN_REGION = os.getenv("CLOUD_RUN_REGION")
CLOUD_RUN_JOB_NAME = os.getenv("CLOUD_RUN_JOB_NAME")


def cloud_run_job_mode_enabled() -> bool:
    """Returns True when /list-all-items should delegate batches to a Cloud Run Job."""
    return bool(CLOUD_RUN_PROJECT_ID and CLOUD_RUN_REGION and CLOUD_RUN_JOB_NAME)

def validate_required_config() -> None:
    """Fail fast with a clear message when required config is missing."""
    required_config = {
        "GCS_BUCKET_NAME": GCS_BUCKET_NAME,
        "SHOPIFY_SHOP_URL": SHOPIFY_SHOP_URL,
        "SHOPIFY_CLIENT_ID": SHOPIFY_CLIENT_ID,
        "SHOPIFY_CLIENT_SECRET": SHOPIFY_CLIENT_SECRET,
        "GEMINI_API_KEY": GEMINI_API_KEY,
        "API_AUTH_KEY": API_AUTH_KEY,
    }
    missing = [key for key, value in required_config.items() if not value]
    if missing:
        raise RuntimeError(
            "Missing required environment variables: "
            + ", ".join(missing)
            + ". Set them in your .env or shell before starting the app."
        )

validate_required_config()
