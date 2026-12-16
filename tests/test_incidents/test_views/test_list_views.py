"""The paginated list pages render, with their page and sort links.

These pages share `partial_table_list_paginated.html` and `incidents/table.html`,
which build their links with the django-tables2 query string tag. django-tables2
3 renamed that tag, which broke every list page at render time while no test
loaded them.
"""

from __future__ import annotations

import re
import warnings
from typing import TYPE_CHECKING

import pytest
from django.apps import apps
from django.core.paginator import UnorderedObjectListWarning
from django.urls import reverse

from firefighter.confluence.models import Runbook
from firefighter.incidents.factories import IncidentFactory
from firefighter.incidents.views.views import IncidentListView

if TYPE_CHECKING:
    from django.test import Client
    from pytest_django.fixtures import SettingsWrapper

    from firefighter.incidents.models.user import User


@pytest.mark.django_db
class TestIncidentList:
    @staticmethod
    @pytest.fixture
    def two_pages(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(IncidentListView, "paginate_by", 2)
        monkeypatch.setattr(IncidentListView, "paginate_orphans", 0)
        IncidentFactory.create_batch(3)

    @staticmethod
    @pytest.mark.usefixtures("two_pages")
    def test_page_renders_page_and_sort_links(client: Client, admin_user: User) -> None:
        client.force_login(admin_user)

        response = client.get(reverse("incidents:incident-list"))

        assert response.status_code == 200
        html = response.content.decode()
        assert 'href="?page=2"' in html
        assert re.search(r'href="\?sort=-?id"', html)

    @staticmethod
    @pytest.mark.usefixtures("two_pages")
    def test_page_link_keeps_the_current_query(
        client: Client, admin_user: User
    ) -> None:
        client.force_login(admin_user)

        response = client.get(reverse("incidents:incident-list"), {"sort": "id"})

        assert response.status_code == 200
        assert re.search(r'href="\?sort=id(&amp;|&)page=2"', response.content.decode())

    @staticmethod
    @pytest.mark.usefixtures("two_pages")
    def test_htmx_partial_renders(client: Client, admin_user: User) -> None:
        client.force_login(admin_user)

        response = client.get(
            reverse("incidents:incident-list"), headers={"HX-Request": "true"}
        )

        assert response.status_code == 200
        assert 'href="?page=2"' in response.content.decode()


@pytest.mark.django_db
def test_incident_category_list_renders(client: Client, admin_user: User) -> None:
    client.force_login(admin_user)

    response = client.get(reverse("incidents:incident-category-list"))

    assert response.status_code == 200
    assert re.search(r'href="\?sort=', response.content.decode())


@pytest.mark.django_db
def test_runbook_list_renders(
    client: Client, admin_user: User, settings: SettingsWrapper
) -> None:
    if not apps.is_installed("firefighter.confluence"):
        pytest.skip("The runbook page only exists when Confluence is installed.")
    settings.ENABLE_CONFLUENCE_RUNBOOKS = True
    # An empty table has no header, so no sort link.
    _create_runbook("orders", page_id=1)
    client.force_login(admin_user)

    response = client.get(reverse("confluence:runbook_list"))

    assert response.status_code == 200
    assert re.search(r'href="\?sort=', response.content.decode())


@pytest.mark.django_db
def test_runbook_list_is_ordered_by_name(
    client: Client, admin_user: User, settings: SettingsWrapper
) -> None:
    """Pagination needs a stable order: without one, rows can repeat or vanish between pages."""
    if not apps.is_installed("firefighter.confluence"):
        pytest.skip("The runbook page only exists when Confluence is installed.")
    settings.ENABLE_CONFLUENCE_RUNBOOKS = True
    _create_runbook("payments", page_id=1)
    _create_runbook("orders", page_id=2)
    client.force_login(admin_user)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        response = client.get(reverse("confluence:runbook_list"))

    assert response.status_code == 200
    assert not [w for w in caught if issubclass(w.category, UnorderedObjectListWarning)]
    html = response.content.decode()
    assert html.index("ms.orders [RUNBOOK]") < html.index("ms.payments [RUNBOOK]")


def _create_runbook(service_name: str, page_id: int) -> Runbook:
    return Runbook.objects.create(
        name=f"ms.{service_name} [RUNBOOK]",
        title=f"ms.{service_name}",
        service_name=service_name,
        service_type="ms",
        page_id=page_id,
        page_url=f"https://example.com/runbook/{page_id}",
        page_edit_url=f"https://example.com/runbook/{page_id}/edit",
    )
