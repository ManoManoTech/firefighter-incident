"""Tests for JiraClient workflow transitions, user resolution and assignment."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import Mock

import pytest
from django import db
from jira.exceptions import JIRAError

from firefighter.incidents.factories import UserFactory
from firefighter.incidents.models.user import User
from firefighter.jira_app.client import (
    JiraAPIError,
    JiraClient,
    JiraUserDatabaseError,
    JiraUserNotFoundError,
)
from firefighter.jira_app.models import JiraUser
from firefighter.jira_app.utils import get_transitions_to_apply

INCOMING, IN_PROGRESS, CLOSED = 10, 20, 30


def _status(step: int, status_id: int, name: str) -> dict[str, Any]:
    return {
        "id": f"S<{step}>",
        "name": name,
        "stepId": step,
        "statusId": status_id,
        "initial": step == 1,
        "x": 0,
        "y": 0,
    }


def _transition(
    name: str, source: str, target: str, *, initial: bool = False
) -> dict[str, Any]:
    return {
        "id": name,
        "name": name,
        "sourceId": source,
        "targetId": target,
        "actionId": 1,
        "initial": initial,
        "globalTransition": False,
        "loopedTransition": False,
        "transitionOptions": [],
        "sourceAngle": 0,
        "targetAngle": 0,
    }


def _workflow_designer_layout() -> dict[str, Any]:
    """Raw workflow designer payload: Incoming -> In progress -> Closed, Closed -> Incoming.

    Ids use the designer encoding (``S<n>`` steps, ``I<n>`` initial transition) and
    camelCase keys, plus layout-only keys the client drops.
    """
    return {
        "layout": {
            "statuses": [
                _status(1, INCOMING, "Incoming"),
                _status(2, IN_PROGRESS, "In progress"),
                _status(3, CLOSED, "Closed"),
            ],
            "transitions": [
                _transition("Create", "I<1>", "S<1>", initial=True),
                _transition("Start", "S<1>", "S<2>"),
                _transition("Close", "S<2>", "S<3>"),
                _transition("Reopen", "S<3>", "S<1>"),
            ],
        }
    }


def _offered_transitions(
    layout: dict[str, Any], status_id: int, unavailable: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """The transitions Jira offers on an issue in `status_id` (REST format).

    Every transition leaving that status in the layout, except the `unavailable`
    ones: those whose workflow condition fails on the issue.
    """
    status_of_step = {s["id"]: s["statusId"] for s in layout["layout"]["statuses"]}
    return [
        {"id": t["name"], "name": t["name"], "to": {"id": str(status_of_step[t["targetId"]])}}
        for t in layout["layout"]["transitions"]
        if status_of_step.get(t["sourceId"]) == status_id
        and t["name"] not in unavailable
    ]


def _offer_transitions_of(
    jira_api: Mock, layout: dict[str, Any], unavailable: frozenset[str] = frozenset()
) -> None:
    """Make the mocked Jira offer the layout's transitions from the issue's status."""
    jira_api.transitions.side_effect = lambda _issue_id: _offered_transitions(
        layout, int(jira_api.issue.return_value.fields.status.id), unavailable
    )


# Status ids of the live "Incident workflow - v2023.03.13"
IW_INCOMING, IW_IN_PROGRESS, IW_CLOSED = 1, 3, 6
PENDING_RESOLUTION, REPORTER_VALIDATION = 10873, 10874


def _incident_workflow_layout() -> dict[str, Any]:
    """The incident workflow around "Reporter validation", as the designer draws it.

    The designer lists "Go back to incoming" from "Reporter validation", but that
    transition has a condition: Jira does not offer it on a mitigated incident.
    """
    return {
        "layout": {
            "statuses": [
                _status(1, IW_INCOMING, "Incoming"),
                _status(2, PENDING_RESOLUTION, "Pending resolution"),
                _status(3, IW_IN_PROGRESS, "In Progress"),
                _status(4, REPORTER_VALIDATION, "Reporter validation"),
                _status(5, IW_CLOSED, "Closed"),
            ],
            "transitions": [
                _transition("Create", "I<1>", "S<1>", initial=True),
                _transition("Route", "S<1>", "S<2>"),
                _transition("Reject", "S<1>", "S<4>"),
                _transition("Start resolution", "S<2>", "S<3>"),
                _transition("Reject", "S<2>", "S<4>"),
                _transition("Cancel resolution", "S<3>", "S<2>"),
                _transition("Complete resolution", "S<3>", "S<4>"),
                _transition("Reject", "S<3>", "S<4>"),
                _transition("Go back to incoming", "S<4>", "S<1>"),
                _transition("Go back to resolution", "S<4>", "S<3>"),
                _transition("Validate", "S<4>", "S<5>"),
            ],
        }
    }


@pytest.fixture
def incident_workflow_jira_api(workflow_jira_api: Mock) -> Mock:
    layout = _incident_workflow_layout()
    workflow_jira_api._session.get.return_value.json.return_value = layout
    _offer_transitions_of(
        workflow_jira_api, layout, unavailable=frozenset({"Go back to incoming"})
    )
    return workflow_jira_api


@pytest.fixture
def workflow_jira_api(mock_jira_api: Mock) -> Mock:
    layout = _workflow_designer_layout()
    mock_jira_api.server_url = "https://jira.example"
    mock_jira_api._options = {"headers": {"X-Test": "1"}}
    mock_jira_api._session.get.return_value.json.return_value = layout
    _offer_transitions_of(mock_jira_api, layout)
    return mock_jira_api


def _issue_at(status_id: int) -> Mock:
    issue = Mock()
    issue.fields.status.id = str(status_id)
    return issue


class TestWorkflowBuilder:
    @staticmethod
    def test_parses_the_designer_payload(
        jira_client: JiraClient, workflow_jira_api: Mock
    ) -> None:
        workflow = jira_client._get_project_config_workflow_from_builder_base(
            "My workflow"
        )

        url = workflow_jira_api._session.get.call_args.args[0]
        assert url.startswith(
            "https://jira.example/rest/workflowDesigner/latest/workflows?name=My+workflow&"
        )
        assert [s["id"] for s in workflow["statuses"]] == [1, 2, 3]
        assert all("x" not in s and "y" not in s for s in workflow["statuses"])
        start = workflow["transitions"][1]
        assert (start["source_id"], start["target_id"]) == (1, 2)
        assert "source_angle" not in start
        assert "target_angle" not in start

    @staticmethod
    def test_global_transitions_and_shared_sources() -> None:
        def status(step: int, name: str) -> dict[str, Any]:
            return {"id": str(step), "name": name, "initial": False, "step_id": step}

        def transition(
            name: str, source: int, target: int, *, is_global: bool = False
        ) -> dict[str, Any]:
            return {
                "id": name,
                "name": name,
                "source_id": source,
                "target_id": target,
                "action_id": 1,
                "initial": False,
                "global_transition": is_global,
                "looped_transition": False,
                "transition_options": [],
            }

        infos = JiraClient._get_transitions(
            {
                "statuses": [status(1, "Open"), status(2, "Doing"), status(3, "Done")],
                "transitions": [
                    transition("Start", 1, 2),
                    transition("Skip", 1, 3),
                    transition("Abort", 2, 3, is_global=True),
                ],
            }
        )

        by_source = {info["status_id"]: info for info in infos}
        # Two transitions from Open are merged into one entry
        assert by_source[1]["target_statuses"] == {2, 3}
        # The global "Abort" is reachable from every status
        assert by_source[1]["transition_to_status"][3] == "Abort"
        assert by_source[2]["transition_to_status"][3] == "Abort"

    @staticmethod
    def test_reject_is_never_on_the_path() -> None:
        """Mirror the incident workflow: "Reject" leads to Reporter validation from
        Pending resolution and from In Progress, but its screen requires a Reason and a
        comment, so Jira refuses it from an automatic transition."""

        def transition(name: str, source: int, target: int) -> dict[str, Any]:
            return {
                "id": name,
                "name": name,
                "source_id": source,
                "target_id": target,
                "action_id": 1,
                "initial": False,
                "global_transition": False,
                "looped_transition": False,
                "transition_options": [],
            }

        infos = JiraClient._get_transitions(
            {
                "statuses": [
                    {
                        "id": "1",
                        "name": "Pending resolution",
                        "initial": False,
                        "step_id": 1,
                    },
                    {"id": "2", "name": "in progress", "initial": False, "step_id": 2},
                    {
                        "id": "3",
                        "name": "Reporter validation",
                        "initial": False,
                        "step_id": 3,
                    },
                ],
                "transitions": [
                    transition("Start resolution", 1, 2),
                    transition("Complete resolution", 2, 3),
                    # Listed last, it used to win the in progress -> Reporter validation pair
                    transition("Reject", 1, 3),
                    transition("Reject", 2, 3),
                ],
            }
        )

        by_source = {info["status_id"]: info for info in infos}
        assert by_source[1]["target_statuses"] == {2}
        assert by_source[2]["transition_to_status"][3] == "Complete resolution"
        assert get_transitions_to_apply(1, infos, 3) == [
            "Start resolution",
            "Complete resolution",
        ]

    @staticmethod
    def test_transition_to_an_unknown_step_is_ignored(
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def transition(name: str, source: int, target: int) -> dict[str, Any]:
            return {
                "id": name,
                "name": name,
                "source_id": source,
                "target_id": target,
                "action_id": 1,
                "initial": False,
                "global_transition": False,
                "looped_transition": False,
                "transition_options": [],
            }

        with caplog.at_level(logging.INFO, logger="firefighter.jira_app.client"):
            infos = JiraClient._get_transitions(
                {
                    "statuses": [
                        {"id": "1", "name": "Open", "initial": False, "step_id": 1},
                        {"id": "2", "name": "Done", "initial": False, "step_id": 2},
                    ],
                    "transitions": [
                        transition("Finish", 1, 2),
                        # Step 99 is not a status of the workflow
                        transition("Ghost", 1, 99),
                    ],
                }
            )

        by_source = {info["status_id"]: info for info in infos}
        assert by_source[1]["target_statuses"] == {2}
        assert "Ghost" not in by_source[1]["transition_to_status"].values()
        assert "Ignoring Transition Ghost: unknown step 1 or 99" in caplog.text


class TestTransitionIssueAuto:
    @staticmethod
    def test_applies_every_transition_on_the_path(
        jira_client: JiraClient, workflow_jira_api: Mock
    ) -> None:
        workflow_jira_api.issue.return_value = _issue_at(INCOMING)

        jira_client.transition_issue_auto(42, "Closed", "My workflow")

        applied = [
            c.kwargs["transition"]
            for c in workflow_jira_api.transition_issue.call_args_list
        ]
        assert applied == ["Start", "Close"]
        assert all(
            c.kwargs["issue"] == "42"
            for c in workflow_jira_api.transition_issue.call_args_list
        )

    @staticmethod
    def test_already_at_target_does_nothing(
        jira_client: JiraClient,
        workflow_jira_api: Mock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        workflow_jira_api.issue.return_value = _issue_at(CLOSED)

        with caplog.at_level(logging.INFO):
            jira_client.transition_issue_auto(42, "Closed", "My workflow")

        workflow_jira_api.transition_issue.assert_not_called()
        assert "already at target status" in caplog.text

    @staticmethod
    def test_no_path_leaves_the_issue_unchanged(
        jira_client: JiraClient,
        workflow_jira_api: Mock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        workflow_jira_api.issue.return_value = _issue_at(999)

        jira_client.transition_issue_auto(42, "Closed", "My workflow")

        workflow_jira_api.transition_issue.assert_not_called()
        assert "No transition path found" in caplog.text

    @staticmethod
    def test_unknown_target_status_does_nothing(
        jira_client: JiraClient,
        workflow_jira_api: Mock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        jira_client.transition_issue_auto(42, "Archived", "My workflow")

        workflow_jira_api.issue.assert_not_called()
        assert "Could not find target status 'Archived'" in caplog.text

    @staticmethod
    def test_empty_workflow_is_logged(
        jira_client: JiraClient,
        workflow_jira_api: Mock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        workflow_jira_api._session.get.return_value.json.return_value = {
            "layout": {"statuses": [], "transitions": []}
        }

        jira_client.transition_issue_auto(42, "Closed", "My workflow")

        assert "Could not find transitions for issue id=42" in caplog.text
        workflow_jira_api.transition_issue.assert_not_called()

    @staticmethod
    def test_failed_transition_stops_and_raises(
        jira_client: JiraClient, workflow_jira_api: Mock
    ) -> None:
        workflow_jira_api.issue.return_value = _issue_at(INCOMING)
        workflow_jira_api.transition_issue.side_effect = JIRAError("field required")

        with pytest.raises(JIRAError):
            jira_client.transition_issue_auto(42, "Closed", "My workflow")

        assert workflow_jira_api.transition_issue.call_count == 1

    @staticmethod
    def test_reopening_from_reporter_validation_uses_an_offered_transition(
        jira_client: JiraClient, incident_workflow_jira_api: Mock
    ) -> None:
        """Mitigated -> Mitigating: the shortest path drawn in the workflow starts with
        "Go back to incoming", which Jira does not offer on the issue."""
        incident_workflow_jira_api.issue.return_value = _issue_at(REPORTER_VALIDATION)

        jira_client.transition_issue_auto(42, "Pending resolution", "My workflow")

        applied = [
            c.kwargs["transition"]
            for c in incident_workflow_jira_api.transition_issue.call_args_list
        ]
        assert applied == ["Go back to resolution", "Cancel resolution"]

    @staticmethod
    def test_an_offered_reject_is_not_taken(
        jira_client: JiraClient, incident_workflow_jira_api: Mock
    ) -> None:
        incident_workflow_jira_api.issue.return_value = _issue_at(IW_INCOMING)

        jira_client.transition_issue_auto(42, "Reporter validation", "My workflow")

        applied = [
            c.kwargs["transition"]
            for c in incident_workflow_jira_api.transition_issue.call_args_list
        ]
        assert applied == ["Route", "Start resolution", "Complete resolution"]

    @staticmethod
    def test_no_offered_way_leaves_the_issue_unchanged_without_error(
        jira_client: JiraClient,
        incident_workflow_jira_api: Mock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        incident_workflow_jira_api.transitions.side_effect = None
        incident_workflow_jira_api.transitions.return_value = []
        incident_workflow_jira_api.issue.return_value = _issue_at(REPORTER_VALIDATION)

        jira_client.transition_issue_auto(42, "Pending resolution", "My workflow")

        incident_workflow_jira_api.transition_issue.assert_not_called()
        assert "No transition path found for issue 42" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_get_issue_status_name(jira_client: JiraClient, mock_jira_api: Mock) -> None:
    mock_jira_api.issue.return_value.fields.status.name = "In progress"

    assert jira_client.get_issue_status_name(42) == "In progress"
    mock_jira_api.issue.assert_called_once_with("42", fields="status")


class TestFetchJiraUser:
    @staticmethod
    def test_empty_username_is_rejected(jira_client: JiraClient) -> None:
        with pytest.raises(ValueError, match="Invalid username"):
            jira_client._fetch_jira_user("")

    @staticmethod
    def test_unknown_user(jira_client: JiraClient, mock_jira_api: Mock) -> None:
        mock_jira_api.search_users.return_value = []

        with pytest.raises(JiraUserNotFoundError):
            jira_client._fetch_jira_user("ghost")

    @staticmethod
    def test_homonyms_are_told_apart_by_email(
        jira_client: JiraClient, mock_jira_api: Mock
    ) -> None:
        other = Mock(raw={"emailAddress": "jdoe.other@example.com"})
        wanted = Mock(raw={"emailAddress": "jdoe@example.com"})
        mock_jira_api.search_users.return_value = [other, wanted]

        assert jira_client._fetch_jira_user("jdoe") is wanted

    @staticmethod
    def test_ambiguous_homonyms_are_rejected(
        jira_client: JiraClient, mock_jira_api: Mock
    ) -> None:
        mock_jira_api.search_users.return_value = [
            Mock(raw={"emailAddress": "jdoe.a@example.com"}),
            Mock(raw={}),
        ]

        with pytest.raises(JiraUserNotFoundError, match="More than one"):
            jira_client._fetch_jira_user("jdoe")


@pytest.mark.django_db
class TestGetJiraUserFromJiraId:
    @staticmethod
    def _api_user(
        mock_jira_api: Mock, email: str | None, display_name: str | None = "Jane Doe"
    ) -> None:
        mock_jira_api.user.return_value = Mock(
            raw={"emailAddress": email, "displayName": display_name}
        )

    def test_existing_user_keeps_its_jira_user(
        self, jira_client: JiraClient, mock_jira_api: Mock
    ) -> None:
        user = UserFactory.create(email="jane@example.com")
        existing = JiraUser.objects.create(id="old-account", user=user)
        self._api_user(mock_jira_api, "jane@example.com")

        assert jira_client.get_jira_user_from_jira_id("new-account") == existing

    def test_db_error_linking_an_existing_user(
        self, jira_client: JiraClient, mock_jira_api: Mock, mocker: Any
    ) -> None:
        UserFactory.create(email="jane@example.com")
        self._api_user(mock_jira_api, "jane@example.com")
        mocker.patch.object(JiraUser.objects, "create", side_effect=db.IntegrityError)

        with pytest.raises(JiraUserDatabaseError):
            jira_client.get_jira_user_from_jira_id("new-account")

    def test_db_error_linking_a_created_user(
        self, jira_client: JiraClient, mock_jira_api: Mock, mocker: Any
    ) -> None:
        self._api_user(mock_jira_api, "newcomer@example.com")
        mocker.patch.object(JiraUser.objects, "create", side_effect=db.IntegrityError)

        with pytest.raises(JiraUserDatabaseError):
            jira_client.get_jira_user_from_jira_id("new-account")
        assert User.objects.filter(email="newcomer@example.com").exists()

    def test_user_without_display_name_is_named_after_the_email(
        self, jira_client: JiraClient, mock_jira_api: Mock
    ) -> None:
        self._api_user(mock_jira_api, "no.name@example.com", display_name=None)

        jira_user = jira_client.get_jira_user_from_jira_id("new-account")

        assert jira_user.user.name == "no.name"

    def test_db_error_creating_the_user(
        self, jira_client: JiraClient, mock_jira_api: Mock, mocker: Any
    ) -> None:
        self._api_user(mock_jira_api, "newcomer@example.com")
        mocker.patch.object(User.objects, "create", side_effect=db.IntegrityError)

        with pytest.raises(JiraUserDatabaseError):
            jira_client.get_jira_user_from_jira_id("new-account")

    def test_jira_api_error(self, jira_client: JiraClient, mock_jira_api: Mock) -> None:
        mock_jira_api.user.side_effect = JIRAError("boom")

        with pytest.raises(JiraUserNotFoundError):
            jira_client.get_jira_user_from_jira_id("new-account")

    def test_api_user_without_email(
        self, jira_client: JiraClient, mock_jira_api: Mock
    ) -> None:
        self._api_user(mock_jira_api, None)

        with pytest.raises(JiraUserNotFoundError, match="no email address"):
            jira_client.get_jira_user_from_jira_id("new-account")


class TestAssignIssue:
    @staticmethod
    def test_success(jira_client: JiraClient, mock_jira_api: Mock) -> None:
        assert jira_client.assign_issue("INC-1", "acc-1") is True
        mock_jira_api.assign_issue.assert_called_once_with("INC-1", "acc-1")

    @staticmethod
    def test_failure_is_not_raised(
        jira_client: JiraClient, mock_jira_api: Mock
    ) -> None:
        mock_jira_api.assign_issue.side_effect = JIRAError(text="no permission")

        assert jira_client.assign_issue("INC-1", "acc-1") is False


class TestTransitionIssueByName:
    @staticmethod
    def test_applies_the_named_transition(
        jira_client: JiraClient, mock_jira_api: Mock
    ) -> None:
        mock_jira_api.transitions.return_value = [{"name": "Reject", "id": "71"}]

        jira_client.transition_issue_by_name(
            42, "Reject", fields={"reason": "dup"}, comment="Duplicate"
        )

        mock_jira_api.transition_issue.assert_called_once_with(
            issue="42", transition="71", fields={"reason": "dup"}, comment="Duplicate"
        )

    @staticmethod
    def test_unavailable_transition_is_refused(
        jira_client: JiraClient, mock_jira_api: Mock
    ) -> None:
        mock_jira_api.transitions.return_value = [{"name": "Close", "id": "2"}]

        with pytest.raises(ValueError, match="'Reject' is not available"):
            jira_client.transition_issue_by_name(42, "Reject")
        mock_jira_api.transition_issue.assert_not_called()


def test_create_postmortem_issue_wraps_jira_errors(
    jira_client: JiraClient, mock_jira_api: Mock
) -> None:
    mock_jira_api.create_issue.side_effect = JIRAError(status_code=400, text="Bad field")

    with pytest.raises(JiraAPIError, match="400 Bad field"):
        jira_client.create_postmortem_issue("PM", "Post-mortem", {"summary": "PM"})
