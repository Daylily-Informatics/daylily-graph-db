"""TapDB governance helpers backed by Meridian EUID registries."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Mapping

from meridian_euid import (
    MERIDIAN_REGISTRY_INDEX_URL,
    MERIDIAN_REGISTRY_REPOSITORY,
    MERIDIAN_REGISTRY_VERSION,
    EUIDGovernanceError,
    IssuanceRegistry,
    load_issuance_registry,
)
from meridian_euid import assert_registered_domain as meridian_assert_registered_domain
from meridian_euid import validate_issuer_app_code as meridian_validate_issuer_app_code

if TYPE_CHECKING:
    from daylily_tapdb.issuance import IssuanceProfile


def _resolved_path(path: str | Path | None) -> Path:
    if path is None:
        raise ValueError("An explicit registry path is required")
    return Path(path).expanduser().resolve()


def _validate_domain_code(domain_code: str) -> str:
    from daylily_tapdb.euid import normalize_domain_code

    normalized = normalize_domain_code(domain_code)
    if normalized is None:
        raise ValueError(f"Invalid Meridian domain code: {domain_code!r}")
    return normalized


def normalize_owner_repo_name(owner_repo_name: str) -> str:
    """Validate the runtime repo-name token used for prefix ownership."""
    return meridian_validate_issuer_app_code(owner_repo_name)


@dataclass(frozen=True)
class GovernanceAuthorization:
    """Explicit caller authorization; Meridian remains the policy authority.

    These values must come from the caller's canonical configuration, never
    from the registry owner, runtime identity, or TapDB safety tier.
    """

    reserved_for: str | None = None
    deployment_environment: str | None = None
    approval_tokens: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        for name in ("reserved_for", "deployment_environment"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(
                    f"governance_authorization.{name} must be a nonempty string"
                )
        if not isinstance(self.approval_tokens, (list, tuple)) or any(
            not isinstance(token, str) or not token.strip()
            for token in self.approval_tokens
        ):
            raise ValueError(
                "governance_authorization.approval_tokens must be an array of nonempty strings"
            )
        object.__setattr__(self, "approval_tokens", tuple(self.approval_tokens))

    @classmethod
    def from_value(
        cls, value: GovernanceAuthorization | Mapping[str, object] | None
    ) -> GovernanceAuthorization | None:
        if value is None or isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("governance_authorization must be an object")
        if set(value) - {"reserved_for", "deployment_environment", "approval_tokens"}:
            raise ValueError("governance_authorization contains unsupported fields")
        return cls(**value)

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {"approval_tokens": list(self.approval_tokens)}
        if self.reserved_for is not None:
            result["reserved_for"] = self.reserved_for
        if self.deployment_environment is not None:
            result["deployment_environment"] = self.deployment_environment
        return result


def load_domain_registry(path: str | Path) -> frozenset[str]:
    return frozenset(load_domain_registry_metadata(path))


def load_domain_registry_metadata(path: str | Path) -> dict[str, dict[str, object]]:
    """Read the historical v1 registry. Version 2 uses Meridian's snapshot API."""
    domains = json.loads(_resolved_path(path).read_text())["domains"]
    if not isinstance(domains, dict) or not all(
        isinstance(policy, dict) for policy in domains.values()
    ):
        raise EUIDGovernanceError("Expected a domain policy mapping")
    return domains


def _historical_ownership(value: Mapping[str, Any]) -> dict[tuple[str, str], str]:
    result = {}
    ownership = value.get("ownership")
    if not isinstance(ownership, dict):
        raise EUIDGovernanceError("Expected a prefix ownership mapping")
    for domain, claims in ownership.items():
        if not isinstance(claims, dict):
            raise EUIDGovernanceError(f"Invalid prefix ownership for {domain!r}")
        for prefix, grant in claims.items():
            if not isinstance(grant, dict) or "issuer_app_code" not in grant:
                raise EUIDGovernanceError("Expected an issuer_app_code for each prefix")
            result[domain, prefix] = normalize_owner_repo_name(grant["issuer_app_code"])
    return result


def load_prefix_ownership_registry(path: str | Path) -> dict[tuple[str, str], str]:
    return _historical_ownership(json.loads(_resolved_path(path).read_text()))


def assert_registered_domain(
    domain_code: str,
    *,
    registry_metadata: Mapping[str, Mapping[str, object]] | None = None,
    path: str | Path | None = None,
    governance_authorization: GovernanceAuthorization
    | Mapping[str, object]
    | None = None,
) -> str:
    """Apply the explicit v1 holder policy to the authenticated domain only."""
    domain = _validate_domain_code(domain_code)
    if registry_metadata is None:
        registry_metadata = load_domain_registry_metadata(_resolved_path(path))
    policy = registry_metadata.get(domain)
    if not isinstance(policy, Mapping):
        raise EUIDGovernanceError(f"Domain {domain!r} is not registered")
    status = policy.get("status")
    if status not in (None, "assigned", "reserved"):
        raise EUIDGovernanceError(f"Inactive domain policy for {domain!r}")
    authorization = GovernanceAuthorization.from_value(governance_authorization)
    if status == "reserved":
        if authorization is None or authorization.reserved_for is None:
            raise EUIDGovernanceError("reserved_for is required")
        if policy.get("reserved_for") != authorization.reserved_for:
            raise EUIDGovernanceError(
                f"Domain is reserved for {policy.get('reserved_for')!r}, "
                f"not {authorization.reserved_for!r}"
            )
    if domain == "M" or "non_production_policy" in policy:
        if authorization is None or not authorization.deployment_environment:
            raise EUIDGovernanceError("deployment_environment is required")
        return meridian_assert_registered_domain(
            domain, registry_metadata=registry_metadata, **authorization.to_dict()
        )
    return domain


def resolve_prefix_owner_repo_name(
    domain_code: str,
    prefix: str,
    *,
    registry: Mapping[tuple[str, str], str] | None = None,
    path: str | Path | None = None,
) -> str:
    normalized_domain_code = _validate_domain_code(domain_code)
    normalized_prefix = str(prefix or "").strip().upper()
    ownership = (
        registry if registry is not None else load_prefix_ownership_registry(path)
    )
    try:
        return ownership[(normalized_domain_code, normalized_prefix)]
    except KeyError as exc:
        raise ValueError(
            f"prefix {normalized_prefix!r} is not registered in domain {normalized_domain_code!r}"
        ) from exc


def assert_prefix_owner_repo_name(
    domain_code: str,
    prefix: str,
    owner_repo_name: str,
    *,
    registry: Mapping[tuple[str, str], str] | None = None,
    path: str | Path | None = None,
) -> str:
    normalized_owner_repo_name = normalize_owner_repo_name(owner_repo_name)
    actual = resolve_prefix_owner_repo_name(
        domain_code,
        prefix,
        registry=registry,
        path=path,
    )
    if actual != normalized_owner_repo_name:
        raise ValueError(
            f"prefix {prefix!r} in domain {domain_code!r} is owned by "
            f"{actual!r}, not {normalized_owner_repo_name!r}"
        )
    return actual


@dataclass(frozen=True)
class GovernanceContext:
    """Loaded registry state for a single TapDB runtime context."""

    domain_code: str
    owner_repo_name: str
    domain_registry_path: Path
    prefix_ownership_registry_path: Path
    registered_domains: frozenset[str]
    domain_registry_metadata: Mapping[str, Mapping[str, object]]
    prefix_ownership: Mapping[tuple[str, str], str]
    governance_authorization: GovernanceAuthorization | None = None
    public_domain_registry_repository: str = MERIDIAN_REGISTRY_REPOSITORY
    public_domain_registry_version: str = MERIDIAN_REGISTRY_VERSION
    public_domain_registry_index_url: str = MERIDIAN_REGISTRY_INDEX_URL

    site: str | None = None
    registry_revision: str | None = None
    issuance_registry: IssuanceRegistry | None = field(default=None, repr=False)

    @classmethod
    def for_config(
        cls, cfg: Mapping[str, Any], profile: IssuanceProfile
    ) -> GovernanceContext:
        return cls.load(
            domain_code=cfg["domain_code"],
            owner_repo_name=cfg["owner_repo_name"],
            domain_registry_path=cfg["domain_registry_path"],
            prefix_ownership_registry_path=cfg["prefix_ownership_registry_path"],
            governance_authorization=cfg.get("governance_authorization"),
            issuance_profile=profile,
        )

    @classmethod
    def load(
        cls,
        *,
        domain_code: str,
        owner_repo_name: str,
        domain_registry_path: str | Path,
        prefix_ownership_registry_path: str | Path,
        issuance_profile: IssuanceProfile | Mapping[str, Any],
        governance_authorization: GovernanceAuthorization
        | Mapping[str, object]
        | None = None,
    ) -> GovernanceContext:
        from daylily_tapdb.issuance import IssuanceProfile

        profile = (
            issuance_profile
            if isinstance(issuance_profile, IssuanceProfile)
            else IssuanceProfile.from_mapping(issuance_profile)
        )
        authorization = GovernanceAuthorization.from_value(governance_authorization)
        domain_path = _resolved_path(domain_registry_path)
        owners_path = _resolved_path(prefix_ownership_registry_path)
        domain = _validate_domain_code(domain_code)
        issuer = normalize_owner_repo_name(owner_repo_name)
        snapshot = None
        if profile.version == 2:
            if authorization is None or not authorization.deployment_environment:
                raise EUIDGovernanceError(
                    "deployment_environment is required for issuance"
                )
            snapshot = load_issuance_registry(
                revision=profile.registry_revision,
                domain_registry_path=domain_path,
                prefix_ownership_registry_path=owners_path,
            )
            policies = snapshot.domains
            ownership = snapshot.assignments
            meridian_assert_registered_domain(
                profile.site, registry_metadata=policies, **authorization.to_dict()
            )
        else:
            policies = load_domain_registry_metadata(domain_path)
            ownership = load_prefix_ownership_registry(owners_path)
            if any(key[0] not in policies for key in ownership):
                raise EUIDGovernanceError(
                    "Prefix registry names an unregistered domain"
                )
            assert_registered_domain(
                domain,
                registry_metadata=policies,
                governance_authorization=authorization,
            )
        return cls(
            domain_code=domain,
            owner_repo_name=issuer,
            domain_registry_path=domain_path,
            prefix_ownership_registry_path=owners_path,
            registered_domains=frozenset(policies),
            domain_registry_metadata=MappingProxyType(
                {
                    key: MappingProxyType(dict(policy))
                    for key, policy in policies.items()
                }
            ),
            prefix_ownership=MappingProxyType(dict(ownership)),
            governance_authorization=authorization,
            site=profile.site,
            registry_revision=profile.registry_revision,
            issuance_registry=snapshot,
        )

    def require_prefix(self, prefix: str, *, owner: str | None = None) -> str:
        if self.issuance_registry is not None:
            if owner is not None and owner != self.owner_repo_name:
                raise EUIDGovernanceError(
                    "The selected issuer cannot delegate a SITE grant"
                )
            return self.issuance_registry.require_grant(
                self.site,
                prefix,
                self.owner_repo_name,
                **self.governance_authorization.to_dict(),
            )
        return assert_prefix_owner_repo_name(
            self.domain_code,
            prefix,
            self.owner_repo_name if owner is None else owner,
            registry=self.prefix_ownership,
        )

    def require_profile(self, profile: IssuanceProfile) -> None:
        """Authorize the effective allocators under one snapshot of the policy."""
        if (profile.site, profile.registry_revision) != (
            self.site,
            self.registry_revision,
        ):
            raise EUIDGovernanceError("Issuance profile and registry snapshot differ")
        if profile.role_prefixes is not None:
            for token in sorted(profile.role_prefixes.prefixes()):
                self.require_prefix(token)
            return
        for entity, prefix in profile.identity_prefixes().items():
            self.require_prefix(
                prefix,
                owner=profile.identity_prefix_owner(entity, self.owner_repo_name),
            )
        if profile.external_reference_prefix:
            self.require_prefix(profile.external_reference_prefix)

    def effective_policy(self) -> dict[str, Any]:
        """Nonsecret provenance for an operator plan. Never emits approval tokens."""
        site = self.site if self.site is not None else self.domain_code
        policy = self.domain_registry_metadata[site]
        return {
            "site": self.site,
            "registry_revision": self.registry_revision,
            "index_format": self.public_domain_registry_version,
            "policy": {
                key: policy[key]
                for key in ("status", "reserved_for", "non_production_policy")
                if key in policy
            },
            "deployment_environment": (
                self.governance_authorization.deployment_environment
                if self.governance_authorization
                else None
            ),
        }
