"""Tests for AccountIdJIRA, the JIRA client that adds watchers by account id."""

from __future__ import annotations

from unittest.mock import Mock, patch

from firefighter.jira_app.client import AccountIdJIRA, JiraClient

ACCOUNT_ID = "5b10ac8d82e05b22cc7d4ef5"


def _offline_jira() -> AccountIdJIRA:
    """Build an AccountIdJIRA without its constructor, which calls the Jira API."""
    jira = AccountIdJIRA.__new__(AccountIdJIRA)
    jira._options = {
        "server": "https://jira.example.com",
        "rest_path": "api",
        "rest_api_version": "2",
    }
    jira._session = Mock()
    return jira


class TestAccountIdJIRAAddWatcher:
    def test_posts_the_account_id_to_the_issue_watchers(self) -> None:
        jira = _offline_jira()

        response = jira.add_watcher("INC-42", ACCOUNT_ID)

        jira._session.post.assert_called_once_with(
            "https://jira.example.com/rest/api/2/issue/INC-42/watchers",
            data=f'"{ACCOUNT_ID}"',
        )
        assert response is jira._session.post.return_value

    def test_does_not_search_for_the_user(self) -> None:
        jira = _offline_jira()

        with patch.object(AccountIdJIRA, "search_users") as search_users:
            jira.add_watcher(10042, ACCOUNT_ID)

        search_users.assert_not_called()


def test_jira_client_builds_an_account_id_jira() -> None:
    with patch("firefighter.jira_app.client.AccountIdJIRA") as account_id_jira:
        assert JiraClient().jira is account_id_jira.return_value
