"""Firestore catalog and relationship helpers for ZeydraSport."""

import hashlib
import re
import unicodedata
from datetime import datetime


COMMUNES_RM = (
    "Alhué",
    "Buin",
    "Calera de Tango",
    "Cerrillos",
    "Cerro Navia",
    "Colina",
    "Conchalí",
    "Curacaví",
    "El Bosque",
    "El Monte",
    "Estación Central",
    "Huechuraba",
    "Independencia",
    "Isla de Maipo",
    "La Cisterna",
    "La Florida",
    "La Granja",
    "La Pintana",
    "La Reina",
    "Lampa",
    "Las Condes",
    "Lo Barnechea",
    "Lo Espejo",
    "Lo Prado",
    "Macul",
    "Maipú",
    "María Pinto",
    "Melipilla",
    "Ñuñoa",
    "Padre Hurtado",
    "Paine",
    "Pedro Aguirre Cerda",
    "Peñaflor",
    "Peñalolén",
    "Pirque",
    "Providencia",
    "Pudahuel",
    "Puente Alto",
    "Quilicura",
    "Quinta Normal",
    "Recoleta",
    "Renca",
    "San Bernardo",
    "San Joaquín",
    "San José de Maipo",
    "San Miguel",
    "San Pedro",
    "San Ramón",
    "Santiago",
    "Talagante",
    "Tiltil",
    "Vitacura",
)

DEFAULT_SPORTS = (
    "Airsoft",
    "Boxeo",
    "Ciclismo",
    "Fútbol",
    "Motociclismo",
    "Running",
)

DEFAULT_CATEGORIES = ("Competitivo", "Familiar", "Recreativo")
SCHEMA_VERSION = 2


def catalog_id(name):
    normalized = unicodedata.normalize("NFKD", name)
    ascii_name = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")
    return slug or hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]


def catalog_document_id(db, collection, name):
    base_id = catalog_id(name)
    existing = db.collection(collection).document(base_id).get()
    if not existing.exists:
        return base_id
    existing_name = str((existing.to_dict() or {}).get("name") or "")
    if existing_name.casefold() == name.casefold():
        return base_id
    suffix = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:10]
    return f"{base_id}-{suffix}"


def membership_id(user_id, club_id):
    identity = f"{user_id}:{club_id}".encode("utf-8")
    return hashlib.sha256(identity).hexdigest()


def catalog_collection(kind):
    return {"sport": "sports", "club_category": "categories"}.get(kind)


def ensure_firestore_catalogs(db):
    meta_ref = db.collection("schema_meta").document("firestore_v2")
    if meta_ref.get().exists:
        return

    batch = db.batch()
    pending = 0

    def write(ref, data):
        nonlocal batch, pending
        batch.set(ref, data, merge=True)
        pending += 1
        if pending == 450:
            batch.commit()
            batch = db.batch()
            pending = 0

    now = datetime.now().astimezone().isoformat(timespec="seconds")
    for name in COMMUNES_RM:
        write(db.collection("communes").document(catalog_id(name)), {
            "name": name,
            "region_code": "13",
            "active": True,
        })

    for collection, names in (
        ("sports", DEFAULT_SPORTS),
        ("categories", DEFAULT_CATEGORIES),
    ):
        for name in names:
            write(db.collection(collection).document(catalog_document_id(db, collection, name)), {
                "name": name,
                "active": True,
                "created_at": now,
            })

    legacy_labels = db.collection("club_labels").stream()
    for label_doc in legacy_labels:
        label = label_doc.to_dict() or {}
        collection = catalog_collection(label.get("kind"))
        name = (label.get("name") or "").strip()
        if collection and name:
            write(db.collection(collection).document(catalog_document_id(db, collection, name)), {
                "name": name,
                "active": True,
                "created_at": label.get("created_at") or now,
                "legacy_label_id": label_doc.id,
            })

    if pending:
        batch.commit()
    meta_ref.set({"version": SCHEMA_VERSION, "catalogs_initialized_at": now})


def get_catalog_items(db, collection, include_inactive=False):
    items = []
    for doc in db.collection(collection).stream():
        item = doc.to_dict() or {}
        if not include_inactive and item.get("active", True) is not True:
            continue
        item["id"] = doc.id
        items.append(item)
    return sorted(items, key=lambda item: str(item.get("name") or "").casefold())


def get_commune_names(db):
    return [item["name"] for item in get_catalog_items(db, "communes")]


def get_catalog_name_maps(db, collections):
    return {
        collection: {
            item["id"]: item["name"]
            for item in get_catalog_items(db, collection)
        }
        for collection in collections
    }


def catalog_id_for_name(db, collection, name):
    if not name:
        return None
    direct_id = catalog_id(name)
    direct_doc = db.collection(collection).document(direct_id).get()
    direct_name = str((direct_doc.to_dict() or {}).get("name") or "")
    if direct_doc.exists and direct_name.casefold() == name.casefold():
        return direct_id
    matches = db.collection(collection).where("name", "==", name).limit(1).stream()
    match = next(iter(matches), None)
    return match.id if match else None


def catalog_name(db, collection, item_id, fallback=None):
    if not item_id:
        return fallback
    doc = db.collection(collection).document(str(item_id)).get()
    if doc.exists:
        return (doc.to_dict() or {}).get("name", fallback)
    return fallback


def hydrate_club(db, club, club_id, catalog_names=None):
    result = dict(club)
    result["id"] = club_id
    catalog_names = catalog_names or {}
    result["category"] = catalog_name(
        db, "sports", result.get("sport_id"), result.get("category")
    ) if "sports" not in catalog_names else catalog_names["sports"].get(
        str(result.get("sport_id")), result.get("category")
    )
    result["comuna"] = catalog_name(
        db, "communes", result.get("commune_id"), result.get("comuna")
    ) if "communes" not in catalog_names else catalog_names["communes"].get(
        str(result.get("commune_id")), result.get("comuna")
    )
    result["categories"] = [
        catalog_names.get("categories", {}).get(str(category_id))
        or catalog_name(db, "categories", category_id)
        for category_id in result.get("category_ids", [])
        if category_id
    ]
    return result


def hydrate_user(db, user, user_id, communes=None):
    result = dict(user)
    result["id"] = user_id
    if result.get("role") == "administrador":
        result["role"] = "admin"
    result["comuna"] = (
        communes.get(str(result.get("commune_id")), result.get("comuna"))
        if communes is not None
        else catalog_name(db, "communes", result.get("commune_id"), result.get("comuna"))
    )
    return result


def membership_counts(db):
    counts = {}
    for doc in db.collection("memberships").stream():
        club_id = str((doc.to_dict() or {}).get("club_id") or "")
        if club_id:
            counts[club_id] = counts.get(club_id, 0) + 1
    return counts


def upsert_membership(db, user_id, club_id, joined_at=None):
    ref = db.collection("memberships").document(membership_id(user_id, club_id))
    ref.set({
        "user_id": str(user_id),
        "club_id": str(club_id),
        "joined_at": joined_at or datetime.now().astimezone().isoformat(timespec="seconds"),
    }, merge=True)


def delete_memberships(db, user_id, club_id):
    db.collection("memberships").document(membership_id(user_id, club_id)).delete()
    for doc in db.collection("memberships").where("club_id", "==", str(club_id)).stream():
        if str((doc.to_dict() or {}).get("user_id")) == str(user_id):
            doc.reference.delete()


def migrate_firestore_data(db, firestore_module):
    """Backfill legacy name fields and collapse memberships to deterministic IDs."""
    ensure_firestore_catalogs(db)
    batch = db.batch()
    pending = 0
    migrated_clubs = 0
    migrated_users = 0
    migrated_memberships = 0

    def commit_if_full(force=False):
        nonlocal batch, pending
        if pending and (force or pending >= 450):
            batch.commit()
            batch = db.batch()
            pending = 0

    for doc in db.collection("clubs").stream():
        data = doc.to_dict() or {}
        update = {}
        sport_id = data.get("sport_id") or catalog_id_for_name(
            db, "sports", data.get("category")
        )
        commune_id = data.get("commune_id") or catalog_id_for_name(
            db, "communes", data.get("comuna")
        )
        if sport_id and data.get("sport_id") != sport_id:
            update["sport_id"] = sport_id
        if commune_id and data.get("commune_id") != commune_id:
            update["commune_id"] = commune_id
        if sport_id and data.get("category") is not None:
            update["category"] = firestore_module.DELETE_FIELD
        if commune_id and data.get("comuna") is not None:
            update["comuna"] = firestore_module.DELETE_FIELD
        if update:
            batch.update(doc.reference, update)
            pending += 1
            migrated_clubs += 1
            commit_if_full()

    for doc in db.collection("users").stream():
        data = doc.to_dict() or {}
        update = {}
        commune_id = data.get("commune_id") or catalog_id_for_name(
            db, "communes", data.get("comuna")
        )
        if commune_id:
            if data.get("commune_id") != commune_id:
                update["commune_id"] = commune_id
            if data.get("comuna") is not None:
                update["comuna"] = firestore_module.DELETE_FIELD
        role = "admin" if data.get("role") == "administrador" else data.get("role")
        if role != data.get("role"):
            update["role"] = role
        elif role not in {"admin", "trabajador", "usuario"}:
            update["role"] = "usuario"
        if update:
            batch.update(doc.reference, update)
            pending += 1
            migrated_users += 1
            commit_if_full()

    seen_memberships = set()
    for doc in db.collection("memberships").stream():
        data = doc.to_dict() or {}
        user_id = data.get("user_id")
        club_id = data.get("club_id")
        if user_id is None or club_id is None:
            continue
        user_id, club_id = str(user_id), str(club_id)
        canonical_ref = db.collection("memberships").document(membership_id(user_id, club_id))
        if doc.id not in seen_memberships:
            canonical_ref.set({
                "user_id": user_id,
                "club_id": club_id,
                "joined_at": data.get("joined_at") or datetime.now().astimezone().isoformat(timespec="seconds"),
            }, merge=True)
            seen_memberships.add(doc.id)
            migrated_memberships += 1
        if doc.id != canonical_ref.id:
            batch.delete(doc.reference)
            pending += 1
            commit_if_full()

    commit_if_full(force=True)
    return {
        "clubs": migrated_clubs,
        "users": migrated_users,
        "memberships": migrated_memberships,
    }
