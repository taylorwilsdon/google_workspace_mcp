"""Opt-in outbound recipient allowlist, enforced in code before any API call.

``WORKSPACE_MCP_ALLOWED_RECIPIENTS`` is a comma-separated list of exact
addresses and ``*@domain`` (or ``@domain``) wildcards. Unset is off, ``*``
allows everyone, and set but empty refuses every recipient. While it is set,
public sharing is refused unless ``WORKSPACE_MCP_ALLOW_PUBLIC_SHARING=true``.
"""

import logging
import os
import re
from email.errors import HeaderParseError
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import getaddresses
from typing import Iterable, List, NamedTuple, Optional, Union

from core.utils import UserInputError

logger = logging.getLogger(__name__)

ALLOWLIST_ENV = "WORKSPACE_MCP_ALLOWED_RECIPIENTS"
PUBLIC_SHARING_ENV = "WORKSPACE_MCP_ALLOW_PUBLIC_SHARING"
RESOURCE_CALENDAR_SUFFIX = "@resource.calendar.google.com"

_NOT_ATOM = r"\s<>()\[\]:;,\"\\@"
_DOMAIN = rf"[^{_NOT_ATOM}?*]+"
_ADDRESS_RE = re.compile(rf"(?!.*=\?)[^{_NOT_ATOM}]+@{_DOMAIN}")
_ENTRY_RE = re.compile(rf"(?!.*=\?)(?:\*|[^{_NOT_ATOM}*]+)?@{_DOMAIN}")

Recipient = Union[str, dict, None]


class RecipientNotAllowedError(UserInputError):
    """Raised when an outbound operation targets a non-allowlisted recipient."""


class AllowSpec(NamedTuple):
    """Parsed allowlist: exact addresses plus whole-domain wildcards."""

    exact: frozenset
    domains: frozenset


def allowlist_active() -> bool:
    """Return True when the allowlist env var is set, even to an empty value."""
    return ALLOWLIST_ENV in os.environ


def get_recipient_allowlist() -> Optional[AllowSpec]:
    """Parse the allowlist; ``None`` when unset or ``*``. Malformed entries raise ``ValueError``."""
    raw = os.environ.get(ALLOWLIST_ENV)
    if raw is None or raw.strip() == "*":
        return None
    exact, domains = set(), set()
    for entry in filter(None, (part.strip().lower() for part in raw.split(","))):
        if not _ENTRY_RE.fullmatch(entry):
            raise ValueError(
                f"{ALLOWLIST_ENV} entries must be an address or *@domain, got {entry!r}"
            )
        local, _, domain = entry.rpartition("@")
        if local in ("", "*"):
            domains.add(domain)
        else:
            exact.add(entry)
    return AllowSpec(frozenset(exact), frozenset(domains))


def get_allow_public_sharing() -> bool:
    """Parse the public-sharing override; values other than true/false raise ``ValueError``."""
    raw = os.environ.get(PUBLIC_SHARING_ENV, "").strip().lower()
    if raw not in ("", "true", "false"):
        raise ValueError(f"{PUBLIC_SHARING_ENV} must be 'true' or 'false', got {raw!r}")
    return raw == "true"


def validate_recipient_policy_settings() -> None:
    """Raise ``ValueError`` if a recipient policy setting is invalid."""
    get_recipient_allowlist()
    get_allow_public_sharing()


def _as_written(text: str) -> str:
    """Return *text* as EmailMessage writes and reads it, or "" when it cannot.

    Writing can decode RFC 2047 names without requoting them, which turns part
    of a display name into a recipient.
    """
    message = EmailMessage(policy=SMTP)
    try:
        message["To"] = text
        written = message.as_string().partition(":")[2].replace("\r\n", "").strip()
        read = [address.addr_spec for address in message["To"].addresses]
    except (AttributeError, ValueError, IndexError, HeaderParseError):
        return ""
    return ", ".join([written, *read])


def _extract_addresses(values: Iterable[Recipient], operation: str) -> List[str]:
    """Flatten strings, address lists and attendee dicts to bare lowercase addresses."""
    flat: List[str] = []
    for value in values:
        if isinstance(value, dict):
            value = value.get("email")
        text = str(value or "").strip(", \t\r\n")
        if not text:
            continue
        written = _as_written(text)
        parsed = getaddresses([text, written])
        addresses = [addr.strip().lower() for _, addr in parsed]
        if not written or not all(map(_ADDRESS_RE.fullmatch, addresses)):
            raise RecipientNotAllowedError(
                f"{operation} refused: could not parse recipient {value!r} to check "
                f"it against {ALLOWLIST_ENV}."
            )
        flat.extend(addresses)
    return flat


def enforce_recipients(values: Iterable[Recipient], operation: str) -> None:
    """Refuse *operation* unless every recipient in *values* is allowlisted."""
    spec = get_recipient_allowlist()
    if spec is None:
        return
    rejected = sorted(
        {
            addr
            for addr in _extract_addresses(values, operation)
            if addr not in spec.exact and addr.rpartition("@")[2] not in spec.domains
        }
    )
    if rejected:
        logger.warning("Blocked %s for recipients %s", operation, ", ".join(rejected))
        raise RecipientNotAllowedError(
            f"{operation} refused: recipient(s) not in {ALLOWLIST_ENV}: "
            f"{', '.join(rejected)}. Ask the operator to add them if this is intended."
        )


def enforce_event_attendees(
    attendees: Optional[Iterable[Recipient]],
    operation: str,
    *,
    self_email: Optional[str] = None,
) -> None:
    """Check Calendar attendees, exempting the account itself and room resources by address."""
    if get_recipient_allowlist() is None:
        return
    own = (self_email or "").strip().lower()
    third_parties = [
        addr
        for addr in _extract_addresses(attendees or [], operation)
        if addr != own and not addr.endswith(RESOURCE_CALENDAR_SUFFIX)
    ]
    enforce_recipients(third_parties, operation)


def enforce_public_sharing(operation: str) -> None:
    """Refuse domain or public sharing while the allowlist is set, unless overridden."""
    if not allowlist_active() or get_allow_public_sharing():
        return
    logger.warning("Blocked %s: public sharing is disabled by policy", operation)
    raise RecipientNotAllowedError(
        f"{operation} refused: domain and public sharing are disabled while "
        f"{ALLOWLIST_ENV} is set. Set {PUBLIC_SHARING_ENV}=true to permit it."
    )


def enforce_share(share_type: str, address: Recipient, operation: str) -> None:
    """Check a user/group grant by address; route domain and public grants to the public gate."""
    if share_type in ("user", "group"):
        enforce_recipients([address], operation)
    else:
        enforce_public_sharing(operation)


def enforce_drive_access(
    action: str,
    share_type: Optional[str] = None,
    share_with: Optional[str] = None,
    recipients: Optional[Iterable[dict]] = None,
    new_owner_email: Optional[str] = None,
) -> None:
    """Apply the policy to a ``manage_drive_access`` call; revoke is not gated, update is checked by the tool."""
    operation = "manage_drive_access"
    if action == "grant":
        enforce_share(share_type, share_with, operation)
    elif action == "grant_batch":
        for recipient in recipients or []:
            enforce_share(recipient.get("share_type", "user"), recipient, operation)
    elif action == "transfer_owner":
        enforce_recipients([new_owner_email], operation)
