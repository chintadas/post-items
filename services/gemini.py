import json
import logging
from pathlib import Path
from typing import List
import google.genai as genai
from google.genai import types
import config
from services.gcs import get_bucket

logger = logging.getLogger(__name__)

# Pin v1beta so "-latest" model aliases (e.g. gemini-flash-latest) work across google-genai versions.
client = genai.Client(
    api_key=config.GEMINI_API_KEY,
    http_options=types.HttpOptions(api_version="v1beta"),
)


def strip_json_fences(raw_text: str | None) -> str:
    """Strips optional markdown code fences around a JSON response."""
    return (raw_text or "").replace("```json", "").replace("```", "").strip()


def is_resource_exhausted_error(exc: BaseException) -> bool:
    """Returns True when an exception indicates Gemini 429 / RESOURCE_EXHAUSTED quota exhaustion."""
    msg = str(exc)
    return "429" in msg and "RESOURCE_EXHAUSTED" in msg


def load_default_prompt() -> str:
    """Loads the system prompt from prompt.txt as single source of truth."""
    prompt_path = Path(__file__).resolve().parent.parent / "prompt.txt"
    if not prompt_path.exists():
        raise FileNotFoundError(f"Required prompt file not found: {prompt_path}")
    prompt = prompt_path.read_text(encoding="utf-8").strip()
    if not prompt:
        raise ValueError(f"Required prompt file is empty: {prompt_path}")
    return prompt

DEFAULT_LISTING_PROMPT = load_default_prompt()


class InvalidLLMJsonError(ValueError):
    """Raised when the LLM fails to return a valid JSON object after retries."""

    def __init__(
        self,
        reason: str,
        raw_response: str,
        attempts: int,
        parse_error: json.JSONDecodeError | None = None,
    ):
        self.reason = reason
        self.raw_response = raw_response
        self.attempts = attempts
        self.parse_error = parse_error
        super().__init__(
            f"Gemini returned invalid JSON after {attempts} attempt(s) ({reason}). Safe to retry."
        )


def _image_mime_type(path: str) -> str:
    """Returns the image MIME type from a blob path extension."""
    return "image/png" if path.lower().endswith(".png") else "image/jpeg"


def _resolve_image_bytes(
    gcs_paths: List[str],
    image_bytes_by_path: dict[str, bytes] | None = None,
    bucket=None,
) -> dict[str, bytes]:
    """Returns {path: bytes} for gcs_paths, downloading only paths not already preloaded."""
    resolved = dict(image_bytes_by_path) if image_bytes_by_path else {}
    missing_paths = [path for path in gcs_paths if path not in resolved]
    if missing_paths:
        gcs_bucket = bucket or get_bucket()
        for path in missing_paths:
            resolved[path] = gcs_bucket.blob(path).download_as_bytes()
    return resolved


async def analyze_images_via_vlm(
    gcs_paths: List[str],
    prompt_override: str | None = None,
    max_retries: int = 2,
    image_bytes_by_path: dict[str, bytes] | None = None,
):
    """Sends GCS image paths to Gemini for structured listing data."""
    prompt = prompt_override.strip() if prompt_override else DEFAULT_LISTING_PROMPT
    resolved_bytes = _resolve_image_bytes(gcs_paths, image_bytes_by_path=image_bytes_by_path)

    # Construct parts for the model once so retries do not re-download images.
    contents = [prompt]
    for path in gcs_paths:
        contents.append(types.Part.from_bytes(mime_type=_image_mime_type(path), data=resolved_bytes[path]))
        logger.info(f"Added image for analysis: {path}")

    total_attempts = max_retries + 1
    gen_config = types.GenerateContentConfig(response_mime_type="application/json")

    for attempt in range(1, total_attempts + 1):
        response = client.models.generate_content(
            model=config.GEMINI_MODEL,
            contents=contents,
            config=gen_config,
        )
        raw_text = response.text or ""
        logger.info(f"Raw Gemini response (attempt {attempt}/{total_attempts}): {raw_text}")
        clean_json = strip_json_fences(raw_text)

        try:
            parsed = json.loads(clean_json)
        except json.JSONDecodeError as e:
            reason = f"{e.msg} at line {e.lineno}, col {e.colno}"
            if attempt < total_attempts:
                logger.warning(
                    f"Gemini returned invalid JSON on attempt {attempt}/{total_attempts} ({reason}). Retrying..."
                )
                continue
            logger.error(
                f"Gemini returned invalid JSON on final attempt {attempt}/{total_attempts} ({reason})."
            )
            raise InvalidLLMJsonError(
                reason=reason,
                raw_response=raw_text,
                attempts=total_attempts,
                parse_error=e,
            ) from e

        if not isinstance(parsed, dict):
            reason = f"expected JSON object, got {type(parsed).__name__}"
            if attempt < total_attempts:
                logger.warning(
                    f"Gemini returned invalid JSON on attempt {attempt}/{total_attempts} ({reason}). Retrying..."
                )
                continue
            logger.error(
                f"Gemini returned invalid JSON on final attempt {attempt}/{total_attempts} ({reason})."
            )
            raise InvalidLLMJsonError(
                reason=reason,
                raw_response=raw_text,
                attempts=total_attempts,
            )

        return parsed


ORDER_PROMPT = (
    "Classify each of the numbered images (in the order given, starting at 0) for an online clothing listing.\n"
    "For each image return a category and a view:\n"
    "- category: \"model\" (item worn by a real person, full or three-quarter body views; NOT a mannequin or dress form), "
    "\"mannequin\" (item worn on a mannequin/dress form), \"flat\" (item laid flat or hung, no person or mannequin, "
    "not a close-up), \"tag\" (close-up of a clothing tag, label, care label, or brand marking), or \"other\" "
    "(details, close-ups of the item on a model or mannequin, flaws, textures, anything else).\n"
    "- view: \"front\", \"side\", \"back\", or \"other\".\n"
    "Return JSON only, no prose: a list of objects like "
    "[{\"index\": 0, \"category\": \"mannequin\", \"view\": \"front\"}, ...] with one entry per image."
)

_VIEW_RANK = {"front": 0, "side": 1, "back": 2}


def order_image_paths(gcs_paths: List[str], classifications: list) -> List[str]:
    """Orders paths: model front/side/back, then mannequin front/side/back, then (only if there
    are no model or mannequin photos) flat front/back, then tags, then the rest.

    Sorting is stable, so original order is kept within each group.
    """
    info = {}
    for item in classifications:
        try:
            info[int(item["index"])] = (str(item.get("category", "")).lower(), str(item.get("view", "")).lower())
        except (KeyError, TypeError, ValueError):
            continue

    categories = {info.get(i, ("", ""))[0] for i in range(len(gcs_paths))}
    has_person_or_mannequin = bool(categories & {"model", "mannequin"})

    def key(i: int):
        category, view = info.get(i, ("other", "other"))
        if category == "model" and view in _VIEW_RANK:
            return (0, _VIEW_RANK[view], i)
        if category == "mannequin" and view in _VIEW_RANK:
            return (1, _VIEW_RANK[view], i)
        if category == "flat" and not has_person_or_mannequin and view in ("front", "back"):
            # Only front and back lead for flat photos (no sides).
            return (2, _VIEW_RANK[view], i)
        if category == "tag":
            return (3, 0, i)
        if category == "flat" and view == "side" and not has_person_or_mannequin:
            return (5, 0, i)
        return (4, 0, i)

    return [gcs_paths[i] for i in sorted(range(len(gcs_paths)), key=key)]


def classify_images(
    gcs_paths: List[str],
    prompt_override: str | None = None,
    bucket=None,
    image_bytes_by_path: dict[str, bytes] | None = None,
) -> list:
    """Sends the images to Gemini and returns [{index, category, view}, ...]. Raises on failure."""
    resolved_bytes = _resolve_image_bytes(
        gcs_paths,
        image_bytes_by_path=image_bytes_by_path,
        bucket=bucket,
    )
    contents = [prompt_override.strip() if prompt_override else ORDER_PROMPT]
    for i, path in enumerate(gcs_paths):
        contents.append(f"Image {i}:")
        contents.append(types.Part.from_bytes(mime_type=_image_mime_type(path), data=resolved_bytes[path]))
    response = client.models.generate_content(
        model=config.GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    clean_json = strip_json_fences(response.text)
    return json.loads(clean_json)


async def sort_images_for_posting(
    gcs_paths: List[str],
    image_bytes_by_path: dict[str, bytes] | None = None,
) -> List[str]:
    """Uses Gemini to classify images and returns them in posting order.

    Falls back to the original order if classification fails.
    """
    if len(gcs_paths) < 2:
        return list(gcs_paths)
    try:
        ordered = order_image_paths(
            gcs_paths,
            classify_images(gcs_paths, image_bytes_by_path=image_bytes_by_path),
        )
        logger.info(f"Image posting order: {ordered}")
        return ordered
    except Exception as e:
        if is_resource_exhausted_error(e):
            logger.error(
                f"Gemini quota exhausted (429 RESOURCE_EXHAUSTED) while classifying images; "
                f"using original order: {e}"
            )
        else:
            logger.warning(f"Failed to classify images for ordering, using original order: {e}")
        return list(gcs_paths)


