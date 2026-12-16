import unittest
from unittest.mock import ANY, MagicMock, patch

from flask import render_template

from app import (
    DEFAULT_ADVERTISEMENTS,
    LEGACY_DEFAULT_ADVERTISEMENT_COPY,
    _is_valid_advertisement_url,
    _validate_advertisement_form,
    app,
    ensure_default_advertisements,
    get_active_advertisements,
    get_advertisements_for_role,
)


class AdvertisementValidationTests(unittest.TestCase):
    def test_only_http_and_https_urls_with_hosts_are_valid(self):
        self.assertTrue(_is_valid_advertisement_url("https://store.example/products"))
        self.assertTrue(_is_valid_advertisement_url("http://store.example"))
        for value in ("#", "javascript:alert(1)", "ftp://store.example", "https://"):
            with self.subTest(value=value):
                self.assertFalse(_is_valid_advertisement_url(value))

    def test_advertisement_form_requires_valid_destination_and_optional_image(self):
        form = {
            "brand": "Tienda",
            "title": "Pesas",
            "category": "Fuerza",
            "description": "Implementos deportivos",
            "target_url": "https://store.example/pesas",
            "image_url": "",
            "active": "on",
        }
        data, error = _validate_advertisement_form(form)
        self.assertIsNone(error)
        self.assertTrue(data["active"])
        self.assertEqual(data["image_url"], "")

        invalid_form = dict(form, target_url="#")
        data, error = _validate_advertisement_form(invalid_form)
        self.assertIsNone(data)
        self.assertIn("http:// o https://", error)

    def test_default_examples_cover_requested_categories_and_valid_links(self):
        self.assertEqual(
            {advertisement["category"] for advertisement in DEFAULT_ADVERTISEMENTS},
            {"Pesas", "Implementación", "Ropa deportiva", "Suplementos"},
        )
        self.assertTrue(
            all(
                _is_valid_advertisement_url(advertisement["target_url"])
                for advertisement in DEFAULT_ADVERTISEMENTS
            )
        )


class AdvertisementVisibilityTests(unittest.TestCase):
    def test_only_user_and_worker_roles_fetch_active_advertisements(self):
        active_ads = [{"brand": "Tienda"}]
        with patch("app.get_active_advertisements", return_value=active_ads) as fetch:
            self.assertEqual(get_advertisements_for_role("usuario"), active_ads)
            self.assertEqual(get_advertisements_for_role("trabajador"), active_ads)
            self.assertEqual(get_advertisements_for_role("admin"), [])
            self.assertEqual(get_advertisements_for_role(None), [])

        self.assertEqual(fetch.call_count, 2)

    def test_active_feed_excludes_paused_and_invalid_links(self):
        records = [
            {"active": True, "target_url": "https://shop.example"},
            {"active": False, "target_url": "https://shop.example"},
            {"active": True, "target_url": "javascript:alert(1)"},
        ]

        class Snapshot:
            def __init__(self, record, record_id):
                self._record = record
                self.id = str(record_id)

            def to_dict(self):
                return self._record

        with patch("app.db_firestore") as firestore_db:
            firestore_db.collection.return_value.stream.return_value = [
                Snapshot(record, index) for index, record in enumerate(records)
            ]
            visible = get_active_advertisements()

        self.assertEqual(len(visible), 1)

    def test_advertisement_partial_renders_only_for_allowed_roles(self):
        advertisement = {
            "brand": "Tienda",
            "title": "Pesas",
            "category": "Fuerza",
            "description": "Entrena mejor.",
            "image_url": "",
            "target_url": "https://shop.example/pesas",
        }
        with app.test_request_context("/"):
            admin_html = render_template(
                "advertisement_cards.html",
                role="admin",
                advertisements=[advertisement],
            )
            member_html = render_template(
                "advertisement_cards.html",
                role="usuario",
                advertisements=[advertisement],
            )

        self.assertNotIn("shop.example", admin_html)
        self.assertIn('target="_blank"', member_html)
        self.assertIn('rel="noopener noreferrer"', member_html)
        self.assertIn("advertisement-art--general", member_html)
        self.assertEqual(member_html.count("Fuerza"), 1)

    def test_each_default_category_has_its_own_icon_and_single_category_label(self):
        expected_classes = {
            "Pesas": "weights",
            "Implementación": "equipment",
            "Ropa deportiva": "sportswear",
            "Suplementos": "supplements",
        }
        with app.test_request_context("/"):
            for advertisement in DEFAULT_ADVERTISEMENTS:
                rendered = render_template(
                    "advertisement_cards.html",
                    role="usuario",
                    advertisements=[advertisement],
                )
                category = advertisement["category"]
                self.assertIn(
                    "advertisement-art--" + expected_classes[category],
                    rendered,
                )
                self.assertIn('class="advertisement-art-icon"', rendered)
                self.assertEqual(rendered.count(category), 1)

    def test_default_copy_migration_updates_only_unchanged_example_ads(self):
        metadata_collection = MagicMock()
        advertisements_collection = MagicMock()
        seed_ref = MagicMock()
        seed_ref.get.return_value.exists = True
        migration_ref = MagicMock()
        migration_ref.get.return_value.exists = False
        metadata_collection.document.side_effect = lambda document_id: {
            "defaults_v1": seed_ref,
            "specific_copy_v1": migration_ref,
        }[document_id]

        advertisement_refs = {}
        for advertisement_id in LEGACY_DEFAULT_ADVERTISEMENT_COPY:
            advertisement_ref = MagicMock()
            advertisement_ref.get.return_value.exists = False
            advertisement_refs[advertisement_id] = advertisement_ref

        unchanged_ref = advertisement_refs["sample-weights"]
        unchanged_ref.get.return_value.exists = True
        unchanged_ref.get.return_value.to_dict.return_value = {
            "title": LEGACY_DEFAULT_ADVERTISEMENT_COPY["sample-weights"][0],
            "description": LEGACY_DEFAULT_ADVERTISEMENT_COPY["sample-weights"][1],
        }
        edited_ref = advertisement_refs["sample-sportswear"]
        edited_ref.get.return_value.exists = True
        edited_ref.get.return_value.to_dict.return_value = {
            "title": "Título personalizado",
            "description": "Descripción del administrador",
        }
        advertisements_collection.document.side_effect = advertisement_refs.get
        migration_batch = MagicMock()

        with (
            patch("app.USE_FIREBASE", True),
            patch("app.db_firestore") as firestore_db,
        ):
            firestore_db.collection.side_effect = lambda collection_name: (
                metadata_collection
                if collection_name == "advertisement_metadata"
                else advertisements_collection
            )
            firestore_db.batch.return_value = migration_batch
            ensure_default_advertisements()

        current_weights = next(
            advertisement
            for advertisement in DEFAULT_ADVERTISEMENTS
            if advertisement["id"] == "sample-weights"
        )
        migration_batch.update.assert_called_once()
        update_args = migration_batch.update.call_args.args
        self.assertIs(update_args[0], unchanged_ref)
        self.assertEqual(update_args[1]["title"], current_weights["title"])
        self.assertEqual(
            update_args[1]["description"],
            current_weights["description"],
        )
        edited_ref.update.assert_not_called()
        migration_batch.create.assert_called_once_with(
            migration_ref,
            ANY,
        )
        migration_batch.commit.assert_called_once()

    def test_non_admin_cannot_open_advertisement_management(self):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "member-id"

        with patch(
            "app.sync_session_user",
            return_value={"id": "member-id", "role": "usuario"},
        ), patch("app.db_firestore") as firestore_db:
            response = client.get("/manage_advertisements")

        self.assertEqual(response.status_code, 403)
        firestore_db.collection.assert_not_called()

    def test_admin_can_open_advertisement_management(self):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "admin-id"

        advertisement = {
            "id": "sample",
            "brand": "Marca",
            "title": "Oferta",
            "category": "Pesas",
            "description": "Texto",
            "image_url": "",
            "target_url": "https://shop.example/pesas",
            "active": True,
        }
        with (
            patch(
                "app.sync_session_user",
                return_value={"id": "admin-id", "name": "Admin", "role": "admin"},
            ),
            patch("app.list_advertisements", return_value=[advertisement]),
        ):
            response = client.get("/manage_advertisements")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Publicidad", response.data)
        self.assertIn(b"Crear publicidad", response.data)
        self.assertIn(b"Guardar cambios", response.data)

    def test_admin_can_create_edit_pause_and_delete_advertisement(self):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "admin-id"
            session["_csrf_token"] = "test-token"

        base_form = {
            "csrf_token": "test-token",
            "brand": "Tienda",
            "title": "Pesas para entrenar",
            "category": "Pesas",
            "description": "Accesorios deportivos.",
            "target_url": "https://shop.example/pesas",
            "image_url": "",
            "active": "on",
        }
        with (
            patch(
                "app.sync_session_user",
                return_value={"id": "admin-id", "role": "admin"},
            ),
            patch("app.db_firestore") as firestore_db,
        ):
            ad_ref = (
                firestore_db.collection.return_value.document.return_value
            )
            ad_ref.get.return_value.exists = True
            ad_ref.get.return_value.to_dict.return_value = {"active": True}

            created = client.post(
                "/manage_advertisements",
                data=dict(base_form, action="create"),
            )
            updated = client.post(
                "/manage_advertisements",
                data=dict(base_form, action="update", advertisement_id="ad-1"),
            )
            paused = client.post(
                "/manage_advertisements",
                data={
                    "csrf_token": "test-token",
                    "action": "toggle",
                    "advertisement_id": "ad-1",
                },
            )
            deleted = client.post(
                "/manage_advertisements",
                data={
                    "csrf_token": "test-token",
                    "action": "delete",
                    "advertisement_id": "ad-1",
                },
            )

        self.assertEqual(
            [created.status_code, updated.status_code, paused.status_code, deleted.status_code],
            [302, 302, 302, 302],
        )
        firestore_db.collection.return_value.add.assert_called_once()
        self.assertEqual(ad_ref.update.call_count, 2)
        self.assertEqual(ad_ref.update.call_args_list[1].args[0]["active"], False)
        ad_ref.delete.assert_called_once()


if __name__ == "__main__":
    unittest.main()
