#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""DEBUG/IQE-only endpoint to force the OCP size-split retry failure mode.

Simulates the customer path where part ``.0`` parquet already exists, the
``s3_parquet_cleared_tracker`` short-circuit is empty, and sibling parts are
reprocessed. On the buggy hour-dedup path equal-hours siblings raise
``ReportsAlreadyProcessed`` and are not rewritten.
"""
from __future__ import annotations

import logging
import re
import tempfile
from datetime import date
from http import HTTPStatus
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view
from rest_framework.decorators import permission_classes
from rest_framework.decorators import renderer_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.settings import api_settings

from api.common import log_json
from api.provider.models import Provider
from api.utils import DateHelper
from common.queues import get_customer_queue
from common.queues import PriorityQueue
from masu.config import Config
from masu.database.report_manifest_db_accessor import ReportManifestDBAccessor
from masu.processor.parquet.parquet_report_processor import ParquetReportProcessor
from masu.processor.parquet.parquet_report_processor import ReportsAlreadyProcessed
from masu.processor.tasks import update_summary_tables
from masu.util.aws.common import _get_s3_objects
from masu.util.aws.common import delete_s3_objects
from masu.util.aws.common import get_s3_resource
from masu.util.common import get_path_prefix
from reporting_common.models import CostUsageReportManifest

LOG = logging.getLogger(__name__)

# CSV: pod_usage.2026-11-27.75.1
# Raw parquet: pod_usage.2026-11-27.75.1_0
# Daily parquet: pod_usage.2026-11-27.75.1_daily_0
_DAILY_SPLIT_RE = re.compile(
    r"^(?P<report_type>[^.]+)\.(?P<date>\d{4}-\d{2}-\d{2})\."
    r"(?P<manifest_id>\d+)\.(?P<counter>\d+)(?:_(?:daily_)?\d+)?$"
)

# Focus on pod_usage; that is where split-payload pod loss shows up in IQE.
_REPORT_TYPES = ("pod_usage",)


def _parse_daily_stem(filename: str) -> re.Match | None:
    return _DAILY_SPLIT_RE.match(Path(filename).stem)


def _schema_for_provider(provider: Provider) -> str:
    return provider.account.get("schema_name") or provider.customer.schema_name


def _resolve_manifest(provider_uuid: str, manifest_id: str | None) -> CostUsageReportManifest | None:
    if manifest_id is not None:
        try:
            manifest = CostUsageReportManifest.objects.get(id=int(manifest_id), provider_id=provider_uuid)
        except (CostUsageReportManifest.DoesNotExist, ValueError, TypeError):
            return None
        return manifest
    return (
        CostUsageReportManifest.objects.filter(provider_id=provider_uuid).order_by("-export_datetime", "-id").first()
    )


def _list_keys_for_prefix(prefix: str) -> list[str]:
    return [obj_summary.key for obj_summary in _get_s3_objects(prefix)]


def _s3_object_metadata(key: str) -> dict:
    s3_resource = get_s3_resource(settings.S3_ACCESS_KEY, settings.S3_SECRET, settings.S3_REGION)
    return dict(s3_resource.Object(settings.S3_BUCKET_NAME, key).metadata or {})


def _download_s3_key(key: str, dest: Path) -> None:
    s3_resource = get_s3_resource(settings.S3_ACCESS_KEY, settings.S3_SECRET, settings.S3_REGION)
    dest.parent.mkdir(parents=True, exist_ok=True)
    s3_resource.Object(settings.S3_BUCKET_NAME, key).download_file(str(dest))


def _clear_parquet_cleared_tracker(manifest: CostUsageReportManifest) -> None:
    manifest.s3_parquet_cleared = False
    manifest.s3_parquet_cleared_tracker = {}
    manifest.save(update_fields=["s3_parquet_cleared", "s3_parquet_cleared_tracker"])


def _collect_split_keys(  # noqa: C901
    schema_name: str,
    provider_uuid: str,
    start_date: date,
    manifest_id: int,
    report_type: str,
) -> tuple[list[str], list[str], str | None]:
    """Return (parquet_keys_to_delete, sibling_csv_keys, hours_from_part_zero)."""
    parquet_prefixes = [
        get_path_prefix(
            schema_name,
            Provider.PROVIDER_OCP,
            provider_uuid,
            start_date,
            Config.PARQUET_DATA_TYPE,
            report_type=report_type,
        ),
        get_path_prefix(
            schema_name,
            Provider.PROVIDER_OCP,
            provider_uuid,
            start_date,
            Config.PARQUET_DATA_TYPE,
            report_type=report_type,
            daily=True,
        ),
    ]
    csv_prefix = get_path_prefix(schema_name, Provider.PROVIDER_OCP, provider_uuid, start_date, Config.CSV_DATA_TYPE)

    day_str = start_date.strftime("%Y-%m-%d")
    parquet_to_delete: list[str] = []
    hours_from_zero: str | None = None
    for prefix in parquet_prefixes:
        if not prefix:
            continue
        for key in _list_keys_for_prefix(prefix):
            match = _parse_daily_stem(Path(key).name)
            if not match:
                continue
            if match.group("report_type") != report_type:
                continue
            if match.group("date") != day_str:
                continue
            if match.group("manifest_id") != str(manifest_id):
                continue
            counter = int(match.group("counter"))
            if counter == 0 and hours_from_zero is None:
                metadata = _s3_object_metadata(key)
                hours_from_zero = metadata.get("reportnumhours")
            elif counter > 0:
                parquet_to_delete.append(key)

    sibling_csvs: list[str] = []
    if csv_prefix:
        for key in _list_keys_for_prefix(csv_prefix):
            match = _parse_daily_stem(Path(key).name)
            if not match:
                continue
            if match.group("report_type") != report_type:
                continue
            if match.group("date") != day_str:
                continue
            if match.group("manifest_id") != str(manifest_id):
                continue
            if int(match.group("counter")) > 0 and key.endswith(".csv"):
                sibling_csvs.append(key)

    return parquet_to_delete, sibling_csvs, hours_from_zero


def _reprocess_sibling_csv(
    *,
    schema_name: str,
    provider_uuid: str,
    manifest_id: int,
    start_date: date,
    csv_key: str,
    reportnumhours: str,
    tracing_id: str,
) -> dict:
    """Download one sibling CSV and run ParquetReportProcessor.convert_to_parquet."""
    filename = Path(csv_key).name
    stem = Path(filename).stem
    day_str = start_date.strftime("%Y-%m-%d")
    result = {"file": filename, "csv_key": csv_key, "status": "unknown"}

    with tempfile.TemporaryDirectory(prefix="simulate-ocp-split-") as tmp:
        local_csv = Path(tmp) / filename
        try:
            _download_s3_key(csv_key, local_csv)
        except Exception as err:  # noqa: BLE001 - surface any download failure to IQE
            result["status"] = "download_error"
            result["error"] = f"{type(err).__name__}: {err}"
            return result

        context = {
            "tracing_id": tracing_id,
            "start_date": start_date,
            "create_table": True,
            "ocp_files_to_process": {
                stem: {
                    "meta_reportdatestart": day_str,
                    "meta_reportnumhours": str(reportnumhours),
                    "s3_key": csv_key,
                }
            },
        }
        processor = ParquetReportProcessor(
            schema_name=schema_name,
            report_path=local_csv,
            provider_uuid=provider_uuid,
            provider_type=Provider.PROVIDER_OCP,
            manifest_id=manifest_id,
            context=context,
        )
        try:
            processor.process()
            result["status"] = "reprocessed"
        except ReportsAlreadyProcessed:
            result["status"] = "skipped_already_processed"
            LOG.info(
                log_json(
                    tracing_id,
                    msg="simulate_ocp_split_retry: sibling skipped as already processed",
                    file=filename,
                    manifest_id=manifest_id,
                )
            )
        except Exception as err:  # noqa: BLE001 - return error detail for IQE debugging
            result["status"] = "process_error"
            result["error"] = f"{type(err).__name__}: {err}"
            LOG.warning(
                log_json(
                    tracing_id,
                    msg="simulate_ocp_split_retry: sibling reprocess failed",
                    file=filename,
                    error=result["error"],
                ),
                exc_info=err,
            )
    return result


@never_cache
@api_view(http_method_names=["POST"])
@permission_classes((AllowAny,))
@renderer_classes(tuple(api_settings.DEFAULT_RENDERER_CLASSES))
def simulate_ocp_split_retry(request):  # noqa: C901
    """Force the OCP split-payload retry state for IQE before/after testing."""
    if not (settings.DEBUG or settings.IQE_TEST_RUN):
        return Response(
            {"error": "simulate_ocp_split_retry is only available when DEBUG or IQE_TEST_RUN is enabled"},
            status=HTTPStatus.NOT_FOUND,
        )

    params = request.query_params
    provider_uuid = params.get("provider_uuid")
    if not provider_uuid:
        return Response({"error": "provider_uuid is required"}, status=HTTPStatus.BAD_REQUEST)

    try:
        provider = Provider.objects.select_related("customer").get(uuid=provider_uuid)
    except Provider.DoesNotExist:
        return Response({"error": f"provider_uuid {provider_uuid} does not exist"}, status=HTTPStatus.BAD_REQUEST)

    if provider.type != Provider.PROVIDER_OCP:
        return Response({"error": "provider must be OCP"}, status=HTTPStatus.BAD_REQUEST)

    manifest = _resolve_manifest(str(provider.uuid), params.get("manifest_id"))
    if manifest is None:
        return Response({"error": "manifest not found for provider"}, status=HTTPStatus.BAD_REQUEST)
    if not manifest.operator_daily_reports:
        return Response(
            {"error": "manifest does not use operator_daily_reports"},
            status=HTTPStatus.BAD_REQUEST,
        )

    dh = DateHelper()
    start_date_param = params.get("start_date")
    if start_date_param:
        try:
            start_date = dh.parse_to_date(start_date_param)
        except (TypeError, ValueError):
            return Response({"error": "start_date must be YYYY-MM-DD"}, status=HTTPStatus.BAD_REQUEST)
    else:
        start_date = dh.today.date()

    reportnumhours_param = params.get("reportnumhours")
    if reportnumhours_param is not None:
        try:
            if int(reportnumhours_param) < 1:
                raise ValueError
        except (TypeError, ValueError):
            return Response(
                {"error": "reportnumhours must be a positive integer"},
                status=HTTPStatus.BAD_REQUEST,
            )

    schema_name = _schema_for_provider(provider)
    tracing_id = uuid4().hex
    context = {
        "schema": schema_name,
        "provider_uuid": str(provider.uuid),
        "provider_type": Provider.PROVIDER_OCP,
        "manifest_id": manifest.id,
    }

    # Discover keys/hours before mutating tracker so a missing hours param
    # can 400 without leaving the manifest half-simulated.
    collected: list[tuple[list[str], list[str]]] = []
    hours_used: str | None = None
    for report_type in _REPORT_TYPES:
        parquet_to_delete, sibling_csvs, hours_from_zero = _collect_split_keys(
            schema_name, str(provider.uuid), start_date, manifest.id, report_type
        )
        if hours_from_zero and hours_used is None:
            hours_used = hours_from_zero
        if parquet_to_delete or sibling_csvs:
            collected.append((parquet_to_delete, sibling_csvs))

    needs_hours = any(sibling_csvs for _, sibling_csvs in collected)
    if needs_hours and hours_used is None:
        if reportnumhours_param is None:
            return Response(
                {
                    "error": (
                        "reportnumhours is required when part-zero parquet metadata "
                        "is unavailable (common on-prem); pass ?reportnumhours=<hours>"
                    )
                },
                status=HTTPStatus.BAD_REQUEST,
            )
        hours_used = str(int(reportnumhours_param))
    elif reportnumhours_param is not None and hours_used is None:
        hours_used = str(int(reportnumhours_param))

    _clear_parquet_cleared_tracker(manifest)
    # Reload after clear so later accessors see empty tracker.
    manifest = ReportManifestDBAccessor().get_manifest_by_id(manifest.id)

    deleted_keys: list[str] = []
    reprocessed: list[dict] = []
    for parquet_to_delete, sibling_csvs in collected:
        if parquet_to_delete:
            delete_s3_objects(tracing_id, parquet_to_delete, context)
            deleted_keys.extend(parquet_to_delete)
        for csv_key in sibling_csvs:
            reprocessed.append(
                _reprocess_sibling_csv(
                    schema_name=schema_name,
                    provider_uuid=str(provider.uuid),
                    manifest_id=manifest.id,
                    start_date=start_date,
                    csv_key=csv_key,
                    reportnumhours=hours_used,
                    tracing_id=tracing_id,
                )
            )

    summary_task_id = None
    queue_name = get_customer_queue(schema_name, PriorityQueue)
    async_result = update_summary_tables.s(
        schema_name,
        Provider.PROVIDER_OCP,
        str(provider.uuid),
        str(start_date),
        str(start_date),
        queue_name=queue_name,
        ocp_on_cloud=False,
        tracing_id=tracing_id,
    ).apply_async(queue=queue_name)
    summary_task_id = str(async_result)

    response = {
        "provider_uuid": str(provider.uuid),
        "manifest_id": manifest.id,
        "start_date": str(start_date),
        "tracing_id": tracing_id,
        "cleared_tracker_reset": True,
        "deleted_parquet_keys": deleted_keys,
        "reprocessed": reprocessed,
        "reportnumhours": hours_used,
        "summary_task_id": summary_task_id,
    }
    LOG.info(log_json(tracing_id, msg="simulate_ocp_split_retry complete", context=context, result=response))
    return Response(response, status=HTTPStatus.OK)
