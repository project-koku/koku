#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Celery tasks of the API application."""
from django.conf import settings

from api.report.jobs import runner
from api.report.jobs import service
from common.queues import DEFAULT
from common.queues import REPORT_JOBS
from koku import celery_app


@celery_app.task(name="api.tasks.run_report_job", queue=REPORT_JOBS)
def run_report_job(job_id):
    """Run one async report job. The time limits are set when the job is published."""
    return runner.run_job(job_id, settings.ASYNC_REPORT_MAX_RESULT_BYTES)


@celery_app.task(name="api.tasks.reconcile_report_jobs", queue=DEFAULT)
def reconcile_report_jobs():
    """Clean up async report jobs and publish jobs that no worker picked up."""
    return service.reconcile()
