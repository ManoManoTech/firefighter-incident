from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Never

from django.db import transaction
from django.db.models import Prefetch, QuerySet
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from firefighter.api.incident_declaration import (
    dedup_key_of,
    find_open_incident,
    jira_extra_fields_for,
    needs_channel_or_ticket,
    prepare_incident_payload,
    save_not_applicable_impacts,
)
from firefighter.api.serializers import (
    IncidentCreateRequestSerializer,
    IncidentSerializer,
)
from firefighter.api.tasks import open_incident_channel_and_ticket
from firefighter.api.views._base import AdvancedGenericViewSet
from firefighter.incidents.models.incident import Incident, IncidentFilterSet
from firefighter.incidents.models.incident_cost import IncidentCost
from firefighter.incidents.models.incident_membership import IncidentRole
from firefighter.incidents.models.metric_type import IncidentMetric

if TYPE_CHECKING:
    from rest_framework.request import Request
    from rest_framework.serializers import BaseSerializer

logger = logging.getLogger(__name__)

EXTENDED_EXPORT_FIELDS: tuple[str, ...] = (
    # --- Stable block: order frozen as of firefighter-incident 0.0.65 (the last
    # release before `incident_category.enabled_create`, `jira_ticket_key` and
    # `jira_ticket_url` were added). Downstream consumers map these positionally,
    # so NEVER insert, remove or reorder anything in this block.
    "costs.Business Volume lost.amount",
    "costs.Business Volume lost.details",
    "costs.Infrastructure cost.amount",
    "costs.Infrastructure cost.details",
    "costs.Revenue lost.amount",
    "costs.Revenue lost.details",
    "created_at",
    "created_by.email",
    "created_by.id",
    "created_by.name",
    "description",
    "environment.default",
    "environment.description",
    "environment.id",
    "environment.name",
    "environment.order",
    "environment.value",
    "id",
    "ignore",
    "incident_category.created_at",
    "incident_category.deploy_warning",
    "incident_category.description",
    "incident_category.group.created_at",
    "incident_category.group.description",
    "incident_category.group.id",
    "incident_category.group.name",
    "incident_category.group.order",
    "incident_category.group.updated_at",
    "incident_category.id",
    "incident_category.name",
    "incident_category.order",
    "incident_category.private",
    "incident_category.updated_at",
    "metrics.time_to_detect.duration",
    "metrics.time_to_detect.duration_seconds",
    "metrics.time_to_detect.metric_type",
    "metrics.time_to_fix.duration",
    "metrics.time_to_fix.duration_seconds",
    "metrics.time_to_fix.metric_type",
    "metrics.time_to_internal_response.duration",
    "metrics.time_to_internal_response.duration_seconds",
    "metrics.time_to_internal_response.metric_type",
    "metrics.time_to_recovery.duration",
    "metrics.time_to_recovery.duration_seconds",
    "metrics.time_to_recovery.metric_type",
    "metrics.time_to_repair.duration",
    "metrics.time_to_repair.duration_seconds",
    "metrics.time_to_repair.metric_type",
    "metrics.time_to_respond.duration",
    "metrics.time_to_respond.duration_seconds",
    "metrics.time_to_respond.metric_type",
    "postmortem_url",
    "priority.created_at",
    "priority.default",
    "priority.description",
    "priority.emoji",
    "priority.enabled_create",
    "priority.enabled_update",
    "priority.id",
    "priority.name",
    "priority.needs_postmortem",
    "priority.order",
    "priority.recommended_response_type",
    "priority.reminder_time",
    "priority.sla",
    "priority.updated_at",
    "priority.value",
    "roles.commander.email",
    "roles.commander.id",
    "roles.commander.name",
    "roles.communication_lead.email",
    "roles.communication_lead.id",
    "roles.communication_lead.name",
    "slack_channel_name",
    "status",
    "status_page_url",
    "title",
    # --- Append-only block: every new field goes at the END, below this line.
    "incident_category.enabled_create",
    "jira_ticket_key",
    "jira_ticket_url",
)
"""Frozen column order for the extended CSV/TSV export.

Unlike `?fields=__all__` — which alphabetically sorts whatever the serializer happens
to expose — this list is explicit, and the renderer returns an explicit header
verbatim. Column positions therefore stay stable when a new serializer field is added.

Two rules keep it that way:

1. Never insert, remove or reorder an entry in the stable block.
2. New fields go at the END, after the append-only marker.

`__all__` is also data-dependent: `costs.*`, `metrics.*` and `roles.*` are keyed by
values present in the result set, so two `__all__` exports over different filters can
return different columns. An explicit list avoids that as well.
"""


def _queue_channel_and_ticket(incident: Incident) -> None:
    """Queue the Slack channel (P1 to P3) and the Jira ticket of an incident, once it is committed.

    They are created by a Celery task, so that the caller has its answer whatever Slack and
    Jira do, and no web worker waits for them.
    """

    def queue() -> None:
        try:
            open_incident_channel_and_ticket.delay(incident.id)
        except Exception:
            # The incident exists: answering 500 would not create its channel either. The
            # next call with the same dedup_key queues it again.
            logger.exception(
                f"Could not queue the Slack channel and the Jira ticket of incident #{incident.id} declared through the API"
            )

    transaction.on_commit(queue)


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="fields",
            type=str,
            location=OpenApiParameter.QUERY,
            description="Comma-separated list of fields to include in a CSV or TSV render. Nested objects are de-nested and accessible with a dot `.`. Non-existent fields will generate empty rows.",
            default="__all__",
            examples=[
                OpenApiExample(
                    name="Comma separated list of fields",
                    value="id,name,incident_category.name,incident_category.group.name",
                    request_only=True,
                ),
                OpenApiExample(
                    name="All fields (default)",
                    value="__all__",
                    request_only=True,
                ),
            ],
        ),
        OpenApiParameter(
            name="show_tags",
            type=bool,
            location=OpenApiParameter.QUERY,
            description="Whether to include tags in the output.",
            default=False,
            examples=[OpenApiExample(name="Show tags", value=True, request_only=True)],
        ),
    ],
)
class IncidentViewSet(
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    AdvancedGenericViewSet[Incident],
):
    queryset = (
        Incident.objects.all()
        .select_related(
            "priority",
            "incident_category__group",
            "incident_category",
            "environment",
            "conversation",
            "created_by",
            "jira_ticket",
        )
        .prefetch_related(
            Prefetch(
                "metric_set",
                queryset=IncidentMetric.objects.all()
                .order_by("id")
                .select_related("metric_type"),
                to_attr="metrics_prefetched",
            ),
            Prefetch(
                "incident_cost_set",
                queryset=IncidentCost.objects.all()
                .order_by("id")
                .select_related("cost_type"),
                to_attr="costs_prefetched",
            ),
            Prefetch(
                "roles_set",
                queryset=IncidentRole.objects.all()
                .order_by("id")
                .select_related("role_type", "user"),
                to_attr="roles_prefetched",
            ),
        )
    )
    serializer_class = IncidentSerializer
    serializer_context = {"remove_fields": ["tags"]}
    filterset_class = IncidentFilterSet
    fields = [
        "id",
        "status",
        "environment.value",
        "priority.name",
        "title",
        "description",
        "incident_category.name",
        "incident_category.group.name",
        "created_at",
        "slack_channel_name",
        "status_page_url",
        "jira_ticket_key",
        "jira_ticket_url",
        "metrics.*.duration_seconds",
        "costs.*.amount",
        "roles.*.email",
    ]

    def list(self, request: Request, *args: Never, **kwargs: Never) -> Response:
        """List all incidents. Allows to show or hide tags which is DB intensive, with the show_tags parameters.

        `status` and `_status__*` uses an enum:
        ```
        10, "Open"
        20, "Investigating"
        30, "Mitigating"
        40, "Mitigated"
        50, "Post-mortem"
        60, "Closed"
        ```
        """
        queryset = self.filter_queryset(self.get_queryset())
        serializer: BaseSerializer[Incident]
        if request.query_params.get("show_tags") == "true":
            serializer = IncidentSerializer(
                queryset, many=True, context={"remove_fields": []}
            )
        else:
            serializer = self.get_serializer(
                queryset, many=True, context={"remove_fields": ["tags"]}
            )
        return Response(serializer.data)


@extend_schema(
    examples=[
        OpenApiExample(
            "Create an incident",
            summary="Create an incident",
            description="Create an incident, on INT, P4, with the `Other` incident category. The creator is the user of the Bearer token.",
            value={
                "title": "Title of the incident, limited to 128 characters.",
                "description": "Longer description of the incident.",
                "environment": "INT",
                "priority": "P4",
                "incident_category_id": "390a993a-d273-4db8-b7d6-190ab294961a",
            },
            request_only=True,  # signal that example only applies to requests
            response_only=False,  # signal that example only applies to responses
        ),
        OpenApiExample(
            "Create incident response",
            status_codes=["201"],
            summary="Create incident response",
            description="Successfully created incident. Notice that the Slack channel is not created yet. You can retrieve the Slack channel by making a GET call after a few seconds.",
            value={
                "id": 886,
                "title": "Title of the incident, limited to 128 characters.",
                "status": "Open",
                "description": "Longer description of the incident. No characters limit.",
                "created_at": "2022-02-18T12:16:10.960407+01:00",
                "environment": {
                    "id": "1b960430-995b-47e1-beab-23dbe3dbccbf",
                    "value": "INT",
                    "name": "Int",
                    "description": "Integration environment",
                    "order": 3,
                    "default": False,
                },
                "incident_category": {
                    "id": "390a993a-d273-4db8-b7d6-190ab294961a",
                    "name": "Other",
                    "description": "",
                    "order": 200,
                    "created_at": "2019-12-13T15:44:53+01:00",
                    "updated_at": "2021-07-30T15:28:52.692000+02:00",
                    "group": {
                        "id": "13a1b0b2-9ff9-4c2b-b665-f497102459d7",
                        "name": "Other",
                        "description": "",
                        "order": 100000,
                        "created_at": "2020-04-14T18:12:42+02:00",
                        "updated_at": "2021-08-02T11:57:09.306000+02:00",
                    },
                },
                "priority": {
                    "id": "b814c9d2-48a8-4ac4-9c71-ff844e1b77f1",
                    "name": "P4",
                    "value": 4,
                    "emoji": "🌦️",
                    "description": "Minor issue not affecting customers.",
                    "order": 3,
                    "default": True,
                    "needs_postmortem": False,
                    "created_at": "2021-02-19T17:54:03.586000+01:00",
                    "updated_at": "2021-06-25T18:00:28.819000+02:00",
                },
                "slack_channel_name": "#None",
                "status_page_url": "https://incidents.mycompany.com/incident/1234",
                "tags": [],
                "metrics": [],
                "costs": [],
                "created_by": {
                    "name": "John Doe",
                    "email": "john.doe@mycompany.com",
                },
                "commander": {
                    "name": "John Doe",
                    "email": "john.doe@mycompany.com",
                },
                "communication_lead": {
                    "name": "John Doe",
                    "email": "john.doe@mycompany.com",
                },
            },
            request_only=False,
            response_only=True,
        ),
    ]
)
class CreateIncidentViewSet(
    mixins.CreateModelMixin,
    viewsets.GenericViewSet[Incident],
):
    queryset: QuerySet[Incident] = Incident.objects.all().select_related(
        "priority",
        "incident_category__group",
        "incident_category",
        "environment",
        "conversation",
    )
    serializer_class = IncidentSerializer
    filterset_class = IncidentFilterSet
    renderer_classes = [JSONRenderer]

    @extend_schema(request=IncidentCreateRequestSerializer)
    def create(self, request: Request, *args: Never, **kwargs: Never) -> Response:
        """Declare an incident, as a Slack declaration does: the incident, its impacts (N/A), a Jira ticket and, for P1 to P3, a Slack channel. The channel and the ticket are created after the answer.

        Requires a valid Bearer token, that you can create in the back-office if you have the right permissions. The creator of the incident is the user of the token.

        Send `priority` (`P2` or `2`) or `priority_id`, and `environment` (its value, e.g. `PRD`) or `environment_id`.

        With a `dedup_key`, re-posting while an incident with that key is open returns that incident (HTTP 200) and creates nothing.

        By default, a value that cannot be used is rejected (HTTP 400). With `"on_invalid": "replace"`, meant for callers that cannot read an error such as an alerting webhook, a priority, an environment or a category that is missing or unknown is replaced by the default one, a title or a description that is too long is truncated, and `replaced` lists what was changed.
        """
        # Idempotent hit, checked before anything else: an open incident already exists
        # for this dedup_key. Nothing is validated, replaced or created.
        # A body that is not a JSON object is left to the serializer, which rejects it
        data: Mapping[str, object] = (
            request.data if isinstance(request.data, Mapping) else {}
        )
        existing = find_open_incident(dedup_key_of(data))
        if existing is not None:
            return self._existing_incident_response(existing)

        try:
            payload, replaced = prepare_incident_payload(data)
            serializer: BaseSerializer[Incident] = self.get_serializer(
                data=payload if isinstance(request.data, Mapping) else request.data
            )
            serializer.is_valid(raise_exception=True)
        except ValidationError as exc:
            # A webhook does not read this answer: the log is where a rejected alert shows
            logger.warning(
                "Rejected incident declaration through the API (dedup_key=%s): %s",
                data.get("dedup_key"),
                exc.detail,
            )
            raise
        self.perform_create(serializer)
        incident = serializer.instance
        if incident is None:  # pragma: no cover - perform_create always sets it
            raise RuntimeError("The incident was not created")
        # Same idempotent hit, lost to a concurrent request between the check and the
        # insert: answer 200 with a plain Response, so that nothing is created twice.
        if getattr(incident, "_idempotent_hit", False):
            return self._existing_incident_response(incident)

        try:
            save_not_applicable_impacts(incident)
        except Exception:
            # The incident exists: failing here would answer 500, and the retry of the
            # caller would find the incident and stop there, leaving it without its
            # channel and its ticket for good.
            logger.exception(
                f"Could not save the impacts of incident #{incident.id} declared through the API"
            )
        _queue_channel_and_ticket(incident)
        headers = self.get_success_headers(serializer.data)
        return Response(
            {**serializer.data, "replaced": replaced},
            status=status.HTTP_201_CREATED,
            headers=headers,
        )

    def _existing_incident_response(self, incident: Incident) -> Response:
        """HTTP 200: nothing is created. An incident left without its channel or its ticket is completed."""
        if needs_channel_or_ticket(incident):
            # The first follow-up did not finish (a worker stopped, Slack or Jira were down):
            # a retry or a re-notification of the caller is what repairs it
            _queue_channel_and_ticket(incident)
        data = self.get_serializer(incident).data
        return Response({**data, "replaced": []}, status=status.HTTP_200_OK)

    def perform_create(self, serializer: BaseSerializer[Incident]) -> None:
        # The creator is the authenticated user: a caller does not choose it
        serializer.save(
            created_by=self.request.user,
            custom_fields=jira_extra_fields_for(
                serializer.validated_data["environment"]
            ),
        )
