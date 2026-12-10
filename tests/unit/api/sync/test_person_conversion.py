"""SDK nullable favorite compatibility at the nonnullable Immich sync boundary."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from gumnut.types.person_response import PersonResponse

from routers.api.sync.converters import gumnut_person_to_sync_person_v1
from routers.utils.gumnut_id_conversion import uuid_to_gumnut_person_id


@pytest.mark.parametrize(
    ("favorite", "expected"), [(True, True), (False, False), (None, False)]
)
def test_sync_person_requires_an_affirmative_favorite(
    favorite: bool | None, expected: bool
):
    """Preserve booleans and never expose a redacted favorite as affirmative."""
    owner_id = UUID(int=1)
    person = PersonResponse(
        id=uuid_to_gumnut_person_id(UUID(int=2)),
        name="Example Person",
        is_favorite=favorite,
        is_hidden=False,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    result = gumnut_person_to_sync_person_v1(person, owner_id)

    assert result.isFavorite is expected
    assert result.model_dump(mode="json")["isFavorite"] is expected
