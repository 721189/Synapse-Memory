import logging
import os
from typing import Any, List, Optional

logger = logging.getLogger("SynapseEncryption")

try:
    from cryptography.fernet import Fernet
    HAS_CRYPTOGRAPHY = True
except ImportError:
    HAS_CRYPTOGRAPHY = False
    Fernet = None  # type: ignore[misc,assignment]


class KeyManagementProvider:
    """
    Durable encryption key manager with team-safe loading order.

    Resolution order (first configured source wins):
      1. `SYNAPSE_ENCRYPTION_KEYS` — comma-separated Fernet keys; the existing
         memory-store provider selects only the first key. This is not
         MultiFernet and does not provide multi-key decryption/rotation.
      2. `SYNAPSE_ENCRYPTION_KEY` — one raw 32-byte urlsafe-base64 Fernet key.
      3. `SYNAPSE_ENCRYPTION_KEY_B64_FILE` — path to a file containing ONLY the key.
         (The correct way to inject a secret in Docker/K8s without baking it
         into the image or leaving it in process args.)
      4. KMS/Vault provider hook: if `SYNAPSE_KMS_PROVIDER` is set, the matching
         loader below is invoked with `SYNAPSE_KMS_KEY_REF`. Unknown or
         misconfigured providers raise rather than silently falling back.
      5. Local keyfile (dev fallback): `SYNAPSE_KEY_FILE` (default `.synapse_key`).

    Production deployments MUST use (1), (2), (3), or (4). The local keyfile (5) is a
    convenience that must never back team/production data.
    """
    @staticmethod
    def get_encryption_keys(key_file: Optional[str] = None) -> List[bytes]:
        """Return the configured encryption keys, primary (encrypting) key first.

        Resolution order (first configured source wins):
          1. `SYNAPSE_ENCRYPTION_KEYS` — comma-separated list of urlsafe-base64
             Fernet keys. `get_encryption_key()` and the current
             `FernetEncryptionProvider` select only the first value. Additional
             values are returned by this helper but are **not** tried by the
             memory-store decrypt path. This does not implement MultiFernet or
             safe key rotation.
          2. `SYNAPSE_ENCRYPTION_KEY` — single key (backward compatible).
          3. `SYNAPSE_ENCRYPTION_KEY_B64_FILE` — path to a file containing ONE key.
          4. KMS/Vault provider hook (`SYNAPSE_KMS_PROVIDER` + `SYNAPSE_KMS_KEY_REF`).
          5. Local keyfile (dev fallback): `SYNAPSE_KEY_FILE` (default `.synapse_key`).
          6. Auto-generate and persist one durable key (dev only).

        Production deployments MUST use (1), (2), (3) or (4).
        """
        keys: List[bytes] = []

        # 1. Direct env key(s) — comma separated. The current store selects only the first.
        env_keys = os.environ.get("SYNAPSE_ENCRYPTION_KEYS")
        if env_keys:
            for k in env_keys.split(","):
                k = k.strip()
                if k:
                    keys.append(k.encode("utf-8"))

        # 2. Backward compatible single key.
        if not keys:
            env_key = os.environ.get("SYNAPSE_ENCRYPTION_KEY")
            if env_key:
                keys.append(env_key.strip().encode("utf-8"))

        # 3. Key-from-file (Docker secrets / K8s secret volume mount).
        if not keys:
            b64_file = os.environ.get("SYNAPSE_ENCRYPTION_KEY_B64_FILE")
            if b64_file:
                try:
                    with open(b64_file, "rb") as f:
                        file_key = f.read().strip()
                        if file_key:
                            logger.info("Loaded encryption key from SYNAPSE_ENCRYPTION_KEY_B64_FILE.")
                            keys.append(file_key)
                except OSError as e:
                    raise RuntimeError(
                        "Could not read the configured SYNAPSE_ENCRYPTION_KEY_B64_FILE."
                    ) from e
                if not file_key:
                    raise RuntimeError(
                        "The configured SYNAPSE_ENCRYPTION_KEY_B64_FILE is empty."
                    )

        # 4. KMS/Vault provider hook.
        if not keys:
            kms_provider = os.environ.get("SYNAPSE_KMS_PROVIDER")
            if kms_provider:
                kms_ref = os.environ.get("SYNAPSE_KMS_KEY_REF", "")
                loader = _KMS_LOADERS.get(kms_provider.lower())
                if loader is None:
                    raise RuntimeError(
                        f"Unknown SYNAPSE_KMS_PROVIDER '{kms_provider}'. "
                        f"Supported: {sorted(_KMS_LOADERS)}."
                    )
                logger.info(f"Loading encryption key via KMS provider '{kms_provider}'.")
                keys.append(loader(kms_ref))

        # Production deployments must use an explicitly managed source. A local
        # writable keyfile is not a safe fallback for replicas because each
        # instance may have a different filesystem or lifecycle.
        if not keys and os.environ.get("NODE_ENV", "").strip().lower() == "production":
            raise RuntimeError(
                "Production encryption requires SYNAPSE_ENCRYPTION_KEYS, "
                "SYNAPSE_ENCRYPTION_KEY, SYNAPSE_ENCRYPTION_KEY_B64_FILE, or "
                "SYNAPSE_KMS_PROVIDER. Local SYNAPSE_KEY_FILE fallback and "
                "automatic key generation are disabled."
            )

        # 5. Local dev fallback keyfile.
        if not keys:
            target_file = key_file or os.environ.get("SYNAPSE_KEY_FILE", ".synapse_key")
            if os.path.exists(target_file):
                try:
                    with open(target_file, "rb") as f:
                        file_key = f.read().strip()
                except OSError as e:
                    raise RuntimeError(
                        "Could not read the local development encryption keyfile."
                    ) from e
                if not file_key:
                    raise RuntimeError(
                        "The local development encryption keyfile is empty; refusing to replace it."
                    )
                keys.append(file_key)

        # 6. Generate a durable 32-byte urlsafe base64 key (dev only).
        if not keys:
            new_key = FernetEncryptionProvider.generate_key()
            target_file = key_file or os.environ.get("SYNAPSE_KEY_FILE", ".synapse_key")
            try:
                with open(target_file, "wb") as f:
                    f.write(new_key)
                os.chmod(target_file, 0o600)
            except OSError as e:
                raise RuntimeError(
                    "Could not persist the generated development encryption key; refusing an ephemeral key."
                ) from e
            keys.append(new_key)

        return keys

    @staticmethod
    def get_encryption_key(key_file: Optional[str] = None) -> bytes:
        return KeyManagementProvider.get_encryption_keys(key_file)[0]


def _kms_loader_aws(ref: str) -> bytes:
    """Load one exact 32-byte Fernet secret from an AWS KMS ciphertext blob."""
    try:
        import base64 as _b64
        import boto3  # type: ignore
    except ImportError as e:
        raise RuntimeError("SYNAPSE_KMS_PROVIDER=aws requires boto3 to be installed.") from e

    if not isinstance(ref, str) or not ref.strip():
        raise RuntimeError("SYNAPSE_KMS_KEY_REF must be a non-empty base64 KMS ciphertext blob.")
    try:
        ciphertext_blob = _b64.b64decode(ref.strip(), validate=True)
    except (TypeError, ValueError):
        raise RuntimeError(
            "SYNAPSE_KMS_KEY_REF must contain valid standard base64 ciphertext."
        ) from None
    if not ciphertext_blob:
        raise RuntimeError("SYNAPSE_KMS_KEY_REF decoded to an empty ciphertext blob.")

    region = (
        os.environ.get("SYNAPSE_KMS_REGION")
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
    )
    client = boto3.client("kms", region_name=region) if region else boto3.client("kms")
    response = client.decrypt(CiphertextBlob=ciphertext_blob)
    plaintext = response.get("Plaintext") if isinstance(response, dict) else None
    if not isinstance(plaintext, (bytes, bytearray)) or len(plaintext) != 32:
        raise RuntimeError(
            "AWS KMS must return exactly 32 bytes for the configured Fernet encryption key."
        )
    return _b64.urlsafe_b64encode(bytes(plaintext))


def _kms_loader_vault(ref: str) -> bytes:
    """HashiCorp Vault KV: reads the key field over HTTPS (hvac optional)."""
    try:
        import hvac  # type: ignore
    except ImportError as e:
        raise RuntimeError("SYNAPSE_KMS_PROVIDER=vault requires hvac to be installed.") from e
    addr = os.environ.get("VAULT_ADDR", "")
    token = os.environ.get("VAULT_TOKEN", "")
    field = os.environ.get("SYNAPSE_KMS_FIELD", "key")
    if not addr or not token or not ref:
        raise RuntimeError("vault KMS needs VAULT_ADDR, VAULT_TOKEN and SYNAPSE_KMS_KEY_REF (KV path).")
    client = hvac.Client(url=addr, token=token)
    secret = client.secrets.kv.v2.read_secret_version(path=ref)
    value = (secret.get("data", {}).get("data", {}) or {}).get(field, "")
    if not value:
        raise RuntimeError(f"Vault KV path '{ref}' has no '{field}' field.")
    return str(value).strip().encode("utf-8")


def _kms_loader_file(ref: str) -> bytes:
    """Alias of the key-file loader using an explicit path as the ref."""
    with open(ref, "rb") as f:
        return f.read().strip()


_KMS_LOADERS = {
    "aws": _kms_loader_aws,
    "vault": _kms_loader_vault,
    "file": _kms_loader_file,
}


# Aliases for backwards compatibility
FernetKeyManager = KeyManagementProvider


class FernetEncryptionProvider:
    """
    Encryption provider using Fernet symmetric authenticated encryption.
    Underlying specification: 128-bit AES in CBC mode with PKCS7 padding
    and HMAC-SHA256 authenticated encryption.
    """
    def __init__(self, key: Optional[bytes] = None):
        if key is None:
            self.key = KeyManagementProvider.get_encryption_key()
        elif isinstance(key, str):
            self.key = key.encode("utf-8")
        else:
            self.key = key

        self._cipher: Any = None
        if HAS_CRYPTOGRAPHY and Fernet is not None:
            self._cipher = Fernet(self.key)  # type: ignore[operator]

    @staticmethod
    def generate_key() -> bytes:
        if HAS_CRYPTOGRAPHY and Fernet is not None:
            return Fernet.generate_key()
        raise RuntimeError(
            "Key generation requires the `cryptography` package (Fernet). "
            "Install it with: pip install cryptography"
        )

    def encrypt(self, data: str) -> str:
        """Encrypts a string and returns a base64 encoded string."""
        if self._cipher is None:
            raise RuntimeError(
                "Encryption requires the `cryptography` package (Fernet). "
                "Install it with: pip install cryptography"
            )
        return self._cipher.encrypt(data.encode("utf-8")).decode("utf-8")

    def decrypt(self, encrypted_data: str) -> str:
        """Decrypts a base64 encoded string and returns the original string."""
        if self._cipher is None:
            raise RuntimeError(
                "Decryption requires the `cryptography` package (Fernet). "
                "Install it with: pip install cryptography"
            )
        try:
            return self._cipher.decrypt(
                encrypted_data.encode("utf-8")
            ).decode("utf-8")
        except Exception as e:
            raise ValueError("Decryption failed: invalid key or payload") from e


# Aliases for backwards compatibility
EncryptedMemoryStore = FernetEncryptionProvider
