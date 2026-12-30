#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Endpoints for async report jobs and the async option of report views."""
from urllib.parse import unquote_plus

from django.conf import settings
from django.http import Http404
from django.http import HttpResponse
from django.http import QueryDict
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_control
from rest_framework import status
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.exceptions import NotAcceptable
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from api.common.throttling import OcpTagQueryThrottle
from api.query_params import QueryParameters
from api.report.jobs import runner
from api.report.jobs import service
from api.report.jobs.models import ReportJob
from masu.processor import is_async_report_jobs_enabled

ASYNC_PARAM = "async"
POLL_SECONDS = 10
Status = ReportJob.Status
Error = ReportJob.Error

ERROR_MESSAGES = {
    Error.QUEUE_TIMEOUT: "The job waited too long to start. Submit the request again later.",
    Error.EXECUTION_TIMEOUT: "The report took too long. Use a shorter date range or more filters.",
    Error.RESULT_TOO_LARGE: "The report is too large. Use a shorter date range, more filters, or a limit.",
    Error.WORKER_LOST: "The job was interrupted. Submit the request again.",
    Error.REPORT_ERROR: "The report could not be created.",
}


def _error_response(status_code, code, detail, source=None, retry_after=None):
    error = {"code": code, "detail": detail, "source": source, "status": status_code}
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    return Response({"errors": [error]}, status=status_code, headers=headers)


def _job_response(job, now, status_code=status.HTTP_200_OK):
    """Return the public representation of a job."""
    job_status = job.status_at(now)
    status_url = reverse("report-job", kwargs={"job_id": job.id})
    succeeded = job_status == Status.SUCCEEDED
    error = None
    if job.error_code:
        error = {"code": job.error_code, "message": ERROR_MESSAGES[job.error_code]}
    data = {
        "id": str(job.id),
        "status": job_status.value,
        "status_url": status_url,
        "result_url": reverse("report-job-result", kwargs={"job_id": job.id}) if succeeded else None,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
        "expires_at": job.expires_at if succeeded else None,
        "error": error,
    }
    headers = {}
    if status_code == status.HTTP_202_ACCEPTED:
        headers["Location"] = status_url
    if status_code == status.HTTP_202_ACCEPTED or job_status in (Status.QUEUED, Status.RUNNING):
        headers["Retry-After"] = str(POLL_SECONDS)
    return Response(data, status=status_code, headers=headers)


def _remove_async_param(request):
    """Remove the async parameter and leave the rest of the query unchanged.

    The report code rejects unknown parameters and builds pagination links from the query string.
    """
    query = "&".join(
        part
        for part in request.META.get("QUERY_STRING", "").split("&")
        if unquote_plus(part.split("=", 1)[0]) != ASYNC_PARAM
    )
    http_request = request._request
    http_request.META["QUERY_STRING"] = query
    http_request.GET = QueryDict(query, encoding=http_request.encoding)


class AsyncReportMixin:
    """Let a report view create a job when the request contains async=true.

    Without the feature flag, or for a view that is not in REPORT_VIEWS, the parameter stays in the query, and the
    report rejects it as unknown.
    """

    def _get_async_values(self, request):
        """Return the values of the async parameter. An empty list means a normal synchronous request."""
        values = request.query_params.getlist(ASYNC_PARAM)
        if values and runner.get_report_key(self) and is_async_report_jobs_enabled(request.user.customer.schema_name):
            return values
        return []

    def get_throttles(self):
        """Skip the OpenShift tag query throttle for jobs.

        It allows one heavy query in 12 hours and would reject a repeated request for an existing job. The
        limits of the jobs protect the database instead. The AWS throttle still applies, because some scripts send
        thousands of heavy AWS tag queries, which would occupy the workers permanently.
        """
        throttles = super().get_throttles()
        if self._get_async_values(self.request) == ["true"]:
            throttles = [throttle for throttle in throttles if not isinstance(throttle, OcpTagQueryThrottle)]
        return throttles

    def get_async_response(self, request, **kwargs):
        """Create a job and return the response, or return None when the report must run now."""
        values = self._get_async_values(request)
        if not values:
            return None
        if values not in (["true"], ["false"]):
            raise ValidationError({ASYNC_PARAM: "The value must be true or false."})
        _remove_async_param(request)
        if values == ["false"]:
            return None
        response = self._submit(request, **kwargs)
        patch_cache_control(response, private=True, no_store=True)
        return response

    def _submit(self, request, **kwargs):
        if request.method == "HEAD":
            raise MethodNotAllowed("HEAD", detail="HEAD cannot be used with async=true.")
        if request.accepted_renderer.format == "csv":
            raise NotAcceptable("Report jobs support only JSON.")
        try:
            QueryParameters(request=request, caller=self, **kwargs)
        except ValidationError as exc:
            return Response(data=exc.detail, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        report_request = service.ReportRequest(
            org_id=user.customer.org_id,
            username=user.username,
            schema_name=user.customer.schema_name,
            report=runner.get_report_key(self),
            path=request.path,
            query=request.query_params.urlencode(),
            is_admin=_has_admin_access(user),
            access=user.access,
            request_id=getattr(user, "req_id", None),
        )
        try:
            job, now = service.submit(report_request)
        except service.SubmissionRejected as rejected:
            return _error_response(
                rejected.status_code, rejected.code, rejected.detail, ASYNC_PARAM, rejected.retry_after
            )
        return _job_response(job, now, status.HTTP_202_ACCEPTED)


def _has_admin_access(user):
    """Return True when the user bypasses permission checks."""
    return bool(settings.ENHANCED_ORG_ADMIN and user.admin)


class ReportJobBaseView(APIView):
    """Shared access rules for job endpoints."""

    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def get_job(self, require_access=True):
        """Return the caller's job. Hide jobs of other users and jobs created with different permissions."""
        user = self.request.user
        job = service.get_owned_job(self.kwargs["job_id"], user.customer.org_id, user.username)
        if job is None:
            raise Http404
        if require_access and job.access_hash != service.hash_access(_has_admin_access(user), user.access):
            raise Http404
        return job


@method_decorator(cache_control(private=True, no_store=True), name="dispatch")
class ReportJobView(ReportJobBaseView):
    """Status of a report job."""

    def get(self, request, job_id):
        """Return the job. This never changes the expiry of the result."""
        return _job_response(self.get_job(), service.db_now())


@method_decorator(cache_control(private=True, no_store=True), name="dispatch")
class ReportJobResultView(ReportJobBaseView):
    """Result of a report job."""

    def get(self, request, job_id):
        """Return the stored report. The first download limits how long it stays available."""
        job = self.get_job()
        try:
            _, payload = service.read_result(job.pk, extend_retry_window=request.method != "HEAD")
        except service.ResultUnavailable as unavailable:
            return self._unavailable(unavailable.status)
        return HttpResponse(payload, content_type="application/json")

    def delete(self, request, job_id):
        """Delete the result after the client saved it."""
        job = self.get_job(require_access=False)
        try:
            service.delete_result(job.pk)
        except service.ResultUnavailable as unavailable:
            return self._unavailable(unavailable.status)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def _unavailable(job_status):
        if job_status == Status.FAILED:
            return _error_response(409, "report_failed", "The report job failed. See the job status for details.")
        if job_status in (Status.EXPIRED, Status.CONSUMED):
            return _error_response(410, "result_gone", "The result expired or was deleted. Submit the request again.")
        return _error_response(
            409, "result_not_ready", "The report job is not finished yet.", retry_after=POLL_SECONDS
        )
