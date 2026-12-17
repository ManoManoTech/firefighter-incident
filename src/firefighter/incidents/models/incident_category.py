from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

import django_filters
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import (
    Count,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
)
from django.db.models.fields import DurationField
from django.db.models.functions import Cast
from django.urls import reverse
from django.utils import timezone
from django_filters.filters import ModelMultipleChoiceFilter
from django_stubs_ext.db.models import TypedModelMeta

from firefighter.firefighter.fields_forms_widgets import (
    CustomCheckboxSelectMultiple,
    FFDateRangeSingleFilterEmpty,
)
from firefighter.incidents.models.group import Group
from firefighter.incidents.models.metric_type import IncidentMetric

if TYPE_CHECKING:
    from django.conf import settings


logger = logging.getLogger(__name__)
TZ = timezone.get_current_timezone()

CHANNEL_GUIDANCE_MAX_LENGTH = 2800
"""Keeps the guidance, with its heading and the category name, within one Slack section (3000 characters)."""


class IncidentCategoryManager(models.Manager["IncidentCategory"]):
    model: type[IncidentCategory]

    def queryset_with_mtbf(
        self,
        date_from: datetime,
        date_to: datetime,
        queryset: QuerySet[IncidentCategory] | None = None,
        metric_type: str = "time_to_fix",
        field_name: str = "mtbf",
    ) -> QuerySet[IncidentCategory]:
        """Returns a queryset of incident categories with an additional `mtbf` field."""
        date_to = min(date_to, datetime.now(tz=TZ))

        date_interval = date_to - date_from
        queryset = queryset or self.get_queryset()

        return (
            queryset.order_by("group__order", "order")
            .annotate(
                metric_subquery=Subquery(
                    IncidentMetric.objects.filter(
                        incident__incident_category=OuterRef("pk"),
                        metric_type__type=metric_type,
                        incident__created_at__gte=date_from,
                        incident__created_at__lte=date_to,
                    )
                    .values("incident__incident_category")
                    .annotate(sum_downtime=Sum("duration"))
                    .values("sum_downtime")
                )
            )
            .annotate(
                incident_count=Count(
                    "incident",
                    filter=Q(
                        incident__created_at__gte=date_from,
                    )
                    & Q(
                        incident__created_at__lte=date_to,
                    ),
                ),
                incidents_downtime=F("metric_subquery"),
                incident_uptime=Value(date_interval) - F("incidents_downtime"),
            )
            .annotate(**{
                field_name: Cast(
                    F("incident_uptime") / F("incident_count"),
                    output_field=DurationField(),
                )
            })
        )

    @staticmethod
    def search(
        queryset: QuerySet[IncidentCategory] | None, search_term: str
    ) -> tuple[QuerySet[IncidentCategory], bool]:
        # XXX Common search method
        if queryset is None:
            queryset = IncidentCategory.objects.all()

        # If not search, return the original queryset
        if search_term is None or search_term.strip() == "":
            return queryset, False
        # Postgres search on title + description
        # XXX Improve search performance and relevance
        # XXX Support partial word search (infra matches infrastructure)
        vector = (
            SearchVector("name", config="english", weight="A")
            + SearchVector(
                "description",
                config="english",
                weight="B",
            )
            + SearchVector(
                "group__name",
                config="english",
                weight="C",
            )
            + SearchVector(
                "group__description",
                config="english",
                weight="D",
            )
        )
        query = SearchQuery(search_term, config="english", search_type="websearch")
        queryset = (
            queryset.annotate(rank=SearchRank(vector, query))
            .filter(rank__gte=0.01)
            .order_by("-rank")
        )

        return queryset, False


class IncidentCategory(models.Model):
    objects: IncidentCategoryManager = IncidentCategoryManager()

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    order = models.IntegerField(
        default=0,
        help_text="Order of the incident category in the list. Should be unique per `Group`.",
    )
    group = models.ForeignKey(Group, on_delete=models.PROTECT)
    private = models.BooleanField(
        default=False,
        help_text="If true, incident created with this incident category won't be communicated, and conversations will be made private. This is useful for sensitive incident categories. In the future, private incidents may be visible only to its members.",
    )
    deploy_warning = models.BooleanField(
        default=True,
        help_text="If true, a warning will be sent when creating an incident of high severity with this incident category.",
    )
    enabled_create = models.BooleanField(
        default=True,
        help_text="Can you create a new incident with this incident category? Disable to retire a category without losing the incidents already filed against it.",
    )
    default = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Is this the default incident category? It is given to an incident declared by a machine through the API with a missing or unknown category, when the caller asks for bad data to be replaced. At most one category can be the default: choose a general one, whose responders can take an incident nobody owns yet. Not preselected in the declaration forms.",
    )
    escalate_to_oncall = models.BooleanField(
        "escalate to the on-call",
        default=True,
        # Pods that predate the column, or a rollback, insert categories without it
        db_default=True,
        help_text="Notify the on-call when an incident of this category is escalated because nobody took the Commander role. Disable for a category whose team has no on-call: the escalation is then a message in the incident channel only.",
    )
    channel_guidance = models.TextField(
        blank=True,
        max_length=CHANNEL_GUIDANCE_MAX_LENGTH,
        help_text="Useful information for the responders of a P1 to P3 incident in this category (runbooks, dashboards, contacts...). Posted in the incident channel when it opens, and again when an incident moves to this category or is escalated to P1-P3. Slack formatting: *bold*, _italic_, <https://example.com|link text>. Leave empty to post nothing.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    if TYPE_CHECKING:
        if settings.ENABLE_SLACK:
            from firefighter.slack.models.conversation import Conversation
            from firefighter.slack.models.user_group import UserGroup

            usergroups: QuerySet[UserGroup]
            conversations: QuerySet[Conversation]

    class Meta(TypedModelMeta):
        ordering = ["order"]
        verbose_name_plural = "incident categories"
        constraints = [
            models.UniqueConstraint(
                fields=["default"],
                name="unique_incident_category_default",
                condition=models.Q(default=True),
            ),
        ]

    def __str__(self) -> str:
        return f"{'🔒 ' if self.private else ''}{self.name}"

    def get_absolute_url(self) -> str:
        return reverse("incidents:incident-category-detail", kwargs={"incident_category_id": self.id})

    def clean(self) -> None:
        super().clean()
        if self.default and not self.enabled_create:
            raise ValidationError({
                "default": "The default incident category must be open to new incidents: it receives the incidents whose category cannot be used."
            })

    @classmethod
    def get_default(cls) -> IncidentCategory | None:
        """The category flagged as default and open to new incidents, or None when there is none.

        Unlike the default priority and the default environment, a default category is
        optional: a deployment may not have one. A default category closed to new incidents,
        which the admin refuses, counts as none.
        """
        return cls.objects.filter(default=True, enabled_create=True).first()


class IncidentCategoryFilterSet(django_filters.FilterSet):
    """Set of filters for IncidentCategory, share by Web UI and API."""

    id = django_filters.CharFilter(lookup_expr="iexact")
    private = django_filters.BooleanFilter()

    group = ModelMultipleChoiceFilter(
        queryset=Group.objects.order_by("order"),
        field_name="group_id",
        label="Group",
        widget=CustomCheckboxSelectMultiple,
    )
    metrics_period = FFDateRangeSingleFilterEmpty(
        method="metrics_period_filter",
        label="MTBF period",
    )
    search = django_filters.CharFilter(
        field_name="search", method="incident_category_search", label="Search"
    )

    @staticmethod
    def incident_category_search(
        queryset: QuerySet[IncidentCategory], _name: str, value: str
    ) -> QuerySet[IncidentCategory]:
        """Search incident categories by title, description, and ID.

        Args:
            queryset (QuerySet[IncidentCategory]): Queryset to search in.
            _name:
            value (str): Value to search for.

        Returns:
            QuerySet[IncidentCategory]: Search results.
        """
        return IncidentCategory.objects.search(queryset=queryset, search_term=value)[0]

    @staticmethod
    def metrics_period_filter(
        queryset: QuerySet[IncidentCategory],
        _name: str,
        value: tuple[datetime, datetime, Any, Any],
    ) -> QuerySet[IncidentCategory]:
        gte, lte, _, _ = value
        return IncidentCategory.objects.queryset_with_mtbf(gte, lte, queryset=queryset)
