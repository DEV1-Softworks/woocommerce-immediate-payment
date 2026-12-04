"""Creates the KMS key of the local KMS emulator, under the alias the backend is given.

In AWS the key comes from CDK and the functions receive its ARN. The emulator starts empty,
so the local adapter creates a key the first time and finds it by alias from then on.
"""

from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_kms import KMSClient

ALIAS_PREFIX = "alias/"


def ensure_key(client: "KMSClient", alias: str) -> bool:
    """Create a symmetric key with this alias if none has it. Returns whether it was created."""
    if not alias.startswith(ALIAS_PREFIX) or alias == ALIAS_PREFIX:
        raise ValueError(f"the local key is found by alias: expected '{ALIAS_PREFIX}<name>'")
    try:
        client.describe_key(KeyId=alias)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != "NotFoundException":
            raise
    else:
        return False

    key = client.create_key(
        Description="Local stand-in for the store credentials key",
        KeyUsage="ENCRYPT_DECRYPT",
        KeySpec="SYMMETRIC_DEFAULT",
    )
    client.create_alias(AliasName=alias, TargetKeyId=key["KeyMetadata"]["KeyId"])
    return True
