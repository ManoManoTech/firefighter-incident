"""Tests for raid.service module."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest

from firefighter.jira_app.client import JiraAPIError, JiraUserNotFoundError
from firefighter.raid.service import get_jira_user_from_user


@pytest.mark.django_db
class TestGetJiraUserFromUser:
    """Test get_jira_user_from_user function."""

    @patch("firefighter.raid.service.jira_client")
    def test_get_jira_user_success(self, mock_jira_client, admin_user):
        """Test successful get_jira_user_from_user."""
        mock_jira_user = Mock()
        mock_jira_user.id = "test_jira_id"
        mock_jira_client.get_jira_user_from_user.return_value = mock_jira_user

        result = get_jira_user_from_user(admin_user)

        mock_jira_client.get_jira_user_from_user.assert_called_once_with(admin_user)
        assert result == mock_jira_user

    @patch("firefighter.raid.service.jira_client")
    def test_get_jira_user_fallback_to_default(self, mock_jira_client, admin_user):
        """Test fallback to default user when jira_client fails."""

        # Make the first call fail
        mock_jira_client.get_jira_user_from_user.side_effect = JiraAPIError("API error")

        # Mock the fallback call to succeed
        mock_fallback_user = Mock()
        mock_fallback_user.id = "fallback_id"
        mock_jira_client.get_jira_user_from_jira_id.return_value = mock_fallback_user

        result = get_jira_user_from_user(admin_user)

        # Should call the fallback method
        mock_jira_client.get_jira_user_from_jira_id.assert_called_once()
        assert result == mock_fallback_user

    @pytest.mark.parametrize(
        "error",
        [
            JiraUserNotFoundError("User not found in Jira."),
            ValueError("Invalid username ''"),
        ],
        ids=["no_jira_account", "no_email"],
    )
    @patch("firefighter.raid.service.jira_client")
    def test_get_jira_user_fallback_when_user_has_no_jira_account(
        self, mock_jira_client, error, admin_user, caplog
    ):
        """A user without a Jira account, such as a service user, gets the default Jira user."""
        mock_jira_client.get_jira_user_from_user.side_effect = error
        mock_fallback_user = Mock()
        mock_fallback_user.id = "fallback_id"
        mock_jira_client.get_jira_user_from_jira_id.return_value = mock_fallback_user

        with caplog.at_level("WARNING", logger="firefighter.raid.service"):
            result = get_jira_user_from_user(admin_user)

        mock_jira_client.get_jira_user_from_jira_id.assert_called_once()
        assert result == mock_fallback_user
        # An expected case: it must not be logged as an error
        assert not [r for r in caplog.records if r.levelname == "ERROR"]

    @patch("firefighter.raid.service.jira_client")
    def test_a_bot_gets_the_default_jira_user_without_a_lookup(
        self, mock_jira_client, admin_user
    ):
        """Looked up by the start of its email, a bot could match a person and take their Jira account."""
        admin_user.bot = True
        admin_user.save()
        mock_fallback_user = Mock()
        mock_jira_client.get_jira_user_from_jira_id.return_value = mock_fallback_user

        result = get_jira_user_from_user(admin_user)

        mock_jira_client.get_jira_user_from_user.assert_not_called()
        mock_jira_client.get_jira_user_from_jira_id.assert_called_once()
        assert result == mock_fallback_user

    @patch("firefighter.raid.service.jira_client")
    @patch("firefighter.raid.service.JiraUser")
    def test_get_jira_user_fallback_to_db(self, mock_jira_user_model, mock_jira_client, admin_user):
        """Test fallback to database when both API calls fail."""

        # Make both API calls fail
        mock_jira_client.get_jira_user_from_user.side_effect = JiraAPIError("API error")
        mock_jira_client.get_jira_user_from_jira_id.side_effect = JiraUserNotFoundError("User not found")

        # Mock database fallback
        mock_db_user = Mock()
        mock_db_user.id = "db_user_id"
        mock_jira_user_model.objects.get.return_value = mock_db_user

        result = get_jira_user_from_user(admin_user)

        # Should try both API calls then fallback to DB
        mock_jira_client.get_jira_user_from_user.assert_called_once_with(admin_user)
        mock_jira_client.get_jira_user_from_jira_id.assert_called_once()
        mock_jira_user_model.objects.get.assert_called_once()
        assert result == mock_db_user
