"""One-time transfer from a systemd credential to private refreshable state."""
import json
import os
from pathlib import Path


def seed(source, target):
    if target.exists():
        raise FileExistsError("existing session must be preserved")
    raw = source.read_bytes()
    record = json.loads(raw)
    if not all(isinstance(record.get(k), str) and record[k] for k in ("access_token", "refresh_token")):
        raise ValueError("incomplete login")
    with target.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())


if __name__ == "__main__":
    seed(Path(os.environ["CREDENTIALS_DIRECTORY"])/"chatgpt_seed",
         Path("/var/lib/forge-litellm/auth.json"))
