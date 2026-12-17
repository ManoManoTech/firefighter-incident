"""Tests for the ownership of an incident that no person declared (ADR-0002).

An incident declared by a machine through the API has a bot user as creator. That user
holds no role, so the incident has no Commander: FireFighter asks the invited responders to take
the role when the channel opens, repeats the call, then escalates it.
"""

from __future__ import annotations

import logging
import sys
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from django.core.cache import cache
from django.utils import timezone
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from firefighter.api.serializers import _can_hold_roles
from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.factories import IncidentCategoryFactory, UserFactory
from firefighter.incidents.models import Incident, IncidentCategory, Priority
from firefighter.incidents.models.environment import Environment
from firefighter.incidents.models.incident_membership import IncidentRole
from firefighter.incidents.models.incident_role_type import IncidentRoleType
from firefighter.incidents.signals import incident_updated
from firefighter.slack.factories import (
    IncidentChannelFactory,
    MessageFactory,
    SlackUserFactory,
)
from firefighter.slack.messages.slack_messages import (
    SlackMessageIncidentCommanderCall,
    SlackMessageIncidentCommanderCallEscalation,
    SlackMessageIncidentCommanderCallReminder,
)
from firefighter.slack.models.conversation import ConversationStatus
from firefighter.slack.models.incident_channel import IncidentChannel
from firefighter.slack.signals import incident_channel_done
from firefighter.slack.signals.handle_incident_channel_done import (
    call_for_a_commander,
)
from firefighter.slack.signals.incident_updated import (
    incident_updated_call_for_a_commander_handler,
)
from firefighter.slack.signals.roles_reminders import incident_created_roles_dm
from firefighter.slack.tasks.call_for_commander import call_for_commander
from firefighter.slack.views.modals.update_roles import UpdateRolesModal

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper
    from pytest_mock import MockerFixture

    from firefighter.incidents.models.user import User
    from firefighter.slack.messages.base import SlackMessageSurface


@pytest.fixture(autouse=True)
def _local_memory_cache(settings: SettingsWrapper) -> None:
    """The locks and the marks of the task, isolated from Redis and between tests.

    On Redis, a test run elsewhere clearing the cache would clear them in the middle of a test.
    """
    settings.CACHES = {
        **settings.CACHES,
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    }
    cache.clear()


def _declare(creator: User, *, assign_roles_to_creator: bool) -> Incident:
    category = IncidentCategory.objects.first()
    assert category is not None
    return Incident.objects.declare(
        assign_roles_to_creator=assign_roles_to_creator,
        title="Checkout is failing",
        description="A monitor is alerting.",
        priority=Priority.objects.get(value=3),
        environment=Environment.objects.get(default=True),
        incident_category=category,
        created_by=creator,
    )


@pytest.mark.django_db
class TestNoCommanderAtTheDeclaration:
    @staticmethod
    def test_by_default_the_creator_gets_the_required_roles() -> None:
        creator = UserFactory.create()

        incident = _declare(creator, assign_roles_to_creator=True)

        assert incident.commander is not None
        assert incident.commander.user == creator

    @staticmethod
    def test_roles_can_be_left_unassigned() -> None:
        creator = UserFactory.create()

        incident = _declare(creator, assign_roles_to_creator=False)

        assert incident.commander is None
        assert not IncidentRole.objects.filter(incident=incident).exists()
        # The creator is still the creator, and a member of the incident
        assert incident.created_by == creator
        assert creator in incident.members.all()
        assert incident.incidentupdate_set.filter(commander__isnull=False).count() == 0

    @staticmethod
    def test_a_bot_cannot_hold_roles() -> None:
        assert _can_hold_roles(UserFactory.create(bot=True)) is False

    @staticmethod
    def test_a_bot_cannot_hold_roles_even_when_slack_knows_it() -> None:
        """A service user whose email exists in Slack gets linked: it is still a bot."""
        bot = SlackUserFactory.create().user
        bot.bot = True

        assert _can_hold_roles(bot) is False

    @staticmethod
    def test_a_person_holds_the_roles_before_being_linked_to_slack() -> None:
        """A person is linked to Slack when the channel opens, after the roles are given."""
        assert _can_hold_roles(UserFactory.create()) is True

    @staticmethod
    def test_role_message_skips_a_user_without_a_slack_account() -> None:
        # A role held by such a user must not break the opening of the channel
        creator = UserFactory.create()
        incident = _declare(creator, assign_roles_to_creator=True)

        incident_created_roles_dm(sender=None, incident=incident)


@pytest.mark.django_db
class TestCallWhenTheChannelOpens:
    @staticmethod
    def _incident_with_channel(
        *, with_commander: bool
    ) -> tuple[Incident, IncidentChannel]:
        incident = _declare(
            UserFactory.create(), assign_roles_to_creator=with_commander
        )
        channel = IncidentChannelFactory.create(incident=incident)
        return incident, channel

    def test_calls_when_the_incident_has_no_commander(
        self, mocker: MockerFixture
    ) -> None:
        incident, channel = self._incident_with_channel(with_commander=False)
        send = mocker.patch.object(channel, "send_message_and_save")

        call_for_a_commander(incident=incident, channel=channel)

        send.assert_called_once()
        assert isinstance(send.call_args.args[0], SlackMessageIncidentCommanderCall)

    def test_does_not_call_when_a_person_declared_the_incident(
        self, mocker: MockerFixture
    ) -> None:
        incident, channel = self._incident_with_channel(with_commander=True)
        send = mocker.patch.object(channel, "send_message_and_save")

        call_for_a_commander(incident=incident, channel=channel)

        send.assert_not_called()


class TestTheCallIsWired:
    @staticmethod
    def test_to_the_opening_of_the_channel() -> None:
        receivers, _ = incident_channel_done._live_receivers(None)

        assert call_for_a_commander in receivers
        assert incident_created_roles_dm in receivers

    @staticmethod
    def test_to_the_priority_changes() -> None:
        """The update modals send `incident_updated` as `update_status`."""
        receivers, _ = incident_updated._live_receivers("update_status")

        assert incident_updated_call_for_a_commander_handler in receivers


@pytest.mark.django_db
class TestCallAgainWhenRaisedBackToACriticalPriority:
    @pytest.fixture(autouse=True)
    def _escalated_priorities(self, settings: SettingsWrapper) -> None:
        settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY = 2

    @pytest.fixture
    def send(self, mocker: MockerFixture) -> MagicMock:
        return mocker.patch.object(IncidentChannel, "send_message_and_save")

    @staticmethod
    def _incident(*, with_commander: bool = False, old_value: int) -> Incident:
        incident = _declare(
            UserFactory.create(), assign_roles_to_creator=with_commander
        )
        incident.priority = Priority.objects.get(value=old_value)
        incident.save()
        return incident

    @staticmethod
    def _change_priority(incident: Incident, old_value: int, new_value: int) -> None:
        incident.priority = Priority.objects.get(value=new_value)
        incident.save()
        incident_updated_call_for_a_commander_handler(
            sender="update_status",
            incident=incident,
            incident_update=MagicMock(),
            updated_fields=["priority_id"],
            old_priority=Priority.objects.get(value=old_value),
        )

    @pytest.mark.parametrize(
        ("old_value", "new_value"),
        [
            # Back to P1-P3 from P4 or P5: no call was ever made, or the last one is stale
            (4, 3),
            (4, 2),
            (5, 1),
            # A P3 raised to a priority that is escalated: its delays run from this new call
            (3, 2),
            (3, 1),
        ],
    )
    def test_calls_again(self, send: MagicMock, old_value: int, new_value: int) -> None:
        incident = self._incident(old_value=old_value)
        IncidentChannelFactory.create(incident=incident)

        self._change_priority(incident, old_value, new_value)

        # One call, even when the change crosses both lines, as from P4 to P1
        send.assert_called_once()
        assert isinstance(send.call_args.args[0], SlackMessageIncidentCommanderCall)

    def test_does_not_call_when_it_has_a_commander(self, send: MagicMock) -> None:
        incident = self._incident(with_commander=True, old_value=4)
        IncidentChannelFactory.create(incident=incident)

        self._change_priority(incident, 4, 2)

        send.assert_not_called()

    @pytest.mark.parametrize(
        ("old_value", "new_value"),
        [
            # Within the priorities that are escalated: the delays already run
            (2, 1),
            # Lowered
            (1, 3),
            (2, 3),
        ],
    )
    def test_does_not_call_for_other_changes(
        self, send: MagicMock, old_value: int, new_value: int
    ) -> None:
        incident = self._incident(old_value=old_value)
        IncidentChannelFactory.create(incident=incident)

        self._change_priority(incident, old_value, new_value)

        send.assert_not_called()

    def test_the_priorities_that_are_escalated_are_a_setting(
        self, send: MagicMock, settings: SettingsWrapper
    ) -> None:
        """With every priority escalated, a P3 raised to P1 already has its delays running."""
        settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY = 3
        incident = self._incident(old_value=3)
        IncidentChannelFactory.create(incident=incident)

        self._change_priority(incident, 3, 1)

        send.assert_not_called()

    def test_does_not_call_for_a_p4_whatever_the_setting(
        self, send: MagicMock, settings: SettingsWrapper
    ) -> None:
        """A P4 needs no Commander, even when the setting is above 3. Its channel may remain."""
        settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY = 4
        incident = self._incident(old_value=5)
        IncidentChannelFactory.create(incident=incident)

        self._change_priority(incident, 5, 4)

        send.assert_not_called()

    def test_does_not_call_without_a_channel(self, send: MagicMock) -> None:
        """The channel is then about to open, and the call comes with it."""
        incident = self._incident(old_value=4)

        self._change_priority(incident, 4, 2)

        send.assert_not_called()


class TestCommanderCallMessages:
    """The blocks only read attributes of the incident: a mocked one is enough."""

    @staticmethod
    def _incident(usergroup_ids: list[str]) -> MagicMock:
        incident = MagicMock()
        incident.id = 42
        incident.incident_category.usergroups.all.return_value = [
            MagicMock(usergroup_id=usergroup_id) for usergroup_id in usergroup_ids
        ]
        return incident

    def test_the_button_opens_the_update_roles_modal(self) -> None:
        block = (
            SlackMessageIncidentCommanderCall(self._incident(["S123"]))
            .get_blocks()[0]
            .to_dict()
        )

        assert block["accessory"]["action_id"] == UpdateRolesModal.open_action
        assert block["accessory"]["value"] == "42"

    def test_the_call_mentions_the_user_groups_of_the_category(self) -> None:
        blocks = SlackMessageIncidentCommanderCall(
            self._incident(["S123", "S456"])
        ).get_blocks()

        text = blocks[0].to_dict()["text"]["text"]
        assert "<!subteam^S123>" in text
        assert "<!subteam^S456>" in text
        # It does not say how the incident was declared: any incident without a Commander gets it
        assert "automatically" not in text
        # And it says what to check, since nobody chose these values
        checklist = str(blocks[1].to_dict())
        for word in ("priority", "category", "title", "summary", "environment"):
            assert word in checklist

    def test_the_call_works_without_user_groups(self) -> None:
        blocks = SlackMessageIncidentCommanderCall(self._incident([])).get_blocks()

        text = blocks[0].to_dict()["text"]["text"]
        assert "Commander" in text
        assert "<!subteam" not in text

    def test_the_reminder_does_not_mention_the_user_groups_again(self) -> None:
        message = SlackMessageIncidentCommanderCallReminder(
            self._incident(["S123"]), timedelta(minutes=30)
        )

        block = message.get_blocks()[0].to_dict()
        assert "<!subteam" not in block["text"]["text"]
        assert block["accessory"]["action_id"] == UpdateRolesModal.open_action
        assert message.id != SlackMessageIncidentCommanderCall.id

    @pytest.mark.parametrize("oncall_notified", [True, False])
    def test_the_escalation_says_whether_the_oncall_was_notified(
        self, *, oncall_notified: bool
    ) -> None:
        text = (
            SlackMessageIncidentCommanderCallEscalation(
                self._incident(["S123"]),
                timedelta(hours=2),
                oncall_notified=oncall_notified,
            )
            .get_blocks()[0]
            .to_dict()["text"]["text"]
        )

        assert ("on-call has been notified" in text) is oncall_notified
        assert "<!subteam^S123>" in text


@pytest.mark.django_db
class TestCallForCommanderTask:
    @pytest.fixture(autouse=True)
    def _delays(self, settings: SettingsWrapper) -> None:
        settings.ENABLE_SLACK = True
        settings.FF_COMMANDER_CALL_REMINDER_INTERVAL_MINUTES = 15
        settings.FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES = 120
        settings.FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES = 120
        settings.FF_COMMANDER_CALL_ESCALATION_DELAY_P1_MINUTES = 30
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = ""
        settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY = 2
        settings.FF_COMMANDER_CALL_UNESCALATED_REMINDER_INTERVAL_MINUTES = 30

    @pytest.fixture(autouse=True)
    def office_hours(self, mocker: MockerFixture) -> MagicMock:
        """Whether the office is open when the task runs. Open, unless a test says otherwise."""
        return mocker.patch(
            "firefighter.slack.tasks.call_for_commander.is_during_office_hours",
            return_value=True,
        )

    @pytest.fixture
    def send(self, mocker: MockerFixture) -> MagicMock:
        return mocker.patch.object(IncidentChannel, "send_message_and_save")

    @staticmethod
    def _incident(
        *,
        called_minutes_ago: int | None,
        priority_value: int = 2,
        with_commander: bool = False,
        status: IncidentStatus = IncidentStatus.OPEN,
    ) -> Incident:
        """An open incident with a channel, whose call for a Commander was posted some time ago."""
        incident = _declare(
            UserFactory.create(), assign_roles_to_creator=with_commander
        )
        incident.priority = Priority.objects.get(value=priority_value)
        incident._status = status
        incident.save()
        channel = IncidentChannelFactory.create(incident=incident)
        if called_minutes_ago is not None:
            MessageFactory.create(
                conversation=channel,
                incident=incident,
                ff_type=SlackMessageIncidentCommanderCall.id,
                ts=timezone.now() - timedelta(minutes=called_minutes_ago),
            )
        return incident

    @staticmethod
    def _sent(send: MagicMock) -> list[type]:
        return [type(call.args[0]) for call in send.call_args_list]

    @staticmethod
    def _fake_pagerduty(mocker: MockerFixture) -> MagicMock:
        """Stand in for the PagerDuty app, which is not installed in the tests.

        The task only imports it when an on-call service is configured.
        """
        pagerduty = MagicMock()
        mocker.patch.dict(
            sys.modules,
            {
                "firefighter.pagerduty.models": pagerduty.models,
                "firefighter.pagerduty.tasks.trigger_oncall": pagerduty.trigger_oncall,
            },
        )
        return pagerduty

    def test_reminds_once_the_interval_has_passed(self, send: MagicMock) -> None:
        self._incident(called_minutes_ago=16)

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

    def test_does_not_remind_before_the_interval(self, send: MagicMock) -> None:
        self._incident(called_minutes_ago=10)

        call_for_commander()

        send.assert_not_called()

    def test_does_not_remind_again_right_after_a_reminder(
        self, send: MagicMock
    ) -> None:
        incident = self._incident(called_minutes_ago=40)
        MessageFactory.create(
            conversation=incident.conversation,
            incident=incident,
            ff_type=SlackMessageIncidentCommanderCallReminder.id,
            ts=timezone.now() - timedelta(minutes=5),
        )

        call_for_commander()

        send.assert_not_called()

    def test_follows_an_incident_whose_channel_opened_long_after_its_declaration(
        self, send: MagicMock
    ) -> None:
        """A P4 declared by an alert and escalated to P2 hours later: the delays run from the call."""
        incident = self._incident(called_minutes_ago=16)
        Incident.objects.filter(id=incident.id).update(
            created_at=timezone.now() - timedelta(hours=9)
        )

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

    def test_stops_once_someone_took_the_role(self, send: MagicMock) -> None:
        incident = self._incident(called_minutes_ago=60)
        IncidentRole.objects.create(
            incident=incident,
            user=SlackUserFactory.create().user,
            role_type=IncidentRoleType.objects.get(slug="commander"),
        )

        call_for_commander()

        send.assert_not_called()

    @pytest.mark.parametrize("priority_value", [4, 5])
    def test_stops_once_the_incident_is_lowered_to_p4_or_p5(
        self, send: MagicMock, priority_value: int
    ) -> None:
        """Called for as a P2, then lowered while nobody had taken the role: no Commander is needed."""
        self._incident(called_minutes_ago=125, priority_value=priority_value)

        call_for_commander()

        send.assert_not_called()

    def test_stops_once_the_incident_is_mitigated(self, send: MagicMock) -> None:
        self._incident(called_minutes_ago=60, status=IncidentStatus.MITIGATED)

        call_for_commander()

        send.assert_not_called()

    def test_makes_the_call_that_the_channel_opening_could_not_post(
        self, send: MagicMock
    ) -> None:
        """Without it the incident would get no reminder and no escalation, silently."""
        incident = self._incident(called_minutes_ago=None)
        IncidentChannel.objects.filter(incident=incident).update(
            created_at=timezone.now() - timedelta(minutes=6)
        )

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCall]

    def test_makes_the_missing_call_of_a_p3_during_office_hours_only(
        self, send: MagicMock, office_hours: MagicMock
    ) -> None:
        """Like its reminders: the call of the channel opening is the only one made at any hour."""
        incident = self._incident(called_minutes_ago=None, priority_value=3)
        IncidentChannel.objects.filter(incident=incident).update(
            created_at=timezone.now() - timedelta(minutes=6)
        )

        office_hours.return_value = False
        call_for_commander()
        send.assert_not_called()

        office_hours.return_value = True
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCall]

    def test_makes_the_missing_call_of_a_p3_when_the_office_opens(
        self, send: MagicMock
    ) -> None:
        """Its channel opened at night, and Slack refused the call: it is made in the morning."""
        incident = self._incident(called_minutes_ago=None, priority_value=3)
        IncidentChannel.objects.filter(incident=incident).update(
            created_at=timezone.now() - timedelta(hours=10)
        )

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCall]

    @pytest.mark.parametrize("priority_value", [1, 2])
    def test_makes_the_missing_call_of_a_p1_or_a_p2_at_any_hour(
        self, send: MagicMock, office_hours: MagicMock, priority_value: int
    ) -> None:
        office_hours.return_value = False
        incident = self._incident(
            called_minutes_ago=None, priority_value=priority_value
        )
        IncidentChannel.objects.filter(incident=incident).update(
            created_at=timezone.now() - timedelta(minutes=6)
        )

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCall]

    def test_leaves_the_call_to_a_channel_that_is_still_opening(
        self, send: MagicMock
    ) -> None:
        """The channel is saved seconds before its opening posts the call: it is not made twice."""
        self._incident(called_minutes_ago=None)

        call_for_commander()

        send.assert_not_called()

    def test_ignores_an_old_channel_that_was_never_called_for(
        self, send: MagicMock
    ) -> None:
        incident = self._incident(called_minutes_ago=None)
        IncidentChannel.objects.filter(incident=incident).update(
            created_at=timezone.now() - timedelta(days=2)
        )

        call_for_commander()

        send.assert_not_called()

    def test_ignores_an_archived_channel(self, send: MagicMock) -> None:
        incident = self._incident(called_minutes_ago=16)
        IncidentChannel.objects.filter(incident=incident).update(
            _status=ConversationStatus.ARCHIVED
        )

        call_for_commander()

        send.assert_not_called()

    @staticmethod
    def _slack_refuses(send: MagicMock) -> None:
        """Every post fails, as in a channel Slack will not post in."""
        send.side_effect = SlackApiError(
            "not_in_channel", {"ok": False, "error": "not_in_channel"}
        )

    @staticmethod
    def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.levelno >= logging.ERROR]

    @pytest.mark.parametrize(
        ("priority_value", "called_minutes_ago", "interval_minutes"),
        [(2, 16, 15), (3, 31, 30)],
    )
    def test_a_reminder_that_cannot_be_posted_is_attempted_once_per_interval(
        self,
        send: MagicMock,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
        priority_value: int,
        called_minutes_ago: int,
        interval_minutes: int,
    ) -> None:
        """Nothing is saved when the post fails: without a mark, every run would post again."""
        self._slack_refuses(send)
        self._incident(
            called_minutes_ago=called_minutes_ago, priority_value=priority_value
        )
        now = timezone.now()
        mock_now = mocker.patch.object(timezone, "now", return_value=now)

        # The task runs every five minutes
        for minutes in range(0, interval_minutes, 5):
            mock_now.return_value = now + timedelta(minutes=minutes)
            call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

        mock_now.return_value = now + timedelta(minutes=interval_minutes)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder] * 2

        # Slack refusing a post is no error of FireFighter: the error monitor is not woken
        assert self._errors(caplog) == []
        assert any(
            record.levelno == logging.WARNING
            and "not_in_channel" in record.getMessage()
            for record in caplog.records
        )

    def test_a_missing_call_that_cannot_be_posted_is_attempted_once_per_interval(
        self,
        send: MagicMock,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._slack_refuses(send)
        incident = self._incident(called_minutes_ago=None)
        IncidentChannel.objects.filter(incident=incident).update(
            created_at=timezone.now() - timedelta(minutes=6)
        )
        now = timezone.now()
        mock_now = mocker.patch.object(timezone, "now", return_value=now)

        for minutes in (0, 5, 10):
            mock_now.return_value = now + timedelta(minutes=minutes)
            call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCall]

        mock_now.return_value = now + timedelta(minutes=15)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCall] * 2
        assert self._errors(caplog) == []

    def test_a_post_refused_by_slack_is_no_error_down_to_the_client(
        self, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Nothing between the Slack client and the task logs the refusal as an error."""
        refused = SlackApiError(
            "not_in_channel", {"ok": False, "error": "not_in_channel"}
        )
        post = mocker.patch.object(WebClient, "chat_postMessage", side_effect=refused)
        self._incident(called_minutes_ago=16)

        call_for_commander()
        call_for_commander()

        post.assert_called_once()
        assert self._errors(caplog) == []

    def test_an_escalation_refused_by_slack_is_an_error_once(
        self, send: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The channel then never says the incident was escalated: worth an alert, once per call."""
        self._slack_refuses(send)
        self._incident(called_minutes_ago=31, priority_value=1)

        call_for_commander()
        call_for_commander()

        errors = self._errors(caplog)
        assert len(errors) == 1
        assert "escalated" in errors[0].getMessage().lower()

    def test_an_unexpected_failure_is_still_an_error(
        self, send: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        send.side_effect = RuntimeError("a bug of FireFighter")
        self._incident(called_minutes_ago=16)

        call_for_commander()

        assert len(self._errors(caplog)) == 1

    def test_leaves_an_incident_to_the_run_that_is_handling_it(
        self, send: MagicMock
    ) -> None:
        incident = self._incident(called_minutes_ago=16)
        cache.add(f"commander_call:{incident.id}", value=True, timeout=60)

        call_for_commander()

        send.assert_not_called()

    def test_does_not_release_the_lock_of_a_later_run(
        self, mocker: MockerFixture
    ) -> None:
        """A run that outlived its lock must not free the incident while a later run holds it."""
        incident = self._incident(called_minutes_ago=16)
        lock = f"commander_call:{incident.id}"

        def slow_run(*_args: object) -> None:
            # The lock expired during this run, and a later run took it
            cache.set(lock, "a later run", timeout=60)

        mocker.patch(
            "firefighter.slack.tasks.call_for_commander._call_again",
            side_effect=slow_run,
        )

        call_for_commander()

        assert cache.get(lock) == "a later run"

    @pytest.mark.usefixtures("send")
    def test_releases_its_own_lock(self) -> None:
        incident = self._incident(called_minutes_ago=16)

        call_for_commander()

        assert cache.get(f"commander_call:{incident.id}") is None

    def test_starts_over_from_the_call_of_an_incident_raised_again(
        self, send: MagicMock
    ) -> None:
        """Called and escalated long ago, lowered, raised again and called for 16 minutes ago."""
        incident = self._incident(called_minutes_ago=600)
        for ff_type, minutes_ago in (
            (SlackMessageIncidentCommanderCallEscalation.id, 480),
            (SlackMessageIncidentCommanderCall.id, 16),
        ):
            MessageFactory.create(
                conversation=incident.conversation,
                incident=incident,
                ff_type=ff_type,
                ts=timezone.now() - timedelta(minutes=minutes_ago),
            )

        call_for_commander()

        # Neither escalated at once nor forgotten: reminded, as after a first call
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

    def _raise_p3_to_p1(self, incident: Incident, send: MagicMock) -> None:
        """Raise the incident through the handler, and save the call it posts."""
        incident.priority = Priority.objects.get(value=1)
        incident.save()
        incident_updated_call_for_a_commander_handler(
            sender="update_status",
            incident=incident,
            incident_update=MagicMock(),
            updated_fields=["priority_id"],
            old_priority=Priority.objects.get(value=3),
        )
        assert self._sent(send) == [SlackMessageIncidentCommanderCall]
        # The channel is mocked: save the call as posting it would
        MessageFactory.create(
            conversation=incident.conversation,
            incident=incident,
            ff_type=SlackMessageIncidentCommanderCall.id,
            ts=timezone.now(),
        )
        send.reset_mock()

    def test_a_p3_raised_to_p1_long_after_its_call_is_escalated_from_a_new_call(
        self, send: MagicMock, mocker: MockerFixture
    ) -> None:
        """Called for as a P3 ten hours ago: past the lookback of a P1, it would be forgotten."""
        incident = self._incident(called_minutes_ago=600, priority_value=3)

        self._raise_p3_to_p1(incident, send)

        now = timezone.now()
        mock_now = mocker.patch.object(timezone, "now", return_value=now)
        call_for_commander()
        send.assert_not_called()

        # Reminded, not escalated, before the 30 minutes of a P1
        mock_now.return_value = now + timedelta(minutes=29)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

        send.reset_mock()
        mock_now.return_value = now + timedelta(minutes=31)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]

    def test_a_call_that_the_raise_could_not_post_is_made_by_the_task(
        self,
        send: MagicMock,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Raised from P3 to P1 while Slack refused the new call: the task makes it.

        Its delays then run from that call, not from the one made as a P3 ten hours ago.
        """
        incident = self._incident(called_minutes_ago=600, priority_value=3)
        incident.priority = Priority.objects.get(value=1)
        incident.save()
        self._slack_refuses(send)

        incident_updated_call_for_a_commander_handler(
            sender="update_status",
            incident=incident,
            incident_update=MagicMock(),
            updated_fields=["priority_id"],
            old_priority=Priority.objects.get(value=3),
        )
        assert self._sent(send) == [SlackMessageIncidentCommanderCall]
        assert self._errors(caplog) == []

        send.reset_mock()
        send.side_effect = None
        now = timezone.now()
        mock_now = mocker.patch.object(timezone, "now", return_value=now)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCall]
        # The channel is mocked: save the call as posting it would
        MessageFactory.create(
            conversation=incident.conversation,
            incident=incident,
            ff_type=SlackMessageIncidentCommanderCall.id,
            ts=now,
        )

        send.reset_mock()
        mock_now.return_value = now + timedelta(minutes=16)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

        send.reset_mock()
        mock_now.return_value = now + timedelta(minutes=31)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]

    def test_a_p3_raised_to_p1_soon_after_its_call_is_not_escalated_at_once(
        self, send: MagicMock
    ) -> None:
        """Called for as a P3 an hour ago: the 30 minutes of a P1 run from the new call."""
        incident = self._incident(called_minutes_ago=60, priority_value=3)

        self._raise_p3_to_p1(incident, send)
        call_for_commander()

        send.assert_not_called()

    def test_an_escalation_that_cannot_be_posted_does_not_page_again(
        self, send: MagicMock, mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        settings.ENABLE_PAGERDUTY = True
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = "PSERVICE"
        trigger = self._fake_pagerduty(mocker).trigger_oncall.trigger_oncall
        send.side_effect = RuntimeError("is_archived")
        self._incident(called_minutes_ago=31, priority_value=1)

        call_for_commander()
        call_for_commander()
        call_for_commander()

        trigger.assert_called_once()
        # One attempt to say it in the channel, then reminders only
        escalations = [
            sent
            for sent in self._sent(send)
            if sent is SlackMessageIncidentCommanderCallEscalation
        ]
        assert len(escalations) == 1

    def test_reminders_go_on_after_an_escalation_that_cannot_be_posted(
        self, send: MagicMock, mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        """The on-call was paged, but the channel never got the escalation message.

        The incident is escalated all the same: the reminders go on until their two hours
        are over, at their own pace, and nobody is paged again.
        """
        settings.ENABLE_PAGERDUTY = True
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = "PSERVICE"
        trigger = self._fake_pagerduty(mocker).trigger_oncall.trigger_oncall

        def post(message: SlackMessageSurface) -> None:
            if message.id == SlackMessageIncidentCommanderCallEscalation.id:
                raise RuntimeError("is_archived")

        send.side_effect = post
        incident = self._incident(called_minutes_ago=40, priority_value=1)

        call_for_commander()
        trigger.assert_called_once()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]

        # The next run reminds, as the reminders of an escalated P1 go on
        send.reset_mock()
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

        # The reminder was saved: none until the interval has passed again
        send.reset_mock()
        MessageFactory.create(
            conversation=incident.conversation,
            incident=incident,
            ff_type=SlackMessageIncidentCommanderCallReminder.id,
            ts=timezone.now(),
        )
        call_for_commander()
        send.assert_not_called()

        later = timezone.now() + timedelta(minutes=16)
        mocker.patch.object(timezone, "now", return_value=later)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

        trigger.assert_called_once()

    def test_escalates_a_p1_after_its_shorter_delay(self, send: MagicMock) -> None:
        self._incident(called_minutes_ago=31, priority_value=1)

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]
        assert send.call_args.args[0].oncall_notified is False

    def test_a_p3_is_not_escalated_at_the_p1_delay(self, send: MagicMock) -> None:
        self._incident(called_minutes_ago=31, priority_value=3)

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

    def test_escalates_only_once_and_the_reminders_are_over(
        self, send: MagicMock
    ) -> None:
        incident = self._incident(called_minutes_ago=125, priority_value=2)

        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]

        # The escalation was saved; the next run finds it and sends nothing more
        send.reset_mock()
        MessageFactory.create(
            conversation=incident.conversation,
            incident=incident,
            ff_type=SlackMessageIncidentCommanderCallEscalation.id,
            ts=timezone.now(),
        )
        call_for_commander()
        send.assert_not_called()

    def test_the_escalation_notifies_the_oncall_when_a_service_is_set(
        self, send: MagicMock, mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        settings.ENABLE_PAGERDUTY = True
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = "PSERVICE"
        pagerduty = self._fake_pagerduty(mocker)
        service = pagerduty.models.PagerDutyService.objects.filter().first()
        trigger = pagerduty.trigger_oncall.trigger_oncall
        incident = self._incident(called_minutes_ago=31, priority_value=1)

        call_for_commander()

        trigger.assert_called_once()
        assert trigger.call_args.kwargs["oncall_service"] is service
        assert trigger.call_args.kwargs["incident_id"] == incident.id
        called_at = incident.slack_message.get(
            ff_type=SlackMessageIncidentCommanderCall.id
        ).ts
        assert (
            trigger.call_args.kwargs["incident_key"]
            == f"firefighter-no-commander-{incident.id}-{int(called_at.timestamp())}"
        )
        assert send.call_args.args[0].oncall_notified is True

    @pytest.mark.usefixtures("send")
    def test_each_escalation_of_an_incident_is_its_own_oncall_notification(
        self, mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        """Escalated, lowered, then raised and called for anew: escalated again.

        PagerDuty rejects an incident whose key is the one of an incident still open: with the
        same key, the second escalation would notify nobody.
        """
        settings.ENABLE_PAGERDUTY = True
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = "PSERVICE"
        trigger = self._fake_pagerduty(mocker).trigger_oncall.trigger_oncall
        incident = self._incident(called_minutes_ago=31, priority_value=1)
        call_for_commander()

        MessageFactory.create(
            conversation=incident.conversation,
            incident=incident,
            ff_type=SlackMessageIncidentCommanderCall.id,
            ts=timezone.now(),
        )
        later = timezone.now() + timedelta(minutes=31)
        mocker.patch.object(timezone, "now", return_value=later)
        call_for_commander()

        keys = [call.kwargs["incident_key"] for call in trigger.call_args_list]
        assert len(keys) == 2
        assert keys[0] != keys[1]

    def test_a_failing_oncall_notification_still_escalates_in_the_channel(
        self, send: MagicMock, mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        settings.ENABLE_PAGERDUTY = True
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = "PSERVICE"
        pagerduty = self._fake_pagerduty(mocker)
        pagerduty.trigger_oncall.trigger_oncall.side_effect = RuntimeError(
            "PagerDuty is down"
        )
        self._incident(called_minutes_ago=31, priority_value=1)

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]
        assert send.call_args.args[0].oncall_notified is False

    def test_a_category_without_oncall_is_escalated_in_the_channel_only(
        self, send: MagicMock, mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        """The team of the category has no on-call: nobody is paged, the responders are called again."""
        settings.ENABLE_PAGERDUTY = True
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = "PSERVICE"
        trigger = self._fake_pagerduty(mocker).trigger_oncall.trigger_oncall
        incident = self._incident(called_minutes_ago=31, priority_value=1)
        incident.incident_category = IncidentCategoryFactory.create(
            name="Team without on-call", escalate_to_oncall=False
        )
        incident.save()

        call_for_commander()

        trigger.assert_not_called()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]
        assert send.call_args.args[0].oncall_notified is False

    def test_the_category_is_read_when_the_incident_is_escalated(
        self, send: MagicMock, mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        """Moved to a category without on-call after the call, before the escalation: not paged."""
        settings.ENABLE_PAGERDUTY = True
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = "PSERVICE"
        trigger = self._fake_pagerduty(mocker).trigger_oncall.trigger_oncall
        incident = self._incident(called_minutes_ago=20, priority_value=1)
        assert incident.incident_category.escalate_to_oncall is True

        Incident.objects.filter(id=incident.id).update(
            incident_category=IncidentCategoryFactory.create(
                name="Team without on-call", escalate_to_oncall=False
            )
        )
        later = timezone.now() + timedelta(minutes=11)
        mocker.patch.object(timezone, "now", return_value=later)
        call_for_commander()

        trigger.assert_not_called()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]

    def test_a_p3_is_never_escalated(
        self, send: MagicMock, mocker: MockerFixture, settings: SettingsWrapper
    ) -> None:
        """Nobody is paged for a P3: it is called for, reminded, and that is all."""
        settings.ENABLE_PAGERDUTY = True
        settings.FF_COMMANDER_CALL_ONCALL_SERVICE = "PSERVICE"
        trigger = self._fake_pagerduty(mocker).trigger_oncall.trigger_oncall
        self._incident(called_minutes_ago=125, priority_value=3)

        call_for_commander()

        # Reminded, as it is for as long as it has no Commander, and nothing more
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]
        trigger.assert_not_called()

    def test_a_p3_is_reminded_every_30_minutes(self, send: MagicMock) -> None:
        self._incident(called_minutes_ago=16, priority_value=3)
        call_for_commander()
        send.assert_not_called()

        self._incident(called_minutes_ago=31, priority_value=3)
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

    def test_a_p3_is_reminded_until_it_has_a_commander(self, send: MagicMock) -> None:
        """Three days later it is still called for: nothing else would ask."""
        incident = self._incident(called_minutes_ago=3 * 24 * 60, priority_value=3)
        MessageFactory.create(
            conversation=incident.conversation,
            incident=incident,
            ff_type=SlackMessageIncidentCommanderCallReminder.id,
            ts=timezone.now() - timedelta(minutes=31),
        )

        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

        send.reset_mock()
        IncidentRole.objects.create(
            incident=incident,
            user=SlackUserFactory.create().user,
            role_type=IncidentRoleType.objects.get(slug="commander"),
        )
        call_for_commander()
        send.assert_not_called()

    def test_a_p3_is_not_reminded_outside_office_hours(
        self, send: MagicMock, office_hours: MagicMock
    ) -> None:
        """It can wait: its channel is not filled overnight or over the weekend."""
        self._incident(called_minutes_ago=31, priority_value=3)

        office_hours.return_value = False
        call_for_commander()
        send.assert_not_called()

        # The office opens: the call is made again
        office_hours.return_value = True
        call_for_commander()
        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

    @pytest.mark.parametrize("priority_value", [1, 2])
    def test_a_p1_or_a_p2_is_reminded_at_any_hour(
        self, send: MagicMock, office_hours: MagicMock, priority_value: int
    ) -> None:
        office_hours.return_value = False
        self._incident(called_minutes_ago=16, priority_value=priority_value)

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]

    def test_a_p2_is_not_reminded_after_its_two_hours(self, send: MagicMock) -> None:
        incident = self._incident(called_minutes_ago=200, priority_value=2)
        MessageFactory.create(
            conversation=incident.conversation,
            incident=incident,
            ff_type=SlackMessageIncidentCommanderCallEscalation.id,
            ts=timezone.now() - timedelta(minutes=80),
        )

        call_for_commander()

        send.assert_not_called()

    def test_a_p2_is_escalated(self, send: MagicMock) -> None:
        self._incident(called_minutes_ago=125, priority_value=2)

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]

    def test_the_priorities_that_are_escalated_are_a_setting(
        self, send: MagicMock, settings: SettingsWrapper
    ) -> None:
        settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY = 3
        self._incident(called_minutes_ago=125, priority_value=3)

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallEscalation]

    def test_no_escalation_when_the_delay_is_zero(
        self, send: MagicMock, settings: SettingsWrapper
    ) -> None:
        settings.FF_COMMANDER_CALL_ESCALATION_DELAY_P1_MINUTES = 0
        self._incident(called_minutes_ago=31, priority_value=1)

        call_for_commander()

        assert self._sent(send) == [SlackMessageIncidentCommanderCallReminder]
