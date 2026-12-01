from typing import Dict, Any, Tuple, Optional
import pandas as pd
from datetime import datetime
import traceback
from fastapi import APIRouter, HTTPException, UploadFile, File
from pydantic import BaseModel
import logging
import os
from dotenv import load_dotenv
from google.cloud import bigquery
import io
import base64
import hashlib
import re

from ..utils import (
    TransformationError,
    UploadError,
    log_operation,
    log_error,
    AuthError,
    EmailProcessingError
)
from ..services.bigquery_service import BigQueryService
from ..services.data_transformation_service import DataTransformationService
from ..services.email_service import EmailService
from ..services.auth_service import AuthService
from ..config import settings

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# The free-text notes column in the EA contribution export. The manual UI export
# leaves this field unquoted, so any comma an operator typed into it splits the row
# into extra fields and pandas drops it via on_bad_lines. We merge the surplus back.
EA_NOTES_COLUMN = "Online Reference Number"


def repair_overflow_row(fields, columns):
    """Repair a CSV row that has more fields than expected because an unquoted
    comma in the free-text notes column (``EA_NOTES_COLUMN``) split it apart.

    The surplus fields are merged back into the notes column, then the result is
    validated against structural anchors (numeric Contribution ID, ISO Date
    Received, numeric Amount). If the merge doesn't restore a valid row — meaning
    the extra comma was somewhere we don't understand — returns ``None`` so the
    caller can surface the row instead of guessing.

    Args:
        fields: The parsed fields of the offending row.
        columns: The expected column names, in order.

    Returns:
        A list of len(columns), or ``None`` if it can't be safely repaired.
    """
    if len(fields) <= len(columns) or EA_NOTES_COLUMN not in columns:
        return None

    notes_idx = columns.index(EA_NOTES_COLUMN)
    extra = len(fields) - len(columns)
    merged = (
        fields[:notes_idx]
        + [",".join(fields[notes_idx:notes_idx + extra + 1])]
        + fields[notes_idx + extra + 1:]
    )
    if len(merged) != len(columns):
        return None

    def _value(name):
        return merged[columns.index(name)] if name in columns else ""

    contribution_id = _value("Contribution ID").strip()
    date_received = _value("Date Received").strip()
    amount = _value("Amount").strip()

    if not contribution_id.isdigit():
        return None
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_received):
        return None
    if not re.match(r"^-?\d+(\.\d+)?$", amount):
        return None

    return merged


# Load environment variables
load_dotenv()

# Create test_data directory if it doesn't exist
os.makedirs("test_data", exist_ok=True)

router = APIRouter()

# Health check endpoint
@router.get("/health")
async def health_check():
    return {"status": "healthy"}

# Partner configurations
PARTNER_CONFIGS = {
    'whitestork': {
        'email_name_search_key': 'subject:"EveryAction Scheduled Report - Exactius_Contribution_Report - whitestork"',
        'report_type': 'contribution'
    },
    'whitestork_recurring': {
        'email_name_search_key': 'subject:"EveryAction Scheduled Report - Recurring Commitment Report - whitestork"',
        'report_type': 'recurring_commitment'
    },
    'exactius': {
        'email_name_search_key': 'subject:"EveryAction Scheduled Report - Exactius_Contribution_Report - exactius"',
        'report_type': 'contribution'
    },
    'styt': {
        'email_name_search_key': 'subject:"EveryAction Scheduled Report - Exactius_Styt_Contribution_Report"',
        'report_type': 'contribution'
    }
    # Add more partners as needed
}

class ProcessRequest(BaseModel):
    partner: str
    project_id: str
    dataset: str
    table_name: str
    is_link: bool = False
    email_id: Optional[str] = None
    email_name_search_key: Optional[str] = None
    csv_data: Optional[str] = None  # Base64 encoded CSV data
    source_type: str = "email"  # "email" or "csv"
    csv_filename: Optional[str] = None  # Name of the CSV file to process
    write_mode: str = "replace"  # "replace" (default, drop+recreate) or "append" (with ingestion_timestamp)

@router.post("/process")
async def process_data(request: ProcessRequest):
    """
    Process data from either email attachment or direct CSV upload and upload to BigQuery.
    
    Args:
        request: ProcessRequest containing:
            - partner: Partner name
            - project_id: Google Cloud project ID
            - dataset: BigQuery dataset name
            - table_name: BigQuery table name
            - is_link: Whether to process as link data
            - email_id: Optional email ID to process
            - email_name_search_key: Optional email search key
            - csv_data: Optional base64 encoded CSV data
            - source_type: "email" or "csv" to specify data source
            - csv_filename: Name of the CSV file to process (for csv source_type)
        
    Returns:
        dict: Response with status and message
    """
    try:
        # Rows recovered from / rejected by the bad-line repair (csv path only).
        recovered_ids = []
        skipped_details = []

        # Initialize services
        auth_service = AuthService(request.project_id)
        email_service = EmailService(auth_service)
        transformation_service = DataTransformationService()
        
        # Get email search key from PARTNER_CONFIGS if using email source
        if request.source_type == "email":
            if request.partner not in PARTNER_CONFIGS:
                raise HTTPException(status_code=400, detail=f"Unknown partner: {request.partner}")
                
            # Use the exact search key from PARTNER_CONFIGS
            email_name_search_key = PARTNER_CONFIGS[request.partner]['email_name_search_key']
            print(f"Using configured search key: {email_name_search_key}")
            
            # Get access token
            access_token = auth_service.get_access_token()
            
            # Process email attachments
            attachment_data = await email_service.process_attachments(
                email_to="data.analysis@exacti.us",
                partner=request.partner,
                email_name_search_key=email_name_search_key,
                access_token=access_token
            )
            
            if attachment_data.get("status") == "error":
                raise HTTPException(status_code=400, detail=attachment_data.get("message"))
                
            if not attachment_data.get("data"):
                raise HTTPException(status_code=404, detail="No data found in attachment")

            # Process the data based on report type
            report_type = PARTNER_CONFIGS[request.partner].get('report_type', 'contribution')
            logger.info(f"Processing report type: {report_type}")

            if report_type == 'recurring_commitment':
                # Use recurring commitment transformer (no hashing, drops Contact Name)
                df = transformation_service.transform_recurring_commitment_data(
                    attachment_ids=attachment_data.get("message_ids", []),
                    partner=request.partner,
                    email_name_search_key=email_name_search_key,
                    attachment_data=attachment_data.get("data")
                )
            else:
                # Use standard contribution transformer (with hashing)
                df = transformation_service.transform_data(
                    attachment_ids=attachment_data.get("message_ids", []),
                    partner=request.partner,
                    email_name_search_key=email_name_search_key,
                    attachment_data=attachment_data.get("data")
                )
            
            # Initialize BigQuery service and upload data
            try:
                bq_service = BigQueryService(request.project_id)
                bq_service.upload_data(
                    dataset_name=request.dataset,
                    table_name=request.table_name,
                    data=df,
                    email_name_search_key=email_name_search_key,
                    write_mode=request.write_mode
                )
                logger.info(f"Successfully uploaded {len(df)} rows to BigQuery (write_mode={request.write_mode})")
            except Exception as e:
                logger.error(f"Failed to upload to BigQuery: {str(e)}")
                raise HTTPException(status_code=500, detail=f"Failed to upload to BigQuery: {str(e)}")
            
            # Delete the email after successful processing
            await email_service.delete_email(
                email_name_search_key=email_name_search_key,
                email_to="data.analysis@exacti.us",
                access_token=access_token
            )
            
        elif request.source_type == "csv":
            if not request.csv_filename:
                raise HTTPException(status_code=400, detail="No CSV filename provided")

            # Construct the path to the CSV file
            csv_path = os.path.join("test_data", request.csv_filename)
            if not os.path.exists(csv_path):
                raise HTTPException(status_code=404, detail=f"CSV file not found: {request.csv_filename}")

            # Check if this is a recurring commitment report type
            report_type = PARTNER_CONFIGS.get(request.partner, {}).get('report_type', 'contribution')
            logger.info(f"CSV processing for report type: {report_type}")

            if report_type == 'recurring_commitment':
                # Use the DataTransformationService for recurring commitment
                with open(csv_path, 'r', encoding='utf-8-sig') as f:
                    csv_data = f.read()

                df = transformation_service.transform_recurring_commitment_data(
                    attachment_ids=[],
                    partner=request.partner,
                    email_name_search_key=f"csv_upload_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                    attachment_data=csv_data
                )

                # Upload to BigQuery
                client = bigquery.Client(project=request.project_id)
                dataset_id = f"{request.project_id}.{request.dataset}"
                table_id = f"{dataset_id}.{request.table_name}"

                # Create dataset if it doesn't exist
                try:
                    client.get_dataset(dataset_id)
                except Exception:
                    dataset = bigquery.Dataset(dataset_id)
                    dataset.location = "US"
                    client.create_dataset(dataset, exists_ok=True)

                # Upload the data with WRITE_TRUNCATE
                job_config = bigquery.LoadJobConfig(
                    write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE
                )

                job = client.load_table_from_dataframe(
                    df, table_id, job_config=job_config
                )
                job.result()

                return {
                    "status": "success",
                    "message": f"Successfully processed and uploaded {len(df)} recurring commitment rows"
                }

            # Read the CSV file (contribution report - existing logic)
            try:
                # Auto-detect encoding (UTF-16 or UTF-8)
                encoding = 'utf-8-sig'
                skip_rows = 0

                try:
                    # Try UTF-8 first
                    with open(csv_path, 'r', encoding='utf-8-sig') as f:
                        first_line = f.readline().strip()
                        skip_rows = 1 if first_line.startswith('SEP=') else 0
                except UnicodeDecodeError:
                    # If UTF-8 fails, try UTF-16
                    encoding = 'utf-16'
                    with open(csv_path, 'r', encoding='utf-16') as f:
                        first_line = f.readline().strip()
                        skip_rows = 1 if first_line.startswith('SEP=') else 0

                print(f"Detected encoding: {encoding}")

                # Read the CSV properly using pandas. The python engine lets us
                # capture rows pandas can't parse (instead of silently dropping
                # them) so we can repair and, failing that, report them.
                bad_lines = []
                df = pd.read_csv(
                    csv_path,
                    encoding=encoding,  # Auto-detected encoding
                    engine='python',
                    on_bad_lines=lambda bad: bad_lines.append(bad),
                    skiprows=skip_rows,  # Skip SEP= line if it exists
                    quoting=1,  # QUOTE_ALL
                    dtype=str  # Read all columns as strings initially
                )
                
                # Print the columns we actually got
                print("\nColumns from DataFrame:")
                print(df.columns.tolist())

                # Print first few rows to verify data alignment
                print("\nFirst few rows of raw data:")
                print(df.head()[df.columns[:5]].to_string())  # Just first 5 cols for readability

                # Clean column names first - remove extra spaces
                df.columns = df.columns.str.strip()

                # Recover rows pandas couldn't parse (unquoted commas in the
                # free-text notes column). Anything we can't safely repair is
                # reported so an operator can reconcile it rather than losing it.
                raw_columns = df.columns.tolist()
                recovered_rows = []
                skipped_details = []
                for bad in bad_lines:
                    repaired = repair_overflow_row(bad, raw_columns)
                    if repaired is not None:
                        recovered_rows.append(repaired)
                    else:
                        skipped_details.append({
                            "contribution_id": bad[0] if bad else None,
                            "field_count": len(bad),
                        })

                if recovered_rows:
                    df = pd.concat(
                        [df, pd.DataFrame(recovered_rows, columns=raw_columns)],
                        ignore_index=True,
                    )

                recovered_ids = (
                    [r[raw_columns.index("Contribution ID")] for r in recovered_rows]
                    if "Contribution ID" in raw_columns else []
                )

                if bad_lines:
                    logger.warning(
                        f"CSV had {len(bad_lines)} unparseable line(s): "
                        f"recovered {len(recovered_rows)}, "
                        f"still skipped {len(skipped_details)}"
                    )
                    if recovered_ids:
                        logger.warning(f"Recovered contribution IDs: {recovered_ids}")
                    if skipped_details:
                        logger.warning(f"Unrecoverable rows: {skipped_details}")

                # Create mapping from actual columns to expected columns
                column_mapping = {
                    'Contribution ID': 'contribution_id',
                    'VANID': 'vanid',
                    'Contact Name': 'contact_name',  # Changed from separate first/last name
                    'Date Received': 'date_received',
                    'Amount': 'amount',
                    'Source Code': 'source_code',
                    'Source Code ID': 'source_code_id',
                    'Source Code Path': 'source_code_path',
                    'Designation': 'designation',
                    'Payment Method': 'payment_method',
                    'Remaining Amount': 'remaining_amount',
                    'Financial Batch': 'financial_batch',
                    'utm_medium (Exactius)': 'utm_medium',
                    'utm_source (Exactius)': 'utm_source',
                    'Card Type': 'card_type',
                    'Covered Costs': 'covered_costs',
                    'Covered Costs Amount': 'covered_costs_amount',
                    'First Contribution Date': 'first_contribution_date',
                    'Form ID': 'form_id',
                    'Form Name': 'form_name',
                    'Is Recurring Commitment': 'is_recurring_commitment',
                    'Mailing City': 'mailing_city',
                    'Mailing Country': 'mailing_country',
                    'Mailing State': 'mailing_state',
                    'Online Reference Number': 'online_reference_number',
                    'Personal Email': 'email',
                    'Preferred Phone Number': 'phone',
                    'Status': 'status',
                    'Total Number of Contributions': 'total_number_of_contributions',
                    'Digital Acquisition Data: UTM Campaign': 'digital_utm_campaign',
                    'Digital Acquisition Data: UTM Medium': 'digital_utm_medium',
                    'Digital Acquisition Data: UTM Source': 'digital_utm_source',
                    'utm_adid  (Exactius)': 'utm_adid',
                    'utm_campaign (Exactius)': 'utm_campaign',
                    'uqaid  to  Facebook Ad ID (Exactius)': 'facebook_adid',
                    # Legacy columns
                    'Legacy: FR UTM Campaign': 'legacy_fr_utm_campaign',
                    'Legacy: FR UTM Content': 'legacy_fr_utm_content',
                    'Legacy: FR UTM Medium': 'legacy_fr_utm_medium',
                    'Legacy: FR UTM Source': 'legacy_fr_utm_source',
                    'Legacy: FR UTM Term': 'legacy_fr_utm_term',
                    'Channel': 'channel',
                    'Online Form Campaign Type': 'online_form_campaign_type',
                    'Via Main Domain  to  vmd  to  (Exactius)': 'via_main_domain_vmd_exactius',
                    'Digital Acquisition Data: AdSet': 'digital_acquisition_data_adset',
                    'Digital Acquisition Data: Channel': 'digital_acquisition_data_channel',
                    'Digital Acquisition Data: Channel Type': 'digital_acquisition_data_channel_type',
                    'Digital Acquisition Data: Device': 'digital_acquisition_data_device',
                    'Time Created': 'time_created',
                    'Mailing Zip/Postal': 'mailing_zip',
                    'Recurring Commitment ID': 'recurring_commitment_id'
                }
                
                # Rename columns using the mapping
                print("\nRenaming columns...")
                renamed_count = 0
                for old_name, new_name in column_mapping.items():
                    if old_name in df.columns:
                        renamed_count += 1
                        print(f"  Renaming: '{old_name}' -> '{new_name}'")

                df = df.rename(columns=column_mapping)
                print(f"Total columns renamed: {renamed_count} out of {len(column_mapping)}")

                print("\nColumns after renaming:")
                print(df.columns.tolist()[:10])  # Show first 10 columns

                # Split Contact Name into first_name and last_name
                if 'contact_name' in df.columns:
                    # Remove quotes and split
                    df['contact_name'] = df['contact_name'].str.strip('"')
                    name_parts = df['contact_name'].str.split(', ', n=1, expand=True)
                    df['last_name'] = name_parts[0] if 0 in name_parts.columns else ''
                    df['first_name'] = name_parts[1] if 1 in name_parts.columns else ''
                    # Drop the original contact_name column
                    df = df.drop('contact_name', axis=1)
                    print("\nSplit Contact Name into first_name and last_name")

                # Hash sensitive fields
                def hash_value(value):
                    if pd.isna(value) or value == '':
                        return ''
                    return hashlib.sha256(str(value).strip().lower().encode()).hexdigest()

                # Hash sensitive fields
                sensitive_fields = ['email', 'phone', 'last_name', 'first_name']
                for field in sensitive_fields:
                    if field in df.columns:
                        df[field] = df[field].apply(hash_value)
                        print(f"\nHashed {field}")
                        print(f"Sample values for {field}:")
                        print(df[field].head())
                
                # Convert dates to MM/DD/YYYY format
                date_columns = ['date_received', 'first_contribution_date']
                for date_col in date_columns:
                    if date_col in df.columns:
                        try:
                            # First handle numeric dates (Excel dates)
                            def convert_excel_date(x):
                                try:
                                    # Check if the value is numeric
                                    if pd.notna(x) and str(x).replace('.', '').isdigit():
                                        # Convert Excel date number to datetime
                                        return pd.to_datetime('1899-12-30') + pd.Timedelta(days=float(x))
                                    return x
                                except:
                                    return x
                            
                            # Convert Excel dates first
                            df[date_col] = df[date_col].apply(convert_excel_date)
                            
                            # Then convert to datetime
                            df[date_col] = pd.to_datetime(df[date_col], errors='coerce')
                            
                            # Finally format to MM/DD/YYYY
                            df[date_col] = df[date_col].dt.strftime('%m/%d/%Y')
                            
                            print(f"\nConverted {date_col} to MM/DD/YYYY format")
                            print(f"Sample values for {date_col}:")
                            print(df[date_col].head())
                            
                            # Check for NaN values
                            nan_count = df[date_col].isna().sum()
                            print(f"\nNumber of NaN values in {date_col}: {nan_count}")
                            if nan_count > 0:
                                print("\nSample rows with NaN values:")
                                print(df[df[date_col].isna()][['contribution_id', date_col]].head())
                                
                        except Exception as e:
                            print(f"Warning: Could not convert {date_col}: {str(e)}")
                            # Keep original values if conversion fails
                            pass
                
                print("\nAfter hashing sensitive fields and date conversion (Top 5 rows):")
                print("==========================================")
                print(df.head().to_string())
                
                # Don't reorder columns - keep all existing columns
                # Just ensure required columns exist
                required_columns = [
                    'contribution_id', 'vanid', 'date_received', 'amount',
                    'email', 'phone', 'last_name', 'first_name'
                ]

                for col in required_columns:
                    if col not in df.columns:
                        print(f"Warning: Required column {col} not found, adding with empty values")
                        df[col] = ''

                print(f"\nDataFrame has {len(df.columns)} columns after processing")
                print("\nFinal Data (Top 5 rows):")
                print("=====================")
                print(df.head().to_string())
                print("\nFinal Columns:")
                print(df.columns.tolist())
                
                # Ensure all columns are strings except processed_at
                for col in df.columns:
                    if col != 'processed_at':
                        df[col] = df[col].astype(str)
                
                # Add required columns if they don't exist
                df['processed_at'] = pd.Timestamp.now()  # Use pandas Timestamp for datetime
                df['partner'] = request.partner
                df['email_name_search_key'] = f"direct_upload_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

                # Set id field - check if contribution_id exists
                if 'contribution_id' in df.columns:
                    df['id'] = df['contribution_id']
                else:
                    print("WARNING: contribution_id column not found, using row index for id")
                    df['id'] = df.index.astype(str)
                
                # Print detailed DataFrame information
                print("\nDataFrame Information:")
                print("=====================")
                print(f"Shape: {df.shape}")
                print("\nColumns:")
                for col in df.columns:
                    print(f"- {col}")
                print("\nFirst few rows:")
                print(df.head())
                print("\nData types:")
                print(df.dtypes)
                
                # Check for empty or problematic columns
                empty_cols = df.columns[df.isna().all()].tolist()
                if empty_cols:
                    print("\nEmpty columns found:", empty_cols)
                
                # Check for columns with all zeros or empty strings
                zero_cols = []
                for col in df.columns:
                    if df[col].dtype in ['int64', 'float64']:
                        if (df[col] == 0).all():
                            zero_cols.append(col)
                    elif df[col].dtype == 'object':
                        if (df[col] == '').all():
                            zero_cols.append(col)
                if zero_cols:
                    print("\nColumns with all zeros or empty strings:", zero_cols)
                
                # Clean column names for BigQuery
                df.columns = [col.replace(' ', '_').replace('-', '_').replace('(', '').replace(')', '').replace('.', '_') for col in df.columns]
                
                # Upload to BigQuery
                client = bigquery.Client(project=request.project_id)
                dataset_id = f"{request.project_id}.{request.dataset}"
                table_id = f"{dataset_id}.{request.table_name}"
                
                # Create dataset if it doesn't exist
                try:
                    client.get_dataset(dataset_id)
                except Exception:
                    dataset = bigquery.Dataset(dataset_id)
                    dataset.location = "US"
                    client.create_dataset(dataset, exists_ok=True)
                
                # Handle write mode
                if request.write_mode == "append":
                    print(f"Appending data to {table_id}")
                    df['ingestion_timestamp'] = pd.Timestamp.now(tz='UTC')
                    write_disposition = bigquery.WriteDisposition.WRITE_APPEND
                else:
                    # Replace mode: delete and recreate
                    try:
                        client.delete_table(table_id)
                        print(f"Deleted existing table {table_id}")
                    except Exception as e:
                        print(f"Table {table_id} does not exist or could not be deleted: {str(e)}")
                    write_disposition = bigquery.WriteDisposition.WRITE_TRUNCATE

                # Upload the data
                job_config = bigquery.LoadJobConfig(
                    write_disposition=write_disposition,
                    schema_update_options=(
                        [bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION]
                        if request.write_mode == "append" else None
                    )
                )
                
                job = client.load_table_from_dataframe(
                    df, table_id, job_config=job_config
                )
                job.result()
                
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Error reading CSV file: {str(e)}")
            
        else:
            raise HTTPException(status_code=400, detail=f"Invalid source_type: {request.source_type}")
        
        return {
            "status": "success",
            "message": f"Successfully processed and uploaded {len(df)} rows",
            "recovered_rows": len(recovered_ids),
            "recovered_contribution_ids": recovered_ids,
            "skipped_rows": len(skipped_details),
            "skipped_details": skipped_details,
        }

    except HTTPException:
        raise
    except (UploadError, TransformationError, AuthError, EmailProcessingError) as e:
        log_error("Error processing data", {"error": str(e)})
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        log_error("Unexpected error", {"error": str(e), "traceback": traceback.format_exc()})
        raise HTTPException(status_code=500, detail=f"Unexpected error: {type(e).__name__}: {e}")

@router.post("/process-csv")
async def process_csv_file(
    file: UploadFile = File(...),
    partner: str = None,
    project_id: str = None,
    dataset: str = None,
    table_name: str = None,
    is_link: bool = False
):
    """
    Process a CSV file directly and upload to BigQuery.
    
    Args:
        file: CSV file to process
        partner: Partner name
        project_id: Google Cloud project ID
        dataset: BigQuery dataset name
        table_name: BigQuery table name
        is_link: Whether to process as link data
        
    Returns:
        dict: Response with status and message
    """
    try:
        if not all([partner, project_id, dataset, table_name]):
            raise HTTPException(status_code=400, detail="Missing required parameters")
            
        # Initialize services
        transformation_service = DataTransformationService()
        
        # Read CSV file
        contents = await file.read()
        df = pd.read_csv(io.BytesIO(contents))
        
        # Transform the data
        df = transformation_service.transform_data(
            attachment_ids=[],  # No attachment IDs for direct upload
            partner=partner,
            email_name_search_key=f"direct_upload_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
            attachment_data=df.to_csv(index=False)  # Convert DataFrame to CSV string
        )
        
        # Clean column names for BigQuery
        df.columns = [col.replace(' ', '_').replace('-', '_').replace('(', '').replace(')', '').replace('.', '_') for col in df.columns]
        
        # Upload to BigQuery
        client = bigquery.Client(project=project_id)
        dataset_id = f"{project_id}.{dataset}"
        table_id = f"{dataset_id}.{table_name}"
        
        # Create dataset if it doesn't exist
        try:
            client.get_dataset(dataset_id)
        except Exception:
            dataset = bigquery.Dataset(dataset_id)
            dataset.location = "US"
            client.create_dataset(dataset, exists_ok=True)
        
        # Delete table if it exists
        try:
            client.delete_table(table_id)
            print(f"Deleted existing table {table_id}")
        except Exception as e:
            print(f"Table {table_id} does not exist or could not be deleted: {str(e)}")
        
        # Upload the data
        job_config = bigquery.LoadJobConfig(
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE
        )
        
        job = client.load_table_from_dataframe(
            df, table_id, job_config=job_config
        )
        job.result()
        
        return {
            "status": "success",
            "message": f"Successfully processed and uploaded {len(df)} rows"
        }
        
    except Exception as e:
        log_error("Error processing CSV file", {"error": str(e)})
        raise HTTPException(status_code=500, detail=str(e))

if __name__ == "__main__":
    uvicorn.run(router, host="0.0.0.0", port=8000)

def process_email_attachments(
    project_id: str,
    dataset_name: str,
    table_name: str,
    partner: str,
    email_name_search_key: str,
    email_to: str,
    is_link: bool = False
) -> Tuple[bool, str]:
    """
    Process data from email attachments and upload to BigQuery.
    
    Args:
        project_id: Google Cloud project ID
        dataset_name: BigQuery dataset name
        table_name: BigQuery table name
        partner: Partner identifier
        email_name_search_key: Email search key for filtering
        email_to: Email address to process
        is_link: Whether to process as link data
        
    Returns:
        Tuple of (success, message)
    """
    try:
        print(f"Starting process_email_attachments with params: project_id={project_id}, dataset={dataset_name}, table={table_name}, partner={partner}, search_key={email_name_search_key}, email={email_to}, is_link={is_link}")
        
        # Log start of processing
        log_operation("process_start", {
            "project": project_id,
            "dataset": dataset_name,
            "table": table_name,
            "partner": partner,
            "search_key": email_name_search_key,
            "email_to": email_to,
            "is_link": is_link
        })
        
        # Initialize services
        print("Initializing services...")
        try:
            bq_service = BigQueryService(project_id)
            transform_service = DataTransformationService()
            auth_service = AuthService(project_id)
            email_service = EmailService(auth_service)
            print("Services initialized successfully")
        except Exception as e:
            print(f"Failed to initialize services: {str(e)}")
            raise
            
        # Get access token
        print("Getting access token...")
        try:
            access_token = auth_service.get_access_token()
            print("Access token obtained successfully")
            print(f"Token: {access_token[:10]}...")  # Print first 10 chars for verification
        except Exception as e:
            print(f"Failed to get access token: {str(e)}")
            raise
            
        # Process email attachments
        print("Processing email attachments...")
        try:
            attachment_data = email_service.process_attachments(
                email_to=email_to,
                partner=partner,
                email_name_search_key=email_name_search_key,
                access_token=access_token
            )
            
            if attachment_data.get("status") == "error":
                logger.error(f"Failed to process attachments: {attachment_data.get('message')}")
                return False, attachment_data.get("message")
            
            if not attachment_data.get("data"):
                print("No data found in attachment")
                return False, "No data found in attachment"
            
            # Transform data
            print("Transforming data...")
            try:
                if is_link:
                    df = transform_service.transform_link_data(
                        attachment_ids=attachment_data.get("message_ids", []),
                        email_name_search_key=email_name_search_key
                    )
                else:
                    df = transform_service.transform_data(
                        attachment_ids=attachment_data.get("message_ids", []),
                        partner=partner,
                        email_name_search_key=email_name_search_key,
                        attachment_data=attachment_data.get("data")
                    )
                print(f"Data transformed successfully, shape: {df.shape}")
            except Exception as e:
                print(f"Failed to transform data: {str(e)}")
                raise
            
            # Clean column names for BigQuery
            df.columns = [col.replace(' ', '_').replace('-', '_').replace('(', '').replace(')', '').replace('.', '_') for col in df.columns]
            
            # Upload to BigQuery
            print("Uploading to BigQuery...")
            try:
                bq_service.upload_data(
                    dataset_name=dataset_name,
                    table_name=table_name,
                    data=df,
                    email_name_search_key=email_name_search_key
                )
                print("Upload complete")
            except Exception as e:
                print(f"Failed to upload to BigQuery: {str(e)}")
                raise
            
            # Log success
            log_operation("process_complete", {
                "project": project_id,
                "dataset": dataset_name,
                "table": table_name,
                "partner": partner,
                "search_key": email_name_search_key,
                "email_to": email_to,
                "num_rows": len(df)
            })
            
            return True, "Data processed and uploaded successfully"
            
        except Exception as e:
            print(f"Failed to process attachments: {str(e)}")
            raise
        
    except TransformationError as e:
        error_msg = f"Failed to process data: {str(e)}\n{traceback.format_exc()}"
        print(error_msg)
        log_error(e, {
            "project": project_id,
            "dataset": dataset_name,
            "table": table_name,
            "partner": partner,
            "search_key": email_name_search_key,
            "email_to": email_to
        })
        return False, error_msg
        
    except UploadError as e:
        error_msg = f"Failed to upload data: {str(e)}\n{traceback.format_exc()}"
        print(error_msg)
        log_error(e, {
            "project": project_id,
            "dataset": dataset_name,
            "table": table_name,
            "partner": partner,
            "search_key": email_name_search_key,
            "email_to": email_to
        })
        return False, error_msg
        
    except Exception as e:
        error_msg = f"Unexpected error: {str(e)}\n{traceback.format_exc()}"
        print(error_msg)
        log_error(e, {
            "project": project_id,
            "dataset": dataset_name,
            "table": table_name,
            "partner": partner,
            "search_key": email_name_search_key,
            "email_to": email_to
        })
        return False, error_msg 