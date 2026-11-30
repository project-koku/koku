"""Small BigQuery REST API client used by Koku's GCP integration."""
import base64
import datetime
import decimal
import json

import google.auth
import httplib2
from googleapiclient import discovery
from googleapiclient.errors import HttpError


BIGQUERY_SCOPE = "https://www.googleapis.com/auth/bigquery"
HTTP_REQUEST_RETRIES = 3


def _decode_boolean(value):
    return value if isinstance(value, bool) else value.lower() == "true"


def _decode_timestamp(value):
    value = str(value)
    try:
        timestamp = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        epoch_microseconds = int(decimal.Decimal(value) * 1_000_000)
        timestamp = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(
            microseconds=epoch_microseconds
        )
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)
    return timestamp.astimezone(datetime.timezone.utc)


def _decode_json(value):
    return json.loads(value) if isinstance(value, str) else value


_FIELD_DECODERS = {
    "INTEGER": int,
    "INT64": int,
    "FLOAT": float,
    "FLOAT64": float,
    "NUMERIC": decimal.Decimal,
    "BIGNUMERIC": decimal.Decimal,
    "BOOLEAN": _decode_boolean,
    "BOOL": _decode_boolean,
    "DATE": datetime.date.fromisoformat,
    "DATETIME": datetime.datetime.fromisoformat,
    "TIMESTAMP": _decode_timestamp,
    "TIME": datetime.time.fromisoformat,
    "BYTES": base64.b64decode,
    "JSON": _decode_json,
}


class BigQueryRESTError(Exception):
    """An error returned by the BigQuery REST API."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class BigQueryRow(list):
    """A query row that supports both positional and named field access."""

    def __init__(self, fields, values):
        super().__init__(values)
        self._by_name = dict(zip(fields, values))

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._by_name[key]
        return super().__getitem__(key)

    def get(self, key, default=None):
        return self._by_name.get(key, default)


class BigQueryRESTClient:
    """Use the BigQuery JSON REST API with Application Default Credentials."""

    def __init__(self, project_id=None):
        credentials, default_project_id = google.auth.default(scopes=[BIGQUERY_SCOPE])
        self.project_id = project_id or default_project_id
        if not self.project_id:
            raise ValueError("Could not determine the Google Cloud project for BigQuery requests.")
        self.service = discovery.build("bigquery", "v2", credentials=credentials, cache_discovery=False)

    def list_tables(self, dataset):
        """Return all table references in a dataset, following REST page tokens."""
        project_id, dataset_id = self._dataset_reference(dataset)
        tables = []
        page_token = None
        while True:
            request_args = {"projectId": project_id, "datasetId": dataset_id, "maxResults": 1000}
            if page_token:
                request_args["pageToken"] = page_token
            request = self.service.tables().list(**request_args)
            response = self._execute(request)
            tables.extend(response.get("tables", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                return tables

    def get_table(self, dataset, table_id):
        """Return the BigQuery table resource for a table in a dataset."""
        project_id, dataset_id = self._dataset_reference(dataset)
        request = self.service.tables().get(projectId=project_id, datasetId=dataset_id, tableId=table_id)
        return self._execute(request)

    def query(self, sql, query_parameters=None):
        """Run a standard SQL query and return a page-backed row iterator."""
        body = {"query": sql, "useLegacySql": False, "timeoutMs": 10000}
        if query_parameters:
            body["parameterMode"] = "NAMED"
            body["queryParameters"] = [self._query_parameter(parameter) for parameter in query_parameters]

        response = self._execute(self.service.jobs().query(projectId=self.project_id, body=body))
        job_reference = response.get("jobReference", {})
        job_location = response.get("location") or job_reference.get("location")
        while not response.get("jobComplete", True):
            job_id = job_reference.get("jobId")
            project_id = job_reference.get("projectId", self.project_id)
            if not job_id:
                raise BigQueryRESTError("BigQuery query response did not include a job ID.")
            request_args = {"projectId": project_id, "jobId": job_id, "timeoutMs": 10000}
            location = job_reference.get("location") or response.get("location") or job_location
            if location:
                request_args["location"] = location
            response = self._execute(self.service.jobs().getQueryResults(**request_args))
            job_reference = response.get("jobReference", job_reference)
            job_location = response.get("location") or job_reference.get("location") or job_location

        schema = response.get("schema", {}).get("fields", [])
        return self._iter_query_rows(response, job_reference, schema, job_location)

    def _iter_query_rows(self, response, job_reference, schema, job_location):
        fields = [field.get("name") for field in schema]
        while True:
            for row in response.get("rows", []):
                cells = row.get("f", [])
                values = [
                    self._decode_field(field, cells[index].get("v")) if index < len(cells) else None
                    for index, field in enumerate(schema)
                ]
                yield BigQueryRow(fields, values)

            page_token = response.get("pageToken")
            if not page_token:
                return
            job_id = job_reference.get("jobId")
            if not job_id:
                raise BigQueryRESTError("BigQuery query results included a page token but no job ID.")
            request_args = {
                "projectId": job_reference.get("projectId", self.project_id),
                "jobId": job_id,
                "pageToken": page_token,
            }
            location = job_reference.get("location") or job_location
            if location:
                request_args["location"] = location
            response = self._execute(self.service.jobs().getQueryResults(**request_args))
            schema = response.get("schema", {}).get("fields", schema)
            fields = [field.get("name") for field in schema]

    def _dataset_reference(self, dataset):
        normalized = dataset.replace(":", ".")
        parts = normalized.split(".")
        if len(parts) == 1:
            project_id, dataset_id = self.project_id, parts[0]
        elif len(parts) == 2 and all(parts):
            project_id, dataset_id = parts
        else:
            raise ValueError(f"Invalid BigQuery dataset ID: {dataset}")
        if not project_id or not dataset_id:
            raise ValueError(f"Invalid BigQuery dataset ID: {dataset}")
        return project_id, dataset_id

    @staticmethod
    def _query_parameter(parameter):
        name, type_name, value = parameter
        if value is None:
            raise ValueError(f"BigQuery query parameter {name!r} cannot be None.")
        if isinstance(value, (datetime.date, datetime.datetime)):
            value = value.isoformat()
        elif isinstance(value, bool):
            value = "true" if value else "false"
        else:
            value = str(value)
        return {
            "name": name,
            "parameterType": {"type": type_name},
            "parameterValue": {"value": value},
        }

    @staticmethod
    def _decode_field(field, value):
        if value is None:
            return None
        if field.get("mode") == "REPEATED":
            return [BigQueryRESTClient._decode_scalar(field, entry.get("v")) for entry in value]
        return BigQueryRESTClient._decode_scalar(field, value)

    @staticmethod
    def _decode_scalar(field, value):
        if value is None:
            return None
        field_type = field.get("type", "STRING").upper()
        if field_type in ("RECORD", "STRUCT"):
            nested_fields = field.get("fields", [])
            nested_cells = value.get("f", [])
            return {
                nested_field["name"]: BigQueryRESTClient._decode_field(nested_field, nested_cells[index].get("v"))
                for index, nested_field in enumerate(nested_fields)
                if index < len(nested_cells)
            }
        decoder = _FIELD_DECODERS.get(field_type)
        return decoder(value) if decoder else value

    @staticmethod
    def _execute(request):
        try:
            return request.execute(num_retries=HTTP_REQUEST_RETRIES)
        except HttpError as error:
            message = error._get_reason()
            try:
                details = json.loads(error.content.decode("utf-8"))
                message = details.get("error", {}).get("message", message)
            except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
                pass
            raise BigQueryRESTError(message, getattr(error.resp, "status", None)) from error
        except (httplib2.HttpLib2Error, OSError) as error:
            raise BigQueryRESTError(f"BigQuery request failed due to a transport error: {error}") from error
