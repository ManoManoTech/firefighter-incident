from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.conf import settings
from rest_framework.exceptions import NotFound

from firefighter.api.views._base import ReadOnlyModelViewSet
from firefighter.confluence.models import Runbook
from firefighter.confluence.serializers import RunbookSerializer

if TYPE_CHECKING:
    from rest_framework.request import Request


class RunbookViewSet(ReadOnlyModelViewSet[Runbook]):
    queryset = Runbook.objects.all()
    serializer_class = RunbookSerializer

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        """Answer 404 when runbooks are disabled, before authentication and any query."""
        if not getattr(settings, "ENABLE_CONFLUENCE_RUNBOOKS", False):
            raise NotFound
        super().initial(request, *args, **kwargs)
