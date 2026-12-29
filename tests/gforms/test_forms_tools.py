"""
Unit tests for Google Forms MCP tools

Tests the batch_update_form tool with mocked API responses
"""

import json
import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response
from unittest.mock import Mock
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

# Import internal implementation functions (not decorated tool wrappers)
from gforms.forms_tools import (
    _batch_update_form_impl,
    _serialize_form_item,
    create_form,
    get_form,
    get_form_response,
    list_form_responses,
    set_publish_settings,
)


@pytest.mark.asyncio
async def test_batch_update_form_multiple_requests():
    """Test batch update with multiple requests returns formatted results"""
    mock_service = Mock()
    mock_response = {
        "replies": [
            {"createItem": {"itemId": "item001", "questionId": ["q001"]}},
            {"createItem": {"itemId": "item002", "questionId": ["q002"]}},
        ],
        "writeControl": {"requiredRevisionId": "rev123"},
    }

    mock_service.forms().batchUpdate().execute.return_value = mock_response

    requests = [
        {
            "createItem": {
                "item": {
                    "title": "What is your name?",
                    "questionItem": {
                        "question": {"textQuestion": {"paragraph": False}}
                    },
                },
                "location": {"index": 0},
            }
        },
        {
            "createItem": {
                "item": {
                    "title": "What is your email?",
                    "questionItem": {
                        "question": {"textQuestion": {"paragraph": False}}
                    },
                },
                "location": {"index": 1},
            }
        },
    ]

    result = await _batch_update_form_impl(
        service=mock_service,
        form_id="test_form_123",
        requests=requests,
    )

    assert "Batch Update Completed" in result
    assert "test_form_123" in result
    assert "Requests Applied: 2" in result
    assert "Replies Received: 2" in result
    assert "item001" in result
    assert "item002" in result


@pytest.mark.asyncio
async def test_batch_update_form_single_request():
    """Test batch update with a single request"""
    mock_service = Mock()
    mock_response = {
        "replies": [
            {"createItem": {"itemId": "item001", "questionId": ["q001"]}},
        ],
    }

    mock_service.forms().batchUpdate().execute.return_value = mock_response

    requests = [
        {
            "createItem": {
                "item": {
                    "title": "Favourite colour?",
                    "questionItem": {
                        "question": {
                            "choiceQuestion": {
                                "type": "RADIO",
                                "options": [
                                    {"value": "Red"},
                                    {"value": "Blue"},
                                ],
                            }
                        }
                    },
                },
                "location": {"index": 0},
            }
        },
    ]

    result = await _batch_update_form_impl(
        service=mock_service,
        form_id="single_form_456",
        requests=requests,
    )

    assert "single_form_456" in result
    assert "Requests Applied: 1" in result
    assert "Replies Received: 1" in result


@pytest.mark.asyncio
async def test_batch_update_form_empty_replies():
    """Test batch update when API returns no replies"""
    mock_service = Mock()
    mock_response = {
        "replies": [],
    }

    mock_service.forms().batchUpdate().execute.return_value = mock_response

    requests = [
        {
            "updateFormInfo": {
                "info": {"description": "Updated description"},
                "updateMask": "description",
            }
        },
    ]

    result = await _batch_update_form_impl(
        service=mock_service,
        form_id="info_form_789",
        requests=requests,
    )

    assert "info_form_789" in result
    assert "Requests Applied: 1" in result
    assert "Replies Received: 0" in result


@pytest.mark.asyncio
async def test_batch_update_form_no_replies_key():
    """Test batch update when API response lacks replies key"""
    mock_service = Mock()
    mock_response = {}

    mock_service.forms().batchUpdate().execute.return_value = mock_response

    requests = [
        {
            "updateSettings": {
                "settings": {"quizSettings": {"isQuiz": True}},
                "updateMask": "quizSettings.isQuiz",
            }
        },
    ]

    result = await _batch_update_form_impl(
        service=mock_service,
        form_id="quiz_form_000",
        requests=requests,
    )

    assert "quiz_form_000" in result
    assert "Requests Applied: 1" in result
    assert "Replies Received: 0" in result


@pytest.mark.asyncio
async def test_batch_update_form_url_in_response():
    """Test that the edit URL is included in the response"""
    mock_service = Mock()
    mock_response = {
        "replies": [{}],
    }

    mock_service.forms().batchUpdate().execute.return_value = mock_response

    requests = [
        {"updateFormInfo": {"info": {"title": "New Title"}, "updateMask": "title"}}
    ]

    result = await _batch_update_form_impl(
        service=mock_service,
        form_id="url_form_abc",
        requests=requests,
    )

    assert "https://docs.google.com/forms/d/url_form_abc/edit" in result


@pytest.mark.asyncio
async def test_batch_update_form_mixed_reply_types():
    """Test batch update with createItem replies containing different fields"""
    mock_service = Mock()
    mock_response = {
        "replies": [
            {"createItem": {"itemId": "item_a", "questionId": ["qa"]}},
            {},
            {"createItem": {"itemId": "item_c"}},
        ],
    }

    mock_service.forms().batchUpdate().execute.return_value = mock_response

    requests = [
        {"createItem": {"item": {"title": "Q1"}, "location": {"index": 0}}},
        {
            "updateFormInfo": {
                "info": {"description": "Desc"},
                "updateMask": "description",
            }
        },
        {"createItem": {"item": {"title": "Q2"}, "location": {"index": 1}}},
    ]

    result = await _batch_update_form_impl(
        service=mock_service,
        form_id="mixed_form_xyz",
        requests=requests,
    )

    assert "Requests Applied: 3" in result
    assert "Replies Received: 3" in result
    assert "item_a" in result
    assert "item_c" in result


def test_serialize_form_item_choice_question_includes_ids_and_options():
    """Choice question items should expose questionId/options/type metadata."""
    item = {
        "itemId": "item_123",
        "title": "Favorite color?",
        "questionItem": {
            "question": {
                "questionId": "q_123",
                "required": True,
                "choiceQuestion": {
                    "type": "RADIO",
                    "options": [{"value": "Red"}, {"value": "Blue"}],
                },
            }
        },
    }

    serialized = _serialize_form_item(item, 1)

    assert serialized["index"] == 1
    assert serialized["itemId"] == "item_123"
    assert serialized["type"] == "RADIO"
    assert serialized["questionId"] == "q_123"
    assert serialized["required"] is True
    assert serialized["options"] == [{"value": "Red"}, {"value": "Blue"}]


def test_serialize_form_item_keeps_other_option() -> None:
    """The API returns the "Other" choice as ``isOther`` with no ``value``."""
    item = {
        "itemId": "item-other",
        "title": "Favorite color?",
        "questionItem": {
            "question": {
                "choiceQuestion": {
                    "type": "RADIO",
                    "options": [{"value": "Red"}, {"isOther": True}],
                }
            }
        },
    }

    serialized = _serialize_form_item(item, 1)

    assert serialized["options"] == [{"value": "Red"}, {"isOther": True}]


def test_serialize_form_item_grid_includes_row_and_column_structure():
    """Grid question groups should expose row labels/IDs and column options."""
    item = {
        "itemId": "grid_item_1",
        "title": "Weekly chores",
        "questionGroupItem": {
            "questions": [
                {
                    "questionId": "row_q1",
                    "required": True,
                    "rowQuestion": {"title": "Laundry"},
                },
                {
                    "questionId": "row_q2",
                    "required": False,
                    "rowQuestion": {"title": "Dishes"},
                },
            ],
            "grid": {"columns": {"options": [{"value": "Never"}, {"value": "Often"}]}},
        },
    }

    serialized = _serialize_form_item(item, 2)

    assert serialized["index"] == 2
    assert serialized["type"] == "GRID"
    assert serialized["grid"]["columns"] == [{"value": "Never"}, {"value": "Often"}]
    assert serialized["grid"]["rows"] == [
        {"title": "Laundry", "questionId": "row_q1", "required": True},
        {"title": "Dishes", "questionId": "row_q2", "required": False},
    ]


@pytest.mark.parametrize(
    ("text_question", "expected_type"),
    [
        ({}, "TEXT"),
        ({"paragraph": True}, "PARAGRAPH"),
    ],
)
def test_serialize_form_item_text_question_type(
    text_question: dict[str, bool], expected_type: str
) -> None:
    """The API omits paragraph=false, so a short answer arrives as {}."""
    item = {
        "itemId": "text_item_1",
        "title": "Your name",
        "questionItem": {
            "question": {"questionId": "q_text", "textQuestion": text_question}
        },
    }

    serialized = _serialize_form_item(item, 1)

    assert serialized["type"] == expected_type


@pytest.mark.asyncio
async def test_get_form_returns_structured_item_metadata():
    """get_form should include question IDs, options, and grid structure."""
    mock_service = Mock()
    mock_service.forms().get().execute.return_value = {
        "formId": "form_1",
        "info": {"title": "Survey", "description": "Test survey"},
        "items": [
            {
                "itemId": "item_1",
                "title": "Favorite fruit?",
                "questionItem": {
                    "question": {
                        "questionId": "q_1",
                        "required": True,
                        "choiceQuestion": {
                            "type": "RADIO",
                            "options": [{"value": "Apple"}, {"value": "Banana"}],
                        },
                    }
                },
            },
            {
                "itemId": "item_2",
                "title": "Household chores",
                "questionGroupItem": {
                    "questions": [
                        {
                            "questionId": "row_1",
                            "required": True,
                            "rowQuestion": {"title": "Laundry"},
                        }
                    ],
                    "grid": {"columns": {"options": [{"value": "Never"}]}},
                },
            },
        ],
    }

    # Bypass decorators and call the core implementation directly.
    result = await get_form.__wrapped__.__wrapped__(
        mock_service, "user@example.com", "form_1"
    )

    assert "- Items (structured):" in result
    assert '"questionId": "q_1"' in result
    assert '"options": [' in result
    assert '"Apple"' in result
    assert '"type": "GRID"' in result
    assert '"columns": [' in result
    assert '"rows": [' in result


@pytest.mark.asyncio
async def test_get_form_response_lists_uploaded_files():
    """A file-upload answer names the uploaded files instead of 'No answer provided'."""
    mock_service = Mock()
    mock_service.forms().responses().get().execute.return_value = {
        "responseId": "resp_1",
        "answers": {
            "q_upload": {
                "questionId": "q_upload",
                "fileUploadAnswers": {
                    "answers": [
                        {
                            "fileId": "file_1",
                            "fileName": "receipt.pdf",
                            "mimeType": "application/pdf",
                        },
                        {
                            "fileId": "file_2",
                            "fileName": "invoice.pdf",
                            "mimeType": "application/pdf",
                        },
                    ]
                },
            }
        },
    }

    result = await get_form_response.__wrapped__.__wrapped__(
        mock_service, "user@example.com", "form_1", "resp_1"
    )

    assert (
        "Question ID q_upload: receipt.pdf (file ID: file_1), "
        "invoice.pdf (file ID: file_2)" in result
    )
    assert "No answer provided" not in result


@pytest.mark.asyncio
async def test_get_form_response_includes_respondent_and_grades() -> None:
    """Quiz responses show the respondent, total score and each answer's grade."""
    mock_service = Mock()
    mock_service.forms().responses().get().execute.return_value = {
        "responseId": "resp_1",
        "respondentEmail": "student@example.com",
        "totalScore": 3,
        "answers": {
            "q_right": {
                "questionId": "q_right",
                "textAnswers": {"answers": [{"value": "Paris"}]},
                "grade": {"score": 3, "correct": True},
            },
            # The API leaves out a false `correct` and a zero `score`.
            "q_wrong": {
                "questionId": "q_wrong",
                "textAnswers": {"answers": [{"value": "Lyon"}]},
                "grade": {},
            },
        },
    }

    result = await get_form_response.__wrapped__.__wrapped__(
        mock_service, "user@example.com", "form_1", "resp_1"
    )

    assert "- Respondent: student@example.com" in result
    assert "- Total Score: 3" in result
    assert "Question ID q_right: Paris (score 3, correct)" in result
    assert "Question ID q_wrong: Lyon (score 0)" in result


@pytest.mark.asyncio
async def test_get_form_response_shows_zero_total_and_feedback() -> None:
    """A quiz scored zero still shows its total, and answer feedback is kept."""
    mock_service = Mock()
    mock_service.forms().responses().get().execute.return_value = {
        "responseId": "resp_1",
        "answers": {
            "q_wrong": {
                "questionId": "q_wrong",
                "textAnswers": {"answers": [{"value": "Lyon"}]},
                "grade": {"feedback": {"text": "See chapter 3"}},
            }
        },
    }

    result = await get_form_response.__wrapped__.__wrapped__(
        mock_service, "user@example.com", "form_1", "resp_1"
    )

    assert "- Total Score: 0" in result
    assert "Question ID q_wrong: Lyon (score 0, feedback: See chapter 3)" in result


@pytest.mark.asyncio
async def test_get_form_response_without_quiz_or_email_is_unchanged() -> None:
    """A plain form response prints no respondent, score or grade lines."""
    mock_service = Mock()
    mock_service.forms().responses().get().execute.return_value = {
        "responseId": "resp_1",
        "answers": {
            "q1": {
                "questionId": "q1",
                "textAnswers": {"answers": [{"value": "Blue"}]},
            }
        },
    }

    result = await get_form_response.__wrapped__.__wrapped__(
        mock_service, "user@example.com", "form_1", "resp_1"
    )

    assert result == (
        "Form Response Details for user@example.com:\n"
        "- Form ID: form_1\n"
        "- Response ID: resp_1\n"
        "- Created: Unknown\n"
        "- Last Submitted: Unknown\n"
        "- Answers:\n"
        "  Question ID q1: Blue"
    )


@pytest.mark.asyncio
async def test_list_form_responses_includes_respondent_and_score() -> None:
    """Each listed response shows its respondent and total score when present."""
    mock_service = Mock()
    mock_service.forms().responses().list().execute.return_value = {
        "responses": [
            {
                "responseId": "resp_1",
                "respondentEmail": "student@example.com",
                "totalScore": 3,
                "answers": {"q1": {}},
            },
            {"responseId": "resp_2", "answers": {"q1": {}}},
            {"responseId": "resp_3", "answers": {"q1": {"grade": {}}}},
        ]
    }

    result = await list_form_responses.__wrapped__.__wrapped__(
        mock_service, "user@example.com", "form_1"
    )

    lines = result.splitlines()
    first = next(line for line in lines if "resp_1" in line)
    second = next(line for line in lines if "resp_2" in line)
    assert "| Respondent: student@example.com" in first
    assert "| Score: 3" in first
    assert "Respondent" not in second
    assert "Score" not in second
    third = next(line for line in lines if "resp_3" in line)
    assert "| Score: 0" in third


@pytest.mark.asyncio
async def test_set_publish_settings_builds_publish_state_body():
    """set_publish_settings should send publishSettings.publishState with an updateMask."""
    mock_service = Mock()
    mock_service.forms().setPublishSettings().execute.return_value = {}

    result = await set_publish_settings.__wrapped__.__wrapped__(
        mock_service,
        "user@example.com",
        "form_123",
        is_published=True,
        is_accepting_responses=False,
    )

    _, kwargs = mock_service.forms().setPublishSettings.call_args
    assert kwargs["formId"] == "form_123"
    assert kwargs["body"] == {
        "publishSettings": {
            "publishState": {
                "isPublished": True,
                "isAcceptingResponses": False,
            }
        },
        "updateMask": "publishState",
    }
    assert "Published: True" in result
    assert "Accepting responses: False" in result
    assert "form_123" in result


@pytest.mark.asyncio
async def test_set_publish_settings_defaults_publish_and_accept():
    """Defaults should publish the form and accept responses."""
    mock_service = Mock()
    mock_service.forms().setPublishSettings().execute.return_value = {}

    await set_publish_settings.__wrapped__.__wrapped__(
        mock_service, "user@example.com", "form_abc"
    )

    _, kwargs = mock_service.forms().setPublishSettings.call_args
    assert kwargs["body"]["publishSettings"]["publishState"] == {
        "isPublished": True,
        "isAcceptingResponses": True,
    }


@pytest.mark.asyncio
async def test_create_form_uses_document_title_and_batches_description():
    """create_form should send camelCase documentTitle on create and apply description via batchUpdate."""
    mock_service = Mock()
    mock_service.forms().create().execute.return_value = {
        "formId": "form_456",
        "info": {"title": "Feedback Form", "documentTitle": "Browser Tab Title"},
        "responderUri": "https://docs.google.com/forms/d/form_456/viewform",
    }
    mock_service.forms().batchUpdate().execute.return_value = {"replies": [{}]}

    result = await create_form.__wrapped__.__wrapped__(
        mock_service,
        "user@example.com",
        "Feedback Form",
        description="Please share your thoughts",
        document_title="Browser Tab Title",
    )

    _, create_kwargs = mock_service.forms().create.call_args
    assert create_kwargs["body"] == {
        "info": {
            "title": "Feedback Form",
            "documentTitle": "Browser Tab Title",
        }
    }

    _, batch_kwargs = mock_service.forms().batchUpdate.call_args
    assert batch_kwargs == {
        "formId": "form_456",
        "body": {
            "requests": [
                {
                    "updateFormInfo": {
                        "info": {"description": "Please share your thoughts"},
                        "updateMask": "description",
                    }
                }
            ]
        },
    }
    assert "Successfully created form 'Feedback Form'" in result
    assert "form_456" in result


@pytest.mark.asyncio
async def test_create_form_without_description_skips_batch_update():
    """create_form should not call batchUpdate when description is omitted."""
    mock_service = Mock()
    mock_service.forms().create().execute.return_value = {
        "formId": "form_789",
        "info": {"title": "Title Only"},
    }

    await create_form.__wrapped__.__wrapped__(
        mock_service,
        "user@example.com",
        "Title Only",
    )

    _, create_kwargs = mock_service.forms().create.call_args
    assert create_kwargs["body"] == {"info": {"title": "Title Only"}}
    mock_service.forms().batchUpdate.assert_not_called()


@pytest.mark.asyncio
async def test_create_form_description_failure_returns_created_form_id():
    """A failed description update must still report the created form's ID."""
    mock_service = Mock()
    mock_service.forms().create().execute.return_value = {
        "formId": "form_999",
        "info": {"title": "Partial"},
    }
    mock_service.forms().batchUpdate().execute.side_effect = HttpError(
        Response({"status": "500"}), b"backend error"
    )

    result = await create_form.__wrapped__.__wrapped__(
        mock_service,
        "user@example.com",
        "Partial",
        description="Will fail",
    )

    mock_service.forms().create().execute.assert_called_once()
    assert "Successfully created form 'Partial'" in result
    assert "Form ID: form_999" in result
    assert "description was not applied" in result
    assert "batch_update_form on form ID form_999" in result


@pytest.mark.asyncio
async def test_get_form_structured_index_matches_location_index() -> None:
    """The structured index must be usable as-is in deleteItem/moveItem."""
    mock_service = Mock()
    mock_service.forms().get().execute.return_value = {
        "items": [
            {"itemId": "first", "textItem": {}},
            {"itemId": "second", "title": "B", "textItem": {}},
        ]
    }

    result = await get_form.__wrapped__.__wrapped__(
        mock_service, "user@example.com", "form123"
    )

    items = json.loads(result.split("- Items (structured):\n", 1)[1])
    assert [(item["itemId"], item["index"]) for item in items] == [
        ("first", 0),
        ("second", 1),
    ]
    # The human-readable list and the untitled fallback stay one-based.
    assert "  1. Question 1 [TEXT_ITEM]" in result
    assert "  2. B [TEXT_ITEM]" in result
