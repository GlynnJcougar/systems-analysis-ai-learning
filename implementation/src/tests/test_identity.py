import io
import json
import base64
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from uuid import UUID

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from tasting_project.identity import (
    IdentityProviderUnavailable,
    InvalidIdentity,
    verify_access_token,
)


class IdentityVerificationTests(SimpleTestCase):
    def token(self, subject, anonymous=True):
        claims = {
            "sub": subject, "is_anonymous": anonymous,
            "session_id": "66c0e0a1-8036-43f1-bf04-5be4060730d0",
        }
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"header.{payload}.signature"

    @patch("tasting_project.identity.build_opener")
    def test_identity_is_verified_by_supabase(self, build_opener):
        # S-012, S-015, S-017: do not trust unverified client claims.
        subject = "05c0e0a1-8036-43f1-bf04-5be4060730d0"
        response = io.BytesIO(json.dumps({"id": subject, "is_anonymous": True}).encode())
        open_request = build_opener.return_value.open
        open_request.return_value.__enter__.return_value = response
        token = self.token(subject)
        user = verify_access_token("https://example.test", "public-key", token)
        self.assertEqual(user.subject, UUID(subject))
        self.assertTrue(user.is_anonymous)
        request = open_request.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/auth/v1/user")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {token}")
        self.assertEqual(request.get_header("Apikey"), "public-key")

    @patch("tasting_project.identity.build_opener")
    def test_provider_rejection_and_outage_are_distinct(self, build_opener):
        open_request = build_opener.return_value.open
        open_request.side_effect = HTTPError("https://example.test", 401, "Denied", {}, None)
        with self.assertRaises(InvalidIdentity):
            verify_access_token("https://example.test", "public-key", "one.two.three")
        open_request.side_effect = URLError("unavailable")
        with self.assertRaises(IdentityProviderUnavailable):
            verify_access_token("https://example.test", "public-key", "one.two.three")

    @patch("tasting_project.identity.build_opener")
    def test_invalid_claims_and_unsafe_provider_urls_fail_closed(self, build_opener):
        build_opener.return_value.open.return_value.__enter__.return_value = io.BytesIO(
            b'{"id":"invalid","is_anonymous":true}'
        )
        with self.assertRaises(IdentityProviderUnavailable):
            verify_access_token("https://example.test", "public-key", "one.two.three")
        with self.assertRaises(ImproperlyConfigured):
            verify_access_token("http://example.test", "public-key", "one.two.three")
        with self.assertRaises(InvalidIdentity):
            verify_access_token("https://example.test", "public-key", "not-a-token")
        build_opener.return_value.open.return_value.__enter__.return_value = io.BytesIO(
            b'{"id":123,"is_anonymous":true}'
        )
        with self.assertRaises(IdentityProviderUnavailable):
            verify_access_token("https://example.test", "public-key", "one.two.three")
