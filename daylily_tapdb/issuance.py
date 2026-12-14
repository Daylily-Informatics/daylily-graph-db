"""Explicit native EUID issuance profiles, independent of object semantics.

Profiles select allocation prefixes. They never change template coordinates,
mapped classes, producer service identities, or persisted EUIDs. The database
owns allocation through its existing shared per-prefix sequences.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal, cast

from meridian_euid import base23
from sqlalchemy import event
from sqlalchemy.orm import Session

from daylily_tapdb.euid import EUIDConfig, normalize_prefix
from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.role_prefixes import RolePrefixes

_PROFILE_INFO = "tapdb.issuance_profile"
_OWNER_INFO = "tapdb.issuance_owner"


@dataclass(frozen=True)
class IssuanceProfile:
    version: int
    mode: Literal["canonical", "single_prefix", "template_split"]
    prefix: str | None = None
    template_prefix: str | None = None
    external_reference_prefix: str | None = None
    role_prefixes: RolePrefixes | None = None
    spec_version: str | None = None
    site: str | None = None
    registry_revision: str | None = None

    def __post_init__(self) -> None:
        if self.role_prefixes is not None and not isinstance(
            self.role_prefixes, RolePrefixes
        ):
            raise ValueError("role_prefixes must be a validated RolePrefixes policy")
        if type(self.version) is not int or self.version not in (1, 2):
            raise ValueError("issuance_profile.version must be 1 or 2")
        if self.version == 2:
            if (
                self.mode != "canonical"
                or self.role_prefixes is None
                or any(
                    value is not None
                    for value in (
                        self.prefix,
                        self.template_prefix,
                        self.external_reference_prefix,
                    )
                )
            ):
                raise ValueError(
                    "Version 2 requires canonical mode and explicit role_prefixes only"
                )
            base23.require_version(self.spec_version)
            base23.validate_site(self.site)
            if (
                not isinstance(self.registry_revision, str)
                or not self.registry_revision
                or self.registry_revision != self.registry_revision.strip()
            ):
                raise ValueError("Version 2 requires an exact registry_revision")
            for token in self.role_prefixes.prefixes():
                base23.validate_app(token)
        else:
            if any(
                value is not None
                for value in (self.spec_version, self.site, self.registry_revision)
            ):
                raise ValueError("Version 1 cannot select a Meridian 2.0.0 binding")
            tokens = [self.prefix, self.template_prefix, self.external_reference_prefix]
            if self.role_prefixes is not None:
                tokens.extend(self.role_prefixes.prefixes())
            for token in tokens:
                if token is not None and (
                    not isinstance(token, str)
                    or not re.fullmatch(r"[0-9A-HJ-KMNP-TV-Z]{1,4}", token)
                ):
                    raise ValueError(
                        "Version 1 requires exact historical Meridian prefixes"
                    )
        if not isinstance(self.mode, str) or self.mode not in {
            "canonical",
            "single_prefix",
            "template_split",
        }:
            raise ValueError(
                "issuance_profile.mode must be canonical, single_prefix, or template_split"
            )
        if self.external_reference_prefix is not None and (
            self.mode != "canonical"
            or not isinstance(self.external_reference_prefix, str)
            or normalize_prefix(self.external_reference_prefix)
            != self.external_reference_prefix
        ):
            raise ValueError(
                "external_reference_prefix requires canonical issuance and an exact Meridian prefix"
            )
        if self.mode == "canonical":
            if self.prefix is not None:
                raise ValueError("canonical issuance_profile must not specify prefix")
            if self.template_prefix is not None and (
                not isinstance(self.template_prefix, str)
                or normalize_prefix(self.template_prefix) != self.template_prefix
            ):
                raise ValueError(
                    "canonical template_prefix requires an exact Meridian prefix"
                )
        elif (
            not isinstance(self.prefix, str)
            or normalize_prefix(self.prefix) != self.prefix
        ):
            raise ValueError(
                "Noncanonical issuance_profile requires an exact Meridian prefix"
            )
        if self.mode == "template_split":
            if (
                not isinstance(self.template_prefix, str)
                or normalize_prefix(self.template_prefix) != self.template_prefix
                or self.template_prefix == self.prefix
            ):
                raise ValueError(
                    "template_split requires a distinct exact template_prefix"
                )
        elif self.mode == "single_prefix" and self.template_prefix is not None:
            raise ValueError(
                "single_prefix cannot specify template_prefix; use template_split"
            )

    @classmethod
    def from_mapping(cls, value: Any) -> IssuanceProfile:
        if not isinstance(value, Mapping):
            raise ValueError("Explicit meta.issuance_profile mapping is required")
        required = {"version", "mode"}
        if value.get("version") == 2:
            required.update(
                {"spec_version", "site", "registry_revision", "role_prefixes"}
            )
        if value.get("mode") in ("single_prefix", "template_split"):
            required.add("prefix")
        if value.get("mode") == "template_split" or "template_prefix" in value:
            required.add("template_prefix")
        if "template_prefix" in value and value["template_prefix"] is None:
            raise ValueError(
                "An explicit template_prefix must be an exact Meridian prefix"
            )
        if "external_reference_prefix" in value:
            required.add("external_reference_prefix")
            if value["external_reference_prefix"] is None:
                raise ValueError(
                    "An explicit external_reference_prefix must be an exact Meridian prefix"
                )
        values = dict(value)
        if "role_prefixes" in values:
            required.add("role_prefixes")
            values["role_prefixes"] = RolePrefixes.from_mapping(values["role_prefixes"])
        if set(value) != required:
            raise ValueError(
                f"issuance_profile must contain exactly {sorted(required)}"
            )
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"version": self.version, "mode": self.mode}
        if self.version == 2:
            result.update(
                spec_version=self.spec_version,
                site=self.site,
                registry_revision=self.registry_revision,
            )
        if self.mode != "canonical":
            result["prefix"] = self.prefix
        if self.template_prefix is not None:
            result["template_prefix"] = self.template_prefix
        if self.external_reference_prefix is not None:
            result["external_reference_prefix"] = self.external_reference_prefix
        if self.role_prefixes is not None:
            result["role_prefixes"] = self.role_prefixes.to_dict()
        return result

    def euid_format(self) -> dict[str, Any]:
        """Describe future allocation only. Persisted rows retain their own binding."""
        from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION

        historical = self.version == 1
        return {
            "profile_version": self.version,
            "spec_version": HISTORICAL_SPEC_VERSION
            if historical
            else self.spec_version,
            "hyphens": 3 if historical else 2,
            "check_character": "separate" if historical else "attached",
            "warning": (
                "Historical issuance remains active for this profile. New EUIDs "
                "use three hyphens. Schema and package upgrades do not switch "
                "issuance. Use db issuance-profile transition to review a change."
                if historical
                else None
            ),
        }

    def native_fields(self) -> dict[str, Any]:
        """The complete installed policy, including explicitly unused columns."""
        return {
            "version": self.version,
            "spec_version": self.spec_version,
            "site": self.site,
            "registry_revision": self.registry_revision,
            "mode": self.mode,
            "prefix": self.prefix,
            "template_prefix": self.template_prefix,
            "external_reference_prefix": self.external_reference_prefix,
            "role_prefixes": self.role_prefixes.to_dict()
            if self.role_prefixes
            else None,
        }

    def instance_prefix(self, declared_prefix: str) -> str:
        """Project an authenticated canonical definition's allocation prefix."""
        normalized = normalize_prefix(declared_prefix)
        if normalized is None:
            raise ValueError("A declared instance prefix is required")
        if self.version == 2:
            return self.role_prefixes.generic
        return normalized if self.mode == "canonical" else cast(str, self.prefix)

    def accepts_template_prefix(
        self, prefix: str, *, coordinate: tuple[str, str, str] | None = None
    ) -> bool:
        """Whether a new application definition explicitly uses this profile."""
        try:
            normalized = normalize_prefix(prefix)
        except (TypeError, ValueError):
            return False
        if self.version == 2:
            return (
                coordinate is not None
                and normalized == prefix
                and prefix in self.role_prefixes.instance_prefixes(coordinate)
            )
        return (
            normalized is not None
            and re.fullmatch(r"[0-9A-HJ-KMNP-TV-Z]{1,4}", normalized) is not None
            and normalized == prefix
            and (self.mode == "canonical" or normalized == self.prefix)
        )

    def declared_core_prefix(self, entity: str) -> str:
        try:
            canonical = EUIDConfig().CORE_PREFIXES[entity]
        except KeyError as exc:
            raise ValueError(f"Unknown native identity entity: {entity!r}") from exc
        return self.instance_prefix(canonical)

    def identity_prefix(self, entity: str) -> str:
        declared = self.declared_core_prefix(entity)
        if self.role_prefixes is not None:
            return self.role_prefixes.identity_prefix(entity)
        if entity == "generic_template" and self.template_prefix is not None:
            return cast(str, self.template_prefix)
        return declared

    def identity_prefixes(self) -> dict[str, str]:
        return {name: self.identity_prefix(name) for name in EUIDConfig().CORE_PREFIXES}

    def core_prefix_owner(self, owner_repo_name: str) -> str:
        if self.version == 2:
            return owner_repo_name
        return "daylily-tapdb" if self.mode == "canonical" else owner_repo_name

    def identity_prefix_owner(self, entity: str, owner_repo_name: str) -> str:
        if self.role_prefixes is not None or (
            entity == "generic_template" and self.template_prefix is not None
        ):
            return owner_repo_name
        return self.core_prefix_owner(owner_repo_name)

    def accepts_stored_core_prefix(self, template: Any, canonical_prefix: str) -> bool:
        """Read allocation provenance from an authenticated immutable template.

        Version 2 selects new allocators through roles. Its current grants do
        not change the declared prefix on any existing version of a template.
        """
        token = template.instance_prefix
        if self.version == 1:
            return token == self.instance_prefix(canonical_prefix)
        if template.euid_spec_version is None:
            return (
                template.euid_site is None
                and template.euid_registry_revision is None
                and isinstance(token, str)
                and re.fullmatch(r"[0-9A-HJ-KMNP-TV-Z]{1,4}", token) is not None
            )
        base23.require_version(template.euid_spec_version)
        base23.validate_site(template.euid_site)
        base23.validate_app(token)
        return bool(template.euid_registry_revision)

    def project_core_template(self, canonical: Mapping[str, Any]) -> dict[str, Any]:
        """Project an already authenticated bundled definition, preserving type."""
        result = deepcopy(dict(canonical))
        result["instance_prefix"] = self.instance_prefix(result["instance_prefix"])
        return result


def profile_from_config(cfg: Mapping[str, Any]) -> IssuanceProfile:
    """Read a normalized native DB config; omitted profiles are never inferred."""
    return IssuanceProfile.from_mapping(cfg.get("issuance_profile"))


def issuance_profile_binding_sql(
    cfg: Mapping[str, Any], *, governance: GovernanceContext | None = None
) -> str:
    """Native binding; existing profile changes use the receipt-bound lifecycle.

    This control table has no EUID allocation. The caller owns the authenticated
    operator transaction and schema lifecycle.
    """
    from daylily_tapdb.identity_inventory import quote_identifier

    profile = profile_from_config(cfg)
    table = f"{quote_identifier(cfg['schema_name'])}.tapdb_issuance_profile"

    def literal(value: str | None) -> str:
        return "NULL" if value is None else "'" + value.replace("'", "''") + "'"

    columns = values = comparison = ""
    if profile.version == 2:
        if governance is None:
            governance = GovernanceContext.for_config(cfg, profile)
        if (
            governance.domain_code != cfg["domain_code"]
            or governance.owner_repo_name != cfg["owner_repo_name"]
        ):
            raise ValueError("Issuance governance and configured owner scope differ")
        governance.require_profile(profile)
        for key in ("spec_version", "site", "registry_revision"):
            token = literal(getattr(profile, key))
            columns += f", {key}"
            values += f", {token}"
            comparison += f" AND {key} IS NOT DISTINCT FROM {token}"
    domain, owner = literal(cfg["domain_code"]), literal(cfg["owner_repo_name"])
    mode, prefix = literal(profile.mode), literal(profile.prefix)
    template_prefix = literal(profile.template_prefix)
    reference_prefix = literal(profile.external_reference_prefix)
    roles = literal(
        json.dumps(profile.role_prefixes.to_dict()) if profile.role_prefixes else None
    )
    # Let the unique key arbitrate competing bootstraps. A prior existence
    # check can miss another issuer's uncommitted, conflicting installation.
    body = f"""
    BEGIN
      INSERT INTO {table}(domain_code, issuer_app_code, version, mode, prefix, template_prefix, external_reference_prefix, role_prefixes{columns})
      VALUES ({domain}, {owner}, {profile.version}, {mode}, {prefix}, {template_prefix}, {reference_prefix}, {roles}::jsonb{values})
      ON CONFLICT (domain_code, issuer_app_code) DO NOTHING;
      IF NOT FOUND AND NOT EXISTS (
        SELECT 1 FROM {table}
        WHERE domain_code = {domain} AND issuer_app_code = {owner}
          AND version = {profile.version} AND mode = {mode}
          AND prefix IS NOT DISTINCT FROM {prefix}
          AND template_prefix IS NOT DISTINCT FROM {template_prefix}
          AND external_reference_prefix IS NOT DISTINCT FROM {reference_prefix}
          AND role_prefixes IS NOT DISTINCT FROM {roles}::jsonb{comparison}
      ) THEN
        RAISE EXCEPTION 'Existing native issuance profile conflicts with explicit configuration';
      END IF;
    END;
    """
    # A revision is operator-supplied text and may contain a dollar-quote tag.
    return f"DO {literal(body)};"


def claim_configured_template_prefix(cfg: Mapping[str, Any]) -> None:
    """Register the explicitly selected canonical template prefix.

    Registry first-assignment review remains an operator prerequisite. This
    operation never discovers a replacement prefix or changes another claim.
    """
    profile = profile_from_config(cfg)
    if profile.mode != "canonical" or not profile.template_prefix:
        raise ValueError(
            "An explicit canonical template_prefix is required for registration"
        )
    claim_issuer_prefix(cfg, profile.template_prefix)


def claim_issuer_prefix(cfg: Mapping[str, Any], prefix: str) -> None:
    claim_issuer_prefixes(cfg, [prefix])


def claim_issuer_prefixes(cfg: Mapping[str, Any], prefixes: Iterable[str]) -> None:
    """Publish a v1 local assignment group atomically. V2 grants are read-only."""
    import fcntl
    import os
    from pathlib import Path
    from tempfile import NamedTemporaryFile

    from daylily_tapdb.governance import (
        _historical_ownership,
        assert_registered_domain,
        normalize_owner_repo_name,
    )

    profile = profile_from_config(cfg)
    if isinstance(prefixes, (str, bytes)):
        raise ValueError("Expected an explicit collection of Meridian prefixes")
    group = tuple(prefixes)
    if not group or any(
        not isinstance(prefix, str)
        or normalize_prefix(prefix) != prefix
        or (
            profile.version == 1
            and not re.fullmatch(r"[0-9A-HJ-KMNP-TV-Z]{1,4}", prefix)
        )
        for prefix in group
    ):
        raise ValueError("An exact Meridian prefix is required for registration")
    requested = set(group)
    if profile.version == 2:
        governance = GovernanceContext.for_config(cfg, profile)
        for prefix in requested:
            governance.require_prefix(prefix)
        return

    domain = assert_registered_domain(
        cfg["domain_code"],
        path=cfg["domain_registry_path"],
        governance_authorization=cfg.get("governance_authorization"),
    )
    owner = normalize_owner_repo_name(cfg["owner_repo_name"])
    path = Path(cfg["prefix_ownership_registry_path"])
    if not path.is_absolute():
        raise ValueError("An absolute prefix ownership registry path is required")
    with Path(str(path) + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = json.loads(path.read_text())
        if value.get("version") == "1":
            raise ValueError("The assigned-only Meridian export is read-only")
        existing = _historical_ownership(value)
        claims = value["ownership"].get(domain)
        if not isinstance(claims, dict):
            raise ValueError(
                "The selected domain requires an explicit ownership mapping"
            )
        if any(
            (domain, prefix) in existing and existing[domain, prefix] != owner
            for prefix in requested
        ):
            raise ValueError("Requested prefix is already owned by another repository")
        additions = requested.difference(claims)
        if not additions:
            return
        for prefix in sorted(additions):
            claims[prefix] = {"issuer_app_code": owner}
        attributes = path.stat()
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                json.dump(value, output, indent=2)
                output.write("\n")
                os.chmod(temporary, attributes.st_mode & 0o777)
                os.chown(temporary, attributes.st_uid, attributes.st_gid)
                output.flush()
                temporary.replace(path)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise


def install_engine_profile(
    engine: Any, profile: IssuanceProfile, *, owner_repo_name: str
) -> None:
    """Attach the constructor's explicit context to every SQLAlchemy connection.

    Sessions created by a consuming application's own sessionmaker retain this
    context because they share the explicitly configured native engine.
    """
    if not isinstance(profile, IssuanceProfile) or not owner_repo_name:
        raise ValueError("An explicit issuance profile and owner are required")

    @event.listens_for(engine, "engine_connect")
    def _install(connection: Any) -> None:
        connection.info[_PROFILE_INFO] = profile
        connection.info[_OWNER_INFO] = owner_repo_name


def profile_for_session(session: Any) -> IssuanceProfile:
    if session is None:
        raise ValueError(
            "An attached native session with an explicit issuance profile is required"
        )
    connection = session.connection() if isinstance(session, Session) else session
    profile = connection.info.get(_PROFILE_INFO)
    if not isinstance(profile, IssuanceProfile):
        raise ValueError("Native connection has no explicit issuance profile")
    return profile


def owner_for_session(session: Any) -> str:
    connection = session.connection() if isinstance(session, Session) else session
    owner = connection.info.get(_OWNER_INFO)
    if not isinstance(owner, str) or not owner:
        raise ValueError("Native connection has no explicit issuance owner")
    return owner
