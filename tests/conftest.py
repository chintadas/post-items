from contextlib import ExitStack
import io
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
import pytest

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# Setup mock environment variables before importing main/config so validation succeeds.
os.environ["GCS_BUCKET_NAME"] = "test-bucket"
os.environ["SHOPIFY_SHOP_URL"] = "test-shop.myshopify.com"
os.environ["SHOPIFY_CLIENT_ID"] = "test-client-id"
os.environ["SHOPIFY_CLIENT_SECRET"] = "test-client-secret"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"
os.environ["API_AUTH_KEY"] = "super-secret-api-key"
os.environ["SKU_SPREADSHEET_ID"] = ""

from fastapi.testclient import TestClient  # noqa: E402
from main import app  # noqa: E402
from services.sku import SkuResolution  # noqa: E402


@pytest.fixture(scope="session")
def api_client() -> TestClient:
    return TestClient(app)


@pytest.fixture(scope="session")
def api_headers() -> dict[str, str]:
    return {"x-api-key": "super-secret-api-key"}


@pytest.fixture(scope="session")
def invalid_headers() -> dict[str, str]:
    return {"x-api-key": "wrong-key"}


@pytest.fixture
def sample_vlm_data() -> dict:
    return {
        "title": "Floral Maxi Dress Size L",
        "brand": "Reformation",
        "description": "A flowing floral dress",
        "size": "L",
        "measurements": "Length: 52 in",
        "material": "Viscose",
        "fit_and_features": "Relaxed fit",
        "style_notes": "Boho chic",
        "price": "80.00",
        "retail": "$248",
        "tags": ["floral", "boho"],
        "product_category": "Apparel & Accessories > Clothing > Dresses",
        "department": "Women",
    }


@pytest.fixture
def make_image_bytes():
    def _make_image_bytes(fmt: str = "JPEG") -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), color=(120, 40, 200)).save(buf, format=fmt)
        return buf.getvalue()

    return _make_image_bytes


@pytest.fixture
def listing_mocks(sample_vlm_data):
    """Patches all external dependencies of services.listing_service.process_folder_listing."""
    mock_product = MagicMock()
    mock_product.id = 999
    mock_product.save.return_value = True
    mock_product.variants = []

    with ExitStack() as stack:
        mocks = SimpleNamespace(
            get_media_paths=stack.enter_context(
                patch("services.listing_service.get_media_paths_for_folder", return_value=(["img1.jpg"], []))
            ),
            download_images=stack.enter_context(
                patch("services.listing_service.download_images", return_value={"img1.jpg": b"fake-jpeg"})
            ),
            analyze_images=stack.enter_context(
                patch(
                    "services.listing_service.analyze_images_via_vlm",
                    new_callable=AsyncMock,
                    return_value=dict(sample_vlm_data),
                )
            ),
            resolve_sku=stack.enter_context(
                patch(
                    "services.listing_service.resolve_sku_for_listing",
                    return_value=SkuResolution(sku=None, bag=None, status="skipped"),
                )
            ),
            update_category=stack.enter_context(
                patch("services.listing_service.update_product_category")
            ),
            set_metafields=stack.enter_context(
                patch("services.listing_service.set_category_metafields")
            ),
            set_inventory=stack.enter_context(
                patch("services.listing_service.set_inventory_quantity")
            ),
            update_customs=stack.enter_context(
                patch("services.listing_service.update_inventory_item_customs")
            ),
            product_cls=stack.enter_context(
                patch("services.listing_service.shopify.Product", return_value=mock_product)
            ),
            product=mock_product,
            variant_cls=stack.enter_context(
                patch("services.listing_service.shopify.Variant")
            ),
            image_cls=stack.enter_context(
                patch("services.listing_service.shopify.Image")
            ),
            shopify_session=stack.enter_context(
                patch("services.listing_service.activate_shopify_session_with_fresh_token")
            ),
            ensure_size=stack.enter_context(
                patch("services.listing_service.ensure_image_size_limit")
            ),
            signed_url=stack.enter_context(
                patch("services.listing_service.generate_signed_url", return_value="https://signed.example.com/img1.jpg")
            ),
            publish=stack.enter_context(
                patch("services.listing_service.publish_product_to_all_channels", return_value=1)
            ),
            move_folder=stack.enter_context(
                patch("services.listing_service.move_folder_to_listed")
            ),
            shop_domain=stack.enter_context(
                patch("services.listing_service.get_shop_domain", return_value="test-store.myshopify.com")
            ),
            pushover=stack.enter_context(
                patch("services.listing_service.send_pushover")
            ),
        )
        yield mocks
