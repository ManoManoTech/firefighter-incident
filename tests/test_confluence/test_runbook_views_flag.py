"""The runbook page and API answer 404 when runbooks are disabled.

Their URLs stay registered as long as the Confluence app is installed, so the
feature flag is checked when the request comes in.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.apps import apps
from django.http import Http404
from django.test import RequestFactory
from rest_framework.test import APIRequestFactory, force_authenticate

from firefighter.confluence.views.api import RunbookViewSet
from firefighter.confluence.views.runbook.runbook_list import RunbooksViewList
from firefighter.incidents.factories import UserFactory

if TYPE_CHECKING:
    from pytest_django import DjangoAssertNumQueries
    from pytest_django.fixtures import SettingsWrapper


@pytest.mark.django_db
class TestRunbooksDisabled:
    @staticmethod
    def test_list_view_is_not_found_without_query(
        settings: SettingsWrapper, django_assert_num_queries: DjangoAssertNumQueries
    ) -> None:
        settings.ENABLE_CONFLUENCE_RUNBOOKS = False
        request = RequestFactory().get("/runbooks/")

        with django_assert_num_queries(0), pytest.raises(Http404):
            RunbooksViewList.as_view()(request)

    @staticmethod
    def test_api_list_is_not_found(settings: SettingsWrapper) -> None:
        settings.ENABLE_CONFLUENCE_RUNBOOKS = False
        request = APIRequestFactory().get("/api/v2/firefighter/runbooks/")

        response = RunbookViewSet.as_view({"get": "list"})(request)

        assert response.status_code == 404


@pytest.mark.django_db
class TestRunbooksEnabled:
    @staticmethod
    def test_api_list_is_served(settings: SettingsWrapper) -> None:
        if not apps.is_installed("firefighter.confluence"):
            pytest.skip("The runbook tables only exist when Confluence is installed.")
        settings.ENABLE_CONFLUENCE_RUNBOOKS = True
        user = UserFactory.create(is_staff=True, is_superuser=True)
        request = APIRequestFactory().get("/api/v2/firefighter/runbooks/")
        force_authenticate(request, user=user)

        response = RunbookViewSet.as_view({"get": "list"})(request)

        assert response.status_code == 200
