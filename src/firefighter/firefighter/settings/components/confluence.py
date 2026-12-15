from __future__ import annotations

from firefighter.firefighter.settings.components.common import INSTALLED_APPS
from firefighter.firefighter.settings.settings_utils import config

ENABLE_CONFLUENCE = config("ENABLE_CONFLUENCE", cast=bool, default=False)
"""Enable the Confluence app.

This installs the app and its connection settings. What the app does is chosen
with [`ENABLE_CONFLUENCE_POSTMORTEM`][firefighter.firefighter.settings.components.confluence.ENABLE_CONFLUENCE_POSTMORTEM]
and [`ENABLE_CONFLUENCE_RUNBOOKS`][firefighter.firefighter.settings.components.confluence.ENABLE_CONFLUENCE_RUNBOOKS].
Existing Confluence post-mortems stay visible as long as the app is installed.
"""

ENABLE_CONFLUENCE_POSTMORTEM: bool = ENABLE_CONFLUENCE and config(
    "ENABLE_CONFLUENCE_POSTMORTEM", cast=bool, default=ENABLE_CONFLUENCE
)
"""Create and require post-mortems on Confluence.

Defaults to the value of `ENABLE_CONFLUENCE`. Always `False` when the Confluence
app is disabled, even if the environment variable is set to `True`.
"""

ENABLE_CONFLUENCE_RUNBOOKS: bool = ENABLE_CONFLUENCE and config(
    "ENABLE_CONFLUENCE_RUNBOOKS", cast=bool, default=ENABLE_CONFLUENCE
)
"""Serve the runbooks list and API, and sync runbooks from Confluence.

Defaults to the value of `ENABLE_CONFLUENCE`. Always `False` when the Confluence
app is disabled, even if the environment variable is set to `True`.
"""

if ENABLE_CONFLUENCE:
    INSTALLED_APPS += ("firefighter.confluence",)

    CONFLUENCE_USERNAME: str = config("CONFLUENCE_USERNAME")
    "The Confluence username to use."
    CONFLUENCE_API_KEY: str = config("CONFLUENCE_API_KEY")
    "The Confluence API key to use."
    CONFLUENCE_URL: str = config("CONFLUENCE_URL")
    "The Confluence URL to use. If no protocol is defined, https will be used."
    CONFLUENCE_MOCK_CREATE_POSTMORTEM: bool = config(
        "CONFLUENCE_MOCK_CREATE_POSTMORTEM", default=False, cast=bool
    )
    "Fake the creation of Confluence post-mortem pages instead of calling Confluence, for development."

    if ENABLE_CONFLUENCE_RUNBOOKS:
        CONFLUENCE_RUNBOOKS_FOLDER_ID: int = config(
            "CONFLUENCE_RUNBOOKS_FOLDER_ID", cast=int
        )
        "The Confluence page ID where runbooks are stored. Required when runbooks are enabled."

    if ENABLE_CONFLUENCE_POSTMORTEM:
        CONFLUENCE_POSTMORTEM_TEMPLATE_PAGE_ID: int = config(
            "CONFLUENCE_POSTMORTEM_TEMPLATE_PAGE_ID", cast=int
        )
        "The Confluence page ID of the template to use for postmortems. Required when Confluence post-mortems are enabled."

        CONFLUENCE_POSTMORTEM_FOLDER_ID: int = config(
            "CONFLUENCE_POSTMORTEM_FOLDER_ID", cast=int
        )
        "The Confluence page ID  where to create and nest postmortems. Required when Confluence post-mortems are enabled."

        CONFLUENCE_POSTMORTEM_SPACE: str = config("CONFLUENCE_POSTMORTEM_SPACE")
        "XXX To rename CONFLUENCE_DEFAULT_SPACE. The Confluence space where to create pages by default, mainly for postmortems. Required when Confluence post-mortems are enabled."
