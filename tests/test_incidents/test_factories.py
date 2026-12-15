from __future__ import annotations

import pytest

from firefighter.incidents.factories import IncidentFactory
from firefighter.incidents.models import Environment, IncidentCategory, Priority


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
