import io
import logging
import os
import threading
from typing import List
from datetime import timedelta
from PIL import Image, ImageOps
import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.cloud import storage
from config import GCS_BUCKET_NAME

logger = logging.getLogger(__name__)

_gcs_lock = threading.Lock()
_signing_lock = threading.Lock()
_storage_client = None
_signing_credentials = None
_buckets: dict[str, storage.Bucket] = {}

IAM_SIGNING_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png")
VIDEO_EXTENSIONS = (".mov", ".mp4")


def get_storage_client() -> storage.Client:
    """Lazily initializes and caches the GCS storage client."""
    global _storage_client
    with _gcs_lock:
        if _storage_client is None:
            _storage_client = storage.Client()
        return _storage_client


def get_bucket(bucket_name: str | None = None) -> storage.Bucket:
    """Lazily retrieves and caches a GCS bucket handle."""
    resolved_name = bucket_name or GCS_BUCKET_NAME
    with _gcs_lock:
        if resolved_name in _buckets:
            return _buckets[resolved_name]
    client = get_storage_client()
    with _gcs_lock:
        if resolved_name not in _buckets:
            _buckets[resolved_name] = client.bucket(resolved_name)
        return _buckets[resolved_name]


def ensure_image_size_limit(
    blob_name: str,
    max_megapixels: float = 19.5,
    image_data: bytes | None = None,
) -> None:
    """
    Cleans hidden metadata (including MPO formats), resizes if the image exceeds
    max_megapixels, and overwrites the blob in GCS. Downloads from GCS only when
    image_data is not supplied.
    """
    blob = get_bucket().blob(blob_name)
    if image_data is None:
        image_data = blob.download_as_bytes()
    
    with Image.open(io.BytesIO(image_data)) as img:
        # Apply any EXIF rotation physically to the pixels before stripping metadata
        img = ImageOps.exif_transpose(img)
        width, height = img.size
        megapixels = (width * height) / 1_000_000
        
        # Unconditionally create a brand new clean image to strip ALL hidden metadata/MPO layers
        clean_img = Image.new("RGB", img.size)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            clean_img.paste(img.convert("RGBA"), mask=img.convert("RGBA"))
        else:
            clean_img.paste(img)
            
        target_img = clean_img
        
        if megapixels > max_megapixels:
            scale_factor = (max_megapixels / megapixels) ** 0.5
            new_width = int(width * scale_factor)
            new_height = int(height * scale_factor)
            logger.info(f"Resizing {blob_name} from {width}x{height} ({megapixels:.1f}MP) to {new_width}x{new_height}")
            target_img = clean_img.resize((new_width, new_height), Image.Resampling.LANCZOS)
        else:
            logger.info(f"Cleaning metadata from {blob_name} to ensure pure JPEG")
            
        output_buffer = io.BytesIO()
        target_img.save(output_buffer, format="JPEG", quality=85)
        
        # Upload back to GCS
        blob.upload_from_string(output_buffer.getvalue(), content_type="image/jpeg")
        logger.info(f"Successfully cleaned and updated {blob_name} in GCS.")

def _get_iam_signing_credentials():
    """Lazily loads and caches cloud-platform-scoped credentials for IAM signBlob.

    Must be called while holding _signing_lock.
    """
    global _signing_credentials
    if _signing_credentials is None:
        _signing_credentials, _ = google.auth.default(scopes=IAM_SIGNING_SCOPES)
    return _signing_credentials


def get_signing_kwargs(credentials) -> dict:
    """Returns extra generate_signed_url kwargs for credentials without a local private key.

    Service account JSON keys (local dev) carry a signer, so the library signs natively and
    no kwargs are needed. On Cloud Run / GCE, metadata-server credentials have no private key,
    and storage.Client()._credentials is narrowed to devstorage.* scopes, which IAM
    SignBlob rejects with ACCESS_TOKEN_SCOPE_INSUFFICIENT. Use separate cloud-platform-scoped
    default credentials to sign via IAM signBlob (requires roles/iam.serviceAccountTokenCreator
    on the service account).
    """
    if credentials is None or getattr(credentials, "signer", None) is not None:
        return {}

    with _signing_lock:
        signing_creds = _get_iam_signing_credentials()
        email = getattr(signing_creds, "service_account_email", None)
        # Metadata-server credentials report "default" until refreshed.
        if not signing_creds.valid or not signing_creds.token or email in (None, "default"):
            signing_creds.refresh(GoogleAuthRequest())
            email = getattr(signing_creds, "service_account_email", None)
        token = signing_creds.token

    if not email or email == "default" or not token:
        # e.g. end-user ADC credentials; let the library raise its usual signing error.
        return {}
    return {"service_account_email": email, "access_token": token}


def generate_signed_url(blob_name: str, bust_cache: bool = False):
    """Generates a 15-minute temporary link for Shopify to fetch the image."""
    blob = get_bucket().blob(blob_name)
    kwargs = {
        "version": "v4",
        "expiration": timedelta(minutes=15),
        "method": "GET",
        **get_signing_kwargs(getattr(blob.client, "_credentials", None)),
    }
    if bust_cache:
        import time
        kwargs["query_parameters"] = {"_bust": str(int(time.time()))}
        
    return blob.generate_signed_url(**kwargs)
def get_media_paths_for_folder(folder_name: str) -> tuple[List[str], List[str]]:
    """Lists a folder once and returns (image_paths, video_paths)."""
    prefix = f"{folder_name}/"
    blobs = list(get_bucket().list_blobs(prefix=prefix))
    image_paths = [b.name for b in blobs if b.name.lower().endswith(IMAGE_EXTENSIONS)]
    video_paths = [b.name for b in blobs if b.name.lower().endswith(VIDEO_EXTENSIONS)]
    return image_paths, video_paths


def get_image_paths_for_folder(folder_name: str) -> List[str]:
    """Returns image blob paths for a given top-level folder."""
    image_paths, _ = get_media_paths_for_folder(folder_name)
    return image_paths


def get_video_paths_for_folder(folder_name: str) -> List[str]:
    """Returns video blob paths for a given top-level folder."""
    _, video_paths = get_media_paths_for_folder(folder_name)
    return video_paths


def download_images(blob_names: List[str], bucket=None) -> dict[str, bytes]:
    """Downloads each GCS image blob once and returns a {path: bytes} mapping."""
    gcs_bucket = bucket or get_bucket()
    return {path: gcs_bucket.blob(path).download_as_bytes() for path in blob_names}
def move_folder_to_listed(folder_name: str) -> None:
    """Moves all blobs under folder_name/ to listed/folder_name/."""
    gcs_bucket = get_bucket()
    source_prefix = f"{folder_name}/"
    destination_prefix = f"listed/{folder_name}/"
    blobs = list(gcs_bucket.list_blobs(prefix=source_prefix))

    for blob in blobs:
        destination_name = blob.name.replace(source_prefix, destination_prefix, 1)
        gcs_bucket.copy_blob(blob, gcs_bucket, destination_name)
        blob.delete()

def get_pending_folders() -> List[str]:
    """Returns top-level folders that are not already in listed/."""
    folder_names = set()
    blobs = get_bucket().list_blobs(delimiter="/")
    # We must consume the iterator to populate the prefixes attribute
    list(blobs)
    for prefix in blobs.prefixes:
        top_level = prefix.strip("/")
        if not top_level or top_level == "listed":
            continue
        folder_names.add(top_level)
    return sorted(folder_names)

