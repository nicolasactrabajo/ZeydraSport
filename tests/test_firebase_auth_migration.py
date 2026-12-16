import json
import unittest
from io import BytesIO
from urllib.error import HTTPError, URLError

from firebase_auth_migration import (
    FirebaseAuthUnavailable,
    sign_in_with_firebase,
)


class FirebaseAuthSignInTests(unittest.TestCase):
    def test_sign_in_verifies_the_returned_id_token(self):
        response = BytesIO(json.dumps({"idToken": "token"}).encode("utf-8"))
        response.__enter__ = lambda: response
        response.__exit__ = lambda *_args: None
        verified = []

        def verify(token):
            verified.append(token)
            return {"uid": "stable-user-id"}

        claims = sign_in_with_firebase(
            "user@example.test",
            "password",
            "test-api-key",
            verify,
            opener=lambda *_args, **_kwargs: response,
        )
        self.assertEqual(claims["uid"], "stable-user-id")
        self.assertEqual(verified, ["token"])

    def test_invalid_credentials_are_not_treated_as_service_outages(self):
        error_body = json.dumps({
            "error": {"message": "INVALID_LOGIN_CREDENTIALS"}
        }).encode("utf-8")

        def reject_credentials(*_args, **_kwargs):
            raise HTTPError(
                "https://identitytoolkit.googleapis.com/",
                400,
                "Bad Request",
                {},
                BytesIO(error_body),
            )

        result = sign_in_with_firebase(
            "user@example.test",
            "wrong",
            "test-api-key",
            lambda _token: self.fail("Invalid credentials must not verify a token."),
            opener=reject_credentials,
        )
        self.assertIsNone(result)

    def test_network_failure_is_explicit_and_does_not_leak_the_api_key(self):
        def fail_network(*_args, **_kwargs):
            raise URLError("offline")

        with self.assertRaises(FirebaseAuthUnavailable) as raised:
            sign_in_with_firebase(
                "user@example.test",
                "password",
                "test-api-key",
                lambda _token: None,
                opener=fail_network,
            )
        self.assertNotIn("test-api-key", str(raised.exception))

    def test_unverifiable_id_token_fails_closed(self):
        response = BytesIO(json.dumps({"idToken": "invalid"}).encode("utf-8"))
        response.__enter__ = lambda: response
        response.__exit__ = lambda *_args: None

        with self.assertRaises(FirebaseAuthUnavailable):
            sign_in_with_firebase(
                "user@example.test",
                "password",
                "test-api-key",
                lambda _token: (_ for _ in ()).throw(ValueError("invalid token")),
                opener=lambda *_args, **_kwargs: response,
            )


if __name__ == "__main__":
    unittest.main()
