import base64
import hashlib
import json
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from synapse_memory.compliance.erasure_receipt import (
    ErasureReceiptSigner,
    ReceiptVerificationError,
    build_receipt_payload,
    canonicalize_receipt_payload,
    verify_signed_receipt,
    subject_reference_set_sha256,
)


def _payload(previous=None):
    return build_receipt_payload(
        tenant_ref="tr1:" + "b" * 64,
        subject_ref="v1:" + "a" * 64,
        status="COMPLETED",
        memory_target={
            "target": "memory_store", "status": "VERIFIED",
            "attempted_count": 3, "deleted_count": 3, "remaining_count": 0,
            "lineage_references_removed": 2, "remaining_lineage_references": 0,
        },
        trace_target={
            "target": "agent_run_evidence", "status": "VERIFIED",
            "attempted_events": 2, "updated_events": 1,
            "evidence_removed": 3, "lineage_references_removed": 0, "remaining_hits": 0,
        },
        previous_receipt_hash=previous,
        requested_at=datetime(2026, 12, 21, tzinfo=timezone.utc),
        completed_at=datetime(2026, 12, 21, tzinfo=timezone.utc),
    )


def _private_seed_b64(private_key):
    from cryptography.hazmat.primitives import serialization

    raw = private_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return base64.b64encode(raw).decode("ascii")


def test_schema_v2_receipts_remain_verifiable():
    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    payload = _payload()
    payload["schema_version"] = 2
    payload["targets"][0].pop("lineage_references_removed")
    payload["targets"][0].pop("remaining_lineage_references")
    receipt = signer.sign(payload)
    verify_signed_receipt(
        receipt,
        signer._private_key.public_key(),
        expected_tenant_ref="tr1:" + "b" * 64,
    )


@pytest.mark.parametrize("invalid_value", [1.5, -1, True])
def test_memory_lineage_reference_count_must_be_non_negative_safe_integer(invalid_value):
    payload = _payload()
    payload["targets"][0]["lineage_references_removed"] = invalid_value
    with pytest.raises(ValueError, match="lineage_references_removed"):
        canonicalize_receipt_payload(payload)


def test_verified_memory_target_requires_zero_remaining_lineage_references():
    payload = _payload()
    payload["targets"][0]["remaining_lineage_references"] = 1
    with pytest.raises(ValueError, match="clean lineage"):
        canonicalize_receipt_payload(payload)


def test_sign_and_verify_receipt_with_ed25519():
    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    receipt = signer.sign(_payload())
    digest = verify_signed_receipt(receipt, signer._private_key.public_key())
    assert digest == hashlib.sha256(canonicalize_receipt_payload(receipt["payload"])).hexdigest()
    assert receipt["signature_algorithm"] == "Ed25519"


def test_signed_receipt_binds_tenant_reference():
    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    receipt = signer.sign(_payload())
    assert receipt["payload"]["tenant_ref"] == "tr1:" + "b" * 64
    receipt["payload"]["tenant_ref"] = "tr1:" + "c" * 64
    with pytest.raises(ReceiptVerificationError):
        verify_signed_receipt(receipt, signer._private_key.public_key())


def test_verifier_checks_expected_tenant_reference():
    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    receipt = signer.sign(_payload())
    expected = "tr1:" + "b" * 64
    verify_signed_receipt(
        receipt, signer._private_key.public_key(), expected_tenant_ref=expected
    )
    with pytest.raises(ReceiptVerificationError, match="expected tenant"):
        verify_signed_receipt(
            receipt,
            signer._private_key.public_key(),
            expected_tenant_ref="tr1:" + "c" * 64,
        )


def test_verifier_rejects_expected_tenant_for_legacy_v1_receipt():
    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    payload = _payload()
    payload["schema_version"] = 1
    payload.pop("tenant_ref")
    payload["targets"][0].pop("lineage_references_removed")
    payload["targets"][0].pop("remaining_lineage_references")
    receipt = signer.sign(payload)
    with pytest.raises(ReceiptVerificationError, match="schema-v1"):
        verify_signed_receipt(
            receipt,
            signer._private_key.public_key(),
            expected_tenant_ref="tr1:" + "b" * 64,
        )


def test_signature_verification_detects_payload_tampering():
    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    receipt = signer.sign(_payload())
    receipt["payload"]["status"] = "PARTIAL"
    with pytest.raises(ReceiptVerificationError):
        verify_signed_receipt(receipt, signer._private_key.public_key())


def test_verifier_checks_expected_chain_link():
    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    receipt = signer.sign(_payload(previous="b" * 64))
    with pytest.raises(ReceiptVerificationError, match="chain link"):
        verify_signed_receipt(
            receipt, signer._private_key.public_key(),
            expected_previous_hash="c" * 64,
        )


def test_signature_verification_detects_signing_key_id_tampering():
    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    receipt = signer.sign(_payload())
    receipt["signing_key_id"] = "different-key"
    with pytest.raises(ReceiptVerificationError):
        verify_signed_receipt(receipt, signer._private_key.public_key())


def test_receipt_schema_rejects_raw_subject_and_float_counts():
    payload = _payload()
    payload["subject_ref"] = "person@example.com"
    with pytest.raises(ValueError, match="subject_ref"):
        canonicalize_receipt_payload(payload)

    payload = _payload()
    payload["targets"][0]["deleted_count"] = 1.5
    with pytest.raises(ValueError, match="safe integer"):
        canonicalize_receipt_payload(payload)


def test_schema_v3_rejects_unbound_or_non_pseudonymous_tenant_reference():
    payload = _payload()
    payload["tenant_ref"] = "customer-123"
    with pytest.raises(ValueError, match="tenant_ref"):
        canonicalize_receipt_payload(payload)


@pytest.mark.parametrize("invalid_value", [1.5, -1, True])
def test_trace_lineage_reference_count_must_be_non_negative_safe_integer(invalid_value):
    payload = _payload()
    payload["targets"][1]["lineage_references_removed"] = invalid_value
    with pytest.raises(ValueError, match="lineage_references_removed"):
        canonicalize_receipt_payload(payload)


def test_signing_key_environment_requires_explicit_32_byte_seed():
    seed = base64.b64encode(b"x" * 32).decode("ascii")
    signer = ErasureReceiptSigner.from_env({
        "SYNAPSE_ERASURE_SIGNING_KEY_ID": "key-v1",
        "SYNAPSE_ERASURE_SIGNING_KEY": seed,
    })
    assert len(signer.public_key_bytes()) == 32


def test_offline_cli_verifies_saved_receipt_and_public_key(tmp_path):
    from synapse_memory.compliance.cli import main

    signer = ErasureReceiptSigner("signing-key-1", Ed25519PrivateKey.generate())
    receipt_path = tmp_path / "receipt.json"
    public_key_path = tmp_path / "public-key.txt"
    receipt_path.write_text(json.dumps(signer.sign(_payload())), encoding="utf-8")
    public_key_path.write_text(
        base64.b64encode(signer.public_key_bytes()).decode("ascii"),
        encoding="ascii",
    )
    expected_tenant = "tr1:" + "b" * 64
    assert main([
        str(receipt_path), "--public-key", str(public_key_path),
        "--expected-tenant-ref", expected_tenant,
    ]) == 0
    assert main([
        str(receipt_path), "--public-key", str(public_key_path),
        "--expected-tenant-ref", "tr1:" + "c" * 64,
    ]) == 1


def test_verified_receipt_targets_require_consistent_deletion_and_post_checks():
    payload = _payload()
    payload["targets"][0]["remaining_count"] = 1
    with pytest.raises(ValueError, match="complete deletion"):
        canonicalize_receipt_payload(payload)

    payload = _payload()
    payload["targets"][1]["remaining_hits"] = 1
    with pytest.raises(ValueError, match="clean post-check"):
        canonicalize_receipt_payload(payload)


def test_partial_receipt_cannot_claim_all_targets_verified_without_error():
    payload = _payload()
    payload["status"] = "PARTIAL"
    with pytest.raises(ValueError, match="incomplete target"):
        canonicalize_receipt_payload(payload)

def test_historical_verification_key_ring_survives_signing_key_rotation():
    old_private_key = Ed25519PrivateKey.generate()
    old_signer = ErasureReceiptSigner("signing-key-1", old_private_key)
    old_receipt = old_signer.sign(_payload())

    new_private_key = Ed25519PrivateKey.generate()
    verify_keys = {
        "signing-key-1": base64.b64encode(old_signer.public_key_bytes()).decode("ascii")
    }
    rotated_signer = ErasureReceiptSigner.from_env({
        "SYNAPSE_ERASURE_SIGNING_KEY_ID": "signing-key-2",
        "SYNAPSE_ERASURE_SIGNING_KEY": _private_seed_b64(new_private_key),
        "SYNAPSE_ERASURE_VERIFY_KEYS": json.dumps(verify_keys),
    })

    old_digest = verify_signed_receipt(
        old_receipt,
        rotated_signer.public_key_for(old_receipt["signing_key_id"]),
        expected_tenant_ref="tr1:" + "b" * 64,
    )
    new_receipt = rotated_signer.sign(_payload())
    assert old_digest == old_receipt["payload_sha256"]
    assert old_receipt["signing_key_id"] == "signing-key-1"
    assert new_receipt["signing_key_id"] == "signing-key-2"
    assert verify_signed_receipt(
        new_receipt,
        rotated_signer.public_key_for(new_receipt["signing_key_id"]),
    ) == new_receipt["payload_sha256"]


def test_verification_key_ring_rejects_duplicate_key_ids():
    private_key = Ed25519PrivateKey.generate()
    public_b64 = base64.b64encode(
        ErasureReceiptSigner("active", private_key).public_key_bytes()
    ).decode("ascii")
    with pytest.raises(RuntimeError, match="SYNAPSE_ERASURE_VERIFY_KEYS"):
        ErasureReceiptSigner.from_env({
            "SYNAPSE_ERASURE_SIGNING_KEY_ID": "active",
            "SYNAPSE_ERASURE_SIGNING_KEY": _private_seed_b64(private_key),
            "SYNAPSE_ERASURE_VERIFY_KEYS": (
                '{"retired":"' + public_b64 + '","retired":"' + public_b64 + '"}'
            ),
        })


def test_verification_key_ring_rejects_mismatched_active_key_id():
    active = Ed25519PrivateKey.generate()
    conflicting = Ed25519PrivateKey.generate()
    active_b64 = base64.b64encode(
        ErasureReceiptSigner("active", conflicting).public_key_bytes()
    ).decode("ascii")
    with pytest.raises(ValueError, match="conflicts"):
        ErasureReceiptSigner.from_env({
            "SYNAPSE_ERASURE_SIGNING_KEY_ID": "active",
            "SYNAPSE_ERASURE_SIGNING_KEY": base64.b64encode(
                active.private_bytes_raw()
            ).decode("ascii"),
            "SYNAPSE_ERASURE_VERIFY_KEYS": json.dumps({"active": active_b64}),
        })

def test_verification_key_ring_rejects_missing_historical_key():
    old_signer = ErasureReceiptSigner(
        "retired-key", Ed25519PrivateKey.generate()
    )
    new_signer = ErasureReceiptSigner(
        "active-key", Ed25519PrivateKey.generate()
    )
    with pytest.raises(ReceiptVerificationError, match="not configured"):
        new_signer.public_key_for(old_signer.key_id)

def test_schema_v5_receipt_signs_complete_scope_and_tombstone_reference():
    signer = ErasureReceiptSigner("signing-key-v5", Ed25519PrivateKey.generate())
    references = ("v2:" + "b" * 64, "v1:" + "a" * 64)
    digest = subject_reference_set_sha256(references)
    assert digest == subject_reference_set_sha256(tuple(reversed(references)))

    payload = _payload()
    payload["schema_version"] = 5
    payload["subject_refs_sha256"] = digest
    payload["tombstone_ref"] = "t1:" + "c" * 64
    receipt = signer.sign(payload)
    verify_signed_receipt(
        receipt,
        signer._private_key.public_key(),
        expected_tenant_ref="tr1:" + "b" * 64,
    )
    receipt["payload"]["subject_refs_sha256"] = "0" * 64
    with pytest.raises(ReceiptVerificationError):
        verify_signed_receipt(receipt, signer._private_key.public_key())

    receipt = signer.sign(payload)
    receipt["payload"]["tombstone_ref"] = "t1:" + "d" * 64
    with pytest.raises(ReceiptVerificationError):
        verify_signed_receipt(receipt, signer._private_key.public_key())


def test_subject_reference_set_digest_rejects_empty_or_duplicate_references():
    with pytest.raises(ValueError, match="unique versioned references"):
        subject_reference_set_sha256(())
    reference = "v1:" + "a" * 64
    with pytest.raises(ValueError, match="unique versioned references"):
        subject_reference_set_sha256((reference, reference))

