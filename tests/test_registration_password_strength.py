import unittest
from unittest.mock import patch

from app import _password_strength_level, app


class RegistrationPasswordStrengthTests(unittest.TestCase):
    def test_password_strength_levels_match_registration_minimum(self):
        self.assertEqual(_password_strength_level("abcdefgh"), 0)
        self.assertEqual(_password_strength_level("deporte2026"), 1)
        self.assertEqual(_password_strength_level("DeporteSeguro2026!"), 2)

    def test_registration_rejects_weak_password_before_user_lookup(self):
        client = app.test_client()
        with client.session_transaction() as session:
            session["_csrf_token"] = "test-token"

        with patch("app.get_user_by_email") as lookup:
            response = client.post(
                "/register",
                data={
                    "csrf_token": "test-token",
                    "name": "Test",
                    "email": "new-user@example.test",
                    "password": "abcdefgh",
                },
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("La contraseña es poco segura".encode(), response.data)
        lookup.assert_not_called()

    def test_registration_accepts_medium_password(self):
        client = app.test_client()
        with client.session_transaction() as session:
            session["_csrf_token"] = "test-token"

        with (
            patch("app.get_user_by_email", return_value=None),
            patch("app.db_firestore") as firestore_db,
        ):
            response = client.post(
                "/register",
                data={
                    "csrf_token": "test-token",
                    "name": "Test",
                    "email": "new-user@example.test",
                    "password": "deporte2026",
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/login"))
        firestore_db.collection.return_value.document.return_value.create.assert_called_once()


if __name__ == "__main__":
    unittest.main()
