import datetime
import io
import traceback
import zipfile

import pandas as pd
from fastapi import APIRouter, HTTPException
from google.auth import default as google_auth_default
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.cloud import bigquery, storage
from pydantic import BaseModel

from ..services.ea_api_service import EAApiService
from ..services.secret_service import get_ea_partner_credentials
from ..utils import log_error, log_operation

router = APIRouter()

# Partner-keyed write-back config: BQ source + EA custom-field mapping.
EA_WRITE_CONFIGS = {
    "whitestork": {
        "source_table": "prod_silver.ws_upload_ea",
        "resource_type": "Contributions",
        "key_column": "contribution_id",
        "key_header": "ContactsContributionID",
        "field_mappings": {
            "CF2910": "channel",
            "CF2911": "channel_type",
            "CF2912": "device",
            "CF2913": "adset_name",
            "CF2914": "campaign",
            "CF2915": "medium",
            "CF2916": "source",
        },
        "gcs_bucket": "ws_ea_upload",
    },
}

SIGNED_URL_TTL = datetime.timedelta(hours=1)
CSV_NAME = "contribution_data.csv"


class PushContributionRequest(BaseModel):
    partner: str
    project_id: str


def _build_query(cfg: dict, project_id: str) -> str:
    """Select the key column (aliased to EA's contribution id) plus the mapped attribution columns."""
    columns = ", ".join(f"`{col}`" for col in cfg["field_mappings"].values())
    return (
        f"SELECT {cfg['key_column']} AS {cfg['key_header']}, {columns} "
        f"FROM `{project_id}.{cfg['source_table']}`"
    )


def _zip_csv(df: pd.DataFrame) -> bytes:
    """Return a zip archive containing the dataframe as a single CSV."""
    csv_bytes = df.to_csv(index=False).encode("utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(CSV_NAME, csv_bytes)
    return buffer.getvalue()


def _upload_signed(bucket_name: str, blob_name: str, data: bytes) -> str:
    """Upload to a private bucket and return a short-lived V4 signed GET URL."""
    storage_client = storage.Client()
    blob = storage_client.bucket(bucket_name).blob(blob_name)
    blob.upload_from_string(data, content_type="application/zip")
    credentials, _ = google_auth_default()
    credentials.refresh(GoogleAuthRequest())
    return blob.generate_signed_url(
        version="v4",
        expiration=SIGNED_URL_TTL,
        method="GET",
        service_account_email=credentials.service_account_email,
        access_token=credentials.token,
    )


def _build_payload(cfg: dict, source_url: str) -> dict:
    """Build the EA bulkImportJobs payload for an EditContributionData load."""
    columns = [{"name": cfg["key_header"]}] + [{"name": col} for col in cfg["field_mappings"].values()]
    field_value_mappings = [{"fieldName": cf, "columnName": col} for cf, col in cfg["field_mappings"].items()]
    return {
        "description": "Exactius attribution write-back",
        "file": {
            "fileName": CSV_NAME,
            "hasHeader": True,
            "hasQuotes": False,
            "sourceUrl": source_url,
            "columns": columns,
            "columnDelimiter": "Csv",
        },
        "actions": [
            {
                "resultFileSizeKbLimit": 9000,
                "resourceType": cfg["resource_type"],
                "actionType": "loadMappedFile",
                "mappingTypes": [
                    {"name": "EditContributionData", "fieldValueMappings": field_value_mappings}
                ],
            }
        ],
    }


@router.post("/push_contribution_data")
def push_contribution_data(request: PushContributionRequest):
    """Push attribution custom fields from BigQuery into EveryAction via bulkImportJobs."""
    cfg = EA_WRITE_CONFIGS.get(request.partner)
    if not cfg:
        raise HTTPException(status_code=400, detail=f"No EA write config for partner: {request.partner}")

    try:
        auth_token = get_ea_partner_credentials(request.partner)["ea_api_token"]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load EA credentials: {e}")

    try:
        bq_client = bigquery.Client(project=request.project_id)
        df = bq_client.query(_build_query(cfg, request.project_id)).to_dataframe()
        if df.empty:
            raise HTTPException(status_code=404, detail=f"No rows in {request.project_id}.{cfg['source_table']}")
        log_operation(f"EA write: {len(df)} rows read", {"partner": request.partner, "rows": len(df)})

        blob_name = f"ea_upload/{request.partner}_{datetime.datetime.utcnow():%Y%m%dT%H%M%S}.zip"
        log_operation("EA write: uploading + signing URL", {"blob": blob_name})
        source_url = _upload_signed(cfg["gcs_bucket"], blob_name, _zip_csv(df))
        log_operation("EA write: signed URL ready, creating job", {"partner": request.partner})

        ea = EAApiService(auth_token=auth_token)
        job_id = ea.create_bulk_import_job(_build_payload(cfg, source_url))
        log_operation(f"EA bulk import job created: {job_id}", {"job_id": job_id, "rows": len(df), "partner": request.partner})
        try:
            status_doc = ea.wait_for_completion(job_id, poll_seconds=20, max_wait_seconds=180)
        except TimeoutError:
            log_operation(f"EA bulk import job {job_id} accepted, still processing; EA completes server-side",
                          {"job_id": job_id, "rows": len(df), "partner": request.partner})
            return {"status": "accepted", "job_id": job_id, "rows": len(df), "ea_status": "InProgress"}
    except HTTPException:
        raise
    except Exception as e:
        log_error(e, {"where": "push_contribution_data", "partner": request.partner, "traceback": traceback.format_exc()})
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")

    status = status_doc.get("status")
    if status not in ("Completed", "Complete", "CompletedWithErrors"):
        log_error("EA bulk import did not complete", {"job_id": job_id, "status_doc": status_doc})
        raise HTTPException(status_code=502, detail=f"EA bulk import job {job_id} ended as {status}")
    if status == "CompletedWithErrors":
        log_operation(f"EA bulk import job {job_id} completed with row-level errors", {"status_doc": status_doc})

    return {"status": "success", "job_id": job_id, "rows": len(df), "ea_status": status, "result_files": status_doc.get("resultFiles")}
