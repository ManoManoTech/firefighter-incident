"""Tests for the default incident category.

A deployment can flag one incident category as its default. Unlike the default priority and
the default environment, it is optional, so `get_default` returns None when there is none.
"""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from firefighter.incidents.factories import IncidentCategoryFactory
from firefighter.incidents.models import IncidentCategory


@pytest.mark.django_db
class TestDefaultIncidentCategory:
    @staticmethod
    def test_no_default_category() -> None:
        IncidentCategory.objects.filter(default=True).update(default=False)
        IncidentCategoryFactory.create()

        assert IncidentCategory.get_default() is None

    @staticmethod
    def test_get_default_returns_the_flagged_category() -> None:
        IncidentCategory.objects.filter(default=True).update(default=False)
        IncidentCategoryFactory.create()
        flagged = IncidentCategoryFactory.create(default=True)

        assert IncidentCategory.get_default() == flagged

    @staticmethod
    def test_only_one_category_can_be_the_default() -> None:
        IncidentCategory.objects.filter(default=True).update(default=False)
        IncidentCategoryFactory.create(default=True)

        with pytest.raises(IntegrityError), transaction.atomic():
            IncidentCategoryFactory.create(default=True)

    @staticmethod
    def test_many_categories_can_be_non_default() -> None:
        IncidentCategoryFactory.create(default=False)
        IncidentCategoryFactory.create(default=False)

        assert IncidentCategory.objects.filter(default=False).count() >= 2

    @staticmethod
    def test_a_category_closed_to_new_incidents_cannot_be_the_default() -> None:
        IncidentCategory.objects.filter(default=True).update(default=False)
        category = IncidentCategoryFactory.build(default=True, enabled_create=False)

        # What the admin runs before saving
        with pytest.raises(ValidationError, match="open to new incidents"):
            category.clean()

    @staticmethod
    def test_a_default_category_closed_to_new_incidents_counts_as_none() -> None:
        IncidentCategory.objects.filter(default=True).update(default=False)
        IncidentCategoryFactory.create(default=True, enabled_create=False)

        assert IncidentCategory.get_default() is None
