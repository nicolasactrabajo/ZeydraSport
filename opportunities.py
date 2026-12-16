"""Scholarship and mentorship opportunity flows."""

import calendar
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from firebase_admin import firestore as firebase_firestore, storage as firebase_storage
from firebase_admin.exceptions import FirebaseError
from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from google.api_core.exceptions import AlreadyExists, GoogleAPIError


opportunities_bp = Blueprint("opportunities", __name__)
VALID_KINDS = {"scholarship", "mentorship"}
APPLICATION_STATUS_LABELS = {
    "pendiente": "Pendiente",
    "en_revision": "En revisión",
    "aprobada": "Aprobada",
    "rechazada": "Rechazada",
}
_OPPORTUNITY_CACHE = {}
_OPPORTUNITY_CACHE_LOCK = threading.Lock()


def invalidate_public_opportunity_cache():
    with _OPPORTUNITY_CACHE_LOCK:
        _OPPORTUNITY_CACHE.clear()


def _opportunity_cache_get(key, ttl_seconds):
    now = time.monotonic()
    with _OPPORTUNITY_CACHE_LOCK:
        entry = _OPPORTUNITY_CACHE.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if expires_at <= now:
            _OPPORTUNITY_CACHE.pop(key, None)
            return None
        return value


def _opportunity_cache_set(key, value, ttl_seconds):
    with _OPPORTUNITY_CACHE_LOCK:
        _OPPORTUNITY_CACHE[key] = (
            time.monotonic() + ttl_seconds,
            value,
        )
VALID_APPLICATION_STATUSES = set(APPLICATION_STATUS_LABELS)
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MENTORSHIP_PLANS = {
    "diagnostico": {
        "name": "Sesión Puntual / Diagnóstico",
        "amount": 25000,
        "total": 25000,
        "months": 1,
        "description": "Una sesión de orientación deportiva de 45 minutos.",
        "billing": "Pago único",
    },
    "trimestral": {
        "name": "Programa Trimestral",
        "amount": 40000,
        "total": 120000,
        "months": 3,
        "description": "Acompañamiento continuo durante 3 meses, con seguimiento mensual.",
        "billing": "3 cuotas mensuales de $40.000 CLP",
    },
    "semestral": {
        "name": "Programa Semestral / Alto Rendimiento",
        "amount": 50000,
        "total": 300000,
        "months": 6,
        "description": "Seguimiento completo durante 6 meses para preparación y desarrollo deportivo.",
        "billing": "6 cuotas mensuales de $50.000 CLP",
    },
}


class StorageNotConfigured(Exception):
    """Firebase Storage bucket configuration is missing."""


ATTACHMENT_TYPES = {
    ".pdf": ("application/pdf", lambda data: data.startswith(b"%PDF-")),
    ".jpg": ("image/jpeg", lambda data: data.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda data: data.startswith(b"\xff\xd8\xff")),
    ".png": ("image/png", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n")),
    ".webp": ("image/webp", lambda data: len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"),
}
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scholarship_opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    requirements TEXT NOT NULL DEFAULT '',
    benefits TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    published INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scholarship_applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pendiente',
    attachment_path TEXT NOT NULL DEFAULT '',
    attachment_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (opportunity_id, user_id)
);
CREATE TABLE IF NOT EXISTS mentorship_opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mentor_name TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    requirements TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    published INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mentorship_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pendiente',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (opportunity_id, user_id)
);
CREATE TABLE IF NOT EXISTS mentorship_checkouts (
    checkout_id TEXT PRIMARY KEY,
    opportunity_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    provider_id TEXT NOT NULL DEFAULT '',
    payment_provider TEXT NOT NULL DEFAULT '',
    amount_clp INTEGER NOT NULL DEFAULT 0,
    checkout_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    approved_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mentorship_entitlements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    checkout_id TEXT NOT NULL UNIQUE,
    opportunity_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    active_until TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mentorship_sessions (
    id TEXT PRIMARY KEY,
    checkout_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    scheduled_at TEXT NOT NULL,
    meeting_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'scheduled',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS mentorship_checkouts_status_created_at_idx
    ON mentorship_checkouts(status, created_at);
CREATE INDEX IF NOT EXISTS mentorship_sessions_checkout_user_idx
    ON mentorship_sessions(checkout_id, user_id);
"""


@opportunities_bp.before_request
def protect_opportunity_posts():
    if request.method != "POST":
        return None
    if request.endpoint == "opportunities.mercadopago_webhook":
        return None
    expected = session.get("_csrf_token", "")
    supplied = request.form.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected, supplied):
        abort(400)
    return None


def _services():
    return current_app.extensions["zeydra_opportunities"]


def _log_payment_security_event(event, result, checkout_id):
    actor_id = session.get("user_id", "") if has_request_context() else ""
    endpoint = (
        (request.endpoint or "unknown")
        if has_request_context()
        else "background"
    )
    current_app.logger.info(
        "security_event event=%s result=%s actor_id=%s resource_type=payment_checkout "
        "resource_id=%s endpoint=%s",
        event,
        result,
        actor_id,
        str(checkout_id)[:100],
        endpoint,
    )


def _db():
    return _services()["firestore"]


def _sqlite_connection():
    conn = _services()["conn_db"]()
    conn.executescript(SCHEMA_SQL)
    checkout_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(mentorship_checkouts)")
    }
    for column, definition in {
        "payment_provider": "TEXT NOT NULL DEFAULT ''",
        "amount_clp": "INTEGER NOT NULL DEFAULT 0",
        "approved_at": "TEXT NOT NULL DEFAULT ''",
    }.items():
        if column not in checkout_columns:
            conn.execute(
                f"ALTER TABLE mentorship_checkouts ADD COLUMN {column} {definition}"
            )
    return conn


def _current_user(roles=None):
    if "user_id" not in session:
        return None
    user = _services()["get_user_by_id"](session["user_id"])
    if not user:
        session.clear()
        return None
    session["role"] = user.get("role")
    session["name"] = user.get("name")
    if roles and user.get("role") not in roles:
        abort(403)
    return user


def _kind_label(kind):
    return "Beca" if kind == "scholarship" else "Mentoría"


def _collections(kind):
    if kind == "scholarship":
        return "scholarship_opportunities", "scholarship_applications"
    if kind == "mentorship":
        return "mentorship_opportunities", "mentorship_requests"
    abort(404)


def _date_range(start_date, end_date):
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except (TypeError, ValueError):
        return False
    return start <= end


def _validate_opportunity(form):
    kind = (form.get("kind") or "").strip()
    if kind not in VALID_KINDS:
        return None, "Selecciona un tipo de oportunidad válido."

    data = {
        "title": (form.get("title") or "").strip(),
        "description": (form.get("description") or "").strip(),
        "requirements": (form.get("requirements") or "").strip(),
        "start_date": (form.get("start_date") or "").strip(),
        "end_date": (form.get("end_date") or "").strip(),
    }
    if kind == "scholarship":
        data["benefits"] = (form.get("benefits") or "").strip()
    else:
        data["mentor_name"] = (form.get("mentor_name") or "").strip()

    required = ["title", "description", "start_date", "end_date"]
    if kind == "mentorship":
        required.append("mentor_name")
    else:
        required.append("benefits")
    if any(not data[key] for key in required):
        return None, "Completa los campos obligatorios."
    if len(data["title"]) > 120 or len(data.get("mentor_name", "")) > 120:
        return None, "El título y el nombre del mentor no pueden superar 120 caracteres."
    if any(len(data[key]) > 5000 for key in ("description", "requirements", "benefits") if key in data):
        return None, "El texto de la oportunidad supera el máximo permitido."
    if not _date_range(data["start_date"], data["end_date"]):
        return None, "Las fechas deben ser válidas y la fecha inicial no puede superar la final."
    data["kind"] = kind
    data["published"] = 1 if form.get("published") == "on" else 0
    return data, None


def _get_opportunity(kind, opportunity_id):
    opportunities_collection, _ = _collections(kind)
    if _services()["use_firebase"]:
        doc = _db().collection(opportunities_collection).document(str(opportunity_id)).get()
        if not doc.exists:
            return None
        item = doc.to_dict() or {}
        item["id"] = doc.id
        return item
    conn = _sqlite_connection()
    try:
        row = conn.execute(
            f"SELECT * FROM {opportunities_collection} WHERE id=?",
            (str(opportunity_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _list_opportunities(kind, published_only=False):
    if published_only:
        cache_key = f"published_opportunities:{kind}"
        cached = _opportunity_cache_get(cache_key, 60)
        if cached is not None:
            return [dict(item) for item in cached]
    opportunities_collection, _ = _collections(kind)
    if _services()["use_firebase"]:
        items = []
        for doc in _db().collection(opportunities_collection).stream():
            item = doc.to_dict() or {}
            item["id"] = doc.id
            if not published_only or item.get("published"):
                items.append(item)
    else:
        conn = _sqlite_connection()
        try:
            where = " WHERE published=1" if published_only else ""
            items = [
                dict(row)
                for row in conn.execute(
                    f"SELECT * FROM {opportunities_collection}{where} ORDER BY created_at DESC"
                ).fetchall()
            ]
        finally:
            conn.close()
    items = sorted(items, key=lambda item: str(item.get("created_at") or ""), reverse=True)
    if published_only:
        cache_key = f"published_opportunities:{kind}"
        _opportunity_cache_set(cache_key, items, 60)
    return items


def _save_opportunity(kind, opportunity_id, data, actor_id):
    collection, _ = _collections(kind)
    values = {key: value for key, value in data.items() if key != "kind"}
    values["published"] = bool(values["published"])
    values["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    invalidate_public_opportunity_cache()
    if _services()["use_firebase"]:
        ref = _db().collection(collection).document(str(opportunity_id)) if opportunity_id else None
        if ref:
            if not ref.get().exists:
                abort(404)
            ref.update(values)
            return ref.id
        values["created_by"] = str(actor_id)
        values["created_at"] = values["updated_at"]
        _, doc_ref = _db().collection(collection).add(values)
        return doc_ref.id

    conn = _sqlite_connection()
    try:
        columns = ["title", "description", "requirements", "start_date", "end_date", "published"]
        if kind == "scholarship":
            columns.append("benefits")
        else:
            columns.append("mentor_name")
        if opportunity_id:
            result = conn.execute(
                f"UPDATE {collection} SET "
                + ", ".join(f"{column}=?" for column in columns)
                + " WHERE id=?",
                [values[column] for column in columns] + [str(opportunity_id)],
            )
            if result.rowcount == 0:
                abort(404)
            conn.commit()
            return str(opportunity_id)
        values["created_by"] = str(actor_id)
        values["created_at"] = values["updated_at"]
        cursor = conn.execute(
            f"INSERT INTO {collection} ({', '.join(columns + ['created_by', 'created_at'])}) "
            f"VALUES ({', '.join('?' for _ in columns + ['created_by', 'created_at'])})",
            [values[column] for column in columns]
            + [values["created_by"], values["created_at"]],
        )
        conn.commit()
        return str(cursor.lastrowid)
    finally:
        conn.close()


def _application_exists(kind, opportunity_id, user_id):
    _, collection = _collections(kind)
    if _services()["use_firebase"]:
        document_id = hashlib.sha256(
            f"{user_id}:{opportunity_id}".encode("utf-8")
        ).hexdigest()
        return _db().collection(collection).document(document_id).get().exists
    conn = _sqlite_connection()
    try:
        return conn.execute(
            f"SELECT 1 FROM {collection} WHERE opportunity_id=? AND user_id=?",
            (str(opportunity_id), str(user_id)),
        ).fetchone() is not None
    finally:
        conn.close()


def _upload_attachment(upload, application_id):
    if not upload or not upload.filename:
        return None
    extension = os.path.splitext(upload.filename)[1].lower()
    if extension not in ATTACHMENT_TYPES:
        raise ValueError("Adjunta un PDF, JPG, PNG o WEBP.")
    upload.stream.seek(0, os.SEEK_END)
    file_size = upload.stream.tell()
    upload.stream.seek(0)
    if file_size > MAX_ATTACHMENT_BYTES:
        raise ValueError("El antecedente no puede superar los 8 MB.")
    signature = upload.stream.read(16)
    upload.stream.seek(0)
    mime_type, signature_check = ATTACHMENT_TYPES[extension]
    if not signature_check(signature):
        raise ValueError("El archivo no coincide con el formato seleccionado.")

    bucket = _storage_bucket()
    object_name = f"scholarship-applications/{application_id}/{uuid.uuid4().hex}{extension}"
    blob = bucket.blob(object_name)
    blob.upload_from_file(upload.stream, content_type=mime_type, rewind=True)
    return {
        "path": object_name,
        "name": os.path.basename(upload.filename),
    }


def _delete_attachment(attachment):
    if not attachment:
        return
    try:
        bucket = _storage_bucket()
        bucket.blob(attachment["path"]).delete()
    except (FirebaseError, GoogleAPIError, StorageNotConfigured):
        current_app.logger.exception(
            "Could not remove an unreferenced opportunity attachment: path=%s.",
            attachment["path"],
        )


def _storage_bucket():
    bucket_name = os.getenv("FIREBASE_STORAGE_BUCKET", "").strip()
    if not bucket_name:
        raise StorageNotConfigured("FIREBASE_STORAGE_BUCKET is not configured.")
    return firebase_storage.bucket(bucket_name)


def _create_application(kind, opportunity_id, user, attachment=None):
    _, collection = _collections(kind)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    payload = {
        "opportunity_id": str(opportunity_id),
        "user_id": str(user["id"]),
        "status": "pendiente",
        "created_at": now,
        "updated_at": now,
        "attachment_path": attachment["path"] if attachment else "",
        "attachment_name": attachment["name"] if attachment else "",
    }
    if _services()["use_firebase"]:
        document_id = hashlib.sha256(
            f"{user['id']}:{opportunity_id}".encode("utf-8")
        ).hexdigest()
        _db().collection(collection).document(document_id).create(payload)
        return document_id
    conn = _sqlite_connection()
    try:
        if kind == "scholarship":
            cursor = conn.execute(
                f"INSERT INTO {collection} "
                "(opportunity_id,user_id,status,attachment_path,attachment_name,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    payload["opportunity_id"],
                    payload["user_id"],
                    payload["status"],
                    payload["attachment_path"],
                    payload["attachment_name"],
                    now,
                    now,
                ),
            )
        else:
            cursor = conn.execute(
                f"INSERT INTO {collection} "
                "(opportunity_id,user_id,status,created_at,updated_at) VALUES (?,?,?,?,?)",
                (
                    payload["opportunity_id"],
                    payload["user_id"],
                    payload["status"],
                    now,
                    now,
                ),
            )
        conn.commit()
        return str(cursor.lastrowid)
    finally:
        conn.close()


def _list_applications():
    opportunities_by_kind = {}
    applications_by_kind = {}
    for kind in sorted(VALID_KINDS):
        opportunities_collection, collection = _collections(kind)
        if _services()["use_firebase"]:
            opportunities_by_kind[kind] = {
                doc.id: {**(doc.to_dict() or {}), "id": doc.id}
                for doc in _db().collection(opportunities_collection).stream()
            }
            docs = _db().collection(collection).stream()
            applications = []
            for doc in docs:
                item = doc.to_dict() or {}
                item["id"] = doc.id
                applications.append(item)
        else:
            conn = _sqlite_connection()
            try:
                opportunities_by_kind[kind] = {
                    str(row["id"]): dict(row)
                    for row in conn.execute(
                        f"SELECT * FROM {opportunities_collection}"
                    ).fetchall()
                }
                applications = [
                    dict(row)
                    for row in conn.execute(
                        f"SELECT * FROM {collection} ORDER BY created_at DESC"
                    ).fetchall()
                ]
            finally:
                conn.close()
        applications_by_kind[kind] = applications

    user_ids = {
        str(application.get("user_id"))
        for applications in applications_by_kind.values()
        for application in applications
    }
    users = _services()["get_users_by_ids"](user_ids)
    result = []
    for kind, applications in applications_by_kind.items():
        for application in applications:
            opportunity = opportunities_by_kind[kind].get(
                str(application.get("opportunity_id")), {}
            )
            applicant = users.get(str(application.get("user_id")), {})
            application.update({
                "kind": kind,
                "kind_label": _kind_label(kind),
                "opportunity_title": opportunity.get("title", "Oportunidad no disponible"),
                "applicant_name": applicant.get("name") or "Nombre no disponible",
                "applicant_email": applicant.get("email") or "",
            })
            result.append(application)
    return sorted(result, key=lambda item: str(item.get("created_at") or ""), reverse=True)


def _get_application(kind, application_id):
    _, collection = _collections(kind)
    if _services()["use_firebase"]:
        doc = _db().collection(collection).document(str(application_id)).get()
        if not doc.exists:
            return None
        application = doc.to_dict() or {}
        application["id"] = doc.id
        return application
    conn = _sqlite_connection()
    try:
        row = conn.execute(
            f"SELECT * FROM {collection} WHERE id=?",
            (str(application_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _update_application_status(kind, application_id, status):
    _, collection = _collections(kind)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    if _services()["use_firebase"]:
        ref = _db().collection(collection).document(str(application_id))
        if not ref.get().exists:
            abort(404)
        ref.update({"status": status, "updated_at": now})
        return
    conn = _sqlite_connection()
    try:
        result = conn.execute(
            f"UPDATE {collection} SET status=?,updated_at=? WHERE id=?",
            (status, now, str(application_id)),
        )
        if result.rowcount == 0:
            abort(404)
        conn.commit()
    finally:
        conn.close()


def _active(opportunity):
    today = datetime.now(ZoneInfo("America/Santiago")).date().isoformat()
    return (
        bool(opportunity.get("published"))
        and str(opportunity.get("start_date") or "") <= today
        and str(opportunity.get("end_date") or "") >= today
    )


def list_active_opportunities():
    active_opportunities = []
    for kind in sorted(VALID_KINDS):
        for opportunity in _list_opportunities(kind, published_only=True):
            if not _active(opportunity):
                continue
            active_opportunities.append({
                **opportunity,
                "kind": kind,
                "kind_label": _kind_label(kind),
            })
    return sorted(
        active_opportunities,
        key=lambda item: str(item.get("end_date") or ""),
    )


class MercadoPagoError(Exception):
    """A Mercado Pago API request failed or returned an invalid response."""


def _mercadopago_request(method, path, payload=None, idempotency_key=None):
    access_token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
    if not access_token:
        raise MercadoPagoError("La pasarela de pago no está configurada.")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    if idempotency_key:
        headers["X-Idempotency-Key"] = str(idempotency_key)
    api_request = urllib.request.Request(
        f"https://api.mercadopago.com{path}",
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(api_request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise MercadoPagoError("No se pudo completar la operación con Mercado Pago.") from exc


def _payment_request(method, path, payload=None, idempotency_key=None):
    request_fn = _services().get("mercadopago_request", _mercadopago_request)
    if idempotency_key and request_fn is _mercadopago_request:
        response = request_fn(
            method,
            path,
            payload,
            idempotency_key=idempotency_key,
        )
    else:
        response = request_fn(method, path, payload)
    if not isinstance(response, dict):
        raise MercadoPagoError("Mercado Pago devolvió una respuesta no válida.")
    return response


def _payment_is_configured():
    base_url = urllib.parse.urlsplit(
        os.getenv("MERCADOPAGO_PUBLIC_BASE_URL", "").strip()
    )
    webhook_url = urllib.parse.urlsplit(
        os.getenv("MERCADOPAGO_WEBHOOK_URL", "").strip()
    )
    return bool(
        os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
        and os.getenv("MERCADOPAGO_WEBHOOK_SECRET", "").strip()
        and base_url.scheme == "https"
        and base_url.hostname
        and not base_url.username
        and not base_url.password
        and base_url.path in {"", "/"}
        and not base_url.query
        and not base_url.fragment
        and webhook_url.scheme == "https"
        and webhook_url.hostname
        and not webhook_url.username
        and not webhook_url.password
        and not webhook_url.query
        and not webhook_url.fragment
        and webhook_url.hostname == base_url.hostname
        and webhook_url.path.rstrip("/") == "/mentorship/checkout/webhook"
    )


def _payment_mock_enabled():
    return bool(
        (current_app.debug or current_app.testing)
        and not os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
    )


def _public_checkout_return_url(checkout_id):
    base_url = os.getenv("MERCADOPAGO_PUBLIC_BASE_URL", "").strip().rstrip("/")
    return base_url + url_for(
        "opportunities.mentorship_checkout_return",
        checkout_id=checkout_id,
    )


def _create_checkout_record(checkout_id, opportunity_id, user_id, plan_id):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if _services()["use_firebase"]:
        _db().collection("mentorship_checkouts").document(checkout_id).create({
            "checkout_id": checkout_id,
            "opportunity_id": str(opportunity_id),
            "user_id": str(user_id),
            "plan_id": plan_id,
            "provider_id": "",
            "payment_provider": "",
            "amount_clp": 0,
            "checkout_url": "",
            "status": "pending",
            "created_at": now,
            "approved_at": "",
            "updated_at": now,
        })
        return
    conn = _sqlite_connection()
    try:
        conn.execute(
            "INSERT INTO mentorship_checkouts "
            "(checkout_id,opportunity_id,user_id,plan_id,status,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (checkout_id, str(opportunity_id), str(user_id), plan_id, "pending", now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _get_checkout(checkout_id):
    if _services()["use_firebase"]:
        doc = _db().collection("mentorship_checkouts").document(str(checkout_id)).get()
        if not doc.exists:
            return None
        checkout = doc.to_dict() or {}
        checkout["checkout_id"] = doc.id
        return checkout
    conn = _sqlite_connection()
    try:
        row = conn.execute(
            "SELECT * FROM mentorship_checkouts WHERE checkout_id=?",
            (str(checkout_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _get_pending_checkout(opportunity_id, user_id, plan_id):
    if _services()["use_firebase"]:
        documents = _db().collection("mentorship_checkouts").where(
            "user_id", "==", str(user_id)
        ).stream()
        for document in documents:
            checkout = document.to_dict() or {}
            if (
                str(checkout.get("opportunity_id")) == str(opportunity_id)
                and checkout.get("plan_id") == plan_id
                and checkout.get("status") == "pending"
            ):
                checkout["checkout_id"] = document.id
                return checkout
        return None

    conn = _sqlite_connection()
    try:
        row = conn.execute(
            "SELECT * FROM mentorship_checkouts WHERE opportunity_id=? "
            "AND user_id=? AND plan_id=? AND status='pending' "
            "ORDER BY created_at DESC LIMIT 1",
            (str(opportunity_id), str(user_id), plan_id),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _update_checkout(checkout_id, status, provider_id=None, checkout_url=None):
    updates = {
        "status": status,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if provider_id is not None:
        updates["provider_id"] = str(provider_id)
    if checkout_url is not None:
        updates["checkout_url"] = checkout_url
    if _services()["use_firebase"]:
        checkout_ref = _db().collection("mentorship_checkouts").document(
            str(checkout_id)
        )

        @firebase_firestore.transactional
        def update_if_unapproved(transaction):
            current = checkout_ref.get(transaction=transaction)
            if not current.exists:
                return
            if (current.to_dict() or {}).get("status") != "approved":
                transaction.update(checkout_ref, updates)

        update_if_unapproved(_db().transaction())
        return
    sql_updates = ["status=?", "updated_at=?"]
    values = [updates["status"], updates["updated_at"]]
    if provider_id is not None:
        sql_updates.append("provider_id=?")
        values.append(str(provider_id))
    if checkout_url is not None:
        sql_updates.append("checkout_url=?")
        values.append(checkout_url)
    values.append(str(checkout_id))
    conn = _sqlite_connection()
    try:
        conn.execute(
            f"UPDATE mentorship_checkouts SET {', '.join(sql_updates)} "
            "WHERE checkout_id=? AND status!='approved'",
            values,
        )
        conn.commit()
    finally:
        conn.close()


def _add_months(value, months):
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _activate_checkout(checkout, provider_id):
    plan = MENTORSHIP_PLANS.get(checkout["plan_id"])
    if not plan:
        raise MercadoPagoError("El plan de mentoría asociado al pago no es válido.")
    now = datetime.now(ZoneInfo("America/Santiago"))
    current_checkout = _get_checkout(checkout["checkout_id"]) or checkout
    approved_at = current_checkout.get("approved_at") or now.astimezone(
        timezone.utc
    ).isoformat(timespec="seconds")
    payment_provider = (
        "Prueba local" if str(provider_id) == "mock" else "Mercado Pago"
    )
    approved_datetime = datetime.fromisoformat(approved_at)
    if approved_datetime.tzinfo is None:
        approved_datetime = approved_datetime.replace(tzinfo=timezone.utc)
    approval_local_time = approved_datetime.astimezone(ZoneInfo("America/Santiago"))
    active_until = _add_months(
        approval_local_time, plan["months"]
    ).date().isoformat()
    if _services()["use_firebase"]:
        checkout_ref = _db().collection("mentorship_checkouts").document(
            checkout["checkout_id"]
        )
        entitlement_ref = _db().collection("mentorship_entitlements").document(
            checkout["checkout_id"]
        )
        batch = _db().batch()
        batch.update(checkout_ref, {
            "status": "approved",
            "provider_id": str(provider_id),
            "payment_provider": payment_provider,
            "amount_clp": plan["total"],
            "approved_at": approved_at,
            "updated_at": now.isoformat(timespec="seconds"),
        })
        batch.set(entitlement_ref, {
            "checkout_id": checkout["checkout_id"],
            "opportunity_id": checkout["opportunity_id"],
            "user_id": checkout["user_id"],
            "plan_id": checkout["plan_id"],
            "active_until": active_until,
            "status": "active",
            "created_at": approved_at,
        })
        batch.commit()
        _log_payment_security_event(
            "mentorship_checkout_activated",
            payment_provider,
            checkout["checkout_id"],
        )
        return
    conn = _sqlite_connection()
    try:
        conn.execute(
            "UPDATE mentorship_checkouts SET status='approved',provider_id=?,"
            "payment_provider=?,amount_clp=?,approved_at=?,updated_at=? "
            "WHERE checkout_id=?",
            (
                str(provider_id),
                payment_provider,
                plan["total"],
                approved_at,
                now.isoformat(timespec="seconds"),
                checkout["checkout_id"],
            ),
        )
        conn.execute(
            "INSERT OR IGNORE INTO mentorship_entitlements "
            "(checkout_id,opportunity_id,user_id,plan_id,active_until,status,created_at) "
            "VALUES (?,?,?,?,?,'active',?)",
            (
                checkout["checkout_id"],
                checkout["opportunity_id"],
                checkout["user_id"],
                checkout["plan_id"],
                active_until,
                now.isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    _log_payment_security_event(
        "mentorship_checkout_activated",
        payment_provider,
        checkout["checkout_id"],
    )


def _active_mentorship(opportunity_id, user_id):
    today = datetime.now(ZoneInfo("America/Santiago")).date().isoformat()
    if _services()["use_firebase"]:
        docs = _db().collection("mentorship_entitlements").where(
            "user_id", "==", str(user_id)
        ).stream()
        entitlements = []
        for doc in docs:
            item = doc.to_dict() or {}
            if (
                item.get("opportunity_id") == str(opportunity_id)
                and item.get("status") == "active"
                and item.get("active_until", "") >= today
            ):
                entitlements.append(item)
        if not entitlements:
            return None
        latest = max(entitlements, key=lambda item: item.get("active_until", ""))
        return {
            "plan_id": latest.get("plan_id"),
            "active_until": latest.get("active_until"),
        }
    conn = _sqlite_connection()
    try:
        row = conn.execute(
            "SELECT plan_id,active_until FROM mentorship_entitlements "
            "WHERE opportunity_id=? AND user_id=? AND status='active' AND active_until>=? "
            "ORDER BY active_until DESC LIMIT 1",
            (str(opportunity_id), str(user_id), today),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_user_mentorships(user_id):
    today = datetime.now(ZoneInfo("America/Santiago")).date().isoformat()
    use_firebase = _services()["use_firebase"]
    if use_firebase:
        docs = _db().collection("mentorship_entitlements").where(
            "user_id", "==", str(user_id)
        ).stream()
        rows = []
        for doc in docs:
            item = doc.to_dict() or {}
            if item.get("status") == "active" and item.get("active_until", "") >= today:
                item.setdefault("checkout_id", doc.id)
                rows.append(item)

        opportunity_ids = {
            str(row.get("opportunity_id"))
            for row in rows
            if row.get("opportunity_id")
        }
        checkout_ids = {
            str(row.get("checkout_id"))
            for row in rows
            if row.get("checkout_id")
        }
        opportunity_docs = (
            {
                document.id: document
                for document in _db().get_all([
                    _db().collection("mentorship_opportunities").document(document_id)
                    for document_id in sorted(opportunity_ids)
                ])
            }
            if opportunity_ids
            else {}
        )
        checkout_docs = (
            {
                document.id: document
                for document in _db().get_all([
                    _db().collection("mentorship_checkouts").document(document_id)
                    for document_id in sorted(checkout_ids)
                ])
            }
            if checkout_ids
            else {}
        )
        sessions_by_checkout = {}
        checkout_id_list = sorted(checkout_ids)
        for start in range(0, len(checkout_id_list), 30):
            batch_ids = checkout_id_list[start:start + 30]
            for session_doc in _db().collection("mentorship_sessions").where(
                "checkout_id", "in", batch_ids
            ).stream():
                session = session_doc.to_dict() or {}
                if str(session.get("user_id")) != str(user_id):
                    continue
                session["id"] = session_doc.id
                sessions_by_checkout.setdefault(
                    str(session.get("checkout_id")), []
                ).append(session)
        opportunity_cache = {}
        for opportunity_id, document in opportunity_docs.items():
            opportunity_cache[str(opportunity_id)] = (
                document.to_dict() or {}
            ) if document.exists else {}
        checkout_cache = {}
        for checkout_id, document in checkout_docs.items():
            checkout_cache[str(checkout_id)] = (
                document.to_dict() or {}
            ) if document.exists else {}
        for row in rows:
            row["_opportunity"] = opportunity_cache.get(
                str(row.get("opportunity_id")), {}
            )
            row["_checkout"] = checkout_cache.get(
                str(row.get("checkout_id")), {}
            )
            row["_sessions"] = sessions_by_checkout.get(
                str(row.get("checkout_id")), []
            )
    else:
        conn = _sqlite_connection()
        try:
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT checkout_id,opportunity_id,plan_id,active_until,status,created_at "
                    "FROM mentorship_entitlements "
                    "WHERE user_id=? AND status='active' AND active_until>=? "
                    "ORDER BY active_until DESC",
                    (str(user_id), today),
                ).fetchall()
            ]
        finally:
            conn.close()
    active_mentorships = []
    for row in rows:
        if use_firebase:
            opportunity = row.get("_opportunity", {})
            plan = MENTORSHIP_PLANS.get(row.get("plan_id"), {})
            checkout = row.get("_checkout", {})
            sessions = list(row.get("_sessions", []))
            now = datetime.now(ZoneInfo("America/Santiago"))
            for session in sessions:
                scheduled = _chile_datetime(session.get("scheduled_at"))
                session["can_mark_completed"] = bool(
                    session.get("status") == "scheduled"
                    and isinstance(scheduled, datetime)
                    and scheduled <= now
                )
            sessions.sort(
                key=lambda session: str(session.get("scheduled_at") or "")
            )
        else:
            opportunity = _get_opportunity("mentorship", row.get("opportunity_id")) or {}
            checkout = _get_checkout(row.get("checkout_id")) or {}
            sessions = _list_mentorship_sessions(row.get("checkout_id"), user_id)
        plan = MENTORSHIP_PLANS.get(row.get("plan_id"), {})
        active_mentorships.append({
            "checkout_id": row.get("checkout_id", ""),
            "title": opportunity.get("title", "Mentoría"),
            "mentor_name": opportunity.get("mentor_name", ""),
            "plan_name": plan.get("name", "Plan de mentoría"),
            "plan_id": row.get("plan_id"),
            "status": "active",
            "active_until": row.get("active_until"),
            "purchase_at": _chile_datetime(
                checkout.get("created_at") or row.get("created_at")
            ),
            "amount_clp": checkout.get("amount_clp") or plan.get("total", 0),
            "payment_provider": checkout.get("payment_provider")
            or ("Prueba local" if checkout.get("provider_id") == "mock" else "Mercado Pago"),
            "sessions": sessions,
            "sessions_used": sum(item["status"] == "completed" for item in sessions),
            "sessions_scheduled": sum(item["status"] == "scheduled" for item in sessions),
        })
    return active_mentorships


def _list_mentorship_sessions(checkout_id, user_id):
    if not checkout_id:
        return []
    if _services()["use_firebase"]:
        docs = _db().collection("mentorship_sessions").where(
            "checkout_id", "==", str(checkout_id)
        ).stream()
        sessions = []
        for doc in docs:
            item = doc.to_dict() or {}
            if str(item.get("user_id")) == str(user_id):
                item["id"] = doc.id
                sessions.append(item)
    else:
        conn = _sqlite_connection()
        try:
            sessions = [
                dict(row)
                for row in conn.execute(
                    "SELECT id,checkout_id,user_id,scheduled_at,meeting_url,status,created_at "
                    "FROM mentorship_sessions WHERE checkout_id=? AND user_id=? "
                    "ORDER BY scheduled_at",
                    (str(checkout_id), str(user_id)),
                ).fetchall()
            ]
        finally:
            conn.close()
    now = datetime.now(ZoneInfo("America/Santiago"))
    for item in sessions:
        scheduled = _chile_datetime(item.get("scheduled_at"))
        item["can_mark_completed"] = bool(
            item.get("status") == "scheduled"
            and isinstance(scheduled, datetime)
            and scheduled <= now
        )
    return sorted(sessions, key=lambda item: str(item.get("scheduled_at") or ""))


def _valid_meeting_url(value):
    value = (value or "").strip()
    if not value:
        return ""
    parsed = urllib.parse.urlsplit(value)
    host = (parsed.hostname or "").lower()
    is_meeting_host = (
        host == "meet.google.com"
        or host == "zoom.us"
        or host.endswith(".zoom.us")
    )
    if (
        len(value) > 2048
        or parsed.scheme != "https"
        or not is_meeting_host
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Usa un enlace HTTPS válido de Google Meet o Zoom.")
    return value


def _chile_datetime(value):
    if not value:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).strip().replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(ZoneInfo("America/Santiago"))


def mentorship_daily_metrics(selected_date):
    try:
        day = date.fromisoformat(selected_date)
    except (TypeError, ValueError) as exc:
        raise ValueError("La fecha seleccionada no es válida.") from exc

    timezone_chile = ZoneInfo("America/Santiago")
    start = datetime.combine(day, datetime.min.time(), tzinfo=timezone_chile).astimezone(
        timezone.utc
    )
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=timezone_chile).astimezone(
        timezone.utc
    )
    start_text = start.isoformat(timespec="seconds")
    end_text = end.isoformat(timespec="seconds")

    if _services()["use_firebase"]:
        docs = (
            _db().collection("mentorship_checkouts")
            .where("created_at", ">=", start_text)
            .where("created_at", "<", end_text)
            .stream()
        )
        checkouts = []
        for doc in docs:
            checkout = doc.to_dict() or {}
            if checkout.get("status") == "approved":
                checkout["checkout_id"] = doc.id
                checkouts.append(checkout)
    else:
        conn = _sqlite_connection()
        try:
            checkouts = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM mentorship_checkouts "
                    "WHERE status='approved' AND created_at>=? AND created_at<? "
                    "ORDER BY created_at DESC",
                    (start_text, end_text),
                ).fetchall()
            ]
        finally:
            conn.close()

    user_ids = {str(checkout.get("user_id")) for checkout in checkouts}
    users = _services()["get_users_by_ids"](user_ids)
    transactions = []
    plan_counts = {plan_id: 0 for plan_id in MENTORSHIP_PLANS}
    for checkout in checkouts:
        plan_id = checkout.get("plan_id")
        plan = MENTORSHIP_PLANS.get(plan_id)
        if not plan:
            continue
        opportunity = _get_opportunity("mentorship", checkout.get("opportunity_id")) or {}
        user = users.get(str(checkout.get("user_id"))) or {}
        plan_counts[plan_id] += 1
        transactions.append({
            "user_name": user.get("name") or user.get("email") or "Usuario",
            "plan_name": plan["name"],
            "mentorship_title": opportunity.get("title", "Mentoría"),
            "amount_clp": int(checkout.get("amount_clp") or plan["total"]),
            "payment_provider": checkout.get("payment_provider")
            or ("Prueba local" if checkout.get("provider_id") == "mock" else "Mercado Pago"),
            "created_at": _chile_datetime(checkout.get("created_at")),
        })

    transactions.sort(
        key=lambda item: str(item.get("created_at") or ""),
        reverse=True,
    )
    return {
        "date": day.isoformat(),
        "is_today": day == datetime.now(timezone_chile).date(),
        "sales": len(transactions),
        "revenue_clp": sum(item["amount_clp"] for item in transactions),
        "plan_counts": [
            {"plan_id": plan_id, "name": label, "count": plan_counts[plan_id]}
            for plan_id, label in (
                ("diagnostico", "Sesiones Puntuales"),
                ("trimestral", "Programas Trimestrales"),
                ("semestral", "Programas Semestrales"),
            )
        ],
        "transactions": transactions,
    }


def _create_mentorship_session(checkout, user_id, scheduled_at, meeting_url):
    if _services()["use_firebase"]:
        entitlement = _db().collection("mentorship_entitlements").document(
            str(checkout["checkout_id"])
        ).get()
        if not entitlement.exists:
            return False
        entitlement_data = entitlement.to_dict() or {}
        if (
            entitlement_data.get("status") != "active"
            or entitlement_data.get("active_until", "") < datetime.now(
                ZoneInfo("America/Santiago")
            ).date().isoformat()
        ):
            return False
        session_id = uuid.uuid4().hex
        _db().collection("mentorship_sessions").document(session_id).create({
            "checkout_id": str(checkout["checkout_id"]),
            "user_id": str(user_id),
            "scheduled_at": scheduled_at,
            "meeting_url": meeting_url,
            "status": "scheduled",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        return True

    conn = _sqlite_connection()
    try:
        entitlement = conn.execute(
            "SELECT status,active_until FROM mentorship_entitlements "
            "WHERE checkout_id=? AND user_id=?",
            (str(checkout["checkout_id"]), str(user_id)),
        ).fetchone()
        today = datetime.now(ZoneInfo("America/Santiago")).date().isoformat()
        if not entitlement or entitlement["status"] != "active" or entitlement["active_until"] < today:
            return False
        conn.execute(
            "INSERT INTO mentorship_sessions "
            "(id,checkout_id,user_id,scheduled_at,meeting_url,status,created_at) "
            "VALUES (?,?,?,?,?,'scheduled',?)",
            (
                uuid.uuid4().hex,
                str(checkout["checkout_id"]),
                str(user_id),
                scheduled_at,
                meeting_url,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def _verify_payment(checkout, payment):
    plan = MENTORSHIP_PLANS.get(checkout.get("plan_id"))
    if not plan:
        return False
    try:
        amount = int(round(float(payment.get("transaction_amount") or 0)))
    except (TypeError, ValueError):
        return False
    return (
        str(payment.get("external_reference") or "") == checkout["checkout_id"]
        and payment.get("status") == "approved"
        and payment.get("currency_id") == "CLP"
        and amount == plan["total"]
    )


def _verify_subscription(checkout, subscription):
    plan = MENTORSHIP_PLANS.get(checkout.get("plan_id"))
    if not plan:
        return False
    recurring = subscription.get("auto_recurring") or {}
    if not isinstance(recurring, dict):
        return False
    try:
        amount = int(round(float(recurring.get("transaction_amount") or 0)))
    except (TypeError, ValueError):
        return False
    return (
        str(subscription.get("external_reference") or "") == checkout["checkout_id"]
        and subscription.get("status") == "authorized"
        and recurring.get("currency_id") == "CLP"
        and amount == plan["amount"]
    )


def _checkout_detail_url(checkout):
    return url_for(
        "opportunities.opportunity_detail",
        kind="mentorship",
        opportunity_id=checkout["opportunity_id"],
        checkout="failed",
    )


def _verify_webhook_signature(data_id):
    secret = os.getenv("MERCADOPAGO_WEBHOOK_SECRET", "").strip()
    signature = request.headers.get("x-signature", "")
    request_id = request.headers.get("x-request-id", "")
    fields = dict(
        item.split("=", 1)
        for item in signature.split(",")
        if "=" in item
    )
    timestamp = fields.get("ts", "")
    supplied_digest = fields.get("v1", "")
    if not secret or not timestamp or not supplied_digest:
        return False
    manifest = f"id:{data_id.lower()};request-id:{request_id};ts:{timestamp};"
    expected_digest = hmac.new(
        secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected_digest, supplied_digest)


@opportunities_bp.route("/opportunities")
def opportunity_list():
    user = _current_user({"usuario", "admin"})
    if not user:
        return redirect(url_for("login"))
    scholarships = _list_opportunities("scholarship", published_only=True)
    mentorships = _list_opportunities("mentorship", published_only=True)
    for item in scholarships:
        item["accepting"] = _active(item)
    for item in mentorships:
        item["accepting"] = _active(item)
    return render_template(
        "opportunities.html",
        name=user.get("name"),
        role=user.get("role"),
        scholarships=scholarships,
        mentorships=mentorships,
    )


@opportunities_bp.route("/opportunities/<kind>/<opportunity_id>")
def opportunity_detail(kind, opportunity_id):
    user = _current_user({"usuario", "admin"})
    if not user:
        return redirect(url_for("login"))
    if kind not in VALID_KINDS:
        abort(404)
    opportunity = _get_opportunity(kind, opportunity_id)
    if not opportunity or (not opportunity.get("published") and user.get("role") != "admin"):
        abort(404)
    already_applied = (
        user.get("role") == "usuario"
        and kind == "scholarship"
        and _application_exists(kind, opportunity_id, user["id"])
    )
    active_mentorship = (
        _active_mentorship(opportunity_id, user["id"])
        if user.get("role") == "usuario" and kind == "mentorship"
        else None
    )
    return render_template(
        "opportunity_detail.html",
        name=user.get("name"),
        role=user.get("role"),
        kind=kind,
        kind_label=_kind_label(kind),
        opportunity=opportunity,
        accepting=_active(opportunity),
        already_applied=already_applied,
        active_mentorship=active_mentorship,
        mentorship_plans=MENTORSHIP_PLANS,
        payment_configured=_payment_is_configured(),
        payment_mock=_payment_mock_enabled(),
    )


@opportunities_bp.route(
    "/opportunities/mentorship/<opportunity_id>/checkout", methods=["POST"]
)
def create_mentorship_checkout(opportunity_id):
    user = _current_user({"usuario"})
    if not user:
        return redirect(url_for("login"))
    opportunity = _get_opportunity("mentorship", opportunity_id)
    if not opportunity or not _active(opportunity):
        flash("Esta mentoría no está publicada o se encuentra fuera de vigencia.", "error")
        return redirect(url_for("opportunities.opportunity_list"))
    if _active_mentorship(opportunity_id, user["id"]):
        flash("Ya tienes una mentoría activa con este mentor.", "info")
        return redirect(url_for(
            "opportunities.opportunity_detail",
            kind="mentorship",
            opportunity_id=opportunity_id,
        ))

    plan_id = (request.form.get("plan_id") or "").strip()
    plan = MENTORSHIP_PLANS.get(plan_id)
    if not plan:
        flash("Selecciona un plan de mentoría válido.", "error")
        return redirect(_checkout_detail_url({
            "opportunity_id": opportunity_id,
        }))
    if _payment_mock_enabled():
        checkout_id = uuid.uuid4().hex
        checkout_record_created = False
        try:
            _create_checkout_record(checkout_id, opportunity_id, user["id"], plan_id)
            checkout_record_created = True
            _activate_checkout({
                "checkout_id": checkout_id,
                "opportunity_id": str(opportunity_id),
                "user_id": str(user["id"]),
                "plan_id": plan_id,
            }, "mock")
        except (FirebaseError, GoogleAPIError, sqlite3.Error, MercadoPagoError):
            if checkout_record_created:
                try:
                    _update_checkout(checkout_id, "failed")
                except (FirebaseError, GoogleAPIError, sqlite3.Error):
                    current_app.logger.exception(
                        "Could not update failed mock mentorship checkout: checkout_id=%s",
                        checkout_id,
                    )
            current_app.logger.exception(
                "Mock mentorship checkout failed: checkout_id=%s", checkout_id
            )
            flash("No se pudo completar la contratación de prueba. Inténtalo nuevamente.", "error")
            return redirect(_checkout_detail_url({"opportunity_id": opportunity_id}))

        flash(
            "Mentoría contratada en modo de prueba; no se realizó ningún cobro.",
            "success",
        )
        success_url = url_for(
            "opportunities.mentorship_success",
            checkout_id=checkout_id,
        )
        if request.accept_mimetypes.best == "application/json":
            return jsonify(redirect_url=success_url)
        return redirect(success_url)
    if not _payment_is_configured():
        flash(
            "El pago todavía no está disponible: faltan configurar las credenciales de Mercado Pago, la URL pública HTTPS y la firma del webhook.",
            "error",
        )
        return redirect(_checkout_detail_url({"opportunity_id": opportunity_id}))
    if not user.get("email"):
        flash("Agrega un correo electrónico a tu perfil antes de iniciar el pago.", "error")
        return redirect(_checkout_detail_url({"opportunity_id": opportunity_id}))

    pending_checkout = _get_pending_checkout(
        opportunity_id,
        user["id"],
        plan_id,
    )
    if pending_checkout:
        if pending_checkout.get("checkout_url"):
            return redirect(pending_checkout["checkout_url"])
        flash("Tu pago ya se está preparando. Inténtalo nuevamente en unos momentos.", "info")
        return redirect(_checkout_detail_url({"opportunity_id": opportunity_id}))

    checkout_id = uuid.uuid4().hex
    checkout_record_created = False
    try:
        _create_checkout_record(checkout_id, opportunity_id, user["id"], plan_id)
        checkout_record_created = True
        return_url = _public_checkout_return_url(checkout_id)
        notification_url = os.getenv("MERCADOPAGO_WEBHOOK_URL", "").strip()
        if plan_id == "diagnostico":
            payload = {
                "items": [{
                    "id": plan_id,
                    "title": f"{plan['name']} - {opportunity['title']}",
                    "description": plan["description"],
                    "quantity": 1,
                    "currency_id": "CLP",
                    "unit_price": plan["total"],
                }],
                "payer": {"email": user["email"]},
                "external_reference": checkout_id,
                "back_urls": {
                    "success": f"{return_url}?result=success",
                    "failure": f"{return_url}?result=failure",
                    "pending": f"{return_url}?result=pending",
                },
                "auto_return": "approved",
            }
            if notification_url:
                payload["notification_url"] = notification_url
            provider_response = _payment_request(
                "POST",
                "/checkout/preferences",
                payload,
                idempotency_key=checkout_id,
            )
            provider_id = provider_response.get("id")
            checkout_url = provider_response.get("init_point")
        else:
            now = datetime.now(timezone.utc)
            recurring_end = _add_months(now, plan["months"] - 1) + timedelta(days=1)
            payload = {
                "reason": f"{plan['name']} - {opportunity['title']}",
                "external_reference": checkout_id,
                "payer_email": user["email"],
                "back_url": f"{return_url}?result=success",
                "status": "pending",
                "auto_recurring": {
                    "frequency": 1,
                    "frequency_type": "months",
                    "transaction_amount": plan["amount"],
                    "currency_id": "CLP",
                    "end_date": recurring_end.isoformat(timespec="seconds"),
                },
            }
            if notification_url:
                payload["notification_url"] = notification_url
            provider_response = _payment_request(
                "POST",
                "/preapproval",
                payload,
                idempotency_key=checkout_id,
            )
            provider_id = provider_response.get("id")
            checkout_url = provider_response.get("init_point")
        if not provider_id or not checkout_url:
            raise MercadoPagoError("Mercado Pago no devolvió una URL de pago válida.")
        checkout_host = urllib.parse.urlsplit(checkout_url).hostname or ""
        mercadopago_domains = (
            "mercadopago.com",
            "mercadopago.cl",
            "mercadopago.com.ar",
            "mercadopago.com.br",
            "mercadopago.com.mx",
            "mercadopago.com.co",
            "mercadopago.com.pe",
            "mercadopago.com.uy",
        )
        if (
            not checkout_url.startswith("https://")
            or urllib.parse.urlsplit(checkout_url).username
            or urllib.parse.urlsplit(checkout_url).password
            or not any(
                checkout_host == domain or checkout_host.endswith(f".{domain}")
                for domain in mercadopago_domains
            )
        ):
            raise MercadoPagoError("Mercado Pago devolvió una URL de pago no válida.")
        _update_checkout(checkout_id, "pending", provider_id, checkout_url)
    except (MercadoPagoError, FirebaseError, GoogleAPIError, sqlite3.Error):
        if checkout_record_created:
            try:
                _update_checkout(checkout_id, "failed")
            except (FirebaseError, GoogleAPIError, sqlite3.Error):
                current_app.logger.exception(
                    "Could not update failed mentorship checkout: checkout_id=%s",
                    checkout_id,
                )
        current_app.logger.exception(
            "Mentorship checkout creation failed: checkout_id=%s", checkout_id
        )
        flash("No se pudo iniciar el pago. Revisa la conexión e inténtalo nuevamente.", "error")
        return redirect(_checkout_detail_url({"opportunity_id": opportunity_id}))
    return redirect(checkout_url)


@opportunities_bp.route("/mentorship/checkout/return/<checkout_id>")
def mentorship_checkout_return(checkout_id):
    user = _current_user({"usuario"})
    if not user:
        return redirect(url_for("login"))
    checkout = _get_checkout(checkout_id)
    if not checkout or str(checkout["user_id"]) != str(user["id"]):
        abort(404)
    opportunity_url = url_for(
        "opportunities.opportunity_detail",
        kind="mentorship",
        opportunity_id=checkout["opportunity_id"],
    )
    result = request.args.get("result")
    if result in {"failure", "cancelled"}:
        _update_checkout(checkout_id, "cancelled")
        flash("El pago fue cancelado o rechazado. Puedes elegir otro plan e intentarlo nuevamente.", "error")
        return redirect(f"{opportunity_url}?checkout=failed")

    try:
        if checkout["plan_id"] == "diagnostico":
            payment_id = request.args.get("payment_id") or request.args.get("collection_id")
            if not payment_id:
                flash("El pago aún no aparece confirmado. Puedes volver a intentarlo en unos minutos.", "warning")
                return redirect(f"{opportunity_url}?checkout=pending")
            payment = _payment_request("GET", f"/v1/payments/{payment_id}")
            if not _verify_payment(checkout, payment):
                if payment.get("status") in {"rejected", "cancelled"}:
                    _update_checkout(checkout_id, payment.get("status"))
                    flash("El pago no fue aprobado. Puedes elegir otro plan e intentarlo nuevamente.", "error")
                    return redirect(f"{opportunity_url}?checkout=failed")
                flash("El pago está pendiente de confirmación. Te avisaremos cuando se actualice.", "info")
                return redirect(f"{opportunity_url}?checkout=pending")
            _activate_checkout(checkout, payment_id)
        else:
            subscription_id = request.args.get("preapproval_id")
            if not subscription_id:
                flash("No pudimos verificar la suscripción. Vuelve a elegir el plan para intentarlo nuevamente.", "error")
                return redirect(f"{opportunity_url}?checkout=failed")
            subscription = _payment_request("GET", f"/preapproval/{subscription_id}")
            if not _verify_subscription(checkout, subscription):
                if subscription.get("status") in {"cancelled", "rejected"}:
                    _update_checkout(checkout_id, subscription.get("status"))
                    flash("La suscripción no fue autorizada. Puedes elegir otro plan e intentarlo nuevamente.", "error")
                    return redirect(f"{opportunity_url}?checkout=failed")
                flash("La suscripción está pendiente de autorización.", "info")
                return redirect(f"{opportunity_url}?checkout=pending")
            _activate_checkout(checkout, subscription_id)
    except (MercadoPagoError, FirebaseError, GoogleAPIError, sqlite3.Error):
        current_app.logger.exception(
            "Mentorship checkout verification failed: checkout_id=%s", checkout_id
        )
        flash("No pudimos verificar el pago. Tu acceso se activará al confirmarlo.", "warning")
        return redirect(f"{opportunity_url}?checkout=pending")

    flash("Pago confirmado. Tu mentoría ya está activa en tu perfil.", "success")
    return redirect(url_for(
        "opportunities.mentorship_success",
        checkout_id=checkout_id,
    ))


@opportunities_bp.route("/mentorship/checkout/success/<checkout_id>")
def mentorship_success(checkout_id):
    user = _current_user({"usuario"})
    if not user:
        return redirect(url_for("login"))
    checkout = _get_checkout(checkout_id)
    if (
        not checkout
        or str(checkout.get("user_id")) != str(user["id"])
        or checkout.get("status") != "approved"
    ):
        abort(404)
    plan = MENTORSHIP_PLANS.get(checkout.get("plan_id"))
    opportunity = _get_opportunity("mentorship", checkout.get("opportunity_id"))
    if not plan or not opportunity:
        abort(404)
    sessions = _list_mentorship_sessions(checkout_id, user["id"])
    checkout["created_at_display"] = _chile_datetime(checkout.get("created_at"))
    entitlement = next(
        (
            item for item in list_user_mentorships(user["id"])
            if item.get("checkout_id") == checkout_id
        ),
        {},
    )
    return render_template(
        "mentorship_success.html",
        name=user.get("name"),
        role=user.get("role"),
        checkout=checkout,
        plan=plan,
        opportunity=opportunity,
        entitlement=entitlement,
        sessions=sessions,
    )


@opportunities_bp.route(
    "/mentorship/checkout/<checkout_id>/schedule", methods=["POST"]
)
def schedule_mentorship_session(checkout_id):
    user = _current_user({"usuario"})
    if not user:
        return redirect(url_for("login"))
    checkout = _get_checkout(checkout_id)
    if (
        not checkout
        or str(checkout.get("user_id")) != str(user["id"])
        or checkout.get("status") != "approved"
    ):
        abort(404)
    try:
        requested_at = datetime.strptime(
            (request.form.get("scheduled_at") or "").strip(), "%Y-%m-%dT%H:%M"
        ).replace(tzinfo=ZoneInfo("America/Santiago"))
    except ValueError:
        flash("Selecciona una fecha y hora válidas para tu sesión.", "error")
        return redirect(url_for(
            "opportunities.mentorship_success",
            checkout_id=checkout_id,
        ))
    if requested_at <= datetime.now(ZoneInfo("America/Santiago")):
        flash("La fecha de la sesión debe ser futura.", "error")
        return redirect(url_for(
            "opportunities.mentorship_success",
            checkout_id=checkout_id,
        ))
    try:
        meeting_url = _valid_meeting_url(request.form.get("meeting_url"))
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for(
            "opportunities.mentorship_success",
            checkout_id=checkout_id,
        ))
    if checkout.get("plan_id") == "diagnostico" and _list_mentorship_sessions(
        checkout_id, user["id"]
    ):
        flash("El plan de Sesión Puntual ya tiene su sesión agendada.", "info")
        return redirect(url_for(
            "opportunities.mentorship_success",
            checkout_id=checkout_id,
        ))
    try:
        created = _create_mentorship_session(
            checkout,
            user["id"],
            requested_at.isoformat(timespec="minutes"),
            meeting_url,
        )
    except (FirebaseError, GoogleAPIError, sqlite3.Error):
        current_app.logger.exception(
            "Could not schedule mentorship session: checkout_id=%s", checkout_id
        )
        flash("No se pudo agendar la sesión. Inténtalo nuevamente.", "error")
        return redirect(url_for(
            "opportunities.mentorship_success",
            checkout_id=checkout_id,
        ))
    if not created:
        flash("Esta mentoría ya no está activa y no admite nuevas sesiones.", "error")
        return redirect(url_for("my_profile") + "#mentorships")
    flash("Primera sesión agendada correctamente.", "success")
    return redirect(url_for(
        "opportunities.mentorship_success",
        checkout_id=checkout_id,
    ))


@opportunities_bp.route(
    "/mentorship/sessions/<session_id>/complete", methods=["POST"]
)
def complete_mentorship_session(session_id):
    user = _current_user({"usuario"})
    if not user:
        return redirect(url_for("login"))
    if _services()["use_firebase"]:
        session_ref = _db().collection("mentorship_sessions").document(
            str(session_id)
        )
        session_doc = session_ref.get()
        appointment = session_doc.to_dict() if session_doc.exists else None
    else:
        conn = _sqlite_connection()
        try:
            row = conn.execute(
                "SELECT * FROM mentorship_sessions WHERE id=?",
                (str(session_id),),
            ).fetchone()
            appointment = dict(row) if row else None
        finally:
            conn.close()
    if not appointment or str(appointment.get("user_id")) != str(user["id"]):
        abort(404)
    scheduled_at = _chile_datetime(appointment.get("scheduled_at"))
    if (
        appointment.get("status") != "scheduled"
        or not isinstance(scheduled_at, datetime)
        or scheduled_at > datetime.now(ZoneInfo("America/Santiago"))
    ):
        flash("Solo puedes marcar como realizada una sesión agendada que ya ocurrió.", "error")
        return redirect(url_for("my_profile") + "#mentorships")
    if _services()["use_firebase"]:
        session_ref.update({"status": "completed"})
    else:
        conn = _sqlite_connection()
        try:
            conn.execute(
                "UPDATE mentorship_sessions SET status='completed' WHERE id=?",
                (str(session_id),),
            )
            conn.commit()
        finally:
            conn.close()
    flash("Sesión marcada como realizada.", "success")
    return redirect(url_for("my_profile") + "#mentorships")


@opportunities_bp.route("/mentorship/checkout/webhook", methods=["POST"])
def mercadopago_webhook():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        abort(400)
    event_data = body.get("data")
    if not isinstance(event_data, dict):
        event_data = {}
    data_id = str(request.args.get("data.id") or event_data.get("id") or "")
    if not data_id or not _verify_webhook_signature(data_id):
        abort(401)
    event_type = request.args.get("type") or body.get("type")
    try:
        if event_type == "payment":
            entity = _payment_request("GET", f"/v1/payments/{data_id}")
            checkout_id = str(entity.get("external_reference") or "")
            checkout = _get_checkout(checkout_id)
            if checkout and checkout["plan_id"] == "diagnostico":
                if _verify_payment(checkout, entity):
                    _activate_checkout(checkout, data_id)
                elif entity.get("status") in {"rejected", "cancelled"}:
                    _update_checkout(checkout_id, entity["status"])
        elif event_type in {"subscription_preapproval", "preapproval"}:
            entity = _payment_request("GET", f"/preapproval/{data_id}")
            checkout_id = str(entity.get("external_reference") or "")
            checkout = _get_checkout(checkout_id)
            if checkout and checkout["plan_id"] != "diagnostico":
                if _verify_subscription(checkout, entity):
                    _activate_checkout(checkout, data_id)
                elif entity.get("status") in {"cancelled", "paused", "rejected"}:
                    _update_checkout(checkout_id, entity["status"])
    except (MercadoPagoError, FirebaseError, GoogleAPIError, sqlite3.Error):
        current_app.logger.exception("Mercado Pago webhook processing failed.")
        return "", 503
    return "", 200


@opportunities_bp.route("/opportunities/<kind>/<opportunity_id>/apply", methods=["POST"])
def submit_opportunity_application(kind, opportunity_id):
    user = _current_user({"usuario"})
    if not user:
        return redirect(url_for("login"))
    if kind not in VALID_KINDS:
        abort(404)
    opportunity = _get_opportunity(kind, opportunity_id)
    if not opportunity or not _active(opportunity):
        flash("Esta oportunidad no está publicada o se encuentra fuera de vigencia.", "error")
        return redirect(url_for("opportunities.opportunity_list"))
    if kind == "mentorship":
        flash("Para solicitar una mentoría, selecciona primero uno de los planes de pago.", "info")
        return redirect(url_for(
            "opportunities.opportunity_detail",
            kind=kind,
            opportunity_id=opportunity_id,
        ))
    if _application_exists(kind, opportunity_id, user["id"]):
        flash("Ya enviaste una solicitud para esta oportunidad.", "info")
        return redirect(url_for(
            "opportunities.opportunity_detail",
            kind=kind,
            opportunity_id=opportunity_id,
        ))

    attachment = None
    try:
        if kind == "scholarship":
            attachment_id = hashlib.sha256(
                f"{user['id']}:{opportunity_id}".encode("utf-8")
            ).hexdigest()
            attachment = _upload_attachment(request.files.get("attachment"), attachment_id)
        elif request.files.get("attachment") and request.files["attachment"].filename:
            flash("Las solicitudes de mentoría no reciben archivos adjuntos.", "error")
            return redirect(url_for(
                "opportunities.opportunity_detail",
                kind=kind,
                opportunity_id=opportunity_id,
            ))
        application_id = _create_application(kind, opportunity_id, user, attachment)
    except ValueError as exc:
        _delete_attachment(attachment)
        flash(str(exc), "error")
        return redirect(url_for(
            "opportunities.opportunity_detail",
            kind=kind,
            opportunity_id=opportunity_id,
        ))
    except AlreadyExists:
        _delete_attachment(attachment)
        flash("Ya enviaste una solicitud para esta oportunidad.", "info")
        return redirect(url_for(
            "opportunities.opportunity_detail",
            kind=kind,
            opportunity_id=opportunity_id,
        ))
    except sqlite3.IntegrityError:
        _delete_attachment(attachment)
        flash("Ya enviaste una solicitud para esta oportunidad.", "info")
        return redirect(url_for(
            "opportunities.opportunity_detail",
            kind=kind,
            opportunity_id=opportunity_id,
        ))
    except StorageNotConfigured:
        current_app.logger.error("FIREBASE_STORAGE_BUCKET is required to accept scholarship attachments.")
        flash("La carga de antecedentes no está configurada. Retira el archivo para enviar la postulación sin adjunto.", "error")
        return redirect(url_for(
            "opportunities.opportunity_detail",
            kind=kind,
            opportunity_id=opportunity_id,
        ))
    except (FirebaseError, GoogleAPIError, sqlite3.Error):
        _delete_attachment(attachment)
        current_app.logger.exception("Opportunity submission failed: kind=%s", kind)
        flash("No se pudo completar la solicitud. Inténtalo nuevamente más tarde.", "error")
        return redirect(url_for(
            "opportunities.opportunity_detail",
            kind=kind,
            opportunity_id=opportunity_id,
        ))

    application_url = url_for("opportunities.admin_applications")
    try:
        _services()["notify_admins"](
            f"{kind}_application",
            f"Nueva solicitud de {_kind_label(kind).lower()}",
            f"{user.get('name') or 'Un usuario'} envió una solicitud para “{opportunity.get('title', '')}”.",
            application_url,
        )
    except (FirebaseError, GoogleAPIError, sqlite3.Error):
        current_app.logger.exception(
            "Application saved but admin notification failed: kind=%s application_id=%s.",
            kind,
            application_id,
        )
        flash("La solicitud quedó registrada, pero no se pudo notificar al administrador.", "warning")
    else:
        flash("Tu solicitud fue enviada y quedó pendiente de revisión.", "success")
    return redirect(url_for(
        "opportunities.opportunity_detail",
        kind=kind,
        opportunity_id=opportunity_id,
    ))


@opportunities_bp.route("/admin/opportunities", methods=["GET", "POST"])
def admin_opportunities():
    user = _current_user({"admin"})
    if not user:
        return redirect(url_for("login"))
    if request.method == "POST":
        data, error = _validate_opportunity(request.form)
        if error:
            flash(error, "error")
            return redirect(url_for("opportunities.admin_opportunities"))
        _save_opportunity(data["kind"], None, data, user["id"])
        flash(
            f"{_kind_label(data['kind'])} publicada correctamente."
            if data["published"]
            else f"Borrador de {_kind_label(data['kind']).lower()} guardado.",
            "success",
        )
        return redirect(url_for("opportunities.admin_opportunities"))
    return render_template(
        "admin_opportunities.html",
        name=user.get("name"),
        role=user.get("role"),
        scholarships=_list_opportunities("scholarship"),
        mentorships=_list_opportunities("mentorship"),
    )


@opportunities_bp.route(
    "/admin/opportunities/<kind>/<opportunity_id>/edit",
    methods=["POST"],
)
def edit_opportunity(kind, opportunity_id):
    user = _current_user({"admin"})
    if not user:
        return redirect(url_for("login"))
    if kind not in VALID_KINDS:
        abort(404)
    data, error = _validate_opportunity({**request.form, "kind": kind})
    if error:
        flash(error, "error")
    else:
        _save_opportunity(kind, opportunity_id, data, user["id"])
        flash("La oportunidad fue actualizada.", "success")
    return redirect(url_for("opportunities.admin_opportunities"))


@opportunities_bp.route("/admin/opportunity-applications")
def admin_applications():
    user = _current_user({"admin"})
    if not user:
        return redirect(url_for("login"))
    return render_template(
        "admin_applications.html",
        name=user.get("name"),
        role=user.get("role"),
        applications=_list_applications(),
        statuses=[
            {"value": value, "label": label}
            for value, label in APPLICATION_STATUS_LABELS.items()
        ],
    )


@opportunities_bp.route(
    "/admin/opportunity-applications/<kind>/<application_id>/status",
    methods=["POST"],
)
def review_application(kind, application_id):
    user = _current_user({"admin"})
    if not user:
        return redirect(url_for("login"))
    if kind not in VALID_KINDS:
        abort(404)
    status = (request.form.get("status") or "").strip()
    if status not in VALID_APPLICATION_STATUSES:
        flash("El estado indicado no es válido.", "error")
        return redirect(url_for("opportunities.admin_applications"))
    application = _get_application(kind, application_id)
    if not application:
        abort(404)
    old_status = application.get("status")
    if old_status != status:
        _update_application_status(kind, application_id, status)
        opportunity = _get_opportunity(kind, application.get("opportunity_id")) or {}
        status_text = APPLICATION_STATUS_LABELS[status]
        try:
            _services()["notify_user"](
                application["user_id"],
                f"{kind}_application",
                f"Actualización de tu solicitud de {_kind_label(kind).lower()}",
                f"El estado de tu solicitud para “{opportunity.get('title', 'la oportunidad')}” cambió a {status_text}.",
                url_for("opportunities.opportunity_list"),
            )
        except (FirebaseError, GoogleAPIError, sqlite3.Error):
            current_app.logger.exception(
                "Application status saved but user notification failed: kind=%s application_id=%s.",
                kind,
                application_id,
            )
            flash("El estado quedó guardado, pero no se pudo enviar la notificación.", "warning")
        else:
            flash("El estado se actualizó y el usuario fue notificado.", "success")
    else:
        flash("La solicitud ya tenía ese estado.", "info")
    return redirect(url_for("opportunities.admin_applications"))


@opportunities_bp.route(
    "/opportunity-applications/<kind>/<application_id>/attachment"
)
def download_application_attachment(kind, application_id):
    user = _current_user({"usuario", "admin"})
    if not user:
        return redirect(url_for("login"))
    if kind != "scholarship":
        abort(404)
    application = _get_application(kind, application_id)
    if not application or not application.get("attachment_path"):
        abort(404)
    if user.get("role") != "admin" and str(application.get("user_id")) != str(user["id"]):
        abort(403)

    try:
        blob = _storage_bucket().blob(application["attachment_path"])
        if not blob.exists():
            abort(404)
        signed_url = blob.generate_signed_url(
            expiration=timedelta(minutes=5),
            method="GET",
            response_disposition="attachment",
        )
    except StorageNotConfigured:
        current_app.logger.error("FIREBASE_STORAGE_BUCKET is required to download application files.")
        return "El almacenamiento de antecedentes no está configurado.", 503
    except (FirebaseError, GoogleAPIError):
        current_app.logger.exception("Application attachment download failed: application_id=%s.", application_id)
        return "No se pudo recuperar el antecedente en este momento.", 503
    return redirect(signed_url)
