#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Run a stored report request in a worker."""
import logging
import time
from contextlib import contextmanager
from io import BytesIO

from celery.exceptions import SoftTimeLimitExceeded
from django.core.handlers.wsgi import WSGIRequest
from django.db import connection
from django.db.utils import OperationalError
from django.utils.module_loading import import_string
from django_tenants.utils import schema_context
from psycopg2.errors import QueryCanceled
from rest_framework import status
from rest_framework.renderers import JSONRenderer

from api.common import log_json
from api.iam.models import Customer
from api.iam.models import User
from api.report.jobs import service
from api.report.jobs.models import ReportJob

LOG = logging.getLogger(__name__)

# Reports that support async jobs. The keys are stored in jobs and used as metric labels.
REPORT_VIEWS = {
    "aws-costs": "api.report.aws.view.AWSCostView",
    "aws-ec2-compute": "api.report.aws.view.AWSEC2ComputeView",
    "aws-instance-types": "api.report.aws.view.AWSInstanceTypeView",
    "aws-storage": "api.report.aws.view.AWSStorageView",
    "azure-costs": "api.report.azure.view.AzureCostView",
    "azure-instance-types": "api.report.azure.view.AzureInstanceTypeView",
    "azure-storage": "api.report.azure.view.AzureStorageView",
    "gcp-costs": "api.report.gcp.view.GCPCostView",
    "gcp-instance-types": "api.report.gcp.view.GCPInstanceTypeView",
    "gcp-storage": "api.report.gcp.view.GCPStorageView",
    "openshift-compute": "api.report.ocp.view.OCPCpuView",
    "openshift-costs": "api.report.ocp.view.OCPCostView",
    "openshift-gpu": "api.report.ocp.view.OCPGpuView",
    "openshift-gpu-mig-profiles": "api.report.ocp.view.OCPMigProfilesView",
    "openshift-memory": "api.report.ocp.view.OCPMemoryView",
    "openshift-network": "api.report.ocp.view.OCPNetworkView",
    "openshift-virtual-machines": "api.report.ocp.view.OCPReportVirtualMachinesView",
    "openshift-volumes": "api.report.ocp.view.OCPVolumeView",
    "openshift-all-costs": "api.report.all.openshift.view.OCPAllCostView",
    "openshift-all-instance-types": "api.report.all.openshift.view.OCPAllInstanceTypeView",
    "openshift-all-storage": "api.report.all.openshift.view.OCPAllStorageView",
    "openshift-aws-costs": "api.report.aws.openshift.view.OCPAWSCostView",
    "openshift-aws-instance-types": "api.report.aws.openshift.view.OCPAWSInstanceTypeView",
    "openshift-aws-storage": "api.report.aws.openshift.view.OCPAWSStorageView",
    "openshift-azure-costs": "api.report.azure.openshift.view.OCPAzureCostView",
    "openshift-azure-instance-types": "api.report.azure.openshift.view.OCPAzureInstanceTypeView",
    "openshift-azure-storage": "api.report.azure.openshift.view.OCPAzureStorageView",
    "openshift-gcp-costs": "api.report.gcp.openshift.view.OCPGCPCostView",
    "openshift-gcp-instance-types": "api.report.gcp.openshift.view.OCPGCPInstanceTypeView",
    "openshift-gcp-storage": "api.report.gcp.openshift.view.OCPGCPStorageView",
}
REPORT_KEYS = {path: key for key, path in REPORT_VIEWS.items()}


def get_report_key(view):
    """Return the key of a report view, or None when it does not support jobs."""
    view_class = type(view)
    return REPORT_KEYS.get(f"{view_class.__module__}.{view_class.__qualname__}")


class RunTimeExceeded(Exception):
    """The report used up its run time."""


@contextmanager
def database_deadline(run_seconds):
    """Limit all queries together to run_seconds.

    The Celery soft time limit cannot interrupt a query that is waiting for the database, so every statement
    gets the remaining time as its statement_timeout. PostgreSQL enforces it even when the worker is killed.
    """
    deadline = time.monotonic() + run_seconds

    def set_timeout(execute, sql, params, many, context):
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise RunTimeExceeded()
        with context["connection"].connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = %s", [remaining_ms])
        return execute(sql, params, many, context)

    try:
        with connection.execute_wrapper(set_timeout):
            yield
    finally:
        if not connection.in_atomic_block:
            connection.close()  # do not leave the timeout on a connection that other tasks reuse


def _build_request(job):
    """Rebuild the original request with the permissions the user had when submitting the job."""
    request = WSGIRequest(
        {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": job.path,
            "QUERY_STRING": job.query,
            "SERVER_NAME": "localhost",
            "SERVER_PORT": "80",
            "HTTP_ACCEPT": "application/json",
            "wsgi.input": BytesIO(),
            "wsgi.url_scheme": "http",
        }
    )
    customer = Customer(org_id=job.org_id, schema_name=job.schema_name)
    user = User(username=job.username, email="", customer=customer)
    user.admin = job.is_admin
    user.access = job.access
    user.req_id = job.request_id
    request.user = user
    return request


def render_report(job):
    """Return the JSON bytes that the synchronous endpoint would send for the same request."""
    http_request = _build_request(job)
    view = import_string(REPORT_VIEWS[job.report])()
    view.setup(http_request)
    request = view.initialize_request(http_request)
    request.user = http_request.user
    view.request = request
    # Paginators and query handlers read the negotiated format from the request.
    request.accepted_renderer = JSONRenderer()
    request.accepted_media_type = JSONRenderer.media_type

    with schema_context(job.schema_name):
        response = view.get_report(request)
    if response.status_code != status.HTTP_200_OK:
        raise ValueError(f"The report returned status {response.status_code}")
    response.accepted_renderer = request.accepted_renderer
    response.accepted_media_type = request.accepted_media_type
    response.renderer_context = {"view": view, "request": request}
    return response.render().content


def _run_claimed(job, max_result_bytes):
    """Run the report. Return its payload and no error, or no payload and an error code."""
    try:
        with database_deadline(job.max_run_seconds):
            payload = render_report(job)
    except (SoftTimeLimitExceeded, RunTimeExceeded):
        return None, ReportJob.Error.EXECUTION_TIMEOUT
    except Exception as error:
        if isinstance(error, OperationalError) and isinstance(error.__cause__, QueryCanceled):
            return None, ReportJob.Error.EXECUTION_TIMEOUT
        LOG.exception(log_json(job.request_id, msg="report job raised an error", job_id=str(job.id)))
        return None, ReportJob.Error.REPORT_ERROR
    if len(payload) > max_result_bytes:
        return None, ReportJob.Error.RESULT_TOO_LARGE
    return payload, None


def run_job(job_id, max_result_bytes):
    """Claim and run one job, store the outcome, and start the next job."""
    job = service.claim(job_id)
    if job is None:
        LOG.info(log_json(msg="report job not started", job_id=str(job_id)))
        return None

    context = {"job_id": str(job.id), "report": job.report, "schema": job.schema_name}
    LOG.info(log_json(job.request_id, msg="report job started", context=context))
    try:
        payload, error_code = _run_claimed(job, max_result_bytes)
        try:
            stored = service.fail(job, error_code) if error_code else service.complete(job, payload)
        except SoftTimeLimitExceeded:
            # The time ran out while saving. The limit is raised only once, so this update can finish.
            error_code = ReportJob.Error.EXECUTION_TIMEOUT
            stored = service.fail(job, error_code)
        outcome = (error_code or ReportJob.Status.SUCCEEDED).value if stored else "abandoned"
        LOG.info(log_json(job.request_id, msg="report job finished", context=context, outcome=outcome))
        return outcome
    finally:
        service.publish_ready()
