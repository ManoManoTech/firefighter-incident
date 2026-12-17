"""Tests for the declaration of an incident through `POST /incidents` (ADR-0002).

The route declares a complete incident, for a machine such as an alerting webhook:

- the creator is the authenticated user, never a value of the body;
- `priority` and `environment` are accepted by value;
- the impacts are recorded as N/A, and the Slack channel and the Jira ticket follow the answer;
- by default a value that cannot be used is rejected; with `on_invalid: replace` it is replaced.

The steps that follow the answer (`open_channel_and_ticket`, run by a Celery task) are patched
in the tests of the route, and tested on their own at the end.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from django.contrib.auth.models import Permission
from django.core.cache import cache
from jira.exceptions import JIRAError
from requests.exceptions import ConnectionError as RequestsConnectionError
from rest_framework.test import APIClient
from urllib3.exceptions import MaxRetryError, NewConnectionError

from firefighter.api.incident_declaration import (
    DESCRIPTION_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    not_applicable_impacts,
    open_channel_and_ticket,
)
from firefighter.api.tasks import open_incident_channel_and_ticket
from firefighter.firefighter.settings.components.api import _parse_environment_aliases
from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.factories import IncidentFactory, UserFactory
from firefighter.incidents.models import (
    Environment,
    Incident,
    IncidentCategory,
    Priority,
)
from firefighter.incidents.models.impact import ImpactType, LevelChoices
from firefighter.incidents.models.user import User
from firefighter.jira_app.models import JiraUser
from firefighter.raid.client import client as raid_jira_client
from firefighter.raid.incident_ticket import (
    UNKNOWN_OUTCOME_WAIT,
    create_jira_ticket_for_incident,
    creation_mark_key,
    incident_issue_label,
)
from firefighter.raid.models import JiraTicket
from firefighter.slack.factories import IncidentChannelFactory, SlackUserFactory
from firefighter.slack.models.user import SlackUser

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper
    from pytest_mock import MockerFixture

URL = "/api/v2/firefighter/incidents"
UNKNOWN_ID = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def service_user() -> User:
    """A bot user allowed to create incidents and nothing else, as an integration would be."""
    user = UserFactory.create(bot=True)
    user.user_permissions.add(Permission.objects.get(codename="add_incident"))
    return user


@pytest.fixture
def api(service_user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=service_user)
    return client


@pytest.fixture(autouse=True)
def _commit_at_once(mocker: MockerFixture) -> None:
    """A test runs in one transaction that never commits: run what waits for the commit at once."""
    mocker.patch(
        "firefighter.api.views.incidents.transaction.on_commit",
        side_effect=lambda func: func(),
    )


@pytest.fixture
def follow_up(mocker: MockerFixture) -> MagicMock:
    """The task queued after the answer: the Slack channel and the Jira ticket."""
    return mocker.patch(
        "firefighter.api.views.incidents.open_incident_channel_and_ticket"
    )


@pytest.fixture
def complete(mocker: MockerFixture) -> None:
    """Incidents that already have their channel and their ticket."""
    mocker.patch(
        "firefighter.api.views.incidents.needs_channel_or_ticket", return_value=False
    )


@pytest.fixture
def follow_up_inline(mocker: MockerFixture) -> None:
    """Run the task where it is queued, as a worker would."""
    mocker.patch.object(
        open_incident_channel_and_ticket,
        "delay",
        side_effect=lambda incident_id: open_incident_channel_and_ticket.apply(
            args=(incident_id,)
        ),
    )


@pytest.fixture
def category() -> IncidentCategory:
    category = IncidentCategory.objects.filter(
        enabled_create=True, default=False
    ).first()
    assert category is not None
    return category


@pytest.fixture
def default_category() -> IncidentCategory:
    IncidentCategory.objects.filter(default=True).update(default=False)
    category = IncidentCategory.objects.filter(enabled_create=True).last()
    assert category is not None
    category.default = True
    category.save()
    return category


def _body(category: IncidentCategory | None = None, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": "Checkout is failing",
        "description": "A monitor is alerting.",
        "priority": "P3",
        "environment": Environment.objects.get(default=True).value,
    }
    if category is not None:
        body["incident_category_id"] = str(category.id)
    body.update(overrides)
    return body


@pytest.mark.django_db
class TestDeclareThroughTheRoute:
    @staticmethod
    def test_declares_a_complete_incident(
        api: APIClient,
        service_user: User,
        category: IncidentCategory,
        follow_up: MagicMock,
    ) -> None:
        response = api.post(URL, _body(category), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.priority.value == 3
        assert incident.environment == Environment.objects.get(default=True)
        assert incident.incident_category == category
        assert response.json()["replaced"] == []

        # The creator is the user of the token. It is a bot, so it holds no role: the
        # incident has no Commander until a responder takes the role.
        assert incident.created_by == service_user
        assert incident.commander is None

        # Every impact is recorded as N/A, before the answer
        levels = [impact.impact_level.value for impact in incident.impacts.all()]
        assert len(levels) == ImpactType.objects.count()
        assert set(levels) == {LevelChoices.NONE.value}

        # The channel and the ticket follow the answer, once
        follow_up.delay.assert_called_once_with(incident.id)

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_priority_and_environment_by_value(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        environment = Environment.objects.exclude(default=True).first()
        assert environment is not None

        response = api.post(
            URL,
            _body(category, priority=2, environment=environment.value.lower()),
            format="json",
        )

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.priority.value == 2
        assert incident.environment == environment

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_priority_and_environment_by_id_still_work(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        priority = Priority.objects.get(value=4)
        environment = Environment.objects.get(default=True)
        body = _body(category)
        del body["priority"], body["environment"]
        body["priority_id"] = str(priority.id)
        body["environment_id"] = str(environment.id)

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        assert Incident.objects.get(id=response.json()["id"]).priority == priority

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_the_caller_does_not_choose_the_creator(
        api: APIClient,
        service_user: User,
        category: IncidentCategory,
    ) -> None:
        email = "someone.else@example.com"

        response = api.post(URL, _body(category, created_by_email=email), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.created_by == service_user
        # And no user is created for an email the route does not know
        assert not User.objects.filter(email=email).exists()

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_the_caller_cannot_set_ignore(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        """`ignore` leaves an incident out of the metrics: not for a public route to decide."""
        response = api.post(URL, _body(category, ignore=True), format="json")

        assert response.status_code == 201, response.content
        assert Incident.objects.get(id=response.json()["id"]).ignore is False
        # Still read
        assert response.json()["ignore"] is False

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_stores_the_environment_and_the_platform_as_the_form_does(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        """The post-mortem ticket reads them from the incident, as for a Slack declaration."""
        environment = Environment.objects.exclude(default=True).first()
        assert environment is not None

        response = api.post(
            URL, _body(category, environment=environment.value), format="json"
        )

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.custom_fields == {
            "environments": [environment.value],
            "platforms": ["platform-All"],
        }

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    @pytest.mark.parametrize(
        ("field", "sent", "stored"),
        [
            ("title", "Checkout <!channel> is down", "Checkout !channel is down"),
            ("title", "Paging <!here> now", "Paging !here now"),
            ("description", "Ask <!everyone>", "Ask !everyone"),
            ("description", "Ask <!subteam^S123|@team>", "Ask !subteam^S123|@team"),
            ("description", "Ask <@U123ABC> in <#C123|ops>", "Ask @U123ABC in #C123|ops"),
            ("title", "Nested <<!channel>> mention", "Nested !channel mention"),
            ("description", "Nested <<<@U1>>>", "Nested @U1"),
            ("description", "Unclosed <!channel", "Unclosed !channel"),
            ("description", "a < b and c > d, <https://example.com|link>", "a < b and c > d, <https://example.com|link>"),
        ],
    )
    def test_slack_mentions_are_neutralised(
        api: APIClient,
        category: IncidentCategory,
        field: str,
        sent: str,
        stored: str,
    ) -> None:
        """The text is posted to Slack: a caller must not notify a channel or a team with it."""
        for on_invalid in ("reject", "replace"):
            response = api.post(
                URL, _body(category, on_invalid=on_invalid, **{field: sent}), format="json"
            )

            assert response.status_code == 201, response.content
            assert getattr(Incident.objects.get(id=response.json()["id"]), field) == stored
            # Not something the caller has to fix
            assert response.json()["replaced"] == []

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_environment_alias(
        api: APIClient,
        category: IncidentCategory,
        settings: SettingsWrapper,
    ) -> None:
        environment = Environment.objects.exclude(default=True).first()
        assert environment is not None
        settings.FF_API_ENVIRONMENT_ALIASES = {"Somewhere": environment.value}

        response = api.post(
            URL, _body(category, environment="somewhere"), format="json"
        )

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.environment == environment

    @staticmethod
    def test_requires_the_permission_to_create_incidents(
        category: IncidentCategory, follow_up: MagicMock
    ) -> None:
        client = APIClient()
        client.force_authenticate(user=UserFactory.create())

        response = client.post(URL, _body(category), format="json")

        assert response.status_code == 403
        follow_up.delay.assert_not_called()


@pytest.mark.django_db
class TestRejectByDefault:
    @staticmethod
    @pytest.mark.parametrize(
        ("overrides", "field"),
        [
            ({"priority": "P9"}, "priority"),
            ({"priority": "urgent"}, "priority"),
            ({"environment": "nowhere"}, "environment"),
            ({"priority": ""}, "priority_id"),
            ({"environment": None}, "environment_id"),
            ({"incident_category_id": UNKNOWN_ID}, "incident_category_id"),
            ({"incident_category_id": "not-an-id"}, "incident_category_id"),
            # Too many digits for `int()`, which raises past 4300 of them
            ({"priority": "P" + "9" * 5000}, "priority"),
            ({"priority": "9" * 20}, "priority"),
            ({"title": ""}, "title"),
            ({"title": "x" * (TITLE_MAX_LENGTH + 1)}, "title"),
            ({"on_invalid": "ignore"}, "on_invalid"),
        ],
    )
    def test_a_value_that_cannot_be_used_is_rejected(
        api: APIClient,
        category: IncidentCategory,
        follow_up: MagicMock,
        overrides: dict[str, Any],
        field: str,
    ) -> None:
        before = Incident.objects.count()

        response = api.post(URL, _body(category, **overrides), format="json")

        assert response.status_code == 400, response.content
        assert field in str(response.json())
        assert Incident.objects.count() == before
        follow_up.delay.assert_not_called()

    @pytest.mark.usefixtures("follow_up", "default_category")
    @staticmethod
    def test_a_missing_category_is_rejected(
        api: APIClient,
    ) -> None:
        # Even with a default category: replacing is something the caller asks for
        response = api.post(URL, _body(), format="json")

        assert response.status_code == 400, response.content
        assert "incident_category_id" in str(response.json())

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_body_that_is_not_an_object_is_rejected(
        api: APIClient,
    ) -> None:
        response = api.post(URL, ["not", "an", "object"], format="json")

        assert response.status_code == 400, response.content

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_rejected_call_is_logged_with_its_dedup_key(
        api: APIClient,
        category: IncidentCategory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("WARNING", logger="firefighter.api.views.incidents"):
            api.post(
                URL,
                _body(category, priority="P9", dedup_key="monitor-42"),
                format="json",
            )

        assert "monitor-42" in caplog.text
        assert "priority" in caplog.text

    @staticmethod
    @pytest.mark.parametrize("field", ["priority", "priority_id"])
    def test_a_priority_closed_to_new_incidents_is_rejected(
        api: APIClient,
        category: IncidentCategory,
        follow_up: MagicMock,
        field: str,
    ) -> None:
        """The declaration forms do not offer it: the route does not accept it either."""
        closed = Priority.objects.exclude(default=True).first()
        assert closed is not None
        closed.enabled_create = False
        closed.save()
        body = _body(category)
        del body["priority"]
        body[field] = f"P{closed.value}" if field == "priority" else str(closed.id)

        response = api.post(URL, body, format="json")

        assert response.status_code == 400, response.content
        assert response.json()["errors"][0]["attr"] == field
        assert "closed to new incidents" in str(response.json())
        follow_up.delay.assert_not_called()


@pytest.mark.django_db
class TestReplaceOnRequest:
    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_missing_and_unknown_values_get_the_defaults(
        api: APIClient,
        default_category: IncidentCategory,
    ) -> None:
        body = {
            "title": "Checkout is failing",
            "description": "A monitor is alerting.",
            # What a webhook sends for a monitor with no priority and no tag
            "priority": "",
            "environment": "",
            "incident_category_id": "",
            "on_invalid": "replace",
        }

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.priority == Priority.objects.get(default=True)
        assert incident.environment == Environment.objects.get(default=True)
        assert incident.incident_category == default_category
        assert response.json()["replaced"] == [
            "priority",
            "environment",
            "incident_category",
        ]
        # The incident says what was replaced
        assert incident.description.startswith("A monitor is alerting.")
        assert "priority, environment, incident category" in incident.description

    @pytest.mark.usefixtures("follow_up", "default_category")
    @staticmethod
    @pytest.mark.parametrize(
        ("overrides", "replaced"),
        [
            ({"priority": "P9"}, ["priority"]),
            ({"priority": "P" + "9" * 5000}, ["priority"]),
            ({"priority_id": UNKNOWN_ID, "priority": None}, ["priority"]),
            ({"priority_id": UNKNOWN_ID, "priority": "P9"}, ["priority"]),
            ({"environment": "nowhere"}, ["environment"]),
            ({"incident_category_id": UNKNOWN_ID}, ["incident_category"]),
            ({"incident_category_id": "not-an-id"}, ["incident_category"]),
        ],
    )
    def test_an_unknown_value_is_replaced(
        api: APIClient,
        category: IncidentCategory,
        overrides: dict[str, Any],
        replaced: list[str],
    ) -> None:
        body = _body(category, on_invalid="replace", **overrides)

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        assert response.json()["replaced"] == replaced

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_category_closed_to_creation_is_replaced(
        api: APIClient,
        default_category: IncidentCategory,
    ) -> None:
        closed = IncidentCategory.objects.exclude(id=default_category.id).first()
        assert closed is not None
        closed.enabled_create = False
        closed.save()

        response = api.post(URL, _body(closed, on_invalid="replace"), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.incident_category == default_category

    @pytest.mark.usefixtures("follow_up", "default_category")
    @staticmethod
    @pytest.mark.parametrize("field", ["priority", "priority_id"])
    def test_a_priority_closed_to_new_incidents_is_replaced(
        api: APIClient,
        category: IncidentCategory,
        field: str,
    ) -> None:
        closed = Priority.objects.exclude(default=True).first()
        assert closed is not None
        closed.enabled_create = False
        closed.save()
        body = _body(category, on_invalid="replace")
        del body["priority"]
        body[field] = f"P{closed.value}" if field == "priority" else str(closed.id)

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.priority == Priority.objects.get(default=True)
        assert response.json()["replaced"] == ["priority"]

    @pytest.mark.usefixtures("follow_up", "default_category")
    @staticmethod
    def test_a_default_priority_closed_to_new_incidents_is_not_used(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        Priority.objects.filter(default=True).update(enabled_create=False)

        response = api.post(URL, _body(category, on_invalid="replace", priority="P9"), format="json")

        assert response.status_code == 400, response.content
        assert response.json()["errors"][0]["attr"] == "priority_id"

    @pytest.mark.usefixtures("follow_up", "default_category")
    @staticmethod
    def test_valid_values_are_kept(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        response = api.post(URL, _body(category, on_invalid="replace"), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.incident_category == category
        assert incident.priority.value == 3
        assert response.json()["replaced"] == []
        assert incident.description == "A monitor is alerting."

    @staticmethod
    def test_without_a_default_category_the_call_is_rejected(
        api: APIClient, follow_up: MagicMock
    ) -> None:
        IncidentCategory.objects.filter(default=True).update(default=False)
        before = Incident.objects.count()

        response = api.post(URL, _body(on_invalid="replace"), format="json")

        assert response.status_code == 400, response.content
        assert "no default incident category" in str(response.json())
        assert Incident.objects.count() == before
        follow_up.delay.assert_not_called()

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_long_title_and_a_long_description_are_truncated(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        body = _body(
            category,
            on_invalid="replace",
            title="[P3] [Triggered on {service:checkout}] " + "name " * 40,
            description="line\n" * 400,
        )

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert len(incident.title) == TITLE_MAX_LENGTH
        assert incident.title.startswith("[P3] [Triggered on {service:checkout}]")
        assert len(incident.description) <= DESCRIPTION_MAX_LENGTH
        assert incident.description.endswith("title, description.")
        assert response.json()["replaced"] == ["title", "description"]

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_short_title_is_accepted(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        # The declaration forms ask for 10 characters; the route does not
        response = api.post(
            URL, _body(category, on_invalid="replace", title="Down"), format="json"
        )

        assert response.status_code == 201, response.content

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_an_empty_title_is_still_rejected(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        response = api.post(
            URL, _body(category, on_invalid="replace", title=" "), format="json"
        )

        assert response.status_code == 400, response.content


@pytest.mark.django_db
class TestOneOpenIncidentPerDedupKey:
    @staticmethod
    @pytest.mark.usefixtures("complete")
    def test_a_second_call_returns_the_open_incident(
        api: APIClient, category: IncidentCategory, follow_up: MagicMock
    ) -> None:
        body = _body(category, dedup_key="datadog-monitor-1")

        first = api.post(URL, body, format="json")
        second = api.post(URL, body, format="json")

        assert first.status_code == 201, first.content
        assert second.status_code == 200, second.content
        assert second.json()["id"] == first.json()["id"]
        assert Incident.objects.filter(dedup_key="datadog-monitor-1").count() == 1
        # Nothing is created twice: no impacts, and the channel and the ticket are complete
        incident = Incident.objects.get(id=first.json()["id"])
        assert incident.impacts.count() == ImpactType.objects.count()
        follow_up.delay.assert_called_once()

    @staticmethod
    def test_a_second_call_completes_an_incident_left_incomplete(
        api: APIClient, category: IncidentCategory, follow_up: MagicMock
    ) -> None:
        """The first follow-up did not finish: the retry of the caller is what repairs it."""
        body = _body(category, dedup_key="datadog-monitor-1")

        first = api.post(URL, body, format="json")
        second = api.post(URL, body, format="json")

        assert second.status_code == 200, second.content
        assert Incident.objects.filter(dedup_key="datadog-monitor-1").count() == 1
        assert follow_up.delay.call_count == 2
        follow_up.delay.assert_called_with(first.json()["id"])

    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    @pytest.mark.parametrize("sent_key", [" datadog-monitor-9 ", 9009])
    def test_the_key_is_looked_up_as_it_is_stored(
        api: APIClient, sent_key: Any
    ) -> None:
        """Stored as text, without the spaces around it: looked up the same way."""
        stored_key = str(sent_key).strip()
        existing = IncidentFactory.create(
            dedup_key=stored_key, _status=IncidentStatus.OPEN
        )

        # Nothing else in the body is valid: only the early lookup can answer 200
        response = api.post(URL, {"dedup_key": sent_key}, format="json")

        assert response.status_code == 200, response.content
        assert response.json()["id"] == existing.id

    @staticmethod
    @pytest.mark.usefixtures("complete")
    def test_the_open_incident_is_returned_before_anything_is_validated(
        api: APIClient, follow_up: MagicMock
    ) -> None:
        existing = IncidentFactory.create(
            dedup_key="datadog-monitor-2", _status=IncidentStatus.OPEN
        )

        response = api.post(
            URL, {"dedup_key": "datadog-monitor-2", "priority": "P9"}, format="json"
        )

        assert response.status_code == 200, response.content
        assert response.json()["id"] == existing.id
        follow_up.delay.assert_not_called()

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_closed_incident_does_not_block_a_new_one(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        closed = IncidentFactory.create(
            dedup_key="datadog-monitor-3", _status=IncidentStatus.CLOSED
        )

        response = api.post(
            URL, _body(category, dedup_key="datadog-monitor-3"), format="json"
        )

        assert response.status_code == 201, response.content
        assert response.json()["id"] != closed.id


@pytest.mark.django_db
class TestOpenChannelAndTicket:
    @staticmethod
    def _incident(priority_value: int) -> Incident:
        return IncidentFactory.create(
            priority=Priority.objects.get(value=priority_value),
            created_by=UserFactory.create(),
        )

    @pytest.fixture
    def channel_signal(self, mocker: MockerFixture) -> MagicMock:
        """The channel step, which opens the channel."""
        signal = mocker.patch(
            "firefighter.api.incident_declaration.create_incident_conversation"
        )
        signal.send.side_effect = _open_the_channel
        return signal

    @pytest.fixture
    def jira_step(self, mocker: MockerFixture, settings: SettingsWrapper) -> MagicMock:
        settings.ENABLE_RAID = True
        return mocker.patch(
            "firefighter.raid.incident_ticket.create_jira_ticket_for_incident"
        )

    def test_p3_gets_a_channel_then_a_ticket(
        self, channel_signal: MagicMock, jira_step: MagicMock
    ) -> None:
        incident = self._incident(3)

        open_channel_and_ticket(incident)

        channel_signal.send.assert_called_once()
        assert channel_signal.send.call_args.kwargs["incident"] == incident
        jira_step.assert_called_once()
        ticket_incident, reporter, impacts, extra_fields = jira_step.call_args.args
        assert ticket_incident == incident
        assert reporter == incident.created_by
        assert {level.value for level in impacts.values()} == {LevelChoices.NONE.value}
        assert extra_fields == {
            "environments": [incident.environment.value],
            "platforms": ["platform-All"],
        }
        # The step is retried: it must not create a second Jira issue
        assert jira_step.call_args.kwargs == {"retried": True}

    def test_p4_gets_a_ticket_and_no_channel(
        self, channel_signal: MagicMock, jira_step: MagicMock
    ) -> None:
        open_channel_and_ticket(self._incident(4))

        channel_signal.send.assert_not_called()
        jira_step.assert_called_once()

    def test_a_failing_channel_postpones_the_ticket(
        self,
        channel_signal: MagicMock,
        jira_step: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Without its channel, the ticket could not be linked to it: the next attempt opens both."""
        channel_signal.send.side_effect = RuntimeError("Slack is down")
        incident = self._incident(1)

        with caplog.at_level("INFO", logger="firefighter.api.incident_declaration"):
            open_channel_and_ticket(incident)

        jira_step.assert_not_called()
        postponed = [
            record
            for record in caplog.records
            if "Jira ticket of incident" in record.getMessage()
        ]
        assert [record.levelname for record in postponed] == ["WARNING"]

    def test_a_failing_channel_does_not_prevent_the_ticket_on_the_last_attempt(
        self, channel_signal: MagicMock, jira_step: MagicMock
    ) -> None:
        channel_signal.send.side_effect = RuntimeError("Slack is down")

        open_channel_and_ticket(self._incident(1), final_attempt=True)

        jira_step.assert_called_once()

    def test_without_slack_the_ticket_does_not_wait_for_a_channel(
        self,
        channel_signal: MagicMock,
        jira_step: MagicMock,
        settings: SettingsWrapper,
    ) -> None:
        settings.ENABLE_SLACK = False

        open_channel_and_ticket(self._incident(2))

        channel_signal.send.assert_not_called()
        jira_step.assert_called_once()

    @pytest.mark.usefixtures("channel_signal")
    def test_a_failing_ticket_is_logged_and_does_not_raise(
        self,
        jira_step: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        jira_step.side_effect = RuntimeError("Jira is down")
        incident = self._incident(2)

        with caplog.at_level("ERROR", logger="firefighter.api.incident_declaration"):
            open_channel_and_ticket(incident)

        assert f"Jira ticket of incident #{incident.id}" in caplog.text

    def test_no_ticket_without_the_raid_app(
        self,
        channel_signal: MagicMock,
        jira_step: MagicMock,
        settings: SettingsWrapper,
    ) -> None:
        settings.ENABLE_RAID = False

        open_channel_and_ticket(self._incident(3))

        channel_signal.send.assert_called_once()
        jira_step.assert_not_called()


@pytest.mark.django_db
class TestNoAlertIsLostForItsData:
    """With `on_invalid: replace`, what a webhook can get wrong never loses the alert."""

    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    @pytest.mark.parametrize("description", [None, "", "   "])
    def test_a_missing_or_empty_description_is_replaced(
        api: APIClient, category: IncidentCategory, description: str | None
    ) -> None:
        body = _body(category, on_invalid="replace", description=description)
        if description is None:
            del body["description"]

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        assert response.json()["replaced"] == ["description"]
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.description.startswith("Values replaced by default")

    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    def test_a_missing_description_is_still_rejected_by_default(
        api: APIClient, category: IncidentCategory
    ) -> None:
        body = _body(category)
        del body["description"]

        assert api.post(URL, body, format="json").status_code == 400

    @staticmethod
    @pytest.mark.usefixtures("complete")
    def test_a_long_dedup_key_is_truncated_and_still_deduplicates(
        api: APIClient, category: IncidentCategory, follow_up: MagicMock
    ) -> None:
        long_key = "datadog-monitor-" + "9" * 200
        body = _body(category, on_invalid="replace", dedup_key=long_key)

        first = api.post(URL, body, format="json")
        second = api.post(URL, body, format="json")

        assert first.status_code == 201, first.content
        assert first.json()["replaced"] == ["dedup_key"]
        incident = Incident.objects.get(id=first.json()["id"])
        assert incident.dedup_key == long_key[:160]
        # The same alert finds its incident again
        assert second.status_code == 200, second.content
        assert second.json()["id"] == incident.id
        follow_up.delay.assert_called_once()

    @staticmethod
    @pytest.mark.usefixtures("complete")
    def test_a_long_dedup_key_cut_on_a_space_still_deduplicates(
        api: APIClient, category: IncidentCategory, follow_up: MagicMock
    ) -> None:
        """Cut at 160 characters then stripped, here as when it is stored."""
        long_key = "k" * 159 + " " + "tail" * 10
        body = _body(category, on_invalid="replace", dedup_key=long_key)

        first = api.post(URL, body, format="json")
        second = api.post(URL, body, format="json")

        assert first.status_code == 201, first.content
        incident = Incident.objects.get(id=first.json()["id"])
        assert incident.dedup_key == "k" * 159
        # Found by the early lookup, not by the constraint on the insert
        assert second.status_code == 200, second.content
        assert second.json()["id"] == incident.id
        follow_up.delay.assert_called_once()

    @staticmethod
    def test_the_early_lookup_finds_a_long_key_cut_on_a_space(
        api: APIClient, category: IncidentCategory, mocker: MockerFixture
    ) -> None:
        existing = IncidentFactory.create(dedup_key="k" * 159, _status=IncidentStatus.OPEN)
        mocker.patch("firefighter.api.views.incidents.needs_channel_or_ticket", return_value=False)
        prepare = mocker.patch(
            "firefighter.api.views.incidents.prepare_incident_payload"
        )

        response = api.post(
            URL,
            _body(category, on_invalid="replace", dedup_key="k" * 159 + " tail"),
            format="json",
        )

        assert response.status_code == 200, response.content
        assert response.json()["id"] == existing.id
        prepare.assert_not_called()

    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    def test_a_long_dedup_key_is_rejected_by_default(
        api: APIClient, category: IncidentCategory
    ) -> None:
        response = api.post(URL, _body(category, dedup_key="k" * 161), format="json")

        assert response.status_code == 400, response.content
        assert "dedup_key" in str(response.json())

    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    def test_a_category_closed_to_new_incidents_is_rejected_by_default(
        api: APIClient, category: IncidentCategory
    ) -> None:
        category.enabled_create = False
        category.save()

        response = api.post(URL, _body(category), format="json")

        assert response.status_code == 400, response.content
        assert "closed to new incidents" in str(response.json())

    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    def test_a_default_category_closed_to_new_incidents_is_not_used(
        api: APIClient, default_category: IncidentCategory
    ) -> None:
        # The admin refuses this configuration; the route does not rely on it
        IncidentCategory.objects.filter(id=default_category.id).update(
            enabled_create=False
        )

        response = api.post(URL, _body(on_invalid="replace"), format="json")

        assert response.status_code == 400, response.content
        assert "no default incident category" in str(response.json())

    @staticmethod
    def test_failing_impacts_do_not_fail_the_declaration(
        api: APIClient,
        category: IncidentCategory,
        follow_up: MagicMock,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A 500 here would be retried, and the retry would find the incident and stop there."""
        mocker.patch(
            "firefighter.api.views.incidents.save_not_applicable_impacts",
            side_effect=RuntimeError("no N/A level"),
        )
        body = _body(category, dedup_key="datadog-monitor-5")

        with caplog.at_level("ERROR", logger="firefighter.api.views.incidents"):
            response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        assert "Could not save the impacts" in caplog.text
        # The channel and the ticket still follow
        follow_up.delay.assert_called_once()


@pytest.mark.django_db
class TestTheWholeDeclarationForALowPriority:
    """Nothing patched but Slack and Jira themselves: a P4 declared by a service user.

    The service user has no Slack account, no Jira account and no email.
    """

    @staticmethod
    @pytest.mark.usefixtures("follow_up_inline")
    def test_p4_gets_a_ticket_from_the_default_reporter_and_no_channel(
        mocker: MockerFixture, settings: SettingsWrapper, category: IncidentCategory
    ) -> None:
        settings.ENABLE_RAID = True
        service_user = UserFactory.create(email="", bot=True)
        service_user.user_permissions.add(
            Permission.objects.get(codename="add_incident")
        )
        default_reporter = JiraUser.objects.create(
            id=settings.RAID_DEFAULT_JIRA_QRAFT_USER_ID,
            user=SlackUserFactory.create().user,
        )

        # The Jira API: no account for the service user, and an issue is created
        lookup = mocker.patch("firefighter.raid.service.jira_client")
        lookup.get_jira_user_from_user.side_effect = ValueError("Invalid username ''")
        lookup.get_jira_user_from_jira_id.return_value = default_reporter
        jira = mocker.patch("firefighter.raid.client.client")
        jira.create_issue.side_effect = lambda **fields: {
            "id": 4242,
            "key": "INC-4242",
            "project_key": "INC",
            "assignee_id": None,
            "reporter_id": fields["reporter"],
            "description": fields["description"],
            "summary": fields["summary"],
            "issue_type": "Incident",
            "business_impact": "",
        }
        mocker.patch("firefighter.raid.forms.jira_client")
        # Slack: the channel signal, and the direct message of the Jira step
        channel_signal = mocker.patch(
            "firefighter.api.incident_declaration.create_incident_conversation"
        )
        direct_message = mocker.patch.object(SlackUser, "send_private_message")

        client = APIClient()
        client.force_authenticate(user=service_user)
        response = client.post(
            URL, _body(category, priority="P4", on_invalid="replace"), format="json"
        )

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.created_by == service_user
        assert incident.commander is None
        # No channel for a P4
        channel_signal.send.assert_not_called()
        # A ticket, reported by the default reporter, with the impacts and the platform
        ticket = JiraTicket.objects.get(incident=incident)
        assert ticket.reporter == default_reporter
        assert ticket.impacts.count() == ImpactType.objects.count()
        sent_to_jira = jira.create_issue.call_args.kwargs
        assert sent_to_jira["priority"] == 4
        assert sent_to_jira["platform"] == "platform-All"
        assert sent_to_jira["environments"] == [incident.environment.value]
        # The direct message of a P4 goes to the default reporter, not to a person concerned
        direct_message.assert_called_once()


@pytest.mark.django_db
class TestWhatReplaceModeRepairs:
    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    @pytest.mark.parametrize("blank_key", ["", "   "])
    def test_a_blank_dedup_key_is_dropped(
        api: APIClient, category: IncidentCategory, blank_key: str
    ) -> None:
        """A key that renders empty must not lose the alert: the incident has no key."""
        response = api.post(
            URL,
            _body(category, dedup_key=blank_key, on_invalid="replace"),
            format="json",
        )

        assert response.status_code == 201, response.content
        assert "dedup_key" in response.json()["replaced"]
        assert Incident.objects.get(id=response.json()["id"]).dedup_key is None

    @staticmethod
    def test_a_blank_dedup_key_is_rejected_by_default(
        api: APIClient, category: IncidentCategory, follow_up: MagicMock
    ) -> None:
        response = api.post(URL, _body(category, dedup_key="  "), format="json")

        assert response.status_code == 400, response.content
        follow_up.delay.assert_not_called()

    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    def test_an_unknown_id_does_not_hide_a_known_value(
        api: APIClient, category: IncidentCategory
    ) -> None:
        environment = Environment.objects.exclude(default=True).first()
        assert environment is not None
        body = _body(
            category,
            priority="P1",
            priority_id=UNKNOWN_ID,
            environment=environment.value,
            environment_id=UNKNOWN_ID,
            on_invalid="replace",
        )

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.priority.value == 1
        assert incident.environment == environment
        # The ids were not used: the caller is told, as for any value replaced
        assert response.json()["replaced"] == ["priority_id", "environment_id"]
        assert "priority id, environment id." in incident.description


class TestEnvironmentAliasesSetting:
    @staticmethod
    def test_pairs_are_read() -> None:
        assert _parse_environment_aliases(" prod:PRD, production : PRD ") == {
            "prod": "PRD",
            "production": "PRD",
        }
        assert _parse_environment_aliases("") == {}

    @staticmethod
    @pytest.mark.parametrize("bad_pair", ["prod", "a:b:c", ":PRD", "prod:"])
    def test_a_pair_that_cannot_be_read_is_left_out_with_a_warning(
        bad_pair: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            aliases = _parse_environment_aliases(f"stg:STG,{bad_pair}")

        assert aliases == {"stg": "STG"}
        assert "is not an 'alias:value' pair" in caplog.text

    @staticmethod
    def test_an_unbalanced_quote_does_not_stop_the_application(
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("WARNING"):
            aliases = _parse_environment_aliases('prod:"PRD')

        assert aliases == {}
        assert "cannot be read" in caplog.text

    @staticmethod
    @pytest.mark.django_db
    @pytest.mark.usefixtures("follow_up")
    def test_an_alias_of_nothing_is_reported(
        api: APIClient,
        category: IncidentCategory,
        settings: SettingsWrapper,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        settings.FF_API_ENVIRONMENT_ALIASES = {"prod": "NOWHERE"}

        with caplog.at_level("WARNING", logger="firefighter.api.incident_declaration"):
            response = api.post(
                URL,
                _body(category, environment="prod", on_invalid="replace"),
                format="json",
            )

        assert response.status_code == 201, response.content
        assert "environment" in response.json()["replaced"]
        assert "which is not the value of an environment" in caplog.text


@pytest.mark.django_db
class TestTheFollowUpTask:
    @pytest.fixture
    def steps(self, mocker: MockerFixture) -> MagicMock:
        return mocker.patch("firefighter.api.tasks.open_channel_and_ticket")

    @pytest.fixture
    def missing(self, mocker: MockerFixture) -> MagicMock:
        return mocker.patch(
            "firefighter.api.tasks.needs_channel_or_ticket", return_value=False
        )

    @staticmethod
    def test_runs_the_steps(steps: MagicMock, missing: MagicMock) -> None:
        incident = IncidentFactory.create()

        open_incident_channel_and_ticket.apply(args=(incident.id,))

        steps.assert_called_once()
        assert steps.call_args.args[0].id == incident.id
        missing.assert_called_once()

    @staticmethod
    @pytest.mark.usefixtures("missing")
    def test_a_second_run_at_the_same_time_does_nothing(
        steps: MagicMock, mocker: MockerFixture
    ) -> None:
        incident = IncidentFactory.create()
        # Another run holds the lock
        mocker.patch("firefighter.api.tasks.cache.add", return_value=False)

        open_incident_channel_and_ticket.apply(args=(incident.id,))

        steps.assert_not_called()

    @staticmethod
    def test_runs_again_while_a_step_is_missing_then_gives_up(
        steps: MagicMock, missing: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        incident = IncidentFactory.create()
        missing.return_value = True

        with caplog.at_level("ERROR", logger="firefighter.api.tasks"):
            open_incident_channel_and_ticket.apply(args=(incident.id,))

        # The first run and its three retries
        assert steps.call_count == 4
        assert "still without its Slack channel or its Jira ticket" in caplog.text

    @staticmethod
    def test_a_task_that_cannot_be_queued_does_not_fail_the_declaration(
        api: APIClient,
        category: IncidentCategory,
        follow_up: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        follow_up.delay.side_effect = RuntimeError("the broker is down")

        with caplog.at_level("ERROR", logger="firefighter.api.views.incidents"):
            response = api.post(URL, _body(category), format="json")

        assert response.status_code == 201, response.content
        assert "Could not queue" in caplog.text


@pytest.mark.django_db
class TestTheTicketFollowsTheChannel:
    """The task opens the channel, then the ticket, which is linked to the channel.

    A ticket created before its channel would never be linked to it: the task does not open
    it until the channel exists, except on its last attempt, as a ticket without the link
    is better than no ticket.
    """

    @pytest.fixture
    def channel_signal(self, mocker: MockerFixture) -> MagicMock:
        """The channel step: it opens the channel, unless a test makes it fail."""
        signal = mocker.patch(
            "firefighter.api.incident_declaration.create_incident_conversation"
        )
        signal.send.side_effect = _open_the_channel
        return signal

    @pytest.fixture
    def jira_step(self, mocker: MockerFixture, settings: SettingsWrapper) -> MagicMock:
        """The Jira step: it creates the ticket, and records whether the channel existed."""
        settings.ENABLE_RAID = True
        reporter = JiraUser.objects.create(
            id="jira-reporter", user=UserFactory.create()
        )
        step = mocker.patch(
            "firefighter.raid.incident_ticket.create_jira_ticket_for_incident"
        )
        step.had_a_channel = []

        def create_ticket(incident: Incident, *args: Any, **kwargs: Any) -> None:
            step.had_a_channel.append(hasattr(incident, "conversation"))
            JiraTicket.objects.create(
                id=4242, key="INC-4242", incident=incident, reporter=reporter
            )

        step.side_effect = create_ticket
        return step

    @staticmethod
    def test_a_failing_channel_postpones_the_ticket_to_the_next_attempt(
        channel_signal: MagicMock, jira_step: MagicMock
    ) -> None:
        incident = IncidentFactory.create(priority=Priority.objects.get(value=2))
        # Slack fails on the first attempt only
        channel_signal.send.side_effect = _fail_once_then(_open_the_channel)

        open_incident_channel_and_ticket.apply(args=(incident.id,))

        assert channel_signal.send.call_count == 2
        # One ticket, opened once the channel exists, so that it is linked to it
        jira_step.assert_called_once()
        assert jira_step.had_a_channel == [True]

    @staticmethod
    def test_on_the_last_attempt_the_ticket_is_opened_without_a_channel(
        channel_signal: MagicMock,
        jira_step: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        incident = IncidentFactory.create(priority=Priority.objects.get(value=2))
        channel_signal.send.side_effect = RuntimeError("Slack is down")

        with caplog.at_level("ERROR", logger="firefighter.api.tasks"):
            open_incident_channel_and_ticket.apply(args=(incident.id,))

        # The first run and its three retries try the channel; the last one opens the ticket
        assert channel_signal.send.call_count == 4
        jira_step.assert_called_once()
        assert jira_step.had_a_channel == [False]
        assert "still without its Slack channel or its Jira ticket" in caplog.text

    @staticmethod
    def test_a_low_priority_gets_its_ticket_at_once(
        channel_signal: MagicMock, jira_step: MagicMock
    ) -> None:
        incident = IncidentFactory.create(priority=Priority.objects.get(value=4))

        open_incident_channel_and_ticket.apply(args=(incident.id,))

        channel_signal.send.assert_not_called()
        jira_step.assert_called_once()
        assert jira_step.had_a_channel == [False]


def _open_the_channel(_sender: str, incident: Incident, **_kwargs: Any) -> None:
    """What the channel signal does when Slack answers: the incident gets its channel."""
    IncidentChannelFactory.create(incident=incident)


def _fail_once_then(succeed: Any) -> Any:
    """A side effect that raises the first time, then behaves as `succeed`."""
    calls: list[tuple[Any, ...]] = []

    def side_effect(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("Slack is down")
        return succeed(*args, **kwargs)

    return side_effect


@pytest.mark.django_db
class TestStepsAlreadyDoneAreSkipped:
    @staticmethod
    def test_no_second_channel_and_no_second_ticket(
        mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        settings.ENABLE_RAID = True
        channel_signal = mocker.patch(
            "firefighter.api.incident_declaration.create_incident_conversation"
        )
        jira_step = mocker.patch(
            "firefighter.raid.incident_ticket.create_jira_ticket_for_incident"
        )
        mocker.patch(
            "firefighter.api.incident_declaration._needs_channel", return_value=False
        )
        mocker.patch(
            "firefighter.api.incident_declaration._needs_ticket", return_value=False
        )
        incident = IncidentFactory.create(priority=Priority.objects.get(value=1))

        open_channel_and_ticket(incident)

        channel_signal.send.assert_not_called()
        jira_step.assert_not_called()


@pytest.mark.django_db
class TestAPersonDeclaringThroughTheRoute:
    @staticmethod
    @pytest.mark.usefixtures("follow_up")
    def test_a_person_is_the_commander_of_their_incident(
        category: IncidentCategory,
    ) -> None:
        """Whether or not they are linked to Slack yet: only a bot is left without roles."""
        person = UserFactory.create()
        person.user_permissions.add(Permission.objects.get(codename="add_incident"))
        client = APIClient()
        client.force_authenticate(user=person)

        response = client.post(URL, _body(category), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.commander is not None
        assert incident.commander.user == person


class FakeJira:
    """The Jira API, as `RaidJiraClient` calls it: it keeps the issues it creates.

    Each `fail_*` makes the next call fail once: before the issue is created, after it is
    created (the connection breaks before the answer), or while reading it back.
    `search_lags` hides the issues from the search, as Jira's index may for a few seconds.
    """

    def __init__(self) -> None:
        self.issues: dict[str, dict[str, Any]] = {}
        self.posts = 0
        self.fail_before_post: Exception | None = None
        self.fail_after_post: Exception | None = None
        self.fail_read_back: Exception | None = None
        self.search_lags = False

    def create_issue(self, *, prefetch: bool = True, **fields: Any) -> Any:
        self.posts += 1
        if self.fail_before_post is not None:
            err, self.fail_before_post = self.fail_before_post, None
            raise err
        issue_id = 7000 + self.posts
        key = f"INC-{issue_id}"
        self.issues[key] = {
            "id": str(issue_id),
            "key": key,
            "fields": {
                "summary": fields["summary"],
                "description": fields["description"],
                "reporter": {"accountId": fields["reporter"]["id"]},
                "issuetype": {"name": "Incident"},
                "labels": fields["labels"],
                "created": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000%z"),
            },
        }
        if self.fail_after_post is not None:
            err, self.fail_after_post = self.fail_after_post, None
            raise err
        if prefetch:
            return self.issue(key)
        return SimpleNamespace(key=key, raw={"id": str(issue_id), "key": key})

    def issue(self, key: str) -> Any:
        if self.fail_read_back is not None:
            err, self.fail_read_back = self.fail_read_back, None
            raise err
        return SimpleNamespace(raw=self.issues[key])

    def search_issues(self, jql: str, **_kwargs: Any) -> list[Any]:
        if self.search_lags:
            return []
        match = re.search(r'labels = "([^"]+)"', jql)
        assert match is not None
        return [
            SimpleNamespace(raw=raw)
            for raw in self.issues.values()
            if match.group(1) in raw["fields"]["labels"]
        ]

    def add_simple_link(self, **_kwargs: Any) -> None:
        pass

    def keys(self) -> list[str]:
        return list(self.issues)


def _connection_broken_after_sending() -> RequestsConnectionError:
    return RequestsConnectionError("('Connection aborted.', RemoteDisconnected())")


def _connection_refused() -> RequestsConnectionError:
    return RequestsConnectionError(
        MaxRetryError(None, "/rest/api/2/issue", reason=NewConnectionError(None, "refused"))
    )


@pytest.mark.django_db
class TestOneJiraIssuePerIncident:
    """The Jira step of an API incident is retried: one incident, one Jira issue."""

    @pytest.fixture
    def jira(self, mocker: MockerFixture, settings: SettingsWrapper) -> FakeJira:
        settings.ENABLE_RAID = True
        settings.ENABLE_SLACK = False
        fake = FakeJira()
        # Set where the cached property keeps it: reading `client.jira` would connect to Jira
        mocker.patch.dict(raid_jira_client.__dict__, {"jira": fake})
        reporter = JiraUser.objects.create(id="jira-reporter", user=UserFactory.create())
        mocker.patch(
            "firefighter.raid.service.get_jira_user_from_user", return_value=reporter
        )
        mocker.patch("firefighter.raid.forms.set_jira_ticket_watchers_raid")
        mocker.patch("firefighter.raid.forms.alert_slack_new_jira_ticket")
        return fake

    @pytest.fixture
    def incident(self) -> Incident:
        return IncidentFactory.create(
            priority=Priority.objects.get(value=4), created_by=UserFactory.create()
        )

    @staticmethod
    @pytest.mark.parametrize(
        "failure",
        [
            JIRAError(status_code=504, text="Gateway timeout"),
            _connection_broken_after_sending(),
        ],
        ids=["error_answer", "broken_connection"],
    )
    def test_a_failing_read_back_does_not_create_a_second_issue(
        jira: FakeJira, incident: Incident, failure: Exception
    ) -> None:
        jira.fail_read_back = failure

        open_incident_channel_and_ticket.apply(args=(incident.id,))

        assert jira.keys() == ["INC-7001"]
        assert JiraTicket.objects.get(incident=incident).key == "INC-7001"

    @staticmethod
    def test_a_failing_save_does_not_create_a_second_issue(
        jira: FakeJira, incident: Incident, mocker: MockerFixture
    ) -> None:
        save = JiraTicket.objects.create
        calls: list[Any] = []

        def fail_once(**kwargs: Any) -> JiraTicket:
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("the database is down")
            return save(**kwargs)

        mocker.patch.object(JiraTicket.objects, "create", side_effect=fail_once)

        open_incident_channel_and_ticket.apply(args=(incident.id,))

        assert jira.keys() == ["INC-7001"]
        assert JiraTicket.objects.get(incident=incident).key == "INC-7001"

    @staticmethod
    def test_an_issue_the_cache_forgot_is_found_by_its_label(
        jira: FakeJira, incident: Incident
    ) -> None:
        jira.fail_read_back = JIRAError(status_code=504, text="Gateway timeout")
        open_channel_and_ticket(incident)
        # The cache lost the attempt: a restart of the cache, or its timeout
        cache.delete(creation_mark_key(incident))

        open_channel_and_ticket(Incident.objects.get(pk=incident.pk))

        assert jira.keys() == ["INC-7001"]
        assert JiraTicket.objects.get(incident=incident).key == "INC-7001"
        assert jira.issues["INC-7001"]["fields"]["labels"] == [
            incident_issue_label(incident)
        ]

    @staticmethod
    def test_an_attempt_of_unknown_outcome_blocks_the_next_ones_while_jira_may_not_show_it(
        jira: FakeJira, incident: Incident, caplog: pytest.LogCaptureFixture
    ) -> None:
        jira.fail_after_post = _connection_broken_after_sending()
        jira.search_lags = True

        with caplog.at_level("WARNING", logger="firefighter.api.incident_declaration"):
            open_incident_channel_and_ticket.apply(args=(incident.id,))

        # Created by the first attempt, never again by the three retries
        assert jira.posts == 1
        assert not JiraTicket.objects.filter(incident=incident).exists()
        waits = [
            record.levelname
            for record in caplog.records
            if "may have created it" in record.getMessage()
        ]
        assert waits == ["WARNING", "WARNING", "ERROR"]
        assert incident_issue_label(incident) in caplog.text

        # Once Jira's search shows it, a later run links it
        jira.search_lags = False
        open_channel_and_ticket(Incident.objects.get(pk=incident.pk))
        assert jira.posts == 1
        assert JiraTicket.objects.get(incident=incident).key == "INC-7001"

    @staticmethod
    @pytest.mark.parametrize(
        "failure",
        [
            _connection_broken_after_sending(),
            JIRAError(status_code=503, text="Service unavailable"),
            # The answer has no key: python-jira raises with the status of a success
            JIRAError(status_code=201, text="{}"),
        ],
        ids=["broken_connection", "server_error", "answer_without_key"],
    )
    def test_past_the_wait_an_issue_the_search_does_not_show_was_not_created(
        jira: FakeJira, incident: Incident, mocker: MockerFixture, failure: Exception
    ) -> None:
        jira.fail_before_post = failure
        open_channel_and_ticket(incident)
        assert jira.keys() == []
        # Within the wait, nothing is created
        open_channel_and_ticket(Incident.objects.get(pk=incident.pk))
        assert jira.keys() == []

        later = mocker.patch("firefighter.raid.incident_ticket.time.time")
        later.return_value = datetime.now(tz=UTC).timestamp() + UNKNOWN_OUTCOME_WAIT + 1
        open_channel_and_ticket(Incident.objects.get(pk=incident.pk))

        assert jira.keys() == ["INC-7002"]
        assert JiraTicket.objects.get(incident=incident).key == "INC-7002"

    @staticmethod
    @pytest.mark.parametrize(
        "failure",
        [JIRAError(status_code=400, text="Field 'x' is required"), _connection_refused()],
        ids=["refused_by_jira", "connection_refused"],
    )
    def test_an_attempt_that_created_nothing_does_not_block_the_next_one(
        jira: FakeJira, incident: Incident, failure: Exception
    ) -> None:
        jira.fail_before_post = failure

        open_incident_channel_and_ticket.apply(args=(incident.id,))

        assert jira.posts == 2
        assert jira.keys() == ["INC-7002"]
        assert JiraTicket.objects.get(incident=incident).key == "INC-7002"

    @staticmethod
    def test_an_issue_of_another_incident_with_the_same_id_is_not_linked(
        jira: FakeJira, incident: Incident
    ) -> None:
        """Another deployment sharing the Jira site, or an issue already linked."""
        label = incident_issue_label(incident)
        older = (incident.created_at - timedelta(days=30)).strftime(
            "%Y-%m-%dT%H:%M:%S.000%z"
        )
        jira.issues["OLD-1"] = {
            "id": "6001",
            "key": "OLD-1",
            "fields": {
                "summary": "Another incident",
                "description": "",
                "reporter": {"accountId": "jira-reporter"},
                "issuetype": {"name": "Incident"},
                "labels": [label],
                "created": older,
            },
        }
        jira.issues["LINKED-1"] = {
            **jira.issues["OLD-1"],
            "id": "6002",
            "key": "LINKED-1",
            "fields": {
                **jira.issues["OLD-1"]["fields"],
                "created": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000%z"),
            },
        }
        JiraTicket.objects.create(
            id=6002,
            key="LINKED-1",
            incident=IncidentFactory.create(),
            reporter=JiraUser.objects.get(id="jira-reporter"),
        )

        open_channel_and_ticket(incident)

        assert jira.posts == 1
        assert JiraTicket.objects.get(incident=incident).key == "INC-7001"

    @staticmethod
    def test_the_slack_declaration_is_unchanged(
        jira: FakeJira, incident: Incident, mocker: MockerFixture
    ) -> None:
        """Run once, in the request: no label, no search."""
        search = mocker.spy(jira, "search_issues")

        create_jira_ticket_for_incident(
            incident, incident.created_by, not_applicable_impacts(), {}
        )

        search.assert_not_called()
        assert jira.issues["INC-7001"]["fields"]["labels"] == [""]
