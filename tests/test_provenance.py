import hashlib
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone, tzinfo

from anachron.provenance import (
    ObservationResult,
    ObservedRevision,
    ProvenanceError,
    SnapshotReport,
    SnapshotStatus,
    TrustedRevision,
    audit_snapshot,
    require_clean_snapshot,
)


def _digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _trusted(source_id: str, revision_id: str, known_at: datetime, content: bytes):
    return TrustedRevision(source_id, revision_id, known_at, _digest(content))


class _FoldZone(tzinfo):
    def utcoffset(self, value):
        return timedelta(hours=-4 if value is None or value.fold == 0 else -5)

    def dst(self, value):
        return timedelta(0)


class TestProvenance(unittest.TestCase):
    def test_exact_bytes_and_revised_same_logical_source_are_clean(self):
        cutoff = datetime(2026, 1, 2, tzinfo=timezone.utc)
        revisions = [
            _trusted("source-a", "old", datetime(2026, 1, 1, tzinfo=timezone.utc), b"old"),
            _trusted("source-a", "new", datetime(2026, 1, 2, tzinfo=timezone.utc), b"new"),
        ]
        report = audit_snapshot(
            [
                ObservedRevision("source-a", "old", b"old"),
                ObservedRevision("source-a", "new", b"new"),
            ],
            revisions=revisions,
            snapshot_at=cutoff,
        )
        self.assertEqual(
            report,
            SnapshotReport(
                (
                    ObservationResult(
                        "source-a", "old", SnapshotStatus.CLEAN, "known-before-cutoff"
                    ),
                    ObservationResult(
                        "source-a", "new", SnapshotStatus.CLEAN, "known-before-cutoff"
                    ),
                ),
                SnapshotStatus.CLEAN,
            ),
        )

    def test_tampered_and_absent_evidence_are_unverified(self):
        cutoff = datetime(2026, 1, 2, tzinfo=timezone.utc)
        revisions = [_trusted("source-a", "r1", cutoff, b"trusted")]
        report = audit_snapshot(
            [
                ObservedRevision("source-a", "r1", b"tampered"),
                ObservedRevision("source-a", "missing", b"trusted"),
                ObservedRevision(None, "r1", b"trusted"),
                ObservedRevision("source-a", "r1", None),
            ],
            revisions=revisions,
            snapshot_at=cutoff,
        )
        self.assertEqual(
            [row.status for row in report.observations],
            [SnapshotStatus.UNVERIFIED] * 4,
        )
        self.assertIsNone(report.observations[2].source_id)
        self.assertEqual(report.observations[3].revision_id, "r1")
        self.assertEqual(report.status, SnapshotStatus.UNVERIFIED)

    def test_known_late_is_late_even_when_bytes_match(self):
        report = audit_snapshot(
            [ObservedRevision("source-a", "r1", b"content")],
            revisions=[
                _trusted(
                    "source-a",
                    "r1",
                    datetime(2026, 1, 3, tzinfo=timezone.utc),
                    b"content",
                )
            ],
            snapshot_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        self.assertEqual(report.status, SnapshotStatus.LATE)

    def test_equality_offsets_and_dst_fold_are_compared_in_utc(self):
        equal = audit_snapshot(
            [ObservedRevision("source-a", "equal", b"x")],
            revisions=[
                _trusted(
                    "source-a",
                    "equal",
                    datetime(2026, 1, 2, 2, tzinfo=timezone(timedelta(hours=2))),
                    b"x",
                )
            ],
            snapshot_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        self.assertEqual(equal.status, SnapshotStatus.CLEAN)

        fold_zone = _FoldZone()
        fold = audit_snapshot(
            [ObservedRevision("source-a", "fold", b"x")],
            revisions=[
                _trusted(
                    "source-a",
                    "fold",
                    datetime(2026, 11, 1, 1, 30, tzinfo=fold_zone, fold=1),
                    b"x",
                )
            ],
            snapshot_at=datetime(2026, 11, 1, 1, 30, tzinfo=fold_zone, fold=0),
        )
        self.assertEqual(fold.status, SnapshotStatus.LATE)

    def test_malformed_trusted_rows_duplicate_keys_and_naive_times_fail_closed(self):
        cutoff = datetime(2026, 1, 2, tzinfo=timezone.utc)
        naive = cutoff.replace(tzinfo=None)
        cases = (
            [_trusted("source-a", "r1", naive, b"x")],
            [
                _trusted(
                    "source-a", "r1", datetime(2026, 1, 1, tzinfo=timezone.utc), b"x"
                ),
                _trusted(
                    "source-a", "r1", datetime(2026, 1, 2, tzinfo=timezone.utc), b"x"
                ),
            ],
            [
                TrustedRevision(
                    "source-a", "r1", datetime(2026, 1, 1, tzinfo=timezone.utc), "sha256:BAD"
                )
            ],
            [object()],
        )
        for revisions in cases:
            with self.subTest(revisions=revisions), self.assertRaises(ProvenanceError):
                audit_snapshot(
                    [],
                    revisions=revisions,
                    snapshot_at=cutoff,
                )
        with self.assertRaises(ProvenanceError):
            audit_snapshot([], revisions=[], snapshot_at=naive)

    def test_mixed_precedence_empty_and_fail_closed_usage(self):
        cutoff = datetime(2026, 1, 2, tzinfo=timezone.utc)
        report = audit_snapshot(
            [
                ObservedRevision("source-a", "clean", b"clean"),
                ObservedRevision("source-a", "late", b"late"),
                ObservedRevision("source-a", "unknown", b"unknown"),
            ],
            revisions=[
                _trusted("source-a", "clean", cutoff, b"clean"),
                _trusted("source-a", "late", cutoff + timedelta(seconds=1), b"late"),
            ],
            snapshot_at=cutoff,
        )
        self.assertEqual(
            [row.status for row in report.observations],
            [SnapshotStatus.CLEAN, SnapshotStatus.LATE, SnapshotStatus.UNVERIFIED],
        )
        self.assertEqual(report.status, SnapshotStatus.UNVERIFIED)
        with self.assertRaises(ProvenanceError):
            require_clean_snapshot(
                [ObservedRevision("source-a", "late", b"late")],
                revisions=[
                    _trusted(
                        "source-a", "late", cutoff + timedelta(seconds=1), b"late"
                    )
                ],
                snapshot_at=cutoff,
            )
        clean_report = require_clean_snapshot(
            [ObservedRevision("source-a", "clean", b"clean")],
            revisions=[_trusted("source-a", "clean", cutoff, b"clean")],
            snapshot_at=cutoff,
        )
        self.assertTrue(clean_report.is_clean)

        empty = audit_snapshot([], revisions=[], snapshot_at=cutoff)
        self.assertEqual(empty.observations, ())
        self.assertEqual(empty.status, SnapshotStatus.UNVERIFIED)
        with self.assertRaises(ProvenanceError):
            require_clean_snapshot([], revisions=[], snapshot_at=cutoff)

    def test_audit_types_are_frozen(self):
        revision = _trusted(
            "source-a", "r1", datetime(2026, 1, 1, tzinfo=timezone.utc), b"x"
        )
        with self.assertRaises(FrozenInstanceError):
            revision.source_id = "other"


if __name__ == "__main__":
    unittest.main()
