"""
Google Contacts MCP Tools (People API)

This module provides MCP tools for interacting with Google Contacts via the People API.
"""

import asyncio
import logging
import warnings
from typing import Any, Dict, List, Literal, Optional

from googleapiclient.errors import HttpError
from mcp import Resource
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from mcp.types import ToolAnnotations

from auth.oauth_config import is_service_account_enabled
from auth.service_decorator import require_google_service
from core.server import server
from core.utils import (
    JsonDict,
    StringList,
    UserInputError,
    handle_http_errors,
    hide_local_file_args,
)
from gcontacts.contacts_helpers import (
    ALL_PERSON_FIELDS,
    DEFAULT_PERSON_FIELDS,
    OTHER_CONTACT_FIELDS,
    _combine_person_body,
    _contact_group_resource_name,
    _format_contact,
    _format_raw,
    _list_contacts,
    _manage_contact_photo,
    _merge_emails,
    _merge_names,
    _merge_nicknames,
    _merge_organizations,
    _merge_phones,
    _merge_relations,
    _merge_urls,
    _merge_user_defined,
    _parse_birthday,
    _people_resource_name,
    _raw_person_fields,
    _search_request,
)

logger = logging.getLogger(__name__)

# Detailed person fields for get operations
DETAILED_PERSON_FIELDS = (
    "names,nicknames,emailAddresses,phoneNumbers,organizations,biographies,"
    "addresses,birthdays,urls,userDefined,relations,photos,metadata,memberships"
)

# Contact group fields
CONTACT_GROUP_FIELDS = "name,groupType,memberCount,metadata"

# Cache warmup tracking
_search_cache_warmed_up: Dict[str, bool] = {}

# Known phone types supported by Google People API (custom types also allowed)
KNOWN_PHONE_TYPES = {
    "home",
    "work",
    "mobile",
    "homeFax",
    "workFax",
    "otherFax",
    "pager",
    "workMobile",
    "workPager",
    "main",
    "googleVoice",
    "other",
    "internal",
}


class PhoneInput(BaseModel):
    """Typed input for a phone entry."""

    model_config = ConfigDict(extra="forbid")

    number: Optional[str] = Field(
        default=None,
        description="Phone number value.",
    )
    value: Optional[str] = Field(
        default=None,
        description="Backward-compatible alias for the phone number value.",
    )
    type: Optional[str] = Field(
        default=None,
        description="Phone type such as mobile, work, home, or internal.",
    )


class EmailInput(BaseModel):
    """Typed input for an email entry."""

    model_config = ConfigDict(extra="forbid")

    address: Optional[str] = Field(
        default=None,
        description="Email address value.",
    )
    value: Optional[str] = Field(
        default=None,
        description="Backward-compatible alias for the email address value.",
    )
    type: Optional[str] = Field(
        default=None,
        description="Email type such as work, home, or other.",
    )


class OrganizationInput(BaseModel):
    """Typed input for an organization entry."""

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, description="Organization name.")
    title: Optional[str] = Field(default=None, description="Job title.")
    department: Optional[str] = Field(default=None, description="Department name.")
    jobDescription: Optional[str] = Field(
        default=None,
        description="Optional organization job description.",
        validation_alias=AliasChoices("jobDescription", "description"),
    )
    type: Optional[str] = Field(
        default=None,
        description="Organization type such as work or school.",
    )


class NicknameInput(BaseModel):
    """Typed input for a nickname entry."""

    model_config = ConfigDict(extra="forbid")

    value: str = Field(
        description="Nickname value. Used for bilingual contacts (e.g. Hebrew alternative form).",
    )
    type: Optional[str] = Field(
        default=None,
        description="Nickname type such as default, alternate_name, maiden_name, initials, or other.",
    )


class UrlInput(BaseModel):
    """Typed input for a URL entry."""

    model_config = ConfigDict(extra="forbid")

    value: str = Field(
        description="The URL value (e.g. https://example.com).",
    )
    type: Optional[str] = Field(
        default=None,
        description="URL type such as homepage, blog, profile, work, ftp, reservations, or other. Custom values allowed.",
    )


class UserDefinedInput(BaseModel):
    """Typed input for a userDefined custom field entry."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(
        description="Custom field key (e.g. 'ID', 'Hebrew Birthday', 'Account Number').",
    )
    value: str = Field(
        default="",
        description="Custom field value. May be omitted when using remove mode (only the key is needed).",
    )


class RelationInput(BaseModel):
    """Typed input for a relation entry (spouse, parent, child, etc.)."""

    model_config = ConfigDict(extra="forbid")

    person: str = Field(
        description="The related person's name (matched against contact names by Google Assistant).",
    )
    type: Optional[str] = Field(
        default=None,
        description="Relation type: spouse, child, parent, father, mother, sister, brother, friend, manager, assistant, partner, sibling, domesticPartner, or custom.",
    )


class ContactInput(BaseModel):
    """Typed batch-create input for a contact."""

    model_config = ConfigDict(extra="forbid")

    given_name: Optional[str] = None
    family_name: Optional[str] = None
    phones: Optional[List[PhoneInput]] = None
    emails: Optional[List[EmailInput]] = None
    organizations: Optional[List[OrganizationInput]] = None
    nicknames: Optional[List[NicknameInput]] = None
    urls: Optional[List[UrlInput]] = None
    user_defined: Optional[List[UserDefinedInput]] = None
    relations: Optional[List[RelationInput]] = None
    notes: Optional[str] = None
    address: Optional[str] = None
    birthday: Optional[str] = Field(
        default=None,
        description="Birthday as 'YYYY-MM-DD', 'MM-DD' (no year), or 'clear'/'' to remove.",
    )
    phone: Optional[str] = None
    email: Optional[str] = None
    organization: Optional[str] = None
    job_title: Optional[str] = None


class ContactUpdateInput(ContactInput):
    """Typed batch-update input for a contact."""

    contact_id: str = Field(
        description='Contact ID like "c123" or full resource name like "people/c123".'
    )


def _coerce_phone_input(phone: Any) -> PhoneInput:
    if isinstance(phone, PhoneInput):
        return phone
    if isinstance(phone, dict):
        phone = dict(phone)
        if not phone.get("type") and phone.get("label"):
            phone["type"] = phone["label"]
        phone.pop("label", None)
    return PhoneInput.model_validate(phone)


def _coerce_email_input(email: Any) -> EmailInput:
    if isinstance(email, EmailInput):
        return email
    if isinstance(email, dict):
        email = dict(email)
        if not email.get("type") and email.get("label"):
            email["type"] = email["label"]
        email.pop("label", None)
    return EmailInput.model_validate(email)


def _coerce_organization_input(org: Any) -> OrganizationInput:
    if isinstance(org, OrganizationInput):
        return org
    return OrganizationInput.model_validate(org)


def _coerce_nickname_input(nickname: Any) -> NicknameInput:
    if isinstance(nickname, NicknameInput):
        return nickname
    if isinstance(nickname, str):
        return NicknameInput(value=nickname)
    return NicknameInput.model_validate(nickname)


def _coerce_url_input(url: Any) -> UrlInput:
    if isinstance(url, UrlInput):
        return url
    if isinstance(url, str):
        return UrlInput(value=url)
    return UrlInput.model_validate(url)


def _coerce_user_defined_input(entry: Any) -> UserDefinedInput:
    if isinstance(entry, UserDefinedInput):
        return entry
    return UserDefinedInput.model_validate(entry)


def _coerce_relation_input(relation: Any) -> RelationInput:
    if isinstance(relation, RelationInput):
        return relation
    if isinstance(relation, str):
        return RelationInput(person=relation)
    return RelationInput.model_validate(relation)


def _coerce_contact_input(contact: Any) -> ContactInput:
    if isinstance(contact, ContactInput):
        return contact
    return ContactInput.model_validate(contact)


def _coerce_contact_update_input(update: Any) -> ContactUpdateInput:
    if isinstance(update, ContactUpdateInput):
        return update
    return ContactUpdateInput.model_validate(update)


def _build_person_body(
    given_name: Optional[str] = None,
    family_name: Optional[str] = None,
    # New multi-value params
    phones: Optional[List[PhoneInput]] = None,
    emails: Optional[List[EmailInput]] = None,
    organizations: Optional[List[OrganizationInput]] = None,
    nicknames: Optional[List[NicknameInput]] = None,
    urls: Optional[List[UrlInput]] = None,
    user_defined: Optional[List[UserDefinedInput]] = None,
    relations: Optional[List[RelationInput]] = None,
    notes: Optional[str] = None,
    address: Optional[str] = None,
    birthday: Optional[str] = None,
    # Deprecated single-value aliases
    email: Optional[str] = None,
    phone: Optional[str] = None,
    organization: Optional[str] = None,
    job_title: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build a Person resource body for create/update operations.

    Accepts both new list-based params (phones, emails, organizations) and
    deprecated single-value aliases (phone, email, organization, job_title).

    Args:
        given_name: First name.
        family_name: Last name.
        phones: List of PhoneInput items {number, value?, type?}.
            Supported types: mobile, work, home, main, workMobile, internal, other, etc.
            Use type="internal" for PBX/ATS short numbers (e.g. 250, 301).
        emails: List of EmailInput items {address, value?, type?}.
        organizations: List of OrganizationInput items {name?, title?, department?, jobDescription?, type?}.
        notes: Additional notes/biography.
        address: Street address, replacing any existing addresses. "" clears them.
        birthday: Birthday as 'YYYY-MM-DD', 'MM-DD' (no year), or 'clear'/'' to remove.
        email: [DEPRECATED] Single email address. Use emails instead.
        phone: [DEPRECATED] Single phone number. Use phones instead.
        organization: [DEPRECATED] Company/organization name. Use organizations instead.
        job_title: [DEPRECATED] Job title. Use organizations instead.

    Returns:
        Person resource body dictionary.
    """
    body: Dict[str, Any] = {}

    if phones is not None:
        phones = [_coerce_phone_input(phone) for phone in phones]
    if emails is not None:
        emails = [_coerce_email_input(email_entry) for email_entry in emails]
    if organizations is not None:
        organizations = [_coerce_organization_input(org) for org in organizations]
    if nicknames is not None:
        nicknames = [_coerce_nickname_input(n) for n in nicknames]
    if urls is not None:
        urls = [_coerce_url_input(u) for u in urls]
    if user_defined is not None:
        user_defined = [_coerce_user_defined_input(ud) for ud in user_defined]
    if relations is not None:
        relations = [_coerce_relation_input(r) for r in relations]

    name = {
        key: value
        for key, value in (("givenName", given_name), ("familyName", family_name))
        if value is not None
    }
    if name:
        body["names"] = [name]

    # --- Emails ---
    if emails is not None and email is not None:
        warnings.warn(
            "Parameter 'email' ignored because 'emails' was provided",
            DeprecationWarning,
            stacklevel=3,
        )
    if emails is None and email is not None:
        warnings.warn(
            "Parameter 'email' is deprecated. Use 'emails=[{\"address\": ..., \"type\": ...}]' instead.",
            DeprecationWarning,
            stacklevel=3,
        )
        emails = [EmailInput(address=email, type="other")]

    if emails is not None:
        email_entries = []
        for e in emails:
            entry: Dict[str, Any] = {"value": e.address or e.value or ""}
            if e.type:
                entry["type"] = e.type
            if entry["value"]:
                email_entries.append(entry)
        body["emailAddresses"] = email_entries

    # --- Phones ---
    if phones is not None and phone is not None:
        warnings.warn(
            "Parameter 'phone' ignored because 'phones' was provided",
            DeprecationWarning,
            stacklevel=3,
        )
    if phones is None and phone is not None:
        warnings.warn(
            "Parameter 'phone' is deprecated. Use 'phones=[{\"number\": ..., \"type\": ...}]' instead.",
            DeprecationWarning,
            stacklevel=3,
        )
        phones = [PhoneInput(number=phone, type="mobile")]

    if phones is not None:
        phone_entries = []
        for p in phones:
            number = p.number or p.value or ""
            if not number:
                continue
            entry = {"value": number}
            if p.type:
                entry["type"] = p.type
            phone_entries.append(entry)
        body["phoneNumbers"] = phone_entries

    # --- Organizations ---
    if organizations is not None and (
        organization is not None or job_title is not None
    ):
        ignored_params = []
        if organization is not None:
            ignored_params.append("'organization'")
        if job_title is not None:
            ignored_params.append("'job_title'")
        ignored = " and ".join(ignored_params)
        parameter_label = "Parameter" if len(ignored_params) == 1 else "Parameters"
        warnings.warn(
            f"{parameter_label} {ignored} ignored because 'organizations' was provided",
            DeprecationWarning,
            stacklevel=3,
        )
    if organizations is None and (organization is not None or job_title is not None):
        if organization is not None:
            warnings.warn(
                "Parameter 'organization' is deprecated. Use 'organizations=[{\"name\": ..., \"type\": ...}]' instead.",
                DeprecationWarning,
                stacklevel=3,
            )
        if job_title is not None:
            warnings.warn(
                "Parameter 'job_title' is deprecated. Use 'organizations=[{\"title\": ...}]' instead.",
                DeprecationWarning,
                stacklevel=3,
            )
        organizations = [OrganizationInput(name=organization, title=job_title)]

    if organizations is not None:
        org_entries = []
        for org in organizations:
            entry = {}
            if org.name:
                entry["name"] = org.name
            if org.title:
                entry["title"] = org.title
            if org.department:
                entry["department"] = org.department
            if org.jobDescription:
                entry["jobDescription"] = org.jobDescription
            if org.type:
                entry["type"] = org.type
            if entry:
                org_entries.append(entry)
        body["organizations"] = org_entries

    # --- Nicknames ---
    if nicknames is not None:
        nickname_entries = []
        for n in nicknames:
            value = (n.value or "").strip()
            if not value:
                continue
            entry: Dict[str, Any] = {"value": value}
            if n.type:
                entry["type"] = n.type
            nickname_entries.append(entry)
        body["nicknames"] = nickname_entries

    # --- URLs ---
    if urls is not None:
        url_entries = []
        for u in urls:
            value = (u.value or "").strip()
            if not value:
                continue
            entry = {"value": value}
            if u.type:
                entry["type"] = u.type
            url_entries.append(entry)
        body["urls"] = url_entries

    # --- User Defined custom fields ---
    if user_defined is not None:
        ud_entries = []
        for ud in user_defined:
            key = (ud.key or "").strip()
            value = (ud.value or "").strip()
            if not key:
                continue
            entry: Dict[str, str] = {"key": key}
            if value:
                entry["value"] = value
            ud_entries.append(entry)
        body["userDefined"] = ud_entries

    # --- Relations ---
    if relations is not None:
        relation_entries = []
        for r in relations:
            person = (r.person or "").strip()
            if not person:
                continue
            entry = {"person": person}
            if r.type:
                entry["type"] = r.type
            relation_entries.append(entry)
        body["relations"] = relation_entries

    # notes=None → no change. notes="" → explicit clear (empty biographies).
    # notes="text" → write that text.
    if notes is not None:
        if notes:
            body["biographies"] = [{"value": notes, "contentType": "TEXT_PLAIN"}]
        else:
            body["biographies"] = []

    # Same convention as notes: None → no change, "" → explicit clear.
    if address is not None:
        body["addresses"] = [{"formattedValue": address}] if address else []

    if birthday is not None:
        if birthday.strip().lower() in ("clear", ""):
            body["birthdays"] = []
        else:
            body["birthdays"] = [_parse_birthday(birthday)]

    return body


async def _warmup_search_cache(
    service: Resource, user_google_email: str, source: str
) -> None:
    """Send the empty-query search the People API needs before a source's first search."""
    global _search_cache_warmed_up

    cache_key = f"{source}:{user_google_email}"
    if _search_cache_warmed_up.get(cache_key):
        return

    try:
        logger.debug(f"[contacts] Warming up search cache for {user_google_email}")
        request = _search_request(
            service, source, query="", readMask="names", pageSize=1
        )
        await asyncio.to_thread(request.execute)
        _search_cache_warmed_up[cache_key] = True
        logger.debug(f"[contacts] Search cache warmed up for {user_google_email}")
    except HttpError as e:
        # Warmup failure is non-fatal, search may still work
        logger.warning(f"[contacts] Search cache warmup failed: {e}")


# =============================================================================
# Core Tier Tools
# =============================================================================


@server.tool(
    title="List Contacts",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@require_google_service("people", "contacts_read")
@handle_http_errors("list_contacts", is_read_only=True, service_type="people")
async def list_contacts(
    service: Resource,
    user_google_email: str,
    page_size: int = 100,
    page_token: Optional[str] = None,
    sort_order: Optional[str] = None,
    request_sync_token: bool = False,
    sync_token: Optional[str] = None,
) -> str:
    """
    List contacts for the authenticated user, optionally as a full or incremental sync.

    Args:
        user_google_email (str): The user's Google email address. Required.
        page_size (int): Maximum number of contacts to return (default: 100, max: 1000).
        page_token (Optional[str]): Token for pagination. Keep all other arguments unchanged when following it.
        sort_order (Optional[str]): Sort order: "LAST_MODIFIED_ASCENDING", "LAST_MODIFIED_DESCENDING", "FIRST_NAME_ASCENDING", or "LAST_NAME_ASCENDING". Not supported when syncing.
        request_sync_token (bool): Start a full sync. The last page returns a sync token.
        sync_token (Optional[str]): List only changes since the sync that returned this token, marking deleted contacts. The last page returns a new sync token.

    Returns:
        str: List of contacts with their basic information.
    """
    return await _list_contacts(
        service,
        user_google_email,
        page_size,
        page_token,
        sort_order,
        request_sync_token,
        sync_token,
    )


@server.tool(
    title="Get Contact",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@require_google_service("people", "contacts_read")
@handle_http_errors("get_contact", service_type="people")
async def get_contact(
    service: Resource,
    user_google_email: str,
    contact_id: str,
    raw: bool = False,
) -> str:
    """
    Get detailed information about a specific contact.

    Args:
        user_google_email (str): The user's Google email address. Required.
        contact_id (str): The contact ID (e.g., "c1234567890" or full resource name "people/c1234567890").
        raw (bool): Return the People API person JSON with every field (phonetic names, events, external IDs, metadata and the rest) instead of the text summary. Its writable fields can be edited and passed back as manage_contact's person.

    Returns:
        str: Detailed contact information.
    """
    resource_name = _people_resource_name(contact_id)

    logger.info(
        f"[get_contact] Invoked. Email: '{user_google_email}', Contact: {resource_name}"
    )

    person = await asyncio.to_thread(
        service.people()
        .get(
            resourceName=resource_name,
            personFields=ALL_PERSON_FIELDS if raw else DETAILED_PERSON_FIELDS,
        )
        .execute
    )

    logger.info(f"Retrieved contact {resource_name} for {user_google_email}")
    if raw:
        return _format_raw(person)

    response = f"Contact Details for {user_google_email}:\n\n"
    response += _format_contact(person, detailed=True)
    return response


@server.tool(
    title="Search Contacts",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@require_google_service("people", "contacts_read")
@handle_http_errors("search_contacts", service_type="people")
async def search_contacts(
    service: Resource,
    user_google_email: str,
    query: str,
    page_size: int = 30,
    source: Literal["saved", "other"] = "saved",
) -> str:
    """
    Search contacts by name, email, phone number, or other fields.

    Args:
        user_google_email (str): The user's Google email address. Required.
        query (str): Search query string (searches names, emails, phone numbers).
        page_size (int): Maximum number of results to return (default: 30, max: 30).
        source (str): "saved" (default) or "other" for people you've emailed but never saved (Gmail's "Other contacts").

    Returns:
        str: Matching contacts with their basic information.
    """
    logger.info(
        f"[search_contacts] Invoked. Email: '{user_google_email}', query_len={len(query)}"
    )
    logger.debug(f"[search_contacts] Query: '{query}'")

    if page_size < 1:
        raise UserInputError("page_size must be >= 1")
    page_size = min(page_size, 30)
    if source == "other" and is_service_account_enabled():
        raise UserInputError(
            "source='other' is not available in service-account mode; "
            "it needs user OAuth with the contacts.other.readonly scope."
        )

    # Warm up the search cache if needed
    await _warmup_search_cache(service, user_google_email, source)

    request = _search_request(
        service,
        source,
        query=query,
        readMask=OTHER_CONTACT_FIELDS if source == "other" else DEFAULT_PERSON_FIELDS,
        pageSize=page_size,
    )
    result = await asyncio.to_thread(request.execute)

    results = result.get("results", [])

    if not results:
        label = "other contacts" if source == "other" else "contacts"
        return f"No {label} found matching '{query}' for {user_google_email}."

    response = f"Search Results for '{query}' ({len(results)} found):\n\n"

    for item in results:
        person = item.get("person", {})
        response += _format_contact(person) + "\n\n"

    logger.info(f"Found {len(results)} contacts for {user_google_email}")
    return response


@server.tool(
    title="Manage Contact",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@hide_local_file_args("file_path")
@require_google_service("people", "contacts")
@handle_http_errors("manage_contact", service_type="people")
async def manage_contact(
    service: Resource,
    user_google_email: str,
    action: Literal["create", "update", "delete", "set_photo", "delete_photo"],
    contact_id: Optional[str] = None,
    given_name: Optional[str] = None,
    family_name: Optional[str] = None,
    # New multi-value params
    phones: Optional[List[PhoneInput]] = None,
    emails: Optional[List[EmailInput]] = None,
    organizations: Optional[List[OrganizationInput]] = None,
    nicknames: Optional[List[NicknameInput]] = None,
    urls: Optional[List[UrlInput]] = None,
    user_defined: Optional[List[UserDefinedInput]] = None,
    relations: Optional[List[RelationInput]] = None,
    notes: Optional[str] = None,
    address: Optional[str] = None,
    birthday: Optional[str] = None,
    person: Optional[JsonDict] = None,
    # Merge modes for update action
    phones_mode: Literal["merge", "replace", "remove"] = "merge",
    emails_mode: Literal["merge", "replace", "remove"] = "merge",
    organizations_mode: Literal["merge", "replace", "remove"] = "merge",
    nicknames_mode: Literal["merge", "replace", "remove"] = "merge",
    urls_mode: Literal["merge", "replace", "remove"] = "merge",
    user_defined_mode: Literal["merge", "replace", "remove"] = "merge",
    relations_mode: Literal["merge", "replace", "remove"] = "merge",
    # Deprecated single-value aliases
    phone: Optional[str] = None,
    email: Optional[str] = None,
    organization: Optional[str] = None,
    job_title: Optional[str] = None,
    photo_base64: Optional[str] = None,
    file_path: Optional[str] = None,
) -> str:
    """
    Create, update, or delete a contact, or set/remove its photo.
    Photo actions modify only the photo, not the contact's other fields.

    Args:
        user_google_email (str): The user's Google email address. Required.
        action (str): The action to perform: "create", "update", "delete", "set_photo", or "delete_photo".
        contact_id (Optional[str]): The contact ID. Required for all actions except "create".
        given_name (Optional[str]): First name (for create/update).
        family_name (Optional[str]): Last name (for create/update).
        phones (Optional[List[Dict]]): List of phone dicts {number, type?}.
            Supported types: mobile, work, home, main, workMobile, internal, other, etc.
            Use type="internal" for internal PBX/ATS short numbers (e.g. 250, 301) — stored
            as a standalone number without + prefix, displayed as "Internal: 250".
        emails (Optional[List[Dict]]): List of email dicts {address, type?}.
        organizations (Optional[List[Dict]]): List of org dicts {name?, title?, department?, jobDescription?, type?}.
        nicknames (Optional[List[Dict]]): List of nickname dicts {value, type?}.
            Useful for bilingual contacts (e.g. Hebrew/English alternative forms). Android dialer
            and WhatsApp search both index nicknames, enabling cross-script lookup.
            Supported types: default, alternate_name, maiden_name, initials, other, etc.
        urls (Optional[List[Dict]]): List of URL dicts {value, type?}.
            Supported types: homepage, blog, profile, work, ftp, reservations, other, etc.
        user_defined (Optional[List[Dict]]): List of custom field dicts {key, value}.
            Useful for structured data like account numbers, IDs, or custom dates.
        relations (Optional[List[Dict]]): List of relation dicts {person, type?}.
            Supported types: spouse, child, parent, friend, manager, assistant, etc.
        notes (Optional[str]): Additional notes (for create/update).
        address (Optional[str]): Street address, replacing any existing addresses. "" clears them (for create/update).
        birthday (Optional[str]): Birthday as 'YYYY-MM-DD', 'MM-DD' (no year), or 'clear'/'' to remove.
        person (Optional[Dict]): Writable People API person fields, in the shape get_contact(raw=True) returns:
            names (with phonetic parts), events, externalIds, imClients, genders, locations and the rest.
            Read-only fields such as photos are rejected, as is memberships (use manage_contact_group);
            resourceName, etag and metadata are ignored. Each field given replaces that field whole, e.g.
            {"names": [{"givenName": "Dana", "phoneticGivenName": "DAH-na"}]}; [] clears it. A field can't also
            be set through a named parameter. When given, the result is the raw person JSON.
        phones_mode (str): How to update phones on "update": "merge" (default), "replace", or "remove".
            merge = read-modify-write with dedup by canonicalForm/normalized value.
            replace = overwrite all phones with provided list.
            remove = delete phones matching provided numbers.
        emails_mode (str): How to update emails on "update": "merge" (default), "replace", or "remove".
        organizations_mode (str): How to update orgs on "update": "merge" (default), "replace", or "remove".
        nicknames_mode (str): How to update nicknames on "update": "merge" (default), "replace", or "remove".
        urls_mode (str): How to update urls on "update": "merge" (default), "replace", or "remove".
            merge and remove match URLs case-insensitively on scheme and host only, ignoring a trailing slash.
        user_defined_mode (str): How to update custom fields on "update": "merge" (default), "replace", or "remove".
            merge overrides value on matching key; new keys appended.
        relations_mode (str): How to update relations on "update": "merge" (default), "replace", or "remove".
        phone (Optional[str]): [DEPRECATED] Single phone number. Use phones=[{"number":..., "type":"mobile"}].
        email (Optional[str]): [DEPRECATED] Email address. Use emails=[{"address":..., "type":"other"}].
        organization (Optional[str]): [DEPRECATED] Company name. Use organizations=[{"name":...}].
        job_title (Optional[str]): [DEPRECATED] Job title. Use organizations=[{"title":...}].
        photo_base64 (Optional[str]): Raw Base64 JPEG or PNG bytes for "set_photo", without a data URL prefix. Maximum 5 MiB decoded.
        file_path (Optional[str]): Server-side JPEG or PNG path for "set_photo", instead of photo_base64. Must be under ALLOWED_FILE_DIRS. Maximum 5 MiB.

    Returns:
        str: Result of the action performed.
    """
    action = action.lower().strip()
    if action not in ("create", "update", "delete", "set_photo", "delete_photo"):
        raise UserInputError(
            f"Invalid action '{action}'. Must be 'create', 'update', 'delete', 'set_photo', or 'delete_photo'."
        )

    photo_base64 = photo_base64 or None
    file_path = file_path or None
    if action != "set_photo" and (photo_base64 is not None or file_path is not None):
        raise UserInputError("Photo inputs are only supported with action='set_photo'.")

    for mode_name, mode_val in [
        ("phones_mode", phones_mode),
        ("emails_mode", emails_mode),
        ("organizations_mode", organizations_mode),
        ("nicknames_mode", nicknames_mode),
        ("urls_mode", urls_mode),
        ("user_defined_mode", user_defined_mode),
        ("relations_mode", relations_mode),
    ]:
        if mode_val not in ("merge", "replace", "remove"):
            raise UserInputError(
                f"Invalid {mode_name} '{mode_val}'. Must be 'merge', 'replace', or 'remove'."
            )

    logger.info(
        f"[manage_contact] Invoked. Action: '{action}', Email: '{user_google_email}'"
    )

    raw = person is not None
    raw_fields = _raw_person_fields(person)
    result_fields = ALL_PERSON_FIELDS if raw else DETAILED_PERSON_FIELDS

    if action == "create":
        body = _build_person_body(
            given_name=given_name,
            family_name=family_name,
            phones=phones,
            emails=emails,
            organizations=organizations,
            nicknames=nicknames,
            urls=urls,
            user_defined=user_defined,
            relations=relations,
            notes=notes,
            address=address,
            birthday=birthday,
            phone=phone,
            email=email,
            organization=organization,
            job_title=job_title,
        )
        body = _combine_person_body(body, raw_fields)

        if not body:
            raise UserInputError(
                "At least one field (name, email, phone, etc.) must be provided."
            )

        result = await asyncio.to_thread(
            service.people()
            .createContact(body=body, personFields=result_fields)
            .execute
        )

        created_id = result.get("resourceName", "").replace("people/", "")
        logger.info(f"Created contact {created_id} for {user_google_email}")
        if raw:
            return _format_raw(result)

        response = f"Contact Created for {user_google_email}:\n\n"
        response += _format_contact(result, detailed=True)
        return response

    if not contact_id:
        raise UserInputError(f"contact_id is required for '{action}' action.")

    resource_name = _people_resource_name(contact_id)

    if action in ("set_photo", "delete_photo"):
        return await _manage_contact_photo(
            service, user_google_email, resource_name, action, photo_base64, file_path
        )

    if action == "update":
        # Build body from provided params (returns new values only)
        new_body = _build_person_body(
            given_name=given_name,
            family_name=family_name,
            phones=phones,
            emails=emails,
            organizations=organizations,
            nicknames=nicknames,
            urls=urls,
            user_defined=user_defined,
            relations=relations,
            notes=notes,
            address=address,
            birthday=birthday,
            phone=phone,
            email=email,
            organization=organization,
            job_title=job_title,
        )
        body = _combine_person_body(new_body, raw_fields)

        if not body:
            raise UserInputError(
                "At least one field (name, email, phone, etc.) must be provided."
            )

        # Retry loop for etag conflicts (412 Precondition Failed)
        max_retries = 3
        for attempt in range(max_retries):
            # Fetch the contact to get current state and etag
            current = await asyncio.to_thread(
                service.people()
                .get(resourceName=resource_name, personFields=DETAILED_PERSON_FIELDS)
                .execute
            )

            etag = current.get("etag")
            if not etag:
                raise Exception("Unable to get contact etag for update.")

            merged_body = dict(body)

            # Apply merge modes for array fields
            if "names" in new_body:
                merged_body["names"] = _merge_names(
                    current.get("names", []), new_body["names"]
                )

            if "phoneNumbers" in new_body:
                merged_body["phoneNumbers"] = _merge_phones(
                    current.get("phoneNumbers", []),
                    new_body["phoneNumbers"],
                    phones_mode,
                )

            if "emailAddresses" in new_body:
                merged_body["emailAddresses"] = _merge_emails(
                    current.get("emailAddresses", []),
                    new_body["emailAddresses"],
                    emails_mode,
                )

            if "organizations" in new_body:
                merged_body["organizations"] = _merge_organizations(
                    current.get("organizations", []),
                    new_body["organizations"],
                    organizations_mode,
                )

            if "nicknames" in new_body:
                merged_body["nicknames"] = _merge_nicknames(
                    current.get("nicknames", []),
                    new_body["nicknames"],
                    nicknames_mode,
                )

            if "urls" in new_body:
                merged_body["urls"] = _merge_urls(
                    current.get("urls", []),
                    new_body["urls"],
                    urls_mode,
                )

            if "userDefined" in new_body:
                merged_body["userDefined"] = _merge_user_defined(
                    current.get("userDefined", []),
                    new_body["userDefined"],
                    user_defined_mode,
                )

            if "relations" in new_body:
                merged_body["relations"] = _merge_relations(
                    current.get("relations", []),
                    new_body["relations"],
                    relations_mode,
                )

            merged_body["etag"] = etag

            update_person_fields = []
            if "names" in merged_body:
                update_person_fields.append("names")
            if "emailAddresses" in merged_body:
                update_person_fields.append("emailAddresses")
            if "phoneNumbers" in merged_body:
                update_person_fields.append("phoneNumbers")
            if "organizations" in merged_body:
                update_person_fields.append("organizations")
            if "nicknames" in merged_body:
                update_person_fields.append("nicknames")
            if "urls" in merged_body:
                update_person_fields.append("urls")
            if "userDefined" in merged_body:
                update_person_fields.append("userDefined")
            if "relations" in merged_body:
                update_person_fields.append("relations")
            if "biographies" in merged_body:
                update_person_fields.append("biographies")
            if "addresses" in merged_body:
                update_person_fields.append("addresses")
            if "birthdays" in merged_body:
                update_person_fields.append("birthdays")
            update_person_fields.extend(
                key for key in raw_fields if key not in update_person_fields
            )

            try:
                result = await asyncio.to_thread(
                    service.people()
                    .updateContact(
                        resourceName=resource_name,
                        body=merged_body,
                        updatePersonFields=",".join(update_person_fields),
                        personFields=result_fields,
                    )
                    .execute
                )

                logger.info(f"Updated contact {resource_name} for {user_google_email}")
                if raw:
                    return _format_raw(result)

                response = f"Contact Updated for {user_google_email}:\n\n"
                response += _format_contact(result, detailed=True)
                return response

            except HttpError as e:
                if e.resp.status == 412 and attempt < max_retries - 1:
                    logger.warning(
                        f"[manage_contact] etag conflict on attempt {attempt + 1}, retrying..."
                    )
                    continue
                raise

    # action == "delete"
    await asyncio.to_thread(
        service.people().deleteContact(resourceName=resource_name).execute
    )

    response = f"Contact {contact_id} has been deleted for {user_google_email}."
    logger.info(f"Deleted contact {resource_name} for {user_google_email}")
    return response


# =============================================================================
# Extended Tier Tools
# =============================================================================


@server.tool(
    title="List Contact Groups",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@require_google_service("people", "contacts_read")
@handle_http_errors("list_contact_groups", service_type="people")
async def list_contact_groups(
    service: Resource,
    user_google_email: str,
    page_size: int = 100,
    page_token: Optional[str] = None,
) -> str:
    """
    List contact groups (labels) for the user.

    Args:
        user_google_email (str): The user's Google email address. Required.
        page_size (int): Maximum number of groups to return (default: 100, max: 1000).
        page_token (Optional[str]): Token for pagination.

    Returns:
        str: List of contact groups with their details.
    """
    logger.info(f"[list_contact_groups] Invoked. Email: '{user_google_email}'")

    if page_size < 1:
        raise UserInputError("page_size must be >= 1")
    page_size = min(page_size, 1000)

    params: Dict[str, Any] = {
        "pageSize": page_size,
        "groupFields": CONTACT_GROUP_FIELDS,
    }

    if page_token:
        params["pageToken"] = page_token

    result = await asyncio.to_thread(service.contactGroups().list(**params).execute)

    groups = result.get("contactGroups", [])
    next_page_token = result.get("nextPageToken")

    if not groups:
        return f"No contact groups found for {user_google_email}."

    response = f"Contact Groups for {user_google_email}:\n\n"

    for group in groups:
        resource_name = group.get("resourceName", "")
        group_id = resource_name.replace("contactGroups/", "")
        name = group.get("name", "Unnamed")
        group_type = group.get("groupType", "USER_CONTACT_GROUP")
        member_count = group.get("memberCount", 0)

        response += f"- {name}\n"
        response += f"  ID: {group_id}\n"
        response += f"  Type: {group_type}\n"
        response += f"  Members: {member_count}\n\n"

    if next_page_token:
        response += f"Next page token: {next_page_token}"

    logger.info(f"Found {len(groups)} contact groups for {user_google_email}")
    return response


async def _member_labels(
    service: Resource, resource_names: List[str]
) -> Dict[str, str]:
    """
    Map member resource names to "Name <email>", the name alone or the email
    alone, reading 200 per getBatchGet. Members with neither are left out, and
    a failed read keeps the labels read so far.
    """
    labels: Dict[str, str] = {}
    for start in range(0, len(resource_names), 200):
        try:
            result = await asyncio.to_thread(
                service.people()
                .getBatchGet(
                    resourceNames=resource_names[start : start + 200],
                    personFields="names,emailAddresses",
                )
                .execute
            )
        except HttpError as e:
            logger.warning(f"Could not read contact group member names: {e}")
            break
        for resp in result.get("responses", []):
            person = resp.get("person") or {}
            names = person.get("names") or [{}]
            emails = person.get("emailAddresses") or [{}]
            # Collapse newlines so a name can't add lines to the member list.
            name = " ".join(names[0].get("displayName", "").split())
            email = " ".join(emails[0].get("value", "").split())
            label = f"{name} <{email}>" if name and email else name or email
            if label:
                labels[resp.get("requestedResourceName", "")] = label
    return labels


@server.tool(
    title="Get Contact Group",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@require_google_service("people", "contacts_read")
@handle_http_errors("get_contact_group", service_type="people")
async def get_contact_group(
    service: Resource,
    user_google_email: str,
    group_id: str,
    max_members: int = 100,
) -> str:
    """
    Get details of a specific contact group including its members.

    Args:
        user_google_email (str): The user's Google email address. Required.
        group_id (str): The contact group ID.
        max_members (int): Maximum number of members to return (default: 100, max: 1000).

    Returns:
        str: Contact group details including each member's ID, name and email.
    """
    resource_name = _contact_group_resource_name(group_id)

    logger.info(
        f"[get_contact_group] Invoked. Email: '{user_google_email}', Group: {resource_name}"
    )

    if max_members < 1:
        raise UserInputError("max_members must be >= 1")
    max_members = min(max_members, 1000)

    result = await asyncio.to_thread(
        service.contactGroups()
        .get(
            resourceName=resource_name,
            maxMembers=max_members,
            groupFields=CONTACT_GROUP_FIELDS,
        )
        .execute
    )

    name = result.get("name", "Unnamed")
    group_type = result.get("groupType", "USER_CONTACT_GROUP")
    member_count = result.get("memberCount", 0)
    member_resource_names = result.get("memberResourceNames", [])

    response = f"Contact Group Details for {user_google_email}:\n\n"
    response += f"Name: {name}\n"
    response += f"ID: {group_id}\n"
    response += f"Type: {group_type}\n"
    response += f"Total Members: {member_count}\n"

    if member_resource_names:
        labels = await _member_labels(service, member_resource_names)
        response += f"\nMembers ({len(member_resource_names)} shown):\n"
        for member in member_resource_names:
            contact_id = member.replace("people/", "")
            label = labels.get(member)
            response += (
                f"  - {contact_id}: {label}\n" if label else f"  - {contact_id}\n"
            )

    logger.info(f"Retrieved contact group {resource_name} for {user_google_email}")
    return response


# =============================================================================
# Complete Tier Tools
# =============================================================================


@server.tool(
    title="Manage Contacts Batch",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@require_google_service("people", "contacts")
@handle_http_errors("manage_contacts_batch", service_type="people")
async def manage_contacts_batch(
    service: Resource,
    user_google_email: str,
    action: Literal["create", "update", "delete"],
    contacts: Optional[List[ContactInput]] = None,
    updates: Optional[List[ContactUpdateInput]] = None,
    contact_ids: Optional[StringList] = None,
    field: Optional[
        Literal[
            "names",
            "phoneNumbers",
            "emailAddresses",
            "organizations",
            "nicknames",
            "urls",
            "userDefined",
            "relations",
            "biographies",
            "addresses",
            "birthdays",
        ]
    ] = None,
) -> str:
    """
    Batch create, update, or delete contacts. Consolidated tool replacing
    batch_create_contacts, batch_update_contacts, and batch_delete_contacts.

    Args:
        user_google_email (str): The user's Google email address. Required.
        action (str): The action to perform: "create", "update", or "delete".
        contacts (Optional[List[Dict]]): List of contact dicts for "create" action.
            Each dict may contain: given_name, family_name, phones, emails,
            organizations, nicknames, urls, user_defined, relations, notes, address,
            birthday. Deprecated: phone, email, organization, job_title.
        updates (Optional[List[Dict]]): List of update dicts for "update" action.
            Each dict must contain contact_id and may contain the same fields as contacts.
        contact_ids (Optional[List[str]]): List of contact IDs for "delete" action.
        field (str): For "update" action, the single People API field to update across
            all contacts in this batch. Required. Must be one of: names, phoneNumbers,
            emailAddresses, organizations, nicknames, urls, userDefined, relations,
            biographies, addresses, birthdays. Using a single field per batch call prevents
            unintentional data loss from a union updateMask overwriting unrelated fields.

    Returns:
        str: Result of the batch action performed.
    """
    action = action.lower().strip()
    if action not in ("create", "update", "delete"):
        raise UserInputError(
            f"Invalid action '{action}'. Must be 'create', 'update', or 'delete'."
        )

    logger.info(
        f"[manage_contacts_batch] Invoked. Action: '{action}', Email: '{user_google_email}'"
    )

    if contacts is not None:
        contacts = [_coerce_contact_input(contact) for contact in contacts]
    if updates is not None:
        updates = [_coerce_contact_update_input(update) for update in updates]

    if action == "create":
        if not contacts:
            raise UserInputError("contacts parameter is required for 'create' action.")

        if len(contacts) > 200:
            raise UserInputError("Maximum 200 contacts can be created in a batch.")

        contact_bodies = []
        for contact in contacts:
            body = _build_person_body(
                given_name=contact.given_name,
                family_name=contact.family_name,
                phones=contact.phones,
                emails=contact.emails,
                organizations=contact.organizations,
                nicknames=contact.nicknames,
                urls=contact.urls,
                user_defined=contact.user_defined,
                relations=contact.relations,
                notes=contact.notes,
                address=contact.address,
                birthday=contact.birthday,
                # deprecated aliases
                phone=contact.phone,
                email=contact.email,
                organization=contact.organization,
                job_title=contact.job_title,
            )
            if body:
                contact_bodies.append({"contactPerson": body})

        if not contact_bodies:
            raise UserInputError("No valid contact data provided.")

        batch_body = {
            "contacts": contact_bodies,
            "readMask": DEFAULT_PERSON_FIELDS,
        }

        result = await asyncio.to_thread(
            service.people().batchCreateContacts(body=batch_body).execute
        )

        created_people = result.get("createdPeople", [])

        response = f"Batch Create Results for {user_google_email}:\n\n"
        response += f"Created {len(created_people)} contacts:\n\n"

        for item in created_people:
            person = item.get("person", {})
            response += _format_contact(person) + "\n\n"

        logger.info(
            f"Batch created {len(created_people)} contacts for {user_google_email}"
        )
        return response

    if action == "update":
        if not updates:
            raise UserInputError("updates parameter is required for 'update' action.")

        if len(updates) > 200:
            raise UserInputError("Maximum 200 contacts can be updated in a batch.")

        # Validate field param — required to avoid multi-field mask issues
        valid_fields = {
            "names",
            "phoneNumbers",
            "emailAddresses",
            "organizations",
            "nicknames",
            "urls",
            "userDefined",
            "relations",
            "biographies",
            "addresses",
            "birthdays",
        }
        if not field:
            raise UserInputError(
                "field parameter is required for batch 'update' action. "
                "Must be one of: names, phoneNumbers, emailAddresses, organizations, "
                "nicknames, urls, userDefined, relations, biographies, addresses, birthdays. "
                "Use a single field per batch call to avoid unintentional data loss "
                "from a union updateMask."
            )
        if field not in valid_fields:
            raise UserInputError(
                f"Invalid field '{field}'. Must be one of: {', '.join(sorted(valid_fields))}."
            )

        # Collect resource names for batch etag fetch
        resource_names = []
        for update in updates:
            cid = update.contact_id
            if not cid:
                raise UserInputError("Each update must include a contact_id.")
            resource_names.append(_people_resource_name(cid))

        batch_get_result = await asyncio.to_thread(
            service.people()
            .getBatchGet(
                resourceNames=resource_names,
                personFields=f"metadata,{field}",
            )
            .execute
        )

        current_people = {}
        lookup_misses: Dict[str, str] = {}
        for resp in batch_get_result.get("responses", []):
            person = resp.get("person", {})
            rname = person.get("resourceName")
            requested = resp.get("requestedResourceName", rname)
            if rname and person.get("etag"):
                current_people[rname] = person
                if requested != rname:
                    lookup_misses[requested] = f"resolves to {rname}"

        # Map field name to body key produced by _build_person_body
        field_to_body_key = {
            "names": "names",
            "phoneNumbers": "phoneNumbers",
            "emailAddresses": "emailAddresses",
            "organizations": "organizations",
            "nicknames": "nicknames",
            "urls": "urls",
            "userDefined": "userDefined",
            "relations": "relations",
            "biographies": "biographies",
            "addresses": "addresses",
            "birthdays": "birthdays",
        }
        body_key = field_to_body_key[field]

        # Build contacts map (Dict[resourceName, Person]) — required by batchUpdateContacts API
        contacts_map: Dict[str, Any] = {}
        skipped: List[str] = []

        for cid, update in zip(resource_names, updates):
            current = current_people.get(cid)
            if not current:
                logger.warning(f"No etag found for {cid}, skipping")
                skipped.append(f"{cid}: {lookup_misses.get(cid, 'not found')}")
                continue

            body = _build_person_body(
                given_name=update.given_name,
                family_name=update.family_name,
                phones=update.phones,
                emails=update.emails,
                organizations=update.organizations,
                nicknames=update.nicknames,
                urls=update.urls,
                user_defined=update.user_defined,
                relations=update.relations,
                notes=update.notes,
                address=update.address,
                birthday=update.birthday,
                # deprecated aliases
                phone=update.phone,
                email=update.email,
                organization=update.organization,
                job_title=update.job_title,
            )

            if body_key not in body:
                logger.warning(
                    f"Field '{field}' (key '{body_key}') not present in update for {cid}, skipping"
                )
                skipped.append(f"{cid}: no {field} in the update")
                continue

            if body_key == "names":
                body["names"] = _merge_names(current.get("names", []), body["names"])

            person_body = {
                "etag": current["etag"],
                body_key: body[body_key],
            }
            contacts_map[cid] = person_body

        skipped_report = f"Skipped {len(skipped)} contacts:\n" + "".join(
            f"  {line}\n" for line in skipped
        )
        if not contacts_map:
            raise UserInputError(f"No valid update data provided.\n{skipped_report}")

        batch_body = {
            "contacts": contacts_map,
            "updateMask": field,
            "readMask": DEFAULT_PERSON_FIELDS,
        }

        result = await asyncio.to_thread(
            service.people().batchUpdateContacts(body=batch_body).execute
        )

        update_results = result.get("updateResult", {})

        response = f"Batch Update Results for {user_google_email}:\n\n"
        response += f"Updated {len(update_results)} contacts:\n\n"

        for rname, update_result in update_results.items():
            person = update_result.get("person", {})
            response += _format_contact(person) + "\n\n"

        if skipped:
            response += skipped_report

        logger.info(
            f"Batch updated {len(update_results)} contacts for {user_google_email}"
        )
        return response

    # action == "delete"
    if not contact_ids:
        raise UserInputError("contact_ids parameter is required for 'delete' action.")

    if len(contact_ids) > 500:
        raise UserInputError("Maximum 500 contacts can be deleted in a batch.")

    resource_names = [_people_resource_name(cid) for cid in contact_ids]

    batch_body = {"resourceNames": resource_names}

    await asyncio.to_thread(
        service.people().batchDeleteContacts(body=batch_body).execute
    )

    response = f"Batch deleted {len(contact_ids)} contacts for {user_google_email}."
    logger.info(f"Batch deleted {len(contact_ids)} contacts for {user_google_email}")
    return response


@server.tool(
    title="Manage Contact Group",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@require_google_service("people", "contacts")
@handle_http_errors("manage_contact_group", service_type="people")
async def manage_contact_group(
    service: Resource,
    user_google_email: str,
    action: str,
    group_id: Optional[str] = None,
    name: Optional[str] = None,
    delete_contacts: bool = False,
    add_contact_ids: Optional[StringList] = None,
    remove_contact_ids: Optional[StringList] = None,
) -> str:
    """
    Create, update, delete a contact group, or modify its members. Consolidated tool
    replacing create_contact_group, update_contact_group, delete_contact_group, and
    modify_contact_group_members.

    Args:
        user_google_email (str): The user's Google email address. Required.
        action (str): The action to perform: "create", "update", "delete", or "modify_members".
        group_id (Optional[str]): The contact group ID. Required for "update", "delete",
            and "modify_members" actions.
        name (Optional[str]): The group name. Required for "create" and "update" actions.
        delete_contacts (bool): If True and action is "delete", also delete contacts in
            the group (default: False).
        add_contact_ids (Optional[List[str]]): Contact IDs to add (for "modify_members").
        remove_contact_ids (Optional[List[str]]): Contact IDs to remove (for "modify_members").

    Returns:
        str: Result of the action performed.
    """
    action = action.lower().strip()
    if action not in ("create", "update", "delete", "modify_members"):
        raise UserInputError(
            f"Invalid action '{action}'. Must be 'create', 'update', 'delete', or 'modify_members'."
        )

    logger.info(
        f"[manage_contact_group] Invoked. Action: '{action}', Email: '{user_google_email}'"
    )

    if action == "create":
        if not name:
            raise UserInputError("name is required for 'create' action.")

        body = {"contactGroup": {"name": name}}

        result = await asyncio.to_thread(
            service.contactGroups().create(body=body).execute
        )

        resource_name = result.get("resourceName", "")
        created_group_id = resource_name.replace("contactGroups/", "")
        created_name = result.get("name", name)

        response = f"Contact Group Created for {user_google_email}:\n\n"
        response += f"Name: {created_name}\n"
        response += f"ID: {created_group_id}\n"
        response += f"Type: {result.get('groupType', 'USER_CONTACT_GROUP')}\n"

        logger.info(f"Created contact group for {user_google_email}")
        return response

    # All other actions require group_id
    if not group_id:
        raise UserInputError(f"group_id is required for '{action}' action.")

    resource_name = _contact_group_resource_name(group_id)

    if action == "update":
        if not name:
            raise UserInputError("name is required for 'update' action.")

        body = {"contactGroup": {"name": name}}

        result = await asyncio.to_thread(
            service.contactGroups()
            .update(resourceName=resource_name, body=body)
            .execute
        )

        updated_name = result.get("name", name)

        response = f"Contact Group Updated for {user_google_email}:\n\n"
        response += f"Name: {updated_name}\n"
        response += f"ID: {group_id}\n"

        logger.info(f"Updated contact group {resource_name} for {user_google_email}")
        return response

    if action == "delete":
        await asyncio.to_thread(
            service.contactGroups()
            .delete(resourceName=resource_name, deleteContacts=delete_contacts)
            .execute
        )

        response = f"Contact group {group_id} has been deleted for {user_google_email}."
        if delete_contacts:
            response += " Contacts in the group were also deleted."
        else:
            response += " Contacts in the group were preserved."

        logger.info(f"Deleted contact group {resource_name} for {user_google_email}")
        return response

    # action == "modify_members"
    if not add_contact_ids and not remove_contact_ids:
        raise UserInputError(
            "At least one of add_contact_ids or remove_contact_ids must be provided."
        )

    modify_body: Dict[str, Any] = {}

    if add_contact_ids:
        modify_body["resourceNamesToAdd"] = [
            _people_resource_name(contact_id) for contact_id in add_contact_ids
        ]

    if remove_contact_ids:
        modify_body["resourceNamesToRemove"] = [
            _people_resource_name(contact_id) for contact_id in remove_contact_ids
        ]

    result = await asyncio.to_thread(
        service.contactGroups()
        .members()
        .modify(resourceName=resource_name, body=modify_body)
        .execute
    )

    not_found = result.get("notFoundResourceNames") or []
    cannot_remove = result.get("canNotRemoveLastContactGroupResourceNames") or []

    response = f"Contact Group Members Modified for {user_google_email}:\n\n"
    response += f"Group: {group_id}\n"

    skipped = set(not_found)
    if add_contact_ids:
        added = set(modify_body["resourceNamesToAdd"]) - skipped
        response += f"Added: {len(added)} contacts\n"
    if remove_contact_ids:
        removed = (
            set(modify_body["resourceNamesToRemove"]) - skipped - set(cannot_remove)
        )
        response += f"Removed: {len(removed)} contacts\n"

    if not_found:
        response += f"\nNot found: {', '.join(not_found)}\n"
    if cannot_remove:
        response += f"\nCannot remove (last group): {', '.join(cannot_remove)}\n"

    logger.info(
        f"Modified contact group members for {resource_name} for {user_google_email}"
    )
    return response
