#!/usr/bin/env python3
"""Mint short-lived GitHub App installation tokens on an EC2 node."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path

CONFIG_PATH = Path.home() / ".config/agentscompare/github-app.json"
CACHE_PATH = Path.home() / ".cache/agentscompare/github-app-token.json"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_jwt(client_id: str, key_path: Path) -> str:
    now = int(time.time())
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {"iat": now - 60, "exp": now + 540, "iss": client_id}
    payload = b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode()
    signature = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
        input=signing_input,
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout
    return f"{signing_input.decode()}.{b64url(signature)}"


def github_json(path: str, jwt: str, method: str = "GET") -> dict:
    request = urllib.request.Request(
        f"https://api.github.com{path}",
        method=method,
        headers={
            "Authorization": f"Bearer {jwt}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "agentscompare-fleet",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def mint_token(config: dict) -> tuple[str, float]:
    jwt = make_jwt(config["client_id"], Path(config["key_path"]))
    data = github_json(
        f"/app/installations/{config['installation_id']}/access_tokens", jwt, method="POST"
    )
    expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
    return data["token"], expires_at


def get_token() -> str:
    config = json.loads(CONFIG_PATH.read_text())
    if CACHE_PATH.exists():
        cached = json.loads(CACHE_PATH.read_text())
        if cached.get("expires_at", 0) - time.time() > 300:
            return cached["token"]

    token, expires_at = mint_token(config)
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(CACHE_PATH.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=CACHE_PATH.parent, prefix=".token.")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump({"token": token, "expires_at": expires_at}, stream)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CACHE_PATH)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return token


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in {"token", "login"}:
        raise SystemExit("usage: github_app_token.py token")
    sys.stdout.write(get_token())


if __name__ == "__main__":
    main()
