"""
Google Contacts Helper Functions

This module provides listing, parsing, normalizing, formatting, and merging
logic for Google Contacts (People API), separate from the MCP tool definitions
and Pydantic input models in contacts_tools.py.
"""

import asyncio
import base64
import binascii
import datetime
import json
import logging
import re
from typing import Any, Dict, List, Optional

from googleapiclient.errors import HttpError

from core.utils import (
    NotARegularFileError,
    UserInputError,
    check_path_segment,
    local_file_access_enabled,
    open_validated_file,
)

logger = logging.getLogger(__name__)

DEFAULT_PERSON_FIELDS = "names,nicknames,emailAddresses,phoneNumbers,organizations"
OTHER_CONTACT_FIELDS = "names,emailAddresses,phoneNumbers"

# Every person field the People API returns, for raw reads.
ALL_PERSON_FIELDS = (
    "addresses,ageRanges,biographies,birthdays,calendarUrls,clientData,"
    "coverPhotos,emailAddresses,events,externalIds,genders,imClients,interests,"
    "locales,locations,memberships,metadata,miscKeywords,names,nicknames,"
    "occupations,organizations,phoneNumbers,photos,relations,sipAddresses,"
    "skills,urls,userDefined"
)

# The person fields createContact and updateContact accept (updatePersonFields).
WRITABLE_PERSON_FIELDS = frozenset(
    (
        "addresses,biographies,birthdays,calendarUrls,clientData,emailAddresses,"
        "events,externalIds,genders,imClients,interests,locales,locations,"
        "miscKeywords,names,nicknames,occupations,organizations,phoneNumbers,"
        "relations,sipAddresses,urls,userDefined"
    ).split(",")
)

_PERSON_IDENTITY_FIELDS = frozenset(("resourceName", "etag", "metadata"))


def _resource_name(value: str, collection: str, label: str) -> str:
    """Return collection/<id> for a bare ID or a full resource name, refusing unsafe IDs."""
    prefix = f"{collection}/"
    return prefix + check_path_segment(value.removeprefix(prefix), label)


def _people_resource_name(contact_id: str) -> str:
    """Return people/<id> for "c123" or "people/c123", refusing unsafe IDs."""
    return _resource_name(contact_id, "people", "contact_id")


def _contact_group_resource_name(group_id: str) -> str:
    """Return contactGroups/<id> for "abc" or "contactGroups/abc", refusing unsafe IDs."""
    return _resource_name(group_id, "contactGroups", "group_id")


_URL_SCHEME_HOST_RE = re.compile(
    r"([a-z][a-z0-9+.-]*:)(?!//)|((?:[a-z][a-z0-9+.-]*:)?//)?([^/?#@]*@)?([^/?#]*)",
    re.IGNORECASE,
)

_MAX_CONTACT_PHOTO_BYTES = 5 * 1024 * 1024


def _prepare_contact_photo(
    photo_base64: Optional[str], file_path: Optional[str]
) -> str:
    """Read one bounded photo input; leave image decoding to the People API."""
    if (photo_base64 is None) == (file_path is None):
        sources = (
            "photo_base64 or file_path"
            if local_file_access_enabled()
            else "photo_base64"
        )
        raise UserInputError(f"set_photo takes exactly one photo input: {sources}.")

    if file_path is not None:
        try:
            with open_validated_file(file_path) as image:
                photo = image.read(_MAX_CONTACT_PHOTO_BYTES + 1)
        except NotARegularFileError:
            raise UserInputError("Contact photo must be a regular file.") from None
        except (OSError, ValueError) as exc:
            raise UserInputError(f"Cannot read contact photo: {exc}") from exc
    elif photo_base64 is not None:
        max_encoded = 4 * ((_MAX_CONTACT_PHOTO_BYTES + 2) // 3)
        if len(photo_base64) > max_encoded:
            raise UserInputError("Contact photo exceeds the 5 MiB tool limit.")
        try:
            photo = base64.b64decode(photo_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise UserInputError(
                "photo_base64 must be raw, valid Base64 (not a data URL)."
            ) from exc

    if not photo:
        raise UserInputError("Contact photo must not be empty.")
    if len(photo) > _MAX_CONTACT_PHOTO_BYTES:
        raise UserInputError("Contact photo exceeds the 5 MiB tool limit.")
    return base64.b64encode(photo).decode("ascii")


async def _manage_contact_photo(
    service: Any,
    user_google_email: str,
    resource_name: str,
    action: str,
    photo_base64: Optional[str],
    file_path: Optional[str],
) -> str:
    """Set or remove only the contact photo; on set, return the new photo URL."""
    contact_id = resource_name.removeprefix("people/")
    if action == "delete_photo":
        await asyncio.to_thread(
            service.people().deleteContactPhoto(resourceName=resource_name).execute
        )
        return (
            f"Contact photo removed for {user_google_email}:\nContact ID: {contact_id}"
        )

    encoded = await asyncio.to_thread(_prepare_contact_photo, photo_base64, file_path)
    result = await asyncio.to_thread(
        service.people()
        .updateContactPhoto(
            resourceName=resource_name,
            body={
                "photoBytes": encoded,
                "personFields": "photos",
                "sources": ["READ_SOURCE_TYPE_CONTACT"],
            },
        )
        .execute
    )
    response = (
        f"Contact photo updated for {user_google_email}:\nContact ID: {contact_id}"
    )
    for photo in result.get("person", {}).get("photos", []):
        if photo.get("url"):
            response += f"\nPhoto URL: {photo['url']}"
    return response


def _is_expired_sync_token(exc: HttpError) -> bool:
    """Recognize the People API expiry reason, retaining HTTP 410 as a fallback."""
    status = getattr(exc.resp, "status", None)
    if status == 410:
        return True
    details = getattr(exc, "error_details", None)
    return (
        status == 400
        and isinstance(details, list)
        and any(
            isinstance(detail, dict) and detail.get("reason") == "EXPIRED_SYNC_TOKEN"
            for detail in details
        )
    )


def _search_request(service: Any, source: str, **params: Any) -> Any:
    """Build a saved contacts or other contacts search request."""
    if source == "other":
        return service.otherContacts().search(**params)
    return service.people().searchContacts(**params)


def _raw_person_fields(person: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate a raw People API person given for a write; return its fields."""
    if person is None:
        return {}
    if not isinstance(person, dict):
        raise UserInputError("person must be an object of People API person fields.")
    fields = {k: v for k, v in person.items() if k not in _PERSON_IDENTITY_FIELDS}
    unknown = sorted(set(fields) - WRITABLE_PERSON_FIELDS)
    if unknown:
        raise UserInputError(
            f"person fields that cannot be written: {', '.join(unknown)}. "
            f"Writable fields: {', '.join(sorted(WRITABLE_PERSON_FIELDS))}."
        )
    for key, value in fields.items():
        if not isinstance(value, list):
            raise UserInputError(
                f"person.{key} must be a list, as the People API stores it."
            )
    return fields


def _combine_person_body(
    body: Dict[str, Any], raw_fields: Dict[str, Any]
) -> Dict[str, Any]:
    """Add raw person fields to a body built from the named parameters."""
    overlap = sorted(set(body) & set(raw_fields))
    if overlap:
        raise UserInputError(
            f"{', '.join(overlap)} given both in person and through named "
            "parameters; set each field one way."
        )
    return {**body, **raw_fields}


def _format_raw(data: Dict[str, Any]) -> str:
    """Render People API data as JSON, keeping non-Latin text readable."""
    return json.dumps(data, ensure_ascii=False, indent=2)


async def _list_contacts(
    service: Any,
    user_google_email: str,
    page_size: int,
    page_token: Optional[str],
    sort_order: Optional[str],
    request_sync_token: bool,
    sync_token: Optional[str],
) -> str:
    """List one page of contacts, ending the last sync page with a sync token."""
    if page_size < 1:
        raise UserInputError("page_size must be >= 1")
    if sync_token is not None and not sync_token.strip():
        raise UserInputError("sync_token must not be empty")
    syncing = request_sync_token or sync_token is not None
    if syncing and sort_order:
        raise UserInputError("sort_order is not supported when syncing contacts")

    params: Dict[str, Any] = {
        "resourceName": "people/me",
        "personFields": DEFAULT_PERSON_FIELDS,
        "pageSize": min(page_size, 1000),
    }
    if page_token:
        params["pageToken"] = page_token
    if sort_order:
        params["sortOrder"] = sort_order
    if syncing:
        params["personFields"] += ",metadata"
        params["requestSyncToken"] = True
    if sync_token:
        params["syncToken"] = sync_token

    try:
        result = await asyncio.to_thread(
            service.people().connections().list(**params).execute
        )
    except HttpError as exc:
        if sync_token and _is_expired_sync_token(exc):
            return "Sync token expired. Start a new full sync with request_sync_token=true."
        raise

    connections = result.get("connections", [])
    if connections:
        total_people = result.get("totalPeople", len(connections))
        response = f"Contacts for {user_google_email} ({len(connections)} of {total_people}):\n\n"
        response += "".join(f"{_format_contact(person)}\n\n" for person in connections)
    elif syncing:
        response = f"No contacts returned for {user_google_email}.\n\n"
    else:
        return f"No contacts found for {user_google_email}."

    if result.get("nextPageToken"):
        response += f"Next page token: {result['nextPageToken']}"
    if result.get("nextSyncToken"):
        response += f"Next sync token: {result['nextSyncToken']}"
    return response


_PEOPLE_BATCH_SIZE = 200  # people.getBatchGet limit


async def _member_labels(service: Any, resource_names: List[str]) -> Dict[str, str]:
    """Map member resource names to "Name <email>" or whichever of the two exists; a failed read keeps the labels read so far."""
    labels: Dict[str, str] = {}
    for start in range(0, len(resource_names), _PEOPLE_BATCH_SIZE):
        try:
            result = await asyncio.to_thread(
                service.people()
                .getBatchGet(
                    resourceNames=resource_names[start : start + _PEOPLE_BATCH_SIZE],
                    personFields="names,emailAddresses",
                )
                .execute
            )
        except Exception as e:
            reason = (
                f"HTTP {e.resp.status}"
                if isinstance(e, HttpError)
                else type(e).__name__
            )
            logger.warning(f"Could not read contact group member names: {reason}")
            break
        for resp in result.get("responses", []):
            person = resp.get("person") or {}
            names = person.get("names") or [{}]
            emails = person.get("emailAddresses") or [{}]
            # Collapse newlines so a name can't add lines to the member list.
            name = " ".join(names[0].get("displayName", "").split())
            email = " ".join(emails[0].get("value", "").split())
            labels[resp.get("requestedResourceName", "")] = (
                f"{name} <{email}>" if name and email else name or email
            )
    return labels


# Name fields the People API derives from the structured parts. Sending them
# back alongside an edited part would conflict with (or override) the edit.
_DERIVED_NAME_FIELDS = (
    "metadata",
    "displayName",
    "displayNameLastFirst",
    "unstructuredName",
)


def _parse_birthday(s: str) -> Dict[str, Any]:
    """Parse 'YYYY-MM-DD' or 'MM-DD' into a People API birthday object."""
    parts = s.strip().split("-")
    try:
        if len(parts) == 3:
            year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
        elif len(parts) == 2:
            year, month, day = None, int(parts[0]), int(parts[1])
        else:
            raise ValueError
    except ValueError:
        raise UserInputError(
            f"Invalid birthday format '{s}'. Use 'YYYY-MM-DD' or 'MM-DD'."
        ) from None

    if not 1 <= month <= 12 or not 1 <= day <= 31:
        raise UserInputError(
            f"Invalid birthday '{s}': month must be 1-12 and day must be 1-31."
        )

    # Reject impossible day/month combinations (e.g. Feb 30, Apr 31) and bad
    # years before they reach the People API. For year-less dates use a leap
    # year (2000) so Feb 29 is accepted.
    try:
        datetime.date(year if year is not None else 2000, month, day)
    except ValueError:
        raise UserInputError(
            f"Invalid birthday '{s}': not a real calendar date."
        ) from None

    date = {"month": month, "day": day}
    if year is not None:
        date["year"] = year
    return {"date": date}


def _normalize_phone(value: str) -> str:
    """Return a normalized phone string for deduplication. Strips non-digit chars except leading +."""
    stripped = re.sub(r"[^\d+]", "", value)
    return stripped.lower()


def _normalize_email(value: str) -> str:
    """Return a normalized email string for deduplication."""
    return value.strip().lower()


def _normalize_nickname(value: str) -> str:
    """Return a normalized nickname string for deduplication."""
    return value.strip().lower()


def _normalize_url(value: str) -> str:
    """Return a normalized URL string for deduplication. Lowercases scheme/host, strips trailing slash."""
    stripped = value.strip()
    match = _URL_SCHEME_HOST_RE.match(stripped)
    opaque_scheme, scheme, userinfo, host = match.groups(default="")
    prefix = (opaque_scheme + scheme).lower()
    normalized = prefix + userinfo + host.lower() + stripped[match.end() :]
    return normalized.removesuffix("/")


def _normalize_user_defined_key(value: str) -> str:
    """Return a normalized userDefined key for deduplication."""
    return value.strip().lower()


def _normalize_relation_person(value: str) -> str:
    """Return a normalized relation person name for deduplication."""
    return value.strip().lower()


def _format_phone_line(phone: Dict[str, Any]) -> str:
    """
    Format a single phone entry into a display line.

    Returns e.g. '+79270000000 (mobile)' or '250 (Internal)'.
    """
    value = phone.get("value", "")
    phone_type = phone.get("type", "")
    formatted_type = phone.get("formattedType", "")

    if phone_type == "internal":
        label = "Internal"
    elif formatted_type:
        label = formatted_type
    elif phone_type:
        label = phone_type
    else:
        label = ""

    if label:
        return f"{value} ({label})"
    return value


def _format_email_line(email: Dict[str, Any]) -> str:
    """
    Format a single email entry into a display line.

    Returns e.g. 'user@example.com (work)'.
    """
    value = email.get("value", "")
    email_type = email.get("type", "")
    formatted_type = email.get("formattedType", "")

    label = formatted_type or email_type or ""
    if label:
        return f"{value} ({label})"
    return value


def _format_contact(person: Dict[str, Any], detailed: bool = False) -> str:
    """
    Format a Person resource into a readable string.

    Args:
        person: The Person resource from the People API.
        detailed: Whether to include detailed fields.

    Returns:
        Formatted string representation of the contact.
    """
    resource_name = person.get("resourceName", "Unknown")
    contact_id = resource_name.replace("people/", "") if resource_name else "Unknown"

    lines = [f"Contact ID: {contact_id}"]
    if person.get("metadata", {}).get("deleted"):
        lines.append("Deleted: yes")

    # Names
    names = person.get("names", [])
    if names:
        primary_name = names[0]
        display_name = primary_name.get("displayName", "")
        if display_name:
            lines.append(f"Name: {display_name}")

    # Nicknames — bilingual alternative names
    nicknames = person.get("nicknames", [])
    if nicknames:
        nickname_values = [n.get("value", "") for n in nicknames if n.get("value")]
        if nickname_values:
            lines.append(f"Nicknames: {', '.join(nickname_values)}")

    # Email addresses — each on its own line with type label
    emails = person.get("emailAddresses", [])
    if emails:
        valid_emails = [e for e in emails if e.get("value")]
        if valid_emails:
            if len(valid_emails) == 1:
                lines.append(f"Email: {_format_email_line(valid_emails[0])}")
            else:
                lines.append("Emails:")
                for e in valid_emails:
                    lines.append(f"  - {_format_email_line(e)}")

    # Phone numbers — each on its own line with type label
    phones = person.get("phoneNumbers", [])
    if phones:
        valid_phones = [p for p in phones if p.get("value")]
        if valid_phones:
            if len(valid_phones) == 1:
                lines.append(f"Phone: {_format_phone_line(valid_phones[0])}")
            else:
                lines.append("Phones:")
                for p in valid_phones:
                    lines.append(f"  - {_format_phone_line(p)}")

    # Organizations
    orgs = person.get("organizations", [])
    if orgs:
        org = orgs[0]
        org_parts = []
        if org.get("title"):
            org_parts.append(org["title"])
        if org.get("name"):
            org_parts.append(f"at {org['name']}")
        if org_parts:
            lines.append(f"Organization: {' '.join(org_parts)}")

    if detailed:
        # Addresses
        addresses = person.get("addresses", [])
        if addresses:
            addr = addresses[0]
            formatted_addr = addr.get("formattedValue", "")
            if formatted_addr:
                lines.append(f"Address: {formatted_addr}")

        # Birthday
        birthdays = person.get("birthdays", [])
        if birthdays:
            bday = birthdays[0].get("date", {})
            if bday:
                bday_str = f"{bday.get('month', '?')}/{bday.get('day', '?')}"
                if bday.get("year"):
                    bday_str = f"{bday.get('year')}/{bday_str}"
                lines.append(f"Birthday: {bday_str}")

        # URLs
        urls = person.get("urls", [])
        if urls:
            url_list = [u.get("value", "") for u in urls if u.get("value")]
            if url_list:
                lines.append(f"URLs: {', '.join(url_list)}")

        # User-defined custom fields
        user_defined = person.get("userDefined", [])
        if user_defined:
            valid_ud = [ud for ud in user_defined if ud.get("key") and ud.get("value")]
            if valid_ud:
                lines.append("Custom Fields:")
                for ud in valid_ud:
                    lines.append(f"  - {ud['key']}: {ud['value']}")

        # Relations (spouse, family, etc.)
        relations = person.get("relations", [])
        if relations:
            valid_rels = [r for r in relations if r.get("person")]
            if valid_rels:
                lines.append("Relations:")
                for r in valid_rels:
                    rel_type = r.get("formattedType") or r.get("type") or ""
                    if rel_type:
                        lines.append(f"  - {r['person']} ({rel_type})")
                    else:
                        lines.append(f"  - {r['person']}")

        # Biography/Notes
        bios = person.get("biographies", [])
        if bios:
            bio = bios[0].get("value", "")
            if bio:
                # Truncate long bios
                if len(bio) > 200:
                    bio = bio[:200] + "..."
                lines.append(f"Notes: {bio}")

        # Metadata
        metadata = person.get("metadata", {})
        if metadata:
            sources = metadata.get("sources", [])
            if sources:
                source_types = [s.get("type", "") for s in sources]
                if source_types:
                    lines.append(f"Sources: {', '.join(source_types)}")

    return "\n".join(lines)


def _merge_phones(
    existing: List[Dict[str, Any]],
    new_phones: List[Dict[str, Any]],
    mode: str,
) -> List[Dict[str, Any]]:
    """
    Merge phone lists according to mode.

    Args:
        existing: Current phoneNumbers from People API.
        new_phones: New phone entries (API format: {value, type?, ...}).
        mode: 'merge', 'replace', or 'remove'.

    Returns:
        Merged phone list.
    """

    def phone_keys(phone: Dict[str, Any]) -> set[str]:
        raws = (phone.get(field) or "" for field in ("canonicalForm", "value"))
        return {_normalize_phone(raw) or raw.strip().lower() for raw in raws} - {""}

    if mode == "replace":
        return new_phones
    if mode == "remove":
        remove_keys = {key for p in new_phones for key in phone_keys(p)}
        return [p for p in existing if not phone_keys(p) & remove_keys]
    # merge: add new entries that don't already exist (dedup by canonicalForm or normalized value)
    result = list(existing)
    existing_keys: set[str] = set()
    for p in existing:
        existing_keys |= phone_keys(p)
    for p in new_phones:
        keys = phone_keys(p)
        if not keys & existing_keys:
            result.append(p)
            existing_keys |= keys
    return result


def _merge_emails(
    existing: List[Dict[str, Any]],
    new_emails: List[Dict[str, Any]],
    mode: str,
) -> List[Dict[str, Any]]:
    """
    Merge email lists according to mode.

    Args:
        existing: Current emailAddresses from People API.
        new_emails: New email entries (API format: {value, type?, ...}).
        mode: 'merge', 'replace', or 'remove'.

    Returns:
        Merged email list.
    """
    if mode == "replace":
        return new_emails
    if mode == "remove":
        remove_normalized = {
            _normalize_email(e["value"]) for e in new_emails if e.get("value")
        }
        return [
            e
            for e in existing
            if _normalize_email(e.get("value", "")) not in remove_normalized
        ]
    # merge: add new entries not already present (dedup by lowercased address)
    result = list(existing)
    existing_keys = {_normalize_email(e.get("value", "")) for e in existing}
    for e in new_emails:
        normalized = _normalize_email(e.get("value", ""))
        if normalized not in existing_keys:
            result.append(e)
            existing_keys.add(normalized)
    return result


def _merge_organizations(
    existing: List[Dict[str, Any]],
    new_orgs: List[Dict[str, Any]],
    mode: str,
) -> List[Dict[str, Any]]:
    """
    Merge organization lists according to mode.

    Args:
        existing: Current organizations from People API.
        new_orgs: New org entries (API format).
        mode: 'merge', 'replace', or 'remove'.

    Returns:
        Merged org list.
    """

    def organization_key(org: Dict[str, Any]) -> tuple[str, str, str, str, str]:
        job_description = org.get("jobDescription") or org.get("description") or ""
        return (
            ((org.get("name") or "").strip().lower()),
            ((org.get("title") or "").strip().lower()),
            ((org.get("department") or "").strip().lower()),
            job_description.strip().lower(),
            ((org.get("type") or "").strip().lower()),
        )

    if mode == "replace":
        return new_orgs
    if mode == "remove":
        remove_keys = {organization_key(org) for org in new_orgs}
        return [org for org in existing if organization_key(org) not in remove_keys]
    # merge: add orgs whose identifying fields don't already exist
    result = list(existing)
    existing_keys = {organization_key(org) for org in existing}
    for org in new_orgs:
        org_key = organization_key(org)
        if org_key not in existing_keys:
            result.append(org)
            existing_keys.add(org_key)
    return result


def _merge_nicknames(
    existing: List[Dict[str, Any]],
    new_nicknames: List[Dict[str, Any]],
    mode: str,
) -> List[Dict[str, Any]]:
    """
    Merge nickname lists according to mode. Dedup by lowercased value.
    """
    if mode == "replace":
        return new_nicknames
    if mode == "remove":
        remove_normalized = {
            _normalize_nickname(n["value"]) for n in new_nicknames if n.get("value")
        }
        return [
            n
            for n in existing
            if _normalize_nickname(n.get("value", "")) not in remove_normalized
        ]
    # merge: add new entries not already present
    result = list(existing)
    existing_keys = {_normalize_nickname(n.get("value", "")) for n in existing}
    for n in new_nicknames:
        normalized = _normalize_nickname(n.get("value", ""))
        if normalized not in existing_keys:
            result.append(n)
            existing_keys.add(normalized)
    return result


def _merge_urls(
    existing: List[Dict[str, Any]],
    new_urls: List[Dict[str, Any]],
    mode: str,
) -> List[Dict[str, Any]]:
    """
    Merge URL lists according to mode. Dedup by normalized URL (scheme/host lowercased, trailing slash stripped).
    """
    if mode == "replace":
        return new_urls
    if mode == "remove":
        remove_normalized = {
            _normalize_url(u["value"]) for u in new_urls if u.get("value")
        }
        return [
            u
            for u in existing
            if _normalize_url(u.get("value", "")) not in remove_normalized
        ]
    # merge: add new entries not already present
    result = list(existing)
    existing_keys = {_normalize_url(u.get("value", "")) for u in existing}
    for u in new_urls:
        normalized = _normalize_url(u.get("value", ""))
        if normalized not in existing_keys:
            result.append(u)
            existing_keys.add(normalized)
    return result


def _merge_user_defined(
    existing: List[Dict[str, Any]],
    new_ud: List[Dict[str, Any]],
    mode: str,
) -> List[Dict[str, Any]]:
    """
    Merge userDefined custom-field lists according to mode. Dedup by normalized key.
    On merge, new value overrides existing for the same key.
    """
    if mode == "replace":
        return new_ud
    if mode == "remove":
        remove_keys = {
            _normalize_user_defined_key(ud["key"]) for ud in new_ud if ud.get("key")
        }
        return [
            ud
            for ud in existing
            if _normalize_user_defined_key(ud.get("key", "")) not in remove_keys
        ]
    # merge: new value overrides existing for matching key; new keys appended
    new_by_key = {_normalize_user_defined_key(ud.get("key", "")): ud for ud in new_ud}
    result = []
    seen_keys = set()
    for ud in existing:
        norm_key = _normalize_user_defined_key(ud.get("key", ""))
        if norm_key in new_by_key:
            result.append(new_by_key[norm_key])
            seen_keys.add(norm_key)
        else:
            result.append(ud)
    for norm_key, ud in new_by_key.items():
        if norm_key not in seen_keys:
            result.append(ud)
    return result


def _merge_relations(
    existing: List[Dict[str, Any]],
    new_relations: List[Dict[str, Any]],
    mode: str,
) -> List[Dict[str, Any]]:
    """
    Merge relations lists according to mode. Dedup by (normalized person, normalized type) tuple.
    """

    def relation_key(rel: Dict[str, Any]) -> tuple[str, str]:
        label = rel.get("formattedType") or rel.get("type") or ""
        return (
            _normalize_relation_person(rel.get("person", "")),
            label.strip().lower(),
        )

    if mode == "replace":
        return new_relations
    if mode == "remove":
        remove_keys = {relation_key(r) for r in new_relations}
        return [r for r in existing if relation_key(r) not in remove_keys]
    # merge: add new entries not already present
    result = list(existing)
    existing_keys = {relation_key(r) for r in existing}
    for r in new_relations:
        rk = relation_key(r)
        if rk not in existing_keys:
            result.append(r)
            existing_keys.add(rk)
    return result


def _merge_names(
    existing: List[Dict[str, Any]],
    new_names: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Overlay the provided name parts onto the contact's existing name, so changing
    one part (e.g. givenName) keeps the rest (familyName, middleName, suffix...).
    """
    current = next(
        (
            name
            for name in existing
            if name.get("metadata", {}).get("source", {}).get("type") == "CONTACT"
        ),
        {},
    )
    unstructured = current.get("unstructuredName")
    if unstructured and unstructured != " ".join(
        current[part]
        for part in (
            "honorificPrefix",
            "givenName",
            "middleName",
            "familyName",
            "honorificSuffix",
        )
        if current.get(part)
    ):
        raise UserInputError(
            "Cannot partially update a name with an unstructuredName that "
            "cannot be represented by its structured parts."
        )
    kept = {k: v for k, v in current.items() if k not in _DERIVED_NAME_FIELDS}
    return [{**kept, **new_names[0]}]
