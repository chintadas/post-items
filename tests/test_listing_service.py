import json
from unittest.mock import AsyncMock, MagicMock, patch
import pytest


@pytest.mark.anyio
async def test_process_folder_listing_pushover_message(listing_mocks):
    from services.listing_service import process_folder_listing

    listing_mocks.analyze_images.return_value = {
        "title": "Vintage Silk Blouse",
        "brand": "Gucci",
        "description": "A beautiful blouse",
        "size": "M",
        "measurements": "20x30",
        "material": "Silk",
        "fit_and_features": "Relaxed fit",
        "style_notes": "Chic",
        "price": "99.99",
        "tags": ["vintage", "silk"],
        "product_category": "Apparel",
    }

    await process_folder_listing("test_folder", item_index=3, total_items=10)

    listing_mocks.pushover.assert_called_once()
    msg = listing_mocks.pushover.call_args[0][0]
    assert "✅ 3/10 Published: Vintage Silk Blouse as a draft." in msg


@pytest.mark.anyio
async def test_process_folder_listing_department_and_source_tags(listing_mocks):
    from services.listing_service import process_folder_listing

    listing_mocks.create_draft_product.return_value = (1001, 456)

    listing_mocks.analyze_images.return_value = {
        "title": "Chic Top",
        "brand": "Zara",
        "description": "A chic top",
        "size": "S",
        "measurements": "18x24",
        "material": "Cotton",
        "fit_and_features": "Fitted",
        "style_notes": "Modern",
        "price": "49.99",
        "tags": ["trendy", "summer"],
        "product_category": "Apparel & Accessories > Clothing > Clothing Tops",
        "department": "Women",
    }

    await process_folder_listing("test_folder")

    # Check tags contain Preloved and Department
    tags = listing_mocks.create_draft_product.call_args.kwargs["tags"]
    assert "Preloved" in tags
    assert "Source: Preloved" in tags
    assert "Women" in tags
    assert "Department: Women" in tags

    # Check update_inventory_item_customs was called with "US"
    listing_mocks.update_customs.assert_called_once_with(456, "US")

    # Check set_category_metafields was called with department and source
    listing_mocks.set_metafields.assert_called_once()
    kwargs = listing_mocks.set_metafields.call_args[1]
    assert kwargs["department"] == "Women"
    assert kwargs["source"] == "Preloved"


@pytest.mark.anyio
async def test_process_folder_listing_sets_variant_sku_description_and_pushover(listing_mocks):
    from services.listing_service import process_folder_listing
    from services.sku import SkuResolution

    listing_mocks.create_draft_product.return_value = (777, None)
    listing_mocks.resolve_sku.return_value = SkuResolution(sku="DRS-L-XL-2", bag="DRS-L-XL", status="matched")

    res = await process_folder_listing("folder-dress")

    create_kwargs = listing_mocks.create_draft_product.call_args.kwargs
    assert create_kwargs["sku"] == "DRS-L-XL-2"
    assert create_kwargs["body_html"].endswith(
        "<div><strong>Retails for:</strong> $248</div>\n<div></div>\n<div>SKU:DRS-L-XL-2</div>"
    )
    push_msg = listing_mocks.pushover.call_args[0][0]
    assert "SKU: DRS-L-XL-2" in push_msg
    assert res["sku"] == "DRS-L-XL-2"
    assert res["sku_status"] == "matched"


@pytest.mark.anyio
async def test_process_folder_listing_unmatched_and_error_non_fatal(listing_mocks):
    from services.listing_service import process_folder_listing
    from services.sku import SkuResolution

    listing_mocks.create_draft_product.return_value = (888, None)

    # Case 1: Unmatched
    listing_mocks.resolve_sku.return_value = SkuResolution(
        sku=None, bag=None, status="unmatched", reason="No matching bag in spreadsheet"
    )
    unmatched_res = await process_folder_listing("folder-unmatched")
    assert listing_mocks.create_draft_product.call_args.kwargs["sku"] is None
    assert "SKU:" not in listing_mocks.create_draft_product.call_args.kwargs["body_html"]
    assert "⚠️ SKU: None (unmatched)" in listing_mocks.pushover.call_args[0][0]
    assert unmatched_res["sku"] is None
    assert unmatched_res["sku_status"] == "unmatched"

    # Case 2: Error
    listing_mocks.resolve_sku.return_value = SkuResolution(
        sku=None, bag=None, status="error", reason="Sheets API down"
    )
    err_res = await process_folder_listing("folder-error")
    assert listing_mocks.create_draft_product.call_args.kwargs["sku"] is None
    assert "SKU:" not in listing_mocks.create_draft_product.call_args.kwargs["body_html"]
    assert "⚠️ SKU: lookup failed (Sheets API down)" in listing_mocks.pushover.call_args[0][0]
    assert err_res["sku"] is None
    assert err_res["sku_status"] == "error"
    assert err_res["sku_reason"] == "Sheets API down"


@pytest.mark.anyio
@patch("services.listing_service.resolve_sku_for_listing")
@patch("services.listing_service.analyze_images_via_vlm", new_callable=AsyncMock)
@patch("services.listing_service.get_image_paths_for_folder", return_value=["img1.jpg"])
async def test_preview_folder_listing_data_and_body_html_include_sku(
    mock_images, mock_vlm, mock_resolve_sku, sample_vlm_data
):
    from preview_prompt import build_body_html
    from services.listing_service import preview_folder_listing_data
    from services.sku import SkuResolution

    mock_vlm.return_value = sample_vlm_data
    mock_resolve_sku.return_value = SkuResolution(sku="DRS-L-XL-2", bag="DRS-L-XL", status="matched")

    preview_res = await preview_folder_listing_data("folder-preview", "prompt text")
    assert preview_res["sku"] == "DRS-L-XL-2"
    assert preview_res["sku_status"] == "matched"

    html_with_sku = build_body_html(sample_vlm_data, sku=preview_res["sku"])
    assert html_with_sku.endswith(
        "<div><strong>Retails for:</strong> $248</div>\n<div></div>\n<div>SKU:DRS-L-XL-2</div>"
    )

    html_without_sku = build_body_html(sample_vlm_data, sku=None)
    assert "SKU:" not in html_without_sku


def test_send_pushover_skips_when_unconfigured(monkeypatch):
    import config
    from services.notifications import send_pushover

    monkeypatch.setattr(config, "PUSHOVER_API_TOKEN", None)
    monkeypatch.setattr(config, "PUSHOVER_USER_KEY", None)

    with patch("services.notifications.requests.post") as mock_post:
        send_pushover("hello")

    mock_post.assert_not_called()


def test_preview_build_body_html_matches_shared_formatter(sample_vlm_data):
    from preview_prompt import build_body_html
    from services.formatting import build_product_body_html

    assert build_body_html is build_product_body_html
    html_with_sku = build_body_html(sample_vlm_data, sku="DRS-L-XL-2")
    assert "<div><strong>Approximate Measurements:</strong></div><div>Length: 52 in</div>" in html_with_sku
    assert "<div class='usually-ships'>Usually ships within 24 hours.</div>" in html_with_sku
    assert "<div>SKU:DRS-L-XL-2</div>" in html_with_sku

    html_no_sku = build_body_html(sample_vlm_data, sku=None)
    assert "SKU:" not in html_no_sku


def test_get_media_paths_for_folder_lists_bucket_once():
    from services.gcs import get_media_paths_for_folder

    def _blob(name):
        b = MagicMock()
        b.name = name
        return b

    mock_bucket = MagicMock()
    mock_bucket.list_blobs.return_value = [
        _blob("folder-a/front.JPG"),
        _blob("folder-a/detail.png"),
        _blob("folder-a/clip.MOV"),
        _blob("folder-a/clip2.mp4"),
        _blob("folder-a/notes.txt"),
    ]

    with patch("services.gcs.get_bucket", return_value=mock_bucket):
        images, videos = get_media_paths_for_folder("folder-a")

    mock_bucket.list_blobs.assert_called_once_with(prefix="folder-a/")
    assert images == ["folder-a/front.JPG", "folder-a/detail.png"]
    assert videos == ["folder-a/clip.MOV", "folder-a/clip2.mp4"]


def test_ensure_image_size_limit_uses_provided_bytes_without_downloading(make_image_bytes):
    from services.gcs import ensure_image_size_limit

    png_bytes = make_image_bytes("PNG")
    mock_blob = MagicMock()
    mock_bucket = MagicMock()
    mock_bucket.blob.return_value = mock_blob

    with patch("services.gcs.get_bucket", return_value=mock_bucket):
        ensure_image_size_limit("folder-a/detail.png", image_data=png_bytes)

    mock_blob.download_as_bytes.assert_not_called()
    mock_blob.upload_from_string.assert_called_once()
    assert mock_blob.upload_from_string.call_args.kwargs["content_type"] == "image/jpeg"


@pytest.mark.anyio
@patch("services.listing_service.send_pushover")
@patch("services.listing_service.build_admin_product_url", return_value="https://admin.shopify.com/store/test-store/products/555")
@patch("services.listing_service.move_folder_to_listed")
@patch("services.listing_service.publish_product_to_all_channels", return_value=1)
@patch("services.listing_service.update_product_category")
@patch("services.listing_service.set_category_metafields")
@patch("services.listing_service.attach_product_image", return_value=True)
@patch("services.listing_service.create_draft_product", return_value=(555, None))
@patch("services.listing_service.resolve_sku_for_listing")
async def test_process_folder_listing_downloads_each_image_once(
    mock_resolve_sku, mock_create_draft, mock_attach_image, mock_metafields, mock_cat,
    mock_publish, mock_move, mock_admin_url, mock_pushover,
    sample_vlm_data, make_image_bytes,
):
    from services.listing_service import process_folder_listing
    from services.sku import SkuResolution

    paths = ["folder-single/img1.jpg", "folder-single/img2.png"]
    raw_bytes = {
        "folder-single/img1.jpg": make_image_bytes("JPEG"),
        "folder-single/img2.png": make_image_bytes("PNG"),
    }

    blobs_by_path = {}
    for path in paths:
        blob = MagicMock()
        blob.name = path
        blob.download_as_bytes.return_value = raw_bytes[path]
        blob.generate_signed_url.return_value = f"https://signed.example.com/{path}"
        blobs_by_path[path] = blob

    mock_bucket = MagicMock()
    mock_bucket.list_blobs.return_value = [blobs_by_path[p] for p in paths]
    mock_bucket.blob.side_effect = lambda p: blobs_by_path[p]

    mock_resolve_sku.return_value = SkuResolution(sku=None, bag=None, status="skipped")

    with patch("services.gcs.get_bucket", return_value=mock_bucket), \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_gen.side_effect = [
            MagicMock(text=json.dumps(sample_vlm_data)),
            MagicMock(text=json.dumps([
                {"index": 0, "category": "tag", "view": "other"},
                {"index": 1, "category": "model", "view": "front"},
            ])),
        ]
        res = await process_folder_listing("folder-single")

    assert res["status"] == "success"
    mock_bucket.list_blobs.assert_called_once_with(prefix="folder-single/")
    for path in paths:
        assert blobs_by_path[path].download_as_bytes.call_count == 1
        assert blobs_by_path[path].upload_from_string.call_count == 1
        assert blobs_by_path[path].generate_signed_url.call_count == 1


def test_get_bucket_initialization_is_thread_safe():
    import concurrent.futures
    import services.gcs as gcs_service

    orig_client = gcs_service._storage_client
    orig_buckets = gcs_service._buckets
    gcs_service._storage_client = None
    gcs_service._buckets = {}
    try:
        mock_bucket = MagicMock()
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket
        with patch("services.gcs.storage.Client", return_value=mock_client) as mock_client_cls:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                buckets = list(pool.map(lambda _: gcs_service.get_bucket("shared-bucket"), range(8)))

        assert all(b is mock_bucket for b in buckets)
        mock_client_cls.assert_called_once()
        mock_client.bucket.assert_called_once_with("shared-bucket")
    finally:
        gcs_service._storage_client = orig_client
        gcs_service._buckets = orig_buckets
