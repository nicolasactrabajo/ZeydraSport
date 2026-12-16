from contextlib import ExitStack
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import app as zeydra_app


class WorkerHomeDashboardTests(unittest.TestCase):
    def test_home_renders_dashboard_and_existing_request_actions(self):
        client = zeydra_app.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "worker-1"
            session["name"] = "Trabajador"

        user = {
            "id": "worker-1",
            "name": "Trabajador",
            "role": "trabajador",
            "created_at": "2026-01-01",
        }
        club = {
            "id": "club-1",
            "name": "Club asignado",
            "category": "Fútbol",
            "comuna": "Ñuñoa",
            "description": "Actividad deportiva comunitaria.",
            "member_count": 12,
            "image_url": "",
        }
        activity_start = (
            zeydra_app.datetime.now(zeydra_app.CHILE_TIMEZONE) + timedelta(days=10)
        ).isoformat()
        dashboard = {
            "participant_count": 12,
            "activities_this_month": 1,
            "pending_requests": [
                {
                    "id": "request-1",
                    "club_id": "club-1",
                    "club_name": "Club asignado",
                    "user_id": "member-1",
                    "user_name": "Deportista",
                    "user_comuna": "Ñuñoa",
                    "user_avatar": "",
                    "created_at": "2026-11-20T10:00:00",
                }
            ],
            "upcoming_activities": [
                {
                    "id": "activity-1",
                    "club_id": "club-1",
                    "club_name": "Club asignado",
                    "title": "Entrenamiento abierto",
                    "location": "Estadio municipal",
                    "starts_at": activity_start,
                }
            ],
            "monthly_activity_counts": [
                {"key": "2026-06", "label": "jun", "count": 0},
                {"key": "2026-07", "label": "jul", "count": 0},
                {"key": "2026-08", "label": "ago", "count": 0},
                {"key": "2026-09", "label": "sep", "count": 0},
                {"key": "2026-10", "label": "oct", "count": 0},
                {"key": "2026-11", "label": "nov", "count": 1},
            ],
            "monthly_activity_max": 1,
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(zeydra_app, "sync_session_user", return_value=user))
            stack.enter_context(patch.object(zeydra_app, "get_user_clubs_details", return_value=[]))
            stack.enter_context(patch.object(zeydra_app, "get_managed_clubs", return_value=[club]))
            stack.enter_context(patch.object(zeydra_app, "get_promoted_activities", return_value=[]))
            stack.enter_context(
                patch.object(zeydra_app, "get_worker_home_dashboard", return_value=dashboard)
            )
            stack.enter_context(patch.object(zeydra_app, "list_active_opportunities", return_value=[]))
            stack.enter_context(patch.object(zeydra_app, "get_advertisements_for_role", return_value=[]))
            stack.enter_context(
                patch.object(zeydra_app, "get_unread_notification_summary", return_value=(0, []))
            )
            response = client.get("/inicio")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"worker-quick-access-title", response.data)
        self.assertEqual(response.data.count(b"Actividades este mes"), 1)
        self.assertEqual(response.data.count(b"Solicitudes pendientes"), 1)
        self.assertEqual(response.data.count(b"Difunde tu club"), 1)
        self.assertIn(b"Entrenamiento abierto", response.data)
        self.assertIn(b'action="/clubs/club-1/requests/request-1/accept"', response.data)
        self.assertIn(b'name="csrf_token"', response.data)

    def test_dashboard_only_includes_data_from_assigned_clubs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "worker-home.sqlite"
            connection = sqlite3.connect(database_path)
            connection.executescript(
                """
                CREATE TABLE clubs (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    name TEXT,
                    email TEXT,
                    comuna TEXT,
                    avatar_url TEXT,
                    role TEXT
                );
                CREATE TABLE club_join_requests (
                    id INTEGER PRIMARY KEY,
                    club_id INTEGER,
                    user_id INTEGER,
                    message TEXT,
                    status TEXT,
                    created_at TEXT
                );
                CREATE TABLE club_activities (
                    id INTEGER PRIMARY KEY,
                    club_id INTEGER,
                    title TEXT,
                    description TEXT,
                    location TEXT,
                    starts_at TEXT,
                    image_url TEXT
                );
                """
            )
            now = zeydra_app.datetime.now(zeydra_app.CHILE_TIMEZONE)
            current_month_start = now.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            previous_month = current_month_start - timedelta(days=1)
            next_month_index = now.year * 12 + now.month
            next_year, next_month_zero_based = divmod(next_month_index, 12)
            next_month_activity = zeydra_app.datetime(
                next_year,
                next_month_zero_based + 1,
                15,
                12,
                tzinfo=zeydra_app.CHILE_TIMEZONE,
            )
            connection.executemany(
                "INSERT INTO clubs(id, name) VALUES (?, ?)",
                [(1, "Club asignado"), (2, "Club de otra persona")],
            )
            connection.executemany(
                """
                INSERT INTO users(id, name, email, comuna, avatar_url, role)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (10, "Deportista", "deportista@example.test", "Nunoa", "", "usuario"),
                    (11, "Otro trabajador", "trabajador@example.test", "Santiago", "", "trabajador"),
                ],
            )
            connection.executemany(
                """
                INSERT INTO club_join_requests(id, club_id, user_id, message, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (100, 1, 10, "", "pendiente", now.isoformat()),
                    (101, 2, 10, "", "pendiente", now.isoformat()),
                    (102, 1, 11, "", "pendiente", now.isoformat()),
                ],
            )
            connection.executemany(
                """
                INSERT INTO club_activities(
                    id, club_id, title, description, location, starts_at, image_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        200,
                        1,
                        "Actividad de este mes",
                        "",
                        "Gimnasio municipal",
                        (current_month_start + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
                        "",
                    ),
                    (
                        201,
                        1,
                        "Actividad del mes pasado",
                        "",
                        "Cancha central",
                        previous_month.strftime("%Y-%m-%dT%H:%M"),
                        "",
                    ),
                    (
                        202,
                        1,
                        "Próxima actividad",
                        "",
                        "Estadio municipal",
                        next_month_activity.strftime("%Y-%m-%dT%H:%M"),
                        "",
                    ),
                    (
                        203,
                        2,
                        "Actividad ajena",
                        "",
                        "Otro recinto",
                        (current_month_start + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M"),
                        "",
                    ),
                ],
            )
            connection.commit()
            connection.close()

            def open_test_database():
                connection = sqlite3.connect(database_path)
                connection.row_factory = sqlite3.Row
                return connection

            with patch.object(zeydra_app, "USE_FIREBASE", False), patch.object(
                zeydra_app, "conn_db", side_effect=open_test_database
            ):
                assigned_clubs = [{"id": 1, "member_count": 12}]
                dashboard = zeydra_app.get_worker_home_dashboard(assigned_clubs)
                promoted_dashboard = zeydra_app.get_worker_home_dashboard(
                    assigned_clubs,
                    [{"id": "202", "club_id": "1"}],
                )

        self.assertEqual(dashboard["participant_count"], 12)
        self.assertEqual(dashboard["activities_this_month"], 1)
        self.assertEqual(
            [item["id"] for item in dashboard["pending_requests"]], [100]
        )
        self.assertEqual(
            [item["title"] for item in dashboard["upcoming_activities"]],
            ["Próxima actividad"],
        )
        self.assertEqual(promoted_dashboard["upcoming_activities"], [])
        self.assertEqual(promoted_dashboard["activities_this_month"], 1)
        self.assertEqual(dashboard["monthly_activity_max"], 1)
        self.assertEqual(dashboard["monthly_activity_counts"][-1]["count"], 1)

    def test_empty_assignment_returns_zeroed_dashboard_without_database_access(self):
        with patch.object(
            zeydra_app,
            "conn_db",
            side_effect=AssertionError("No database read is needed"),
        ):
            dashboard = zeydra_app.get_worker_home_dashboard([])

        self.assertEqual(dashboard["participant_count"], 0)
        self.assertEqual(dashboard["activities_this_month"], 0)
        self.assertEqual(dashboard["pending_requests"], [])
        self.assertEqual(dashboard["upcoming_activities"], [])
        self.assertEqual(dashboard["monthly_activity_max"], 0)
