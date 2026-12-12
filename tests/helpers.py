"""Shared test helpers."""

import io
import warnings

import auth.service_decorator as service_decorator


def _make_minimal_pdf(text: str = "Hello World") -> bytes:
    """Build a tiny valid PDF with one page containing *text* using pypdf."""
    from pypdf import PdfWriter
    from pypdf.generic import (
        DictionaryObject,
        DecodedStreamObject,
        NameObject,
    )

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)

    page = writer.pages[0]
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 10 50 Td ({text}) Tj ET".encode())

    font_dict = DictionaryObject()
    font_dict[NameObject("/Type")] = NameObject("/Font")
    font_dict[NameObject("/Subtype")] = NameObject("/Type1")
    font_dict[NameObject("/BaseFont")] = NameObject("/Helvetica")

    font_res = DictionaryObject()
    font_res[NameObject("/F1")] = font_dict

    resources = DictionaryObject()
    resources[NameObject("/Font")] = font_res

    add_object = getattr(writer, "add_object", None)
    if add_object is None:
        warnings.warn(
            "PdfWriter.add_object() is unavailable; falling back to private "
            "PdfWriter._add_object() in test helper.",
            stacklevel=2,
        )
        add_object = writer._add_object

    page[NameObject("/Resources")] = resources
    page[NameObject("/Contents")] = add_object(stream)

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def authenticate_with(monkeypatch, service, email: str = "user@example.com") -> None:
    """Make every @require_google_service call get ``service`` for ``email``.

    The real decorators stay in place; only the credential lookup is replaced.
    """

    async def _no_auth_context(_tool_name):
        return None, None, None

    async def _authenticate(*_args):
        return service, email

    monkeypatch.setattr(service_decorator, "_user_email_is_managed", lambda: False)
    monkeypatch.setattr(service_decorator, "_get_auth_context", _no_auth_context)
    monkeypatch.setattr(service_decorator, "_detect_oauth_version", lambda *_: False)
    monkeypatch.setattr(service_decorator, "_authenticate_service", _authenticate)
    monkeypatch.setattr(
        service_decorator, "_get_configured_user_google_email", lambda: email
    )
