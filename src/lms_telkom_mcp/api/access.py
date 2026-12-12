"""Verify Cloudflare Access assertions again at the loopback origin."""

import os
import re
from functools import lru_cache

import jwt
from fastapi import Header, HTTPException

EXTENSION_ORIGIN = "chrome-extension://cfiheongejgkbkjopohjgfionhpbgepb"


@lru_cache(maxsize=1)
def verifier():
    team = os.environ.get("CF_ACCESS_TEAM", "")
    audience = os.environ.get("CF_ACCESS_AUD", "")
    owner = os.environ.get("CF_ACCESS_EMAIL", "")
    if not re.fullmatch(r"[a-z0-9-]+", team) or not audience or not owner:
        raise HTTPException(503, "Access configuration required")
    issuer = f"https://{team}.cloudflareaccess.com"
    keys = jwt.PyJWKClient(f"{issuer}/cdn-cgi/access/certs", timeout=5)
    return issuer, audience, owner, keys


def require_owner(cf_access_jwt_assertion: str | None = Header(None)) -> None:
    if not cf_access_jwt_assertion:
        raise HTTPException(401, "Sign in through Cloudflare Access")
    issuer, audience, owner, keys = verifier()
    try:
        key = keys.get_signing_key_from_jwt(cf_access_jwt_assertion)
        claims = jwt.decode(
            cf_access_jwt_assertion,
            key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "iat", "email"]},
        )
    except jwt.PyJWTError:
        raise HTTPException(403, "Invalid Access assertion") from None
    if claims["email"] != owner:
        raise HTTPException(403, "Owner access required")


def require_extension(origin: str | None = Header(None)) -> None:
    expected = EXTENSION_ORIGIN
    if "LMS_EXTENSION_ID" in os.environ:
        extension_id = os.environ["LMS_EXTENSION_ID"]
        if not re.fullmatch("[a-p]{32}", extension_id):
            raise HTTPException(503, "Invalid extension ID")
        expected = f"chrome-extension://{extension_id}"
    if origin != expected:
        raise HTTPException(403, "Use the paired extension")
