import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def _join_list_all_background_thread(monkeypatch):
    """Deterministically joins the daemon thread spawned by /list-all-items before mocks exit."""
    import main

    real_thread = threading.Thread

    class _JoiningThread(real_thread):
        def start(self):
            super().start()
            self.join(timeout=5.0)

    monkeypatch.setattr(
        main,
        "threading",
        SimpleNamespace(Lock=threading.Lock, Event=threading.Event, Thread=_JoiningThread),
    )


# --- Tests for /list-item/{folder_name} ---

@patch("main.process_folder_listing", new_callable=AsyncMock)
def test_list_item_success(mock_process, api_client, api_headers):
    mock_process.return_value = {"status": "success", "product_id": 12345}

    response = api_client.post("/list-item/folder-abc", headers=api_headers)

    assert response.status_code == 200
    assert response.json() == {"status": "success", "product_id": 12345}
    mock_process.assert_called_once_with("folder-abc")


def test_list_item_unauthorized(api_client, invalid_headers):
    response = api_client.post("/list-item/folder-abc", headers=invalid_headers)
    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}


def test_missing_api_key_header_returns_403(api_client):
    response = api_client.post("/list-item/folder-abc")
    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}


@patch("main.send_pushover")
@patch("main.process_folder_listing", new_callable=AsyncMock)
def test_list_item_error(mock_process, mock_pushover, api_client, api_headers):
    mock_process.side_effect = Exception("Shopify API Error")

    response = api_client.post("/list-item/folder-abc", headers=api_headers)

    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert "Shopify API Error" in response.json()["error_msg"]
    mock_pushover.assert_called_once_with("❌ Error listing folder-abc: Shopify API Error")


@patch("main.send_pushover")
@patch("main.process_folder_listing", new_callable=AsyncMock)
def test_list_item_invalid_json_pushover_message(mock_process, mock_pushover, api_client, api_headers):
    from services.gemini import InvalidLLMJsonError

    mock_process.side_effect = InvalidLLMJsonError(
        reason="Expecting ':' delimiter at line 12, col 188",
        raw_response='{"bad": json}',
        attempts=3,
    )

    response = api_client.post("/list-item/26.12.14.02", headers=api_headers)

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


# --- Tests for /list-all-items ---

@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_success(mock_get_folders, mock_process, api_client, api_headers):
    mock_get_folders.side_effect = [["folder1", "folder2"], []]
    # Make folder1 succeed and folder2 fail
    mock_process.side_effect = [
        {"status": "success", "product_id": 111},
        Exception("Failed to upload folder2"),
    ]

    with patch("main.send_pushover") as mock_pushover:
        response = api_client.post("/list-all-items", headers=api_headers)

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
def test_list_all_items_stops_on_resource_exhausted(mock_get_folders, mock_process, api_client, api_headers):
    mock_get_folders.side_effect = [["folder1", "folder2"], ["folder3"]]
    mock_process.side_effect = [
        Exception("429 RESOURCE_EXHAUSTED: Quota exceeded"),
        {"status": "success", "product_id": 222},
    ]

    with patch("main.send_pushover") as mock_pushover:
        response = api_client.post("/list-all-items", headers=api_headers)

        assert response.status_code == 200
        # Should stop immediately after folder1 error and not process folder2 or check pending folders again
        assert mock_process.call_count == 1
        mock_process.assert_called_once_with("folder1", item_index=1, total_items=2)
        mock_pushover.assert_called_once_with("❌ Error listing folder1: 429 RESOURCE_EXHAUSTED: Quota exceeded")


@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_processes_newly_arrived_folders(mock_get_folders, mock_process, api_client, api_headers):
    # Initial request finds folder1. After folder1 is processed, another check finds folder2. Then no new folders.
    mock_get_folders.side_effect = [["folder1"], ["folder2"], []]
    mock_process.return_value = {"status": "success", "product_id": 100}

    response = api_client.post("/list-all-items", headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["processed"] == 1  # Initial queued count

    assert mock_process.call_count == 2
    mock_process.assert_any_call("folder1", item_index=1, total_items=1)
    mock_process.assert_any_call("folder2", item_index=1, total_items=1)


@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_does_not_requeue_failed_folders(mock_get_folders, mock_process, api_client, api_headers):
    # folder-bad fails on pass 1 and is still returned on pass 2 alongside a newly arrived folder-new.
    mock_get_folders.side_effect = [
        ["folder-bad"],
        ["folder-bad", "folder-new"],
        ["folder-bad"],
    ]
    mock_process.side_effect = [
        Exception("Permanent error"),
        {"status": "success", "product_id": 333},
    ]

    with patch("main.send_pushover") as mock_pushover:
        response = api_client.post("/list-all-items", headers=api_headers)

    assert response.status_code == 200
    assert mock_process.call_count == 2
    mock_process.assert_any_call("folder-bad", item_index=1, total_items=1)
    mock_process.assert_any_call("folder-new", item_index=1, total_items=1)
    mock_pushover.assert_called_once_with("❌ Error listing folder-bad: Permanent error")


@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_runs_two_workers_in_parallel(mock_get_folders, mock_process, api_client, api_headers, monkeypatch):
    import threading
    import config

    monkeypatch.setattr(config, "LISTING_MAX_WORKERS", 2)
    mock_get_folders.side_effect = [["folder1", "folder2"], []]
    barrier = threading.Barrier(2, timeout=2.0)

    async def run_folder(folder_name, item_index=1, total_items=1):
        barrier.wait()
        return {"status": "success", "product_id": item_index}

    mock_process.side_effect = run_folder

    response = api_client.post("/list-all-items", headers=api_headers)

    assert response.status_code == 200
    assert mock_process.call_count == 2
    assert {c.args[0] for c in mock_process.call_args_list} == {"folder1", "folder2"}


@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_parallel_stops_queued_folders_on_resource_exhausted(
    mock_get_folders, mock_process, api_client, api_headers, monkeypatch
):
    import threading
    import config

    monkeypatch.setattr(config, "LISTING_MAX_WORKERS", 2)
    mock_get_folders.side_effect = [["folder1", "folder2", "folder3", "folder4"], ["folder5"]]
    barrier = threading.Barrier(2, timeout=2.0)

    async def run_folder(folder_name, item_index=1, total_items=1):
        if folder_name in ("folder1", "folder2"):
            barrier.wait()
            if folder_name == "folder1":
                raise RuntimeError("429 RESOURCE_EXHAUSTED: Quota exceeded")
            await __import__("asyncio").sleep(0.05)
        return {"status": "success", "product_id": item_index}

    mock_process.side_effect = run_folder

    with patch("main.send_pushover") as mock_pushover:
        response = api_client.post("/list-all-items", headers=api_headers)

    assert response.status_code == 200
    called_folders = {c.args[0] for c in mock_process.call_args_list}
    assert called_folders == {"folder1", "folder2"}
    assert mock_get_folders.call_count == 1
    mock_pushover.assert_called_once_with("❌ Error listing folder1: 429 RESOURCE_EXHAUSTED: Quota exceeded")


@patch("main.process_folder_listing", new_callable=AsyncMock)
@patch("main.get_pending_folders")
def test_list_all_items_parallel_does_not_requeue_failed_folders(
    mock_get_folders, mock_process, api_client, api_headers, monkeypatch
):
    import config

    monkeypatch.setattr(config, "LISTING_MAX_WORKERS", 2)
    mock_get_folders.side_effect = [
        ["folder-bad", "folder-ok"],
        ["folder-bad", "folder-new"],
        ["folder-bad"],
    ]

    async def run_folder(folder_name, item_index=1, total_items=1):
        if folder_name == "folder-bad":
            raise RuntimeError("Permanent failure")
        return {"status": "success", "product_id": item_index}

    mock_process.side_effect = run_folder

    with patch("main.send_pushover") as mock_pushover:
        response = api_client.post("/list-all-items", headers=api_headers)

    assert response.status_code == 200
    called_folders = [c.args[0] for c in mock_process.call_args_list]
    assert sorted(called_folders) == ["folder-bad", "folder-new", "folder-ok"]
    mock_pushover.assert_called_once_with("❌ Error listing folder-bad: Permanent failure")


@patch("main.get_pending_folders")
def test_list_all_items_no_folders(mock_get_folders, api_client, api_headers):
    mock_get_folders.return_value = []

    response = api_client.post("/list-all-items", headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["processed"] == 0
    assert "No pending folders found." in data["message"]


def test_list_all_items_unauthorized(api_client, invalid_headers):
    response = api_client.post("/list-all-items", headers=invalid_headers)
    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}


def test_list_item_already_processing(api_client, api_headers):
    import main

    main.in_flight_folders.add("folder-busy")
    try:
        with patch("main.process_folder_listing", new_callable=AsyncMock) as mock_process:
            response = api_client.post("/list-item/folder-busy", headers=api_headers)

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "already_processing"
        assert "folder-busy" in data["message"]
        mock_process.assert_not_called()
    finally:
        main.in_flight_folders.discard("folder-busy")


def test_list_all_items_already_processing(api_client, api_headers):
    import main

    main.is_processing = True
    try:
        response = api_client.post("/list-all-items", headers=api_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "already_running"
        assert "already processing folders" in data["message"]
    finally:
        main.is_processing = False


# --- Tests for /preview-listing ---

@patch("main.preview_folder_listing_data", new_callable=AsyncMock)
def test_preview_listing_success(mock_preview, api_client, api_headers):
    mock_preview.return_value = {"title": "Preview Product", "price": 19.99}

    payload = {
        "folder_name": "folder-preview",
        "prompt": "Write a funny description",
    }
    response = api_client.post("/preview-listing", json=payload, headers=api_headers)

    assert response.status_code == 200
    assert response.json() == {"title": "Preview Product", "price": 19.99}
    mock_preview.assert_called_once_with(folder_name="folder-preview", prompt="Write a funny description")


def test_preview_listing_unauthorized(api_client, invalid_headers):
    payload = {
        "folder_name": "folder-preview",
        "prompt": "Write a funny description",
    }
    response = api_client.post("/preview-listing", json=payload, headers=invalid_headers)
    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}


@patch("main.preview_folder_listing_data", new_callable=AsyncMock)
def test_preview_listing_error(mock_preview, api_client, api_headers):
    mock_preview.side_effect = Exception("Gemini API Quota Exceeded")

    payload = {
        "folder_name": "folder-preview",
        "prompt": "Write a funny description",
    }
    response = api_client.post("/preview-listing", json=payload, headers=api_headers)

    assert response.status_code == 200
    assert response.json() == {"status": "error", "error_msg": "Gemini API Quota Exceeded"}


@patch("main.preview_folder_listing_data", new_callable=AsyncMock)
def test_preview_listing_invalid_json_includes_raw_response(mock_preview, api_client, api_headers):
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
    response = api_client.post("/preview-listing", json=payload, headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"
    assert "invalid JSON" in data["error_msg"]
    assert "Safe to retry" in data["error_msg"]
    assert data["raw_response"] == '{"bad": json}'


# --- Tests for DELETE /archived-items ---

@patch("main.delete_archived_products")
def test_delete_archived_items_defaults_to_dry_run(mock_delete, api_client, api_headers):
    mock_delete.return_value = {"found": 1, "deleted": 0, "failed": [], "would_delete": [{"id": "gid://shopify/Product/1", "title": "Old"}]}

    response = api_client.delete("/archived-items", headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["dry_run"] is True
    assert data["found"] == 1
    mock_delete.assert_called_once_with(True)


@patch("main.delete_archived_products")
def test_delete_archived_items_real_run(mock_delete, api_client, api_headers):
    mock_delete.return_value = {"found": 2, "deleted": 2, "failed": []}

    response = api_client.delete("/archived-items?dry_run=false", headers=api_headers)

    assert response.status_code == 200
    assert response.json() == {"status": "success", "dry_run": False, "found": 2, "deleted": 2, "failed": []}
    mock_delete.assert_called_once_with(False)


@patch("main.delete_archived_products")
def test_delete_archived_items_unauthorized(mock_delete, api_client, invalid_headers):
    response = api_client.delete("/archived-items?dry_run=false", headers=invalid_headers)

    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}
    mock_delete.assert_not_called()


@patch("main.delete_archived_products")
def test_delete_archived_items_error(mock_delete, api_client, api_headers):
    mock_delete.side_effect = Exception("Shopify down")

    response = api_client.delete("/archived-items", headers=api_headers)

    assert response.status_code == 200
    assert response.json() == {"status": "error", "error_msg": "Shopify down"}


# --- Tests for POST /publish-unpublished-items ---

@patch("main.publish_unpublished_active_products")
def test_publish_unpublished_items_defaults_to_dry_run(mock_publish, api_client, api_headers):
    mock_publish.return_value = {"found": 1, "published": 0, "failed": [], "would_publish": [{"id": "gid://shopify/Product/1", "title": "A"}]}

    response = api_client.post("/publish-unpublished-items", headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["dry_run"] is True
    assert data["found"] == 1
    mock_publish.assert_called_once_with(True)


@patch("main.publish_unpublished_active_products")
def test_publish_unpublished_items_real_run(mock_publish, api_client, api_headers):
    mock_publish.return_value = {"found": 2, "published": 2, "failed": []}

    response = api_client.post("/publish-unpublished-items?dry_run=false", headers=api_headers)

    assert response.status_code == 200
    assert response.json() == {"status": "success", "dry_run": False, "found": 2, "published": 2, "failed": []}
    mock_publish.assert_called_once_with(False)


@patch("main.publish_unpublished_active_products")
def test_publish_unpublished_items_unauthorized(mock_publish, api_client, invalid_headers):
    response = api_client.post("/publish-unpublished-items?dry_run=false", headers=invalid_headers)

    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}
    mock_publish.assert_not_called()


@patch("main.publish_unpublished_active_products")
def test_publish_unpublished_items_error(mock_publish, api_client, api_headers):
    mock_publish.side_effect = Exception("Shopify down")

    response = api_client.post("/publish-unpublished-items", headers=api_headers)

    assert response.status_code == 200
    assert response.json() == {"status": "error", "error_msg": "Shopify down"}


# --- Tests for POST /publish-cleanup ---

@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_defaults_to_dry_run(mock_publish, mock_delete, api_client, api_headers):
    mock_publish.return_value = {"found": 5, "published": 0, "failed": [], "would_publish": []}
    mock_delete.return_value = {"found": 3, "deleted": 0, "failed": [], "would_delete": []}

    response = api_client.post("/publish-cleanup", headers=api_headers)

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
def test_publish_cleanup_real_run_success(mock_publish, mock_delete, api_client, api_headers):
    mock_publish.return_value = {"found": 5, "published": 5, "failed": []}
    mock_delete.return_value = {"found": 3, "deleted": 3, "failed": []}

    response = api_client.post("/publish-cleanup?dry_run=false", headers=api_headers)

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
def test_publish_cleanup_runs_in_parallel(mock_publish, mock_delete, api_client, api_headers):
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

    response = api_client.post("/publish-cleanup?dry_run=false", headers=api_headers)

    assert response.status_code == 200
    assert response.json()["message"] == "1 published, 2 deleted"


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_unauthorized(mock_publish, mock_delete, api_client, invalid_headers):
    response = api_client.post("/publish-cleanup?dry_run=false", headers=invalid_headers)

    assert response.status_code == 403
    assert response.json() == {"detail": "Unauthorized"}
    mock_publish.assert_not_called()
    mock_delete.assert_not_called()


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_partial_item_failure(mock_publish, mock_delete, api_client, api_headers):
    mock_publish.return_value = {"found": 5, "published": 5, "failed": []}
    mock_delete.return_value = {
        "found": 3,
        "deleted": 2,
        "failed": [{"id": "gid://shopify/Product/9", "title": "Old", "error": "locked"}],
    }

    response = api_client.post("/publish-cleanup?dry_run=false", headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "partial_error"
    assert data["message"] == "5 published, 2 deleted (1 failed)"
    assert data["publish"]["status"] == "success"
    assert data["delete"]["status"] == "partial_error"


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_one_action_exception(mock_publish, mock_delete, api_client, api_headers):
    mock_publish.return_value = {"found": 5, "published": 5, "failed": []}
    mock_delete.side_effect = Exception("Shopify down")

    response = api_client.post("/publish-cleanup?dry_run=false", headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "partial_error"
    assert data["message"] == "5 published, delete failed: Shopify down"
    assert data["publish"] == {"status": "success", "found": 5, "published": 5, "failed": []}
    assert data["delete"] == {"status": "error", "error_msg": "Shopify down"}


@patch("main.delete_archived_products")
@patch("main.publish_unpublished_active_products")
def test_publish_cleanup_both_actions_exception(mock_publish, mock_delete, api_client, api_headers):
    mock_publish.side_effect = Exception("Auth failed")
    mock_delete.side_effect = Exception("Shopify down")

    response = api_client.post("/publish-cleanup?dry_run=false", headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"
    assert data["message"] == "publish failed: Auth failed, delete failed: Shopify down"
    assert data["publish"] == {"status": "error", "error_msg": "Auth failed"}
    assert data["delete"] == {"status": "error", "error_msg": "Shopify down"}
