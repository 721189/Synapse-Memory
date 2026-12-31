# Disposable content-encryption rotation restore drill

**Scope:** synthetic SQLite data only. This drill validates the content-key
rotation implementation; it does not authorize production key retirement.

## Automated regression

The release candidate includes
`sdk/python/tests/test_encryption_rotation_restore_drill.py`. It uses the
actual SQLite store, Fernet keyring and bounded rotation implementation.

The test exercises these recovery states:

1. Create synthetic records encrypted with the old key.
2. Take a pre-rotation SQLite backup, restore it into a separate database and
   verify that the old key can read all records.
3. Start rotation with the ordered `new,old` keyring and inject a failure in
   the second one-row batch.
4. Verify that the first batch remains committed and the failing batch remains
   unchanged and readable with the old key.
5. Resume with the same ordered keyring. Already-rotated fields are left
   unchanged; remaining fields are re-encrypted.
6. Run a dry-run verification with the new key alone and confirm that no
   fields need re-encryption.
7. Take a post-rotation backup, restore it separately and verify all records
   with the new key alone.
8. Confirm that the old key alone cannot decrypt the post-rotation database.

Run it from the repository root:

```bash
python -m pytest -q sdk/python/tests/test_encryption_rotation_restore_drill.py
```

The test is synthetic and does not read deployment credentials, production
databases, or operator key material.

## Operator acceptance before production use

The automated SQLite test is necessary but not sufficient. Before a customer
rotation is approved, the operations owner must perform a separate drill in an
isolated environment representative of the customer deployment:

- Use a sanitized disposable PostgreSQL database and its least-privilege
  runtime role; never point the drill at production.
- Preserve and restore the pre-rotation keyring with the pre-rotation backup.
- Confirm every writer uses the same ordered keyring and fence old-key-only
  writers before sweeping.
- Run dry-run, apply and new-key-only verification for each tenant.
- Simulate an interrupted run and resume from the same ordered keyring.
- Take and restore a post-rotation backup using only the new active key.
- Verify recovery against retained WAL/PITR, snapshots and replica copies.
- Record database/schema version, exact candidate commit, key fingerprints,
  row/field counts, timestamps, failures and reviewer sign-off. Never record
  key bytes, ciphertext, plaintext or customer identifiers in the report.

Old key material must remain protected and available for any retained backup,
WAL/PITR archive, replica or offline copy that may still contain old-key
ciphertext. A successful database scan alone is not evidence that historical
copies no longer require the old key.

## Exit criteria

The rotation gate remains open until:

- the automated regression passes on the exact release-candidate head;
- an isolated PostgreSQL backup/restore rotation drill passes;
- new-key-only recovery succeeds for all in-scope stores and retained recovery
  copies have an explicit key-custody plan;
- the operational owner approves the maintenance window, writer fencing,
  monitoring, rollback and key-retirement procedure; and
- an independent reviewer accepts the rotation boundary and evidence.

This drill does not rotate receipt-signing, tombstone, subject-reference,
tenant-context HMAC, API-key recovery, KMS master or infrastructure backup
encryption keys.
