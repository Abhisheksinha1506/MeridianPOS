"""Data models for OTA update packages and applicability constraints."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


# Package IDs and file names become paths in the staging folder.
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_RESERVED_SUFFIXES = (".bak", ".new")


class UpdateStatus(str, Enum):
    STAGED = "staged"  # Copied to the staging folder. Nothing installs it.
    NOT_APPLICABLE = "not_applicable"
    FAILED = "failed"
    BAD_CHECKSUM = "bad_checksum"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class TargetConstraint:
    """Eligibility criteria for an update package."""

    markets: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)
    min_image_version: str = ""
    max_image_version: str = ""

    def matches(self, market: str, role: str, image_version: str) -> tuple[bool, str]:
        """Check whether a terminal satisfies this package's target constraints."""
        if self.markets and market not in self.markets:
            return False, f"Market '{market}' not in {self.markets}"
        if self.roles and role not in self.roles:
            return False, f"Role '{role}' not in {self.roles}"
        if self.min_image_version and _ver_tuple(image_version) < _ver_tuple(self.min_image_version):
            return False, f"Image {image_version} < min {self.min_image_version}"
        if self.max_image_version and _ver_tuple(image_version) > _ver_tuple(self.max_image_version):
            return False, f"Image {image_version} > max {self.max_image_version}"
        return True, "Eligible"


def _ver_tuple(ver: str) -> tuple[int, ...]:
    parts: list[int] = []
    for token in ver.split("."):
        try:
            parts.append(int(token))
        except ValueError:
            parts.append(0)
    return tuple(parts)


@dataclass(frozen=True)
class UpdatePackage:
    """Metadata and payload reference for a staged update package.

    Raises ValueError if package_id or filename is not a plain file name.
    """

    package_id: str
    version: str
    filename: str
    sha256: str
    requires_reboot: bool = False
    constraints: TargetConstraint = field(default_factory=TargetConstraint)

    def __post_init__(self) -> None:
        for name in (self.package_id, self.filename):
            if not _SAFE_NAME.fullmatch(name) or name.endswith(_RESERVED_SUFFIXES):
                raise ValueError(f"Unsafe name in update package: {name!r}")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UpdatePackage":
        """Build a package from a manifest entry."""
        constraints = TargetConstraint(**data.get("constraints", {}))
        return cls(**{**data, "constraints": constraints})
