"""Verify Supabase access tokens against the configured Auth service."""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from django.core.exceptions import ImproperlyConfigured


class InvalidIdentity(Exception):
    pass


class IdentityProviderUnavailable(Exception):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


@dataclass(frozen=True)
class VerifiedIdentity:
    subject: UUID
    is_anonymous: bool
    session_id: UUID


def verify_access_token(base_url, public_key, access_token):
    if not isinstance(base_url, str) or any(c in base_url for c in "\r\n\t"):
        raise ImproperlyConfigured("SUPABASE_URL must be a valid URL.")
    try:
        parts = urlsplit(base_url)
        hostname = parts.hostname
    except ValueError as exc:
        raise ImproperlyConfigured("SUPABASE_URL must be a valid URL.") from exc
    if (
        not hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or (
            parts.scheme != "https"
            and not (parts.scheme == "http" and hostname in ("localhost", "127.0.0.1", "::1"))
        )
    ):
        raise ImproperlyConfigured("SUPABASE_URL must be an HTTPS URL, or loopback HTTP for development.")
    if not isinstance(public_key, str) or not public_key or "\n" in public_key or "\r" in public_key:
        raise ImproperlyConfigured("A Supabase public API key is required.")
    if (
        not isinstance(access_token, str)
        or len(access_token) > 16384
        or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", access_token)
    ):
        raise InvalidIdentity("Invalid access token.")
    request = Request(
        f"{base_url.rstrip('/')}/auth/v1/user",
        headers={"apikey": public_key, "Authorization": f"Bearer {access_token}"},
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=10) as response:
            body = response.read(1048577)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise InvalidIdentity("Supabase rejected the access token.") from exc
        raise IdentityProviderUnavailable("Supabase Auth is unavailable.") from exc
    except (URLError, TimeoutError, OSError, HTTPException) as exc:
        raise IdentityProviderUnavailable("Supabase Auth is unavailable.") from exc
    if len(body) > 1048576:
        raise IdentityProviderUnavailable("Supabase returned an invalid response.")
    try:
        data = json.loads(body)
        subject_value = data["id"]
        anonymous = data["is_anonymous"]
        if not isinstance(subject_value, str) or type(anonymous) is not bool:
            raise ValueError("Invalid identity fields.")
        subject = UUID(subject_value)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
        raise IdentityProviderUnavailable("Supabase returned an invalid response.") from exc
    try:
        payload = access_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if UUID(claims["sub"]) != subject or claims["is_anonymous"] is not anonymous:
            raise ValueError("Identity claims do not match.")
        session_id = UUID(claims["session_id"])
    except (
        binascii.Error, json.JSONDecodeError, KeyError, TypeError, ValueError,
        AttributeError, UnicodeDecodeError,
    ) as exc:
        raise InvalidIdentity("Invalid verified token claims.") from exc
    return VerifiedIdentity(subject=subject, is_anonymous=anonymous, session_id=session_id)
