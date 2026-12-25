"""Shared storage-layer exceptions for security-sensitive lifecycle operations."""


class SubjectErasureRequiredError(RuntimeError):
    """Raised when generic hard deletion would bypass subject-erasure controls.

    Subject-attributed memory rows must be removed through the dedicated
    SubjectErasureService workflow so trace evidence, tombstones, and signed
    receipts are handled together.
    """
