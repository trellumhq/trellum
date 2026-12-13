"""Resolve the selected cloud identity in a deadline-bound helper, outside Node."""
import json
import sys
from types import SimpleNamespace

from . import cloud
from .transport import TransportError


def resolve(config, timeout):
    if config.provider == "bedrock":
        credentials = cloud.aws_session(config, timeout).get_credentials()
        if credentials is None:
            raise TransportError("authentication", "Missing AWS credentials.")
        frozen = credentials.get_frozen_credentials()
        return {"credentials": {"accessKeyId": frozen.access_key, "secretAccessKey": frozen.secret_key,
                                "sessionToken": frozen.token or None}}
    if config.provider == "vertex":
        from google.auth.transport.requests import Request
        credentials = cloud.vertex_credentials(config, timeout)
        credentials.refresh(Request())
        return {"accessToken": credentials.token}
    if config.provider == "azure":
        token, credential = cloud.azure_auth(config, timeout)
        try:
            return {"accessToken": token()}
        finally:
            cloud._close(credential)
    raise TransportError("unsupported", "Unknown cloud provider.")


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.buffer.readline())
        auth = resolve(SimpleNamespace(**request["config"]), request["timeout"])
        print(json.dumps({"type": "credentials", "auth": auth}), flush=True)
    except Exception:
        # Never pass cloud exceptions or response bodies back to the caller.
        print(json.dumps({"type": "error", "status": 401}), flush=True)
