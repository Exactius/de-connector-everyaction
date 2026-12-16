import gzip
import hashlib
import os
import shutil
import tempfile
import traceback

import httpx
from fastapi import APIRouter, HTTPException
from google.cloud import bigquery
from pydantic import BaseModel

from ..services.secret_service import get_ea_partner_credentials
from ..utils import log_error, log_operation

router = APIRouter()

FEED_BASE = "https://operationwhitestork.us/api/feed/v1"
FEED_TIMEOUT = 120
DOWNLOAD_TIMEOUT = 300

# Operation White Stork nightly feed -> partner bronze (full replace, raw-verbatim all-STRING).
EA_FEED_CONFIGS = {
    "whitestork": {
        "datasets": {
            "contributions": "bronze.ea_contributions",
            "donors": "bronze.ea_donors",
            "recurring_commitments": "bronze.ea_recurring_commitments",
            "recurring_installments": "bronze.ea_recurring_installments",
        },
    },
}


class IngestFeedRequest(BaseModel):
    partner: str
    project_id: str


def _feed_get(path: str, token: str) -> dict:
    """GET a feed endpoint with the Bearer API key."""
    with httpx.Client(timeout=FEED_TIMEOUT) as client:
        response = client.get(
            f"{FEED_BASE}{path}",
            headers={"accept": "application/json", "authorization": f"Bearer {token}"},
        )
    response.raise_for_status()
    return response.json()


def _download(url: str, dest: str) -> str:
    """Stream a signed-URL file to disk, returning its SHA-256 hex."""
    sha = hashlib.sha256()
    with httpx.stream("GET", url, timeout=DOWNLOAD_TIMEOUT) as response:
        response.raise_for_status()
        with open(dest, "wb") as out:
            for chunk in response.iter_bytes(1 << 20):
                out.write(chunk)
                sha.update(chunk)
    return sha.hexdigest()


def _load_gz_csv(bq_client: bigquery.Client, gz_path: str, table_fqn: str) -> int:
    """Decompress a gzipped CSV and WRITE_TRUNCATE it into BQ as all-STRING (raw verbatim)."""
    csv_path = gz_path[:-3]
    with gzip.open(gz_path, "rb") as fin, open(csv_path, "wb") as fout:
        shutil.copyfileobj(fin, fout)
    with open(csv_path, "r", encoding="utf-8", newline="") as fh:
        header = fh.readline().rstrip("\r\n")
    columns = [c.strip().strip('"') for c in header.split(",")]
    job_config = bigquery.LoadJobConfig(
        source_format=bigquery.SourceFormat.CSV,
        skip_leading_rows=1,
        schema=[bigquery.SchemaField(c, "STRING") for c in columns],
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        allow_quoted_newlines=True,
        field_delimiter=",",
    )
    with open(csv_path, "rb") as fh:
        job = bq_client.load_table_from_file(fh, table_fqn, job_config=job_config)
    job.result()
    return job.output_rows


@router.post("/ingest_ea_feed")
def ingest_ea_feed(request: IngestFeedRequest):
    """Pull the Operation White Stork nightly snapshot and full-replace the partner's bronze.ea_* tables."""
    cfg = EA_FEED_CONFIGS.get(request.partner)
    if not cfg:
        raise HTTPException(status_code=400, detail=f"No EA feed config for partner: {request.partner}")

    try:
        token = get_ea_partner_credentials(request.partner)["ws_feed_api_key"]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load WS feed credentials: {e}")

    try:
        status = _feed_get("/status", token)
        snap = status["snapshot"]
        night, feed_status = snap["night"], snap["status"]
        datasets_meta = snap.get("datasets", {})
        log_operation(
            f"EA feed status: night={night} status={feed_status}",
            {"night": night, "status": feed_status, "missing_parts": snap.get("missing_parts")},
        )

        snapshot = _feed_get("/snapshot", token)
        files = snapshot.get("files", {})
        bq_client = bigquery.Client(project=request.project_id)
        loaded = {}
        with tempfile.TemporaryDirectory() as tmp:
            for name, table in cfg["datasets"].items():
                f = files.get(name)
                if not f:
                    raise RuntimeError(f"snapshot missing file for dataset: {name}")
                gz_path = os.path.join(tmp, f"{name}.csv.gz")
                got_sha = _download(f["url"], gz_path)
                meta = datasets_meta.get(name, {})
                exp_sha = (meta.get("sha256") or f.get("sha256") or "").lower()
                if exp_sha and got_sha.lower() != exp_sha:
                    raise RuntimeError(f"{name}: sha256 mismatch (got {got_sha}, expected {exp_sha})")

                table_fqn = f"{request.project_id}.{table}"
                rows = _load_gz_csv(bq_client, gz_path, table_fqn)
                exp_rows = meta.get("rows")
                if exp_rows is not None and rows != exp_rows:
                    raise RuntimeError(f"{name}: loaded {rows} rows, expected {exp_rows}")
                loaded[name] = rows
                log_operation(f"EA feed loaded {name}: {rows} rows", {"dataset": name, "rows": rows, "table": table})
    except HTTPException:
        raise
    except Exception as e:
        log_error(e, {"where": "ingest_ea_feed", "partner": request.partner, "traceback": traceback.format_exc()})
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")

    return {"status": "success", "night": night, "feed_status": feed_status, "loaded": loaded}
