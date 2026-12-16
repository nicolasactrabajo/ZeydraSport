"""Seed and remove fictitious clubs in Firestore development environments."""

import argparse
import os
from pathlib import Path

from dotenv import dotenv_values
from firestore_schema import ensure_firestore_catalogs, get_catalog_items


SEED_RUN_COLLECTION = "zeydrasport_dev_seed_runs"
SEED_RUN_ID = "test_clubs_v1"
CLUB_ID_PREFIX = "zeydrasport_test_club_"

CLUB_FIXTURES = (
    {
        "id": "santiago",
        "name": "Club Ficticio Santiago Centro",
        "commune": "Santiago",
        "address": "Av. Libertador Bernardo O'Higgins 850",
        "lat": -33.4489,
        "lng": -70.6693,
        "schedule": "Lun y mié, 19:00 a 20:30",
        "description": "Grupo ficticio de prueba para sesiones deportivas urbanas.",
        "website": "https://santiago-demo.example",
        "instagram": "@santiago_running_demo",
        "whatsapp": "+56911111111",
        "sport_index": 0,
    },
    {
        "id": "vitacura",
        "name": "Club Ficticio Vitacura Oriente",
        "commune": "Vitacura",
        "address": "Av. Vitacura 4600",
        "lat": -33.3810,
        "lng": -70.5730,
        "schedule": "Mar y jue, 18:30 a 20:00",
        "description": "Entrenamiento recreativo ficticio para distintos niveles.",
        "website": "https://vitacura-demo.example",
        "instagram": "@vitacura_box_demo",
        "whatsapp": "+56922222222",
        "sport_index": 1,
    },
    {
        "id": "maipu",
        "name": "Club Ficticio Maipú Poniente",
        "commune": "Maipú",
        "address": "Av. Pajaritos 2400",
        "lat": -33.5106,
        "lng": -70.7570,
        "schedule": "Sábados, 09:00 a 12:00",
        "description": "Sesiones de prueba con actividades para principiantes.",
        "website": "https://maipu-demo.example",
        "instagram": "@maipu_ciclismo_demo",
        "whatsapp": "+56933333333",
        "sport_index": 2,
    },
    {
        "id": "puente-alto",
        "name": "Club Ficticio Puente Alto Cordillera",
        "commune": "Puente Alto",
        "address": "Av. Concha y Toro 2800",
        "lat": -33.6117,
        "lng": -70.5757,
        "schedule": "Mar y jue, 20:00 a 21:30",
        "description": "Entrenamientos ficticios para equipos de prueba.",
        "website": "https://puentealto-demo.example",
        "instagram": "@puentealto_futbol_demo",
        "whatsapp": "+56944444444",
        "sport_index": 3,
    },
    {
        "id": "quilicura",
        "name": "Club Ficticio Quilicura Norte",
        "commune": "Quilicura",
        "address": "Av. Manuel Antonio Matta 900",
        "lat": -33.3668,
        "lng": -70.7290,
        "schedule": "Domingos, 10:00 a 13:00",
        "description": "Encuentros ficticios y actividades de equipo.",
        "website": "https://quilicura-demo.example",
        "instagram": "@quilicura_airsoft_demo",
        "whatsapp": "+56955555555",
        "sport_index": 4,
    },
    {
        "id": "nunoa",
        "name": "Club Ficticio Ñuñoa Sur",
        "commune": "Ñuñoa",
        "address": "Av. Irarrázaval 3200",
        "lat": -33.4569,
        "lng": -70.5975,
        "schedule": "Sábados, 08:30 a 11:30",
        "description": "Talleres ficticios de técnica en un espacio de práctica.",
        "website": "https://nunoa-demo.example",
        "instagram": "@nunoa_moto_demo",
        "whatsapp": "+56966666666",
        "sport_index": 5,
    },
    {
        "id": "la-reina",
        "name": "Club Ficticio La Reina Parque",
        "commune": "La Reina",
        "address": "Av. Larraín 7200",
        "lat": -33.4480,
        "lng": -70.5380,
        "schedule": "Lun y vie, 19:30 a 20:30",
        "description": "Grupo de prueba con distintos ritmos recreativos.",
        "website": "https://lareina-demo.example",
        "instagram": "@lareina_running_demo",
        "whatsapp": "+56977777777",
        "sport_index": 0,
    },
    {
        "id": "pudahuel",
        "name": "Club Ficticio Pudahuel Poniente",
        "commune": "Pudahuel",
        "address": "Av. San Pablo 8500",
        "lat": -33.4447,
        "lng": -70.7510,
        "schedule": "Mié y sáb, 18:00 a 19:30",
        "description": "Sesiones de prueba con foco en condición física.",
        "website": "https://pudahuel-demo.example",
        "instagram": "@pudahuel_box_demo",
        "whatsapp": "+56988888888",
        "sport_index": 1,
    },
    {
        "id": "san-bernardo",
        "name": "Club Ficticio San Bernardo Centro",
        "commune": "San Bernardo",
        "address": "Av. Colón 700",
        "lat": -33.5922,
        "lng": -70.6990,
        "schedule": "Domingos, 08:00 a 11:00",
        "description": "Rutas de prueba para grupos de nivel mixto.",
        "website": "https://sanbernardo-demo.example",
        "instagram": "@sanbernardo_ciclismo_demo",
        "whatsapp": "+56999999991",
        "sport_index": 2,
    },
    {
        "id": "colina",
        "name": "Club Ficticio Colina Cordillera",
        "commune": "Colina",
        "address": "Av. Concepción 500",
        "lat": -33.2030,
        "lng": -70.6820,
        "schedule": "Mar y jue, 19:00 a 20:30",
        "description": "Club ficticio para probar búsquedas por comuna.",
        "website": "https://colina-demo.example",
        "instagram": "@colina_futbol_demo",
        "whatsapp": "+56999999992",
        "sport_index": 3,
    },
    {
        "id": "melipilla",
        "name": "Club Ficticio Melipilla Valle",
        "commune": "Melipilla",
        "address": "Av. Vicuña Mackenna 1100",
        "lat": -33.6890,
        "lng": -71.2150,
        "schedule": "Sábados, 10:00 a 13:00",
        "description": "Encuentros recreativos de prueba en una comuna periférica.",
        "website": "https://melipilla-demo.example",
        "instagram": "@melipilla_airsoft_demo",
        "whatsapp": "+56999999993",
        "sport_index": 4,
    },
    {
        "id": "paine",
        "name": "Club Ficticio Paine Rural",
        "commune": "Paine",
        "address": "Av. 18 de Septiembre 450",
        "lat": -33.8070,
        "lng": -70.7410,
        "schedule": "Domingos, 09:00 a 12:00",
        "description": "Salidas y prácticas ficticias para datos de demostración.",
        "website": "https://paine-demo.example",
        "instagram": "@paine_moto_demo",
        "whatsapp": "+56999999994",
        "sport_index": 5,
    },
)


def _connect_firestore(
    target="emulator",
    confirm_current_development=False,
):
    emulator_host = os.environ.get("FIRESTORE_EMULATOR_HOST", "").strip()
    if target == "emulator":
        if not emulator_host:
            raise RuntimeError(
                "Configura FIRESTORE_EMULATOR_HOST para usar el destino emulator."
            )
    elif target == "current-development":
        if not confirm_current_development:
            raise RuntimeError(
                "Para usar el Firestore actual, agrega "
                "--confirm-current-development."
            )
        configured_app_env = os.environ.get("APP_ENV", "").strip().lower()
        dotenv_app_env = (
            dotenv_values(Path(__file__).with_name(".env")).get("APP_ENV") or ""
        ).strip().lower()
        if configured_app_env != "development" or dotenv_app_env not in {
            "",
            "development",
        }:
            raise RuntimeError(
                "El Firestore actual requiere APP_ENV=development en el entorno "
                "y en .env (si está definido)."
            )
        if emulator_host:
            raise RuntimeError(
                "FIRESTORE_EMULATOR_HOST está definido; quítalo para usar "
                "el Firestore actual."
            )
    else:
        raise RuntimeError(f"Destino de Firestore no reconocido: {target}.")

    import firebase_admin
    from firebase_admin import credentials, firestore

    if not firebase_admin._apps:
        credential_path = Path(__file__).with_name("serviceAccountKey.json")
        if credential_path.exists():
            firebase_admin.initialize_app(credentials.Certificate(str(credential_path)))
        else:
            firebase_admin.initialize_app(
                credentials.ApplicationDefault(),
                options={
                    "projectId": os.environ.get("GOOGLE_CLOUD_PROJECT")
                    or os.environ.get("GCLOUD_PROJECT")
                    or "zeydrasport-dev",
                },
            )
    return firestore.client()


def _club_documents(db):
    ensure_firestore_catalogs(db)
    communes = {item["name"]: item["id"] for item in get_catalog_items(db, "communes")}
    sports = get_catalog_items(db, "sports")
    categories = get_catalog_items(db, "categories")

    if len(sports) < 4:
        raise RuntimeError(
            "Se necesitan al menos cuatro disciplinas activas en el catálogo para el seed."
        )
    if len(categories) < 2:
        raise RuntimeError(
            "Se necesitan al menos dos categorías activas en el catálogo para el seed."
        )

    documents = []
    for index, fixture in enumerate(CLUB_FIXTURES):
        commune_id = communes.get(fixture["commune"])
        if not commune_id:
            raise RuntimeError(
                f"La comuna {fixture['commune']!r} no está activa en el catálogo."
            )
        selected_categories = [categories[index % len(categories)]]
        if index % 4 == 0:
            selected_categories.append(categories[(index + 1) % len(categories)])

        documents.append(
            (
                f"{CLUB_ID_PREFIX}{fixture['id']}",
                {
                    "name": fixture["name"],
                    "schedule": fixture["schedule"],
                    "description": fixture["description"],
                    "image_url": "",
                    "address": fixture["address"],
                    "website": fixture["website"],
                    "instagram": fixture["instagram"],
                    "whatsapp": fixture["whatsapp"],
                    "lat": fixture["lat"],
                    "lng": fixture["lng"],
                    "worker_id": None,
                    "sport_id": sports[fixture["sport_index"] % len(sports)]["id"],
                    "commune_id": commune_id,
                    "category_ids": [category["id"] for category in selected_categories],
                },
            )
        )
    return documents


def seed_test_clubs(db):
    seed_run = db.collection(SEED_RUN_COLLECTION).document(SEED_RUN_ID)
    if seed_run.get().exists:
        raise RuntimeError("El seed ya existe; ejecuta 'clean' antes de volver a cargarlo.")

    documents = _club_documents(db)
    references = [db.collection("clubs").document(document_id) for document_id, _ in documents]
    existing = [snapshot.id for snapshot in db.get_all(references) if snapshot.exists]
    if existing:
        raise RuntimeError(
            "Ya existen documentos con IDs reservados para el seed: "
            + ", ".join(existing)
        )

    batch = db.batch()
    for reference, (_, data) in zip(references, documents):
        batch.create(reference, data)
    batch.create(
        seed_run,
        {
            "club_ids": [document_id for document_id, _ in documents],
        },
    )
    batch.commit()
    print(f"Se cargaron {len(documents)} clubes ficticios en Firestore.")


def clean_test_clubs(db):
    seed_run = db.collection(SEED_RUN_COLLECTION).document(SEED_RUN_ID)
    snapshot = seed_run.get()
    if not snapshot.exists:
        print("No hay un seed de clubes registrado para limpiar.")
        return

    club_ids = (snapshot.to_dict() or {}).get("club_ids")
    if (
        not isinstance(club_ids, list)
        or not club_ids
        or any(
            not isinstance(club_id, str)
            or not club_id.startswith(CLUB_ID_PREFIX)
            for club_id in club_ids
        )
    ):
        raise RuntimeError("El manifiesto del seed no contiene IDs de clubes válidos.")

    batch = db.batch()
    for club_id in club_ids:
        batch.delete(db.collection("clubs").document(club_id))
    batch.delete(seed_run)
    batch.commit()
    print(f"Se limpiaron {len(club_ids)} clubes ficticios de Firestore.")


def main():
    parser = argparse.ArgumentParser(
        description="Carga o limpia clubes ficticios en Firestore."
    )
    parser.add_argument("action", choices=("seed", "clean"))
    parser.add_argument(
        "--target",
        choices=("emulator", "current-development"),
        default="emulator",
        help="Destino; current-development requiere confirmación explícita.",
    )
    parser.add_argument(
        "--confirm-current-development",
        action="store_true",
        help="Confirma que el Firestore actual es de desarrollo y autoriza cambios.",
    )
    args = parser.parse_args()

    db = _connect_firestore(
        args.target,
        args.confirm_current_development,
    )
    if args.action == "seed":
        seed_test_clubs(db)
    else:
        clean_test_clubs(db)


if __name__ == "__main__":
    main()
