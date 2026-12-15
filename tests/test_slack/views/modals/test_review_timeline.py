from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from slack_sdk.models.blocks.block_elements import ButtonElement
from slack_sdk.models.blocks.blocks import ActionsBlock, HeaderBlock, SectionBlock

from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.factories import IncidentFactory, UserFactory
from firefighter.incidents.models import Environment, Priority
from firefighter.incidents.models.incident_update import IncidentUpdate
from firefighter.slack.factories import IncidentChannelFactory, SlackUserFactory
from firefighter.slack.messages.base import SlackMessageStrategy
from firefighter.slack.views.modals.review_timeline import (
    ACCEPT_ACTION_ID,
    CORRECT_ACTION_ID,
    RECHECK_ACTION_ID,
    REJECT_ACTION_ID,
    UPDATE_STATUS_ACTION_ID,
    SlackMessageReviewTimeline,
    SlackMessageTimelineCorrection,
    TimelineCorrection,
    _resolved_message_strategy_args,
    build_carry_over_payload,
    handle_open_timeline_correction,
    handle_review_timeline_accept,
    handle_review_timeline_correct,
    handle_review_timeline_recheck,
    handle_review_timeline_reject,
)
from firefighter.slack.views.modals.update_status import UpdateStatusModal

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from firefighter.incidents.models.incident import Incident


def patch_jira_app_installed(mocker: MockerFixture, *, installed: bool) -> None:
    """Toggle only the Jira app, leave every other app as actually installed.

    Patching `is_installed` for all apps would also turn on Confluence, whose tables
    do not exist in the test database: for an incident that needs a post-mortem the
    transition then aborts the transaction, and the test fails depending on the
    priority `IncidentFactory` happens to pick.
    """
    from django.apps import apps

    real_is_installed = apps.is_installed
    mocker.patch(
        "django.apps.apps.is_installed",
        side_effect=lambda name: installed
        if name == "firefighter.jira_app"
        else real_is_installed(name),
    )


def record_consistent_timeline(incident: Incident) -> None:
    """Record the required milestones in order, so the consistency gate passes.

    Accept is withheld while the timeline has issues, so any test exercising the
    transition needs `started` and `detected` recorded before the declaration.
    """
    user = UserFactory.create()
    IncidentUpdate.objects.create(
        incident=incident,
        event_type="started",
        event_ts=incident.created_at - timezone.timedelta(hours=2),
        created_by=user,
    )
    IncidentUpdate.objects.create(
        incident=incident,
        event_type="detected",
        event_ts=incident.created_at - timezone.timedelta(hours=1),
        created_by=user,
    )
    # Recovered closes the sequence: it is where the SLA clock stops, so the
    # consistency gate now requires it like the milestones that open it. Anchored
    # to the declaration itself: the factory declares the incident at "now", so
    # anything later would read as a time in the future.
    IncidentUpdate.objects.create(
        incident=incident,
        event_type="recovered",
        event_ts=incident.created_at,
        created_by=user,
    )


@pytest.mark.django_db
class TestBuildCarryOverPayload:
    @staticmethod
    def test_roundtrip_excludes_status_and_stringifies_ids() -> None:
        incident: Incident = IncidentFactory.build(id=42)
        update_kwargs = {
            "status": IncidentStatus.POST_MORTEM,
            "priority_id": "e12c3836-ea9b-44bf-a3cf-5a715d62395b",
            "message": "All good.",
        }

        payload = json.loads(build_carry_over_payload(incident, update_kwargs))

        assert payload["incident_id"] == 42
        assert payload["priority_id"] == "e12c3836-ea9b-44bf-a3cf-5a715d62395b"
        assert payload["message"] == "All good."
        assert "status" not in payload


@pytest.mark.django_db
class TestSlackMessageReviewTimelineBlocks:
    @staticmethod
    def test_pending_shows_accept_and_reject_buttons() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        record_consistent_timeline(incident)

        blocks = SlackMessageReviewTimeline(
            incident, carry_over_payload='{"incident_id": 1}'
        ).get_blocks()

        actions_blocks = [b for b in blocks if isinstance(b, ActionsBlock)]
        assert len(actions_blocks) == 1
        buttons = actions_blocks[0].elements
        assert all(isinstance(b, ButtonElement) for b in buttons)
        action_ids = {b.action_id for b in buttons}
        assert action_ids == {ACCEPT_ACTION_ID, REJECT_ACTION_ID}

    @staticmethod
    def test_pending_withholds_accept_while_the_timeline_has_issues() -> None:
        """A wrong timeline drives the post-mortem, so Accept is not offered."""
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)

        blocks = SlackMessageReviewTimeline(
            incident, carry_over_payload='{"incident_id": 1}'
        ).get_blocks()

        actions_blocks = [b for b in blocks if isinstance(b, ActionsBlock)]
        action_ids = {b.action_id for b in actions_blocks[0].elements}
        assert action_ids == {REJECT_ACTION_ID}
        section_texts = [b.text.text for b in blocks if isinstance(b, SectionBlock)]
        assert any("issue" in text and "before continuing" in text for text in section_texts)

    @staticmethod
    def test_shows_a_stopwatch_header() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)

        blocks = SlackMessageReviewTimeline(
            incident, carry_over_payload='{"incident_id": 1}'
        ).get_blocks()

        headers = [b for b in blocks if isinstance(b, HeaderBlock)]
        assert len(headers) == 1
        # The heading carries the day (or the range) and the timezone, so that
        # rows can show times only - an incident may span several days.
        assert headers[0].text.text.startswith(":stopwatch: Timeline Review")

    @staticmethod
    def test_pending_shows_not_recorded_for_missing_milestones() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)

        blocks = SlackMessageReviewTimeline(
            incident, carry_over_payload='{"incident_id": 1}'
        ).get_blocks()

        section_texts = [
            b.text.text for b in blocks if isinstance(b, SectionBlock)
        ]
        assert any("*Started* —" in text for text in section_texts)
        assert any("*Detected* —" in text for text in section_texts)

    @staticmethod
    def test_accepted_shows_confirmation_and_the_two_ways_on() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)

        blocks = SlackMessageReviewTimeline(incident, resolution="accepted").get_blocks()

        section_texts = [
            b.text.text for b in blocks if isinstance(b, SectionBlock)
        ]
        assert any(
            "Timeline accepted" in text and "Post-mortem" in text
            for text in section_texts
        )
        # Neither accept nor reject: the review is over. What is left is the way
        # back in, for a timeline found wrong after the fact, and the way on.
        action_ids = [
            element.action_id
            for block in blocks
            if isinstance(block, ActionsBlock)
            for element in block.elements
        ]
        assert action_ids == [CORRECT_ACTION_ID, UPDATE_STATUS_ACTION_ID]

    @staticmethod
    def test_corrected_confirms_the_resync_and_keeps_the_correction_button() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)

        blocks = SlackMessageReviewTimeline(
            incident, resolution="corrected"
        ).get_blocks()

        section_texts = [b.text.text for b in blocks if isinstance(b, SectionBlock)]
        assert any("Timeline corrected" in text for text in section_texts)
        action_ids = [
            element.action_id
            for block in blocks
            if isinstance(block, ActionsBlock)
            for element in block.elements
        ]
        assert action_ids == [CORRECT_ACTION_ID, UPDATE_STATUS_ACTION_ID]

    @staticmethod
    def test_closed_incident_offers_no_correction_button() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.CLOSED)

        blocks = SlackMessageReviewTimeline(incident, resolution="accepted").get_blocks()

        assert not any(isinstance(b, ActionsBlock) for b in blocks)

    @staticmethod
    def test_accepted_shows_the_recorded_post_mortem_time() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        record_consistent_timeline(incident)
        user = UserFactory.create()
        post_mortem_at = timezone.now()
        IncidentUpdate.objects.create(
            incident=incident,
            _status=IncidentStatus.POST_MORTEM,
            event_ts=post_mortem_at,
            created_by=user,
        )

        blocks = SlackMessageReviewTimeline(incident, resolution="accepted").get_blocks()

        section_texts = [
            b.text.text for b in blocks if isinstance(b, SectionBlock)
        ]
        assert any(
            f"*{IncidentStatus.POST_MORTEM.label}*" in text
            and "_not recorded_" not in text
            for text in section_texts
        )

    @staticmethod
    def test_rejected_shows_the_rejection_notice_and_no_buttons() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)

        blocks = SlackMessageReviewTimeline(incident, resolution="rejected").get_blocks()

        assert not any(isinstance(b, ActionsBlock) for b in blocks)
        section_texts = [
            b.text.text for b in blocks if isinstance(b, SectionBlock)
        ]
        assert any(
            "Timeline not accepted" in text
            and "Post-mortem transition was cancelled" in text
            for text in section_texts
        )


@pytest.mark.django_db
class TestReviewTimelineActions:
    @staticmethod
    def test_accept_creates_post_mortem_update_and_updates_message(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        record_consistent_timeline(incident)
        IncidentChannelFactory.create(incident=incident)
        user = UserFactory.create()
        slack_user = SlackUserFactory.create(user=user)

        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )

        payload = json.dumps({"incident_id": incident.id, "message": "Wrapped up."})
        body = {
            "user": {"id": slack_user.slack_id},
            "actions": [{"value": payload}],
        }
        ack = MagicMock()

        handle_review_timeline_accept(ack=ack, body=body)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.POST_MORTEM
        # The POST_MORTEM transition itself fires the pre-existing "next
        # actions" message via other signal handlers; we only care that our
        # own review-timeline confirmation message was among the calls.
        review_calls = [
            call
            for call in send_and_save.call_args_list
            if isinstance(call.args[0], SlackMessageReviewTimeline)
        ]
        assert len(review_calls) == 1
        assert review_calls[0].args[0].resolution == "accepted"

    @staticmethod
    def test_accept_pushes_confirmed_timeline_to_jira_when_installed(
        mocker: MockerFixture,
    ) -> None:
        # Pinned to an incident that needs a post-mortem: the transition then runs the
        # post-mortem handlers too, which is where an over-broad `is_installed` patch broke.
        incident: Incident = IncidentFactory.create(
            _status=IncidentStatus.MITIGATED,
            priority=Priority.objects.get(value=1),
            environment=Environment.objects.get(value="PRD"),
        )
        record_consistent_timeline(incident)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        patch_jira_app_installed(mocker, installed=True)
        sync_timeline = mocker.patch(
            "firefighter.jira_app.signals.sync_timeline_to_jira_postmortem"
        )

        payload = json.dumps({"incident_id": incident.id})
        body = {"user": {"id": slack_user.slack_id}, "actions": [{"value": payload}]}

        handle_review_timeline_accept(ack=MagicMock(), body=body)

        sync_timeline.assert_called_once_with(incident)

    @staticmethod
    def test_accept_skips_jira_push_when_app_not_installed(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        record_consistent_timeline(incident)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        patch_jira_app_installed(mocker, installed=False)
        sync_timeline = mocker.patch(
            "firefighter.jira_app.signals.sync_timeline_to_jira_postmortem"
        )

        payload = json.dumps({"incident_id": incident.id})
        body = {"user": {"id": slack_user.slack_id}, "actions": [{"value": payload}]}

        handle_review_timeline_accept(ack=MagicMock(), body=body)

        sync_timeline.assert_not_called()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.POST_MORTEM

    @staticmethod
    def test_reject_does_not_change_status_and_updates_message(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        IncidentChannelFactory.create(incident=incident)

        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )

        payload = json.dumps({"incident_id": incident.id})
        body = {"actions": [{"value": payload}]}
        ack = MagicMock()

        handle_review_timeline_reject(ack=ack, body=body)

        ack.assert_called_once_with()
        incident.refresh_from_db()
        assert incident.status == IncidentStatus.MITIGATED

        # Posts the rejection notice, and the correction message (not just a
        # pointer to a separate form) so the human can immediately correct
        # times.
        assert send_and_save.call_count == 2
        rejection_call, correction_call = send_and_save.call_args_list
        assert rejection_call.args[0].resolution == "rejected"
        assert isinstance(correction_call.args[0], SlackMessageTimelineCorrection)
        # REPLACE, not the class default UPDATE: a new reject cycle should
        # remove a stale correction message from a previous cycle rather
        # than editing it in place.
        assert correction_call.kwargs["strategy"] == SlackMessageStrategy.REPLACE

    @staticmethod
    def test_accept_targets_the_clicked_message_explicitly(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        record_consistent_timeline(incident)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )

        payload = json.dumps({"incident_id": incident.id})
        body = {
            "user": {"id": slack_user.slack_id},
            "actions": [{"value": payload}],
            "channel": {"id": "C0123456"},
            "container": {"type": "message", "message_ts": "1690000000.123456"},
        }

        handle_review_timeline_accept(ack=MagicMock(), body=body)

        review_call = next(
            call
            for call in send_and_save.call_args_list
            if isinstance(call.args[0], SlackMessageReviewTimeline)
        )
        assert review_call.kwargs["strategy"] == SlackMessageStrategy.UPDATE
        assert review_call.kwargs["strategy_args"] == {
            "ts": "1690000000.123456",
            "channel_id": "C0123456",
        }

    @staticmethod
    def test_reject_targets_the_clicked_message_explicitly(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        IncidentChannelFactory.create(incident=incident)
        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )

        payload = json.dumps({"incident_id": incident.id})
        body = {
            "actions": [{"value": payload}],
            "channel": {"id": "C0123456"},
            "container": {"type": "message", "message_ts": "1690000000.654321"},
        }

        handle_review_timeline_reject(ack=MagicMock(), body=body)

        rejection_call = send_and_save.call_args_list[0]
        assert rejection_call.kwargs["strategy"] == SlackMessageStrategy.UPDATE
        assert rejection_call.kwargs["strategy_args"] == {
            "ts": "1690000000.654321",
            "channel_id": "C0123456",
        }


@pytest.mark.django_db
class TestTimelineCorrection:
    @staticmethod
    def test_build_modal_fn_returns_the_form_blocks() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)

        blocks = TimelineCorrection().build_modal_fn(incident=incident)

        assert len(blocks) > 0

    @staticmethod
    def test_leads_with_the_timeline_preview() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)

        blocks = TimelineCorrection().build_modal_fn(incident=incident)

        assert isinstance(blocks[0], SectionBlock)
        preview = blocks[0].text.text
        assert preview.startswith("*:stopwatch: Correct the timeline*")
        # The seven key events, always, so the line keeps its shape as it fills in.
        for label in ("Started", "Detected", "Declared", "Post-mortem"):
            assert f"*{label}*" in preview

    @staticmethod
    def test_shows_a_continue_to_post_mortem_button() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)

        blocks = TimelineCorrection().build_modal_fn(incident=incident)

        actions_blocks = [b for b in blocks if isinstance(b, ActionsBlock)]
        assert len(actions_blocks) == 1
        buttons = actions_blocks[0].elements
        assert buttons[0].action_id == RECHECK_ACTION_ID
        payload = json.loads(buttons[0].value)
        assert payload == {"incident_id": incident.id}

    @staticmethod
    def test_continue_button_triggers_the_post_mortem_transition(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        record_consistent_timeline(incident)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )

        blocks = TimelineCorrection().build_modal_fn(incident=incident)
        actions_blocks = [b for b in blocks if isinstance(b, ActionsBlock)]
        continue_button = actions_blocks[0].elements[0]
        body = {
            "user": {"id": slack_user.slack_id},
            "actions": [{"value": continue_button.value}],
        }

        handle_review_timeline_accept(ack=MagicMock(), body=body)

        incident.refresh_from_db()
        assert incident.status == IncidentStatus.POST_MORTEM

    @staticmethod
    def test_handle_modal_fn_saves_corrections_and_reposts_the_correction_message(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        IncidentChannelFactory.create(incident=incident)
        user = UserFactory.create()
        update = IncidentUpdate.objects.create(
            incident=incident,
            _status=IncidentStatus.MITIGATED,
            event_ts=timezone.now(),
            created_by=user,
        )
        corrected_time = update.event_ts - timezone.timedelta(hours=2)
        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        compute_metrics = mocker.patch.object(incident, "compute_metrics")

        field_name = f"status_{IncidentStatus.MITIGATED.value}"
        body = {
            "type": "block_actions",
            "state": {
                "values": {
                    field_name: {
                        field_name: {
                            "type": "datetimepicker",
                            "selected_date_time": int(corrected_time.timestamp()),
                        }
                    }
                }
            },
        }

        TimelineCorrection().handle_modal_fn(
            ack=MagicMock(), body=body, user=user, incident=incident
        )

        update.refresh_from_db()
        assert update.event_ts == dt.datetime.fromtimestamp(
            int(corrected_time.timestamp()), tz=timezone.get_current_timezone()
        )
        compute_metrics.assert_called_once()

        # Editing a single field must only refresh the correction message
        # itself - reposting the "rejected" review message here too would
        # move/repost it in the channel on every single field edit.
        assert not any(
            isinstance(call.args[0], SlackMessageReviewTimeline)
            for call in send_and_save.call_args_list
        )
        correction_call = next(
            call
            for call in send_and_save.call_args_list
            if isinstance(call.args[0], SlackMessageTimelineCorrection)
        )
        # Uses the class default (UPDATE) - no reason to delete/repost on
        # every field change, unlike starting a brand new reject cycle (see
        # handle_review_timeline_reject).
        assert "strategy" not in correction_call.kwargs

    @staticmethod
    def test_handle_modal_fn_surfaces_the_validation_error_and_does_not_crash(
        mocker: MockerFixture,
    ) -> None:
        """Clearing a required `status_*` field must not silently revert with
        no explanation, and `update_with_form()` must not crash on a
        `self.form` that was never assigned - e.g. a cold instance whose
        first-ever handled edit happens to be invalid.
        """
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.MITIGATED)
        IncidentChannelFactory.create(incident=incident)
        user = UserFactory.create()
        update = IncidentUpdate.objects.create(
            incident=incident,
            _status=IncidentStatus.MITIGATED,
            event_ts=incident.created_at + timezone.timedelta(hours=1),
            created_by=user,
        )
        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )

        field_name = f"status_{IncidentStatus.MITIGATED.value}"
        body = {
            "type": "block_actions",
            "state": {
                "values": {
                    field_name: {
                        field_name: {
                            "type": "datetimepicker",
                            # No "selected_date_time" - the user cleared a
                            # required field.
                        }
                    }
                }
            },
        }
        ack = MagicMock()

        TimelineCorrection().handle_modal_fn(
            ack=ack, body=body, user=user, incident=incident
        )

        update.refresh_from_db()
        assert update.event_ts == incident.created_at + timezone.timedelta(hours=1)

        ack.assert_called_once()
        assert "required" in ack.call_args.kwargs["text"].lower()

        # The message still refreshes - no crash from an unset `self.form`.
        assert any(
            isinstance(call.args[0], SlackMessageTimelineCorrection)
            for call in send_and_save.call_args_list
        )


class TestResolvedMessageStrategyArgs:
    @staticmethod
    def test_extracts_ts_and_channel_from_a_real_interaction_payload() -> None:
        body = {
            "channel": {"id": "C0123456"},
            "container": {"type": "message", "message_ts": "1690000000.123456"},
        }

        assert _resolved_message_strategy_args(body) == {
            "ts": "1690000000.123456",
            "channel_id": "C0123456",
        }

    @staticmethod
    def test_returns_none_when_fields_are_missing() -> None:
        assert _resolved_message_strategy_args({"actions": []}) is None


@pytest.mark.django_db
class TestTimelineCorrectionAfterReview:
    """Correcting a timeline that was already accepted.

    The same buttons drive a first review and a late correction; what must never
    happen is a second Post-mortem transition, which would add a status row to
    the very timeline being fixed.
    """

    @staticmethod
    def test_recheck_on_reviewed_incident_does_not_transition_again(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)
        record_consistent_timeline(incident)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        # The transition that the first review already applied.
        IncidentUpdate.objects.create(
            incident=incident,
            _status=IncidentStatus.POST_MORTEM,
            event_ts=timezone.now(),
            created_by=slack_user.user,
        )
        post_mortem_rows = IncidentUpdate.objects.filter(
            incident=incident, _status=IncidentStatus.POST_MORTEM
        ).count()

        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        body = {
            "user": {"id": slack_user.slack_id},
            "actions": [{"value": json.dumps({"incident_id": incident.id})}],
        }

        handle_review_timeline_recheck(ack=MagicMock(), body=body)

        assert (
            IncidentUpdate.objects.filter(
                incident=incident, _status=IncidentStatus.POST_MORTEM
            ).count()
            == post_mortem_rows
        )
        review_calls = [
            call
            for call in send_and_save.call_args_list
            if isinstance(call.args[0], SlackMessageReviewTimeline)
        ]
        assert len(review_calls) == 1
        assert review_calls[0].args[0].resolution == "corrected"

    @staticmethod
    def test_recheck_on_reviewed_incident_still_resyncs_jira(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)
        record_consistent_timeline(incident)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        patch_jira_app_installed(mocker, installed=True)
        sync_timeline = mocker.patch(
            "firefighter.jira_app.signals.sync_timeline_to_jira_postmortem"
        )
        body = {
            "user": {"id": slack_user.slack_id},
            "actions": [{"value": json.dumps({"incident_id": incident.id})}],
        }

        handle_review_timeline_recheck(ack=MagicMock(), body=body)

        sync_timeline.assert_called_once_with(incident)

    @staticmethod
    def test_correct_button_reposts_the_correction_message(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        body = {
            "user": {"id": slack_user.slack_id},
            "actions": [{"value": json.dumps({"incident_id": incident.id})}],
        }
        ack = MagicMock()

        handle_review_timeline_correct(ack=ack, body=body)

        ack.assert_called_once_with()
        correction_calls = [
            call
            for call in send_and_save.call_args_list
            if isinstance(call.args[0], SlackMessageTimelineCorrection)
        ]
        assert len(correction_calls) == 1
        assert correction_calls[0].kwargs["strategy"] == SlackMessageStrategy.REPLACE

    @staticmethod
    def test_correct_button_refuses_on_a_closed_incident(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.CLOSED)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        respond = mocker.patch(
            "firefighter.slack.views.modals.review_timeline.respond"
        )
        body = {
            "user": {"id": slack_user.slack_id},
            "actions": [{"value": json.dumps({"incident_id": incident.id})}],
        }

        handle_review_timeline_correct(ack=MagicMock(), body=body)

        send_and_save.assert_not_called()
        assert "closed" in respond.call_args.kwargs["text"]

    @staticmethod
    def test_recheck_refuses_on_a_closed_incident(mocker: MockerFixture) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.CLOSED)
        record_consistent_timeline(incident)
        IncidentChannelFactory.create(incident=incident)
        slack_user = SlackUserFactory.create()
        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        mocker.patch("firefighter.slack.views.modals.review_timeline.respond")
        body = {
            "user": {"id": slack_user.slack_id},
            "actions": [{"value": json.dumps({"incident_id": incident.id})}],
        }

        handle_review_timeline_recheck(ack=MagicMock(), body=body)

        send_and_save.assert_not_called()

    @staticmethod
    def test_open_from_update_menu_posts_the_message_and_reports_back(
        mocker: MockerFixture,
    ) -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)
        channel = IncidentChannelFactory.create(incident=incident)
        send_and_save = mocker.patch(
            "firefighter.slack.models.conversation.Conversation.send_message_and_save"
        )
        update_modal = mocker.patch(
            "firefighter.slack.views.modals.review_timeline.update_modal"
        )
        body = {
            "user": {"id": SlackUserFactory.create().slack_id},
            "actions": [{"value": str(incident.id)}],
            "view": {"id": "V123", "hash": "1.2"},
        }

        handle_open_timeline_correction(ack=MagicMock(), body=body)

        assert any(
            isinstance(call.args[0], SlackMessageTimelineCorrection)
            for call in send_and_save.call_args_list
        )
        posted_view = update_modal.call_args.kwargs["view"]
        assert channel.channel_id in posted_view.blocks[0].text.text

    @staticmethod
    def test_correction_message_button_switches_to_resync_once_reviewed() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)

        blocks = TimelineCorrection().build_modal_fn(incident=incident)

        buttons = [
            element
            for block in blocks
            if isinstance(block, ActionsBlock)
            for element in block.elements
        ]
        assert buttons[0].action_id == RECHECK_ACTION_ID
        assert "re-sync" in buttons[0].text.text.lower()


@pytest.mark.django_db
class TestUpdateIncidentShortcut:
    """Moving the incident on, from the timeline messages themselves."""

    @staticmethod
    def test_the_button_opens_the_update_status_modal() -> None:
        # Hardcoded in review_timeline to avoid an import cycle: if the modal
        # ever renames its open action, this is what catches it.
        assert UpdateStatusModal.open_action == UPDATE_STATUS_ACTION_ID

    @staticmethod
    def test_the_correction_message_offers_it_next_to_the_re_check() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)

        blocks = TimelineCorrection().build_modal_fn(incident=incident)

        buttons = {
            element.action_id: element
            for block in blocks
            if isinstance(block, ActionsBlock)
            for element in block.elements
        }
        assert RECHECK_ACTION_ID in buttons
        # The incident id travels in the value: that is how the modal resolves
        # which incident it is opening for.
        assert buttons[UPDATE_STATUS_ACTION_ID].value == str(incident.id)

    @staticmethod
    def test_a_resolved_review_offers_it_too() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.POST_MORTEM)

        blocks = SlackMessageReviewTimeline(
            incident, resolution="corrected"
        ).get_blocks()

        action_ids = [
            element.action_id
            for block in blocks
            if isinstance(block, ActionsBlock)
            for element in block.elements
        ]
        assert action_ids == [CORRECT_ACTION_ID, UPDATE_STATUS_ACTION_ID]

    @staticmethod
    def test_a_closed_incident_offers_neither() -> None:
        incident: Incident = IncidentFactory.create(_status=IncidentStatus.CLOSED)

        blocks = SlackMessageReviewTimeline(incident, resolution="accepted").get_blocks()

        assert not any(isinstance(block, ActionsBlock) for block in blocks)
