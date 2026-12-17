"""Improved tests for raid.client module focusing on coverage."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from httpx import HTTPError
from jira.exceptions import JIRAError

from firefighter.jira_app.models import JiraIssue, JiraUser
from firefighter.raid.client import (
    RAID_DEFAULT_JIRA_QRAFT_USER_ID,
    RAID_JIRA_PROJECT_KEY,
    JiraAttachmentError,
    RaidJiraClient,
)
from firefighter.raid.models import FeatureTeam


class TestJiraAttachmentError:
    """Test JiraAttachmentError exception."""

    def test_jira_attachment_error_creation(self):
        """Test creating JiraAttachmentError."""
        error = JiraAttachmentError("Test error message")
        assert str(error) == "Test error message"
        assert isinstance(error, Exception)


@pytest.mark.django_db
class TestRaidJiraClientBasics:
    """Test basic RaidJiraClient functionality."""

    @pytest.fixture
    def mock_jira_client(self):
        """Create a minimal mock RaidJiraClient."""
        with patch(
            "firefighter.jira_app.client.JiraClient.__init__", return_value=None
        ):
            client = RaidJiraClient()
            client.jira = Mock()
            return client

    def test_get_projects(self, mock_jira_client):
        """Test get_projects method."""
        mock_projects = [Mock(key="PROJ1"), Mock(key="PROJ2")]
        mock_jira_client.jira.projects.return_value = mock_projects

        result = mock_jira_client.get_projects()

        mock_jira_client.jira.projects.assert_called_once()
        assert result == mock_projects

    def test_update_issue_fields(self, mock_jira_client):
        """Fields, custom ones included, are pushed to the issue fetched by its id."""
        mock_issue = Mock()
        mock_jira_client.jira.issue.return_value = mock_issue

        mock_jira_client.update_issue_fields(12345, customfield_11064="seller-42")

        mock_jira_client.jira.issue.assert_called_once_with("12345")
        mock_issue.update.assert_called_once_with(
            fields={"customfield_11064": "seller-42"}
        )

    def test_create_issue_basic_success(self, mock_jira_client):
        """Test basic create_issue success."""
        # Mock a JIRA issue response with .raw attribute
        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12345",
            "key": "TEST-123",
            "fields": {
                "summary": "Test issue",
                "description": "Test description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Bug"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Bug",
            summary="Test bug",
            description="Bug description",
            assignee=None,
            reporter="test_reporter",
            priority=1,
        )

        mock_jira_client.jira.create_issue.assert_called_once()
        assert result["id"] == 12345
        assert result["key"] == "TEST-123"

    def test_create_issue_with_valid_business_impact(self, mock_jira_client):
        """Test create_issue with valid business impact values."""
        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12346",
            "key": "TEST-124",
            "fields": {
                "summary": "Test story",
                "description": "Test description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Story"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        # Test each valid business impact value
        for impact in ["Lowest", "Low", "Medium", "High", "Highest"]:
            result = mock_jira_client.create_issue(
                issuetype="Story",
                summary="Test story",
                description="Test description",
                assignee=None,
                reporter="test_reporter",
                priority=2,
                business_impact=impact,
            )
            assert result["id"] == 12346

    def test_create_issue_with_invalid_business_impact(self, mock_jira_client):
        """Test create_issue with invalid business impact."""
        with pytest.raises(ValueError, match="Business impact must be"):
            mock_jira_client.create_issue(
                issuetype="Bug",
                summary="Test bug",
                description="Bug description",
                assignee=None,
                reporter="test_reporter",
                priority=1,
                business_impact="Invalid",
            )

    def test_create_issue_with_na_business_impact(self, mock_jira_client):
        """Test create_issue with N/A business impact (should be ignored)."""
        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12347",
            "key": "TEST-125",
            "fields": {
                "summary": "Test task",
                "description": "Task description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Task"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Task",
            summary="Test task",
            description="Task description",
            assignee=None,
            reporter="test_reporter",
            priority=3,
            business_impact="N/A",
        )

        assert result["id"] == 12347

    def test_create_issue_with_assignee(self, mock_jira_client):
        """Test create_issue with assignee."""
        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12348",
            "key": "TEST-126",
            "fields": {
                "summary": "Test task",
                "description": "Task description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Task"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Task",
            summary="Test task",
            description="Task description",
            assignee="assignee123",
            reporter="test_reporter",
            priority=1,
        )

        assert result["id"] == 12348

    def test_create_issue_with_none_labels(self, mock_jira_client):
        """Test create_issue with None labels (should default to empty string)."""
        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12349",
            "key": "TEST-127",
            "fields": {
                "summary": "Test task",
                "description": "Task description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Task"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Task",
            summary="Test task",
            description="Task description",
            assignee=None,
            reporter="test_reporter",
            priority=None,  # Test None priority
            labels=None,
        )

        assert result["id"] == 12349

    def test_create_issue_with_invalid_priority(self, mock_jira_client):
        """Test create_issue with invalid priority."""
        with pytest.raises(ValueError, match="Priority must be between 1 and 5"):
            mock_jira_client.create_issue(
                issuetype="Bug",
                summary="Test bug",
                description="Bug description",
                assignee=None,
                reporter="test_reporter",
                priority=6,  # Invalid priority
            )

    def test_create_issue_with_all_extra_fields(self, mock_jira_client):
        """Test create_issue with all extra fields."""
        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12350",
            "key": "TEST-128",
            "fields": {
                "summary": "Test comprehensive",
                "description": "Comprehensive description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Story"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Story",
            summary="Test comprehensive",
            description="Base description",
            assignee="assignee123",
            reporter="test_reporter",
            priority=2,
            labels=["label1", "label2"],
            zoho_desk_ticket_id="12345",
            zendesk_ticket_id="67890",
            is_seller_in_golden_list=True,
            is_key_account=True,
            seller_contract_id=999,
            suggested_team_routing="TeamA",
            business_impact="High",
            platform="platform-web",
            environments=["production", "staging"],
            incident_category="Performance",
        )

        assert result["id"] == 12350

    @patch("firefighter.raid.models.FeatureTeam.objects.get")
    def test_create_issue_with_feature_team_routing(
        self, mock_feature_team_get, mock_jira_client
    ):
        """Test create_issue with suggested_team_routing that maps to FeatureTeam."""
        # Mock FeatureTeam
        mock_feature_team = Mock()
        mock_feature_team.jira_project_key = "CUSTOM-PROJ"
        mock_feature_team_get.return_value = mock_feature_team

        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12351",
            "key": "CUSTOM-129",
            "fields": {
                "summary": "Custom project issue",
                "description": "Custom description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Story"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Story",
            summary="Custom project issue",
            description="Custom description",
            assignee=None,
            reporter="test_reporter",
            priority=1,
            suggested_team_routing="CustomTeam",
            project=None,  # Force the method to look up FeatureTeam
        )

        mock_feature_team_get.assert_called_once_with(name="CustomTeam")
        assert result["id"] == 12351

    @patch("firefighter.raid.models.FeatureTeam.objects.get")
    def test_create_issue_with_nonexistent_feature_team(
        self, mock_feature_team_get, mock_jira_client
    ):
        """Test create_issue with suggested_team_routing for nonexistent FeatureTeam."""
        # Mock FeatureTeam.DoesNotExist
        mock_feature_team_get.side_effect = FeatureTeam.DoesNotExist()

        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12352",
            "key": "DEFAULT-130",
            "fields": {
                "summary": "Default project issue",
                "description": "Default description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Bug"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Bug",
            summary="Default project issue",
            description="Default description",
            assignee=None,
            reporter="test_reporter",
            priority=1,
            suggested_team_routing="NonexistentTeam",
            project=None,  # Force the method to look up FeatureTeam
        )

        mock_feature_team_get.assert_called_once_with(name="NonexistentTeam")
        assert result["id"] == 12352

    def test_create_issue_with_explicit_project(self, mock_jira_client):
        """Test create_issue with explicit project (skips FeatureTeam lookup)."""
        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12353",
            "key": "EXPLICIT-131",
            "fields": {
                "summary": "Explicit project issue",
                "description": "Explicit description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Task"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Task",
            summary="Explicit project issue",
            description="Explicit description",
            assignee=None,
            reporter="test_reporter",
            priority=1,
            suggested_team_routing="SomeTeam",
            project="EXPLICIT-PROJ",  # Explicit project bypasses FeatureTeam lookup
        )

        assert result["id"] == 12353

    def test_create_issue_with_jira_error(self, mock_jira_client):
        """Test create_issue when JIRA raises an error."""
        mock_jira_client.jira.create_issue.side_effect = JIRAError("JIRA error")

        with pytest.raises(JIRAError):
            mock_jira_client.create_issue(
                issuetype="Bug",
                summary="Failed bug",
                description="Bug description",
                assignee=None,
                reporter="test_reporter",
                priority=1,
            )

    @staticmethod
    def _issue(key: str) -> Mock:
        issue = Mock()
        issue.raw = {
            "id": "4242",
            "key": key,
            "fields": {
                "summary": "Routed issue",
                "description": "Routed description",
                "assignee": None,
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Incident"},
            },
        }
        return issue

    def test_create_issue_falls_back_to_default_project_on_403(
        self, mock_jira_client, caplog
    ):
        """A feature team project refusing creation must not lose the ticket."""
        mock_jira_client.jira.create_issue.side_effect = [
            JIRAError(status_code=403, text="You do not have permission to create issues in this project."),
            self._issue(f"{RAID_JIRA_PROJECT_KEY}-1"),
        ]

        result = mock_jira_client.create_issue(
            issuetype="Incident",
            summary="Routed issue",
            description="Routed description",
            assignee=None,
            reporter="reporter123",
            priority=5,
            suggested_team_routing="Customer Activation",
            project="UP",
        )

        assert result["key"] == f"{RAID_JIRA_PROJECT_KEY}-1"
        first_call, second_call = mock_jira_client.jira.create_issue.call_args_list
        assert first_call.kwargs["project"] == "UP"
        assert second_call.kwargs["project"] == RAID_JIRA_PROJECT_KEY
        assert "project was refused by Jira" in second_call.kwargs["description"]
        assert second_call.kwargs["summary"] == first_call.kwargs["summary"]
        assert "Jira refused to create an issue in project UP" in caplog.text

    def test_create_issue_does_not_fall_back_when_default_project_refuses(
        self, mock_jira_client
    ):
        """No retry loop when the default project itself refuses creation."""
        mock_jira_client.jira.create_issue.side_effect = JIRAError(status_code=403, text="Forbidden")

        with pytest.raises(JIRAError):
            mock_jira_client.create_issue(
                issuetype="Incident",
                summary="Issue",
                description="Description",
                assignee=None,
                reporter="reporter123",
                priority=3,
                project=RAID_JIRA_PROJECT_KEY,
            )
        mock_jira_client.jira.create_issue.assert_called_once()

    def test_create_issue_does_not_fall_back_on_other_errors(self, mock_jira_client):
        """Only a permission refusal triggers the fallback, not e.g. an invalid field."""
        mock_jira_client.jira.create_issue.side_effect = JIRAError(status_code=400, text="Field invalid")

        with pytest.raises(JIRAError):
            mock_jira_client.create_issue(
                issuetype="Incident",
                summary="Issue",
                description="Description",
                assignee=None,
                reporter="reporter123",
                priority=5,
                project="UP",
            )
        mock_jira_client.jira.create_issue.assert_called_once()

    @staticmethod
    def _jira_error(body: object, status_code: int = 400) -> JIRAError:
        response = Mock()
        response.json.return_value = body
        return JIRAError(status_code=status_code, text="Refused", response=response)

    def _invalid_reporter_error(self) -> JIRAError:
        return self._jira_error({
            "errorMessages": [],
            "errors": {"reporter": "The reporter specified is not a user."},
        })

    def _create(self, client, reporter: str):
        return client.create_issue(
            issuetype="Incident",
            summary="Issue",
            description="Description",
            assignee=None,
            reporter=reporter,
            priority=5,
            project=RAID_JIRA_PROJECT_KEY,
        )

    def test_create_issue_refreshes_a_stale_reporter_account(
        self, mock_jira_client, jira_user_factory, caplog
    ):
        """A recreated Atlassian account: the cached account id moves to the new one."""
        stale = jira_user_factory(id="stale-account")
        JiraIssue.objects.create(
            id=777, key="OLD-1", summary="Old", description="", reporter=stale
        )
        mock_jira_client.jira.search_users.return_value = [
            Mock(raw={"accountId": "new-account", "emailAddress": stale.user.email})
        ]
        mock_jira_client.jira.create_issue.side_effect = [
            self._invalid_reporter_error(),
            self._issue(f"{RAID_JIRA_PROJECT_KEY}-1"),
        ]

        result = self._create(mock_jira_client, "stale-account")

        assert result["key"] == f"{RAID_JIRA_PROJECT_KEY}-1"
        first_call, second_call = mock_jira_client.jira.create_issue.call_args_list
        assert first_call.kwargs["reporter"] == {"id": "stale-account"}
        assert second_call.kwargs["reporter"] == {"id": "new-account"}
        assert second_call.kwargs["description"] == "Description"
        assert JiraUser.objects.get(id="new-account").user == stale.user
        assert not JiraUser.objects.filter(id="stale-account").exists()
        assert JiraIssue.objects.get(id=777).reporter_id == "new-account"
        assert "refreshed to new-account" in caplog.text

    def test_create_issue_falls_back_to_default_reporter(
        self, mock_jira_client, jira_user_factory, caplog
    ):
        """No other account for the person: the default account reports, naming them."""
        stale = jira_user_factory(id="gone-account")
        mock_jira_client.jira.search_users.return_value = []
        mock_jira_client.jira.create_issue.side_effect = [
            self._invalid_reporter_error(),
            self._issue(f"{RAID_JIRA_PROJECT_KEY}-2"),
        ]

        result = self._create(mock_jira_client, "gone-account")

        assert result["key"] == f"{RAID_JIRA_PROJECT_KEY}-2"
        second_call = mock_jira_client.jira.create_issue.call_args_list[1]
        assert second_call.kwargs["reporter"] == {"id": RAID_DEFAULT_JIRA_QRAFT_USER_ID}
        assert f"Reported by {stale.user.email}" in second_call.kwargs["description"]
        assert JiraUser.objects.filter(id="gone-account").exists()
        assert any(
            record.levelname == "ERROR" and "gone-account" in record.getMessage()
            for record in caplog.records
        )

    def test_create_issue_default_reporter_names_an_unknown_account(
        self, mock_jira_client
    ):
        """A refused account id that is not cached is named as such."""
        mock_jira_client.jira.create_issue.side_effect = [
            self._invalid_reporter_error(),
            self._issue(f"{RAID_JIRA_PROJECT_KEY}-3"),
        ]

        self._create(mock_jira_client, "unknown-account")

        second_call = mock_jira_client.jira.create_issue.call_args_list[1]
        assert second_call.kwargs["reporter"] == {"id": RAID_DEFAULT_JIRA_QRAFT_USER_ID}
        assert "Reported by unknown-account" in second_call.kwargs["description"]
        mock_jira_client.jira.search_users.assert_not_called()

    def test_create_issue_tells_the_key_once_after_a_refused_reporter(
        self, mock_jira_client
    ):
        """`on_created` hears of the issue Jira created, not of the refused attempt."""
        key = f"{RAID_JIRA_PROJECT_KEY}-4"
        mock_jira_client.jira.create_issue.side_effect = [
            self._invalid_reporter_error(),
            Mock(key=key),
        ]
        mock_jira_client.jira.issue.return_value = self._issue(key)
        on_created = Mock()

        result = mock_jira_client.create_issue(
            issuetype="Incident",
            summary="Issue",
            description="Description",
            assignee=None,
            reporter="unknown-account",
            priority=5,
            project=RAID_JIRA_PROJECT_KEY,
            on_created=on_created,
        )

        assert result["key"] == key
        on_created.assert_called_once_with(key)
        first_call, second_call = mock_jira_client.jira.create_issue.call_args_list
        assert first_call.kwargs["prefetch"] is False
        assert second_call.kwargs["prefetch"] is False
        assert second_call.kwargs["reporter"] == {"id": RAID_DEFAULT_JIRA_QRAFT_USER_ID}
        mock_jira_client.jira.issue.assert_called_once_with(key)

    def test_create_issue_does_not_retry_when_default_reporter_is_refused(
        self, mock_jira_client
    ):
        """No retry loop when the default account itself is refused."""
        mock_jira_client.jira.create_issue.side_effect = self._invalid_reporter_error()

        with pytest.raises(JIRAError):
            self._create(mock_jira_client, RAID_DEFAULT_JIRA_QRAFT_USER_ID)
        mock_jira_client.jira.create_issue.assert_called_once()

    @pytest.mark.parametrize(
        ("body", "status_code"),
        [
            pytest.param({"errors": {"summary": "Field required."}}, 400, id="other-field"),
            pytest.param({"errors": {"reporter": "Refused."}}, 500, id="not-a-400"),
            pytest.param(["not", "a", "dict"], 400, id="non-dict-body"),
            pytest.param({"errorMessages": ["Bad request"]}, 400, id="no-field-errors"),
        ],
    )
    def test_create_issue_raises_other_errors(
        self, mock_jira_client, body, status_code
    ):
        """Only a refused reporter triggers the reporter fallback."""
        mock_jira_client.jira.create_issue.side_effect = self._jira_error(
            body, status_code
        )

        with pytest.raises(JIRAError):
            self._create(mock_jira_client, "reporter123")
        mock_jira_client.jira.create_issue.assert_called_once()

    def test_create_issue_raises_on_unreadable_error_body(self, mock_jira_client):
        """A 400 whose body is not JSON is not mistaken for a refused reporter."""
        error = self._jira_error({})
        error.response.json.side_effect = ValueError("not JSON")
        mock_jira_client.jira.create_issue.side_effect = error

        with pytest.raises(JIRAError):
            self._create(mock_jira_client, "reporter123")
        mock_jira_client.jira.create_issue.assert_called_once()

    @pytest.mark.parametrize(
        ("found_account_id", "email"),
        [
            pytest.param("same-account", "same.person@example.com", id="same-account-id"),
            pytest.param("", "same.person@example.com", id="no-account-id"),
            pytest.param("other-account", "", id="no-email"),
        ],
    )
    def test_refresh_jira_user_keeps_the_account_when_nothing_better(
        self, mock_jira_client, jira_user_factory, user_factory, found_account_id, email
    ):
        """Nothing is moved when Jira gives no other account id for the person."""
        jira_user_factory(id="same-account", user=user_factory(email=email))
        mock_jira_client.jira.search_users.return_value = [
            Mock(raw={"accountId": found_account_id, "emailAddress": email})
        ]

        assert mock_jira_client.refresh_jira_user("same-account") is None
        assert JiraUser.objects.filter(id="same-account").exists()

    @pytest.mark.parametrize(
        "found",
        [
            pytest.param({"emailAddress": "someone.else@example.com"}, id="other-email"),
            pytest.param({"active": False}, id="inactive"),
            pytest.param({"accountType": "customer"}, id="customer-account"),
        ],
    )
    def test_refresh_jira_user_ignores_a_hit_that_is_not_the_person(
        self, mock_jira_client, jira_user_factory, found
    ):
        """Only an exact email match on an active Atlassian account is trusted."""
        stale = jira_user_factory(id="stale-account")
        mock_jira_client.jira.search_users.return_value = [
            Mock(
                raw={
                    "accountId": "new-account",
                    "emailAddress": stale.user.email,
                    **found,
                }
            )
        ]

        assert mock_jira_client.refresh_jira_user("stale-account") is None
        assert JiraUser.objects.filter(id="stale-account").exists()
        assert not JiraUser.objects.filter(id="new-account").exists()

    def test_refresh_jira_user_skips_the_deactivated_old_account(
        self, mock_jira_client, jira_user_factory
    ):
        """The old account, deactivated, comes back in the search: the new one is used."""
        stale = jira_user_factory(id="stale-account")
        email = stale.user.email
        mock_jira_client.jira.search_users.return_value = [
            Mock(raw={"accountId": "stale-account", "emailAddress": email, "active": False}),
            Mock(raw={"accountId": "new-account", "emailAddress": email, "active": True}),
        ]

        refreshed = mock_jira_client.refresh_jira_user("stale-account")

        assert refreshed is not None
        assert refreshed.id == "new-account"
        mock_jira_client.jira.search_users.assert_called_once_with(query=email)

    def test_refresh_jira_user_ignores_two_active_accounts(
        self, mock_jira_client, jira_user_factory
    ):
        """Two active accounts with the same email: no way to choose, nothing moves."""
        stale = jira_user_factory(id="stale-account")
        email = stale.user.email
        mock_jira_client.jira.search_users.return_value = [
            Mock(raw={"accountId": "new-account", "emailAddress": email}),
            Mock(raw={"accountId": "other-account", "emailAddress": email}),
        ]

        assert mock_jira_client.refresh_jira_user("stale-account") is None
        assert JiraUser.objects.filter(id="stale-account").exists()

    def test_refresh_jira_user_survives_a_failed_search(
        self, mock_jira_client, jira_user_factory, caplog
    ):
        """A failed user search leaves the account alone and is logged."""
        jira_user_factory(id="stale-account")
        mock_jira_client.jira.search_users.side_effect = self._jira_error({}, 500)

        assert mock_jira_client.refresh_jira_user("stale-account") is None
        assert JiraUser.objects.filter(id="stale-account").exists()
        assert "Jira user search failed for stale-account" in caplog.text

    def test_refresh_jira_user_does_not_take_another_users_account(
        self, mock_jira_client, jira_user_factory
    ):
        """An account id already mapped to someone else is not reassigned."""
        stale = jira_user_factory(id="stale-account")
        other = jira_user_factory(id="taken-account")
        mock_jira_client.jira.search_users.return_value = [
            Mock(raw={"accountId": "taken-account", "emailAddress": stale.user.email})
        ]

        assert mock_jira_client.refresh_jira_user("stale-account") is None
        assert JiraUser.objects.get(id="taken-account").user == other.user
        assert JiraUser.objects.filter(id="stale-account").exists()

    def test_refresh_jira_user_moves_assigned_issues(
        self, mock_jira_client, jira_user_factory
    ):
        """Issues assigned to the stale account follow it to the new one."""
        stale = jira_user_factory(id="stale-account")
        reporter = jira_user_factory(id="reporter-account")
        JiraIssue.objects.create(
            id=778, key="OLD-2", summary="Old", description="",
            reporter=reporter, assignee=stale,
        )
        mock_jira_client.jira.search_users.return_value = [
            Mock(raw={"accountId": "new-account", "emailAddress": stale.user.email})
        ]

        refreshed = mock_jira_client.refresh_jira_user("stale-account")

        assert refreshed is not None
        assert refreshed.id == "new-account"
        assert JiraIssue.objects.get(id=778).assignee_id == "new-account"

    def test_get_issue_labels(self, mock_jira_client):
        mock_jira_client.jira.issue.return_value.fields.labels = ["goldenList", "p5"]

        assert mock_jira_client.get_issue_labels(42) == ["goldenList", "p5"]
        mock_jira_client.jira.issue.assert_called_once_with("42", fields="labels")

    @staticmethod
    def _grant_create(client, *, allowed: bool) -> None:
        client.jira.my_permissions.return_value = {
            "permissions": {"CREATE_ISSUES": {"havePermission": allowed}}
        }

    def test_project_creation_problem_none_for_open_project(self, mock_jira_client):
        mock_jira_client.jira.project.return_value = Mock(raw={"key": "DATA"})
        self._grant_create(mock_jira_client, allowed=True)

        assert mock_jira_client.get_project_creation_problem("DATA") is None

    def test_project_creation_problem_archived(self, mock_jira_client):
        mock_jira_client.jira.project.return_value = Mock(raw={"key": "UP", "archived": True})

        assert mock_jira_client.get_project_creation_problem("UP") == "archived"

    def test_project_creation_problem_not_found(self, mock_jira_client):
        mock_jira_client.jira.project.side_effect = JIRAError(status_code=404, text="No project")

        assert "not found" in mock_jira_client.get_project_creation_problem("SEC")

    def test_project_creation_problem_no_create_permission(self, mock_jira_client):
        mock_jira_client.jira.project.return_value = Mock(raw={"key": "PO"})
        self._grant_create(mock_jira_client, allowed=False)

        assert "not open to issue creation" in mock_jira_client.get_project_creation_problem("PO")

    def test_project_creation_problem_raises_other_errors(self, mock_jira_client):
        mock_jira_client.jira.project.side_effect = JIRAError(status_code=500, text="Jira down")

        with pytest.raises(JIRAError):
            mock_jira_client.get_project_creation_problem("DATA")

    def test_create_issue_zendesk_field_mapping(self, mock_jira_client):
        """Test that zendesk_ticket_id is correctly mapped to customfield_10895."""
        mock_issue = Mock()
        mock_issue.raw = {
            "id": "12355",
            "key": "TEST-130",
            "fields": {
                "summary": "Test zendesk mapping",
                "description": "Test description",
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Bug"},
            },
        }
        mock_jira_client.jira.create_issue.return_value = mock_issue

        result = mock_jira_client.create_issue(
            issuetype="Bug",
            summary="Test zendesk mapping",
            description="Test description",
            assignee=None,
            reporter="test_reporter",
            priority=1,
            zendesk_ticket_id="ZD-98765",
        )

        # Verify create_issue was called with customfield_10895
        call_kwargs = mock_jira_client.jira.create_issue.call_args[1]
        assert "customfield_10895" in call_kwargs
        assert call_kwargs["customfield_10895"] == "ZD-98765"
        assert result["id"] == 12355
        assert result["key"] == "TEST-130"

    def test_jira_object_static_method(self):
        """Test _jira_object static method."""
        test_issue = {
            "id": "12345",
            "key": "TEST-123",
            "fields": {
                "summary": "Test issue",
                "description": "Test description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Bug"},
            },
        }

        result = RaidJiraClient._jira_object(test_issue)

        assert result["id"] == 12345
        assert result["key"] == "TEST-123"
        assert result["summary"] == "Test issue"
        assert result["description"] == "Test description"

    def test_jira_object_invalid_type(self):
        """Test _jira_object with invalid input type."""
        with pytest.raises(AttributeError):
            RaidJiraClient._jira_object("invalid_input")

    def test_jira_object_missing_id(self):
        """Test _jira_object with missing ID."""
        test_issue = {
            "key": "TEST-123",
            "fields": {
                "summary": "Test issue",
                "description": "Test description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Bug"},
            },
        }

        with pytest.raises(TypeError, match="Jira ID not found"):
            RaidJiraClient._jira_object(test_issue)

    def test_jira_object_missing_required_fields(self):
        """Test _jira_object with missing required fields."""
        test_issue = {
            "id": "12345",
            "key": "TEST-123",
            "fields": {
                "summary": "Test issue",
                "description": None,  # Missing description
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Bug"},
            },
        }

        with pytest.raises(TypeError, match="Jira object has wrong type"):
            RaidJiraClient._jira_object(test_issue)

    def test_jira_object_missing_key(self):
        """Test _jira_object with missing key."""
        test_issue = {
            "id": "12345",
            "key": None,
            "fields": {
                "summary": "Test issue",
                "description": "Test description",
                "assignee": {"accountId": "assignee123"},
                "reporter": {"accountId": "reporter123"},
                "issuetype": {"name": "Bug"},
            },
        }

        with pytest.raises(TypeError, match="Jira key is None"):
            RaidJiraClient._jira_object(test_issue)


@pytest.mark.django_db
class TestRaidJiraClientAttachments:
    """Test attachment functionality."""

    @patch("firefighter.raid.client.HttpClient")
    @patch("firefighter.raid.client.client")
    def test_add_attachments_success(self, mock_client, mock_http_client_class):
        """Test successful attachment addition."""
        # Setup HTTP client mock
        mock_http_client = Mock()
        mock_http_client_class.return_value = mock_http_client

        mock_response = Mock()
        mock_response.content = b"fake file content"
        mock_response.headers = {"content-type": "image/png"}
        mock_http_client.get.return_value = mock_response

        # Setup JIRA mock
        mock_client.jira.add_attachment.return_value = Mock()

        # Test the method
        RaidJiraClient.add_attachments_to_issue(
            "TEST-123", ["https://example.com/image.png"]
        )

        mock_http_client.get.assert_called_once_with("https://example.com/image.png")
        mock_client.jira.add_attachment.assert_called_once()

    @patch("firefighter.raid.client.HttpClient")
    def test_add_attachments_http_error(self, mock_http_client_class):
        """Test attachment with HTTP error."""
        mock_http_client = Mock()
        mock_http_client_class.return_value = mock_http_client
        mock_http_client.get.side_effect = HTTPError("Network error")

        with pytest.raises(
            JiraAttachmentError, match="Error while adding attachment to issue"
        ):
            RaidJiraClient.add_attachments_to_issue(
                "TEST-123", ["https://bad-url.com/file.png"]
            )

    @patch("firefighter.raid.client.HttpClient")
    @patch("firefighter.raid.client.client")
    def test_add_attachments_jira_error(self, mock_client, mock_http_client_class):
        """Test attachment with JIRA error."""
        # Setup HTTP client mock
        mock_http_client = Mock()
        mock_http_client_class.return_value = mock_http_client

        mock_response = Mock()
        mock_response.content = b"file content"
        mock_response.headers = {"content-type": "text/plain"}
        mock_http_client.get.return_value = mock_response

        # Setup JIRA to fail
        mock_client.jira.add_attachment.side_effect = JIRAError(
            "JIRA attachment failed"
        )

        with pytest.raises(
            JiraAttachmentError, match="Error while adding attachment to issue"
        ):
            RaidJiraClient.add_attachments_to_issue(
                "TEST-123", ["https://example.com/file.txt"]
            )
