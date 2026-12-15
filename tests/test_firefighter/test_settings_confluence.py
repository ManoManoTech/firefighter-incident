"""The Confluence settings component: the app switch and its two feature flags."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

import pytest
from decouple import Config, RepositoryEmpty, UndefinedValueError

from firefighter.firefighter.settings import settings_utils
from firefighter.firefighter.settings.components import common
from firefighter.firefighter.settings.components import confluence as component

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import ModuleType

CONFLUENCE_VARS = (
    "ENABLE_CONFLUENCE",
    "ENABLE_CONFLUENCE_POSTMORTEM",
    "ENABLE_CONFLUENCE_RUNBOOKS",
    "CONFLUENCE_URL",
    "CONFLUENCE_USERNAME",
    "CONFLUENCE_API_KEY",
    "CONFLUENCE_MOCK_CREATE_POSTMORTEM",
    "CONFLUENCE_RUNBOOKS_FOLDER_ID",
    "CONFLUENCE_POSTMORTEM_TEMPLATE_PAGE_ID",
    "CONFLUENCE_POSTMORTEM_FOLDER_ID",
    "CONFLUENCE_POSTMORTEM_SPACE",
)
CONNECTION = {
    "CONFLUENCE_URL": "https://confluence.invalid/wiki/rest/api",
    "CONFLUENCE_USERNAME": "user",
    "CONFLUENCE_API_KEY": "key",
}


@pytest.fixture
def load_component(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., ModuleType]]:
    """Reload the component with only the given environment variables.

    `config` is replaced by one without `.env` repository, so a local `.env`
    does not leak in. The module and the shared INSTALLED_APPS list are restored
    from snapshots afterwards, not by reloading (the environment is still patched
    while the fixture tears down).
    """
    module_snapshot = vars(component).copy()
    installed_apps_snapshot = list(common.INSTALLED_APPS)
    monkeypatch.setattr(settings_utils, "config", Config(RepositoryEmpty()))
    for name in CONFLUENCE_VARS:
        monkeypatch.delenv(name, raising=False)

    def _load(**env: str) -> ModuleType:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        # A reload runs in the same namespace: drop the values of the running
        # configuration, so that a setting left undefined is really absent.
        for name in CONFLUENCE_VARS:
            vars(component).pop(name, None)
        return importlib.reload(component)

    try:
        yield _load
    finally:
        vars(component).clear()
        vars(component).update(module_snapshot)
        common.INSTALLED_APPS[:] = installed_apps_snapshot


def test_flags_are_forced_off_when_the_app_is_off(
    load_component: Callable[..., ModuleType],
) -> None:
    module = load_component(
        ENABLE_CONFLUENCE="False",
        ENABLE_CONFLUENCE_POSTMORTEM="True",
        ENABLE_CONFLUENCE_RUNBOOKS="True",
    )

    assert module.ENABLE_CONFLUENCE_POSTMORTEM is False
    assert module.ENABLE_CONFLUENCE_RUNBOOKS is False
    assert not hasattr(module, "CONFLUENCE_URL")


def test_flags_default_to_the_app_switch(
    load_component: Callable[..., ModuleType],
) -> None:
    module = load_component(
        ENABLE_CONFLUENCE="True",
        CONFLUENCE_RUNBOOKS_FOLDER_ID="1",
        CONFLUENCE_POSTMORTEM_TEMPLATE_PAGE_ID="2",
        CONFLUENCE_POSTMORTEM_FOLDER_ID="3",
        CONFLUENCE_POSTMORTEM_SPACE="SPACE",
        **CONNECTION,
    )

    assert module.ENABLE_CONFLUENCE_POSTMORTEM is True
    assert module.ENABLE_CONFLUENCE_RUNBOOKS is True
    assert "firefighter.confluence" in module.INSTALLED_APPS


def test_runbooks_only_needs_no_postmortem_settings(
    load_component: Callable[..., ModuleType],
) -> None:
    module = load_component(
        ENABLE_CONFLUENCE="True",
        ENABLE_CONFLUENCE_POSTMORTEM="False",
        CONFLUENCE_RUNBOOKS_FOLDER_ID="1",
        **CONNECTION,
    )

    assert module.ENABLE_CONFLUENCE_POSTMORTEM is False
    assert module.ENABLE_CONFLUENCE_RUNBOOKS is True
    assert module.CONFLUENCE_RUNBOOKS_FOLDER_ID == 1
    assert not hasattr(module, "CONFLUENCE_POSTMORTEM_FOLDER_ID")


def test_runbooks_require_their_folder(
    load_component: Callable[..., ModuleType],
) -> None:
    with pytest.raises(UndefinedValueError, match="CONFLUENCE_RUNBOOKS_FOLDER_ID"):
        load_component(
            ENABLE_CONFLUENCE="True",
            ENABLE_CONFLUENCE_POSTMORTEM="False",
            **CONNECTION,
        )
