"""send_message with local files attached, through the registered tool's decorators."""

import threading
from unittest.mock import DEFAULT, AsyncMock, Mock

import fastmcp
import pytest
from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError
from googleapiclient.http import _StreamSlice
from httplib2 import Response

import auth.service_decorator as service_decorator
from core.server import server
from core.utils import UserInputError
from gchat.chat_helpers import _CHAT_UPLOAD_CHUNK_BYTES
from gchat.chat_tools import send_message


@pytest.fixture
def chat_service(monkeypatch):
    """Inject a fake API service while retaining auth and HTTP error wrappers."""
    service = Mock()
    monkeypatch.setattr(service_decorator, "_user_email_is_managed", lambda: False)
    monkeypatch.setattr(
        service_decorator,
        "_get_auth_context",
        AsyncMock(return_value=(None, None, None)),
    )
    monkeypatch.setattr(service_decorator, "_detect_oauth_version", lambda *args: False)
    monkeypatch.setattr(
        service_decorator,
        "_authenticate_service",
        AsyncMock(return_value=(service, "test@example.com")),
    )
    return service


@pytest.fixture
def allowed_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(tmp_path))
    monkeypatch.delenv("WORKSPACE_MCP_MAX_FILE_BYTES", raising=False)
    return tmp_path


async def _send(**kwargs):
    public_fn = getattr(send_message, "fn", send_message)
    if "create_space_name" not in kwargs:
        kwargs["space_id"] = "spaces/S"
    return await public_fn(
        user_google_email="test@example.com",
        message_text="see attached",
        **kwargs,
    )


def _uploads(service):
    return service.media.return_value.upload


def _messages(service):
    return service.spaces.return_value.messages.return_value


@pytest.mark.asyncio
async def test_send_message_advertises_attachment_paths():
    tool = await server.get_tool("send_message")
    assert "attachment_paths" in tool.parameters["properties"]


@pytest.mark.asyncio
async def test_files_are_uploaded_and_attached_in_order(chat_service, allowed_dir):
    first = allowed_dir / "chart.png"
    first.write_bytes(b"\x89PNG fake")
    second = allowed_dir / "notes.txt"
    second.write_bytes(b"plain text")
    _uploads(chat_service).return_value.execute.side_effect = [
        {"attachmentDataRef": {"resourceName": "ref-1"}},
        {"attachmentDataRef": {"resourceName": "ref-2"}},
    ]
    _messages(chat_service).create.return_value.execute.return_value = {
        "name": "spaces/S/messages/NEW",
        "createTime": "2025-01-01T00:00:00Z",
        "attachment": [{"contentName": "chart.png"}, {"contentName": "notes.txt"}],
    }

    result = await _send(
        thread_name="spaces/S/threads/T",
        attachment_paths=[str(first), str(second)],
    )

    calls = _uploads(chat_service).call_args_list
    assert [c.kwargs["parent"] for c in calls] == ["spaces/S", "spaces/S"]
    assert [c.kwargs["body"] for c in calls] == [
        {"filename": "chart.png"},
        {"filename": "notes.txt"},
    ]
    assert [c.kwargs["media_body"].mimetype() for c in calls] == [
        "image/png",
        "text/plain",
    ]
    _messages(chat_service).create.assert_called_once_with(
        parent="spaces/S",
        body={
            "text": "see attached",
            "thread": {"name": "spaces/S/threads/T"},
            "attachment": [
                {"attachmentDataRef": {"resourceName": "ref-1"}},
                {"attachmentDataRef": {"resourceName": "ref-2"}},
            ],
        },
        messageReplyOption="REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD",
    )
    assert "Attachments: 2 (chart.png, notes.txt)" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [[], None])
async def test_no_attachments_sends_plain_message(chat_service, allowed_dir, empty):
    _messages(chat_service).create.return_value.execute.return_value = {
        "name": "spaces/S/messages/NEW"
    }

    result = await _send(attachment_paths=empty)

    chat_service.media.assert_not_called()
    _messages(chat_service).create.assert_called_once_with(
        parent="spaces/S", body={"text": "see attached"}
    )
    assert "Attachments" not in result


@pytest.mark.asyncio
async def test_path_outside_allowed_dirs_uploads_nothing(
    chat_service, allowed_dir, tmp_path_factory
):
    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_text("not for chat")

    with pytest.raises(UserInputError, match=r"attachment_paths\[0\]"):
        await _send(attachment_paths=[str(outside)])

    chat_service.media.assert_not_called()
    _messages(chat_service).create.assert_not_called()


@pytest.mark.asyncio
async def test_one_bad_path_uploads_none_of_the_files(chat_service, allowed_dir):
    good = allowed_dir / "good.png"
    good.write_bytes(b"png")

    with pytest.raises(UserInputError, match=r"attachment_paths\[1\]"):
        await _send(attachment_paths=[str(good), str(allowed_dir / "missing.png")])

    chat_service.media.assert_not_called()
    _messages(chat_service).create.assert_not_called()


@pytest.mark.asyncio
async def test_directory_is_refused(chat_service, allowed_dir):
    (allowed_dir / "folder").mkdir()

    with pytest.raises(UserInputError, match="not a regular file"):
        await _send(attachment_paths=[str(allowed_dir / "folder")])

    chat_service.media.assert_not_called()


@pytest.mark.asyncio
async def test_file_over_the_server_cap_is_refused(
    chat_service, allowed_dir, monkeypatch
):
    monkeypatch.setenv("WORKSPACE_MCP_MAX_FILE_BYTES", "4")
    big = allowed_dir / "big.bin"
    big.write_bytes(b"12345")

    with pytest.raises(UserInputError, match="larger than 4 bytes"):
        await _send(attachment_paths=[str(big)])

    chat_service.media.assert_not_called()


@pytest.mark.asyncio
async def test_attachments_cannot_be_added_by_an_edit(chat_service, allowed_dir):
    image = allowed_dir / "image.png"
    image.write_bytes(b"png")

    with pytest.raises(UserInputError, match="attachment_paths cannot be combined"):
        await _send(message_name="spaces/S/messages/M", attachment_paths=[str(image)])

    chat_service.media.assert_not_called()
    _messages(chat_service).patch.assert_not_called()


@pytest.mark.asyncio
async def test_files_are_streamed_from_a_worker_thread(chat_service, allowed_dir):
    image = allowed_dir / "image.png"
    image.write_bytes(b"png")
    upload_threads = []

    def record_thread(**kwargs):
        upload_threads.append(threading.get_ident())
        return DEFAULT

    _uploads(chat_service).side_effect = record_thread
    _uploads(chat_service).return_value.execute.return_value = {
        "attachmentDataRef": {"resourceName": "ref-1"}
    }
    _messages(chat_service).create.return_value.execute.return_value = {
        "name": "spaces/S/messages/NEW"
    }

    await _send(attachment_paths=[str(image)])

    media = _uploads(chat_service).call_args.kwargs["media_body"]
    assert media.resumable() is True
    assert media.chunksize() == _CHAT_UPLOAD_CHUNK_BYTES
    assert upload_threads and threading.get_ident() not in upload_threads


@pytest.mark.asyncio
async def test_whitespace_in_a_path_is_kept(chat_service, allowed_dir):
    (allowed_dir / "report").write_bytes(b"without the space")
    (allowed_dir / "report ").write_bytes(b"with the space")
    _uploads(chat_service).return_value.execute.return_value = {
        "attachmentDataRef": {"resourceName": "ref-1"}
    }
    _messages(chat_service).create.return_value.execute.return_value = {
        "name": "spaces/S/messages/NEW"
    }

    await _send(attachment_paths=[str(allowed_dir / "report ")])

    assert _uploads(chat_service).call_args.kwargs["body"] == {"filename": "report "}


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   "])
async def test_blank_path_is_refused(chat_service, allowed_dir, blank):
    with pytest.raises(UserInputError, match=r"attachment_paths\[0\] is empty"):
        await _send(attachment_paths=[blank])

    chat_service.media.assert_not_called()


def _read_like_the_client(media):
    """Read one chunk the two ways googleapiclient's resumable upload does."""
    return (
        _StreamSlice(media.stream(), 0, media.chunksize()).read(),
        media.getbytes(0, media.chunksize()),
    )


@pytest.mark.asyncio
async def test_bytes_added_after_the_check_are_not_sent(chat_service, allowed_dir):
    log = allowed_dir / "growing.log"
    log.write_bytes(b"data")
    seen = []

    def grow_then_read(**kwargs):
        with open(log, "ab") as handle:
            handle.write(b"MORE")
        media = kwargs["media_body"]
        seen.append((media.size(), *_read_like_the_client(media)))
        return DEFAULT

    _uploads(chat_service).side_effect = grow_then_read
    _uploads(chat_service).return_value.execute.return_value = {
        "attachmentDataRef": {"resourceName": "ref-1"}
    }
    _messages(chat_service).create.return_value.execute.return_value = {
        "name": "spaces/S/messages/NEW"
    }

    await _send(attachment_paths=[str(log)])

    assert seen == [(4, b"data", b"data")]


@pytest.mark.asyncio
async def test_a_file_that_shrank_fails_instead_of_sending_short(
    chat_service, allowed_dir
):
    log = allowed_dir / "shrinking.log"
    log.write_bytes(b"data")

    def shrink_then_read(**kwargs):
        log.write_bytes(b"d")
        _StreamSlice(kwargs["media_body"].stream(), 0, 4).read()

    _uploads(chat_service).side_effect = shrink_then_read

    with pytest.raises(Exception, match="shrank"):
        await _send(attachment_paths=[str(log)])

    _messages(chat_service).create.assert_not_called()


@pytest.fixture
def new_space(chat_service):
    setup = chat_service.spaces.return_value.setup
    setup.return_value.execute.return_value = {
        "name": "spaces/NEW",
        "displayName": "Project",
    }
    return setup


@pytest.mark.asyncio
async def test_files_go_to_the_space_just_created(chat_service, new_space, allowed_dir):
    image = allowed_dir / "image.png"
    image.write_bytes(b"png")
    _uploads(chat_service).return_value.execute.return_value = {
        "attachmentDataRef": {"resourceName": "ref-1"}
    }
    _messages(chat_service).create.return_value.execute.return_value = {
        "name": "spaces/NEW/messages/M",
        "attachment": [{"contentName": "image.png"}],
    }

    result = await _send(create_space_name="Project", attachment_paths=[str(image)])

    assert _uploads(chat_service).call_args.kwargs["parent"] == "spaces/NEW"
    _messages(chat_service).create.assert_called_once_with(
        parent="spaces/NEW",
        body={
            "text": "see attached",
            "attachment": [{"attachmentDataRef": {"resourceName": "ref-1"}}],
        },
    )
    assert "Created space 'Project' (ID: spaces/NEW)" in result
    assert "Attachments: 1 (image.png)" in result


@pytest.mark.asyncio
async def test_a_bad_path_creates_no_space(chat_service, new_space, allowed_dir):
    with pytest.raises(UserInputError, match=r"attachment_paths\[0\]"):
        await _send(
            create_space_name="Project",
            attachment_paths=[str(allowed_dir / "missing.png")],
        )

    new_space.assert_not_called()
    chat_service.media.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("masked", [True, False])
@pytest.mark.parametrize(
    "error, shown_when_masked",
    [
        (
            HttpError(
                Response({"status": "500"}),
                b'{"error": {"code": 500, "message": "private detail"}}',
            ),
            "HTTP 500",
        ),
        (ConnectionError("private detail"), "network error"),
        (RuntimeError("private detail"), "unexpected error"),
    ],
    ids=["http", "network", "unexpected"],
)
async def test_a_failed_upload_names_the_space_just_created(
    chat_service,
    new_space,
    allowed_dir,
    monkeypatch,
    masked,
    error,
    shown_when_masked,
):
    monkeypatch.setattr(fastmcp.settings, "mask_error_details", masked)
    first, second = allowed_dir / "first.png", allowed_dir / "second.png"
    first.write_bytes(b"png")
    second.write_bytes(b"png")
    _uploads(chat_service).return_value.execute.side_effect = [
        {"attachmentDataRef": {"resourceName": "ref-1"}},
        error,
    ]

    with pytest.raises(ToolError) as raised:
        await _send(
            create_space_name="Project", attachment_paths=[str(first), str(second)]
        )

    message = str(raised.value)
    assert "Created space 'spaces/NEW'" in message
    assert "attachment_paths[1]" in message
    assert "Retry with space_id='spaces/NEW'" in message
    assert ("private detail" in message) is not masked
    assert (shown_when_masked in message) is masked
    _messages(chat_service).create.assert_not_called()
    media = _uploads(chat_service).call_args_list
    assert all(c.kwargs["media_body"].stream().closed for c in media)
