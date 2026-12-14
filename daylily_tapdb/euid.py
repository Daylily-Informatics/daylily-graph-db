"""TapDB EUID facade over the Meridian EUID reference implementation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Dict, Mapping, Optional

from meridian_euid import base23

from daylily_tapdb.governance import normalize_owner_repo_name

MERIDIAN_DOMAIN_CODE_ENV = "MERIDIAN_DOMAIN_CODE"
TAPDB_OWNER_REPO_ENV = "TAPDB_OWNER_REPO"

GENERIC_TEMPLATE_PREFIX = "TPX"
GENERIC_INSTANCE_LINEAGE_PREFIX = "EDG"
AUDIT_LOG_PREFIX = "ADT"
SYSTEM_USER_PREFIX = "SYS"
SYSTEM_MESSAGE_PREFIX = "MSG"
EXTERNAL_REFERENCE_PREFIX = "XRF"
GOVERNANCE_INSTANCE_PREFIX = "GVR"
GENERIC_SET_PREFIX = "GSE"

HISTORICAL_SPEC_VERSION = "1.0.1"
SPEC_VERSION = base23.SPEC_VERSION
_BASE32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_TOKEN_RE = re.compile(r"[0-9A-HJ-KMNP-TV-Z]{1,4}")
_PREFIX_RE = re.compile(r"[0-9A-HJ-NP-TV-Z]{1,4}")


def _normalize_token(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().upper()
    if not normalized:
        return None
    alphabet = _PREFIX_RE if field_name == "prefix" else _TOKEN_RE
    if not alphabet.fullmatch(normalized):
        raise ValueError(f"Invalid Meridian {field_name}: {value!r}")
    return normalized


def normalize_domain_code(code: str | None) -> str | None:
    """Normalize and validate a Meridian domain code."""
    return _normalize_token(code, field_name="domain code")


def normalize_prefix(prefix: str | None) -> str | None:
    """Normalize and validate a Meridian prefix token."""
    return _normalize_token(prefix, field_name="prefix")


def resolve_runtime_domain_code(
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the runtime domain code from the environment."""
    env = os.environ if environ is None else environ
    raw_code = env.get(MERIDIAN_DOMAIN_CODE_ENV)
    if raw_code is None:
        raise ValueError(
            "MERIDIAN_DOMAIN_CODE is required. Set it to a valid Meridian domain code."
        )
    normalized = normalize_domain_code(raw_code)
    if normalized is None:
        raise ValueError(
            "MERIDIAN_DOMAIN_CODE is set to empty string. A valid domain code is required."
        )
    return normalized


def resolve_runtime_owner_repo_name(
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the runtime repo ownership token from the environment."""
    env = os.environ if environ is None else environ
    raw_value = env.get(TAPDB_OWNER_REPO_ENV)
    if raw_value is None:
        raise ValueError(
            "TAPDB_OWNER_REPO is required. Set it to the repo-name that owns this TapDB runtime."
        )
    normalized = str(raw_value).strip()
    if not normalized:
        raise ValueError(
            "TAPDB_OWNER_REPO is set to empty string. A repo-name is required."
        )
    return normalize_owner_repo_name(normalized)


@dataclass(frozen=True, slots=True)
class HistoricalParts:
    """Fields of a key explicitly bound to the Meridian 1.0.1 contract."""

    canonical: str
    domain_code: str
    prefix: str
    body: str
    check: str
    x: int
    format_version: int


def _parse_historical(text: str) -> HistoricalParts:
    """Read the original v2 and v3 checksums defined by Meridian 1.0.1 §6."""
    if not isinstance(text, str) or any(c not in _BASE32 + "-" for c in text):
        raise base23.CodecError("CHARACTER", "expected historical Base32")
    # Only after the caller supplied a historical declaration does the
    # distinction between an attached and separate check have meaning.
    fields = text.split("-")
    if len(fields) not in (3, 4) or not all(fields):
        raise base23.CodecError("STRUCTURE", "invalid historical fields")
    domain, prefix = fields[:2]
    if len(domain) > 4 or len(prefix) > 4:
        raise base23.CodecError("STRUCTURE", "invalid historical prefix length")
    if len(fields) == 3:
        body, check = fields[2][:-1], fields[2][-1]
        payload, version = domain + prefix + body, 2
    else:
        body, check = fields[2:]
        payload, version = text[:-1], 3
    if not body or len(check) != 1:
        raise base23.CodecError("STRUCTURE", "invalid historical body or check")
    if body[0] == "0":
        raise base23.CodecError("NONCANONICAL", "historical body starts with zero")
    x = 0
    for character in body:
        x = 32 * x + _BASE32.index(character)
        if x > base23.BIGINT_MAX:
            raise base23.CodecError("RANGE", "historical body exceeds BIGINT")
    total = 0
    for index, character in enumerate(reversed(payload)):
        digit = 0 if character == "-" else _BASE32.index(character)
        product = digit * (2 - index % 2)
        total += product // 32 + product % 32
    if _BASE32[-total % 32] != check:
        raise base23.CodecError("CHECK", "historical checksum mismatch")
    return HistoricalParts(text, domain, prefix, body, check, x, version)


def exact_euid_key(value: str) -> str:
    """Frame an opaque lookup, deferring format to the scoped binding."""
    if (
        not isinstance(value, str)
        or not value
        or not value.isascii()
        or any(c.isspace() or not c.isprintable() for c in value)
    ):
        raise base23.CodecError("CHARACTER", "expected an exact unpadded lookup key")
    return value


def binding_spec_version(stored_version: str | None) -> str:
    """Decode the TapDB native row contract, only after scoped lookup.

    The nullable column on native tables reserves SQL NULL for the original
    1.x binding. A missing declaration on a wire payload has no such meaning.
    """
    if stored_version is None:
        return HISTORICAL_SPEC_VERSION
    return base23.require_version(stored_version)


def parse_euid(euid: str, *, spec_version: str) -> base23.Parts | HistoricalParts:
    """Parse an exact key once under a caller-supplied external contract."""
    if spec_version == HISTORICAL_SPEC_VERSION:
        return _parse_historical(euid)
    base23.require_version(spec_version)
    return base23.parse(euid)


def format_euid(*, site: str, app: str, x: int, spec_version: str) -> str:
    """Render an allocated positive BIGINT. This does not create a binding."""
    base23.require_version(spec_version)
    return base23.format(site, app, x)


def validate_euid(
    euid: str,
    *,
    spec_version: str,
    allowed_domain_codes: list[str] | None = None,
    domain_code: str | None = None,
) -> bool:
    """Validate the declaration and, if requested, the authenticated scope.

    The operating domain comes from the authority, never from EUID bytes.
    Use parse_euid when the specific codec failure is needed.
    """
    try:
        parse_euid(euid, spec_version=spec_version)
    except base23.CodecError:
        return False
    if allowed_domain_codes is None:
        return True
    return bool(domain_code) and domain_code in allowed_domain_codes


_CANONICAL_CORE_PREFIXES = MappingProxyType(
    {
        "generic_template": GENERIC_TEMPLATE_PREFIX,
        "generic_instance_lineage": GENERIC_INSTANCE_LINEAGE_PREFIX,
        "audit_log": AUDIT_LOG_PREFIX,
        "system_user_instance": SYSTEM_USER_PREFIX,
        "system_message_instance": SYSTEM_MESSAGE_PREFIX,
        "external_reference_instance": EXTERNAL_REFERENCE_PREFIX,
        "governance_instance": GOVERNANCE_INSTANCE_PREFIX,
        "generic_set_instance": GENERIC_SET_PREFIX,
    }
)


@dataclass(frozen=True)
class EUIDConfig:
    """Read-only canonical prefix catalog, not a runtime type discriminator.

    Explicit issuance profiles may project several canonical roles to one
    prefix. Resolve object types through persisted templates/mapped classes.
    """

    CORE_PREFIXES: Mapping[str, str] = field(
        default_factory=lambda: _CANONICAL_CORE_PREFIXES
    )

    def get_all_prefixes(self) -> Dict[str, str]:
        return dict(self.CORE_PREFIXES)

    def get_discriminator_for_prefix(self, prefix: str) -> Optional[str]:
        normalized_prefix = normalize_prefix(prefix)
        if normalized_prefix is None:
            return None
        matches = [
            discriminator
            for discriminator, owned_prefix in self.CORE_PREFIXES.items()
            if owned_prefix == normalized_prefix
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def is_canonical_prefix(self, prefix: str) -> bool:
        normalized_prefix = normalize_prefix(prefix)
        if normalized_prefix is None:
            return False
        return normalized_prefix in self.CORE_PREFIXES.values()
