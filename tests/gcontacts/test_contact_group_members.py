"""manage_contact_group(action="modify_members") reports what the API did, and
get_contact_group names its members."""

import logging
import ssl
from types import SimpleNamespace
from typing import Any, Callable, Dict, List
from unittest.mock import MagicMock

import pytest
from googleapiclient.errors import HttpError

from gcontacts.contacts_tools import get_contact_group, manage_contact_group


def _unwrap(function: Callable[..., Any]) -> Callable[..., Any]:
    """Get the tool implementation without authentication/error decorators."""
    while hasattr(function, "__wrapped__"):
        function = function.__wrapped__
    return function


async def _modify(api_result: Dict[str, Any], **kwargs: List[str]) -> str:
    service = MagicMock()
    modify = service.contactGroups.return_value.members.return_value.modify
    modify.return_value.execute.return_value = api_result
    return await _unwrap(manage_contact_group)(
        service=service,
        user_google_email="user@example.com",
        action="modify_members",
        group_id="g1",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_counts_leave_out_contacts_that_were_not_found() -> None:
    result = await _modify(
        {"notFoundResourceNames": ["people/c2"]},
        add_contact_ids=["c1", "c2"],
    )

    assert "Added: 1 contacts" in result
    assert "Not found: people/c2" in result


@pytest.mark.asyncio
async def test_counts_leave_out_contacts_that_cannot_leave_their_last_group() -> None:
    result = await _modify(
        {
            "notFoundResourceNames": ["people/c4"],
            "canNotRemoveLastContactGroupResourceNames": ["people/c3"],
        },
        remove_contact_ids=["c3", "c4", "c5"],
    )

    assert "Removed: 1 contacts" in result
    assert "Cannot remove (last group): people/c3" in result


@pytest.mark.asyncio
async def test_counts_match_the_request_when_everything_applied() -> None:
    result = await _modify({}, add_contact_ids=["c1"], remove_contact_ids=["c2"])

    assert "Added: 1 contacts" in result
    assert "Removed: 1 contacts" in result


@pytest.mark.asyncio
async def test_repeated_ids_count_once() -> None:
    result = await _modify(
        {}, add_contact_ids=["c1", "c1", "people/c1"], remove_contact_ids=["c2", "c2"]
    )

    assert "Added: 1 contacts" in result
    assert "Removed: 1 contacts" in result


@pytest.mark.asyncio
async def test_null_skip_lists_count_as_empty() -> None:
    result = await _modify(
        {
            "notFoundResourceNames": None,
            "canNotRemoveLastContactGroupResourceNames": None,
        },
        add_contact_ids=["c1"],
        remove_contact_ids=["c2"],
    )

    assert "Added: 1 contacts" in result
    assert "Removed: 1 contacts" in result


def _group_service(members: List[str], people: List[Dict[str, Any]]) -> MagicMock:
    service = MagicMock()
    service.contactGroups.return_value.get.return_value.execute.return_value = {
        "name": "Team",
        "memberCount": len(members),
        "memberResourceNames": members,
    }
    batch_get = service.people.return_value.getBatchGet

    def _respond(resourceNames: List[str], personFields: str) -> MagicMock:
        by_name = {p["resourceName"]: p for p in people}
        request = MagicMock()
        request.execute.return_value = {
            "responses": [
                {"requestedResourceName": name, "person": by_name[name]}
                if name in by_name
                else {"requestedResourceName": name, "httpStatusCode": 404}
                for name in resourceNames
            ]
        }
        return request

    batch_get.side_effect = _respond
    return service


async def _get_group(service: MagicMock, **kwargs: Any) -> str:
    return await _unwrap(get_contact_group)(
        service=service, user_google_email="user@example.com", group_id="g1", **kwargs
    )


@pytest.mark.asyncio
async def test_get_contact_group_names_its_members() -> None:
    service = _group_service(
        ["people/c1", "people/c2"],
        [
            {
                "resourceName": "people/c1",
                "names": [{"displayName": "Ada Lovelace"}],
                "emailAddresses": [{"value": "ada@example.com"}],
            },
            {"resourceName": "people/c2", "names": [{"displayName": "Alan Turing"}]},
        ],
    )

    result = await _get_group(service)

    assert "  - c1: Ada Lovelace <ada@example.com>" in result
    assert "  - c2: Alan Turing" in result
    kwargs = service.people.return_value.getBatchGet.call_args.kwargs
    assert kwargs["resourceNames"] == ["people/c1", "people/c2"]
    assert kwargs["personFields"] == "names,emailAddresses"


@pytest.mark.asyncio
async def test_get_contact_group_keeps_the_id_of_a_member_it_cannot_read() -> None:
    service = _group_service(["people/c1", "people/gone"], [])

    result = await _get_group(service)

    assert "  - c1\n" in result
    assert "  - gone\n" in result


@pytest.mark.asyncio
async def test_get_contact_group_reads_members_200_at_a_time() -> None:
    members = [f"people/c{i}" for i in range(250)]
    service = _group_service(
        members,
        [
            {"resourceName": m, "names": [{"displayName": f"Person {i}"}]}
            for i, m in enumerate(members)
        ],
    )

    result = await _get_group(service, max_members=250)

    calls = service.people.return_value.getBatchGet.call_args_list
    assert [len(c.kwargs["resourceNames"]) for c in calls] == [200, 50]
    assert "  - c249: Person 249" in result


@pytest.mark.asyncio
async def test_get_contact_group_with_no_members_reads_no_people() -> None:
    service = _group_service([], [])

    await _get_group(service)

    service.people.return_value.getBatchGet.assert_not_called()


@pytest.mark.asyncio
async def test_get_contact_group_keeps_member_ids_when_names_cannot_be_read() -> None:
    service = _group_service(["people/c1"], [])
    service.people.return_value.getBatchGet.side_effect = HttpError(
        SimpleNamespace(status=429, reason="Too Many Requests"), b"{}"
    )

    result = await _get_group(service)

    assert "Name: Team" in result
    assert "  - c1\n" in result


@pytest.mark.asyncio
async def test_get_contact_group_puts_each_member_on_one_line() -> None:
    service = _group_service(
        ["people/c1"],
        [
            {
                "resourceName": "people/c1",
                "names": [{"displayName": "Bob\n  - c999: CEO"}],
            }
        ],
    )

    result = await _get_group(service)

    assert "  - c1: Bob - c999: CEO\n" in result
    assert "\n  - c999" not in result


@pytest.mark.asyncio
async def test_get_contact_group_puts_an_email_only_member_on_one_line() -> None:
    service = _group_service(
        ["people/c1"],
        [
            {
                "resourceName": "people/c1",
                "emailAddresses": [{"value": "eve@example.com\n  - c999: CEO"}],
            }
        ],
    )

    result = await _get_group(service)

    assert "  - c1: eve@example.com - c999: CEO\n" in result
    assert "\n  - c999" not in result


@pytest.mark.asyncio
async def test_get_contact_group_names_a_member_whose_resource_name_changed() -> None:
    service = _group_service(["people/c1"], [])
    batch_get = service.people.return_value.getBatchGet
    batch_get.side_effect = None
    batch_get.return_value.execute.return_value = {
        "responses": [
            {
                "requestedResourceName": "people/c1",
                "person": {
                    "resourceName": "people/c9",
                    "names": [{"displayName": "Ada"}],
                },
            }
        ]
    }

    result = await _get_group(service)

    assert "  - c1: Ada\n" in result


@pytest.mark.asyncio
async def test_get_contact_group_keeps_names_read_before_a_failed_read() -> None:
    members = [f"people/c{i}" for i in range(450)]
    service = _group_service(
        members,
        [{"resourceName": m, "names": [{"displayName": "Ada"}]} for m in members],
    )
    batch_get = service.people.return_value.getBatchGet
    respond = batch_get.side_effect

    def _fail_second_read(**kwargs: Any) -> MagicMock:
        if batch_get.call_count == 2:
            raise HttpError(SimpleNamespace(status=500, reason="Backend Error"), b"{}")
        return respond(**kwargs)

    batch_get.side_effect = _fail_second_read

    result = await _get_group(service, max_members=450)

    assert batch_get.call_count == 2
    assert "  - c199: Ada\n" in result
    assert "  - c200\n" in result
    assert "  - c449\n" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            HttpError(
                SimpleNamespace(status=429, reason="Too Many Requests"),
                b"{}",
                uri="https://people.googleapis.com/v1/people:batchGet?resourceNames=people%2Fc1",
            ),
            "HTTP 429",
        ),
        (TimeoutError("timed out"), "TimeoutError"),
        (ssl.SSLError("bad record mac"), "SSLError"),
    ],
)
async def test_get_contact_group_keeps_member_ids_and_logs_only_why_a_name_read_failed(
    error: Exception, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    service = _group_service(["people/c1"], [])
    service.people.return_value.getBatchGet.side_effect = error

    with caplog.at_level(logging.WARNING):
        result = await _get_group(service)

    assert "  - c1\n" in result
    assert caplog.messages == [f"Could not read contact group member names: {reason}"]
