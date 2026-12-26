import base64
import json

import pytest

from synapse_memory.compliance.subject_reference import (
    SubjectReferenceConfigurationError,
    SubjectReferenceKeyring,
)


def test_reference_is_deterministic_and_tenant_scoped():
    keyring = SubjectReferenceKeyring({"v1": b"a" * 32}, "v1", tombstone_key=b"t" * 32)
    first = keyring.derive("tenant-a", "external-subject-42")
    assert first == keyring.derive("tenant-a", "external-subject-42")
    assert first != keyring.derive("tenant-b", "external-subject-42")
    assert first != keyring.derive("tenant-a", "external-subject-43")
    assert SubjectReferenceKeyring.is_reference(first)
    assert "external-subject-42" not in first


def test_candidates_cover_current_and_retained_key_versions():
    keyring = SubjectReferenceKeyring(
        {"v1": b"a" * 32, "v2": b"b" * 32}, "v2"
    )
    candidates = keyring.derive_candidates("tenant-a", "subject-1")
    assert candidates[0].startswith("v2:")
    assert candidates[1].startswith("v1:")
    assert len(candidates) == 2
    assert keyring.derive("tenant-a", "subject-1") == candidates[0]


def test_rejects_missing_or_short_key_material():
    with pytest.raises(ValueError):
        SubjectReferenceKeyring({}, "v1")
    with pytest.raises(ValueError):
        SubjectReferenceKeyring({"v1": b"short"}, "v1")
    with pytest.raises(ValueError):
        SubjectReferenceKeyring({"v1": b"a" * 32}, "v2")


def test_rejects_invalid_subject_and_tenant_inputs():
    keyring = SubjectReferenceKeyring({"v1": b"a" * 32}, "v1")
    for tenant, subject in (("", "subject"), ("tenant", ""), ("tenant\x00x", "subject"), ("tenant", "x\x00y")):
        with pytest.raises(ValueError):
            keyring.derive(tenant, subject)


def test_loads_explicit_base64_environment_keyring():
    secret = base64.b64encode(b"k" * 32).decode("ascii")
    keyring = SubjectReferenceKeyring.from_env({
        "SYNAPSE_SUBJECT_REF_KEYS": json.dumps({"v1": secret}),
        "SYNAPSE_SUBJECT_REF_CURRENT_VERSION": "v1",
        "SYNAPSE_SUBJECT_TOMBSTONE_KEY": base64.b64encode(b"t" * 32).decode("ascii"),
    })
    assert keyring.derive("tenant", "subject").startswith("v1:")


def test_tombstone_reference_is_stable_across_subject_key_rotation():
    old = SubjectReferenceKeyring({"v1": b"a" * 32}, "v1", tombstone_key=b"t" * 32)
    rotated = SubjectReferenceKeyring(
        {"v1": b"a" * 32, "v2": b"b" * 32}, "v2", tombstone_key=b"t" * 32
    )
    first = old.derive_tombstone_ref("tenant-a", "subject-1")
    assert first == rotated.derive_tombstone_ref("tenant-a", "subject-1")
    assert first != rotated.derive_tombstone_ref("tenant-b", "subject-1")
    assert SubjectReferenceKeyring.is_tombstone_reference(first)


def test_tombstone_reference_requires_dedicated_stable_key():
    keyring = SubjectReferenceKeyring({"v1": b"a" * 32}, "v1")
    with pytest.raises(SubjectReferenceConfigurationError):
        keyring.derive_tombstone_ref("tenant-a", "subject-1")


def test_tombstone_key_must_be_independent_of_subject_reference_keys():
    shared_key = b"shared-subject-and-tombstone-key-32"
    with pytest.raises(ValueError, match="must be independent"):
        SubjectReferenceKeyring(
            {"v1": shared_key},
            "v1",
            tombstone_key=shared_key,
        )


def test_environment_keyring_requires_stable_tombstone_key():
    secret = base64.b64encode(b"k" * 32).decode("ascii")
    with pytest.raises(SubjectReferenceConfigurationError, match="TOMBSTONE_KEY"):
        SubjectReferenceKeyring.from_env({
            "SYNAPSE_SUBJECT_REF_KEYS": json.dumps({"v1": secret}),
            "SYNAPSE_SUBJECT_REF_CURRENT_VERSION": "v1",
        })


def test_environment_keyring_has_no_implicit_fallback():
    with pytest.raises(SubjectReferenceConfigurationError):
        SubjectReferenceKeyring.from_env({})

def test_environment_keyring_rejects_duplicate_version_labels():
    secret = base64.b64encode(b"k" * 32).decode("ascii")
    duplicate_map = (
        '{"v1":"' + secret + '","v1":"' + secret + '"}'
    )
    with pytest.raises(SubjectReferenceConfigurationError):
        SubjectReferenceKeyring.from_env({
            "SYNAPSE_SUBJECT_REF_KEYS": duplicate_map,
            "SYNAPSE_SUBJECT_REF_CURRENT_VERSION": "v1",
            "SYNAPSE_SUBJECT_TOMBSTONE_KEY": base64.b64encode(
                b"t" * 32
            ).decode("ascii"),
        })
