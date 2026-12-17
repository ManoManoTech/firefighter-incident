from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import factory.random
import pytest
from factory.django import DjangoModelFactory

from firefighter.incidents.factories import (
    GroupFactory,
    IncidentFactory,
    PriorityFactory,
)
from firefighter.incidents.models import Environment, IncidentCategory, Priority
from firefighter.slack.factories import SlackConversationFactory


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("field", "model"),
    [
        pytest.param("incident_category", IncidentCategory, id="incident_category"),
        pytest.param("priority", Priority, id="priority"),
        pytest.param("environment", Environment, id="environment"),
    ],
)
def test_incident_factory_never_reuses_an_instance(field: str, model: type) -> None:
    """A change made in memory to a drawn row does not leak into later incidents."""
    first = getattr(IncidentFactory.build(), field)
    first.name = "c" * 200

    # One full cycle of the rotation brings the same row back.
    later = [
        getattr(IncidentFactory.build(), field)
        for _ in range(model.objects.count())
    ]

    same_row = [obj for obj in later if obj.pk == first.pk]
    assert same_row, "the rotation should come back to the same row"
    assert all(obj is not first for obj in same_row)
    assert all(obj.name != first.name for obj in same_row)


@pytest.fixture
def same_random_draws() -> Iterator[Callable[[], None]]:
    """Replays the same random draws on each call, then restores the generator."""
    state = factory.random.get_random_state()
    yield lambda: factory.random.reseed_random(1234)
    factory.random.set_random_state(state)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "model_factory",
    [
        pytest.param(GroupFactory, id="group"),
        pytest.param(PriorityFactory, id="priority"),
    ],
)
def test_factory_unique_fields_do_not_depend_on_random_draws(
    model_factory: type[DjangoModelFactory[Any]],
    same_random_draws: Callable[[], None],
) -> None:
    """Two instances created in one test never share a unique value.

    Replaying the same random draws stands for two random draws that happen to
    coincide: a unique field filled from a random value then raises IntegrityError.
    """
    same_random_draws()
    model_factory.create()
    same_random_draws()
    model_factory.create()


def test_conversation_factory_tag_does_not_depend_on_random_draws(
    same_random_draws: Callable[[], None],
) -> None:
    """`tag` must be empty or unique, so two built conversations never share one."""
    same_random_draws()
    first = SlackConversationFactory.build()
    same_random_draws()
    second = SlackConversationFactory.build()

    assert first.tag != second.tag
