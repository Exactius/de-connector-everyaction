import json
import os
from functools import lru_cache

from google.cloud import secretmanager

from src.utils import log_error

GMAIL_SECRET_PROJECT = "815522637671"

# Partner-keyed EA API credentials live as one JSON secret in peppy-castle.
EA_SECRET_PROJECT = os.getenv("EXACTIUS_PROJECT_ID", "peppy-castle-368715")
EA_SECRET_NAME = os.getenv("SECRET_NAME", "everyaction_connector_credentials")


def get_secret() -> str:
    """Get Gmail OAuth credentials JSON from Secret Manager."""
    try:
        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{GMAIL_SECRET_PROJECT}/secrets/gmail_secret/versions/latest"
        response = client.access_secret_version(request={"name": name})
        return response.payload.data.decode("UTF-8")
    except Exception as e:
        log_error("Failed to load credentials", {"error": str(e)})
        raise


def _access_secret(project_id: str, secret_name: str) -> str:
    """Return the latest payload of a secret as text."""
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project_id}/secrets/{secret_name}/versions/latest"
    response = client.access_secret_version(request={"name": name})
    return response.payload.data.decode("UTF-8")


@lru_cache(maxsize=1)
def _load_ea_credentials() -> dict:
    """Load and cache the partner-keyed EA credentials secret."""
    return json.loads(_access_secret(EA_SECRET_PROJECT, EA_SECRET_NAME))


def get_ea_partner_credentials(partner: str) -> dict:
    """Return the EA credentials block for a partner, or raise if missing."""
    creds = _load_ea_credentials().get(partner)
    if not creds:
        raise KeyError(f"EA credentials secret '{EA_SECRET_NAME}' has no entry for partner: {partner}")
    return creds
