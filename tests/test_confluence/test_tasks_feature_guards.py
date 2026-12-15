"""Each Confluence task only runs when its feature is enabled.

The task modules import the Confluence service, whose class body reads the
connection settings: they are set before the first import.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import TYPE_CHECKING
from unittest.mock import NonCallableMock

import pytest
from django.apps import apps

from firefighter.confluence.models import ConfluencePage

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper
    from pytest_mock import MockerFixture

TASKS = "firefighter.confluence.tasks"


@pytest.fixture
def import_task(settings: SettingsWrapper):
    settings.CONFLUENCE_URL = "https://confluence.invalid/wiki/rest/api"
    settings.CONFLUENCE_USERNAME = "user"
    settings.CONFLUENCE_API_KEY = "key"
    settings.CONFLUENCE_MOCK_CREATE_POSTMORTEM = False

    def _import(name: str) -> ModuleType:
        return importlib.import_module(f"{TASKS}.{name}")

    return _import


@pytest.fixture
def untouchable_service() -> NonCallableMock:
    """A service that fails on any attribute access, properties included."""
    return NonCallableMock(spec=[])


@pytest.mark.parametrize(
    ("module", "task", "flag"),
    [
        ("sync_runbooks", "sync_runbooks", "ENABLE_CONFLUENCE_RUNBOOKS"),
        ("sort_runbooks", "sort_runbooks", "ENABLE_CONFLUENCE_RUNBOOKS"),
        ("sync_postmortems", "sync_postmortems", "ENABLE_CONFLUENCE_POSTMORTEM"),
        (
            "archive_postmortems",
            "archive_and_sort_postmortems",
            "ENABLE_CONFLUENCE_POSTMORTEM",
        ),
    ],
)
def test_task_skips_when_its_feature_is_disabled(
    settings: SettingsWrapper,
    mocker: MockerFixture,
    import_task,
    untouchable_service: NonCallableMock,
    module: str,
    task: str,
    flag: str,
) -> None:
    mod = import_task(module)
    mocker.patch.object(mod, "confluence_service", untouchable_service)
    setattr(settings, flag, False)

    assert getattr(mod, task)() is None


class TestSyncPagesContent:
    @staticmethod
    @pytest.mark.parametrize(
        ("runbooks", "postmortems", "expected_filter"),
        [
            (True, False, {"runbook__isnull": False}),
            (False, True, {"postmortem__isnull": False}),
        ],
    )
    def test_only_the_pages_of_the_enabled_feature(
        settings: SettingsWrapper,
        mocker: MockerFixture,
        import_task,
        *,
        runbooks: bool,
        postmortems: bool,
        expected_filter: dict[str, bool],
    ) -> None:
        mod = import_task("sync_pages_content")
        settings.ENABLE_CONFLUENCE_RUNBOOKS = runbooks
        settings.ENABLE_CONFLUENCE_POSTMORTEM = postmortems
        objects = mocker.patch.object(mod.ConfluencePage, "objects")
        objects.filter.return_value = []

        mod.sync_pages_content()

        objects.filter.assert_called_once_with(**expected_filter)
        objects.all.assert_not_called()

    @staticmethod
    def test_all_pages_when_both_features_are_enabled(
        settings: SettingsWrapper, mocker: MockerFixture, import_task
    ) -> None:
        mod = import_task("sync_pages_content")
        settings.ENABLE_CONFLUENCE_RUNBOOKS = True
        settings.ENABLE_CONFLUENCE_POSTMORTEM = True
        objects = mocker.patch.object(mod.ConfluencePage, "objects")
        objects.all.return_value = []

        mod.sync_pages_content()

        objects.all.assert_called_once_with()
        objects.filter.assert_not_called()

    @staticmethod
    def test_nothing_when_no_feature_is_enabled(
        settings: SettingsWrapper,
        mocker: MockerFixture,
        import_task,
        untouchable_service: NonCallableMock,
    ) -> None:
        mod = import_task("sync_pages_content")
        settings.ENABLE_CONFLUENCE_RUNBOOKS = False
        settings.ENABLE_CONFLUENCE_POSTMORTEM = False
        objects = mocker.patch.object(mod.ConfluencePage, "objects")
        mocker.patch.object(mod, "confluence_service", untouchable_service)

        mod.sync_pages_content()

        assert not objects.mock_calls

    @staticmethod
    @pytest.mark.parametrize("relation", ["runbook", "postmortem"])
    def test_filters_use_the_child_page_relations(relation: str) -> None:
        """The multi-table children are reachable from ConfluencePage by these names."""
        if not apps.is_installed("firefighter.confluence"):
            pytest.skip("The child relations are only registered with the app installed.")
        query = str(
            ConfluencePage.objects.filter(**{f"{relation}__isnull": False}).query
        )

        assert f"confluence_{relation}" in query
