import time

import httpx

from ..utils import log_error, log_operation

EA_API_BASE = "https://api.securevan.com/v4"
TERMINAL_STATES = {"Completed", "Complete", "CompletedWithErrors", "Failed"}


class EAApiService:
    """Client for EveryAction bulkImportJobs (attribution write-back)."""

    def __init__(self, auth_token: str, timeout_seconds: int = 60):
        self._headers = {"accept": "application/json", "authorization": auth_token}
        self._timeout = timeout_seconds

    def create_bulk_import_job(self, payload: dict) -> int:
        """Create a bulk import job and return its id."""
        with httpx.Client(timeout=self._timeout) as client:
            response = client.post(
                f"{EA_API_BASE}/bulkImportJobs",
                headers={**self._headers, "Content-Type": "application/json"},
                json=payload,
            )
        if response.status_code not in (200, 201):
            log_error("EA bulkImportJobs create failed", {"status": response.status_code, "body": response.text})
            raise RuntimeError(f"EA bulkImportJobs create failed: {response.status_code} {response.text}")
        return response.json()["jobId"]

    def get_job_status(self, job_id: int) -> dict:
        """Return the current status document for a bulk import job."""
        with httpx.Client(timeout=self._timeout) as client:
            response = client.get(f"{EA_API_BASE}/bulkImportJobs/{job_id}", headers=self._headers)
        response.raise_for_status()
        return response.json()

    def wait_for_completion(self, job_id: int, poll_seconds: int = 30, max_wait_seconds: int = 1800) -> dict:
        """Poll a job until it reaches a terminal state or the timeout elapses."""
        waited = 0
        while waited < max_wait_seconds:
            status_doc = self.get_job_status(job_id)
            status = status_doc.get("status")
            log_operation(f"EA bulk import job {job_id} status: {status}", {"job_id": job_id, "status": status})
            if status in TERMINAL_STATES:
                return status_doc
            time.sleep(poll_seconds)
            waited += poll_seconds
        log_error(f"EA bulk import job {job_id} not terminal within {max_wait_seconds}s", {"status_doc": status_doc})
        raise TimeoutError(f"EA bulk import job {job_id} did not finish within {max_wait_seconds}s")
