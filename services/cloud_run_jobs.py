"""Minimal Cloud Run Admin API v2 client for triggering the batch listing job."""
import logging
import threading

import google.auth
from google.auth.transport.requests import AuthorizedSession

logger = logging.getLogger(__name__)

CLOUD_PLATFORM_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
RUN_API_BASE = "https://run.googleapis.com/v2"

_credentials_lock = threading.Lock()
_cached_credentials = None


def _get_session() -> AuthorizedSession:
    """Builds an AuthorizedSession backed by cached default GCP credentials."""
    global _cached_credentials
    with _credentials_lock:
        if _cached_credentials is None:
            _cached_credentials, _ = google.auth.default(scopes=CLOUD_PLATFORM_SCOPES)
        credentials = _cached_credentials
    return AuthorizedSession(credentials)


def _job_path(project_id: str, region: str, job_name: str) -> str:
    return f"{RUN_API_BASE}/projects/{project_id}/locations/{region}/jobs/{job_name}"


def is_execution_active(execution: dict) -> bool:
    """An execution is active (queued, starting, or running) until completionTime is set."""
    return not execution.get("completionTime")


def has_active_job_execution(project_id: str, region: str, job_name: str, timeout: int = 15) -> bool:
    """Returns True if the job has any execution that has not completed yet."""
    response = _get_session().get(
        f"{_job_path(project_id, region, job_name)}/executions",
        params={"pageSize": 10},
        timeout=timeout,
    )
    response.raise_for_status()
    executions = response.json().get("executions", [])
    return any(is_execution_active(execution) for execution in executions)


def trigger_job_execution(project_id: str, region: str, job_name: str, timeout: int = 30) -> str:
    """Starts a new job execution and returns its execution name (or operation name)."""
    response = _get_session().post(
        f"{_job_path(project_id, region, job_name)}:run",
        json={},
        timeout=timeout,
    )
    response.raise_for_status()
    operation = response.json()
    execution_name = (operation.get("metadata") or {}).get("name") or operation.get("name", "")
    logger.info(f"Triggered Cloud Run Job '{job_name}': {execution_name}")
    return execution_name
