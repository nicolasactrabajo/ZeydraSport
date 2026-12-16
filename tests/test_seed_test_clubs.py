import math
import os
import unittest
from unittest.mock import patch

from firestore_schema import COMMUNES_RM, DEFAULT_CATEGORIES, DEFAULT_SPORTS
from seed_test_clubs import CLUB_FIXTURES, _club_documents, _connect_firestore


class TestClubSeedTests(unittest.TestCase):
    def test_current_database_requires_development_and_explicit_confirmation(self):
        with (
            patch.dict(
                os.environ,
                {"APP_ENV": "development", "FIRESTORE_EMULATOR_HOST": ""},
                clear=True,
            ),
            patch("seed_test_clubs.dotenv_values", return_value={}),
        ):
            with self.assertRaisesRegex(RuntimeError, "--confirm-current-development"):
                _connect_firestore("current-development")

            with patch.dict(os.environ, {"APP_ENV": "production"}):
                with self.assertRaisesRegex(RuntimeError, "APP_ENV=development"):
                    _connect_firestore("current-development", True)

    def test_seed_uses_active_catalog_fields_and_spread_locations(self):
        catalog_items = {
            "communes": [
                {"id": f"commune-{name}", "name": name} for name in COMMUNES_RM
            ],
            "sports": [
                {"id": f"sport-{name}", "name": name} for name in DEFAULT_SPORTS
            ],
            "categories": [
                {"id": f"category-{name}", "name": name}
                for name in DEFAULT_CATEGORIES
            ],
        }

        with (
            patch("seed_test_clubs.ensure_firestore_catalogs"),
            patch(
                "seed_test_clubs.get_catalog_items",
                side_effect=lambda _db, collection: catalog_items[collection],
            ),
        ):
            documents = _club_documents(object())

        self.assertEqual(len(documents), 12)
        expected_fields = {
            "name",
            "schedule",
            "description",
            "image_url",
            "address",
            "website",
            "instagram",
            "whatsapp",
            "lat",
            "lng",
            "worker_id",
            "sport_id",
            "commune_id",
            "category_ids",
        }
        self.assertTrue(all(set(data) == expected_fields for _, data in documents))
        self.assertTrue(
            all(fixture["commune"] in COMMUNES_RM for fixture in CLUB_FIXTURES)
        )
        self.assertEqual(
            {data["sport_id"] for _, data in documents},
            {item["id"] for item in catalog_items["sports"]},
        )
        self.assertEqual(len({data["commune_id"] for _, data in documents}), 12)
        self.assertEqual(
            {
                category_id
                for _, data in documents
                for category_id in data["category_ids"]
            },
            {item["id"] for item in catalog_items["categories"]},
        )

        points = [
            (math.radians(data["lat"]), math.radians(data["lng"]))
            for _, data in documents
        ]
        distances = []
        for index, (lat1, lon1) in enumerate(points):
            for lat2, lon2 in points[index + 1 :]:
                dlat = lat2 - lat1
                dlon = lon2 - lon1
                value = (
                    math.sin(dlat / 2) ** 2
                    + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
                )
                distances.append(6371 * 2 * math.asin(math.sqrt(value)))
        self.assertGreaterEqual(min(distances), 3)


if __name__ == "__main__":
    unittest.main()
