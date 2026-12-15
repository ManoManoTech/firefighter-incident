"""The Confluence service reads per-feature settings when they are used.

Importing the service must not require the post-mortem or runbook settings: they
are only defined when their feature is enabled.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

    from pytest_django.fixtures import SettingsWrapper

FEATURE_SETTINGS = (
    "CONFLUENCE_POSTMORTEM_FOLDER_ID",
    "CONFLUENCE_POSTMORTEM_TEMPLATE_PAGE_ID",
    "CONFLUENCE_POSTMORTEM_SPACE",
    "CONFLUENCE_RUNBOOKS_FOLDER_ID",
)


@pytest.fixture
def service_module(settings: SettingsWrapper) -> ModuleType:
    """The service module, with only the connection settings defined."""
    settings.CONFLUENCE_URL = "https://confluence.invalid/wiki/rest/api"
    settings.CONFLUENCE_USERNAME = "user"
    settings.CONFLUENCE_API_KEY = "key"
    settings.CONFLUENCE_MOCK_CREATE_POSTMORTEM = False
    for name in FEATURE_SETTINGS:
        if hasattr(settings, name):
            delattr(settings, name)
    return importlib.import_module("firefighter.confluence.service")


def test_missing_feature_setting_fails_only_when_used(
    service_module: ModuleType,
) -> None:
    service = service_module.ConfluenceService()

    with pytest.raises(AttributeError, match="CONFLUENCE_POSTMORTEM_FOLDER_ID"):
        _ = service.postmortem_folder_id


def test_service_reads_feature_settings_when_used(
    service_module: ModuleType, settings: SettingsWrapper
) -> None:
    service = service_module.ConfluenceService()
    settings.CONFLUENCE_POSTMORTEM_FOLDER_ID = "11"
    settings.CONFLUENCE_POSTMORTEM_TEMPLATE_PAGE_ID = "22"
    settings.CONFLUENCE_RUNBOOKS_FOLDER_ID = "33"
    settings.CONFLUENCE_POSTMORTEM_SPACE = "SPACE"

    assert service.postmortem_folder_id == 11
    assert service.postmortem_template_page_id == 22
    assert service.runbooks_folder_id == 33
    assert service.default_space == "SPACE"
