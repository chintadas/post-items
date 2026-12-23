from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


# --- Keyless GCS signing (services/gcs.py) ---

@pytest.fixture(autouse=True)
def reset_signing_credentials(monkeypatch):
    from services import gcs

    monkeypatch.setattr(gcs, "_signing_credentials", None)


def _keyless_creds(**overrides):
    creds = MagicMock(spec=["valid", "token", "service_account_email", "refresh"])
    creds.valid = overrides.get("valid", False)
    creds.token = overrides.get("token", None)
    creds.service_account_email = overrides.get("service_account_email", "default")
    return creds


def test_signing_kwargs_empty_for_service_account_key():
    from services.gcs import get_signing_kwargs

    creds = SimpleNamespace(signer=object())
    with patch("services.gcs.google.auth.default") as mock_default:
        assert get_signing_kwargs(creds) == {}
    mock_default.assert_not_called()


def test_signing_kwargs_empty_when_no_credentials():
    from services.gcs import get_signing_kwargs

    with patch("services.gcs.google.auth.default") as mock_default:
        assert get_signing_kwargs(None) == {}
    mock_default.assert_not_called()


def test_signing_kwargs_refreshes_cloud_platform_credentials():
    from services.gcs import IAM_SIGNING_SCOPES, get_signing_kwargs

    storage_creds = _keyless_creds(valid=True, token="devstorage-only", service_account_email="default")
    iam_creds = _keyless_creds()

    def _refresh(_request):
        iam_creds.valid = True
        iam_creds.token = "ya29.iam-token"
        iam_creds.service_account_email = "sa@proj.iam.gserviceaccount.com"

    iam_creds.refresh.side_effect = _refresh

    with patch("services.gcs.google.auth.default", return_value=(iam_creds, "proj")) as mock_default:
        assert get_signing_kwargs(storage_creds) == {
            "service_account_email": "sa@proj.iam.gserviceaccount.com",
            "access_token": "ya29.iam-token",
        }
        # Cached on subsequent calls
        assert get_signing_kwargs(storage_creds) == {
            "service_account_email": "sa@proj.iam.gserviceaccount.com",
            "access_token": "ya29.iam-token",
        }

    mock_default.assert_called_once_with(scopes=IAM_SIGNING_SCOPES)
    iam_creds.refresh.assert_called_once()
    storage_creds.refresh.assert_not_called()


def test_signing_kwargs_reuses_valid_token():
    from services.gcs import get_signing_kwargs

    storage_creds = _keyless_creds()
    iam_creds = _keyless_creds(
        valid=True,
        token="ya29.cached",
        service_account_email="sa@proj.iam.gserviceaccount.com",
    )

    with patch("services.gcs.google.auth.default", return_value=(iam_creds, "proj")):
        assert get_signing_kwargs(storage_creds)["access_token"] == "ya29.cached"

    iam_creds.refresh.assert_not_called()


def test_generate_signed_url_passes_iam_signing_kwargs():
    from services import gcs

    storage_creds = _keyless_creds()
    iam_creds = _keyless_creds(
        valid=True,
        token="ya29.cached",
        service_account_email="sa@proj.iam.gserviceaccount.com",
    )

    blob = MagicMock()
    blob.client._credentials = storage_creds
    blob.generate_signed_url.return_value = "https://signed"
    bucket = MagicMock()
    bucket.blob.return_value = blob

    with patch("services.gcs.get_bucket", return_value=bucket), \
         patch("services.gcs.google.auth.default", return_value=(iam_creds, "proj")):
        assert gcs.generate_signed_url("folder/img.jpg") == "https://signed"

    kwargs = blob.generate_signed_url.call_args.kwargs
    assert kwargs["service_account_email"] == "sa@proj.iam.gserviceaccount.com"
    assert kwargs["access_token"] == "ya29.cached"
    assert kwargs["version"] == "v4"


# --- Cloud Run Admin API client (services/cloud_run_jobs.py) ---

def _mock_session(get_json=None, post_json=None):
    session = MagicMock()
    session.get.return_value.json.return_value = get_json or {}
    session.post.return_value.json.return_value = post_json or {}
    return session


def test_has_active_job_execution_true_when_completion_missing():
    from services import cloud_run_jobs

    session = _mock_session(get_json={"executions": [
        {"name": "e2"},
        {"name": "e1", "completionTime": "2026-12-20T10:00:00Z"},
    ]})
    with patch("services.cloud_run_jobs._get_session", return_value=session):
        assert cloud_run_jobs.has_active_job_execution("proj", "us-central1", "job") is True

    url = session.get.call_args.args[0]
    assert url == "https://run.googleapis.com/v2/projects/proj/locations/us-central1/jobs/job/executions"


def test_has_active_job_execution_false_when_all_complete():
    from services import cloud_run_jobs

    session = _mock_session(get_json={"executions": [{"name": "e1", "completionTime": "t"}]})
    with patch("services.cloud_run_jobs._get_session", return_value=session):
        assert cloud_run_jobs.has_active_job_execution("proj", "us-central1", "job") is False


def test_has_active_job_execution_false_when_no_executions():
    from services import cloud_run_jobs

    with patch("services.cloud_run_jobs._get_session", return_value=_mock_session(get_json={})):
        assert cloud_run_jobs.has_active_job_execution("proj", "us-central1", "job") is False


def test_trigger_job_execution_returns_execution_name():
    from services import cloud_run_jobs

    session = _mock_session(post_json={
        "name": "projects/proj/locations/us-central1/operations/op-1",
        "metadata": {"name": "projects/proj/locations/us-central1/jobs/job/executions/job-abc"},
    })
    with patch("services.cloud_run_jobs._get_session", return_value=session):
        name = cloud_run_jobs.trigger_job_execution("proj", "us-central1", "job")

    assert name.endswith("/executions/job-abc")
    assert session.post.call_args.args[0].endswith("/jobs/job:run")


# --- /list-all-items in Cloud Run Job mode (main.py) ---

@pytest.fixture
def job_mode(monkeypatch):
    import config

    monkeypatch.setattr(config, "CLOUD_RUN_PROJECT_ID", "proj")
    monkeypatch.setattr(config, "CLOUD_RUN_REGION", "us-central1")
    monkeypatch.setattr(config, "CLOUD_RUN_JOB_NAME", "snazzy-listing-batch")


@patch("main.trigger_job_execution", return_value="executions/job-abc")
@patch("main.get_pending_folders", return_value=["a", "b"])
@patch("main.has_active_job_execution", return_value=False)
@patch("main.process_folders_in_background")
def test_list_all_items_triggers_job(
    mock_background, mock_active, mock_folders, mock_trigger, job_mode, api_client, api_headers
):
    response = api_client.post("/list-all-items", headers=api_headers)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["processed"] == 2
    assert data["execution"] == "executions/job-abc"
    mock_trigger.assert_called_once_with("proj", "us-central1", "snazzy-listing-batch")
    mock_background.assert_not_called()


@patch("main.trigger_job_execution")
@patch("main.get_pending_folders")
@patch("main.has_active_job_execution", return_value=True)
def test_list_all_items_job_already_running(
    mock_active, mock_folders, mock_trigger, job_mode, api_client, api_headers
):
    response = api_client.post("/list-all-items", headers=api_headers)

    data = response.json()
    assert data["status"] == "already_running"
    assert data["processed"] == 0
    mock_folders.assert_not_called()
    mock_trigger.assert_not_called()


@patch("main.trigger_job_execution")
@patch("main.get_pending_folders", return_value=[])
@patch("main.has_active_job_execution", return_value=False)
def test_list_all_items_job_mode_no_folders(
    mock_active, mock_folders, mock_trigger, job_mode, api_client, api_headers
):
    response = api_client.post("/list-all-items", headers=api_headers)

    data = response.json()
    assert data["status"] == "success"
    assert data["processed"] == 0
    assert "No pending folders found." in data["message"]
    mock_trigger.assert_not_called()


@patch("main.send_pushover")
@patch("main.trigger_job_execution", side_effect=RuntimeError("403 Forbidden"))
@patch("main.get_pending_folders", return_value=["a"])
@patch("main.has_active_job_execution", return_value=False)
def test_list_all_items_job_trigger_error(
    mock_active, mock_folders, mock_trigger, mock_pushover, job_mode, api_client, api_headers
):
    response = api_client.post("/list-all-items", headers=api_headers)

    data = response.json()
    assert data["status"] == "error"
    assert "403 Forbidden" in data["error_msg"]
    mock_pushover.assert_called_once()


# --- batch_runner.py ---

def test_batch_runner_processes_pending_folders():
    import batch_runner

    with patch("batch_runner.get_pending_folders", return_value=["a", "b"]), \
         patch("batch_runner.process_folders_in_background") as mock_process:
        async def _noop(folders):
            return None
        mock_process.side_effect = _noop
        assert batch_runner.main() == 0

    mock_process.assert_called_once_with(["a", "b"])


def test_batch_runner_exits_when_nothing_pending():
    import batch_runner

    with patch("batch_runner.get_pending_folders", return_value=[]), \
         patch("batch_runner.process_folders_in_background") as mock_process:
        assert batch_runner.main() == 0

    mock_process.assert_not_called()
