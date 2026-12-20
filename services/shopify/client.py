import logging
import random
import threading
import time
from typing import Callable, Optional, TypeVar
from urllib.parse import urlparse

from pyactiveresource.connection import ClientError, ServerError, UnauthorizedAccess
import requests
import shopify

from config import (
    SHOPIFY_API_VERSION,
    SHOPIFY_CLIENT_ID,
    SHOPIFY_CLIENT_SECRET,
    SHOPIFY_SHOP_URL,
)

logger = logging.getLogger(__name__)


def get_shop_domain(shop_url: str) -> str:
    """Normalizes SHOPIFY_SHOP_URL into a bare shop domain."""
    parsed = urlparse(shop_url)
    if parsed.netloc:
        return parsed.netloc
    cleaned = shop_url.replace("https://", "").replace("http://", "")
    return cleaned.split("/")[0]


def fetch_shopify_access_token() -> str:
    """Fetches a short-lived Shopify Admin access token via client credentials."""
    if not SHOPIFY_CLIENT_ID or not SHOPIFY_CLIENT_SECRET:
        raise ValueError("SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET must be set.")

    shop_domain = get_shop_domain(SHOPIFY_SHOP_URL)
    token_url = f"https://{shop_domain}/admin/oauth/access_token"
    response = requests.post(
        token_url,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "grant_type": "client_credentials",
            "client_id": SHOPIFY_CLIENT_ID,
            "client_secret": SHOPIFY_CLIENT_SECRET,
        },
        timeout=20,
    )
    response.raise_for_status()
    token_payload = response.json()
    access_token = token_payload.get("access_token")
    if not access_token:
        raise ValueError(f"No access_token in Shopify response: {token_payload}")
    return access_token


_shopify_access_token = None
_shopify_token_lock = threading.Lock()


def get_shopify_access_token(force_refresh: bool = False) -> str:
    """Retrieves cached token or fetches a fresh one if not set or forced."""
    global _shopify_access_token
    with _shopify_token_lock:
        if force_refresh or not _shopify_access_token:
            _shopify_access_token = fetch_shopify_access_token()
        return _shopify_access_token


def activate_shopify_session(force_refresh: bool = False) -> None:
    """Activates the thread-local Shopify REST session using the cached or refreshed token."""
    access_token = get_shopify_access_token(force_refresh=force_refresh)
    session = shopify.Session(get_shop_domain(SHOPIFY_SHOP_URL), SHOPIFY_API_VERSION, access_token)
    shopify.ShopifyResource.activate_session(session)


def activate_shopify_session_with_fresh_token() -> None:
    """Fetches a fresh access token and activates Shopify session."""
    activate_shopify_session(force_refresh=True)


DEFAULT_CACHE_TTL_SECONDS = 900  # 15 minutes


class _TTLCache:
    """Simple thread-safe TTL cache backed by time.monotonic()."""

    def __init__(self, ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS):
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, object]] = {}

    def get(self, key: str):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if time.monotonic() >= expires_at:
                del self._entries[key]
                return None
            return value

    def set(self, key: str, value: object) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic() + self.ttl_seconds, value)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_metadata_cache = _TTLCache()


def clear_shopify_caches() -> None:
    """Clears cached Shopify metadata (locations, publications, metaobjects)."""
    _metadata_cache.clear()


SHOPIFY_MAX_RETRIES = 3
SHOPIFY_RETRY_BASE_DELAY_SECONDS = 0.5
SHOPIFY_RETRYABLE_STATUS_CODES = {429, 502, 503, 504}
_T = TypeVar("_T")


def _parse_retry_after(headers) -> Optional[float]:
    """Parses a numeric Retry-After header (seconds), returning None if missing or invalid."""
    if not headers:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    try:
        delay = float(str(raw).strip())
    except ValueError:
        return None
    return delay if delay >= 0 else None


def _compute_backoff_delay(
    attempt: int,
    retry_after: Optional[float] = None,
    base_delay: float = SHOPIFY_RETRY_BASE_DELAY_SECONDS,
) -> float:
    """Uses Retry-After when available, otherwise exponential backoff with jitter."""
    if retry_after is not None:
        return retry_after
    return base_delay * (2 ** attempt) + random.uniform(0, base_delay)


def _is_graphql_throttled(errors: object) -> bool:
    """Returns True when GraphQL top-level errors contain a THROTTLED code."""
    if not isinstance(errors, list):
        return False
    return any(
        isinstance(err, dict)
        and isinstance(err.get("extensions"), dict)
        and err["extensions"].get("code") == "THROTTLED"
        for err in errors
    )


def _get_pyactiveresource_status(exc: Exception) -> Optional[int]:
    """Extracts the HTTP status code from a pyactiveresource exception."""
    code = getattr(exc, "code", None)
    if code is None:
        response = getattr(exc, "response", None)
        if response is not None:
            code = getattr(response, "code", None)
            if code is None:
                code = getattr(response, "status", None)
    try:
        return int(code) if code is not None else None
    except (TypeError, ValueError):
        return None


def run_shopify_rest_with_retry(
    operation: Callable[[], _T],
    max_retries: int = SHOPIFY_MAX_RETRIES,
) -> _T:
    """Executes a shopifyapi REST callable with 401 token refresh and 429/5xx backoff retry."""
    auth_retried = False
    retry_attempt = 0

    while True:
        try:
            return operation()
        except UnauthorizedAccess:
            if auth_retried:
                raise
            logger.warning("Shopify REST returned 401 Unauthorized; refreshing token and retrying once.")
            auth_retried = True
            activate_shopify_session(force_refresh=True)
        except (ClientError, ServerError) as exc:
            status = _get_pyactiveresource_status(exc)
            if status in SHOPIFY_RETRYABLE_STATUS_CODES and retry_attempt < max_retries:
                headers = getattr(getattr(exc, "response", None), "headers", None)
                delay = _compute_backoff_delay(retry_attempt, _parse_retry_after(headers))
                logger.warning(
                    f"Shopify REST returned HTTP {status}; retrying in {delay:.2f}s "
                    f"(attempt {retry_attempt + 1}/{max_retries})."
                )
                time.sleep(delay)
                retry_attempt += 1
                continue
            raise


def run_graphql_query(
    query: str,
    variables: dict = None,
    timeout: int = 30,
    max_retries: int = SHOPIFY_MAX_RETRIES,
) -> dict:
    """Helper method to run a Shopify GraphQL API query or mutation.
    Handles access token injection, 401 refresh, 429/5xx/THROTTLED backoff retry, and error parsing.
    """
    access_token = get_shopify_access_token()
    shop_domain = get_shop_domain(SHOPIFY_SHOP_URL)
    graphql_url = f"https://{shop_domain}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"

    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": access_token,
    }
    payload = {
        "query": query,
    }
    if variables:
        payload["variables"] = variables

    auth_retried = False
    retry_attempt = 0

    while True:
        response = requests.post(graphql_url, headers=headers, json=payload, timeout=timeout)
        if response.status_code == 401 and not auth_retried:
            # Cached token likely expired (tokens last ~24h); refresh and retry once.
            auth_retried = True
            headers["X-Shopify-Access-Token"] = get_shopify_access_token(force_refresh=True)
            continue

        if response.status_code in SHOPIFY_RETRYABLE_STATUS_CODES and retry_attempt < max_retries:
            delay = _compute_backoff_delay(retry_attempt, _parse_retry_after(response.headers))
            logger.warning(
                f"Shopify GraphQL returned HTTP {response.status_code}; retrying in {delay:.2f}s "
                f"(attempt {retry_attempt + 1}/{max_retries})."
            )
            time.sleep(delay)
            retry_attempt += 1
            continue

        response.raise_for_status()
        result = response.json()

        errors = result.get("errors")
        if errors:
            if _is_graphql_throttled(errors) and retry_attempt < max_retries:
                delay = _compute_backoff_delay(retry_attempt, _parse_retry_after(response.headers))
                logger.warning(
                    f"Shopify GraphQL THROTTLED; retrying in {delay:.2f}s "
                    f"(attempt {retry_attempt + 1}/{max_retries})."
                )
                time.sleep(delay)
                retry_attempt += 1
                continue
            raise ValueError(f"Shopify GraphQL top-level errors: {errors}")

        return result


def paginate_products_graphql(query: str, variables: Optional[dict] = None):
    """Yields each page's `products.nodes` list across GraphQL cursor pagination."""
    cursor = None
    base_vars = dict(variables) if variables else {}
    while True:
        page_vars = {**base_vars, "cursor": cursor}
        payload = run_graphql_query(query, page_vars)
        products = payload.get("data", {}).get("products", {})
        yield products.get("nodes", [])
        page_info = products.get("pageInfo", {})
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
