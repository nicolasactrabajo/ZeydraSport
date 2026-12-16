import hashlib
import hmac
import os
import sqlite3
import tempfile
import unittest
from io import BytesIO
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from flask import Flask, session
from werkzeug.datastructures import FileStorage

from opportunities import (
    MENTORSHIP_PLANS,
    SCHEMA_SQL,
    list_user_mentorships,
    mentorship_daily_metrics,
    _activate_checkout,
    _get_checkout,
    _upload_attachment,
    _update_checkout,
    _validate_opportunity,
    list_active_opportunities,
    opportunities_bp,
)


ROOT = Path(__file__).resolve().parents[1]


class OpportunityValidationTests(unittest.TestCase):
    def test_home_opportunities_include_only_active_items_in_deadline_order(self):
        scholarship = {
            "id": "scholarship-1",
            "title": "Beca",
            "end_date": "2026-12-20",
            "active_for_test": True,
        }
        mentorship = {
            "id": "mentorship-1",
            "title": "Mentoría",
            "end_date": "2026-12-10",
            "active_for_test": True,
        }
        draft = {
            "id": "draft",
            "title": "Borrador",
            "end_date": "2026-12-01",
            "active_for_test": False,
        }
        with patch(
            "opportunities._list_opportunities",
            side_effect=lambda kind, published_only: (
                [scholarship, draft] if kind == "scholarship" else [mentorship]
            ),
        ), patch(
            "opportunities._active",
            side_effect=lambda item: item["active_for_test"],
        ):
            result = list_active_opportunities()

        self.assertEqual([item["id"] for item in result], ["mentorship-1", "scholarship-1"])
        self.assertEqual([item["kind"] for item in result], ["mentorship", "scholarship"])

    def test_scholarship_requires_fields_and_ordered_dates(self):
        data, error = _validate_opportunity({
            "kind": "scholarship",
            "title": "Beca deportiva",
            "description": "Apoyo",
            "requirements": "Inscripción vigente",
            "benefits": "Financiamiento",
            "start_date": "2026-10-10",
            "end_date": "2026-10-01",
            "published": "on",
        })
        self.assertIsNone(data)
        self.assertIn("fechas", error)

    def test_mentorship_requires_mentor_and_valid_dates(self):
        data, error = _validate_opportunity({
            "kind": "mentorship",
            "title": "Entrenamiento",
            "description": "Orientación",
            "start_date": "2026-10-01",
            "end_date": "2026-11-01",
            "published": "on",
        })
        self.assertIsNone(data)
        self.assertIn("obligatorios", error)

    def test_valid_opportunity_keeps_only_kind_specific_fields(self):
        data, error = _validate_opportunity({
            "kind": "mentorship",
            "title": "Preparación física",
            "mentor_name": "Mentor/a",
            "description": "Orientación deportiva",
            "requirements": "Disponibilidad",
            "start_date": "2026-10-01",
            "end_date": "2026-11-01",
            "published": "on",
            "benefits": "not applicable",
        })
        self.assertIsNone(error)
        self.assertEqual(data["kind"], "mentorship")
        self.assertEqual(data["published"], 1)
        self.assertNotIn("benefits", data)

    def test_attachment_signature_is_checked_before_storage(self):
        upload = FileStorage(stream=BytesIO(b"not a PDF"), filename="evidence.pdf")
        with self.assertRaisesRegex(ValueError, "no coincide"):
            _upload_attachment(upload, "test-application")


class OpportunityFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "opportunities.db"
        self.users = {
            "admin": {"id": "admin", "name": "Admin", "email": "admin@example.test", "role": "admin"},
            "user-1": {"id": "user-1", "name": "Deportista", "email": "user@example.test", "role": "usuario"},
            "user-2": {"id": "user-2", "name": "Otro deportista", "email": "other@example.test", "role": "usuario"},
            "worker": {"id": "worker", "name": "Trabajador", "email": "worker@example.test", "role": "trabajador"},
        }
        self.admin_notifications = []
        self.user_notifications = []

        def connection():
            conn = sqlite3.connect(database_path)
            conn.row_factory = sqlite3.Row
            return conn

        self.app = Flask(
            __name__,
            template_folder=str(ROOT / "templates"),
            static_folder=str(ROOT / "static"),
        )
        self.app.secret_key = "test-only-key"
        self.app.jinja_env.filters["fecha"] = lambda value: value
        self.app.jinja_env.filters["fecha_hora"] = lambda value: value
        self.app.extensions["zeydra_opportunities"] = {
            "firestore": None,
            "use_firebase": False,
            "conn_db": connection,
            "get_user_by_id": lambda uid: self.users.get(str(uid)),
            "get_users_by_ids": lambda ids: {
                str(uid): self.users[str(uid)]
                for uid in ids if str(uid) in self.users
            },
            "notify_admins": lambda *args: self.admin_notifications.append(args),
            "notify_user": lambda *args: self.user_notifications.append(args),
        }
        self.app.context_processor(lambda: {
            "csrf_token": session.setdefault("_csrf_token", "test-csrf-token")
        })

        def placeholder():
            return ""

        for endpoint in (
            "inicio",
            "direct_messages", "gestionUser", "manage_clubs",
            "activity_promotions", "manage_labels", "my_clubs",
            "clubs", "my_profile", "notifications", "logout",
        ):
            self.app.add_url_rule(
                f"/test/{endpoint}",
                endpoint=endpoint,
                view_func=placeholder,
            )
        self.app.register_blueprint(opportunities_bp)
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _login_as(self, user_id):
        with self.client.session_transaction() as session:
            session["user_id"] = user_id
            session["_csrf_token"] = "test-csrf-token"

    def test_admin_can_publish_user_can_apply_and_status_notifies(self):
        self._login_as("admin")
        self.assertEqual(self.client.get("/admin/opportunities").status_code, 200)
        self.assertEqual(self.client.get("/admin/opportunity-applications").status_code, 200)
        response = self.client.post("/admin/opportunities", data={
            "csrf_token": "test-csrf-token",
            "kind": "scholarship",
            "title": "Beca de prueba",
            "description": "Apoyo deportivo",
            "requirements": "Requisito",
            "benefits": "Beneficio",
            "start_date": "2020-01-01",
            "end_date": "2099-12-31",
            "published": "on",
        })
        self.assertEqual(response.status_code, 302)

        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        opportunity = conn.execute(
            "SELECT id FROM scholarship_opportunities"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(opportunity)

        self._login_as("user-1")
        listing = self.client.get("/opportunities")
        self.assertEqual(listing.status_code, 200)
        self.assertIn(b"Beca de prueba", listing.data)
        detail = self.client.get(f"/opportunities/scholarship/{opportunity['id']}")
        self.assertEqual(detail.status_code, 200)
        response = self.client.post(
            f"/opportunities/scholarship/{opportunity['id']}/apply",
            data={"csrf_token": "test-csrf-token"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.admin_notifications), 1)

        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        application = conn.execute(
            "SELECT id,status FROM scholarship_applications"
        ).fetchone()
        conn.close()
        self.assertEqual(application["status"], "pendiente")

        self._login_as("admin")
        self.assertEqual(self.client.get("/admin/opportunity-applications").status_code, 200)
        response = self.client.post(
            f"/admin/opportunity-applications/scholarship/{application['id']}/status",
            data={"csrf_token": "test-csrf-token", "status": "aprobada"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.user_notifications), 1)

    def test_mentorship_apply_endpoint_requires_paid_checkout_and_csrf(self):
        self._login_as("admin")
        self.client.post("/admin/opportunities", data={
            "csrf_token": "test-csrf-token",
            "kind": "mentorship",
            "title": "Mentoría de prueba",
            "mentor_name": "Mentor/a",
            "description": "Acompañamiento deportivo",
            "requirements": "",
            "start_date": "2020-01-01",
            "end_date": "2099-12-31",
            "published": "on",
        })
        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        opportunity = conn.execute(
            "SELECT id FROM mentorship_opportunities"
        ).fetchone()
        conn.close()

        self._login_as("user-1")
        path = f"/opportunities/mentorship/{opportunity['id']}/apply"
        self.assertEqual(self.client.post(path, data={}).status_code, 400)
        self.assertEqual(
            self.client.post(path, data={"csrf_token": "test-csrf-token"}).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(path, data={"csrf_token": "test-csrf-token"}).status_code,
            302,
        )
        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM mentorship_requests").fetchone()[0],
            0,
        )
        conn.close()

    def _create_mentorship(self):
        self._login_as("admin")
        response = self.client.post("/admin/opportunities", data={
            "csrf_token": "test-csrf-token",
            "kind": "mentorship",
            "title": "Mentoría de prueba",
            "mentor_name": "Mentor/a",
            "description": "Acompañamiento deportivo",
            "requirements": "",
            "start_date": "2020-01-01",
            "end_date": "2099-12-31",
            "published": "on",
        })
        self.assertEqual(response.status_code, 302)
        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        opportunity = conn.execute(
            "SELECT id FROM mentorship_opportunities"
        ).fetchone()
        conn.close()
        return opportunity["id"]

    def test_paid_plans_are_listed_and_mentorship_has_no_free_apply(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")

        listing = self.client.get("/opportunities")
        self.assertIn(b"Servicio de pago", listing.data)
        detail = self.client.get(f"/opportunities/mentorship/{opportunity_id}")
        self.assertIn(b"Solicitar mentor", detail.data)
        self.assertIn("Sesión Puntual / Diagn".encode("utf-8"), detail.data)
        self.assertIn(b"Programa Trimestral", detail.data)
        self.assertIn(b"Programa Semestral / Alto Rendimiento", detail.data)
        self.assertIn(b"$25.000 CLP", detail.data)
        self.assertIn(b"$40.000 CLP", detail.data)
        self.assertIn(b"$50.000 CLP", detail.data)
        self.assertEqual(MENTORSHIP_PLANS["trimestral"]["total"], 120000)

    def test_checkout_is_verified_before_mentorship_activation(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")
        checkout_reference = {}

        def fake_mercadopago_request(method, path, payload=None):
            if method == "POST":
                checkout_reference["id"] = payload["external_reference"]
                return {
                    "id": "preference-1",
                    "init_point": "https://www.mercadopago.cl/checkout/v1/redirect?pref_id=preference-1",
                }
            return {
                "id": "payment-1",
                "external_reference": checkout_reference["id"],
                "status": "approved",
                "currency_id": "CLP",
                "transaction_amount": 25000,
            }

        self.app.extensions["zeydra_opportunities"]["mercadopago_request"] = (
            fake_mercadopago_request
        )
        with patch.dict(os.environ, {
            "MERCADOPAGO_ACCESS_TOKEN": "TEST-TOKEN",
            "MERCADOPAGO_PUBLIC_BASE_URL": "https://example.test",
            "MERCADOPAGO_WEBHOOK_URL": "https://example.test/mentorship/checkout/webhook",
            "MERCADOPAGO_WEBHOOK_SECRET": "test-webhook-secret",
        }):
            response = self.client.post(
                f"/opportunities/mentorship/{opportunity_id}/checkout",
                data={"csrf_token": "test-csrf-token", "plan_id": "diagnostico"},
            )
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.location.startswith("https://www.mercadopago.cl/"))

            conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
            checkout = conn.execute(
                "SELECT checkout_id FROM mentorship_checkouts"
            ).fetchone()
            conn.close()
            checkout_id = checkout["checkout_id"]
            response = self.client.get(
                f"/mentorship/checkout/return/{checkout_id}"
                "?result=success&payment_id=payment-1"
            )
            self.assertEqual(response.status_code, 302)

        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        entitlement = conn.execute(
            "SELECT status,plan_id FROM mentorship_entitlements WHERE checkout_id=?",
            (checkout_id,),
        ).fetchone()
        conn.close()
        self.assertEqual(entitlement["status"], "active")
        self.assertEqual(entitlement["plan_id"], "diagnostico")

        detail = self.client.get(f"/opportunities/mentorship/{opportunity_id}")
        self.assertIn(b"est\xc3\xa1 activo", detail.data)
        self.assertNotIn(b"Solicitar mentor", detail.data)

    def test_repeated_checkout_submission_reuses_the_pending_provider_checkout(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")
        provider_creations = []

        def fake_mercadopago_request(method, path, payload=None):
            provider_creations.append((method, path))
            return {
                "id": "preference-reused",
                "init_point": "https://www.mercadopago.cl/checkout/reused",
            }

        self.app.extensions["zeydra_opportunities"]["mercadopago_request"] = (
            fake_mercadopago_request
        )
        with patch.dict(os.environ, {
            "MERCADOPAGO_ACCESS_TOKEN": "TEST-TOKEN",
            "MERCADOPAGO_PUBLIC_BASE_URL": "https://example.test",
            "MERCADOPAGO_WEBHOOK_URL": "https://example.test/mentorship/checkout/webhook",
            "MERCADOPAGO_WEBHOOK_SECRET": "test-webhook-secret",
        }):
            path = f"/opportunities/mentorship/{opportunity_id}/checkout"
            form = {
                "csrf_token": "test-csrf-token",
                "plan_id": "diagnostico",
            }
            first = self.client.post(path, data=form)
            second = self.client.post(path, data=form)

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(first.location, second.location)
        self.assertEqual(provider_creations, [("POST", "/checkout/preferences")])

    def test_missing_gateway_credentials_use_mock_checkout_in_development(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")
        self.app.debug = True

        with patch.dict(os.environ, {}, clear=True):
            detail = self.client.get(
                f"/opportunities/mentorship/{opportunity_id}"
            )
            self.assertIn(b"modo de prueba", detail.data)
            self.assertNotIn(b"checkout est\xc3\xa1 pendiente", detail.data)

            response = self.client.post(
                f"/opportunities/mentorship/{opportunity_id}/checkout",
                data={
                    "csrf_token": "test-csrf-token",
                    "plan_id": "diagnostico",
                },
                headers={"Accept": "application/json"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.get_json()["redirect_url"],
                f"/mentorship/checkout/success/{self._checkout_id()}",
            )

        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        checkout = conn.execute(
            "SELECT status,provider_id,payment_provider,amount_clp FROM mentorship_checkouts"
        ).fetchone()
        entitlement = conn.execute(
            "SELECT status,plan_id FROM mentorship_entitlements"
        ).fetchone()
        conn.close()
        self.assertEqual(checkout["status"], "approved")
        self.assertEqual(checkout["provider_id"], "mock")
        self.assertEqual(checkout["payment_provider"], "Prueba local")
        self.assertEqual(checkout["amount_clp"], 25000)
        self.assertEqual(entitlement["status"], "active")
        self.assertEqual(entitlement["plan_id"], "diagnostico")

        success = self.client.get(f"/mentorship/checkout/success/{self._checkout_id()}")
        self.assertEqual(success.status_code, 200)
        self.assertIn("¡Éxito de Mentoría!".encode("utf-8"), success.data)

        scheduled_at = datetime.now(ZoneInfo("America/Santiago")) + timedelta(days=1)
        response = self.client.post(
            f"/mentorship/checkout/{self._checkout_id()}/schedule",
            data={
                "csrf_token": "test-csrf-token",
                "scheduled_at": scheduled_at.strftime("%Y-%m-%dT%H:%M"),
                "meeting_url": "https://meet.google.com/abc-defg-hij",
            },
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            active_mentorships = list_user_mentorships("user-1")
            metrics = mentorship_daily_metrics(
                datetime.now(ZoneInfo("America/Santiago")).date().isoformat()
            )
        self.assertEqual(active_mentorships[0]["sessions_scheduled"], 1)
        self.assertEqual(metrics["sales"], 1)
        self.assertEqual(metrics["revenue_clp"], 25000)
        self.assertEqual(metrics["transactions"][0]["user_name"], "Deportista")
        self.assertEqual(metrics["transactions"][0]["payment_provider"], "Prueba local")
        self.assertEqual(
            active_mentorships[0]["sessions"][0]["meeting_url"],
            "https://meet.google.com/abc-defg-hij",
        )

        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        appointment = conn.execute(
            "SELECT id FROM mentorship_sessions"
        ).fetchone()
        conn.execute(
            "UPDATE mentorship_sessions SET scheduled_at=? WHERE id=?",
            (
                (datetime.now(ZoneInfo("America/Santiago")) - timedelta(minutes=5)).isoformat(),
                appointment["id"],
            ),
        )
        conn.commit()
        conn.close()
        response = self.client.post(
            f"/mentorship/sessions/{appointment['id']}/complete",
            data={"csrf_token": "test-csrf-token"},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            active_mentorships = list_user_mentorships("user-1")
        self.assertEqual(active_mentorships[0]["sessions_used"], 1)
        self.assertEqual(active_mentorships[0]["sessions_scheduled"], 0)

    def test_checkout_activation_is_idempotent_and_approved_status_is_final(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")
        self.app.debug = True
        with patch.dict(os.environ, {}, clear=True):
            response = self.client.post(
                f"/opportunities/mentorship/{opportunity_id}/checkout",
                data={
                    "csrf_token": "test-csrf-token",
                    "plan_id": "diagnostico",
                },
            )
        self.assertEqual(response.status_code, 302)
        checkout_id = self._checkout_id()

        with self.app.app_context():
            checkout = _get_checkout(checkout_id)
            _activate_checkout(checkout, "mock")
            conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
            first_active_until = conn.execute(
                "SELECT active_until FROM mentorship_entitlements WHERE checkout_id=?",
                (checkout_id,),
            ).fetchone()["active_until"]
            conn.close()
            _activate_checkout(checkout, "mock")
            _update_checkout(checkout_id, "cancelled")
            second = _get_checkout(checkout_id)

        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        try:
            entitlements = conn.execute(
                "SELECT active_until FROM mentorship_entitlements WHERE checkout_id=?",
                (checkout_id,),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(second["status"], "approved")
        self.assertEqual(len(entitlements), 1)
        self.assertEqual(entitlements[0]["active_until"], first_active_until)

    def _checkout_id(self):
        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        try:
            row = conn.execute(
                "SELECT checkout_id FROM mentorship_checkouts ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return row["checkout_id"]
        finally:
            conn.close()

    def test_failed_or_unverified_payment_does_not_activate_access(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")

        checkout_reference = {}

        def fake_mercadopago_request(method, path, payload=None):
            if method == "POST":
                checkout_reference["id"] = payload["external_reference"]
                return {
                    "id": "preference-2",
                    "init_point": "https://www.mercadopago.com/checkout/v1/redirect?pref_id=preference-2",
                }
            return {
                "id": "payment-2",
                "external_reference": checkout_reference["id"],
                "status": "rejected",
                "currency_id": "CLP",
                "transaction_amount": 25000,
            }

        self.app.extensions["zeydra_opportunities"]["mercadopago_request"] = (
            fake_mercadopago_request
        )
        with patch.dict(os.environ, {
            "MERCADOPAGO_ACCESS_TOKEN": "TEST-TOKEN",
            "MERCADOPAGO_PUBLIC_BASE_URL": "https://example.test",
            "MERCADOPAGO_WEBHOOK_URL": "https://example.test/mentorship/checkout/webhook",
            "MERCADOPAGO_WEBHOOK_SECRET": "test-webhook-secret",
        }):
            self.client.post(
                f"/opportunities/mentorship/{opportunity_id}/checkout",
                data={"csrf_token": "test-csrf-token", "plan_id": "diagnostico"},
            )
            conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
            checkout = conn.execute(
                "SELECT checkout_id FROM mentorship_checkouts"
            ).fetchone()
            conn.close()
            response = self.client.get(
                f"/mentorship/checkout/return/{checkout['checkout_id']}"
                "?result=success&payment_id=payment-2"
            )
            self.assertEqual(response.status_code, 302)
            self.assertIn("checkout=failed", response.location)

        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM mentorship_entitlements").fetchone()[0],
            0,
        )
        conn.close()

    def test_recurring_plan_creates_preapproval_and_appears_in_profile_data(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")
        checkout_reference = {}
        recurring_payloads = []

        def fake_mercadopago_request(method, path, payload=None):
            if method == "POST":
                checkout_reference["id"] = payload["external_reference"]
                self.assertEqual(payload["status"], "pending")
                recurring_payloads.append(payload["auto_recurring"])
                return {
                    "id": "preapproval-1",
                    "init_point": "https://www.mercadopago.com/subscriptions/checkout?preapproval_id=preapproval-1",
                }
            return {
                "id": "preapproval-1",
                "external_reference": checkout_reference["id"],
                "status": "authorized",
                "auto_recurring": {
                    "transaction_amount": 40000,
                    "currency_id": "CLP",
                },
            }

        self.app.extensions["zeydra_opportunities"]["mercadopago_request"] = (
            fake_mercadopago_request
        )
        with patch.dict(os.environ, {
            "MERCADOPAGO_ACCESS_TOKEN": "TEST-TOKEN",
            "MERCADOPAGO_PUBLIC_BASE_URL": "https://example.test",
            "MERCADOPAGO_WEBHOOK_URL": "https://example.test/mentorship/checkout/webhook",
            "MERCADOPAGO_WEBHOOK_SECRET": "test-webhook-secret",
        }):
            response = self.client.post(
                f"/opportunities/mentorship/{opportunity_id}/checkout",
                data={"csrf_token": "test-csrf-token", "plan_id": "trimestral"},
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(recurring_payloads[0]["transaction_amount"], 40000)
            self.assertEqual(recurring_payloads[0]["currency_id"], "CLP")
            conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
            checkout = conn.execute(
                "SELECT checkout_id FROM mentorship_checkouts"
            ).fetchone()
            conn.close()
            response = self.client.get(
                f"/mentorship/checkout/return/{checkout['checkout_id']}"
                "?result=success&preapproval_id=preapproval-1"
            )
            self.assertEqual(response.status_code, 302)

        with self.app.app_context():
            active_mentorships = list_user_mentorships("user-1")
        self.assertEqual(len(active_mentorships), 1)
        self.assertEqual(active_mentorships[0]["plan_name"], "Programa Trimestral")
        self.assertEqual(active_mentorships[0]["title"], "Mentoría de prueba")

    def test_signed_payment_webhook_activates_checkout_without_csrf_token(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")
        checkout_reference = {}

        def fake_mercadopago_request(method, path, payload=None):
            if method == "POST":
                checkout_reference["id"] = payload["external_reference"]
                return {
                    "id": "preference-hook",
                    "init_point": "https://www.mercadopago.cl/checkout/v1/redirect?pref_id=hook",
                }
            return {
                "id": "payment-hook",
                "external_reference": checkout_reference["id"],
                "status": "approved",
                "currency_id": "CLP",
                "transaction_amount": 25000,
            }

        self.app.extensions["zeydra_opportunities"]["mercadopago_request"] = (
            fake_mercadopago_request
        )
        with patch.dict(os.environ, {
            "MERCADOPAGO_ACCESS_TOKEN": "TEST-TOKEN",
            "MERCADOPAGO_PUBLIC_BASE_URL": "https://example.test",
            "MERCADOPAGO_WEBHOOK_URL": "https://example.test/mentorship/checkout/webhook",
            "MERCADOPAGO_WEBHOOK_SECRET": "webhook-secret",
        }):
            self.client.post(
                f"/opportunities/mentorship/{opportunity_id}/checkout",
                data={"csrf_token": "test-csrf-token", "plan_id": "diagnostico"},
            )
            timestamp = "1700000000"
            request_id = "webhook-request"
            manifest = f"id:payment-hook;request-id:{request_id};ts:{timestamp};"
            signature = hmac.new(
                b"webhook-secret", manifest.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            response = self.client.post(
                "/mentorship/checkout/webhook?type=payment&data.id=payment-hook",
                headers={
                    "x-signature": f"ts={timestamp},v1={signature}",
                    "x-request-id": request_id,
                },
                json={"data": {"id": "payment-hook"}},
            )
            self.assertEqual(response.status_code, 200)

        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM mentorship_entitlements").fetchone()[0],
            1,
        )
        conn.close()

    def test_checkout_requires_gateway_configuration_and_webhook_signature(self):
        opportunity_id = self._create_mentorship()
        self._login_as("user-1")
        with patch.dict(os.environ, {}, clear=True):
            response = self.client.post(
                f"/opportunities/mentorship/{opportunity_id}/checkout",
                data={"csrf_token": "test-csrf-token", "plan_id": "diagnostico"},
            )
            self.assertEqual(response.status_code, 302)
            webhook_response = self.client.post(
                "/mentorship/checkout/webhook?type=payment&data.id=1",
                json={"data": {"id": "1"}},
            )
            self.assertEqual(webhook_response.status_code, 401)
        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM mentorship_entitlements").fetchone()[0],
            0,
        )
        conn.close()

    def test_worker_cannot_submit_or_manage_opportunities(self):
        self._login_as("worker")
        self.assertEqual(self.client.get("/opportunities").status_code, 403)
        self.assertEqual(self.client.get("/admin/opportunities").status_code, 403)

    def test_empty_opportunity_list_does_not_invent_entries(self):
        self._login_as("user-1")
        response = self.client.get("/opportunities")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No hay becas publicadas", response.data)
        self.assertIn(b"No hay mentor", response.data)

    def test_attachment_download_rejects_another_applicant(self):
        conn = self.app.extensions["zeydra_opportunities"]["conn_db"]()
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT INTO scholarship_applications "
            "(opportunity_id,user_id,attachment_path,created_at,updated_at) "
            "VALUES ('1','user-1','private/object.pdf','now','now')"
        )
        conn.commit()
        conn.close()
        self._login_as("user-2")
        response = self.client.get("/opportunity-applications/scholarship/1/attachment")
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
