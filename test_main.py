import os
import pytest
from unittest.mock import patch, AsyncMock, MagicMock

# 1. Setup mock environment variables so config.py's validation succeeds
os.environ["GCS_BUCKET_NAME"] = "test-bucket"
os.environ["SHOPIFY_SHOP_URL"] = "test-shop.myshopify.com"
os.environ["SHOPIFY_CLIENT_ID"] = "test-client-id"
os.environ["SHOPIFY_CLIENT_SECRET"] = "test-client-secret"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"
os.environ["API_AUTH_KEY"] = "super-secret-api-key"
os.environ["SKU_SPREADSHEET_ID"] = ""

# Now import the app and TestClient
from fastapi.testclient import TestClient
from main import app

client = TestClient(app)
API_HEADERS = {"x-api-key": "super-secret-api-key"}
INVALID_HEADERS = {"x-api-key": "wrong-key"}


# --- Tests for /list-item/{folder_name} ---

@patch("main.process_folder_listing", new_callable=AsyncMock)
def test_list_item_success(mock_process):
    mock_process.return_value = {"status": "success", "product_id": 12345}
    
    response = client.post("/list-item/folder-abc", headers=API_HEADERS)
    
    assert response.status_code == 200
    assert response.json() == {"status": "success", "product_id": 12345}
    mock_process.assert_called_once_with("folder-abc")


def test_list_item_unauthorized():
    response = client.post("/list-item/folder-abc", headers=INVALID_HEADERS)
    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}


@patch("main.send_pushover")
@patch("main.process_folder_listing", new_callable=AsyncMock)
def test_list_item_error(mock_process, mock_pushover):
    mock_process.side_effect = Exception("Shopify API Error")
    
    response = client.post("/list-item/folder-abc", headers=API_HEADERS)
    
    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert "Shopify API Error" in response.json()["error_msg"]
    mock_pushover.assert_called_once_with("❌ Error listing folder-abc: Shopify API Error")


# --- Tests for /list-all-items ---

@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_success(mock_get_folders, mock_process):
    mock_get_folders.side_effect = [["folder1", "folder2"], []]
    # Make folder1 succeed and folder2 fail
    mock_process.side_effect = [
        {"status": "success", "product_id": 111},
        Exception("Failed to upload folder2")
    ]
    
    with patch("main.send_pushover") as mock_pushover:
        response = client.post("/list-all-items", headers=API_HEADERS)
        
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["processed"] == 2
        assert data["message"] == "Successfully queued up 2 folders for processing"
        
        # TestClient runs background tasks synchronously before returning response in tests
        assert mock_process.call_count == 2
        mock_process.assert_any_call("folder1", item_index=1, total_items=2)
        mock_process.assert_any_call("folder2", item_index=2, total_items=2)
        mock_pushover.assert_called_once_with("❌ Error listing folder2: Failed to upload folder2")


@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_stops_on_resource_exhausted(mock_get_folders, mock_process):
    mock_get_folders.side_effect = [["folder1", "folder2"], ["folder3"]]
    mock_process.side_effect = [
        Exception("429 RESOURCE_EXHAUSTED: Quota exceeded"),
        {"status": "success", "product_id": 222}
    ]

    with patch("main.send_pushover") as mock_pushover:
        response = client.post("/list-all-items", headers=API_HEADERS)

        assert response.status_code == 200
        # Should stop immediately after folder1 error and not process folder2 or check pending folders again
        assert mock_process.call_count == 1
        mock_process.assert_called_once_with("folder1", item_index=1, total_items=2)
        mock_pushover.assert_called_once_with("❌ Error listing folder1: 429 RESOURCE_EXHAUSTED: Quota exceeded")


@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_processes_newly_arrived_folders(mock_get_folders, mock_process):
    # Initial request finds folder1. After folder1 is processed, another check finds folder2. Then no new folders.
    mock_get_folders.side_effect = [["folder1"], ["folder2"], []]
    mock_process.return_value = {"status": "success", "product_id": 100}

    response = client.post("/list-all-items", headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["processed"] == 1  # Initial queued count

    assert mock_process.call_count == 2
    mock_process.assert_any_call("folder1", item_index=1, total_items=1)
    mock_process.assert_any_call("folder2", item_index=1, total_items=1)


@patch("main.get_pending_folders")
def test_list_all_items_no_folders(mock_get_folders):
    mock_get_folders.return_value = []
    
    response = client.post("/list-all-items", headers=API_HEADERS)
    
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["processed"] == 0
    assert "No pending folders found." in data["message"]


def test_list_all_items_unauthorized():
    response = client.post("/list-all-items", headers=INVALID_HEADERS)
    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}


def test_list_all_items_already_processing():
    import main
    main.is_processing = True
    try:
        response = client.post("/list-all-items", headers=API_HEADERS)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "already_running"
        assert "already processing folders" in data["message"]
    finally:
        main.is_processing = False


# --- Tests for /preview-listing ---

@patch("main.preview_folder_listing_data", new_callable=AsyncMock)
def test_preview_listing_success(mock_preview):
    mock_preview.return_value = {"title": "Preview Product", "price": 19.99}
    
    payload = {
        "folder_name": "folder-preview",
        "prompt": "Write a funny description"
    }
    response = client.post("/preview-listing", json=payload, headers=API_HEADERS)
    
    assert response.status_code == 200
    assert response.json() == {"title": "Preview Product", "price": 19.99}
    mock_preview.assert_called_once_with(folder_name="folder-preview", prompt="Write a funny description")


def test_preview_listing_unauthorized():
    payload = {
        "folder_name": "folder-preview",
        "prompt": "Write a funny description"
    }
    response = client.post("/preview-listing", json=payload, headers=INVALID_HEADERS)
    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}


@patch("main.preview_folder_listing_data", new_callable=AsyncMock)
def test_preview_listing_error(mock_preview):
    mock_preview.side_effect = Exception("Gemini API Quota Exceeded")
    
    payload = {
        "folder_name": "folder-preview",
        "prompt": "Write a funny description"
    }
    response = client.post("/preview-listing", json=payload, headers=API_HEADERS)
    
    assert response.status_code == 200
    assert response.json() == {"status": "error", "error_msg": "Gemini API Quota Exceeded"}


# --- Tests for DELETE /archived-items ---

@patch("main.delete_archived_products")
def test_delete_archived_items_defaults_to_dry_run(mock_delete):
    mock_delete.return_value = {"found": 1, "deleted": 0, "failed": [], "would_delete": [{"id": "gid://shopify/Product/1", "title": "Old"}]}

    response = client.delete("/archived-items", headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["dry_run"] is True
    assert data["found"] == 1
    mock_delete.assert_called_once_with(True)


@patch("main.delete_archived_products")
def test_delete_archived_items_real_run(mock_delete):
    mock_delete.return_value = {"found": 2, "deleted": 2, "failed": []}

    response = client.delete("/archived-items?dry_run=false", headers=API_HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "success", "dry_run": False, "found": 2, "deleted": 2, "failed": []}
    mock_delete.assert_called_once_with(False)


@patch("main.delete_archived_products")
def test_delete_archived_items_unauthorized(mock_delete):
    response = client.delete("/archived-items?dry_run=false", headers=INVALID_HEADERS)

    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}
    mock_delete.assert_not_called()


@patch("main.delete_archived_products")
def test_delete_archived_items_error(mock_delete):
    mock_delete.side_effect = Exception("Shopify down")

    response = client.delete("/archived-items", headers=API_HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "error", "error_msg": "Shopify down"}


def _archived_page(nodes, has_next=False, cursor=None):
    return {"data": {"products": {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}}}


@patch("services.shopify.run_graphql_query")
def test_delete_archived_products_dry_run_does_not_delete(mock_gql):
    from services.shopify import delete_archived_products
    mock_gql.return_value = _archived_page([{"id": "gid://shopify/Product/1", "title": "A", "status": "ARCHIVED"}])

    result = delete_archived_products(dry_run=True)

    assert result["found"] == 1
    assert result["deleted"] == 0
    assert result["would_delete"] == [{"id": "gid://shopify/Product/1", "title": "A"}]
    assert mock_gql.call_count == 1  # only the list query, no delete mutation


@patch("services.shopify.run_graphql_query")
def test_delete_archived_products_paginates_and_deletes(mock_gql):
    from services.shopify import delete_archived_products
    mock_gql.side_effect = [
        _archived_page([{"id": "gid://shopify/Product/1", "title": "A", "status": "ARCHIVED"}], True, "c1"),
        _archived_page([{"id": "gid://shopify/Product/2", "title": "B", "status": "ARCHIVED"}]),
        {"data": {"productDelete": {"deletedProductId": "gid://shopify/Product/1", "userErrors": []}}},
        {"data": {"productDelete": {"deletedProductId": "gid://shopify/Product/2", "userErrors": []}}},
    ]

    result = delete_archived_products(dry_run=False)

    assert result == {"found": 2, "deleted": 2, "failed": []}
    assert mock_gql.call_args_list[1].args[1] == {"cursor": "c1"}
    assert mock_gql.call_args_list[2].args[1] == {"input": {"id": "gid://shopify/Product/1"}}


@patch("services.shopify.run_graphql_query")
def test_delete_archived_products_skips_non_archived_and_reports_failures(mock_gql):
    from services.shopify import delete_archived_products
    mock_gql.side_effect = [
        _archived_page([
            {"id": "gid://shopify/Product/1", "title": "A", "status": "ARCHIVED"},
            {"id": "gid://shopify/Product/2", "title": "B", "status": "ACTIVE"},
            {"id": "gid://shopify/Product/3", "title": "C", "status": "ARCHIVED"},
        ]),
        {"data": {"productDelete": {"deletedProductId": None, "userErrors": [{"field": ["id"], "message": "nope"}]}}},
        {"data": {"productDelete": {"deletedProductId": "gid://shopify/Product/3", "userErrors": []}}},
    ]

    result = delete_archived_products(dry_run=False)

    assert result["found"] == 2
    assert result["deleted"] == 1
    assert len(result["failed"]) == 1
    assert result["failed"][0]["id"] == "gid://shopify/Product/1"


# --- Tests for POST /publish-unpublished-items ---

@patch("main.publish_unpublished_active_products")
def test_publish_unpublished_items_defaults_to_dry_run(mock_publish):
    mock_publish.return_value = {"found": 1, "published": 0, "failed": [], "would_publish": [{"id": "gid://shopify/Product/1", "title": "A"}]}

    response = client.post("/publish-unpublished-items", headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["dry_run"] is True
    assert data["found"] == 1
    mock_publish.assert_called_once_with(True)


@patch("main.publish_unpublished_active_products")
def test_publish_unpublished_items_real_run(mock_publish):
    mock_publish.return_value = {"found": 2, "published": 2, "failed": []}

    response = client.post("/publish-unpublished-items?dry_run=false", headers=API_HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "success", "dry_run": False, "found": 2, "published": 2, "failed": []}
    mock_publish.assert_called_once_with(False)


@patch("main.publish_unpublished_active_products")
def test_publish_unpublished_items_unauthorized(mock_publish):
    response = client.post("/publish-unpublished-items?dry_run=false", headers=INVALID_HEADERS)

    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}
    mock_publish.assert_not_called()


@patch("main.publish_unpublished_active_products")
def test_publish_unpublished_items_error(mock_publish):
    mock_publish.side_effect = Exception("Shopify down")

    response = client.post("/publish-unpublished-items", headers=API_HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "error", "error_msg": "Shopify down"}


# --- Tests for POST /publish-cleanup ---

@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_defaults_to_dry_run(mock_publish, mock_delete):
    mock_publish.return_value = {"found": 5, "published": 0, "failed": [], "would_publish": []}
    mock_delete.return_value = {"found": 3, "deleted": 0, "failed": [], "would_delete": []}

    response = client.post("/publish-cleanup", headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data == {
        "status": "success",
        "dry_run": True,
        "message": "would publish 5, would delete 3",
        "publish": {"status": "success", "found": 5, "published": 0, "failed": [], "would_publish": []},
        "delete": {"status": "success", "found": 3, "deleted": 0, "failed": [], "would_delete": []},
    }
    mock_publish.assert_called_once_with(True)
    mock_delete.assert_called_once_with(True)


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_real_run_success(mock_publish, mock_delete):
    mock_publish.return_value = {"found": 5, "published": 5, "failed": []}
    mock_delete.return_value = {"found": 3, "deleted": 3, "failed": []}

    response = client.post("/publish-cleanup?dry_run=false", headers=API_HEADERS)

    assert response.status_code == 200
    assert response.json() == {
        "status": "success",
        "dry_run": False,
        "message": "5 published, 3 deleted",
        "publish": {"status": "success", "found": 5, "published": 5, "failed": []},
        "delete": {"status": "success", "found": 3, "deleted": 3, "failed": []},
    }
    mock_publish.assert_called_once_with(False)
    mock_delete.assert_called_once_with(False)


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_runs_in_parallel(mock_publish, mock_delete):
    import threading
    barrier = threading.Barrier(2, timeout=2.0)

    def run_publish(dry_run):
        barrier.wait()
        return {"found": 1, "published": 1, "failed": []}

    def run_delete(dry_run):
        barrier.wait()
        return {"found": 2, "deleted": 2, "failed": []}

    mock_publish.side_effect = run_publish
    mock_delete.side_effect = run_delete

    response = client.post("/publish-cleanup?dry_run=false", headers=API_HEADERS)

    assert response.status_code == 200
    assert response.json()["message"] == "1 published, 2 deleted"


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_unauthorized(mock_publish, mock_delete):
    response = client.post("/publish-cleanup?dry_run=false", headers=INVALID_HEADERS)

    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}
    mock_publish.assert_not_called()
    mock_delete.assert_not_called()


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_partial_item_failure(mock_publish, mock_delete):
    mock_publish.return_value = {"found": 5, "published": 5, "failed": []}
    mock_delete.return_value = {
        "found": 3,
        "deleted": 2,
        "failed": [{"id": "gid://shopify/Product/9", "title": "Old", "error": "locked"}],
    }

    response = client.post("/publish-cleanup?dry_run=false", headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "partial_error"
    assert data["message"] == "5 published, 2 deleted (1 failed)"
    assert data["publish"]["status"] == "success"
    assert data["delete"]["status"] == "partial_error"


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_one_action_exception(mock_publish, mock_delete):
    mock_publish.return_value = {"found": 5, "published": 5, "failed": []}
    mock_delete.side_effect = Exception("Shopify down")

    response = client.post("/publish-cleanup?dry_run=false", headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "partial_error"
    assert data["message"] == "5 published, delete failed: Shopify down"
    assert data["publish"] == {"status": "success", "found": 5, "published": 5, "failed": []}
    assert data["delete"] == {"status": "error", "error_msg": "Shopify down"}


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_both_actions_exception(mock_publish, mock_delete):
    mock_publish.side_effect = Exception("Auth failed")
    mock_delete.side_effect = Exception("Shopify down")

    response = client.post("/publish-cleanup?dry_run=false", headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"
    assert data["message"] == "publish failed: Auth failed, delete failed: Shopify down"
    assert data["publish"] == {"status": "error", "error_msg": "Auth failed"}
    assert data["delete"] == {"status": "error", "error_msg": "Shopify down"}


def test_get_shopify_access_token_is_thread_safe():
    import concurrent.futures
    import services.shopify as shopify_svc

    shopify_svc._shopify_access_token = None
    with patch("services.shopify.fetch_shopify_access_token", return_value="tok-123") as mock_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            tokens = list(pool.map(lambda _: shopify_svc.get_shopify_access_token(), range(4)))

    assert tokens == ["tok-123"] * 4
    mock_fetch.assert_called_once()


PUBLICATIONS = [
    {"id": "gid://shopify/Publication/10", "name": "Online Store"},
    {"id": "gid://shopify/Publication/20", "name": "Point of Sale"},
]


def _product(num, title="P", status="ACTIVE", pub0=False, pub1=False):
    return {"id": f"gid://shopify/Product/{num}", "title": title, "status": status, "pub0": pub0, "pub1": pub1}


@patch("services.shopify.publish_product_to_all_channels")
@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=PUBLICATIONS)
def test_publish_unpublished_active_products_dry_run(mock_pubs, mock_gql, mock_publish):
    from services.shopify import publish_unpublished_active_products
    mock_gql.return_value = _archived_page([_product(1, "A")])

    result = publish_unpublished_active_products(dry_run=True)

    assert result["found"] == 1
    assert result["published"] == 0
    assert result["would_publish"] == [{"id": "gid://shopify/Product/1", "title": "A"}]
    mock_publish.assert_not_called()
    # Searches for active, unpublished products and asks about every publication
    variables = mock_gql.call_args.args[1]
    assert variables["search"] == "status:active published_status:unpublished"
    query = mock_gql.call_args.args[0]
    assert 'publishedOnPublication(publicationId: "gid://shopify/Publication/10")' in query
    assert 'publishedOnPublication(publicationId: "gid://shopify/Publication/20")' in query


@patch("services.shopify.publish_product_to_all_channels")
@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=PUBLICATIONS)
def test_publish_unpublished_active_products_skips_products_on_any_channel_or_not_active(mock_pubs, mock_gql, mock_publish):
    from services.shopify import publish_unpublished_active_products
    mock_gql.return_value = _archived_page([
        _product(1, "none"),
        _product(2, "on POS", pub1=True),
        _product(3, "on store", pub0=True),
        _product(4, "draft", status="DRAFT"),
    ])

    result = publish_unpublished_active_products(dry_run=True)

    assert result["found"] == 1
    assert result["would_publish"] == [{"id": "gid://shopify/Product/1", "title": "none"}]


@patch("services.shopify.publish_product_to_all_channels")
@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=PUBLICATIONS)
def test_publish_unpublished_active_products_paginates_and_publishes(mock_pubs, mock_gql, mock_publish):
    from services.shopify import publish_unpublished_active_products
    mock_gql.side_effect = [
        _archived_page([_product(1, "A")], True, "c1"),
        _archived_page([_product(2, "B")]),
    ]

    result = publish_unpublished_active_products(dry_run=False)

    assert result == {"found": 2, "published": 2, "failed": []}
    assert mock_gql.call_args_list[1].args[1]["cursor"] == "c1"
    mock_pubs.assert_called_once()  # publications fetched once, not per product
    expected_ids = ["gid://shopify/Publication/10", "gid://shopify/Publication/20"]
    assert [c.args for c in mock_publish.call_args_list] == [(1, expected_ids), (2, expected_ids)]


@patch("services.shopify.publish_product_to_all_channels")
@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=PUBLICATIONS)
def test_publish_unpublished_active_products_reports_failures(mock_pubs, mock_gql, mock_publish):
    from services.shopify import publish_unpublished_active_products
    mock_gql.return_value = _archived_page([_product(1, "A"), _product(2, "B")])
    mock_publish.side_effect = [ValueError("boom"), 2]

    result = publish_unpublished_active_products(dry_run=False)

    assert result["found"] == 2
    assert result["published"] == 1
    assert len(result["failed"]) == 1
    assert result["failed"][0]["id"] == "gid://shopify/Product/1"
    assert "boom" in result["failed"][0]["error"]


@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=[])
def test_publish_unpublished_active_products_no_publications(mock_pubs, mock_gql):
    from services.shopify import publish_unpublished_active_products

    result = publish_unpublished_active_products(dry_run=False)

    assert result == {"found": 0, "published": 0, "failed": [], "would_publish": []}
    mock_gql.assert_not_called()


@patch("services.shopify.run_graphql_query")
def test_publish_product_to_all_channels_uses_provided_publication_ids(mock_gql):
    from services.shopify import publish_product_to_all_channels
    mock_gql.return_value = {"data": {"publishablePublish": {"userErrors": []}}}

    count = publish_product_to_all_channels(5, ["gid://shopify/Publication/10"])

    assert count == 1
    assert mock_gql.call_count == 1  # only the publish mutation, no publications query
    assert mock_gql.call_args.args[1] == {
        "id": "gid://shopify/Product/5",
        "input": [{"publicationId": "gid://shopify/Publication/10"}],
    }


@patch("services.shopify.run_graphql_query")
def test_publish_product_to_all_channels_fetches_publications_by_default(mock_gql):
    from services.shopify import publish_product_to_all_channels
    mock_gql.side_effect = [
        {"data": {"publications": {"nodes": PUBLICATIONS}}},
        {"data": {"publishablePublish": {"userErrors": []}}},
    ]

    count = publish_product_to_all_channels(5)

    assert count == 2
    assert mock_gql.call_count == 2


@pytest.mark.anyio
@patch("services.listing_service.send_pushover")
@patch("services.listing_service.get_shop_domain", return_value="test-store.myshopify.com")
@patch("services.listing_service.move_folder_to_listed")
@patch("services.listing_service.publish_product_to_all_channels", return_value=1)
@patch("services.listing_service.generate_signed_url", return_value="https://signed.example.com/img1.jpg")
@patch("services.listing_service.ensure_image_size_limit")
@patch("services.listing_service.activate_shopify_session_with_fresh_token")
@patch("services.listing_service.shopify.Image")
@patch("services.listing_service.shopify.Variant")
@patch("services.listing_service.shopify.Product")
@patch("services.listing_service.analyze_images_via_vlm", new_callable=AsyncMock)
@patch("services.listing_service.download_images", return_value={"img1.jpg": b"fake-jpeg"})
@patch("services.listing_service.get_media_paths_for_folder", return_value=(["img1.jpg"], []))
async def test_process_folder_listing_pushover_message(
    mock_media, mock_download, mock_vlm, mock_product_cls, mock_variant_cls, mock_image_cls,
    mock_shopify_session, mock_ensure_size, mock_signed_url, mock_publish, mock_move, mock_shop_domain, mock_pushover
):
    from services.listing_service import process_folder_listing
    mock_product = MagicMock()
    mock_product.id = 999
    mock_product.save.return_value = True
    mock_product.variants = []
    mock_product_cls.return_value = mock_product

    mock_vlm.return_value = {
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

    mock_pushover.assert_called_once()
    msg = mock_pushover.call_args[0][0]
    assert "✅ 3/10 Published: Vintage Silk Blouse as a draft." in msg


def test_update_inventory_item_customs():
    from services.shopify import update_inventory_item_customs
    with patch("services.shopify.run_graphql_query") as mock_graphql:
        mock_graphql.return_value = {
            "data": {
                "inventoryItemUpdate": {
                    "inventoryItem": {"id": "gid://shopify/InventoryItem/123", "countryCodeOfOrigin": "US"},
                    "userErrors": []
                }
            }
        }
        update_inventory_item_customs(123, "US")
        mock_graphql.assert_called_once()
        query, variables = mock_graphql.call_args[0]
        assert variables["id"] == "gid://shopify/InventoryItem/123"
        assert variables["input"]["countryCodeOfOrigin"] == "US"


def test_set_category_metafields_department_and_source():
    from services.shopify import set_category_metafields
    with patch("services.shopify.run_graphql_query") as mock_graphql, \
         patch("services.shopify.resolve_metaobject_gid", return_value=None):
        mock_graphql.return_value = {
            "data": {
                "productUpdate": {
                    "product": {"id": "gid://shopify/Product/999"},
                    "userErrors": []
                }
            }
        }
        set_category_metafields(
            product_id=999,
            department="Women",
            source="Preloved",
            size=None,
            retail=None,
        )
        mock_graphql.assert_called_once()
        _, variables = mock_graphql.call_args[0]
        metafields = variables["input"]["metafields"]
        keys = {(m["namespace"], m["key"]): m["value"] for m in metafields}
        assert keys.get(("custom", "department")) == "Women"
        assert keys.get(("custom", "source")) == "Preloved"


@pytest.mark.anyio
@patch("services.listing_service.send_pushover")
@patch("services.listing_service.get_shop_domain", return_value="test-store.myshopify.com")
@patch("services.listing_service.move_folder_to_listed")
@patch("services.listing_service.publish_product_to_all_channels", return_value=1)
@patch("services.listing_service.generate_signed_url", return_value="https://signed.example.com/img1.jpg")
@patch("services.listing_service.ensure_image_size_limit")
@patch("services.listing_service.activate_shopify_session_with_fresh_token")
@patch("services.listing_service.shopify.Image")
@patch("services.listing_service.shopify.Variant")
@patch("services.listing_service.shopify.Product")
@patch("services.listing_service.update_inventory_item_customs")
@patch("services.listing_service.set_inventory_quantity")
@patch("services.listing_service.update_product_category")
@patch("services.listing_service.set_category_metafields")
@patch("services.listing_service.analyze_images_via_vlm", new_callable=AsyncMock)
@patch("services.listing_service.download_images", return_value={"img1.jpg": b"fake-jpeg"})
@patch("services.listing_service.get_media_paths_for_folder", return_value=(["img1.jpg"], []))
async def test_process_folder_listing_department_and_source_tags(
    mock_media, mock_download, mock_vlm, mock_set_metafields, mock_update_category,
    mock_set_inventory, mock_customs, mock_product_cls, mock_variant_cls, mock_image_cls,
    mock_shopify_session, mock_ensure_size, mock_signed_url, mock_publish, mock_move, mock_shop_domain, mock_pushover
):
    from services.listing_service import process_folder_listing
    mock_variant = MagicMock()
    mock_variant.inventory_item_id = 456
    mock_variant_cls.return_value = mock_variant

    mock_product = MagicMock()
    mock_product.id = 1001
    mock_product.save.return_value = True
    mock_product_cls.return_value = mock_product

    mock_vlm.return_value = {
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
    assert "Preloved" in mock_product.tags
    assert "Source: Preloved" in mock_product.tags
    assert "Women" in mock_product.tags
    assert "Department: Women" in mock_product.tags

    # Check update_inventory_item_customs was called with "US"
    mock_customs.assert_called_once_with(456, "US")

    # Check set_category_metafields was called with department and source
    mock_set_metafields.assert_called_once()
    kwargs = mock_set_metafields.call_args[1]
    assert kwargs["department"] == "Women"
    assert kwargs["source"] == "Preloved"


def _classify(*items):
    return [{"index": i, "category": c, "view": v} for i, (c, v) in enumerate(items)]


def test_order_model_before_mannequin():
    from services.gemini import order_image_paths
    paths = ["a", "b", "c", "d", "e", "f", "g"]
    cls = _classify(
        ("other", "other"), ("mannequin", "back"), ("tag", "other"), ("model", "back"),
        ("mannequin", "front"), ("model", "front"), ("model", "side"),
    )
    assert order_image_paths(paths, cls) == ["f", "g", "d", "e", "b", "c", "a"]


def test_order_mannequin_only():
    from services.gemini import order_image_paths
    paths = ["a", "b", "c", "d", "e"]
    cls = _classify(
        ("tag", "other"), ("mannequin", "back"), ("flat", "front"), ("mannequin", "side"), ("mannequin", "front"),
    )
    assert order_image_paths(paths, cls) == ["e", "d", "b", "a", "c"]


def test_order_flat_front_back_when_no_person_or_mannequin():
    from services.gemini import order_image_paths
    paths = ["a", "b", "c", "d", "e"]
    cls = _classify(
        ("other", "other"), ("tag", "other"), ("flat", "back"), ("flat", "side"), ("flat", "front"),
    )
    assert order_image_paths(paths, cls) == ["e", "c", "b", "a", "d"]


def test_order_missing_classifications_keeps_original_order():
    from services.gemini import order_image_paths
    assert order_image_paths(["a", "b", "c"], []) == ["a", "b", "c"]


@pytest.mark.anyio
async def test_analyze_images_via_vlm_retries_invalid_json_and_succeeds():
    from services.gemini import analyze_images_via_vlm

    bad_json = '{\n  "title": "Dress",\n  "style_notes: Casual minimalist"\n}'
    good_json = '{"title": "Dress", "style_notes": "Casual minimalist"}'

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-jpeg-bytes"

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_get_bucket.return_value.blob.return_value = mock_blob
        mock_gen.side_effect = [
            MagicMock(text=bad_json),
            MagicMock(text=good_json),
        ]

        result = await analyze_images_via_vlm(["folder/img1.jpg"])

    assert result == {"title": "Dress", "style_notes": "Casual minimalist"}
    assert mock_gen.call_count == 2
    assert mock_blob.download_as_bytes.call_count == 1
    config = mock_gen.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"


@pytest.mark.anyio
async def test_analyze_images_via_vlm_raises_clear_error_after_two_retries():
    from services.gemini import InvalidLLMJsonError, analyze_images_via_vlm

    bad_json_1 = '{"title": "Dress", "style_notes: bad1"}'
    bad_json_2 = '{"title": "Dress", "style_notes: bad2"}'
    bad_json_3 = '{"title": "Dress",\n  "style_notes: bad3"}'

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-jpeg-bytes"

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_get_bucket.return_value.blob.return_value = mock_blob
        mock_gen.side_effect = [
            MagicMock(text=bad_json_1),
            MagicMock(text=bad_json_2),
            MagicMock(text=bad_json_3),
        ]

        with pytest.raises(InvalidLLMJsonError) as exc_info:
            await analyze_images_via_vlm(["folder/img1.jpg"])

    exc = exc_info.value
    assert isinstance(exc, ValueError)
    assert mock_gen.call_count == 3
    err_msg = str(exc)
    assert "invalid JSON" in err_msg
    assert "3 attempt(s)" in err_msg
    assert "Safe to retry" in err_msg
    assert "line 2, col" in err_msg
    assert bad_json_3 not in err_msg
    assert exc.raw_response == bad_json_3


@pytest.mark.anyio
async def test_analyze_images_via_vlm_retries_non_object_json():
    from services.gemini import InvalidLLMJsonError, analyze_images_via_vlm

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-jpeg-bytes"

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_get_bucket.return_value.blob.return_value = mock_blob
        mock_gen.side_effect = [
            MagicMock(text="[1, 2, 3]"),
            MagicMock(text='{"title": "OK"}'),
        ]

        result = await analyze_images_via_vlm(["folder/img1.jpg"])
        assert result == {"title": "OK"}
        assert mock_gen.call_count == 2

        mock_gen.reset_mock()
        mock_gen.side_effect = [
            MagicMock(text="[1, 2, 3]"),
            MagicMock(text="[4, 5, 6]"),
            MagicMock(text="[7, 8, 9]"),
        ]

        with pytest.raises(InvalidLLMJsonError) as exc_info:
            await analyze_images_via_vlm(["folder/img1.jpg"])

        assert mock_gen.call_count == 3
        assert "expected JSON object" in str(exc_info.value)


@pytest.mark.anyio
async def test_analyze_images_via_vlm_does_not_retry_api_errors():
    from services.gemini import analyze_images_via_vlm

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-jpeg-bytes"

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_get_bucket.return_value.blob.return_value = mock_blob
        mock_gen.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED")

        with pytest.raises(RuntimeError, match="429 RESOURCE_EXHAUSTED"):
            await analyze_images_via_vlm(["folder/img1.jpg"])

    assert mock_gen.call_count == 1


@patch("main.send_pushover")
@patch("main.process_folder_listing", new_callable=AsyncMock)
def test_list_item_invalid_json_pushover_message(mock_process, mock_pushover):
    from services.gemini import InvalidLLMJsonError

    mock_process.side_effect = InvalidLLMJsonError(
        reason="Expecting ':' delimiter at line 12, col 188",
        raw_response='{"bad": json}',
        attempts=3,
    )

    response = client.post("/list-item/26.12.14.02", headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"
    assert "invalid JSON" in data["error_msg"]
    assert "Safe to retry" in data["error_msg"]
    assert '{"bad": json}' not in data["error_msg"]

    mock_pushover.assert_called_once()
    push_msg = mock_pushover.call_args[0][0]
    assert "26.12.14.02" in push_msg
    assert "invalid JSON" in push_msg
    assert "Safe to retry" in push_msg
    assert '{"bad": json}' not in push_msg


@patch("main.preview_folder_listing_data", new_callable=AsyncMock)
def test_preview_listing_invalid_json_includes_raw_response(mock_preview):
    from services.gemini import InvalidLLMJsonError

    mock_preview.side_effect = InvalidLLMJsonError(
        reason="Expecting ':' delimiter at line 12, col 188",
        raw_response='{"bad": json}',
        attempts=3,
    )

    payload = {
        "folder_name": "folder-preview",
        "prompt": "Write a description",
    }
    response = client.post("/preview-listing", json=payload, headers=API_HEADERS)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"
    assert "invalid JSON" in data["error_msg"]
    assert "Safe to retry" in data["error_msg"]
    assert data["raw_response"] == '{"bad": json}'


# --- Tests for SKU parsing, Sheets fetching, matching, and listing integration ---

def test_parse_sku_rows_standard_fallback_and_skipping():
    from services.sheets import parse_sku_rows

    rows = [
        ["", "Bag", "Number"],
        [],
        ["", "DRS-L-XL", "2", "DRS-L-XL-2"],
        ["", "SKT-S-M", "1", "SKT-S-M-1", "* Need #2"],
        ["", "TNK-S-M", "3"],  # Missing Col D, falls back to Bag-Number
        ["", "BAD-ROW", ""],  # Missing both Number and Col D -> skipped
        ["", ""],             # Empty bag -> skipped
    ]

    assert parse_sku_rows(rows) == {
        "DRS-L-XL": "DRS-L-XL-2",
        "SKT-S-M": "SKT-S-M-1",
        "TNK-S-M": "TNK-S-M-3",
    }


def test_fetch_sku_bag_map_requires_spreadsheet_id(monkeypatch):
    import config
    from services.sheets import fetch_sku_bag_map

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", None)
    with pytest.raises(ValueError, match="SKU_SPREADSHEET_ID"):
        fetch_sku_bag_map()


def test_fetch_sku_bag_map_calls_sheets_api(monkeypatch):
    import config
    from services.sheets import fetch_sku_bag_map

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "sheet-123")
    monkeypatch.setattr(config, "SKU_SHEET_NAME", "SKU Tab")

    mock_response = MagicMock()
    mock_response.json.return_value = {
        "values": [
            ["", "Bag", "Number"],
            ["", "DRS-L-XL", "2", "DRS-L-XL-2"],
            ["", "TNK-S-M", "1", "TNK-S-M-1"],
        ]
    }
    mock_session = MagicMock()
    mock_session.get.return_value = mock_response

    with patch("services.sheets._get_authorized_session", return_value=mock_session):
        result = fetch_sku_bag_map()

    assert result == {"DRS-L-XL": "DRS-L-XL-2", "TNK-S-M": "TNK-S-M-1"}
    called_url = mock_session.get.call_args.args[0]
    assert called_url == "https://sheets.googleapis.com/v4/spreadsheets/sheet-123/values/%27SKU%20Tab%27%21A%3AD"
    mock_response.raise_for_status.assert_called_once()


def test_build_sku_match_prompt_includes_tnk_rules_and_live_bags():
    from services.sku import build_sku_match_prompt

    prompt = build_sku_match_prompt(
        {
            "title": "Ribbed Tank Top Size M",
            "product_category": "Apparel & Accessories > Clothing > Clothing Tops",
            "size": "M",
            "description": "Sleeveless ribbed tank top",
        },
        ["TOP-M", "TNK-S-M", "JNS-S-M"],
    )

    assert "TNK: Tanks, tank tops, camisoles" in prompt
    assert "TOP: Tops, blouses, button-downs (excluding t-shirts and tanks/camisoles)" in prompt
    assert "Do NOT fall back to a broader prefix like PNT or TOP" in prompt
    assert "Convert numeric women's sizes" in prompt
    assert "Fold XXS/XS into S or S-M" in prompt
    assert "Fold XXL/2XL/3XL/1X/2X+ into L-XL" in prompt
    assert '"TNK-S-M"' in prompt


def test_build_sku_match_prompt_includes_lou_rules():
    from services.sku import build_sku_match_prompt

    prompt = build_sku_match_prompt(
        {
            "title": "Soft Cotton Lounge Pants Size M",
            "product_category": "Apparel & Accessories > Clothing > Sleepwear & Loungewear",
            "size": "M",
            "description": "Relaxed drawstring pajama lounge pants",
        },
        ["LOU-L-XL", "LOU-S-M", "PNT-S-M"],
    )

    assert (
        "- LOU: Lounge pants, pajamas, sleepwear "
        "(including pajama pants, pajama tops, pajama shorts, and pajama sets)"
    ) in prompt
    assert (
        "- PNT: Pants, trousers, leggings "
        "(excluding jeans, cargo pants, lounge pants, and pajama pants)"
    ) in prompt
    assert "(such as CGO, JNS, LOU, TSRT, TNK, etc.)" in prompt
    assert '"LOU-S-M"' in prompt
    assert '"LOU-L-XL"' in prompt


def test_build_sku_match_prompt_includes_cgo_rules():
    from services.sku import build_sku_match_prompt

    prompt = build_sku_match_prompt(
        {
            "title": "Olive Utility Cargo Pants Size M",
            "product_category": "Apparel & Accessories > Clothing > Pants",
            "size": "M",
            "description": "High-rise relaxed utility cargo pants with side flap pockets",
        },
        ["CGO-S-M", "CGO-L-XL", "PNT-S-M"],
    )

    assert "- CGO: Cargo pants" in prompt
    assert (
        "- PNT: Pants, trousers, leggings "
        "(excluding jeans, cargo pants, lounge pants, and pajama pants)"
    ) in prompt
    assert "(such as CGO, JNS, LOU, TSRT, TNK, etc.)" in prompt
    assert '"CGO-S-M"' in prompt
    assert '"CGO-L-XL"' in prompt


def test_resolve_sku_for_listing_skipped_when_unconfigured(monkeypatch):
    import config
    from services.sku import resolve_sku_for_listing

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "")
    res = resolve_sku_for_listing({"title": "Silk Dress"})

    assert res.sku is None
    assert res.bag is None
    assert res.status == "skipped"


def test_resolve_sku_for_listing_matches_exact_and_case_insensitive(monkeypatch):
    import config
    from services.sku import resolve_sku_for_listing

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "sheet-123")
    with patch("services.sku.fetch_sku_bag_map", return_value={"DRS-L-XL": "DRS-L-XL-2", "TNK-S-M": "TNK-S-M-1"}), \
         patch("services.sku.match_bag_via_gemini", side_effect=["DRS-L-XL", "tnk-s-m"]):
        exact_res = resolve_sku_for_listing({"title": "Maxi Dress Size L"})
        ci_res = resolve_sku_for_listing({"title": "Cotton Tank Size S"})

    assert exact_res.status == "matched"
    assert exact_res.bag == "DRS-L-XL"
    assert exact_res.sku == "DRS-L-XL-2"

    assert ci_res.status == "matched"
    assert ci_res.bag == "TNK-S-M"
    assert ci_res.sku == "TNK-S-M-1"


def test_resolve_sku_for_listing_unmatched_and_rejects_hallucinated_bag(monkeypatch):
    import config
    from services.sku import resolve_sku_for_listing

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "sheet-123")
    with patch("services.sku.fetch_sku_bag_map", return_value={"JNS-S-M": "JNS-S-M-3"}), \
         patch("services.sku.match_bag_via_gemini", side_effect=[None, "JNS-L-XL"]):
        null_res = resolve_sku_for_listing({"title": "Leather Handbag"})
        hallucinated_res = resolve_sku_for_listing({"title": "Blue Jeans Size XL"})

    assert null_res.status == "unmatched"
    assert null_res.sku is None

    assert hallucinated_res.status == "unmatched"
    assert hallucinated_res.sku is None
    assert "JNS-L-XL" in hallucinated_res.reason


def test_resolve_sku_for_listing_non_fatal_on_sheets_or_gemini_error(monkeypatch):
    import config
    from services.sku import resolve_sku_for_listing

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "sheet-123")
    with patch("services.sku.fetch_sku_bag_map", side_effect=RuntimeError("Sheets 403")):
        sheets_err = resolve_sku_for_listing({"title": "Dress"})

    with patch("services.sku.fetch_sku_bag_map", return_value={"DRS-S-M": "DRS-S-M-5"}), \
         patch("services.sku.match_bag_via_gemini", side_effect=ValueError("Gemini timeout")):
        gemini_err = resolve_sku_for_listing({"title": "Dress"})

    assert sheets_err.status == "error"
    assert sheets_err.sku is None
    assert "Sheets 403" in sheets_err.reason

    assert gemini_err.status == "error"
    assert gemini_err.sku is None
    assert "Gemini timeout" in gemini_err.reason


def _sample_vlm_data():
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


@pytest.mark.anyio
@patch("services.listing_service.send_pushover")
@patch("services.listing_service.get_shop_domain", return_value="test-store.myshopify.com")
@patch("services.listing_service.move_folder_to_listed")
@patch("services.listing_service.publish_product_to_all_channels", return_value=1)
@patch("services.listing_service.generate_signed_url", return_value="https://signed.example.com/img1.jpg")
@patch("services.listing_service.ensure_image_size_limit")
@patch("services.listing_service.activate_shopify_session_with_fresh_token")
@patch("services.listing_service.shopify.Image")
@patch("services.listing_service.shopify.Variant")
@patch("services.listing_service.shopify.Product")
@patch("services.listing_service.update_product_category")
@patch("services.listing_service.set_category_metafields")
@patch("services.listing_service.resolve_sku_for_listing")
@patch("services.listing_service.analyze_images_via_vlm", new_callable=AsyncMock)
@patch("services.listing_service.download_images", return_value={"img1.jpg": b"fake-jpeg"})
@patch("services.listing_service.get_media_paths_for_folder", return_value=(["img1.jpg"], []))
async def test_process_folder_listing_sets_variant_sku_description_and_pushover(
    mock_media, mock_download, mock_vlm, mock_resolve_sku, mock_metafields, mock_cat,
    mock_product_cls, mock_variant_cls, mock_image_cls, mock_session, mock_ensure_size,
    mock_signed_url, mock_publish, mock_move, mock_domain, mock_pushover
):
    from services.listing_service import process_folder_listing
    from services.sku import SkuResolution

    mock_vlm.return_value = _sample_vlm_data()
    mock_resolve_sku.return_value = SkuResolution(sku="DRS-L-XL-2", bag="DRS-L-XL", status="matched")

    mock_product = MagicMock()
    mock_product.id = 777
    mock_product.save.return_value = True
    mock_product.variants = []
    mock_product_cls.return_value = mock_product

    res = await process_folder_listing("folder-dress")

    variant_kwargs = mock_variant_cls.call_args[0][0]
    assert variant_kwargs["sku"] == "DRS-L-XL-2"
    assert mock_product.body_html.endswith(
        "<div><strong>Retails for:</strong> $248</div>\n<div></div>\n<div>SKU:DRS-L-XL-2</div>"
    )
    push_msg = mock_pushover.call_args[0][0]
    assert "SKU: DRS-L-XL-2" in push_msg
    assert res["sku"] == "DRS-L-XL-2"
    assert res["sku_status"] == "matched"


@pytest.mark.anyio
@patch("services.listing_service.send_pushover")
@patch("services.listing_service.get_shop_domain", return_value="test-store.myshopify.com")
@patch("services.listing_service.move_folder_to_listed")
@patch("services.listing_service.publish_product_to_all_channels", return_value=1)
@patch("services.listing_service.generate_signed_url", return_value="https://signed.example.com/img1.jpg")
@patch("services.listing_service.ensure_image_size_limit")
@patch("services.listing_service.activate_shopify_session_with_fresh_token")
@patch("services.listing_service.shopify.Image")
@patch("services.listing_service.shopify.Variant")
@patch("services.listing_service.shopify.Product")
@patch("services.listing_service.update_product_category")
@patch("services.listing_service.set_category_metafields")
@patch("services.listing_service.resolve_sku_for_listing")
@patch("services.listing_service.analyze_images_via_vlm", new_callable=AsyncMock)
@patch("services.listing_service.download_images", return_value={"img1.jpg": b"fake-jpeg"})
@patch("services.listing_service.get_media_paths_for_folder", return_value=(["img1.jpg"], []))
async def test_process_folder_listing_unmatched_and_error_non_fatal(
    mock_media, mock_download, mock_vlm, mock_resolve_sku, mock_metafields, mock_cat,
    mock_product_cls, mock_variant_cls, mock_image_cls, mock_session, mock_ensure_size,
    mock_signed_url, mock_publish, mock_move, mock_domain, mock_pushover
):
    from services.listing_service import process_folder_listing
    from services.sku import SkuResolution

    mock_vlm.return_value = _sample_vlm_data()
    mock_product = MagicMock()
    mock_product.id = 888
    mock_product.save.return_value = True
    mock_product.variants = []
    mock_product_cls.return_value = mock_product

    # Case 1: Unmatched
    mock_resolve_sku.return_value = SkuResolution(
        sku=None, bag=None, status="unmatched", reason="No matching bag in spreadsheet"
    )
    unmatched_res = await process_folder_listing("folder-unmatched")
    assert "sku" not in mock_variant_cls.call_args[0][0]
    assert "SKU:" not in mock_product.body_html
    assert "⚠️ SKU: None (unmatched)" in mock_pushover.call_args[0][0]
    assert unmatched_res["sku"] is None
    assert unmatched_res["sku_status"] == "unmatched"

    # Case 2: Error
    mock_resolve_sku.return_value = SkuResolution(
        sku=None, bag=None, status="error", reason="Sheets API down"
    )
    err_res = await process_folder_listing("folder-error")
    assert "sku" not in mock_variant_cls.call_args[0][0]
    assert "SKU:" not in mock_product.body_html
    assert "⚠️ SKU: lookup failed (Sheets API down)" in mock_pushover.call_args[0][0]
    assert err_res["sku"] is None
    assert err_res["sku_status"] == "error"
    assert err_res["sku_reason"] == "Sheets API down"


@pytest.mark.anyio
@patch("services.listing_service.resolve_sku_for_listing")
@patch("services.listing_service.analyze_images_via_vlm", new_callable=AsyncMock)
@patch("services.listing_service.get_image_paths_for_folder", return_value=["img1.jpg"])
async def test_preview_folder_listing_data_and_body_html_include_sku(
    mock_images, mock_vlm, mock_resolve_sku
):
    from preview_prompt import build_body_html
    from services.listing_service import preview_folder_listing_data
    from services.sku import SkuResolution

    vlm_data = _sample_vlm_data()
    mock_vlm.return_value = vlm_data
    mock_resolve_sku.return_value = SkuResolution(sku="DRS-L-XL-2", bag="DRS-L-XL", status="matched")

    preview_res = await preview_folder_listing_data("folder-preview", "prompt text")
    assert preview_res["sku"] == "DRS-L-XL-2"
    assert preview_res["sku_status"] == "matched"

    html_with_sku = build_body_html(vlm_data, sku=preview_res["sku"])
    assert html_with_sku.endswith(
        "<div><strong>Retails for:</strong> $248</div>\n<div></div>\n<div>SKU:DRS-L-XL-2</div>"
    )

    html_without_sku = build_body_html(vlm_data, sku=None)
    assert "SKU:" not in html_without_sku


# --- Phase 1 Cleanup Tests ---

def test_missing_api_key_header_returns_403():
    response = client.post("/list-item/folder-abc")
    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}


def test_send_pushover_skips_when_unconfigured(monkeypatch):
    import config
    from services.notifications import send_pushover

    monkeypatch.setattr(config, "PUSHOVER_API_TOKEN", None)
    monkeypatch.setattr(config, "PUSHOVER_USER_KEY", None)

    with patch("services.notifications.requests.post") as mock_post:
        send_pushover("hello")

    mock_post.assert_not_called()


def test_preview_build_body_html_matches_shared_formatter():
    from preview_prompt import build_body_html
    from services.formatting import build_product_body_html

    assert build_body_html is build_product_body_html
    data = _sample_vlm_data()
    html_with_sku = build_body_html(data, sku="DRS-L-XL-2")
    assert "<div><strong>Approximate Measurements:</strong></div><div>Length: 52 in</div>" in html_with_sku
    assert "<div class='usually-ships'>Usually ships within 24 hours.</div>" in html_with_sku
    assert "<div>SKU:DRS-L-XL-2</div>" in html_with_sku

    html_no_sku = build_body_html(data, sku=None)
    assert "SKU:" not in html_no_sku


def test_update_product_category_skips_title_query_when_provided():
    from services.shopify import update_product_category

    with patch("services.shopify.run_graphql_query") as mock_gql:
        mock_gql.side_effect = [
            {"data": {"taxonomy": {"categories": {"nodes": [{"id": "gid://shopify/TaxonomyCategory/1", "fullName": "Apparel > Dresses"}]}}}},
            {"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/10"}, "userErrors": []}}},
        ]
        update_product_category(10, "Apparel > Dresses", title="Floral Dress")

    assert mock_gql.call_count == 2
    assert "GetProductDetails" not in mock_gql.call_args_list[0].args[0]


def test_update_product_category_queries_title_lazily_when_fallbacks_needed():
    from services.shopify import update_product_category

    with patch("services.shopify.run_graphql_query") as mock_gql:
        mock_gql.side_effect = [
            {"data": {"taxonomy": {"categories": {"nodes": []}}}},  # breadcrumb miss
            {"data": {"taxonomy": {"categories": {"nodes": []}}}},  # leaf miss
            {"data": {"product": {"title": "Floral Dress"}}},       # lazy GetProductDetails
            {"data": {"taxonomy": {"categories": {"nodes": [{"id": "gid://shopify/TaxonomyCategory/1", "fullName": "Apparel > Dresses"}]}}}},
            {"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/10"}, "userErrors": []}}},
        ]
        update_product_category(10, "Apparel > Dresses")

    assert mock_gql.call_count == 5
    assert "GetProductDetails" in mock_gql.call_args_list[2].args[0]


def test_classify_images_uses_json_mime_type_explicit_bucket_and_handles_none_text():
    from services.gemini import classify_images

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-bytes"
    mock_bucket = MagicMock()
    mock_bucket.blob.return_value = mock_blob

    with patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_gen.return_value = MagicMock(text='[{"index": 0, "category": "model", "view": "front"}]')
        res = classify_images(["folder/img1.jpg"], bucket=mock_bucket)

    assert res == [{"index": 0, "category": "model", "view": "front"}]
    mock_bucket.blob.assert_called_once_with("folder/img1.jpg")
    gen_config = mock_gen.call_args.kwargs["config"]
    assert gen_config.response_mime_type == "application/json"

    with patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_gen.return_value = MagicMock(text=None)
        with pytest.raises(ValueError):
            classify_images(["folder/img1.jpg"], bucket=mock_bucket)


# --- Phase 2 Single-Download Tests ---

def _make_image_bytes(fmt: str = "JPEG") -> bytes:
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(120, 40, 200)).save(buf, format=fmt)
    return buf.getvalue()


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


def test_ensure_image_size_limit_uses_provided_bytes_without_downloading():
    from services.gcs import ensure_image_size_limit

    png_bytes = _make_image_bytes("PNG")
    mock_blob = MagicMock()
    mock_bucket = MagicMock()
    mock_bucket.blob.return_value = mock_blob

    with patch("services.gcs.get_bucket", return_value=mock_bucket):
        ensure_image_size_limit("folder-a/detail.png", image_data=png_bytes)

    mock_blob.download_as_bytes.assert_not_called()
    mock_blob.upload_from_string.assert_called_once()
    assert mock_blob.upload_from_string.call_args.kwargs["content_type"] == "image/jpeg"


@pytest.mark.anyio
async def test_gemini_uses_preloaded_bytes_and_accurate_mime_types():
    from services.gemini import analyze_images_via_vlm, classify_images

    preloaded = {
        "folder/img1.jpg": b"jpg-bytes",
        "folder/img2.png": b"png-bytes",
    }

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_gen.side_effect = [
            MagicMock(text='{"title": "Silk Top"}'),
            MagicMock(text='[{"index": 0, "category": "model", "view": "front"}, {"index": 1, "category": "tag", "view": "other"}]'),
        ]

        vlm_res = await analyze_images_via_vlm(
            ["folder/img1.jpg", "folder/img2.png"],
            image_bytes_by_path=preloaded,
        )
        cls_res = classify_images(
            ["folder/img1.jpg", "folder/img2.png"],
            image_bytes_by_path=preloaded,
        )

    mock_get_bucket.assert_not_called()
    assert vlm_res == {"title": "Silk Top"}
    assert len(cls_res) == 2

    vlm_parts = mock_gen.call_args_list[0].kwargs["contents"][1:]
    assert [p.inline_data.mime_type for p in vlm_parts] == ["image/jpeg", "image/png"]
    assert [p.inline_data.data for p in vlm_parts] == [b"jpg-bytes", b"png-bytes"]

    cls_parts = [c for c in mock_gen.call_args_list[1].kwargs["contents"] if hasattr(c, "inline_data")]
    assert [p.inline_data.mime_type for p in cls_parts] == ["image/jpeg", "image/png"]
    assert [p.inline_data.data for p in cls_parts] == [b"jpg-bytes", b"png-bytes"]


@pytest.mark.anyio
@patch("services.listing_service.send_pushover")
@patch("services.listing_service.get_shop_domain", return_value="test-store.myshopify.com")
@patch("services.listing_service.move_folder_to_listed")
@patch("services.listing_service.publish_product_to_all_channels", return_value=1)
@patch("services.listing_service.update_product_category")
@patch("services.listing_service.set_category_metafields")
@patch("services.listing_service.activate_shopify_session_with_fresh_token")
@patch("services.listing_service.shopify.Image")
@patch("services.listing_service.shopify.Variant")
@patch("services.listing_service.shopify.Product")
@patch("services.listing_service.resolve_sku_for_listing")
async def test_process_folder_listing_downloads_each_image_once(
    mock_resolve_sku, mock_product_cls, mock_variant_cls, mock_image_cls,
    mock_session, mock_metafields, mock_cat, mock_publish, mock_move, mock_domain, mock_pushover
):
    import json
    from services.listing_service import process_folder_listing
    from services.sku import SkuResolution

    paths = ["folder-single/img1.jpg", "folder-single/img2.png"]
    raw_bytes = {
        "folder-single/img1.jpg": _make_image_bytes("JPEG"),
        "folder-single/img2.png": _make_image_bytes("PNG"),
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

    mock_product = MagicMock()
    mock_product.id = 555
    mock_product.save.return_value = True
    mock_product.variants = []
    mock_product_cls.return_value = mock_product
    mock_resolve_sku.return_value = SkuResolution(sku=None, bag=None, status="skipped")

    with patch("services.gcs.get_bucket", return_value=mock_bucket), \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_gen.side_effect = [
            MagicMock(text=json.dumps(_sample_vlm_data())),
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




