from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from celery import shared_task
from django.conf import settings

from firefighter.confluence.models import ConfluencePage
from firefighter.confluence.service import confluence_service
from firefighter.firefighter.utils import get_in

if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = logging.getLogger(__name__)


@shared_task(
    name="confluence.sync_pages_content", soft_time_limit=60 * 5, time_limit=60 * 7
)
def sync_pages_content() -> None:
    pages = _pages_to_sync()
    if pages is None:
        logger.info("No Confluence feature is enabled, skipping pages content sync.")
        return
    for runbook in pages:
        res = confluence_service.get_page_with_body_and_version(runbook.page_id)
        # Check if the page still exists, if not, delete it
        if res.get("statusCode", None) == 404 and get_in(res, ["data", "authorized"]):
            logger.info(f"Page {runbook.page_id} {runbook} not found, deleting it")
            runbook.delete()
            continue

        body = res.get("body", None)
        if body is None:
            logger.warning("No body found for page %s", runbook)
            continue
        runbook.body_export_view = get_in(res, ["body", "export_view", "value"])
        runbook.body_storage = get_in(res, ["body", "storage", "value"])
        runbook.body_view = get_in(res, ["body", "view", "value"])
        runbook.version = get_in(res, ["version"], {})
        runbook.save()


def _pages_to_sync() -> QuerySet[ConfluencePage] | None:
    """Pages of the enabled features only, or None when no feature is enabled.

    A page missing on Confluence is deleted by the sync, so the pages of a
    disabled feature are left alone: their rows are kept as they are.
    """
    runbooks = getattr(settings, "ENABLE_CONFLUENCE_RUNBOOKS", False)
    postmortems = getattr(settings, "ENABLE_CONFLUENCE_POSTMORTEM", False)
    if runbooks and postmortems:
        return ConfluencePage.objects.all()
    if runbooks:
        return ConfluencePage.objects.filter(runbook__isnull=False)
    if postmortems:
        return ConfluencePage.objects.filter(postmortem__isnull=False)
    return None
