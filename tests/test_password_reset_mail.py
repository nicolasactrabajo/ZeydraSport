import os
import smtplib
import unittest
from unittest.mock import MagicMock, patch

from app import (
    app,
    _password_reset_mail_error_detail,
    _password_reset_mail_missing_settings,
    _send_password_reset_code,
)


class PasswordResetMailConfigurationTests(unittest.TestCase):
    def test_missing_server_and_sender_are_reported(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                _password_reset_mail_missing_settings(),
                ["MAIL_SERVER", "MAIL_DEFAULT_SENDER"],
            )

    def test_username_and_password_must_be_configured_together(self):
        with patch.dict(
            os.environ,
            {
                "MAIL_SERVER": "smtp.example.test",
                "MAIL_DEFAULT_SENDER": "noreply@example.test",
                "MAIL_USERNAME": "mailer",
            },
            clear=True,
        ):
            self.assertEqual(
                _password_reset_mail_missing_settings(),
                ["MAIL_USERNAME/MAIL_PASSWORD (ambos o ninguno)"],
            )

    def test_placeholders_are_not_accepted_as_real_mail_settings(self):
        with patch.dict(
            os.environ,
            {
                "MAIL_SERVER": "smtp.example.invalid",
                "MAIL_DEFAULT_SENDER": "no-reply@example.invalid",
                "MAIL_USERNAME": "REEMPLAZAR_CON_USUARIO_SMTP",
                "MAIL_PASSWORD": "REEMPLAZAR_CON_CONTRASENA_DE_APLICACION",
            },
            clear=True,
        ):
            self.assertEqual(
                _password_reset_mail_missing_settings(),
                [
                    "MAIL_SERVER",
                    "MAIL_DEFAULT_SENDER",
                    "MAIL_USERNAME/MAIL_PASSWORD (reemplazar placeholders)",
                ],
            )

    def test_real_mailtrap_sandbox_settings_are_accepted(self):
        with patch.dict(
            os.environ,
            {
                "MAIL_SERVER": "sandbox.smtp.mailtrap.io",
                "MAIL_PORT": "2525",
                "MAIL_USE_TLS": "true",
                "MAIL_USE_SSL": "false",
                "MAIL_USERNAME": "sandbox-user",
                "MAIL_PASSWORD": "sandbox-password",
                "MAIL_DEFAULT_SENDER": "ZeydraSport <noreply@zeydrasport.cl>",
            },
            clear=True,
        ):
            self.assertEqual(_password_reset_mail_missing_settings(), [])

    def test_live_mailtrap_settings_do_not_require_smtp(self):
        with patch.dict(
            os.environ,
            {
                "MAIL_PROVIDER": "live",
                "MAILTRAP_API_TOKEN": "real-live-token",
                "MAILTRAP_SENDER_EMAIL": "hello@demomailtrap.co",
                "MAILTRAP_SENDER_NAME": "ZeydraSport",
            },
            clear=True,
        ):
            self.assertEqual(_password_reset_mail_missing_settings(), [])

    def test_live_mailtrap_settings_report_missing_api_fields(self):
        with patch.dict(
            os.environ,
            {"MAIL_PROVIDER": "live"},
            clear=True,
        ):
            self.assertEqual(
                _password_reset_mail_missing_settings(),
                [
                    "MAILTRAP_API_TOKEN",
                    "MAILTRAP_SENDER_EMAIL",
                    "MAILTRAP_SENDER_NAME",
                ],
            )

    def test_live_mailtrap_uses_sdk_with_recipient_and_code(self):
        with patch.dict(
            os.environ,
            {
                "MAIL_PROVIDER": "live",
                "MAILTRAP_API_TOKEN": "real-live-token",
                "MAILTRAP_SENDER_EMAIL": "hello@demomailtrap.co",
                "MAILTRAP_SENDER_NAME": "ZeydraSport",
            },
            clear=True,
        ), patch("app.MailtrapClient") as client_factory, patch(
            "app.Address"
        ) as address_factory, patch("app.Mail") as mail_factory:
            client = client_factory.return_value
            sender = address_factory.return_value
            recipient = MagicMock()
            address_factory.side_effect = [sender, recipient]

            _send_password_reset_code("user@example.test", "123456")

        client_factory.assert_called_once_with(token="real-live-token")
        address_factory.assert_any_call(
            email="hello@demomailtrap.co",
            name="ZeydraSport",
        )
        address_factory.assert_any_call(email="user@example.test")
        mail_factory.assert_called_once()
        mail_args = mail_factory.call_args.kwargs
        self.assertEqual(mail_args["sender"], sender)
        self.assertEqual(mail_args["to"], [recipient])
        self.assertIn("123456", mail_args["text"])
        client.send.assert_called_once_with(mail_factory.return_value)

    def test_mailtrap_api_token_is_redacted_from_error_details(self):
        token = "secret-live-token"
        with patch.dict(
            os.environ,
            {"MAILTRAP_API_TOKEN": token},
            clear=True,
        ):
            detail = _password_reset_mail_error_detail(
                RuntimeError(f"request rejected for token {token}")
            )

        self.assertNotIn(token, detail)
        self.assertIn("[redacted]", detail)

    def test_tls_string_values_and_port_are_parsed_for_smtp(self):
        smtp = MagicMock()
        with patch.dict(
            os.environ,
            {
                "MAIL_SERVER": "smtp.example.test",
                "MAIL_DEFAULT_SENDER": "noreply@example.test",
                "MAIL_PORT": "587",
                "MAIL_USE_TLS": "True",
                "MAIL_USE_SSL": "False",
                "MAIL_USERNAME": "mailer",
                "MAIL_PASSWORD": "app-password",
            },
            clear=True,
        ), patch("app.smtplib.SMTP") as smtp_factory:
            smtp_factory.return_value.__enter__.return_value = smtp
            _send_password_reset_code("user@example.test", "123456")

        smtp_factory.assert_called_once_with("smtp.example.test", 587, timeout=10)
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with("mailer", "app-password")
        smtp.send_message.assert_called_once()

    def test_ssl_true_and_tls_false_use_implicit_tls_on_port_465(self):
        smtp = MagicMock()
        with patch.dict(
            os.environ,
            {
                "MAIL_SERVER": "smtp.example.test",
                "MAIL_DEFAULT_SENDER": "noreply@example.test",
                "MAIL_PORT": "465",
                "MAIL_USE_TLS": "False",
                "MAIL_USE_SSL": "True",
            },
            clear=True,
        ), patch("app.smtplib.SMTP_SSL") as smtp_ssl_factory:
            smtp_ssl_factory.return_value.__enter__.return_value = smtp
            _send_password_reset_code("user@example.test", "123456")

        smtp_ssl_factory.assert_called_once()
        self.assertEqual(smtp_ssl_factory.call_args.args[:2], ("smtp.example.test", 465))
        smtp.starttls.assert_not_called()
        smtp.send_message.assert_called_once()

    def test_smtp_port_outside_valid_range_is_rejected(self):
        with patch.dict(
            os.environ,
            {
                "MAIL_SERVER": "smtp.example.test",
                "MAIL_DEFAULT_SENDER": "noreply@example.test",
                "MAIL_PORT": "65536",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "entre 1 y 65535"):
                _send_password_reset_code("user@example.test", "123456")

    def test_delivery_failure_logs_error_detail_without_credentials(self):
        password = "test-app-password"
        with patch.dict(
            os.environ,
            {
                "MAIL_SERVER": "smtp.example.test",
                "MAIL_DEFAULT_SENDER": "noreply@example.test",
                "MAIL_USERNAME": "mailer@example.test",
                "MAIL_PASSWORD": password,
            },
            clear=True,
        ):
            client = app.test_client()
            with client.session_transaction() as session:
                session["_csrf_token"] = "test-token"

            with patch("app.get_user_by_email", return_value={
                "id": "user-1",
                "email": "user@example.test",
            }), patch("app._store_password_reset_code", return_value=True), patch(
                "app._send_password_reset_code",
                side_effect=smtplib.SMTPAuthenticationError(
                    535,
                    f"authentication rejected {password}".encode("utf-8"),
                ),
            ), self.assertLogs(app.logger, level="ERROR") as captured:
                response = client.post(
                    "/forgot-password",
                    data={"csrf_token": "test-token", "email": "user@example.test"},
                )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(any("535" in message for message in captured.output))
        self.assertTrue(any("authentication rejected" in message for message in captured.output))
        self.assertNotIn(password, "\n".join(captured.output))

    def test_forgot_password_shows_missing_settings_without_server_error(self):
        with patch.dict(os.environ, {}, clear=True):
            client = app.test_client()
            with client.session_transaction() as session:
                session["_csrf_token"] = "test-token"

            response = client.post(
                "/forgot-password",
                data={"csrf_token": "test-token", "email": "user@example.test"},
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"MAIL_SERVER", response.data)
        self.assertIn(b"MAIL_DEFAULT_SENDER", response.data)
        self.assertNotIn(
            b"La recuperaci\xc3\xb3n por correo no est\xc3\xa1 disponible",
            response.data,
        )


if __name__ == "__main__":
    unittest.main()
