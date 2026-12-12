"""Private, one-way synchronization with a single owner-approved device."""

import base64
import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import uvicorn
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from ..auth import oidc
from ..auth.exam_mode import ExamBlocked, protection, require_unblocked
from ..auth.session import SessionManager
from ..core.responses import AccessDenied
from .access import require_extension, require_owner

app = FastAPI(
    docs_url=None, redoc_url=None, openapi_url=None, dependencies=[Depends(require_owner)]
)
manager = SessionManager()


@app.middleware("http")
async def private_response(request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/", response_class=PlainTextResponse)
def connected():
    return "Signed in to LMS Telkom Sync. Buka kembali ekstensi."


class Device(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_key: Annotated[str, Field(min_length=300, max_length=800)]


class Sync(Device):
    nonce: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


def device_path() -> Path:
    return oidc.CONFIG_PATH.with_name("device.pub")


def parse_key(encoded: str) -> rsa.RSAPublicKey:
    try:
        key = serialization.load_der_public_key(base64.b64decode(encoded, validate=True))
    except (ValueError, UnsupportedAlgorithm):
        raise HTTPException(400, "Invalid device key") from None
    if (
        not isinstance(key, rsa.RSAPublicKey)
        or key.key_size != 3072
        or key.public_numbers().e != 65537
    ):
        raise HTTPException(400, "Expected a 3072-bit RSA device key")
    return key


@app.post("/v1/status", dependencies=[Depends(require_extension)])
def status():
    block = protection()
    if block:
        return asdict(block)
    return {"code": "READY" if device_path().is_file() else "PAIR_REQUIRED"}


@app.post("/v1/pair", dependencies=[Depends(require_extension)])
def pair(device: Device):
    parse_key(device.public_key)
    with manager.cache.lock():
        if block := protection():
            return asdict(block)
        path = device_path()
        if not path.exists():
            with path.open("x", encoding="ascii") as f:
                f.write(device.public_key)
        if path.read_text(encoding="ascii") != device.public_key:
            return {"code": "DEVICE_MISMATCH"}
    return {"code": "READY"}


@app.post("/v1/sync", dependencies=[Depends(require_extension)])
def sync(device: Sync):
    key = parse_key(device.public_key)
    try:
        require_unblocked()
        path = device_path()
        if not path.exists():
            return {"code": "PAIR_REQUIRED"}
        if path.read_text(encoding="ascii") != device.public_key:
            return {"code": "DEVICE_MISMATCH"}
        token = manager.validated_for_sync()
        if not token:
            return {"code": "SESSION_EXPIRED"}
        # Only the pinned browser can open this short-lived, request-bound response.
        payload = json.dumps(
            {"nonce": device.nonce, "expires": int(time.time()) + 30, "session": token}
        )
        sealed = key.encrypt(
            payload.encode(),
            padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )
        require_unblocked()
        return {"code": "READY", "sealed": base64.b64encode(sealed).decode("ascii")}
    except ExamBlocked as exc:
        return asdict(exc.block)
    except (AccessDenied, ValueError, OSError):
        return {"code": "VALIDATION_FAILED"}


def main():
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(os.getenv("LMS_SYNC_PORT", "8793")),
        access_log=False,
        proxy_headers=False,
    )
