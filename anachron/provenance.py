"""Fail-closed point-in-time provenance checks.

The trusted revision table is an authority supplied independently of the agent
trace.  An observed trace can therefore prove neither its own timestamp nor
its own digest: it is clean only when its bytes match a trusted revision and
that trusted revision was known by the snapshot cutoff.  This small boundary
is motivated by temporal-leakage audits such as `Temporal Leakage in
Date-Filtered Web Retrieval <https://arxiv.org/abs/2602.00758>`_ and
WorldReasoner <https://arxiv.org/abs/2606.11816>, without making any broader
assurance claim.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum


class ProvenanceError(ValueError):
    """Raised when a trusted provenance snapshot cannot be validated."""


class SnapshotStatus(str, Enum):
    """The fail-closed status of a revision observation or complete snapshot."""

    CLEAN = "clean"
    LATE = "late"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class TrustedRevision:
    """A revision record supplied by the trusted snapshot authority."""

    source_id: str
    revision_id: str
    known_at: datetime
    content_sha256: str


@dataclass(frozen=True, slots=True)
class ObservedRevision:
    """A revision and bytes observed in an agent trace.

    The annotations describe the valid shape.  Runtime validation is performed
    by :func:`audit_snapshot`, so missing or malformed trace evidence can be
    represented and reported as ``unverified`` rather than being trusted.
    """

    source_id: str
    revision_id: str
    content: bytes


@dataclass(frozen=True, slots=True)
class ObservationResult:
    """The retained status for one observed trace row."""

    source_id: str | None
    revision_id: str | None
    status: SnapshotStatus
    reason: str = ""


@dataclass(frozen=True, slots=True)
class SnapshotReport:
    """Immutable per-row results and the fail-closed overall status."""

    observations: tuple[ObservationResult, ...]
    status: SnapshotStatus

    @property
    def is_clean(self) -> bool:
        """Whether every observation was verified clean."""
        return self.status is SnapshotStatus.CLEAN


_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_STATUS_PRECEDENCE = {
    SnapshotStatus.CLEAN: 0,
    SnapshotStatus.LATE: 1,
    SnapshotStatus.UNVERIFIED: 2,
}


def _utc(value: object, label: str) -> datetime:
    if not isinstance(value, datetime):
        raise ProvenanceError(f"{label} must be an aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ProvenanceError(f"{label} must be an aware datetime")
    return value.astimezone(timezone.utc)


def _valid_text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _validate_trusted_revision(value: object) -> tuple[TrustedRevision, datetime]:
    if not isinstance(value, TrustedRevision):
        raise ProvenanceError("trusted revisions must be TrustedRevision values")
    if not _valid_text(value.source_id) or not _valid_text(value.revision_id):
        raise ProvenanceError("trusted revision identifiers must be nonempty text")
    known_at = _utc(value.known_at, "trusted revision known_at")
    if not isinstance(value.content_sha256, str) or not _SHA256.fullmatch(
        value.content_sha256
    ):
        raise ProvenanceError(
            "trusted revision content_sha256 must be sha256:<lowercase hex>"
        )
    return value, known_at


def _observed_status(
    observed: object,
    trusted: dict[tuple[str, str], tuple[TrustedRevision, datetime]],
    cutoff: datetime,
) -> ObservationResult:
    if not isinstance(observed, ObservedRevision):
        return ObservationResult(None, None, SnapshotStatus.UNVERIFIED, "invalid-observation")
    source_id = observed.source_id if _valid_text(observed.source_id) else None
    revision_id = observed.revision_id if _valid_text(observed.revision_id) else None
    if source_id is None or revision_id is None:
        return ObservationResult(
            source_id, revision_id, SnapshotStatus.UNVERIFIED, "missing-metadata"
        )
    if not isinstance(observed.content, bytes):
        return ObservationResult(
            source_id, revision_id, SnapshotStatus.UNVERIFIED, "missing-content"
        )
    trusted_row = trusted.get((source_id, revision_id))
    if trusted_row is None:
        return ObservationResult(
            source_id, revision_id, SnapshotStatus.UNVERIFIED, "unknown-revision"
        )
    revision, known_at = trusted_row
    if (
        "sha256:" + hashlib.sha256(observed.content).hexdigest()
        != revision.content_sha256
    ):
        return ObservationResult(
            source_id, revision_id, SnapshotStatus.UNVERIFIED, "content-mismatch"
        )
    status = (
        SnapshotStatus.CLEAN
        if known_at <= cutoff
        else SnapshotStatus.LATE
    )
    reason = (
        "known-before-cutoff"
        if status is SnapshotStatus.CLEAN
        else "known-after-cutoff"
    )
    return ObservationResult(source_id, revision_id, status, reason)


def audit_snapshot(
    observations: Iterable[object],
    *,
    revisions: Iterable[object],
    snapshot_at: datetime,
) -> SnapshotReport:
    """Audit observed bytes against an independently supplied revision table.

    Trusted rows are validated before any observation is classified.  Invalid
    trusted input is an error because proceeding would weaken the authority
    boundary.  Invalid or absent observed evidence is retained as
    ``unverified``.  Status precedence is ``unverified > late > clean``.
    """
    cutoff = _utc(snapshot_at, "snapshot_at")
    trusted: dict[tuple[str, str], tuple[TrustedRevision, datetime]] = {}
    try:
        trusted_rows = tuple(revisions)
    except TypeError as error:
        raise ProvenanceError("revisions must be iterable") from error
    for row in trusted_rows:
        revision, known_at = _validate_trusted_revision(row)
        key = (revision.source_id, revision.revision_id)
        if key in trusted:
            raise ProvenanceError("duplicate trusted revision key")
        trusted[key] = (revision, known_at)

    try:
        observed_rows = tuple(observations)
    except TypeError as error:
        raise ProvenanceError("observations must be iterable") from error
    results = tuple(
        _observed_status(row, trusted, cutoff) for row in observed_rows
    )
    overall = max(
        (row.status for row in results),
        key=_STATUS_PRECEDENCE.__getitem__,
        default=SnapshotStatus.UNVERIFIED,
    )
    return SnapshotReport(results, overall)


def require_clean_snapshot(
    observations: Iterable[object],
    *,
    revisions: Iterable[object],
    snapshot_at: datetime,
) -> SnapshotReport:
    """Re-audit and return a clean report, or raise :class:`ProvenanceError`."""
    report = audit_snapshot(
        observations, revisions=revisions, snapshot_at=snapshot_at
    )
    if report.status is not SnapshotStatus.CLEAN:
        raise ProvenanceError(
            f"snapshot is not clean: {report.status.value}"
        )
    return report
