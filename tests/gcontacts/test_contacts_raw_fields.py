"""Raw People API person fields through get_contact and manage_contact."""

import json
from typing import Any, Callable, Dict, Optional, get_type_hints
from unittest.mock import MagicMock

import pytest
from pydantic import TypeAdapter

from core.utils import UserInputError
from gcontacts.contacts_helpers import ALL_PERSON_FIELDS
from gcontacts.contacts_tools import (
    DETAILED_PERSON_FIELDS,
    get_contact,
    manage_contact,
)

EMAIL = "user@example.com"

PERSON = {
    "resourceName": "people/c1",
    "etag": "etag-1",
    "names": [
        {
            "displayName": "Dana Levi",
            "givenName": "Dana",
            "familyName": "Levi",
            "phoneticGivenName": "DAH-na",
            "phoneticFamilyName": "LEH-vee",
        }
    ],
    "nicknames": [{"value": "דנה"}],
    "events": [{"date": {"month": 5, "day": 1}, "type": "anniversary"}],
}


def _unwrap(function: Callable[..., Any]) -> Callable[..., Any]:
    """Get the tool implementation without authentication/error decorators."""
    while hasattr(function, "__wrapped__"):
        function = function.__wrapped__
    return function


def _service(
    get: Optional[Dict[str, Any]] = None,
    create: Optional[Dict[str, Any]] = None,
    update: Optional[Dict[str, Any]] = None,
) -> MagicMock:
    """Build a People API double with canned get/create/update responses."""
    service = MagicMock()
    people = service.people.return_value
    people.get.return_value.execute.return_value = get or {}
    people.createContact.return_value.execute.return_value = create or {}
    people.updateContact.return_value.execute.return_value = update or {}
    return service


async def _manage(service: MagicMock, **kwargs: Any) -> str:
    return await _unwrap(manage_contact)(
        service=service, user_google_email=EMAIL, **kwargs
    )


class TestGetContactRaw:
    @pytest.mark.asyncio
    async def test_raw_returns_every_field_as_json(self) -> None:
        service = _service(get=PERSON)

        result = await _unwrap(get_contact)(
            service=service, user_google_email=EMAIL, contact_id="c1", raw=True
        )

        kwargs = service.people.return_value.get.call_args.kwargs
        assert kwargs == {
            "resourceName": "people/c1",
            "personFields": ALL_PERSON_FIELDS,
        }
        assert json.loads(result) == PERSON
        assert "דנה" in result

    @pytest.mark.asyncio
    async def test_default_keeps_text_summary(self) -> None:
        service = _service(get=PERSON)

        result = await _unwrap(get_contact)(
            service=service, user_google_email=EMAIL, contact_id="c1"
        )

        kwargs = service.people.return_value.get.call_args.kwargs
        assert kwargs["personFields"] == DETAILED_PERSON_FIELDS
        assert result.startswith(f"Contact Details for {EMAIL}:")


class TestManageContactRawCreate:
    @pytest.mark.asyncio
    async def test_create_sends_person_fields_and_returns_json(self) -> None:
        service = _service(create=PERSON)
        person = {"names": PERSON["names"], "events": PERSON["events"]}

        result = await _manage(service, action="create", person=person)

        kwargs = service.people.return_value.createContact.call_args.kwargs
        assert kwargs["body"] == person
        assert kwargs["personFields"] == ALL_PERSON_FIELDS
        assert json.loads(result) == PERSON

    @pytest.mark.asyncio
    async def test_create_combines_named_parameters_and_person(self) -> None:
        service = _service(create=PERSON)

        await _manage(
            service,
            action="create",
            phones=[{"number": "+15550100", "type": "mobile"}],
            person={"names": [{"givenName": "Dana", "phoneticGivenName": "DAH-na"}]},
        )

        body = service.people.return_value.createContact.call_args.kwargs["body"]
        assert body["names"] == [{"givenName": "Dana", "phoneticGivenName": "DAH-na"}]
        assert body["phoneNumbers"][0]["value"] == "+15550100"

    @pytest.mark.asyncio
    async def test_identity_fields_are_dropped(self) -> None:
        service = _service(create=PERSON)

        await _manage(service, action="create", person=PERSON)

        body = service.people.return_value.createContact.call_args.kwargs["body"]
        assert set(body) == {"names", "nicknames", "events"}

    @pytest.mark.asyncio
    async def test_empty_person_still_returns_json(self) -> None:
        service = _service(create=PERSON)

        result = await _manage(service, action="create", given_name="Dana", person={})

        kwargs = service.people.return_value.createContact.call_args.kwargs
        assert kwargs["personFields"] == ALL_PERSON_FIELDS
        assert json.loads(result) == PERSON

    @pytest.mark.asyncio
    async def test_create_without_person_keeps_text_result(self) -> None:
        service = _service(create=PERSON)

        result = await _manage(service, action="create", given_name="Dana")

        kwargs = service.people.return_value.createContact.call_args.kwargs
        assert kwargs["personFields"] == DETAILED_PERSON_FIELDS
        assert result.startswith(f"Contact Created for {EMAIL}:")


class TestManageContactRawValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "kwargs, message",
        [
            (
                {"given_name": "Dana", "person": {"names": [{"givenName": "D"}]}},
                "names given both",
            ),
            ({"person": {"photos": []}}, "cannot be written: photos"),
            ({"person": {"memberships": []}}, "cannot be written: memberships"),
            (
                {"person": {"names": {"givenName": "Dana"}}},
                "person.names must be a list",
            ),
            ({"person": ["names"]}, "person must be an object"),
        ],
    )
    async def test_invalid_person_never_calls_google(
        self, kwargs: Dict[str, Any], message: str
    ) -> None:
        service = _service()

        with pytest.raises(UserInputError, match=message):
            await _manage(service, action="create", **kwargs)

        service.people.return_value.createContact.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_overlap_is_rejected_before_writing(self) -> None:
        service = _service(get=PERSON)

        with pytest.raises(UserInputError, match="nicknames given both"):
            await _manage(
                service,
                action="update",
                contact_id="c1",
                nicknames=["Dee"],
                person={"nicknames": []},
            )

        service.people.return_value.get.assert_not_called()
        service.people.return_value.updateContact.assert_not_called()


class TestManageContactRawUpdate:
    @pytest.mark.asyncio
    async def test_update_replaces_person_fields_whole(self) -> None:
        service = _service(get=PERSON, update=PERSON)
        names = [{"givenName": "Dana", "phoneticGivenName": "DAH-nah"}]

        result = await _manage(
            service,
            action="update",
            contact_id="c1",
            person={"names": names, "nicknames": [], "etag": "ignored"},
        )

        kwargs = service.people.return_value.updateContact.call_args.kwargs
        assert kwargs["resourceName"] == "people/c1"
        assert kwargs["body"] == {"names": names, "nicknames": [], "etag": "etag-1"}
        assert kwargs["updatePersonFields"].split(",") == ["names", "nicknames"]
        assert kwargs["personFields"] == ALL_PERSON_FIELDS
        assert json.loads(result) == PERSON

    @pytest.mark.asyncio
    async def test_update_merges_named_parameters_next_to_person(self) -> None:
        current = {**PERSON, "phoneNumbers": [{"value": "+15550100"}]}
        service = _service(get=current, update=current)

        await _manage(
            service,
            action="update",
            contact_id="c1",
            phones=[{"number": "+15550199"}],
            person={"events": []},
        )

        kwargs = service.people.return_value.updateContact.call_args.kwargs
        phones = [p["value"] for p in kwargs["body"]["phoneNumbers"]]
        assert phones == ["+15550100", "+15550199"]
        assert kwargs["body"]["events"] == []
        assert kwargs["updatePersonFields"].split(",") == ["phoneNumbers", "events"]

    @pytest.mark.asyncio
    async def test_identity_only_person_still_returns_json(self) -> None:
        service = _service(get=PERSON, update=PERSON)

        result = await _manage(
            service,
            action="update",
            contact_id="c1",
            given_name="Dana",
            person={"etag": "ignored"},
        )

        kwargs = service.people.return_value.updateContact.call_args.kwargs
        assert kwargs["updatePersonFields"] == "names"
        assert kwargs["personFields"] == ALL_PERSON_FIELDS
        assert json.loads(result) == PERSON

    @pytest.mark.asyncio
    async def test_update_needs_some_field(self) -> None:
        service = _service(get=PERSON)

        with pytest.raises(UserInputError, match="At least one field"):
            await _manage(
                service, action="update", contact_id="c1", person={"etag": "x"}
            )


def test_person_accepts_a_json_encoded_object() -> None:
    hint = get_type_hints(_unwrap(manage_contact), include_extras=True)["person"]
    assert TypeAdapter(hint).validate_python('{"names": []}') == {"names": []}
