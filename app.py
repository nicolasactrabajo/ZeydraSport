from flask import Flask, g, render_template, request, redirect, url_for, flash, session, abort
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, timedelta
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen
import json
import re
import sqlite3
import os
import uuid
import hashlib
import hmac
import secrets
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from mailtrap import Address, Mail, MailtrapClient
from mailtrap.exceptions import MailtrapError

app_environment = os.getenv("APP_ENV", "development").strip().lower()
load_dotenv(
    dotenv_path=os.path.join(os.path.dirname(__file__), ".env"),
    override=app_environment != "production",
)

# ---------------------- CONFIGURACIÓN Y CONEXIÓN A FIREBASE ----------------------
import firebase_admin
from firebase_admin import auth as firebase_auth, credentials, firestore
from firebase_admin.exceptions import FirebaseError
from google.api_core.exceptions import AlreadyExists, GoogleAPIError
from werkzeug.exceptions import RequestEntityTooLarge
from firebase_auth_migration import FirebaseAuthUnavailable, sign_in_with_firebase
from opportunities import (
    list_active_opportunities,
    list_user_mentorships,
    mentorship_daily_metrics,
    opportunities_bp,
)
from firestore_schema import (
    COMMUNES_RM as COMUNAS_RM,
    catalog_collection,
    catalog_document_id,
    catalog_id_for_name,
    ensure_firestore_catalogs,
    get_catalog_items,
    get_catalog_name_maps,
    get_commune_names,
    hydrate_club,
    hydrate_user,
    membership_counts,
    upsert_membership,
    delete_memberships,
)

USE_FIREBASE = True
FIREBASE_AUTH_MODE = os.getenv("FIREBASE_AUTH_MODE", "legacy").strip().lower()
FIREBASE_WEB_API_KEY = os.getenv("FIREBASE_WEB_API_KEY", "").strip()
if FIREBASE_AUTH_MODE not in {"legacy", "progressive"}:
    raise RuntimeError("FIREBASE_AUTH_MODE debe ser 'legacy' o 'progressive'.")
if FIREBASE_AUTH_MODE == "progressive" and not FIREBASE_WEB_API_KEY:
    raise RuntimeError(
        "FIREBASE_WEB_API_KEY es necesaria para habilitar la migración progresiva de Firebase Auth."
    )

# Inicialización de Firebase
if not firebase_admin._apps:
    cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if not cred_path:
        cred_path = os.path.join(os.path.dirname(__file__), "serviceAccountKey.json")
    if os.path.exists(cred_path):
        cred = credentials.Certificate(cred_path)
        firebase_admin.initialize_app(cred)
    else:
        print(
            "ADVERTENCIA: No se encontró la credencial de Firebase. Configura "
            "GOOGLE_APPLICATION_CREDENTIALS o agrega serviceAccountKey.json localmente."
        )

db_firestore = firestore.client()

# ---------------------- FLASK APP ----------------------
app = Flask(__name__)
app_secret = os.getenv("FLASK_SECRET_KEY")
if not app_secret and app_environment == "production":
    raise RuntimeError("FLASK_SECRET_KEY debe configurarse en producción.")
if not app_secret:
    app_secret = secrets.token_urlsafe(48)
    app.logger.warning("FLASK_SECRET_KEY no está configurada; se usará una clave temporal de desarrollo.")
app.secret_key = app_secret
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=app_environment == "production",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)
MAX_ACTIVITY_IMAGE_BYTES = 8 * 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = MAX_ACTIVITY_IMAGE_BYTES + 1024 * 1024
PRIMARY_ADMIN_EMAIL = os.getenv("PRIMARY_ADMIN_EMAIL", "").strip().lower() or "admin@zeydra.cl"
CHILE_TIMEZONE = ZoneInfo("America/Santiago")
SLOW_REQUEST_THRESHOLD_MS = 3000
ADVERTISEMENT_COLLECTION = "advertisements"
ADVERTISEMENT_SEED_STATE = "defaults_v1"
ADVERTISEMENT_COPY_MIGRATION_STATE = "specific_copy_v1"
LEGACY_DEFAULT_ADVERTISEMENT_COPY = {
    "sample-weights": (
        "Pesas para entrenar en casa",
        "Explora opciones de pesas y accesorios para tu rutina.",
    ),
    "sample-equipment": (
        "Implementación deportiva",
        "Encuentra implementos para entrenar y practicar deporte.",
    ),
    "sample-sportswear": (
        "Ropa deportiva",
        "Conoce prendas y accesorios para acompañar tu actividad.",
    ),
    "sample-supplements": (
        "Suplementos deportivos",
        "Revisa alternativas de nutrición y suplementos deportivos.",
    ),
}
DEFAULT_ADVERTISEMENTS = (
    {
        "id": "sample-weights",
        "brand": "Mercado Libre",
        "title": "Set de mancuernas ajustables para fuerza",
        "category": "Pesas",
        "description": "Mancuernas con discos intercambiables para progresar en rutinas de fuerza desde casa.",
        "image_url": "",
        "target_url": "https://listado.mercadolibre.cl/pesas",
    },
    {
        "id": "sample-equipment",
        "brand": "Falabella",
        "title": "Balón de fútbol para entrenamiento y partido",
        "category": "Implementación",
        "description": "Balón resistente para ejercicios técnicos, control y juego en cancha.",
        "image_url": "",
        "target_url": "https://www.falabella.com/falabella-cl/search?Ntt=implementos%20deportivos",
    },
    {
        "id": "sample-sportswear",
        "brand": "Falabella",
        "title": "Polera técnica transpirable para entrenar",
        "category": "Ropa deportiva",
        "description": "Prenda liviana de secado rápido para entrenamientos y actividad al aire libre.",
        "image_url": "",
        "target_url": "https://www.falabella.com/falabella-cl/search?Ntt=ropa%20deportiva",
    },
    {
        "id": "sample-supplements",
        "brand": "All Nutrition",
        "title": "Proteína whey para recuperación muscular",
        "category": "Suplementos",
        "description": "Alternativa en polvo para complementar la ingesta proteica después del entrenamiento.",
        "image_url": "",
        "target_url": "https://www.allnutrition.cl/collections/proteinas",
    },
)
LOGIN_ATTEMPT_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_ATTEMPTS = 10
PASSWORD_RESET_TTL_SECONDS = 10 * 60
PASSWORD_RESET_MAX_ATTEMPTS = 5
_login_attempts = {}
_login_attempts_lock = threading.Lock()
_PERFORMANCE_CACHE = {}
_PERFORMANCE_CACHE_LOCK = threading.Lock()


def performance_cache_get(key, ttl_seconds):
    now = time.monotonic()
    with _PERFORMANCE_CACHE_LOCK:
        entry = _PERFORMANCE_CACHE.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if expires_at <= now:
            _PERFORMANCE_CACHE.pop(key, None)
            return None
        return value


def performance_cache_set(key, value, ttl_seconds):
    with _PERFORMANCE_CACHE_LOCK:
        _PERFORMANCE_CACHE[key] = (time.monotonic() + ttl_seconds, value)


def performance_cache_invalidate(prefix=None):
    with _PERFORMANCE_CACHE_LOCK:
        if prefix is None:
            _PERFORMANCE_CACHE.clear()
            return
        for key in [key for key in _PERFORMANCE_CACHE if key.startswith(prefix)]:
            _PERFORMANCE_CACHE.pop(key, None)


def _is_valid_advertisement_url(value):
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        return False
    try:
        parsed = urlparse(value)
        return (
            parsed.scheme.lower() in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        return False


def ensure_default_advertisements():
    if not USE_FIREBASE:
        return

    seed_state_ref = db_firestore.collection("advertisement_metadata").document(
        ADVERTISEMENT_SEED_STATE
    )
    if not seed_state_ref.get().exists:
        existing_ad = next(
            db_firestore.collection(ADVERTISEMENT_COLLECTION).limit(1).stream(),
            None,
        )
        initialized_at = datetime.now().astimezone().isoformat(timespec="seconds")
        batch = db_firestore.batch()
        if existing_ad is None:
            for advertisement in DEFAULT_ADVERTISEMENTS:
                data = {
                    key: value for key, value in advertisement.items() if key != "id"
                }
                data.update({
                    "active": True,
                    "created_at": initialized_at,
                    "updated_at": initialized_at,
                })
                batch.create(
                    db_firestore.collection(ADVERTISEMENT_COLLECTION).document(
                        advertisement["id"]
                    ),
                    data,
                )
        batch.create(seed_state_ref, {
            "defaults_seeded": existing_ad is None,
            "created_at": initialized_at,
        })
        try:
            batch.commit()
        except AlreadyExists:
            if not seed_state_ref.get().exists:
                raise

    migration_ref = db_firestore.collection("advertisement_metadata").document(
        ADVERTISEMENT_COPY_MIGRATION_STATE
    )
    if migration_ref.get().exists:
        return

    current_defaults = {
        advertisement["id"]: advertisement
        for advertisement in DEFAULT_ADVERTISEMENTS
    }
    migration_time = datetime.now().astimezone().isoformat(timespec="seconds")
    migration_batch = db_firestore.batch()
    for advertisement_id, legacy_copy in LEGACY_DEFAULT_ADVERTISEMENT_COPY.items():
        advertisement_ref = db_firestore.collection(
            ADVERTISEMENT_COLLECTION
        ).document(advertisement_id)
        snapshot = advertisement_ref.get()
        data = snapshot.to_dict() or {}
        if (
            snapshot.exists
            and data.get("title") == legacy_copy[0]
            and data.get("description") == legacy_copy[1]
        ):
            updated_copy = current_defaults[advertisement_id]
            migration_batch.update(advertisement_ref, {
                "title": updated_copy["title"],
                "description": updated_copy["description"],
                "updated_at": migration_time,
            })
    migration_batch.create(migration_ref, {"created_at": migration_time})
    try:
        migration_batch.commit()
    except AlreadyExists:
        if not migration_ref.get().exists:
            raise


def list_advertisements():
    if not USE_FIREBASE:
        raise RuntimeError("La gestión de Publicidad requiere Firestore.")
    advertisements = []
    for doc in db_firestore.collection(ADVERTISEMENT_COLLECTION).stream():
        advertisement = doc.to_dict() or {}
        advertisement["id"] = doc.id
        advertisements.append(advertisement)
    return sorted(
        advertisements,
        key=lambda item: (
            str(item.get("created_at") or ""),
            str(item.get("brand") or "").casefold(),
        ),
        reverse=True,
    )


def get_active_advertisements():
    cached = performance_cache_get("public_advertisements", 60)
    if cached is not None:
        return [dict(advertisement) for advertisement in cached]
    active = [
        advertisement
        for advertisement in list_advertisements()
        if advertisement.get("active") is True
        and _is_valid_advertisement_url(advertisement.get("target_url"))
        and (
            not advertisement.get("image_url")
            or _is_valid_advertisement_url(advertisement.get("image_url"))
        )
    ]
    performance_cache_set("public_advertisements", active, 60)
    return [dict(advertisement) for advertisement in active]


def get_advertisements_for_role(role):
    if role not in {"usuario", "trabajador"}:
        return []
    return get_active_advertisements()


def _validate_advertisement_form(form):
    advertisement = {
        "brand": (form.get("brand") or "").strip(),
        "title": (form.get("title") or "").strip(),
        "category": (form.get("category") or "").strip(),
        "description": (form.get("description") or "").strip(),
        "image_url": (form.get("image_url") or "").strip(),
        "target_url": (form.get("target_url") or "").strip(),
        "active": form.get("active") == "on",
    }

    required_fields = ("brand", "title", "category", "description", "target_url")
    if any(not advertisement[field] for field in required_fields):
        return None, "Completa marca, nombre, categoría, descripción y enlace."
    if (
        len(advertisement["brand"]) > 80
        or len(advertisement["title"]) > 120
        or len(advertisement["category"]) > 60
        or len(advertisement["description"]) > 300
        or len(advertisement["target_url"]) > 2048
        or len(advertisement["image_url"]) > 2048
    ):
        return None, "Revisa los límites de longitud de los campos del anuncio."
    if not _is_valid_advertisement_url(advertisement["target_url"]):
        return None, "El enlace del anuncio debe ser una URL válida http:// o https://."
    if (
        advertisement["image_url"]
        and not _is_valid_advertisement_url(advertisement["image_url"])
    ):
        return None, "La imagen debe usar una URL válida http:// o https://."
    return advertisement, None


def _security_log(event, result, resource_type="", resource_id=""):
    def safe_value(value):
        return re.sub(r"[^A-Za-z0-9._:-]", "_", str(value or ""))[:100]

    actor_id = session.get("user_id")
    app.logger.info(
        "security_event event=%s result=%s actor_id=%s resource_type=%s "
        "resource_id=%s endpoint=%s",
        safe_value(event),
        safe_value(result),
        safe_value(actor_id),
        safe_value(resource_type),
        safe_value(resource_id),
        safe_value(request.endpoint),
    )


def _check_login_rate_limit(email):
    now = time.time()
    key_material = f"{email}:{request.remote_addr or 'unknown'}"
    key = hmac.new(
        app.secret_key.encode("utf-8"),
        key_material.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    with _login_attempts_lock:
        recent_attempts = [
            timestamp
            for timestamp in _login_attempts.get(key, [])
            if now - timestamp < LOGIN_ATTEMPT_WINDOW_SECONDS
        ]
        if recent_attempts:
            _login_attempts[key] = recent_attempts
        else:
            _login_attempts.pop(key, None)
        return key, len(recent_attempts) >= LOGIN_MAX_ATTEMPTS


def _record_login_failure(key):
    now = time.time()
    with _login_attempts_lock:
        attempts = [
            timestamp
            for timestamp in _login_attempts.get(key, [])
            if now - timestamp < LOGIN_ATTEMPT_WINDOW_SECONDS
        ]
        attempts.append(now)
        if key not in _login_attempts and len(_login_attempts) >= 10000:
            _login_attempts.pop(next(iter(_login_attempts)))
        _login_attempts[key] = attempts


def _clear_login_failures(key):
    with _login_attempts_lock:
        _login_attempts.pop(key, None)


def _password_reset_email_hash(email):
    return hmac.new(
        app.secret_key.encode("utf-8"),
        email.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _password_reset_code_hash(email, code):
    return hmac.new(
        app.secret_key.encode("utf-8"),
        f"{email}:{code}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _is_mail_placeholder(value):
    normalized = str(value or "").strip().lower()
    return (
        not normalized
        or "reemplazar" in normalized
        or "replace" in normalized
        or "changeme" in normalized
        or "placeholder" in normalized
        or "dummy" in normalized
        or "sample" in normalized
        or normalized.endswith(".invalid")
    )


def _password_reset_mail_missing_settings():
    if os.getenv("MAIL_PROVIDER", "sandbox").strip().lower() == "live":
        missing = []
        for setting in (
            "MAILTRAP_API_TOKEN",
            "MAILTRAP_SENDER_EMAIL",
            "MAILTRAP_SENDER_NAME",
        ):
            if _is_mail_placeholder(os.getenv(setting, "")):
                missing.append(setting)
        return missing

    missing = []
    for setting in ("MAIL_SERVER", "MAIL_DEFAULT_SENDER"):
        if _is_mail_placeholder(os.getenv(setting, "")):
            missing.append(setting)

    username = os.getenv("MAIL_USERNAME", "").strip()
    password = os.getenv("MAIL_PASSWORD", "").strip()
    if bool(username) != bool(password):
        missing.append("MAIL_USERNAME/MAIL_PASSWORD (ambos o ninguno)")
    elif username and (
        _is_mail_placeholder(username) or _is_mail_placeholder(password)
    ):
        missing.append("MAIL_USERNAME/MAIL_PASSWORD (reemplazar placeholders)")
    return missing


def _password_reset_mail_error_detail(exc):
    detail = str(exc)
    for setting in (
        "MAIL_USERNAME",
        "MAIL_PASSWORD",
        "MAILTRAP_API_TOKEN",
    ):
        secret = os.getenv(setting, "")
        if secret:
            detail = detail.replace(secret, "[redacted]")
    return detail


def _send_password_reset_code(email, code):
    missing = _password_reset_mail_missing_settings()
    if missing:
        raise RuntimeError(
            "Configura estas variables de correo: " + ", ".join(missing)
        )

    if os.getenv("MAIL_PROVIDER", "sandbox").strip().lower() == "live":
        client = MailtrapClient(token=os.getenv("MAILTRAP_API_TOKEN", "").strip())
        message = Mail(
            sender=Address(
                email=os.getenv("MAILTRAP_SENDER_EMAIL", "").strip(),
                name=os.getenv("MAILTRAP_SENDER_NAME", "").strip(),
            ),
            to=[Address(email=email)],
            subject="Código para recuperar tu contraseña",
            text=(
                f"Tu código de recuperación es {code}. "
                "Vence en 10 minutos y solo puede utilizarse una vez."
            ),
        )
        client.send(message)
        return

    host = os.getenv("MAIL_SERVER", "").strip()
    sender = os.getenv("MAIL_DEFAULT_SENDER", "").strip()
    username = os.getenv("MAIL_USERNAME", "").strip()
    password = os.getenv("MAIL_PASSWORD", "")
    try:
        port = int(os.getenv("MAIL_PORT", "587"))
    except ValueError as exc:
        raise RuntimeError("MAIL_PORT debe ser un puerto numérico.") from exc
    if not 1 <= port <= 65535:
        raise RuntimeError("MAIL_PORT debe estar entre 1 y 65535.")

    use_ssl = os.getenv("MAIL_USE_SSL", "").strip().lower() in {"1", "true", "yes"}
    default_tls = "false" if use_ssl else "true"
    use_tls = os.getenv("MAIL_USE_TLS", default_tls).strip().lower() in {
        "1", "true", "yes"
    }
    if use_ssl and use_tls:
        raise RuntimeError("MAIL_USE_SSL y MAIL_USE_TLS no pueden activarse juntos.")
    if not use_ssl and not use_tls:
        raise RuntimeError("El envío del código requiere TLS o SSL.")

    message = EmailMessage()
    message["Subject"] = "Código para recuperar tu contraseña"
    message["From"] = sender
    message["To"] = email
    message.set_content(
        f"Tu código de recuperación es {code}. "
        "Vence en 10 minutos y solo puede utilizarse una vez."
    )

    smtp_class = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    smtp_options = {"timeout": 10}
    if use_ssl:
        smtp_options["context"] = ssl.create_default_context()
    with smtp_class(host, port, **smtp_options) as smtp:
        if use_tls:
            smtp.starttls(context=ssl.create_default_context())
        if username:
            smtp.login(username, password)
        smtp.send_message(message)


def _store_password_reset_code(email_hash, code_hash, expires_at):
    now = int(time.time())
    if USE_FIREBASE:
        ref = db_firestore.collection("password_reset_codes").document(email_hash)
        transaction = db_firestore.transaction()

        @firestore.transactional
        def store(transaction):
            snapshot = ref.get(transaction=transaction)
            current = snapshot.to_dict() or {}
            last_sent_at = int(current.get("last_sent_at") or 0)
            if now - last_sent_at < 60:
                return False
            transaction.set(ref, {
                "otp_hash": code_hash,
                "expires_at": expires_at,
                "attempts": 0,
                "used": False,
                "last_sent_at": now,
            })
            return True

        return store(transaction)

    conn = conn_db()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS password_reset_codes ("
            "email_hash TEXT PRIMARY KEY, otp_hash TEXT NOT NULL, "
            "expires_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
            "used INTEGER NOT NULL DEFAULT 0, last_sent_at INTEGER NOT NULL)"
        )
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT last_sent_at FROM password_reset_codes WHERE email_hash=?",
            (email_hash,),
        ).fetchone()
        if row and now - int(row["last_sent_at"]) < 60:
            conn.rollback()
            return False
        conn.execute(
            "INSERT INTO password_reset_codes "
            "(email_hash,otp_hash,expires_at,attempts,used,last_sent_at) "
            "VALUES (?,?,?,0,0,?) ON CONFLICT(email_hash) DO UPDATE SET "
            "otp_hash=excluded.otp_hash,expires_at=excluded.expires_at,"
            "attempts=0,used=0,last_sent_at=excluded.last_sent_at",
            (email_hash, code_hash, expires_at, now),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def _consume_password_reset_code(email_hash, supplied_hash):
    now = int(time.time())
    if USE_FIREBASE:
        ref = db_firestore.collection("password_reset_codes").document(email_hash)
        transaction = db_firestore.transaction()

        @firestore.transactional
        def consume(transaction):
            snapshot = ref.get(transaction=transaction)
            if not snapshot.exists:
                return "invalid"
            record = snapshot.to_dict() or {}
            if record.get("used") or int(record.get("expires_at") or 0) <= now:
                return "invalid"
            attempts = int(record.get("attempts") or 0)
            if attempts >= PASSWORD_RESET_MAX_ATTEMPTS:
                return "invalid"
            if not hmac.compare_digest(str(record.get("otp_hash") or ""), supplied_hash):
                transaction.update(ref, {"attempts": attempts + 1})
                return "invalid"
            transaction.update(ref, {"used": True})
            return "valid"

        return consume(transaction)

    conn = conn_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT otp_hash,expires_at,attempts,used FROM password_reset_codes "
            "WHERE email_hash=?",
            (email_hash,),
        ).fetchone()
        if (
            not row
            or row["used"]
            or int(row["expires_at"]) <= now
            or int(row["attempts"]) >= PASSWORD_RESET_MAX_ATTEMPTS
        ):
            conn.commit()
            return "invalid"
        if not hmac.compare_digest(str(row["otp_hash"]), supplied_hash):
            conn.execute(
                "UPDATE password_reset_codes SET attempts=attempts+1 WHERE email_hash=?",
                (email_hash,),
            )
            conn.commit()
            return "invalid"
        conn.execute(
            "UPDATE password_reset_codes SET used=1 WHERE email_hash=?",
            (email_hash,),
        )
        conn.commit()
        return "valid"
    finally:
        conn.close()


@app.before_request
def start_request_timer():
    g.request_started_at = time.perf_counter()


@app.before_request
def protect_application_posts():
    if (
        request.method != "POST"
        or request.endpoint is None
        or request.endpoint == "opportunities.mercadopago_webhook"
    ):
        return None
    expected = session.get("_csrf_token", "")
    supplied = request.form.get("csrf_token", "") or request.headers.get(
        "X-CSRF-Token", ""
    )
    if not expected or not secrets.compare_digest(expected, supplied):
        _security_log("csrf_rejected", "denied")
        abort(400)
    return None


@app.before_request
def refresh_authenticated_role():
    if session.get("user_id") and request.endpoint not in {"static", "login", "register"}:
        if not sync_session_user():
            session.clear()


@app.after_request
def record_request_duration(response):
    started_at = getattr(g, "request_started_at", None)
    if started_at is not None:
        duration_ms = (time.perf_counter() - started_at) * 1000
        response.headers["X-Response-Time-ms"] = f"{duration_ms:.1f}"
        if duration_ms >= SLOW_REQUEST_THRESHOLD_MS:
            app.logger.warning(
                "Slow request: endpoint=%s duration_ms=%.1f",
                request.endpoint or "unknown",
                duration_ms,
            )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if app_environment == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.endpoint == "static":
        response.headers["Cache-Control"] = "public, max-age=604800"
    if request.endpoint in {"login", "register", "forgot_password", "reset_password"}:
        response.headers["Cache-Control"] = "no-store"
    if response.status_code in {401, 403}:
        _security_log("access_denied", response.status_code)
    return response


@app.context_processor
def provide_csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return {
        "csrf_token": session["_csrf_token"],
        "advertisement_management_enabled": (
            "manage_advertisements" in app.view_functions
        ),
    }


@app.errorhandler(RequestEntityTooLarge)
def handle_request_too_large(_error):
    return "La solicitud supera el límite de carga permitido. Revisa el máximo de 8 MB por archivo.", 413


def save_activity_image(upload):
    if not upload or not upload.filename:
        return None

    extension = os.path.splitext(upload.filename)[1].lower()
    if extension not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise ValueError("Formato no permitido. Usa una imagen JPG, PNG o WEBP.")

    header = upload.stream.read(12)
    upload.stream.seek(0)
    valid_signatures = {
        ".jpg": lambda data: data.startswith(b"\xff\xd8\xff"),
        ".jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
        ".png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
        ".webp": lambda data: len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP",
    }
    if not valid_signatures[extension](header):
        raise ValueError("El archivo no contiene una imagen válida para el formato seleccionado.")

    upload.stream.seek(0, os.SEEK_END)
    file_size = upload.stream.tell()
    upload.stream.seek(0)
    if file_size > MAX_ACTIVITY_IMAGE_BYTES:
        raise ValueError("La imagen no puede superar los 8 MB.")

    filename = f"{uuid.uuid4().hex}{extension}"
    relative_path = os.path.join("uploads", "activities", filename)
    absolute_path = os.path.join(app.static_folder, relative_path)
    os.makedirs(os.path.dirname(absolute_path), exist_ok=True)
    upload.save(absolute_path)
    return url_for("static", filename=relative_path.replace(os.sep, "/"))

# ---------------------- BASE DE DATOS LOCAL (database.db conservada) ----------------------
def conn_db():
    conn = sqlite3.connect("database.db")
    conn.row_factory = sqlite3.Row
    return conn


def get_request_cache():
    try:
        if not hasattr(g, "_startup_cache"):
            g._startup_cache = {}
        return g._startup_cache
    except RuntimeError:
        return None


def get_firestore_documents_by_id(collection_name, document_ids):
    document_ids = {
        str(document_id) for document_id in document_ids if document_id is not None
    }
    if not document_ids:
        return {}

    references = [
        db_firestore.collection(collection_name).document(document_id)
        for document_id in document_ids
    ]
    return {
        document.id: document
        for document in db_firestore.get_all(references)
    }


def ensure_columns(conn):
    c = conn.cursor()
    c.execute("PRAGMA table_info(users)")
    existing = {row["name"] for row in c.fetchall()}

    needed = {
        "bio": "TEXT DEFAULT ''",
        "interests": "TEXT DEFAULT ''",
        "comuna": "TEXT DEFAULT ''",
        "phone": "TEXT DEFAULT ''",
        "avatar_url": "TEXT DEFAULT ''",
        "created_at": "TEXT",
        "last_login": "TEXT",
        "auth_uid": "TEXT",
        "auth_migration_status": "TEXT DEFAULT ''",
    }

    for col, coldef in needed.items():
        if col not in existing:
            c.execute(f"ALTER TABLE users ADD COLUMN {col} {coldef}")

    c.execute("UPDATE users SET created_at = datetime('now') WHERE created_at IS NULL OR created_at = ''")
    conn.commit()


def ensure_club_columns(conn):
    c = conn.cursor()
    c.execute("PRAGMA table_info(clubs)")
    existing = {row["name"] for row in c.fetchall()}

    for col, coltype in {
        "worker_id": "INTEGER",
        "lat": "REAL",
        "lng": "REAL",
        "address": "TEXT DEFAULT ''",
        "website": "TEXT DEFAULT ''",
        "instagram": "TEXT DEFAULT ''",
        "whatsapp": "TEXT DEFAULT ''",
    }.items():
        if col not in existing:
            c.execute(f"ALTER TABLE clubs ADD COLUMN {col} {coltype}")
    conn.commit()


def ensure_membership_columns(conn):
    c = conn.cursor()
    c.execute("PRAGMA table_info(memberships)")
    existing = {row["name"] for row in c.fetchall()}

    if "joined_at" not in existing:
        c.execute("ALTER TABLE memberships ADD COLUMN joined_at TEXT")

    c.execute("UPDATE memberships SET joined_at = datetime('now') WHERE joined_at IS NULL OR joined_at = ''")
    conn.commit()


def ensure_club_join_request_columns(conn):
    c = conn.cursor()
    c.execute("PRAGMA table_info(club_join_requests)")
    existing = {row["name"] for row in c.fetchall()}

    if "decided_at" not in existing:
        c.execute("ALTER TABLE club_join_requests ADD COLUMN decided_at TEXT")

    conn.commit()


def ensure_label_columns(conn):
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS club_labels(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='club_labels'")
    if c.fetchone():
        c.execute("PRAGMA table_info(club_labels)")
        existing = {row["name"] for row in c.fetchall()}
        if "kind" not in existing:
            c.execute("ALTER TABLE club_labels ADD COLUMN kind TEXT")
        if "created_at" not in existing:
            c.execute("ALTER TABLE club_labels ADD COLUMN created_at TEXT DEFAULT CURRENT_TIMESTAMP")

    c.execute("SELECT COUNT(*) FROM club_labels")
    if c.fetchone()[0] == 0:
        default_labels = [
            ("Boxeo", "sport"),
            ("Airsoft", "sport"),
            ("Running", "sport"),
            ("Motociclismo", "sport"),
            ("Ciclismo", "sport"),
            ("Fútbol", "sport"),
            ("Recreativo", "club_category"),
            ("Competitivo", "club_category"),
            ("Familiar", "club_category"),
        ]
        c.executemany("INSERT INTO club_labels(name, kind) VALUES (?, ?)", default_labels)

    conn.commit()


def init_db():
    conn = conn_db()
    c = conn.cursor()

    c.execute("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            email TEXT UNIQUE,
            password TEXT,
            role TEXT DEFAULT 'usuario'
        )
    """)
    ensure_columns(conn)

    c.execute("""
        CREATE TABLE IF NOT EXISTS clubs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            comuna TEXT NOT NULL,
            schedule TEXT DEFAULT '',
            description TEXT DEFAULT '',
            image_url TEXT DEFAULT '',
            address TEXT DEFAULT '',
            website TEXT DEFAULT '',
            instagram TEXT DEFAULT '',
            whatsapp TEXT DEFAULT '',
            lat REAL,
            lng REAL
        )
    """)
    ensure_club_columns(conn)

    c.execute("""
        CREATE TABLE IF NOT EXISTS memberships(
            user_id INTEGER,
            club_id INTEGER,
            joined_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, club_id),
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (club_id) REFERENCES clubs(id)
        )
    """)
    ensure_membership_columns(conn)

    c.execute("""
        CREATE TABLE IF NOT EXISTS club_join_requests(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            message TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pendiente',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            decided_at TEXT,
            FOREIGN KEY(club_id) REFERENCES clubs(id),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    ensure_club_join_request_columns(conn)
    c.execute("""
        CREATE TABLE IF NOT EXISTS club_posts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL,
            worker_id INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'novedad',
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(club_id) REFERENCES clubs(id),
            FOREIGN KEY(worker_id) REFERENCES users(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS club_discussion_comments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_type TEXT NOT NULL CHECK(subject_type IN ('post', 'activity')),
            subject_id TEXT NOT NULL,
            club_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            parent_id INTEGER,
            body TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            is_hidden INTEGER NOT NULL DEFAULT 0,
            hidden_by INTEGER,
            hidden_at TEXT,
            FOREIGN KEY(user_id) REFERENCES users(id),
            FOREIGN KEY(parent_id) REFERENCES club_discussion_comments(id),
            FOREIGN KEY(hidden_by) REFERENCES users(id)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_discussion_subject ON club_discussion_comments(subject_type, subject_id, created_at)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS activity_promotion_requests(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            activity_id TEXT NOT NULL,
            club_id TEXT NOT NULL,
            worker_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pendiente'
                CHECK(status IN ('pendiente', 'aprobada', 'rechazada')),
            rejection_reason TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            decided_at TEXT,
            expires_at TEXT,
            FOREIGN KEY(worker_id) REFERENCES users(id)
        )
    """)
    c.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_promotion_one_pending
        ON activity_promotion_requests(activity_id) WHERE status='pendiente'
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_promotion_worker_status ON activity_promotion_requests(worker_id, status, created_at)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS notifications(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            target_url TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_notifications_recipient ON notifications(user_id, is_read, created_at)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS club_activities(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            club_id INTEGER NOT NULL,
            worker_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            location TEXT DEFAULT '',
            starts_at TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(club_id) REFERENCES clubs(id),
            FOREIGN KEY(worker_id) REFERENCES users(id)
        )
    """)
    c.execute("PRAGMA table_info(club_activities)")
    activity_columns = {row["name"] for row in c.fetchall()}
    if "image_url" not in activity_columns:
        c.execute("ALTER TABLE club_activities ADD COLUMN image_url TEXT DEFAULT ''")
    c.execute("""
        CREATE TABLE IF NOT EXISTS activity_attendance(
            activity_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'confirmada',
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(activity_id, user_id),
            FOREIGN KEY(activity_id) REFERENCES club_activities(id),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_club_requests_status ON club_join_requests(club_id, status, created_at)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_club_posts_feed ON club_posts(club_id, created_at)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_club_activities_calendar ON club_activities(club_id, starts_at)")
    ensure_label_columns(conn)

    c.execute("""
        CREATE TABLE IF NOT EXISTS solicitudes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            worker_id INTEGER,
            name TEXT,
            email TEXT,
            message TEXT,
            status TEXT DEFAULT 'pendiente',
            review_status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(worker_id) REFERENCES users(id)
        )
    """)
    c.execute("PRAGMA table_info(solicitudes)")
    solicitud_columns = {row["name"] for row in c.fetchall()}
    if "review_status" not in solicitud_columns:
        c.execute(
            "ALTER TABLE solicitudes ADD COLUMN review_status "
            "TEXT NOT NULL DEFAULT 'pending'"
        )
    c.execute("""
        CREATE TABLE IF NOT EXISTS direct_conversations(
            id TEXT PRIMARY KEY,
            admin_id TEXT NOT NULL,
            worker_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS direct_messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            sender_id TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(conversation_id) REFERENCES direct_conversations(id)
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_direct_messages_conversation
        ON direct_messages(conversation_id, created_at, id)
    """)

    c.execute("SELECT COUNT(*) FROM users")
    if c.fetchone()[0] == 0:
        bootstrap_email = os.getenv("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
        bootstrap_password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")
        if bootstrap_email and len(bootstrap_password) >= 12:
            c.execute("""
                INSERT INTO users(name, email, password, role)
                VALUES (?, ?, ?, ?)
            """, (
                "Administrador",
                bootstrap_email,
                generate_password_hash(bootstrap_password),
                "admin",
            ))
        elif bootstrap_email or bootstrap_password:
            app.logger.warning(
                "Bootstrap admin was not created: provide both values and a password of at least 12 characters."
            )

    c.execute("SELECT COUNT(*) FROM clubs")
    if c.fetchone()[0] == 0:
        clubs_seed = [
            ("Boxing Providencia", "Boxeo", "Providencia",
             "Lun-Mié-Vie 19:00", "Entrenamiento de boxeo recreativo y competitivo.", "",
             "Providencia, Av. Providencia 1234", "https://boxingclub.cl", "@boxingprovidencia", "+56912345678", None, None),
            ("Airsoft Renca Tactical", "Airsoft", "Renca",
             "Sábados 10:00", "Partidas organizadas + talleres de seguridad.", "",
             "Renca, Av. Domingo Santa María 5678", "https://airsoftclube.cl", "@rencatactical", "+56998765432", None, None),
            ("Running Ñuñoa Team", "Running", "Ñuñoa",
             "Mar-Jue 20:00", "Grupo de running urbano para todos los niveles.", "",
             "Ñuñoa, Av. Irarrázaval 3456", "https://runningnunoa.cl", "@runningnunoa", "+56911223344", None, None),
            ("Moto Enduro Santiago", "Motociclismo", "La Reina",
             "Domingos 9:00", "Salidas de enduro + técnica de manejo.", "",
             "La Reina, Calle Los Tilos 789", "https://motoenduro.cl", "@motoendurosant", "+56955667788", None, None),
        ]
        c.executemany("""
            INSERT INTO clubs(name, category, comuna, schedule, description, image_url, address, website, instagram, whatsapp, lat, lng)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, clubs_seed)

    conn.commit()
    conn.close()


if not USE_FIREBASE:
    init_db()
if USE_FIREBASE:
    ensure_firestore_catalogs(db_firestore)
    if os.getenv("APP_ENV", "development").strip().lower() == "development":
        ensure_default_advertisements()


def geocode_address(address, comuna=None):
    if not address:
        return None, None

    query = address.strip()
    if comuna and comuna.strip():
        query = f"{query}, {comuna.strip()}, Santiago, Chile"
    else:
        query = f"{query}, Santiago, Chile"

    encoded = quote(query)
    req = Request(
        f"https://nominatim.openstreetmap.org/search?format=jsonv2&limit=1&q={encoded}",
        headers={"User-Agent": "ZeydraSport/1.0"}
    )

    try:
        with urlopen(req, timeout=12) as response:
            data = json.load(response)
        if not data:
            return None, None
        return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception:
        return None, None


# ---------------------- UTILS ADAPTADOS A FIREBASE ----------------------
def get_user_by_email(email):
    if USE_FIREBASE:
        users_ref = db_firestore.collection("users").where("email", "==", email).limit(1).stream()
        for doc in users_ref:
            u = doc.to_dict()
            return hydrate_user(db_firestore, u or {}, doc.id)
        return None
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("SELECT * FROM users WHERE email=?", (email,))
        user = c.fetchone()
        conn.close()
        return dict(user) if user else None


def get_user_by_id(uid):
    request_cache = get_request_cache()
    cache_key = f"user_by_id:{str(uid)}"
    if request_cache is not None:
        cached = request_cache.get(cache_key)
        if cached is not None:
            return dict(cached) if isinstance(cached, dict) else cached
    if USE_FIREBASE:
        doc = db_firestore.collection("users").document(str(uid)).get()
        if doc.exists:
            user = hydrate_user(db_firestore, doc.to_dict() or {}, doc.id)
            if request_cache is not None:
                request_cache[cache_key] = user
            return user
        return None
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("SELECT * FROM users WHERE id=?", (uid,))
        user = c.fetchone()
        conn.close()
        result = dict(user) if user else None
        if request_cache is not None:
            request_cache[cache_key] = result
        return result


def get_users_by_ids(user_ids):
    ids = {str(user_id) for user_id in user_ids if user_id is not None}
    if not ids:
        return {}
    if USE_FIREBASE:
        documents = get_firestore_documents_by_id("users", ids)
        users = {}
        for document_id, document in documents.items():
            if document.exists:
                user = {
                    key: value
                    for key, value in (document.to_dict() or {}).items()
                    if key != "password"
                }
                user["id"] = document_id
                users[document_id] = user
        return users
    placeholders = ",".join("?" for _ in ids)
    conn = conn_db()
    try:
        rows = conn.execute(
            f"SELECT id,name,email,role FROM users WHERE id IN ({placeholders})",
            tuple(ids),
        ).fetchall()
        return {str(row["id"]): dict(row) for row in rows}
    finally:
        conn.close()


def sync_session_user():
    if getattr(g, "session_user_loaded", False):
        return g.session_user
    user_id = session.get("user_id")
    user = get_user_by_id(user_id) if user_id is not None else None
    g.session_user_loaded = True
    g.session_user = user
    if user:
        session["name"] = user.get("name")
        session["email"] = user.get("email")
        session["role"] = user.get("role")
    return user


def firebase_auth_sign_in(email, password):
    return sign_in_with_firebase(
        email,
        password,
        FIREBASE_WEB_API_KEY,
        firebase_auth.verify_id_token,
    )


def get_or_create_firebase_user(user, password):
    expected_uid = str(user["id"])
    email = str(user.get("email") or "").strip().lower()
    try:
        linked_user = firebase_auth.get_user_by_email(email)
    except firebase_auth.UserNotFoundError:
        linked_user = None

    if linked_user and linked_user.uid != expected_uid:
        app.logger.error(
            "Firebase Auth account conflict for legacy user id=%s; manual reconciliation required.",
            expected_uid,
        )
        return None
    if not linked_user:
        try:
            linked_user = firebase_auth.create_user(
                uid=expected_uid,
                email=email,
                password=password,
                display_name=user.get("name") or None,
            )
        except (firebase_auth.EmailAlreadyExistsError, firebase_auth.UidAlreadyExistsError):
            try:
                linked_user = firebase_auth.get_user_by_email(email)
            except firebase_auth.UserNotFoundError:
                app.logger.error(
                    "Firebase Auth UID/email conflict for legacy user id=%s; manual reconciliation required.",
                    expected_uid,
                )
                return None
            if linked_user.uid != expected_uid:
                app.logger.error(
                    "Firebase Auth account conflict for legacy user id=%s; manual reconciliation required.",
                    expected_uid,
                )
                return None
    return expected_uid


def complete_firebase_auth_link(user, uid):
    user_id = str(user["id"])
    if USE_FIREBASE:
        db_firestore.collection("users").document(user_id).update({
            "auth_uid": uid,
            "auth_migration_status": "migrated",
        })
    else:
        conn = conn_db()
        conn.execute(
            "UPDATE users SET auth_uid=?, auth_migration_status='migrated' WHERE id=?",
            (uid, user_id),
        )
        conn.commit()
        conn.close()


def authenticate_user(user, password):
    if FIREBASE_AUTH_MODE == "legacy":
        return "legacy" if check_password_hash(user.get("password", ""), password) else None

    auth_uid = user.get("auth_uid")
    if auth_uid:
        try:
            claims = firebase_auth_sign_in(user.get("email", ""), password)
        except FirebaseAuthUnavailable:
            if user.get("password") and check_password_hash(user["password"], password):
                app.logger.warning(
                    "Firebase Auth unavailable; temporary legacy sign-in used for user id=%s.",
                    user["id"],
                )
                return "legacy"
            raise
        if not claims or str(claims.get("uid")) != str(auth_uid):
            return None
        return "firebase"

    if not user.get("password") or not check_password_hash(user["password"], password):
        return None

    try:
        uid = get_or_create_firebase_user(user, password)
    except (FirebaseError, GoogleAPIError):
        app.logger.exception(
            "Could not create or resolve Firebase Auth identity for legacy user id=%s.",
            user["id"],
        )
        return "legacy"
    if not uid:
        return "legacy"
    try:
        claims = firebase_auth_sign_in(user.get("email", ""), password)
    except FirebaseAuthUnavailable:
        app.logger.warning(
            "Firebase Auth migration pending for legacy user id=%s; legacy credential retained.",
            user["id"],
        )
        return "legacy"
    if not claims or str(claims.get("uid")) != uid:
        app.logger.error(
            "Firebase Auth migration verification failed for legacy user id=%s.",
            user["id"],
        )
        return "legacy"
    try:
        complete_firebase_auth_link(user, uid)
    except (FirebaseError, GoogleAPIError, sqlite3.Error):
        app.logger.exception(
            "Firebase Auth account was verified but its profile link was not saved for user id=%s.",
            user["id"],
        )
        return "legacy"
    return "firebase"


def get_all_users(role=None, minimal=False):
    if USE_FIREBASE:
        users_query = db_firestore.collection("users")
        users_ref = (
            users_query.where("role", "==", role).stream()
            if role
            else users_query.stream()
        )
        users = []
        communes = {
            item["id"]: item["name"]
            for item in get_catalog_items(db_firestore, "communes")
        } if not minimal else {}
        for doc in users_ref:
            u = hydrate_user(db_firestore, doc.to_dict() or {}, doc.id, communes)
            u.pop("password", None)
            if minimal:
                u = {
                    "id": u.get("id"),
                    "name": u.get("name"),
                    "role": u.get("role"),
                }
            last_login = u.get("last_login")
            if last_login:
                try:
                    if isinstance(last_login, str):
                        last_login = datetime.fromisoformat(last_login)
                    u["last_login_display"] = last_login.astimezone().strftime("%d/%m/%Y %H:%M")
                except ValueError:
                    u["last_login_display"] = last_login
            else:
                u["last_login_display"] = None
            users.append(u)
        return users
    else:
        conn = conn_db()
        c = conn.cursor()
        if role:
            c.execute(
                "SELECT id, name, email, role, interests, last_login FROM users WHERE role=? ORDER BY id",
                (role,),
            )
        else:
            c.execute("SELECT id, name, email, role, interests, last_login FROM users ORDER BY id")
        users = []
        for row in c.fetchall():
            user = dict(row)
            user.pop("password", None)
            last_login = user["last_login"]
            if last_login:
                try:
                    user["last_login_display"] = datetime.fromisoformat(last_login).astimezone().strftime("%d/%m/%Y %H:%M")
                except ValueError:
                    user["last_login_display"] = last_login
            else:
                user["last_login_display"] = None
            users.append(user)
        conn.close()
        return users


def get_all_clubs():
    cached = performance_cache_get("public_all_clubs", 60)
    if cached is not None:
        return [dict(club) for club in cached]
    request_cache = get_request_cache()
    if request_cache is not None:
        cached = request_cache.get("all_clubs")
        if cached is not None:
            return cached
    if USE_FIREBASE:
        club_docs = list(db_firestore.collection("clubs").stream())
        worker_docs = get_firestore_documents_by_id(
            "users",
            (doc.to_dict().get("worker_id") for doc in club_docs if doc.to_dict()),
        )
        clubs = []
        catalog_names = get_catalog_name_maps(db_firestore, ("sports", "communes", "categories"))
        counts = membership_counts(db_firestore)
        for doc in club_docs:
            club = hydrate_club(db_firestore, doc.to_dict() or {}, doc.id, catalog_names)
            if club.get("worker_id"):
                worker_doc = worker_docs.get(str(club["worker_id"]))
                worker = worker_doc.to_dict() if worker_doc and worker_doc.exists else None
                if worker:
                    club["worker_name"] = worker.get("name")
                    club["worker_email"] = worker.get("email")
            club["member_count"] = counts.get(doc.id, 0)
            clubs.append(club)
        clubs.sort(key=lambda x: str(x.get("name", "")).lower())
        performance_cache_set("public_all_clubs", clubs, 60)
        if request_cache is not None:
            request_cache["all_clubs"] = clubs
        return clubs
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("""
            SELECT c.*, u.name AS worker_name, u.email AS worker_email,
                   (SELECT COUNT(*) FROM memberships m JOIN users participant ON participant.id=m.user_id
                WHERE m.club_id=c.id AND participant.role='usuario') AS member_count
            FROM clubs c
            LEFT JOIN users u ON u.id=c.worker_id
            ORDER BY c.name ASC
        """)
        clubs = [dict(club) for club in c.fetchall()]
        conn.close()
        performance_cache_set("public_all_clubs", clubs, 60)
        if request_cache is not None:
            request_cache["all_clubs"] = clubs
        return clubs


def get_managed_clubs(worker_id):
    cache_key = f"managed_clubs:{str(worker_id)}"
    request_cache = get_request_cache()
    if request_cache is not None:
        cached = request_cache.get(cache_key)
        if cached is not None:
            return cached
    if USE_FIREBASE:
        docs = db_firestore.collection("clubs").where(
            "worker_id", "==", str(worker_id)
        ).stream()
        catalog_names = get_catalog_name_maps(db_firestore, ("sports", "communes", "categories"))
        counts = membership_counts(db_firestore)
        clubs = []
        for doc in docs:
            club = hydrate_club(db_firestore, doc.to_dict() or {}, doc.id, catalog_names)
            club["member_count"] = counts.get(doc.id, 0)
            clubs.append(club)
        clubs = sorted(clubs, key=lambda club: str(club.get("name", "")).casefold())
        if request_cache is not None:
            request_cache[cache_key] = clubs
        return clubs
    clubs = [club for club in get_all_clubs() if str(club.get("worker_id")) == str(worker_id)]
    if request_cache is not None:
        request_cache[cache_key] = clubs
    return clubs


def get_worker_home_dashboard(managed_clubs, promoted_activities=None):
    month_names = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
    now = datetime.now(CHILE_TIMEZONE)
    current_month_index = now.year * 12 + now.month - 1
    monthly_activity_counts = []
    month_counts = {}
    for offset in range(5, -1, -1):
        year, month_index = divmod(current_month_index - offset, 12)
        month = month_index + 1
        key = f"{year:04d}-{month:02d}"
        month_counts[key] = 0
        monthly_activity_counts.append({"key": key, "label": month_names[month - 1], "count": 0})

    clubs_by_id = {
        str(club["id"]): club
        for club in managed_clubs
        if club.get("id") is not None
    }
    promoted_activity_keys = {
        (str(activity.get("club_id")), str(activity.get("id")))
        for activity in promoted_activities or []
        if activity.get("club_id") is not None and activity.get("id") is not None
    }
    member_counts = [club.get("member_count") for club in clubs_by_id.values()]
    participant_count = 0
    for count in member_counts:
        try:
            participant_count += max(0, int(count or 0))
        except (TypeError, ValueError):
            continue
    dashboard = {
        "participant_count": participant_count if managed_clubs else 0,
        "activities_this_month": 0,
        "pending_requests": [],
        "upcoming_activities": [],
        "monthly_activity_counts": monthly_activity_counts,
        "monthly_activity_max": 0,
    }
    if not clubs_by_id:
        return dashboard

    cutoff_year, cutoff_month_index = divmod(current_month_index - 5, 12)
    cutoff = datetime(cutoff_year, cutoff_month_index + 1, 1, tzinfo=CHILE_TIMEZONE)
    activity_rows = []
    pending_requests = []

    if USE_FIREBASE:
        club_ids = list(clubs_by_id)
        request_docs = []
        activity_docs = []
        for start in range(0, len(club_ids), 30):
            batch_ids = club_ids[start:start + 30]
            request_docs.extend(
                db_firestore.collection("club_join_requests")
                .where("club_id", "in", batch_ids)
                .where("status", "==", "pendiente")
                .stream()
            )
            activity_docs.extend(
                db_firestore.collection("club_activities")
                .where("club_id", "in", batch_ids)
                .stream()
            )

        participant_ids = {
            (request_doc.to_dict() or {}).get("user_id")
            for request_doc in request_docs
            if (request_doc.to_dict() or {}).get("user_id")
        }
        participants = get_firestore_documents_by_id("users", participant_ids)

        for request_doc in request_docs:
            request_data = request_doc.to_dict() or {}
            club_id = str(request_data.get("club_id") or "")
            club = clubs_by_id.get(club_id)
            participant_doc = participants.get(str(request_data.get("user_id")))
            participant = (
                (participant_doc.to_dict() or {})
                if participant_doc and participant_doc.exists
                else None
            )
            if not participant or participant.get("role") != "usuario":
                continue
            request_data.update({
                "id": request_doc.id,
                "club_id": club_id,
                "club_name": club.get("name") if club else None,
                "user_name": participant.get("name"),
                "user_email": participant.get("email"),
                "user_comuna": participant.get("comuna"),
                "user_avatar": participant.get("avatar_url"),
            })
            pending_requests.append(request_data)

        for activity_doc in activity_docs:
            activity = activity_doc.to_dict() or {}
            club_id = str(activity.get("club_id") or "")
            club = clubs_by_id.get(club_id)
            activity.update({
                "id": activity_doc.id,
                "club_id": club_id,
                "club_name": club.get("name") if club else None,
            })
            activity_rows.append(activity)
    else:
        club_ids = [club.get("id") for club in clubs_by_id.values()]
        placeholders = ",".join("?" for _ in club_ids)
        connection = conn_db()
        try:
            pending_requests = [
                dict(row)
                for row in connection.execute(
                    f"""
                    SELECT r.id, CAST(r.club_id AS TEXT) AS club_id, r.user_id,
                           r.message, r.created_at, u.name AS user_name,
                           u.email AS user_email, u.comuna AS user_comuna,
                           u.avatar_url AS user_avatar, c.name AS club_name
                    FROM club_join_requests r
                    JOIN users u ON u.id=r.user_id
                    JOIN clubs c ON c.id=r.club_id
                    WHERE r.club_id IN ({placeholders})
                      AND r.status='pendiente'
                      AND u.role='usuario'
                    ORDER BY r.created_at DESC
                    """,
                    club_ids,
                ).fetchall()
            ]
            activity_rows = [
                dict(row)
                for row in connection.execute(
                    f"""
                    SELECT a.id, CAST(a.club_id AS TEXT) AS club_id,
                           a.title, a.description, a.location, a.starts_at,
                           a.image_url, c.name AS club_name
                    FROM club_activities a
                    JOIN clubs c ON c.id=a.club_id
                    WHERE a.club_id IN ({placeholders}) AND a.starts_at >= ?
                    ORDER BY a.starts_at ASC
                    """,
                    [*club_ids, cutoff.strftime("%Y-%m-%dT%H:%M")],
                ).fetchall()
            ]
        finally:
            connection.close()

    pending_requests.sort(
        key=lambda item: str(item.get("created_at") or ""),
        reverse=True,
    )
    upcoming_activities = []
    for activity in activity_rows:
        if not activity.get("starts_at"):
            continue
        try:
            starts_at = parse_datetime(activity["starts_at"])
        except (TypeError, ValueError):
            app.logger.warning(
                "Se omitió una actividad con fecha inválida en el Home del trabajador: %s.",
                activity.get("id"),
            )
            continue
        if starts_at < cutoff:
            continue
        month_key = starts_at.strftime("%Y-%m")
        if month_key in month_counts:
            month_counts[month_key] += 1
        if month_key == now.strftime("%Y-%m"):
            dashboard["activities_this_month"] += 1
        activity_key = (str(activity.get("club_id")), str(activity.get("id")))
        if starts_at >= now and activity_key not in promoted_activity_keys:
            upcoming_activities.append((starts_at, activity))

    for month in monthly_activity_counts:
        month["count"] = month_counts[month["key"]]

    upcoming_activities.sort(key=lambda item: item[0])
    dashboard["pending_requests"] = pending_requests
    dashboard["upcoming_activities"] = [
        activity for _, activity in upcoming_activities[:4]
    ]
    dashboard["monthly_activity_max"] = max(month_counts.values(), default=0)
    return dashboard


def get_member_home_posts(user_id, limit=6):
    club_ids = {str(club_id) for club_id in get_user_memberships(user_id)}
    if not club_ids:
        return []

    posts = []
    if USE_FIREBASE:
        for club_id in club_ids:
            docs = (
                db_firestore.collection("club_posts")
                .where("club_id", "==", club_id)
                .order_by("created_at", direction=firestore.Query.DESCENDING)
                .limit(limit)
                .stream()
            )
            for doc in docs:
                post = doc.to_dict() or {}
                post["id"] = doc.id
                post["club_id"] = club_id
                posts.append(post)

        club_docs = get_firestore_documents_by_id("clubs", club_ids)
        worker_docs = get_firestore_documents_by_id(
            "users", (post.get("worker_id") for post in posts)
        )
        for post in posts:
            club_doc = club_docs.get(str(post["club_id"]))
            worker_doc = worker_docs.get(str(post.get("worker_id")))
            club = (club_doc.to_dict() or {}) if club_doc and club_doc.exists else {}
            worker = (
                (worker_doc.to_dict() or {})
                if worker_doc and worker_doc.exists
                else {}
            )
            post["club_name"] = club.get("name") or "Club"
            post["club_image_url"] = club.get("image_url") or ""
            post["author_name"] = worker.get("name") or post["club_name"]
            post["author_avatar_url"] = worker.get("avatar_url") or ""
    else:
        conn = conn_db()
        try:
            rows = conn.execute(
                """
                SELECT p.*, c.name AS club_name, c.image_url AS club_image_url,
                       u.name AS author_name, u.avatar_url AS author_avatar_url
                FROM club_posts p
                JOIN clubs c ON c.id=p.club_id
                LEFT JOIN users u ON u.id=p.worker_id
                JOIN memberships m ON m.club_id=p.club_id
                WHERE m.user_id=?
                ORDER BY p.created_at DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
            posts = [dict(row) for row in rows]
        finally:
            conn.close()

    posts.sort(key=lambda post: str(post.get("created_at") or ""), reverse=True)
    for post in posts[:limit]:
        post["discussion_url"] = url_for("post_discussion", post_id=post["id"])
    return posts[:limit]


def can_manage_club(user_id, role, club_id):
    user = get_user_by_id(user_id)
    if not user:
        return False
    actual_role = user.get("role")
    if actual_role == "admin":
        return True
    if actual_role == "trabajador":
        if USE_FIREBASE:
            doc = db_firestore.collection("clubs").document(str(club_id)).get()
            if doc.exists:
                return str((doc.to_dict() or {}).get("worker_id")) == str(user_id)
            return False
        else:
            conn = conn_db()
            row = conn.execute("SELECT worker_id FROM clubs WHERE id=?", (club_id,)).fetchone()
            conn.close()
            return row and str(row["worker_id"]) == str(user_id)
    return False


def get_user_club_states(user_id):
    if USE_FIREBASE:
        member_ids = set()
        for doc in db_firestore.collection("memberships").where(
            "user_id", "==", str(user_id)
        ).stream():
            club_id = (doc.to_dict() or {}).get("club_id")
            if club_id:
                member_ids.add(str(club_id))

        r_ref = db_firestore.collection("club_join_requests")\
            .where("user_id", "==", str(user_id))\
            .where("status", "==", "pendiente").stream()
        pending_ids = set()
        for doc in r_ref:
            club_id = (doc.to_dict() or {}).get("club_id")
            if club_id:
                pending_ids.add(str(club_id))

        c_ref = db_firestore.collection("clubs").where("worker_id", "==", str(user_id)).stream()
        managed_ids = {doc.id for doc in c_ref}

        return member_ids, pending_ids, managed_ids
    else:
        conn = conn_db()
        member_ids = {row[0] for row in conn.execute("SELECT club_id FROM memberships WHERE user_id=?", (user_id,))}
        pending_ids = {
            row[0] for row in conn.execute(
                "SELECT r.club_id FROM club_join_requests r WHERE r.user_id=? AND r.status='pendiente'",
                (user_id,)
            )
        }
        managed_ids = {row[0] for row in conn.execute("SELECT id FROM clubs WHERE worker_id=?", (user_id,))}
        conn.close()
        return member_ids, pending_ids, managed_ids


def get_club_members(club_id):
    if USE_FIREBASE:
        memberships = list(
            db_firestore.collection("memberships")
            .where("club_id", "==", str(club_id))
            .stream()
        )
        user_docs = get_firestore_documents_by_id(
            "users",
            (
                (membership.to_dict() or {}).get("user_id")
                for membership in memberships
            ),
        )
        communes = {
            item["id"]: item["name"]
            for item in get_catalog_items(db_firestore, "communes")
        }
        members = []
        for doc in memberships:
            membership = doc.to_dict() or {}
            user_doc = user_docs.get(str(membership.get("user_id")))
            u = (
                hydrate_user(db_firestore, user_doc.to_dict() or {}, user_doc.id, communes)
                if user_doc and user_doc.exists
                else None
            )
            if u and u.get("role") == "usuario":
                u["joined_at"] = membership.get("joined_at")
                members.append(u)
        members.sort(key=lambda x: str(x.get("name", "")).lower())
        return members
    else:
        conn = conn_db()
        rows = conn.execute("""
            SELECT u.id, u.name, u.email, u.role, u.comuna, u.avatar_url, m.joined_at
            FROM memberships m
            JOIN users u ON u.id=m.user_id
            WHERE m.club_id=? AND u.role='usuario'
            ORDER BY u.name COLLATE NOCASE
        """, (club_id,)).fetchall()
        conn.close()
        return [dict(row) for row in rows]


def get_distinct_comunas_tipos():
    clubs = get_all_clubs()
    comunas = sorted(list({c.get("comuna") for c in clubs if c.get("comuna")}))
    tipos = sorted(list({c.get("category") for c in clubs if c.get("category")}))
    return comunas, tipos


def get_available_labels(kind):
    cache_key = f"public_catalog_labels:{kind}"
    cached = performance_cache_get(cache_key, 120)
    if cached is not None:
        return list(cached)
    if USE_FIREBASE:
        collection = catalog_collection(kind)
        if not collection:
            return []
        labels = [
            item["name"] for item in get_catalog_items(db_firestore, collection)
            if item.get("name")
        ]
        performance_cache_set(cache_key, labels, 120)
        return labels
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("SELECT name FROM club_labels WHERE kind=? ORDER BY name ASC", (kind,))
        labels = [row["name"] for row in c.fetchall()]
        conn.close()
        performance_cache_set(cache_key, labels, 120)
        return labels


def get_available_communes():
    cached = performance_cache_get("public_catalog_communes", 120)
    if cached is not None:
        return list(cached)
    communes = get_commune_names(db_firestore) if USE_FIREBASE else list(COMUNAS_RM)
    performance_cache_set("public_catalog_communes", communes, 120)
    return list(communes)


def get_user_memberships(user_id):
    cache_key = f"user_memberships:{str(user_id)}"
    request_cache = get_request_cache()
    if request_cache is not None:
        cached = request_cache.get(cache_key)
        if cached is not None:
            return cached
    if USE_FIREBASE:
        m_ref = db_firestore.collection("memberships").where("user_id", "==", str(user_id)).stream()
        ids = set()
        for doc in m_ref:
            club_id = (doc.to_dict() or {}).get("club_id")
            if club_id:
                ids.add(str(club_id))
        if request_cache is not None:
            request_cache[cache_key] = ids
        return ids
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("SELECT club_id FROM memberships WHERE user_id=?", (user_id,))
        ids = {row["club_id"] for row in c.fetchall()}
        conn.close()
        if request_cache is not None:
            request_cache[cache_key] = ids
        return ids


def get_user_clubs_details(user_id, user=None, include_member_counts=True):
    if USE_FIREBASE:
        user = user or get_user_by_id(user_id)
        if not user or user.get("role") != "usuario":
            return []
        memberships = list(
            db_firestore.collection("memberships")
            .where("user_id", "==", str(user_id))
            .stream()
        )
        club_ids = [
            (membership.to_dict() or {}).get("club_id")
            for membership in memberships
        ]
        club_docs = get_firestore_documents_by_id("clubs", club_ids)
        worker_ids = (
            (club_doc.to_dict() or {}).get("worker_id")
            for club_doc in club_docs.values()
            if club_doc.exists
        )
        worker_docs = get_firestore_documents_by_id("users", worker_ids)
        user_clubs = []
        catalog_names = get_catalog_name_maps(db_firestore, ("sports", "communes", "categories"))
        counts = membership_counts(db_firestore) if include_member_counts else {}
        for doc in memberships:
            m_data = doc.to_dict() or {}
            club_id = str(m_data.get("club_id") or "")
            club_doc = club_docs.get(club_id)
            if not club_doc or not club_doc.exists:
                continue

            club_data = hydrate_club(
                db_firestore, club_doc.to_dict() or {}, club_doc.id, catalog_names
            )
            club_data["joined_at"] = m_data.get("joined_at")

            worker_id = club_data.get("worker_id")
            worker_doc = worker_docs.get(str(worker_id)) if worker_id else None
            worker = worker_doc.to_dict() if worker_doc and worker_doc.exists else None
            if worker:
                club_data["worker_name"] = worker.get("name")
                club_data["worker_email"] = worker.get("email")

            if include_member_counts:
                club_data["member_count"] = counts.get(str(club_id), 0)
            user_clubs.append(club_data)
        user_clubs.sort(key=lambda club: str(club.get("name") or "").casefold())
        user_clubs.sort(key=lambda club: str(club.get("joined_at") or ""), reverse=True)
        return user_clubs
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("""
            SELECT c.*, m.joined_at, worker.name AS worker_name, worker.email AS worker_email,
                   (SELECT COUNT(*) FROM memberships accepted
                    JOIN users participant ON participant.id=accepted.user_id
                    WHERE accepted.club_id=c.id AND participant.role='usuario') AS member_count
            FROM memberships m
            INNER JOIN users member ON member.id=m.user_id AND member.role='usuario'
            INNER JOIN clubs c ON c.id = m.club_id
            LEFT JOIN users worker ON worker.id=c.worker_id
            WHERE m.user_id=? AND member.role='usuario'
            ORDER BY m.joined_at DESC, c.name ASC
        """, (user_id,))
        clubs = [dict(row) for row in c.fetchall()]
        conn.close()
        return clubs


def format_date(value):
    if not value:
        return "Sin registro"
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return value.strftime("%d/%m/%Y")
    except (TypeError, ValueError, AttributeError):
        return "Sin registro"


def format_datetime(value):
    if not value:
        return "Sin registro"
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return value.strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError, AttributeError):
        return format_date(value)


def format_time(value):
    formatted = format_datetime(value)
    return formatted[-5:] if formatted != "Sin registro" else formatted


def format_activity_status(value):
    if not value:
        return "Fecha por confirmar"
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            return "Fecha por confirmar"
        if value.tzinfo is None:
            value = value.replace(tzinfo=CHILE_TIMEZONE)
        else:
            value = value.astimezone(CHILE_TIMEZONE)
        now = datetime.now(CHILE_TIMEZONE)
        return "Próxima" if value > now else "Fecha pasada"
    except (TypeError, ValueError, AttributeError):
        return "Fecha por confirmar"


app.jinja_env.filters["fecha"] = format_date
app.jinja_env.filters["fecha_hora"] = format_datetime
app.jinja_env.filters["hora"] = format_time
app.jinja_env.filters["estado_actividad"] = format_activity_status


def firestore_key(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def notify_user(user_id, kind, title, message, target_url):
    data = {
        "user_id": str(user_id),
        "kind": kind,
        "title": title,
        "message": message,
        "target_url": target_url,
        "is_read": False,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    if USE_FIREBASE:
        db_firestore.collection("notifications").add(data)
    else:
        conn = conn_db()
        conn.execute("""
            INSERT INTO notifications(user_id,kind,title,message,target_url)
            VALUES(?,?,?,?,?)
        """, (data["user_id"], kind, title, message, target_url))
        conn.commit()
        conn.close()


def notify_admins(kind, title, message, target_url):
    if USE_FIREBASE:
        admins = db_firestore.collection("users").where("role", "==", "admin").stream()
        for admin in admins:
            notify_user(admin.id, kind, title, message, target_url)
    else:
        conn = conn_db()
        admins = conn.execute("SELECT id FROM users WHERE role='admin'").fetchall()
        conn.close()
        for admin in admins:
            notify_user(admin["id"], kind, title, message, target_url)


def get_user_notifications(user_id):
    if USE_FIREBASE:
        docs = db_firestore.collection("notifications").where(
            "user_id", "==", str(user_id)
        ).stream()
        items = []
        for doc in docs:
            item = doc.to_dict() or {}
            item["id"] = doc.id
            items.append(item)
    else:
        conn = conn_db()
        items = [dict(row) for row in conn.execute(
            "SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC LIMIT 100",
            (str(user_id),)
        ).fetchall()]
        conn.close()
    items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return items[:100]


def get_unread_notification_summary(user_id, preview_limit=3):
    if USE_FIREBASE:
        docs = db_firestore.collection("notifications").where(
            "user_id", "==", str(user_id)
        ).where("is_read", "==", False).stream()
        unread_items = []
        for doc in docs:
            item = doc.to_dict() or {}
            item["id"] = doc.id
            unread_items.append(item)
        unread_count = len(unread_items)
    else:
        conn = conn_db()
        unread_count = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0",
            (str(user_id),)
        ).fetchone()[0]
        unread_items = [dict(row) for row in conn.execute(
            """
            SELECT id, kind, title, message, target_url, is_read, created_at
            FROM notifications
            WHERE user_id=? AND is_read=0
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (str(user_id), preview_limit)
        ).fetchall()]
        conn.close()

    unread_items.sort(
        key=lambda item: str(item.get("created_at") or ""),
        reverse=True,
    )
    return unread_count, unread_items[:preview_limit]


def get_activity_promotion_requests(worker_id=None, pending_only=False):
    if USE_FIREBASE:
        ref = db_firestore.collection("activity_promotion_requests")
        if worker_id is not None:
            ref = ref.where("worker_id", "==", str(worker_id))
        if pending_only:
            ref = ref.where("status", "==", "pendiente")
        requests_list = []
        for doc in ref.stream():
            item = doc.to_dict() or {}
            item["id"] = doc.id
            item["metrics"] = {
                "comments": 0, "replies": 0, "participants": 0, "interactions": 0,
            }
            requests_list.append(item)

        activity_docs = get_firestore_documents_by_id(
            "club_activities",
            (item.get("activity_id") for item in requests_list),
        )
        club_docs = get_firestore_documents_by_id(
            "clubs",
            (item.get("club_id") for item in requests_list),
        )
        metrics_by_activity = get_activity_metrics_batch(
            (
                (str(item.get("activity_id")), str(item.get("club_id")))
                for item in requests_list
            )
        )
        for item in requests_list:
            activity_doc = activity_docs.get(str(item.get("activity_id")))
            club_doc = club_docs.get(str(item.get("club_id")))
            if activity_doc and activity_doc.exists:
                item["activity"] = activity_doc.to_dict() or {}
            if club_doc and club_doc.exists:
                item["club"] = hydrate_club(db_firestore, club_doc.to_dict() or {}, club_doc.id)
            item["metrics"] = metrics_by_activity.get(
                (str(item.get("activity_id")), str(item.get("club_id"))),
                item["metrics"],
            )
    else:
        conn = conn_db()
        query = """
            SELECT r.*, a.title AS activity_title, a.description AS activity_description,
                   a.location AS activity_location, a.starts_at, a.image_url,
                   c.name AS club_name
            FROM activity_promotion_requests r
            LEFT JOIN club_activities a ON CAST(a.id AS TEXT)=r.activity_id
            LEFT JOIN clubs c ON CAST(c.id AS TEXT)=r.club_id
        """
        clauses, params = [], []
        if worker_id is not None:
            clauses.append("r.worker_id=?")
            params.append(worker_id)
        if pending_only:
            clauses.append("r.status='pendiente'")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY r.created_at DESC"
        requests_list = [dict(row) for row in conn.execute(query, params).fetchall()]
        conn.close()
        for item in requests_list:
            item["activity"] = {
                "title": item.get("activity_title"),
                "description": item.get("activity_description"),
                "location": item.get("activity_location"),
                "starts_at": item.get("starts_at"),
                "image_url": item.get("image_url"),
            }
            item["club"] = {"name": item.get("club_name")}
            item["metrics"] = get_activity_metrics(item.get("activity_id"), item.get("club_id"))
    return requests_list


def get_club_activity_promotion_states(club_id):
    if USE_FIREBASE:
        docs = db_firestore.collection("activity_promotion_requests").where(
            "club_id", "==", str(club_id)
        ).stream()
        return {
            str((doc.to_dict() or {}).get("activity_id")): (doc.to_dict() or {})
            for doc in docs
        }
    conn = conn_db()
    rows = conn.execute("""
        SELECT * FROM activity_promotion_requests
        WHERE club_id=? ORDER BY created_at DESC
    """, (str(club_id),)).fetchall()
    conn.close()
    states = {}
    for row in rows:
        states.setdefault(str(row["activity_id"]), dict(row))
    return states


def get_activity_metrics_batch(activity_club_pairs):
    pairs = {
        (str(activity_id), str(club_id))
        for activity_id, club_id in activity_club_pairs
        if activity_id is not None and club_id is not None
    }
    if not pairs:
        return {}

    activity_ids = sorted({activity_id for activity_id, _ in pairs})
    metrics = {
        (activity_id, club_id): {
            "comments": 0,
            "replies": 0,
            "participants": 0,
            "interactions": 0,
        }
        for activity_id, club_id in pairs
    }
    for start in range(0, len(activity_ids), 30):
        batch_ids = activity_ids[start:start + 30]
        for comment_doc in db_firestore.collection("forum_comments").where(
            "subject_id", "in", batch_ids
        ).stream():
            comment = comment_doc.to_dict() or {}
            if comment.get("subject_type") != "activity" or comment.get("is_hidden"):
                continue
            key = (
                str(comment.get("subject_id")),
                str(comment.get("club_id") or ""),
            )
            for pair in pairs:
                if pair == key:
                    item = metrics[pair]
                    if comment.get("parent_id"):
                        item["replies"] += 1
                    else:
                        item["comments"] += 1
                    break
        for attendance_doc in db_firestore.collection("activity_attendance").where(
            "activity_id", "in", batch_ids
        ).stream():
            attendance = attendance_doc.to_dict() or {}
            if attendance.get("status") != "confirmada":
                continue
            activity_id = str(attendance.get("activity_id"))
            for pair in pairs:
                if pair[0] == activity_id:
                    metrics[pair]["participants"] += 1

    for item in metrics.values():
        item["interactions"] = item["comments"] + item["replies"] + item["participants"]
    return metrics


def get_activity_metrics(activity_id, club_id):
    if USE_FIREBASE:
        comments = [
            doc.to_dict() or {}
            for doc in db_firestore.collection("forum_comments")
            .where("subject_type", "==", "activity")
            .where("subject_id", "==", str(activity_id))
            .where("club_id", "==", str(club_id)).stream()
        ]
        visible = [comment for comment in comments if not comment.get("is_hidden")]
        root_count = sum(1 for comment in visible if not comment.get("parent_id"))
        reply_count = len(visible) - root_count
        participants = sum(
            1 for _ in db_firestore.collection("activity_attendance")
            .where("activity_id", "==", str(activity_id))
            .where("status", "==", "confirmada").stream()
        )
    else:
        conn = conn_db()
        comment_rows = conn.execute("""
            SELECT parent_id FROM club_discussion_comments
            WHERE subject_type='activity' AND subject_id=? AND club_id=? AND is_hidden=0
        """, (str(activity_id), str(club_id))).fetchall()
        root_count = sum(1 for row in comment_rows if row["parent_id"] is None)
        reply_count = len(comment_rows) - root_count
        participants = conn.execute("""
            SELECT COUNT(*) FROM activity_attendance
            WHERE activity_id=? AND status='confirmada'
        """, (activity_id,)).fetchone()[0]
        conn.close()
    total_comments = root_count + reply_count
    return {
        "comments": root_count,
        "replies": reply_count,
        "participants": participants,
        "interactions": total_comments + participants,
    }


def get_promoted_activities():
    now = datetime.now(CHILE_TIMEZONE)
    if USE_FIREBASE:
        docs = list(
            db_firestore.collection("activity_promotion_requests")
            .where("status", "==", "aprobada")
            .stream()
        )
        promotions = [(doc, doc.to_dict() or {}) for doc in docs]
        activity_docs = get_firestore_documents_by_id(
            "club_activities",
            (promotion.get("activity_id") for _, promotion in promotions),
        )
        club_docs = get_firestore_documents_by_id(
            "clubs",
            (promotion.get("club_id") for _, promotion in promotions),
        )
        promoted = []
        for _, promotion in promotions:
            activity_doc = activity_docs.get(str(promotion.get("activity_id")))
            club_doc = club_docs.get(str(promotion.get("club_id")))
            if (
                not activity_doc
                or not activity_doc.exists
                or not club_doc
                or not club_doc.exists
            ):
                continue
            activity = activity_doc.to_dict() or {}
            club = hydrate_club(db_firestore, club_doc.to_dict() or {}, club_doc.id)
            expires_at = promotion.get("expires_at") or activity.get("starts_at")
            if parse_datetime(expires_at) <= now:
                continue
            activity.update({
                "id": activity_doc.id,
                "club_id": club_doc.id,
                "club_name": club.get("name"),
                "club_comuna": club.get("comuna"),
                "promotion_url": url_for("club_detail", club_id=club_doc.id) + "#calendar",
            })
            promoted.append(activity)
    else:
        conn = conn_db()
        rows = conn.execute("""
            SELECT a.*, CAST(a.id AS TEXT) AS id, c.name AS club_name,
                   c.comuna AS club_comuna,
                   CAST(c.id AS TEXT) AS club_id
            FROM activity_promotion_requests r
            JOIN club_activities a ON CAST(a.id AS TEXT)=r.activity_id
            JOIN clubs c ON CAST(c.id AS TEXT)=r.club_id
            WHERE r.status='aprobada'
        """).fetchall()
        promoted = []
        for row in rows:
            activity = dict(row)
            promotion = conn.execute("""
                SELECT expires_at FROM activity_promotion_requests
                WHERE activity_id=? AND status='aprobada'
                ORDER BY decided_at DESC LIMIT 1
            """, (activity["id"],)).fetchone()
            expires_at = promotion["expires_at"] if promotion else activity.get("starts_at")
            if parse_datetime(expires_at) <= now:
                continue
            activity["promotion_url"] = url_for(
                "club_detail", club_id=activity["club_id"]
            ) + "#calendar"
            promoted.append(activity)
        conn.close()
    promoted.sort(key=lambda item: str(item.get("starts_at") or ""))
    return promoted


def parse_datetime(value):
    if isinstance(value, datetime):
        return value.astimezone(CHILE_TIMEZONE) if value.tzinfo else value.replace(tzinfo=CHILE_TIMEZONE)
    if not value:
        return datetime.min.replace(tzinfo=CHILE_TIMEZONE)
    parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    return parsed.astimezone(CHILE_TIMEZONE) if parsed.tzinfo else parsed.replace(tzinfo=CHILE_TIMEZONE)


def get_discussion_subject(subject_type, subject_id):
    if subject_type == "post":
        collection = "club_posts"
    elif subject_type == "activity":
        collection = "club_activities"
    else:
        abort(404)

    if USE_FIREBASE:
        doc = db_firestore.collection(collection).document(str(subject_id)).get()
        if not doc.exists:
            abort(404)
        subject = doc.to_dict() or {}
        subject["id"] = doc.id
        club_id = str(subject.get("club_id"))
        club_doc = db_firestore.collection("clubs").document(club_id).get()
        if not club_doc.exists:
            abort(404)
        return subject, club_id

    conn = conn_db()
    subject = conn.execute(
        f"SELECT * FROM {collection} WHERE id=?", (subject_id,)
    ).fetchone()
    if not subject:
        conn.close()
        abort(404)
    subject = dict(subject)
    club_id = str(subject["club_id"])
    if not conn.execute("SELECT 1 FROM clubs WHERE id=?", (club_id,)).fetchone():
        conn.close()
        abort(404)
    conn.close()
    return subject, club_id


def get_discussion_comments(subject_type, subject_id):
    if USE_FIREBASE:
        docs = db_firestore.collection("forum_comments").where(
            "subject_type", "==", subject_type
        ).where("subject_id", "==", str(subject_id)).stream()
        comments = []
        for doc in docs:
            item = doc.to_dict() or {}
            item["id"] = doc.id
            comments.append(item)
    else:
        conn = conn_db()
        comments = [dict(row) for row in conn.execute("""
            SELECT c.*, u.name AS author_name, u.role AS author_role
            FROM club_discussion_comments c JOIN users u ON u.id=c.user_id
            WHERE c.subject_type=? AND c.subject_id=? ORDER BY c.created_at ASC
        """, (subject_type, str(subject_id))).fetchall()]
        conn.close()

    by_parent = {}
    for item in comments:
        item["replies"] = []
        by_parent.setdefault(str(item.get("parent_id") or ""), []).append(item)
    roots = by_parent.get("", [])
    for item in comments:
        item["replies"] = by_parent.get(str(item["id"]), [])
    return roots, comments


app.extensions["zeydra_opportunities"] = {
    "firestore": db_firestore,
    "use_firebase": USE_FIREBASE,
    "conn_db": conn_db,
    "get_user_by_id": get_user_by_id,
    "get_users_by_ids": get_users_by_ids,
    "notify_admins": notify_admins,
    "notify_user": notify_user,
    "list_user_mentorships": list_user_mentorships,
}
app.register_blueprint(opportunities_bp)


# ---------------------- RUTAS BASE ----------------------
@app.route("/")
def index():
    return render_template(
        "index.html",
        name=session.get("name"),
        role=session.get("role")
    )


def direct_conversation_id(admin_id, worker_id):
    pair = f"{admin_id}:{worker_id}"
    return hashlib.sha256(pair.encode("utf-8")).hexdigest()


@app.route("/mensajes")
def direct_messages():
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))

    role = current_user.get("role")
    if role not in {"admin", "trabajador"}:
        return "No autorizado", 403

    counterpart_role = "trabajador" if role == "admin" else "admin"
    contacts = [
        user for user in get_all_users(role=counterpart_role, minimal=True)
        if user.get("role") == counterpart_role
    ]
    contacts.sort(key=lambda user: str(user.get("name") or "").casefold())
    return render_template(
        "direct_messages.html",
        name=current_user.get("name"),
        role=role,
        contacts=contacts,
    )


@app.route("/mensajes/<contact_id>", methods=["GET", "POST"])
def direct_message_conversation(contact_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))

    role = current_user.get("role")
    if role not in {"admin", "trabajador"}:
        return "No autorizado", 403

    contact = get_user_by_id(contact_id)
    counterpart_role = "trabajador" if role == "admin" else "admin"
    if not contact or contact.get("role") != counterpart_role:
        abort(404)

    if role == "admin":
        admin_id, worker_id = str(current_user["id"]), str(contact["id"])
    else:
        admin_id, worker_id = str(contact["id"]), str(current_user["id"])
    conversation_id = direct_conversation_id(admin_id, worker_id)
    created_at = datetime.now().astimezone().isoformat(timespec="seconds")

    if USE_FIREBASE:
        conversation_ref = db_firestore.collection("direct_conversations").document(conversation_id)
        if not conversation_ref.get().exists:
            conversation_ref.set({
                "admin_id": admin_id,
                "worker_id": worker_id,
                "created_at": created_at,
            })
    else:
        conn = conn_db()
        conn.execute("""
            INSERT OR IGNORE INTO direct_conversations(id, admin_id, worker_id, created_at)
            VALUES (?, ?, ?, ?)
        """, (conversation_id, admin_id, worker_id, created_at))
        conn.commit()
        conn.close()

    if request.method == "POST":
        body = (request.form.get("body") or "").strip()
        if not body:
            flash("Escribe un mensaje antes de enviarlo.", "error")
        elif len(body) > 4000:
            abort(400)
        else:
            message = {
                "conversation_id": conversation_id,
                "admin_id": admin_id,
                "worker_id": worker_id,
                "sender_id": str(current_user["id"]),
                "body": body,
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            if USE_FIREBASE:
                db_firestore.collection("direct_conversations")\
                    .document(conversation_id)\
                    .collection("messages").add(message)
            else:
                conn = conn_db()
                conn.execute("""
                    INSERT INTO direct_messages(conversation_id, sender_id, body, created_at)
                    VALUES (?, ?, ?, ?)
                """, (conversation_id, message["sender_id"], body, message["created_at"]))
                conn.commit()
                conn.close()
            return redirect(url_for("direct_message_conversation", contact_id=contact_id))

    if USE_FIREBASE:
        messages = []
        message_docs = db_firestore.collection("direct_conversations")\
            .document(conversation_id)\
            .collection("messages")\
            .order_by("created_at").stream()
        for doc in message_docs:
            item = doc.to_dict() or {}
            item["id"] = doc.id
            messages.append(item)
    else:
        conn = conn_db()
        messages = [
            dict(row) for row in conn.execute("""
                SELECT * FROM direct_messages
                WHERE conversation_id=? ORDER BY created_at ASC, id ASC
            """, (conversation_id,)).fetchall()
        ]
        conn.close()

    return render_template(
        "direct_conversation.html",
        name=current_user.get("name"),
        role=role,
        contact=contact,
        current_user_id=str(current_user["id"]),
        messages=messages,
    )


@app.route("/inicio")
def inicio():
    if "user_id" not in session:
        return redirect(url_for("login"))

    user = sync_session_user()
    if not user:
        return redirect(url_for("login"))

    user_data = dict(user)
    if not user_data.get("created_at"):
        user_data["created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if USE_FIREBASE:
            db_firestore.collection("users").document(str(session["user_id"])).update({"created_at": user_data["created_at"]})
        else:
            conn = conn_db()
            c = conn.cursor()
            c.execute("UPDATE users SET created_at = ? WHERE id = ?", (user_data["created_at"], session["user_id"]))
            conn.commit()
            conn.close()

    user_data["created_at_display"] = format_date(user_data.get("created_at"))
    user_data["full_name"] = user_data.get("name") or "Usuario"
    user_data["age"] = "18+"

    role = user.get("role")
    admin_stats = None
    admin_sport_distribution = []
    admin_request_status = []
    admin_mentorship_metrics = None

    if role == "admin":
        metrics_date = request.args.get(
            "mentorship_date",
            datetime.now(CHILE_TIMEZONE).date().isoformat(),
        )
        try:
            metrics_cache_key = f"admin_mentorship_metrics:{metrics_date}"
            admin_mentorship_metrics = performance_cache_get(metrics_cache_key, 60)
            if admin_mentorship_metrics is None:
                admin_mentorship_metrics = mentorship_daily_metrics(metrics_date)
                performance_cache_set(metrics_cache_key, admin_mentorship_metrics, 60)
        except ValueError:
            flash("La fecha seleccionada para las métricas no es válida.", "error")
            admin_mentorship_metrics = mentorship_daily_metrics(
                datetime.now(CHILE_TIMEZONE).date().isoformat()
            )
        if USE_FIREBASE:
            total_users = (
                db_firestore.collection("users").count().get()[0][0].value
            )
            club_docs = list(
                db_firestore.collection("clubs")
                .select(["sport_id", "category"])
                .stream()
            )
            request_docs = list(
                db_firestore.collection("solicitudes")
                .select(["status"])
                .stream()
            )
            sport_names = get_catalog_name_maps(
                db_firestore, ("sports",)
            )["sports"]

            sport_counts = {}
            for club_doc in club_docs:
                club = club_doc.to_dict() or {}
                sport = sport_names.get(
                    str(club.get("sport_id")), club.get("category")
                ) or "Sin disciplina"
                sport_counts[sport] = sport_counts.get(sport, 0) + 1

            request_counts = {"pendiente": 0, "aprobada": 0, "rechazada": 0}
            for request_doc in request_docs:
                status = (request_doc.to_dict() or {}).get("status")
                if status in request_counts:
                    request_counts[status] += 1
                elif status:
                    request_counts["otras"] = request_counts.get("otras", 0) + 1
        else:
            conn = conn_db()
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            total_clubs = conn.execute("SELECT COUNT(*) FROM clubs").fetchone()[0]
            sport_rows = conn.execute(
                "SELECT COALESCE(NULLIF(category, ''), 'Sin disciplina'), COUNT(*) "
                "FROM clubs GROUP BY COALESCE(NULLIF(category, ''), 'Sin disciplina')"
            ).fetchall()
            request_rows = conn.execute(
                "SELECT status, COUNT(*) FROM solicitudes GROUP BY status"
            ).fetchall()
            conn.close()
            sport_counts = dict(sport_rows)
            request_counts = {"pendiente": 0, "aprobada": 0, "rechazada": 0}
            for status, count in request_rows:
                if status in request_counts:
                    request_counts[status] = count
                elif status:
                    request_counts["otras"] = request_counts.get("otras", 0) + count

        if USE_FIREBASE:
            total_clubs = len(club_docs)

        admin_stats = {
            "clubs": total_clubs,
            "users": total_users,
            "pending_requests": request_counts["pendiente"],
        }

        palette = ("#FF7A18", "#A78BFA", "#FF963D", "#6F5CBA", "#E6A15D", "#8270C9")
        classified_clubs = sum(sport_counts.values())
        if classified_clubs:
            for index, (sport, count) in enumerate(
                sorted(sport_counts.items(), key=lambda item: (-item[1], item[0].casefold()))
            ):
                percentage = count * 100 / classified_clubs
                admin_sport_distribution.append({
                    "name": sport,
                    "count": count,
                    "percentage": percentage,
                    "color": palette[index % len(palette)],
                })

        total_requests = sum(request_counts.values())
        if total_requests:
            for status, label, color in (
                ("pendiente", "Pendientes", "#FF963D"),
                ("aprobada", "Aprobadas", "#A78BFA"),
                ("rechazada", "Rechazadas", "#8270C9"),
                ("otras", "Otros estados", "#64748B"),
            ):
                count = request_counts.get(status, 0)
                if count:
                    admin_request_status.append({
                        "label": label,
                        "count": count,
                        "percentage": count * 100 / total_requests,
                        "color": color,
                    })

        if admin_sport_distribution:
            segments = []
            offset = 0.0
            for item in admin_sport_distribution:
                end = offset + item["percentage"]
                segments.append(f'{item["color"]} {offset:.2f}% {end:.2f}%')
                offset = end
            admin_sports_gradient = "conic-gradient(" + ", ".join(segments) + ")"
        else:
            admin_sports_gradient = ""

        my_clubs = []
        managed_clubs = []
        dashboard_club_count = 0
        promoted_activities = []
    else:
        my_clubs = get_user_clubs_details(
            session["user_id"], user=user, include_member_counts=False
        )
        managed_clubs = get_managed_clubs(session["user_id"]) if role == "trabajador" else []
        for club in my_clubs:
            club["joined_at_display"] = format_date(club.get("joined_at"))
            club["logo_url"] = club.get("image_url") or url_for("static", filename="images/menu.png")
            club["user_role"] = role or "usuario"

        dashboard_club_count = len(managed_clubs) if role == "trabajador" else len(my_clubs)
        promoted_activities = get_promoted_activities()

    worker_home_dashboard = (
        get_worker_home_dashboard(managed_clubs, promoted_activities)
        if role == "trabajador"
        else {}
    )
    recommended_clubs = []
    member_home_posts = []
    current_opportunities = []
    featured_clubs = []
    if role == "usuario":
        all_clubs = get_all_clubs()
        joined_ids, pending_ids, _ = get_user_club_states(session["user_id"])
        joined_ids = {str(club_id) for club_id in joined_ids}
        pending_ids = {str(club_id) for club_id in pending_ids}
        user_commune = str(user.get("comuna") or "").casefold()
        discoverable_clubs = [
            club for club in all_clubs
            if str(club.get("id")) not in joined_ids
            and str(club.get("id")) not in pending_ids
        ]
        discoverable_clubs.sort(key=lambda club: (
            0 if user_commune and str(club.get("comuna") or "").casefold() == user_commune else 1,
            str(club.get("name") or "").casefold(),
        ))
        recommended_clubs = discoverable_clubs[:3]
        member_home_posts = get_member_home_posts(session["user_id"], limit=3)
        current_opportunities = list_active_opportunities()
        promoted_club_ids = {
            str(event.get("club_id"))
            for event in promoted_activities
            if event.get("club_id") is not None
        }
        featured_clubs = [
            club for club in all_clubs
            if str(club.get("id")) in promoted_club_ids
        ][:3]
    elif role == "trabajador":
        current_opportunities = list_active_opportunities()

    advertisements = get_advertisements_for_role(role)
    unread_notification_count, unread_notifications = get_unread_notification_summary(
        session["user_id"]
    )

    return render_template(
        "inicio.html",
        name=session.get("name"),
        role=role,
        user=user_data,
        user_clubs=my_clubs,
        managed_clubs=managed_clubs,
        worker_home_dashboard=worker_home_dashboard,
        clubs_count=dashboard_club_count,
        unread_notification_count=unread_notification_count,
        unread_notifications=unread_notifications,
        promoted_activities=promoted_activities,
        recommended_clubs=recommended_clubs,
        member_home_posts=member_home_posts,
        current_opportunities=current_opportunities,
        featured_clubs=featured_clubs,
        advertisements=advertisements,
        admin_stats=admin_stats,
        admin_sport_distribution=admin_sport_distribution,
        admin_request_status=admin_request_status,
        admin_sports_gradient=admin_sports_gradient if role == "admin" else "",
        admin_mentorship_metrics=admin_mentorship_metrics,
    )


# ---------------------- CLUBS PÚBLICO ----------------------
@app.route("/clubs")
def clubs():
    if "user_id" not in session:
        return redirect(url_for("login"))

    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))

    role = current_user.get("role")
    comunas, tipos = get_distinct_comunas_tipos()
    clubs = get_all_clubs()
    joined_ids, pending_ids, managed_ids = get_user_club_states(session["user_id"])

    return render_template(
        "clubs.html",
        name=session.get("name"),
        role=role,
        comunas=comunas,
        tipos=tipos,
        clubs=clubs,
        joined_ids=sorted(list(joined_ids)),
        pending_ids=sorted(list(pending_ids)),
        managed_ids=sorted(list(managed_ids)),
        advertisements=get_advertisements_for_role(role),
    )


@app.route("/join_club/<club_id>", methods=["POST"])
def join_club(club_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    current_user = get_user_by_id(session["user_id"])
    if not current_user or current_user.get("role") != "usuario":
        return "No autorizado", 403

    user_id = str(session["user_id"])
    club_id = str(club_id)

    if USE_FIREBASE:
        if not db_firestore.collection("clubs").document(club_id).get().exists:
            abort(404)
        if club_id in get_user_memberships(user_id):
            flash("Ya eres participante de este club.", "info")
        else:
            r_ref = db_firestore.collection("club_join_requests")\
                .where("user_id", "==", user_id)\
                .where("club_id", "==", club_id)\
                .where("status", "==", "pendiente").stream()
            if sum(1 for _ in r_ref) > 0:
                flash("Tu solicitud ya está pendiente de revisión.", "info")
            else:
                message = (request.form.get("message") or "").strip()
                db_firestore.collection("club_join_requests").add({
                    "club_id": club_id,
                    "user_id": user_id,
                    "message": message,
                    "status": "pendiente",
                    "created_at": datetime.now().isoformat()
                })
                flash("Solicitud enviada. Podrás acceder al club cuando el responsable la acepte.", "success")
    else:
        conn = conn_db()
        c = conn.cursor()
        if not c.execute("SELECT 1 FROM clubs WHERE id=?", (club_id,)).fetchone():
            conn.close()
            abort(404)
        if c.execute("SELECT 1 FROM memberships WHERE user_id=? AND club_id=?", (user_id, club_id)).fetchone():
            flash("Ya eres participante de este club.", "info")
        elif c.execute(
            "SELECT 1 FROM club_join_requests WHERE user_id=? AND club_id=? AND status='pendiente'",
            (user_id, club_id)
        ).fetchone():
            flash("Tu solicitud ya está pendiente de revisión.", "info")
        else:
            message = (request.form.get("message") or "").strip()
            c.execute("""
                INSERT INTO club_join_requests(club_id, user_id, message)
                VALUES (?, ?, ?)
            """, (club_id, user_id, message))
            flash("Solicitud enviada. Podrás acceder al club cuando el responsable la acepte.", "success")
        conn.commit()
        conn.close()

    performance_cache_invalidate("public_all_clubs")
    return redirect(url_for("clubs"))


@app.route("/leave_club/<club_id>", methods=["POST"])
def leave_club(club_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    current_user = get_user_by_id(session["user_id"])
    if not current_user or current_user.get("role") != "usuario":
        return "No autorizado", 403

    user_id = str(session["user_id"])
    club_id = str(club_id)

    if USE_FIREBASE:
        delete_memberships(db_firestore, user_id, club_id)
        flash("Saliste del club.", "success")
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("DELETE FROM memberships WHERE user_id=? AND club_id=?", (user_id, club_id))
        c.execute("DELETE FROM activity_attendance WHERE user_id=? AND activity_id IN (SELECT id FROM club_activities WHERE club_id=?)", (user_id, club_id))
        conn.commit()
        conn.close()
        flash("Saliste del club.", "success")

    performance_cache_invalidate("public_all_clubs")
    return redirect(url_for("club_detail", club_id=club_id))


@app.route("/clubs/<club_id>")
def club_detail(club_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    if not sync_session_user():
        session.clear()
        return redirect(url_for("login"))

    user_id = str(session["user_id"])
    role = session.get("role")
    club_id = str(club_id)

    if USE_FIREBASE:
        doc = db_firestore.collection("clubs").document(club_id).get()
        if not doc.exists:
            abort(404)
        club = hydrate_club(db_firestore, doc.to_dict() or {}, doc.id)
        if club.get("worker_id"):
            w = get_user_by_id(club["worker_id"])
            if w:
                club["worker_name"] = w.get("name")
                club["worker_email"] = w.get("email")

        manager = can_manage_club(user_id, role, club_id)
        is_member = club_id in get_user_memberships(user_id)

        r_ref = db_firestore.collection("club_join_requests").where("club_id", "==", club_id).where("user_id", "==", user_id).stream()
        reqs = [(r.to_dict() or {}) for r in r_ref]

        def latest_request_timestamp(request_data):
            date_value = request_data.get("decided_at") or request_data.get("created_at")
            if not date_value:
                return datetime.min.replace(tzinfo=CHILE_TIMEZONE)
            try:
                return parse_datetime(date_value)
            except (TypeError, ValueError, OverflowError):
                return datetime.min.replace(tzinfo=CHILE_TIMEZONE)

        latest_request = (
            max(
                reqs,
                key=latest_request_timestamp,
            )
            if reqs
            else None
        )

        pending_requests = []
        members = []
        posts = []
        activities = []
        attendance = set()

        if manager:
            pr_ref = db_firestore.collection("club_join_requests").where("club_id", "==", club_id).where("status", "==", "pendiente").stream()
            pending_request_rows = [rdoc for rdoc in pr_ref]
            pending_request_users = get_users_by_ids(
                (rdoc.to_dict() or {}).get("user_id")
                for rdoc in pending_request_rows
            )
            for rdoc in pending_request_rows:
                req_data = rdoc.to_dict() or {}
                req_data["id"] = rdoc.id
                u = pending_request_users.get(str(req_data.get("user_id")))
                if u:
                    req_data["user_name"] = u.get("name")
                    req_data["user_email"] = u.get("email")
                    req_data["user_comuna"] = u.get("comuna")
                    req_data["user_avatar"] = u.get("avatar_url")
                pending_requests.append(req_data)

        if manager or is_member:
            members = get_club_members(club_id)

            p_ref = db_firestore.collection("club_posts").where("club_id", "==", club_id).stream()
            post_docs = list(p_ref)
            post_docs.sort(
                key=lambda post_doc: str(
                    (post_doc.to_dict() or {}).get("created_at") or ""
                ),
                reverse=True,
            )
            post_docs = post_docs[:50]
            post_author_docs = get_users_by_ids(
                (pdoc.to_dict() or {}).get("worker_id")
                for pdoc in post_docs
            )
            post_ids = [str(pdoc.id) for pdoc in post_docs]
            post_comment_counts = {post_id: 0 for post_id in post_ids}
            for start in range(0, len(post_ids), 30):
                batch_ids = post_ids[start:start + 30]
                for comment_doc in db_firestore.collection("forum_comments").where(
                    "subject_id", "in", batch_ids
                ).stream():
                    comment = comment_doc.to_dict() or {}
                    if comment.get("subject_type") == "post" and not comment.get("is_hidden"):
                        subject_id = str(comment.get("subject_id"))
                        post_comment_counts[subject_id] = post_comment_counts.get(subject_id, 0) + 1
            for pdoc in post_docs:
                p_data = pdoc.to_dict() or {}
                p_data["id"] = pdoc.id
                u = post_author_docs.get(str(p_data.get("worker_id")))
                if u:
                    p_data["author_name"] = u.get("name")
                p_data["comment_count"] = post_comment_counts.get(str(pdoc.id), 0)
                p_data["discussion_url"] = url_for("post_discussion", post_id=pdoc.id)
                posts.append(p_data)

            a_ref = db_firestore.collection("club_activities").where("club_id", "==", club_id).stream()
            activity_docs = list(a_ref)
            activity_author_docs = get_users_by_ids(
                (adoc.to_dict() or {}).get("worker_id")
                for adoc in activity_docs
            )
            activity_ids = [str(adoc.id) for adoc in activity_docs]
            activity_comment_counts = {activity_id: 0 for activity_id in activity_ids}
            activity_attendee_counts = {activity_id: 0 for activity_id in activity_ids}
            for start in range(0, len(activity_ids), 30):
                batch_ids = activity_ids[start:start + 30]
                for comment_doc in db_firestore.collection("forum_comments").where(
                    "subject_id", "in", batch_ids
                ).stream():
                    comment = comment_doc.to_dict() or {}
                    if comment.get("subject_type") == "activity" and not comment.get("is_hidden"):
                        subject_id = str(comment.get("subject_id"))
                        activity_comment_counts[subject_id] = activity_comment_counts.get(subject_id, 0) + 1
                for attendance_doc in db_firestore.collection("activity_attendance").where(
                    "activity_id", "in", batch_ids
                ).stream():
                    attendance_data = attendance_doc.to_dict() or {}
                    if attendance_data.get("status") != "confirmada":
                        continue
                    activity_id = str(attendance_data.get("activity_id"))
                    activity_attendee_counts[activity_id] = activity_attendee_counts.get(activity_id, 0) + 1
            for adoc in activity_docs:
                a_data = adoc.to_dict()
                a_data["id"] = adoc.id
                u = activity_author_docs.get(str(a_data.get("worker_id")))
                if u:
                    a_data["author_name"] = u.get("name")
                a_data["attendee_count"] = activity_attendee_counts.get(str(adoc.id), 0)
                a_data["comment_count"] = activity_comment_counts.get(str(adoc.id), 0)
                a_data["discussion_url"] = url_for(
                    "activity_discussion", activity_id=adoc.id
                )
                activities.append(a_data)

            att_user_ref = db_firestore.collection("activity_attendance").where("user_id", "==", user_id).where("status", "==", "confirmada").stream()
            attendance = {adoc.to_dict().get("activity_id") for adoc in att_user_ref}

        promotion_states = get_club_activity_promotion_states(club_id) if manager else {}
        for activity in activities:
            activity["promotion"] = promotion_states.get(str(activity["id"]))
            if manager:
                activity["promotion_request_url"] = url_for(
                    "request_activity_promotion", activity_id=activity["id"]
                )

        return render_template(
            "club_detail.html",
            name=session.get("name"), role=role, club=club,
            is_manager=manager, is_member=is_member,
            request_status=latest_request.get("status") if latest_request else None,
            pending_requests=pending_requests, members=members, posts=posts,
            activities=activities, attendance_ids=sorted(list(attendance))
        )
    else:
        conn = conn_db()
        club_row = conn.execute("""
            SELECT c.*, u.name AS worker_name, u.email AS worker_email,
                   (SELECT COUNT(*) FROM memberships m WHERE m.club_id=c.id) AS member_count
            FROM clubs c LEFT JOIN users u ON u.id=c.worker_id
            WHERE c.id=?
        """, (club_id,)).fetchone()
        if not club_row:
            conn.close()
            abort(404)

        club = dict(club_row)
        manager = can_manage_club(user_id, role, club_id)
        is_member = conn.execute(
            "SELECT 1 FROM memberships WHERE club_id=? AND user_id=?", (club_id, user_id)
        ).fetchone() is not None
        latest_request = conn.execute("""
            SELECT status FROM club_join_requests
            WHERE club_id=? AND user_id=? 
            ORDER BY COALESCE(decided_at, created_at, '') DESC, id DESC LIMIT 1
        """, (club_id, user_id)).fetchone()
        pending_requests = []
        members = []
        posts = []
        activities = []
        attendance = set()

        if manager:
            pending_requests = [dict(row) for row in conn.execute("""
                SELECT r.id, r.user_id, r.message, r.created_at,
                       u.name AS user_name, u.email AS user_email, u.comuna AS user_comuna,
                       u.avatar_url AS user_avatar
                FROM club_join_requests r JOIN users u ON u.id=r.user_id
                WHERE r.club_id=? AND r.status='pendiente'
                ORDER BY r.created_at ASC
            """, (club_id,)).fetchall()]

        if manager or is_member:
            members = [dict(row) for row in conn.execute("""
                SELECT u.id, u.name, u.email, u.comuna, u.avatar_url, m.joined_at
                FROM memberships m JOIN users u ON u.id=m.user_id
                WHERE m.club_id=? ORDER BY u.name COLLATE NOCASE
            """, (club_id,)).fetchall()]
            posts = [dict(row) for row in conn.execute("""
                SELECT p.*, u.name AS author_name FROM club_posts p
                JOIN users u ON u.id=p.worker_id WHERE p.club_id=?
                ORDER BY p.created_at DESC LIMIT 50
            """, (club_id,)).fetchall()]
            for post in posts:
                _, post_comments = get_discussion_comments("post", post["id"])
                post["comment_count"] = sum(
                    1 for comment in post_comments if not comment.get("is_hidden")
                )
                post["discussion_url"] = url_for("post_discussion", post_id=post["id"])
            activities = [dict(row) for row in conn.execute("""
                SELECT a.*, u.name AS author_name,
                       (SELECT COUNT(*) FROM activity_attendance aa
                        WHERE aa.activity_id=a.id AND aa.status='confirmada') AS attendee_count
                FROM club_activities a JOIN users u ON u.id=a.worker_id
                WHERE a.club_id=? AND a.starts_at >= ? ORDER BY a.starts_at ASC
            """, (club_id, datetime.now().strftime("%Y-%m-%dT%H:%M"))).fetchall()]
            for activity in activities:
                _, activity_comments = get_discussion_comments("activity", activity["id"])
                activity["comment_count"] = sum(
                    1 for comment in activity_comments if not comment.get("is_hidden")
                )
                activity["discussion_url"] = url_for(
                    "activity_discussion", activity_id=activity["id"]
                )
            attendance = {
                row[0] for row in conn.execute(
                    "SELECT activity_id FROM activity_attendance WHERE user_id=? AND status='confirmada'",
                    (user_id,)
                )
            }
        promotion_states = get_club_activity_promotion_states(club_id) if manager else {}
        for activity in activities:
            activity["promotion"] = promotion_states.get(str(activity["id"]))
            if manager:
                activity["promotion_request_url"] = url_for(
                    "request_activity_promotion", activity_id=activity["id"]
                )
        conn.close()

        return render_template(
            "club_detail.html",
            name=session.get("name"), role=role, club=club,
            is_manager=manager, is_member=is_member,
            request_status=latest_request["status"] if latest_request else None,
            pending_requests=pending_requests, members=members, posts=posts,
            activities=activities, attendance_ids=sorted(list(attendance))
        )


@app.route("/clubs/<club_id>/requests/<request_id>/<decision>", methods=["POST"])
def decide_club_request(club_id, request_id, decision):
    if "user_id" not in session:
        return redirect(url_for("login"))
    if decision not in {"accept", "reject"} or not can_manage_club(session["user_id"], session.get("role"), club_id):
        return "No autorizado", 403

    club_id = str(club_id)
    request_id = str(request_id)

    if USE_FIREBASE:
        req_doc = db_firestore.collection("club_join_requests").document(request_id).get()
        if not req_doc.exists:
            flash("La solicitud ya no está pendiente.", "error")
            return redirect(url_for("club_detail", club_id=club_id) + "#requests")

        req_data = req_doc.to_dict() or {}
        if str(req_data.get("club_id") or "") != club_id:
            return "No autorizado", 403
        if req_data.get("status") != "pendiente":
            flash("La solicitud ya no está pendiente.", "error")
            return redirect(url_for("club_detail", club_id=club_id) + "#requests")
        status = "aceptada" if decision == "accept" else "rechazada"

        if decision == "accept":
            upsert_membership(db_firestore, req_data.get("user_id"), club_id)

        db_firestore.collection("club_join_requests").document(request_id).update({
            "status": status,
            "decided_at": datetime.now().isoformat()
        })
        flash("Participante aceptado." if decision == "accept" else "Solicitud rechazada.", "success")
    else:
        conn = conn_db()
        c = conn.cursor()
        join_request = c.execute("""
            SELECT r.* FROM club_join_requests r
            JOIN users u ON u.id=r.user_id
            WHERE r.id=? AND r.club_id=? AND r.status='pendiente' AND u.role='usuario'
        """, (request_id, club_id)).fetchone()
        if not join_request:
            conn.close()
            flash("La solicitud ya no está pendiente.", "error")
            return redirect(url_for("club_detail", club_id=club_id) + "#requests")

        status = "aceptada" if decision == "accept" else "rechazada"
        if decision == "accept":
            c.execute("INSERT OR IGNORE INTO memberships(user_id, club_id) VALUES (?, ?)",
                      (join_request["user_id"], club_id))
        c.execute("UPDATE club_join_requests SET status=?, decided_at=CURRENT_TIMESTAMP WHERE id=?",
                  (status, request_id))
        conn.commit()
        conn.close()
        flash("Participante aceptado." if decision == "accept" else "Solicitud rechazada.", "success")

    performance_cache_invalidate("public_all_clubs")
    return redirect(url_for("club_detail", club_id=club_id) + "#requests")


@app.route("/clubs/<club_id>/participants/<participant_id>/remove", methods=["POST"])
def remove_club_participant(club_id, participant_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    if not can_manage_club(session["user_id"], session.get("role"), club_id):
        return "No autorizado", 403

    club_id = str(club_id)
    participant_id = str(participant_id)

    if USE_FIREBASE:
        delete_memberships(db_firestore, participant_id, club_id)
        flash("Participante eliminado del club.", "success")
    else:
        conn = conn_db()
        conn.execute("""
            DELETE FROM activity_attendance
            WHERE user_id=? AND activity_id IN (SELECT id FROM club_activities WHERE club_id=?)
        """, (participant_id, club_id))
        conn.execute("DELETE FROM memberships WHERE club_id=? AND user_id=?", (club_id, participant_id))
        conn.commit()
        conn.close()
        flash("Participante eliminado del club.", "success")

    performance_cache_invalidate("public_all_clubs")
    return redirect(url_for("club_detail", club_id=club_id) + "#participants")


@app.route("/clubs/<club_id>/posts", methods=["POST"])
def create_club_post(club_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    if not can_manage_club(session["user_id"], session.get("role"), club_id):
        return "No autorizado", 403

    title = (request.form.get("title") or "").strip()
    body = (request.form.get("body") or "").strip()
    kind = request.form.get("kind", "novedad")

    if not title or not body or kind not in {"novedad", "aviso"}:
        flash("Completa el título, el contenido y el tipo de publicación.", "error")
        return redirect(url_for("club_detail", club_id=club_id) + "#diary")

    if USE_FIREBASE:
        db_firestore.collection("club_posts").add({
            "club_id": str(club_id),
            "worker_id": str(session["user_id"]),
            "kind": kind,
            "title": title,
            "body": body,
            "created_at": datetime.now().isoformat()
        })
        flash("Publicación añadida al diario del club.", "success")
    else:
        conn = conn_db()
        conn.execute("INSERT INTO club_posts(club_id,worker_id,kind,title,body) VALUES(?,?,?,?,?)",
                     (club_id, session["user_id"], kind, title, body))
        conn.commit()
        conn.close()
        flash("Publicación añadida al diario del club.", "success")

    return redirect(url_for("club_detail", club_id=club_id) + "#diary")


@app.route("/clubs/<club_id>/activities", methods=["POST"])
def create_club_activity(club_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    if not can_manage_club(session["user_id"], session.get("role"), club_id):
        return "No autorizado", 403

    title = (request.form.get("title") or "").strip()
    starts_at = (request.form.get("starts_at") or "").strip()
    if not title or not starts_at:
        flash("El nombre y la fecha de la actividad son obligatorios.", "error")
        return redirect(url_for("club_detail", club_id=club_id) + "#calendar")

    try:
        image_url = save_activity_image(request.files.get("image"))
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("club_detail", club_id=club_id) + "#calendar")
    except OSError:
        app.logger.exception("No se pudo guardar la imagen de la actividad del club %s.", club_id)
        flash("No se pudo guardar la imagen. Inténtalo de nuevo.", "error")
        return redirect(url_for("club_detail", club_id=club_id) + "#calendar")

    if USE_FIREBASE:
        db_firestore.collection("club_activities").add({
            "club_id": str(club_id),
            "worker_id": str(session["user_id"]),
            "title": title,
            "description": (request.form.get("description") or "").strip(),
            "location": (request.form.get("location") or "").strip(),
            "starts_at": starts_at,
            "image_url": image_url or "",
            "created_at": datetime.now().isoformat()
        })
        flash("Actividad añadida al calendario.", "success")
    else:
        conn = conn_db()
        conn.execute("""
            INSERT INTO club_activities(club_id,worker_id,title,description,location,starts_at,image_url)
            VALUES(?,?,?,?,?,?,?)
        """, (club_id, session["user_id"], title,
              (request.form.get("description") or "").strip(),
              (request.form.get("location") or "").strip(), starts_at, image_url or ""))
        conn.commit()
        conn.close()
        flash("Actividad añadida al calendario.", "success")

    return redirect(url_for("club_detail", club_id=club_id) + "#calendar")


@app.route("/activities/<activity_id>/promotion-request", methods=["POST"])
def request_activity_promotion(activity_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    activity_id = str(activity_id)
    if USE_FIREBASE:
        activity_doc = db_firestore.collection("club_activities").document(activity_id).get()
        if not activity_doc.exists:
            abort(404)
        activity = activity_doc.to_dict() or {}
        club_id = str(activity.get("club_id") or "")
    else:
        conn = conn_db()
        row = conn.execute(
            "SELECT id,club_id,starts_at FROM club_activities WHERE id=?",
            (activity_id,)
        ).fetchone()
        conn.close()
        if not row:
            abort(404)
        activity = dict(row)
        club_id = str(activity["club_id"])

    if not can_manage_club(session["user_id"], session.get("role"), club_id):
        return "No autorizado", 403
    try:
        if parse_datetime(activity.get("starts_at")) <= datetime.now(CHILE_TIMEZONE):
            flash("No se puede promocionar una actividad que ya comenzó.", "error")
            return redirect(url_for("club_detail", club_id=club_id) + "#calendar")
    except ValueError:
        flash("La fecha de la actividad no es válida.", "error")
        return redirect(url_for("club_detail", club_id=club_id) + "#calendar")

    now = datetime.now().astimezone().isoformat(timespec="seconds")
    if USE_FIREBASE:
        request_id = firestore_key(activity_id)
        request_ref = db_firestore.collection("activity_promotion_requests").document(request_id)
        previous = request_ref.get()
        if previous.exists and (previous.to_dict() or {}).get("status") == "pendiente":
            flash("Ya hay una solicitud pendiente para esta actividad.", "info")
            return redirect(url_for("club_detail", club_id=club_id) + "#calendar")
        request_ref.set({
            "activity_id": activity_id,
            "club_id": club_id,
            "worker_id": str(session["user_id"]),
            "status": "pendiente",
            "rejection_reason": "",
            "created_at": now,
            "decided_at": None,
            "expires_at": None,
        })
    else:
        conn = conn_db()
        try:
            conn.execute("""
                INSERT INTO activity_promotion_requests(activity_id,club_id,worker_id,status)
                VALUES(?,?,?,'pendiente')
            """, (activity_id, club_id, session["user_id"]))
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            conn.close()
            flash("Ya hay una solicitud pendiente para esta actividad.", "info")
            return redirect(url_for("club_detail", club_id=club_id) + "#calendar")
        conn.close()

    notify_admins(
        "activity_promotion",
        "Nueva solicitud de promoción",
        f"{session.get('name', 'Un trabajador')} solicita promocionar “{activity.get('title', 'Actividad')}”.",
        url_for("activity_promotions"),
    )
    flash("Solicitud de promoción enviada al administrador.", "success")
    return redirect(url_for("club_detail", club_id=club_id) + "#calendar")


@app.route("/activity-promotions")
def activity_promotions():
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    role = current_user.get("role")
    if role == "admin":
        promotions = get_activity_promotion_requests(pending_only=True)
    elif role == "trabajador":
        promotions = get_activity_promotion_requests(worker_id=current_user["id"])
    else:
        return "No autorizado", 403
    return render_template(
        "activity_promotions.html",
        name=current_user.get("name"),
        role=role,
        promotions=promotions,
    )


@app.route("/activity-promotions/<request_id>/decision", methods=["POST"])
def decide_activity_promotion(request_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user or current_user.get("role") != "admin":
        return "No autorizado", 403

    decision = request.form.get("decision")
    if decision not in {"approve", "reject"}:
        abort(400)
    reason = (request.form.get("rejection_reason") or "").strip()[:1000]

    if USE_FIREBASE:
        request_ref = db_firestore.collection("activity_promotion_requests").document(
            str(request_id)
        )
        request_doc = request_ref.get()
        if not request_doc.exists:
            abort(404)
        promotion = request_doc.to_dict() or {}
        if promotion.get("status") != "pendiente":
            flash("Esta solicitud ya fue resuelta.", "info")
            return redirect(url_for("activity_promotions"))
        activity_doc = db_firestore.collection("club_activities").document(
            str(promotion.get("activity_id"))
        ).get()
        if not activity_doc.exists:
            flash("La actividad ya no existe y no se puede promocionar.", "error")
            return redirect(url_for("activity_promotions"))
        activity = activity_doc.to_dict() or {}
        expires_at = activity.get("starts_at")
    else:
        conn = conn_db()
        promotion_row = conn.execute("""
            SELECT * FROM activity_promotion_requests WHERE id=?
        """, (request_id,)).fetchone()
        if not promotion_row:
            conn.close()
            abort(404)
        promotion = dict(promotion_row)
        if promotion["status"] != "pendiente":
            conn.close()
            flash("Esta solicitud ya fue resuelta.", "info")
            return redirect(url_for("activity_promotions"))
        activity_row = conn.execute("""
            SELECT title,starts_at FROM club_activities WHERE id=?
        """, (promotion["activity_id"],)).fetchone()
        if not activity_row:
            conn.close()
            flash("La actividad ya no existe y no se puede promocionar.", "error")
            return redirect(url_for("activity_promotions"))
        activity = dict(activity_row)
        expires_at = activity.get("starts_at")

    status = "aprobada" if decision == "approve" else "rechazada"
    auto_rejected = False
    if decision == "approve":
        try:
            if parse_datetime(expires_at) <= datetime.now(CHILE_TIMEZONE):
                status = "rechazada"
                reason = "La actividad ya comenzó y no puede promocionarse."
                auto_rejected = True
        except ValueError:
            if not USE_FIREBASE:
                conn.close()
            flash("La fecha de la actividad no es válida.", "error")
            return redirect(url_for("activity_promotions"))

    decided_at = datetime.now().astimezone().isoformat(timespec="seconds")
    if USE_FIREBASE:
        request_ref.update({
            "status": status,
            "rejection_reason": reason if status == "rechazada" else "",
            "decided_at": decided_at,
            "expires_at": expires_at if status == "aprobada" else None,
        })
    else:
        conn.execute("""
            UPDATE activity_promotion_requests
            SET status=?, rejection_reason=?, decided_at=?, expires_at=?
            WHERE id=? AND status='pendiente'
        """, (
            status,
            reason if status == "rechazada" else "",
            decided_at,
            expires_at if status == "aprobada" else None,
            request_id,
        ))
        conn.commit()
        conn.close()

    decision_text = "rechazada" if status == "rechazada" else "aprobada"
    message = f"La solicitud para promocionar “{activity.get('title', 'la actividad')}” fue {decision_text}."
    if status == "rechazada" and reason:
        message += f" Motivo: {reason}"
    target = url_for("club_detail", club_id=promotion["club_id"]) + "#calendar"
    notify_user(
        promotion["worker_id"],
        "activity_promotion",
        f"Solicitud {decision_text}",
        message,
        target,
    )
    notify_user(
        current_user["id"],
        "activity_promotion",
        f"Solicitud {decision_text}",
        message,
        url_for("activity_promotions"),
    )
    flash(
        "La actividad ya comenzó; la solicitud fue cerrada como rechazada."
        if auto_rejected else f"Solicitud {decision_text}.",
        "info" if auto_rejected else "success",
    )
    return redirect(url_for("activity_promotions"))


@app.route("/notifications")
def notifications():
    if "user_id" not in session:
        return redirect(url_for("login"))
    if not sync_session_user():
        session.clear()
        return redirect(url_for("login"))
    items = get_user_notifications(session["user_id"])
    if USE_FIREBASE:
        unread_items = [item for item in items if not item.get("is_read")]
        if unread_items:
            batch = db_firestore.batch()
            notification_collection = db_firestore.collection("notifications")
            for item in unread_items:
                notification_ref = notification_collection.document(item["id"])
                batch.update(notification_ref, {"is_read": True})
                item["is_read"] = True
            batch.commit()
    else:
        conn = conn_db()
        conn.execute("UPDATE notifications SET is_read=1 WHERE user_id=?", (str(session["user_id"]),))
        conn.commit()
        conn.close()
        for item in items:
            item["is_read"] = True
    return render_template(
        "notifications.html",
        name=session.get("name"),
        role=session.get("role"),
        notifications=items,
    )


def build_discussion_url(subject_type, subject_id, embedded=False):
    extra = {"embed": "1"} if embedded else {}
    if subject_type == "post":
        return url_for("post_discussion", post_id=subject_id, **extra)
    return url_for("activity_discussion", activity_id=subject_id, **extra)


def render_discussion(subject_type, subject_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    subject, club_id = get_discussion_subject(subject_type, subject_id)
    user_id = str(current_user["id"])
    role = current_user.get("role")
    manager = can_manage_club(user_id, role, club_id)
    is_member = role == "usuario" and str(club_id) in {
        str(member_id) for member_id in get_user_memberships(user_id)
    }
    can_comment = is_member or (role == "trabajador" and manager)
    if role != "admin" and not manager and not is_member:
        return "Solo los miembros aceptados pueden acceder a esta conversación.", 403

    if request.method == "POST":
        if not can_comment:
            return "Solo los miembros aceptados y el trabajador responsable pueden comentar.", 403
        body = (request.form.get("body") or "").strip()
        parent_id = (request.form.get("parent_id") or "").strip() or None
        if not body:
            flash("El comentario no puede estar vacío.", "error")
        elif len(body) > 2000:
            flash("El comentario no puede superar 2000 caracteres.", "error")
        else:
            if parent_id:
                _, all_comments = get_discussion_comments(subject_type, subject_id)
                if not any(
                    str(comment.get("id")) == parent_id and not comment.get("is_hidden")
                    for comment in all_comments
                ):
                    abort(400)
            data = {
                "subject_type": subject_type,
                "subject_id": str(subject_id),
                "club_id": str(club_id),
                "user_id": user_id,
                "author_name": current_user.get("name") or "Usuario",
                "author_role": role,
                "parent_id": parent_id,
                "body": body,
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "is_hidden": False,
            }
            if USE_FIREBASE:
                _, comment_ref = db_firestore.collection("forum_comments").add(data)
                data["id"] = comment_ref.id
            else:
                conn = conn_db()
                cursor = conn.execute("""
                    INSERT INTO club_discussion_comments(
                        subject_type,subject_id,club_id,user_id,parent_id,body
                    ) VALUES(?,?,?,?,?,?)
                """, (
                    subject_type, str(subject_id), str(club_id), user_id,
                    int(parent_id) if parent_id else None, body,
                ))
                data["id"] = cursor.lastrowid
                conn.commit()
                conn.close()
            if parent_id:
                parent_comment = next(
                    comment for comment in all_comments
                    if str(comment.get("id")) == parent_id
                )
                notify_user(
                    parent_comment.get("user_id"),
                    "forum_reply",
                    "Nueva respuesta a tu comentario",
                    f"{current_user.get('name') or 'Un miembro'} respondió en una conversación del club.",
                    build_discussion_url(subject_type, subject_id),
                )
            flash("Comentario publicado.", "success")
        return redirect(build_discussion_url(
            subject_type, subject_id, embedded=request.args.get("embed") == "1"
        ))

    comments, _ = get_discussion_comments(subject_type, subject_id)
    return render_template(
        "forum_thread.html",
        name=current_user.get("name"),
        role=role,
        subject=subject,
        subject_type=subject_type,
        club_id=club_id,
        is_member=is_member,
        can_comment=can_comment,
        can_moderate=role == "admin" or manager,
        comments=comments,
        discussion_url=build_discussion_url(subject_type, subject_id),
    )


@app.route("/posts/<post_id>/discussion", methods=["GET", "POST"])
def post_discussion(post_id):
    return render_discussion("post", post_id)


@app.route("/activities/<activity_id>/discussion", methods=["GET", "POST"])
def activity_discussion(activity_id):
    return render_discussion("activity", activity_id)


@app.route("/forum/comments/<comment_id>/moderate", methods=["POST"])
def moderate_forum_comment(comment_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    if USE_FIREBASE:
        ref = db_firestore.collection("forum_comments").document(str(comment_id))
        doc = ref.get()
        if not doc.exists:
            abort(404)
        comment = doc.to_dict() or {}
    else:
        conn = conn_db()
        row = conn.execute(
            "SELECT * FROM club_discussion_comments WHERE id=?",
            (comment_id,)
        ).fetchone()
        conn.close()
        if not row:
            abort(404)
        comment = dict(row)
    club_id = str(comment.get("club_id"))
    role = current_user.get("role")
    if role != "admin" and not can_manage_club(current_user["id"], role, club_id):
        return "No autorizado", 403

    action = request.form.get("action")
    if action not in {"hide", "restore"}:
        abort(400)
    hidden = action == "hide"
    hidden_at = datetime.now().astimezone().isoformat(timespec="seconds") if hidden else None
    if USE_FIREBASE:
        ref.update({
            "is_hidden": hidden,
            "hidden_by": str(current_user["id"]) if hidden else None,
            "hidden_at": hidden_at,
        })
    else:
        conn = conn_db()
        conn.execute("""
            UPDATE club_discussion_comments
            SET is_hidden=?, hidden_by=?, hidden_at=? WHERE id=?
        """, (
            int(hidden), current_user["id"] if hidden else None, hidden_at, comment_id
        ))
        conn.commit()
        conn.close()
    flash("Comentario ocultado." if hidden else "Comentario restaurado.", "success")
    return redirect(build_discussion_url(
        comment["subject_type"],
        comment["subject_id"],
        embedded=request.args.get("embed") == "1",
    ))


@app.route("/activities/<activity_id>/attendance", methods=["POST"])
def update_activity_attendance(activity_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = str(session["user_id"])
    activity_id = str(activity_id)

    if USE_FIREBASE:
        u = get_user_by_id(user_id)
        if not u or u.get("role") != "usuario":
            return "No autorizado", 403

        adoc = db_firestore.collection("club_activities").document(activity_id).get()
        if not adoc.exists:
            abort(404)
        activity = adoc.to_dict()
        if str(activity.get("club_id")) not in get_user_memberships(user_id):
            return "Solo los participantes aceptados del club pueden responder a esta actividad.", 403
        if format_activity_status(activity.get("starts_at")) == "Fecha pasada":
            flash("La actividad ya pasó; no se puede confirmar asistencia.", "error")
            return redirect(url_for("club_detail", club_id=activity.get("club_id")) + "#calendar")

        if request.form.get("attending") == "yes":
            att_ref = db_firestore.collection("activity_attendance")\
                .where("activity_id", "==", activity_id)\
                .where("user_id", "==", user_id).stream()
            docs = list(att_ref)
            if docs:
                docs[0].reference.update({"status": "confirmada", "updated_at": datetime.now().isoformat()})
            else:
                db_firestore.collection("activity_attendance").add({
                    "activity_id": activity_id,
                    "user_id": user_id,
                    "status": "confirmada",
                    "updated_at": datetime.now().isoformat()
                })
            flash("Asistencia confirmada.", "success")
        else:
            att_ref = db_firestore.collection("activity_attendance")\
                .where("activity_id", "==", activity_id)\
                .where("user_id", "==", user_id).stream()
            for doc in att_ref:
                doc.reference.delete()
            flash("Confirmación de asistencia cancelada.", "info")

        return redirect(url_for("club_detail", club_id=activity.get("club_id")) + "#calendar")
    else:
        conn = conn_db()
        current_user = conn.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
        if not current_user or current_user["role"] != "usuario":
            conn.close()
            return "No autorizado", 403
        activity = conn.execute("SELECT id,club_id,starts_at FROM club_activities WHERE id=?", (activity_id,)).fetchone()
        if not activity:
            conn.close()
            abort(404)
        member = conn.execute("SELECT 1 FROM memberships WHERE club_id=? AND user_id=?",
                              (activity["club_id"], user_id)).fetchone()
        if not member:
            conn.close()
            return "No autorizado", 403
        if activity["starts_at"] < datetime.now().strftime("%Y-%m-%dT%H:%M"):
            conn.close()
            flash("La actividad ya pasó; no se puede confirmar asistencia.", "error")
            return redirect(url_for("club_detail", club_id=activity["club_id"]) + "#calendar")
        if request.form.get("attending") == "yes":
            conn.execute("""
                INSERT INTO activity_attendance(activity_id,user_id,status,updated_at)
                VALUES(?,?,'confirmada',CURRENT_TIMESTAMP)
                ON CONFLICT(activity_id,user_id) DO UPDATE SET status='confirmada',updated_at=CURRENT_TIMESTAMP
            """, (activity_id, user_id))
            flash("Asistencia confirmada.", "success")
        else:
            conn.execute("DELETE FROM activity_attendance WHERE activity_id=? AND user_id=?",
                         (activity_id, user_id))
            flash("Confirmación de asistencia cancelada.", "info")
        conn.commit()
        conn.close()
        return redirect(url_for("club_detail", club_id=activity["club_id"]) + "#calendar")


# ---------------------- INVENTARIO DE CLUBS ----------------------
@app.route("/clubs_inventory")
def clubs_inventory():
    if "user_id" not in session:
        return redirect(url_for("login"))

    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    role = current_user.get("role")
    if role == "trabajador":
        return redirect(url_for("worker_clubs"))
    if role != "admin":
        return "No autorizado", 403

    clubs = get_all_clubs()
    inventory = []

    for c in clubs:
        cid = c.get("id")
        club_members = get_club_members(cid)
        trabajadores = []
        if c.get("worker_id"):
            w = get_user_by_id(c["worker_id"])
            if w:
                trabajadores.append({"id": w.get("id"), "name": w.get("name"), "email": w.get("email")})

        usuarios = [{"id": u.get("id"), "name": u.get("name"), "email": u.get("email")} for u in club_members]

        inventory.append({
            "id": cid,
            "name": c.get("name"),
            "category": c.get("category"),
            "comuna": c.get("comuna"),
            "trabajadores": trabajadores,
            "usuarios": usuarios
        })

    inventory.sort(key=lambda x: str(x.get("name", "")).lower())

    return render_template(
        "inventario_clubs.html",
        name=session.get("name"),
        role=role,
        inventory=inventory
    )


# ---------------------- ADMINISTRAR CLUBS (SOLO ADMIN) ----------------------
@app.route("/manage_clubs")
def manage_clubs():
    if "user_id" not in session:
        return redirect(url_for("login"))

    if not sync_session_user():
        session.clear()
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "No autorizado", 403

    clubs = get_all_clubs()

    return render_template(
        "manage_clubs.html",
        name=session.get("name"),
        role=session.get("role"),
        clubs=clubs,
        workers=[user for user in get_all_users() if user.get("role") == "trabajador"]
    )


@app.route("/worker/clubs")
def worker_clubs():
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user or current_user.get("role") != "trabajador":
        return "No autorizado", 403
    return redirect(url_for("my_clubs"))


@app.route("/my_clubs")
def my_clubs():
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    role = current_user.get("role")
    if role == "trabajador":
        clubs = get_managed_clubs(current_user["id"])
    elif role == "usuario":
        clubs = get_user_clubs_details(current_user["id"], user=current_user)
    else:
        return "No autorizado", 403
    return render_template(
        "my_clubs.html",
        name=current_user.get("name"),
        role=role,
        clubs=clubs
    )


@app.route("/manage_clubs/<club_id>/assign-worker", methods=["POST"])
def assign_club_worker(club_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user or current_user.get("role") != "admin":
        return "No autorizado", 403

    worker_id = request.form.get("worker_id")
    club_id = str(club_id)
    worker = get_user_by_id(worker_id) if worker_id else None
    if worker_id and (not worker or worker.get("role") != "trabajador"):
        flash("Selecciona una cuenta con rol trabajador.", "error")
        return redirect(url_for("manage_clubs"))

    if USE_FIREBASE:
        club_ref = db_firestore.collection("clubs").document(club_id)
        if not club_ref.get().exists:
            abort(404)
        club_ref.update({"worker_id": str(worker_id) if worker_id else None})
        flash("Responsable del club actualizado.", "success")
    else:
        conn = conn_db()
        result = conn.execute("UPDATE clubs SET worker_id=? WHERE id=?", (worker_id, club_id))
        if result.rowcount == 0:
            conn.close()
            abort(404)
        conn.commit()
        conn.close()
        flash("Responsable del club actualizado.", "success")

    performance_cache_invalidate("public_all_clubs")
    return redirect(url_for("manage_clubs"))


@app.route("/manage_labels", methods=["GET", "POST"])
def manage_labels():
    if "user_id" not in session:
        return redirect(url_for("login"))
    if session.get("role") != "admin":
        return "No autorizado", 403

    if request.method == "POST":
        action = request.form.get("action")
        label_id = request.form.get("label_id")
        kind = request.form.get("kind", "sport")
        name = (request.form.get("name") or "").strip()

        if not name:
            flash("El nombre de la etiqueta es obligatorio.", "error")
            return redirect(url_for("manage_labels"))

        if kind not in ["sport", "club_category"]:
            flash("Tipo de etiqueta no válido.", "error")
            return redirect(url_for("manage_labels"))

        if USE_FIREBASE:
            collection = catalog_collection(kind)
            if action == "add":
                label_id = catalog_id_for_name(db_firestore, collection, name)
                if label_id:
                    db_firestore.collection(collection).document(label_id).update({"active": True})
                    flash("La etiqueta ya existía y quedó activada.", "info")
                    return redirect(url_for("manage_labels"))
                label_id = catalog_document_id(db_firestore, collection, name)
                db_firestore.collection(collection).document(label_id).set({
                    "name": name,
                    "active": True,
                    "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                })
                flash("Etiqueta añadida correctamente.", "success")
            elif action == "edit" and label_id:
                db_firestore.collection(collection).document(str(label_id)).update({
                    "name": name,
                    "active": True,
                })
                flash("Etiqueta actualizada.", "success")
            elif action == "delete" and label_id:
                db_firestore.collection(collection).document(str(label_id)).update({"active": False})
                flash("Etiqueta eliminada.", "success")
        else:
            conn = conn_db()
            c = conn.cursor()
            if action == "add":
                c.execute("INSERT INTO club_labels(name, kind) VALUES (?, ?)", (name, kind))
                flash("Etiqueta añadida correctamente.", "success")
            elif action == "edit" and label_id:
                c.execute("UPDATE club_labels SET name=?, kind=? WHERE id=?", (name, kind, label_id))
                flash("Etiqueta actualizada.", "success")
            elif action == "delete" and label_id:
                c.execute("DELETE FROM club_labels WHERE id=?", (label_id,))
                flash("Etiqueta eliminada.", "success")
            conn.commit()
            conn.close()

        performance_cache_invalidate("public_catalog_labels")
        return redirect(url_for("manage_labels"))

    if USE_FIREBASE:
        labels = []
        for kind, collection in (("sport", "sports"), ("club_category", "categories")):
            for label in get_catalog_items(db_firestore, collection):
                label["kind"] = kind
                labels.append(label)
    else:
        conn = conn_db()
        c = conn.cursor()
        labels = [dict(row) for row in c.execute("SELECT * FROM club_labels ORDER BY kind, name ASC").fetchall()]
        conn.close()

    return render_template(
        "manage_labels.html",
        name=session.get("name"),
        role=session.get("role"),
        labels=labels
    )


@app.route("/manage_advertisements", methods=["GET", "POST"])
def manage_advertisements():
    if "user_id" not in session:
        return redirect(url_for("login"))

    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    if current_user.get("role") != "admin":
        return "No autorizado", 403

    if request.method == "POST":
        action = request.form.get("action")
        advertisement_id = (request.form.get("advertisement_id") or "").strip()
        now = datetime.now().astimezone().isoformat(timespec="seconds")

        if action == "create":
            advertisement, error = _validate_advertisement_form(request.form)
            if error:
                flash(error, "error")
            else:
                advertisement["created_at"] = now
                advertisement["updated_at"] = now
                db_firestore.collection(ADVERTISEMENT_COLLECTION).add(advertisement)
                flash("Anuncio creado correctamente.", "success")
        elif action in {"update", "toggle", "delete"}:
            if (
                not advertisement_id
                or "/" in advertisement_id
                or len(advertisement_id) > 150
            ):
                flash("El anuncio seleccionado no es válido.", "error")
                return redirect(url_for("manage_advertisements"))

            advertisement_ref = db_firestore.collection(
                ADVERTISEMENT_COLLECTION
            ).document(advertisement_id)
            advertisement_snapshot = advertisement_ref.get()
            if not advertisement_snapshot.exists:
                flash("El anuncio ya no existe.", "error")
                return redirect(url_for("manage_advertisements"))

            if action == "update":
                advertisement, error = _validate_advertisement_form(request.form)
                if error:
                    flash(error, "error")
                else:
                    advertisement["updated_at"] = now
                    advertisement_ref.update(advertisement)
                    flash("Anuncio actualizado.", "success")
            elif action == "toggle":
                current_advertisement = advertisement_snapshot.to_dict() or {}
                is_active = current_advertisement.get("active") is True
                advertisement_ref.update({"active": not is_active, "updated_at": now})
                flash(
                    "Anuncio reactivado." if not is_active else "Anuncio pausado.",
                    "success",
                )
            else:
                advertisement_ref.delete()
                flash("Anuncio eliminado.", "success")
        else:
            flash("Acción de publicidad no válida.", "error")
        performance_cache_invalidate("public_advertisements")
        return redirect(url_for("manage_advertisements"))

    return render_template(
        "manage_advertisements.html",
        name=current_user.get("name"),
        role=current_user.get("role"),
        advertisements=list_advertisements(),
    )


@app.route("/clubs/create", methods=["GET", "POST"])
def create_club():
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    role = current_user.get("role")
    if role != "admin":
        return "No autorizado", 403

    valid_categories = get_available_labels("sport")
    valid_club_categories = get_available_labels("club_category") if USE_FIREBASE else []

    if request.method == "POST":
        name = request.form.get("name")
        category = request.form.get("category")
        comuna = (request.form.get("comuna") or "").strip()
        address = (request.form.get("address") or "").strip()
        schedule = request.form.get("schedule", "")
        description = request.form.get("description", "")
        image_url = request.form.get("image_url", "")
        website = (request.form.get("website") or "").strip()
        instagram = (request.form.get("instagram") or "").strip()
        whatsapp = (request.form.get("whatsapp") or "").strip()
        lat = request.form.get("lat") or None
        lng = request.form.get("lng") or None
        selected_categories = request.form.getlist("categories")

        lat = float(lat) if lat not in (None, "",) else None
        lng = float(lng) if lng not in (None, "",) else None

        if not name or not category or not comuna or not address:
            flash("Nombre, deporte, comuna y dirección son obligatorios.", "error")
            return redirect(url_for("create_club"))

        comunas_disponibles = get_available_communes()
        if comuna not in comunas_disponibles:
            flash("Debes seleccionar una comuna válida de la Región Metropolitana.", "error")
            return redirect(url_for("create_club"))

        if category not in valid_categories:
            flash("Debes seleccionar una etiqueta válida para el deporte del club.", "error")
            return redirect(url_for("create_club"))

        if any(item not in valid_club_categories for item in selected_categories):
            flash("Selecciona únicamente categorías disponibles.", "error")
            return redirect(url_for("create_club"))

        if lat is None or lng is None:
            lat, lng = geocode_address(address, comuna)

        club_data = {
            "name": name,
            "schedule": schedule,
            "description": description,
            "image_url": image_url,
            "address": address,
            "website": website,
            "instagram": instagram,
            "whatsapp": whatsapp,
            "lat": lat,
            "lng": lng,
            "worker_id": str(session["user_id"]) if role == "trabajador" else None
        }

        if USE_FIREBASE:
            club_data["sport_id"] = catalog_id_for_name(db_firestore, "sports", category)
            club_data["commune_id"] = catalog_id_for_name(db_firestore, "communes", comuna)
            club_data["category_ids"] = [
                catalog_id_for_name(db_firestore, "categories", item)
                for item in selected_categories
            ]
            _, doc_ref = db_firestore.collection("clubs").add(club_data)
            club_id = doc_ref.id
        else:
            club_data["category"] = category
            club_data["comuna"] = comuna
            conn = conn_db()
            c = conn.cursor()
            c.execute("""
                INSERT INTO clubs(name, category, comuna, schedule, description, image_url, address, website, instagram, whatsapp, lat, lng, worker_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (name, category, comuna, schedule, description, image_url, address, website, instagram, whatsapp, lat, lng,
                  session["user_id"] if role == "trabajador" else None))
            club_id = c.lastrowid
            conn.commit()
            conn.close()

        flash("Club creado y asignado a tu cuenta." if role == "trabajador" else "Club creado.", "success")
        performance_cache_invalidate("public_all_clubs")
        return redirect(url_for("club_detail", club_id=club_id))

    return render_template(
        "create_club.html",
        name=session.get("name"),
        role=session.get("role"),
        labels=valid_categories,
        categories=valid_club_categories,
        comunas_rm=get_available_communes(),
        cancel_url=url_for("worker_clubs") if role == "trabajador" else url_for("manage_clubs")
    )


@app.route("/clubs/edit/<club_id>", methods=["GET", "POST"])
def edit_club(club_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))

    club_id = str(club_id)
    club = None

    if USE_FIREBASE:
        doc = db_firestore.collection("clubs").document(club_id).get()
        if doc.exists:
            club = hydrate_club(db_firestore, doc.to_dict() or {}, doc.id)
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("SELECT * FROM clubs WHERE id=?", (club_id,))
        row = c.fetchone()
        conn.close()
        if row:
            club = dict(row)

    if not club:
        abort(404)

    if not can_manage_club(session["user_id"], session.get("role"), club_id):
        return "No autorizado", 403

    valid_categories = get_available_labels("sport")
    valid_club_categories = get_available_labels("club_category") if USE_FIREBASE else []

    if request.method == "POST":
        name = request.form.get("name")
        category = request.form.get("category")
        comuna = (request.form.get("comuna") or "").strip()
        address = (request.form.get("address") or "").strip()
        schedule = request.form.get("schedule", "")
        description = request.form.get("description", "")
        image_url = request.form.get("image_url", "")
        website = (request.form.get("website") or "").strip()
        instagram = (request.form.get("instagram") or "").strip()
        whatsapp = (request.form.get("whatsapp") or "").strip()
        lat = request.form.get("lat") or None
        lng = request.form.get("lng") or None
        selected_categories = request.form.getlist("categories")

        lat = float(lat) if lat not in (None, "",) else None
        lng = float(lng) if lng not in (None, "",) else None

        if not name or not category or not comuna or not address:
            flash("Nombre, deporte, comuna y dirección son obligatorios.", "error")
            return redirect(url_for("edit_club", club_id=club_id))

        comunas_disponibles = get_available_communes()
        if comuna not in comunas_disponibles:
            flash("Debes seleccionar una comuna válida de la Región Metropolitana.", "error")
            return redirect(url_for("edit_club", club_id=club_id))

        if category not in valid_categories:
            flash("Debes seleccionar una etiqueta válida para el deporte del club.", "error")
            return redirect(url_for("edit_club", club_id=club_id))

        if any(item not in valid_club_categories for item in selected_categories):
            flash("Selecciona únicamente categorías disponibles.", "error")
            return redirect(url_for("edit_club", club_id=club_id))

        location_changed = address != (club.get("address") or "") or comuna != club.get("comuna")
        coordinates_unchanged = lat == club.get("lat") and lng == club.get("lng")
        if lat is None or lng is None or (location_changed and coordinates_unchanged):
            lat, lng = geocode_address(address, comuna)

        updated_data = {
            "name": name, "address": address,
            "schedule": schedule, "description": description, "image_url": image_url,
            "website": website, "instagram": instagram, "whatsapp": whatsapp, "lat": lat, "lng": lng
        }

        if USE_FIREBASE:
            updated_data["sport_id"] = catalog_id_for_name(db_firestore, "sports", category)
            updated_data["commune_id"] = catalog_id_for_name(db_firestore, "communes", comuna)
            updated_data["category_ids"] = [
                catalog_id_for_name(db_firestore, "categories", item)
                for item in selected_categories
            ]
            updated_data["category"] = firestore.DELETE_FIELD
            updated_data["comuna"] = firestore.DELETE_FIELD
            db_firestore.collection("clubs").document(club_id).update(updated_data)
        else:
            updated_data["category"] = category
            updated_data["comuna"] = comuna
            conn = conn_db()
            conn.execute("""
                UPDATE clubs
                SET name=?, category=?, comuna=?, address=?, schedule=?, description=?, image_url=?, website=?, instagram=?, whatsapp=?, lat=?, lng=?
                WHERE id=?
            """, (name, category, comuna, address, schedule, description, image_url, website, instagram, whatsapp, lat, lng, club_id))
            conn.commit()
            conn.close()

        flash("Información del club actualizada.", "success")
        performance_cache_invalidate("public_all_clubs")
        if session.get("role") == "trabajador":
            return redirect(url_for("club_detail", club_id=club_id))
        return redirect(url_for("manage_clubs"))

    return render_template(
        "edit_club.html",
        name=session.get("name"),
        role=session.get("role"),
        club=club,
        labels=valid_categories,
        categories=valid_club_categories,
        comunas_rm=get_available_communes(),
        cancel_url=url_for("club_detail", club_id=club_id)
    )


@app.route("/clubs/delete/<club_id>", methods=["POST"])
def delete_club(club_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user or current_user.get("role") != "admin":
        return "No autorizado", 403
    expected_token = session.get("_csrf_token", "")
    submitted_token = request.form.get("csrf_token", "")
    if not expected_token or not secrets.compare_digest(expected_token, submitted_token):
        abort(400)

    club_id = str(club_id)

    if USE_FIREBASE:
        club_ref = db_firestore.collection("clubs").document(club_id)
        if not club_ref.get().exists:
            abort(404)
        for collection in ("memberships", "club_join_requests"):
            for related_doc in db_firestore.collection(collection).where(
                "club_id", "==", club_id
            ).stream():
                related_doc.reference.delete()
        club_ref.delete()
        flash("Club eliminado.", "success")
    else:
        conn = conn_db()
        if not conn.execute("SELECT 1 FROM clubs WHERE id=?", (club_id,)).fetchone():
            conn.close()
            abort(404)
        conn.execute("DELETE FROM activity_attendance WHERE activity_id IN (SELECT id FROM club_activities WHERE club_id=?)", (club_id,))
        conn.execute("DELETE FROM club_activities WHERE club_id=?", (club_id,))
        conn.execute("DELETE FROM club_posts WHERE club_id=?", (club_id,))
        conn.execute("DELETE FROM club_join_requests WHERE club_id=?", (club_id,))
        conn.execute("DELETE FROM memberships WHERE club_id=?", (club_id,))
        conn.execute("DELETE FROM clubs WHERE id=?", (club_id,))
        conn.commit()
        conn.close()
        flash("Club eliminado.", "success")

    performance_cache_invalidate("public_all_clubs")
    return redirect(url_for("manage_clubs"))


# ---------------------- PERFIL ----------------------
@app.route("/profile")
def my_profile():
    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") == "admin":
        flash("El administrador no tiene perfil propio.", "error")
        return redirect(url_for("inicio"))

    return redirect(url_for("profile", user_id=session["user_id"]))


@app.route("/profile/<user_id>", methods=["GET", "POST"])
def profile(user_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    viewer_id = str(session["user_id"])
    user_id = str(user_id)
    viewer_role = session.get("role")

    if viewer_role == "admin" and user_id == viewer_id:
        flash("El administrador no tiene perfil propio.", "error")
        return redirect(url_for("inicio"))

    if viewer_id != user_id and viewer_role != "admin":
        if viewer_role != "trabajador":
            return "No autorizado", 403
        managed_club_ids = {
            str(club["id"]) for club in get_managed_clubs(viewer_id)
        }
        participant_club_ids = {
            str(club_id) for club_id in get_user_memberships(user_id)
        }
        pending_club_ids = set()
        if USE_FIREBASE:
            request_docs = (
                db_firestore.collection("club_join_requests")
                .where("user_id", "==", user_id)
                .where("status", "==", "pendiente")
                .stream()
            )
            pending_club_ids = {
                str(request_data.get("club_id"))
                for request_doc in request_docs
                if (request_data := request_doc.to_dict() or {}).get("club_id") is not None
            }
        else:
            conn = conn_db()
            try:
                pending_club_ids = {
                    str(row["club_id"])
                    for row in conn.execute(
                        """
                        SELECT club_id
                        FROM club_join_requests
                        WHERE user_id=? AND status='pendiente'
                        """,
                        (user_id,),
                    ).fetchall()
                }
            finally:
                conn.close()
        if not (
            managed_club_ids.intersection(participant_club_ids)
            or managed_club_ids.intersection(pending_club_ids)
        ):
            return "No autorizado", 403

    user = get_user_by_id(user_id)
    if not user:
        abort(404)

    is_owner = (viewer_id == user_id)
    can_edit = (viewer_role == "admin" and user_id != viewer_id) or (viewer_role in {"usuario", "trabajador"} and is_owner)

    if request.method == "POST":
        if not can_edit:
            return "No autorizado", 403

        action = request.form.get("action", "update_personal")
        if action == "update_personal":
            bio = request.form.get("bio", "").strip()
            comuna = (request.form.get("comuna") or "").strip()
            phone = request.form.get("phone", "").strip()
            avatar_url = request.form.get("avatar_url", "").strip()

            if comuna and comuna not in get_available_communes():
                flash("Debes seleccionar una comuna válida de la Región Metropolitana.", "error")
                return redirect(url_for("profile", user_id=user_id, _anchor="personal"))

            if USE_FIREBASE:
                updates = {
                    "bio": bio,
                    "phone": phone,
                    "avatar_url": avatar_url,
                    "commune_id": catalog_id_for_name(db_firestore, "communes", comuna),
                    "comuna": firestore.DELETE_FIELD,
                }
                db_firestore.collection("users").document(user_id).update(updates)
            else:
                conn = conn_db()
                conn.execute(
                    "UPDATE users SET bio=?, comuna=?, phone=?, avatar_url=? WHERE id=?",
                    (bio, comuna, phone, avatar_url, user_id)
                )
                conn.commit()
                conn.close()
            flash("Información personal guardada.", "success")
            return redirect(url_for("profile", user_id=user_id, _anchor="personal"))

        if action == "update_preferences":
            interests = request.form.get("interests", "").strip()
            if USE_FIREBASE:
                db_firestore.collection("users").document(user_id).update({"interests": interests})
            else:
                conn = conn_db()
                conn.execute("UPDATE users SET interests=? WHERE id=?", (interests, user_id))
                conn.commit()
                conn.close()
            flash("Preferencias guardadas.", "success")
            return redirect(url_for("profile", user_id=user_id, _anchor="preferences"))

        if action == "update_password":
            if not is_owner:
                return "No autorizado", 403

            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")
            auth_uid = user.get("auth_uid")
            if FIREBASE_AUTH_MODE == "progressive" and auth_uid:
                try:
                    claims = firebase_auth_sign_in(user.get("email", ""), current_password)
                except FirebaseAuthUnavailable:
                    app.logger.exception(
                        "Firebase Auth unavailable during password change for user id=%s.",
                        user_id,
                    )
                    flash("No fue posible verificar la contraseña con Firebase. Inténtalo más tarde.", "error")
                    return redirect(url_for("profile", user_id=user_id, _anchor="security"))
                valid_current_password = bool(
                    claims and str(claims.get("uid")) == str(auth_uid)
                )
            else:
                valid_current_password = bool(
                    user.get("password")
                    and check_password_hash(user["password"], current_password)
                )
            if not valid_current_password:
                flash("La contraseña actual no es correcta.", "error")
                return redirect(url_for("profile", user_id=user_id, _anchor="security"))
            if len(new_password) < 8:
                flash("La nueva contraseña debe tener al menos 8 caracteres.", "error")
                return redirect(url_for("profile", user_id=user_id, _anchor="security"))
            if new_password != confirm_password:
                flash("Las contraseñas nuevas no coinciden.", "error")
                return redirect(url_for("profile", user_id=user_id, _anchor="security"))

            if FIREBASE_AUTH_MODE == "progressive" and auth_uid:
                try:
                    firebase_auth.update_user(str(auth_uid), password=new_password)
                    hashed_pw = generate_password_hash(new_password)
                    if USE_FIREBASE:
                        db_firestore.collection("users").document(user_id).update({
                            "password": hashed_pw
                        })
                    else:
                        conn = conn_db()
                        conn.execute(
                            "UPDATE users SET password=? WHERE id=?",
                            (hashed_pw, user_id),
                        )
                        conn.commit()
                        conn.close()
                except (FirebaseError, GoogleAPIError, sqlite3.Error):
                    app.logger.exception(
                        "Password update failed for Firebase Auth user id=%s.",
                        user_id,
                    )
                    flash("No se pudo actualizar la contraseña. Inténtalo nuevamente.", "error")
                    return redirect(url_for("profile", user_id=user_id, _anchor="security"))
            else:
                hashed_pw = generate_password_hash(new_password)
                if USE_FIREBASE:
                    db_firestore.collection("users").document(user_id).update({"password": hashed_pw})
                else:
                    conn = conn_db()
                    conn.execute("UPDATE users SET password=? WHERE id=?", (hashed_pw, user_id))
                    conn.commit()
                    conn.close()
            flash("Contraseña actualizada.", "success")
            return redirect(url_for("profile", user_id=user_id, _anchor="security"))

        flash("No se reconoció la acción solicitada.", "error")
        return redirect(url_for("profile", user_id=user_id))

    return render_template(
        "profile.html",
        name=session.get("name"),
        role=viewer_role,
        user={key: value for key, value in user.items() if key != "password"},
        is_owner=is_owner,
        can_edit=can_edit,
        comunas_rm=get_available_communes(),
        interests_list=[item.strip() for item in (user.get("interests") or "").replace(";", ",").split(",") if item.strip()],
        active_mentorships=(
            list_user_mentorships(user_id) if is_owner else []
        ),
    )


# ---------------------- GESTIÓN USUARIOS ----------------------
@app.route("/gestionUser")
def gestionUser():
    if "user_id" not in session:
        return redirect(url_for("login"))

    role = session.get("role")
    if role != "admin":
        return "No autorizado", 403

    users = get_all_users()

    return render_template(
        "gestionUser.html",
        name=session.get("name"),
        role=role,
        current_user_id=session["user_id"],
        primary_admin_email=PRIMARY_ADMIN_EMAIL,
        users=users
    )


@app.route("/change_role", methods=["POST"])
def change_role():
    if session.get("role") != "admin":
        return "No autorizado", 403

    user_id = request.form.get("user_id")
    new_role = request.form.get("new_role")
    if new_role not in {"admin", "trabajador", "usuario"}:
        flash("Rol no válido.", "error")
        return redirect(url_for("gestionUser"))

    user = get_user_by_id(user_id) if user_id is not None else None
    if not user:
        flash("No se encontró ese usuario.", "error")
        return redirect(url_for("gestionUser"))

    if (user.get("email") or "").lower() == PRIMARY_ADMIN_EMAIL:
        flash("El rol del administrador principal está protegido.", "error")
        return redirect(url_for("gestionUser"))

    if USE_FIREBASE:
        db_firestore.collection("users").document(str(user_id)).update({"role": new_role})
    else:
        conn = conn_db()
        conn.execute("UPDATE users SET role=? WHERE id=?", (new_role, user_id))
        conn.commit()
        conn.close()

    _security_log("role_changed", "success", "user", user_id)
    flash("Rol actualizado.", "success")
    return redirect(url_for("gestionUser"))


@app.route("/delete_user/<user_id>", methods=["POST"])
def delete_user(user_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    if session.get("role") != "admin":
        return "No autorizado", 403

    user_id = str(user_id)
    user = get_user_by_id(user_id)
    if not user:
        flash("No se encontró ese usuario.", "error")
        return redirect(url_for("gestionUser"))

    if (user.get("email") or "").lower() == PRIMARY_ADMIN_EMAIL:
        flash("La cuenta del administrador principal está protegida y no se puede eliminar.", "error")
        return redirect(url_for("gestionUser"))

    if user_id == str(session.get("user_id")):
        flash("No puedes eliminar tu propia cuenta desde esta sesión.", "error")
        return redirect(url_for("gestionUser"))

    if FIREBASE_AUTH_MODE == "progressive":
        auth_uid = user.get("auth_uid")
        if not auth_uid:
            try:
                candidate = firebase_auth.get_user_by_email(user.get("email", ""))
            except firebase_auth.UserNotFoundError:
                candidate = None
            if candidate and candidate.uid == user_id:
                auth_uid = candidate.uid
        if auth_uid:
            try:
                firebase_auth.delete_user(str(auth_uid))
            except firebase_auth.UserNotFoundError:
                app.logger.warning("Firebase Auth identity already absent for deleted user id=%s.", user_id)
            except (FirebaseError, GoogleAPIError):
                app.logger.exception("Could not remove Firebase Auth identity for user id=%s.", user_id)
                flash("No se pudo eliminar la identidad de Firebase; la cuenta no fue eliminada.", "error")
                return redirect(url_for("gestionUser"))

    if USE_FIREBASE:
        for membership in db_firestore.collection("memberships").where(
            "user_id", "==", user_id
        ).stream():
            membership.reference.delete()
        for club in db_firestore.collection("clubs").where(
            "worker_id", "==", user_id
        ).stream():
            club.reference.update({"worker_id": None})
        db_firestore.collection("users").document(user_id).delete()
    else:
        conn = conn_db()
        conn.execute("DELETE FROM memberships WHERE user_id=?", (user_id,))
        conn.execute("UPDATE clubs SET worker_id=NULL WHERE worker_id=?", (user_id,))
        conn.execute("DELETE FROM activity_attendance WHERE activity_id IN (SELECT id FROM club_activities WHERE worker_id=?)", (user_id,))
        conn.execute("DELETE FROM club_activities WHERE worker_id=?", (user_id,))
        conn.execute("DELETE FROM club_posts WHERE worker_id=?", (user_id,))
        conn.execute("DELETE FROM club_join_requests WHERE user_id=?", (user_id,))
        conn.execute("UPDATE solicitudes SET worker_id=NULL WHERE worker_id=?", (user_id,))
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        conn.commit()
        conn.close()

    _security_log("user_deleted", "success", "user", user_id)
    flash("Usuario eliminado.", "success")
    return redirect(url_for("gestionUser"))


# ---------------------- SOLICITUDES ----------------------
@app.route("/solicitudes", methods=["GET", "POST"])
def solicitudes():
    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = str(session["user_id"])
    role = session.get("role")

    if role not in ["admin", "trabajador"]:
        return "No autorizado", 403

    current_user = get_user_by_id(user_id)
    if not current_user:
        session.clear()
        return redirect(url_for("login"))

    worker_name = current_user.get("name") or session.get("name", "")
    worker_email = current_user.get("email") or session.get("email", "")

    if request.method == "POST":
        if role != "trabajador":
            return "No autorizado", 403

        message = request.form.get("message")
        if not worker_name or not worker_email or not message:
            flash("Escribe el mensaje para enviar la solicitud.", "error")
        else:
            sol_data = {
                "worker_id": user_id,
                "name": worker_name,
                "email": worker_email,
                "message": message,
                "status": "pendiente",
                "review_status": "pending",
                "created_at": datetime.now().isoformat()
            }
            if USE_FIREBASE:
                db_firestore.collection("solicitudes").add(sol_data)
            else:
                conn = conn_db()
                conn.execute("""
                    INSERT INTO solicitudes(worker_id, name, email, message)
                    VALUES (?,?,?,?)
                """, (user_id, worker_name, worker_email, message))
                conn.commit()
                conn.close()
            flash("Solicitud enviada al administrador.", "success")

    solicitudes_list = []
    if USE_FIREBASE:
        s_ref = db_firestore.collection("solicitudes")
        if role == "trabajador":
            s_ref = s_ref.where("worker_id", "==", user_id)
        for doc in s_ref.stream():
            sd = doc.to_dict()
            sd["id"] = doc.id
            sd["review_status"] = sd.get("review_status") or "pending"
            solicitudes_list.append(sd)
        users = get_users_by_ids(
            solicitud.get("worker_id") for solicitud in solicitudes_list
        )
        for solicitud in solicitudes_list:
            u = users.get(str(solicitud.get("worker_id")))
            if u:
                solicitud["worker_name_real"] = u.get("name")
                solicitud["worker_email_real"] = u.get("email")
    else:
        conn = conn_db()
        c = conn.cursor()
        if role == "admin":
            c.execute("""
                SELECT s.*, u.name AS worker_name_real, u.email AS worker_email_real
                FROM solicitudes s LEFT JOIN users u ON s.worker_id = u.id ORDER BY s.created_at DESC
            """)
        else:
            c.execute("""
                SELECT s.*, u.name AS worker_name_real, u.email AS worker_email_real
                FROM solicitudes s LEFT JOIN users u ON s.worker_id = u.id WHERE s.worker_id = ? ORDER BY s.created_at DESC
            """, (user_id,))
        solicitudes_list = [dict(r) for r in c.fetchall()]
        conn.close()
        for solicitud in solicitudes_list:
            solicitud["review_status"] = solicitud.get("review_status") or "pending"

    review_counts = {
        "pending": sum(
            1 for solicitud in solicitudes_list
            if solicitud.get("review_status") != "reviewed"
        ),
        "reviewed": sum(
            1 for solicitud in solicitudes_list
            if solicitud.get("review_status") == "reviewed"
        ),
    }
    review_filter = request.args.get("review", "all")
    if review_filter not in {"pending", "reviewed", "all"}:
        review_filter = "all"
    if role == "admin" and review_filter != "all":
        solicitudes_list = [
            solicitud for solicitud in solicitudes_list
            if (solicitud.get("review_status") == "reviewed")
            == (review_filter == "reviewed")
        ]

    return render_template(
        "solicitudes.html",
        name=session.get("name"),
        worker_name=worker_name,
        worker_email=worker_email,
        role=role,
        solicitudes=solicitudes_list,
        review_counts=review_counts,
        review_filter=review_filter,
    )


@app.route("/solicitudes/<sol_id>")
def solicitud_detalle(sol_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    role = session.get("role")
    user_id = str(session["user_id"])
    sol_id = str(sol_id)

    if role not in ["admin", "trabajador"]:
        return "No autorizado", 403

    sol = None
    if USE_FIREBASE:
        doc = db_firestore.collection("solicitudes").document(sol_id).get()
        if doc.exists:
            sol = doc.to_dict()
            sol["id"] = doc.id
            u = get_user_by_id(sol.get("worker_id"))
            if u:
                sol["worker_name_real"] = u.get("name")
                sol["worker_email_real"] = u.get("email")
    else:
        conn = conn_db()
        c = conn.cursor()
        c.execute("""
            SELECT s.*, u.name AS worker_name_real, u.email AS worker_email_real
            FROM solicitudes s LEFT JOIN users u ON s.worker_id = u.id WHERE s.id = ?
        """, (sol_id,))
        r = c.fetchone()
        conn.close()
        if r:
            sol = dict(r)

    if not sol:
        abort(404)

    if role == "trabajador" and str(sol.get("worker_id")) != user_id:
        return "No autorizado", 403
    sol["review_status"] = sol.get("review_status") or "pending"

    return render_template(
        "solicitud_detalle.html",
        name=session.get("name"),
        role=role,
        solicitud=sol
    )


@app.route("/solicitudes/<sol_id>/review", methods=["POST"])
def marcar_solicitud_revisada(sol_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    if current_user.get("role") != "admin":
        return "No autorizado", 403

    if USE_FIREBASE:
        solicitud_ref = db_firestore.collection("solicitudes").document(str(sol_id))
        solicitud_doc = solicitud_ref.get()
        if not solicitud_doc.exists:
            abort(404)
        if (solicitud_doc.to_dict() or {}).get("review_status") != "reviewed":
            solicitud_ref.update({"review_status": "reviewed"})
    else:
        conn = conn_db()
        result = conn.execute(
            "UPDATE solicitudes SET review_status='reviewed' WHERE id=?",
            (sol_id,),
        )
        conn.commit()
        conn.close()
        if result.rowcount == 0:
            abort(404)

    flash("Solicitud marcada como revisada.", "success")
    return redirect(url_for("solicitud_detalle", sol_id=sol_id))


@app.route("/solicitudes/<sol_id>/delete", methods=["POST"])
def eliminar_solicitud(sol_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    current_user = sync_session_user()
    if not current_user:
        session.clear()
        return redirect(url_for("login"))
    if current_user.get("role") != "admin":
        return "No autorizado", 403

    if USE_FIREBASE:
        solicitud_ref = db_firestore.collection("solicitudes").document(str(sol_id))
        if not solicitud_ref.get().exists:
            abort(404)
        solicitud_ref.delete()
    else:
        conn = conn_db()
        result = conn.execute("DELETE FROM solicitudes WHERE id=?", (sol_id,))
        conn.commit()
        conn.close()
        if result.rowcount == 0:
            abort(404)

    flash("Solicitud eliminada.", "success")
    return redirect(url_for("solicitudes"))


# ---------------------- AUTH ----------------------
@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            flash("Ingresa el correo electrónico asociado a tu cuenta.", "error")
            return redirect(url_for("forgot_password"))

        missing_settings = _password_reset_mail_missing_settings()
        if missing_settings:
            _security_log("password_reset_requested", "mail_not_configured")
            app.logger.error(
                "Password reset email is not configured; missing settings: %s",
                ", ".join(missing_settings),
            )
            return redirect(url_for("forgot_password"))

        user = get_user_by_email(email)
        if user:
            email_hash = _password_reset_email_hash(email)
            code = f"{secrets.randbelow(1_000_000):06d}"
            try:
                stored = _store_password_reset_code(
                    email_hash,
                    _password_reset_code_hash(email, code),
                    int(time.time()) + PASSWORD_RESET_TTL_SECONDS,
                )
                if stored:
                    _send_password_reset_code(email, code)
            except (
                FirebaseError,
                GoogleAPIError,
                MailtrapError,
                sqlite3.Error,
                OSError,
                RuntimeError,
                smtplib.SMTPException,
            ) as exc:
                _security_log(
                    "password_reset_requested",
                    "delivery_failed",
                    "user",
                    email_hash,
                )
                app.logger.error(
                    "Password reset email could not be sent: "
                    "email_hash=%s error_type=%s error=%s",
                    email_hash,
                    type(exc).__name__,
                    _password_reset_mail_error_detail(exc),
                )
            else:
                _security_log(
                    "password_reset_requested",
                    "code_sent" if stored else "cooldown",
                    "user",
                    email_hash,
                )
        else:
            _security_log("password_reset_requested", "not_found")

        flash(
            "Si el correo está registrado, recibirás un código de recuperación "
            "válido durante 10 minutos.",
            "info",
        )
        return redirect(url_for("reset_password"))

    return render_template(
        "forgot_password.html",
        mail_config_missing=_password_reset_mail_missing_settings(),
    )


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        code = (request.form.get("code") or "").strip()
        new_password = request.form.get("new_password") or ""
        confirm_password = request.form.get("confirm_password") or ""
        if (
            len(email) > 254
            or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
            or not re.fullmatch(r"\d{6}", code)
            or len(new_password) < 8
            or len(new_password) > 1024
            or new_password != confirm_password
        ):
            _security_log("password_reset_completed", "invalid_input")
            flash("El código o los datos ingresados no son válidos.", "error")
            return redirect(url_for("reset_password"))

        user = get_user_by_email(email)
        email_hash = _password_reset_email_hash(email)
        if not user or _consume_password_reset_code(
            email_hash,
            _password_reset_code_hash(email, code),
        ) != "valid":
            _security_log(
                "password_reset_completed",
                "invalid_or_expired_code",
                "user",
                email_hash,
            )
            flash("El código no es válido, venció o ya fue utilizado.", "error")
            return redirect(url_for("reset_password"))

        hashed_password = generate_password_hash(new_password)
        auth_uid = user.get("auth_uid")
        try:
            if FIREBASE_AUTH_MODE == "progressive" and auth_uid:
                firebase_auth.update_user(str(auth_uid), password=new_password)
                firebase_auth.revoke_refresh_tokens(str(auth_uid))
            if USE_FIREBASE:
                db_firestore.collection("users").document(str(user["id"])).update({
                    "password": hashed_password
                })
            else:
                conn = conn_db()
                try:
                    conn.execute(
                        "UPDATE users SET password=? WHERE id=?",
                        (hashed_password, user["id"]),
                    )
                    conn.commit()
                finally:
                    conn.close()
        except (FirebaseError, GoogleAPIError, sqlite3.Error):
            _security_log(
                "password_reset_completed",
                "credential_update_failed",
                "user",
                user["id"],
            )
            app.logger.exception(
                "Password reset credential update failed for user id=%s.",
                user["id"],
            )
            flash(
                "No se pudo actualizar la contraseña. Solicita un nuevo código e inténtalo nuevamente.",
                "error",
            )
            return redirect(url_for("forgot_password"))

        session.clear()
        _security_log(
            "password_reset_completed",
            "success",
            "user",
            user["id"],
        )
        flash("Contraseña actualizada. Inicia sesión con tu nueva contraseña.", "success")
        return redirect(url_for("login"))

    return render_template("reset_password.html")


def _password_strength_level(password):
    has_letter = any(character.isalpha() for character in password)
    has_digit = any(character.isdecimal() for character in password)
    if len(password) < 8 or not has_letter or not has_digit:
        return 0

    has_uppercase = any(character.isupper() for character in password)
    has_lowercase = any(character.islower() for character in password)
    has_symbol = any(
        not character.isalnum() and not character.isspace()
        for character in password
    )
    if len(password) >= 12 and has_uppercase and has_lowercase and has_symbol:
        return 2
    return 1


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        registration_started_at = time.perf_counter()
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        if (
            len(name) > 100
            or len(email) > 254
            or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
            or len(password) > 1024
        ):
            flash("Ingresa un correo válido y una contraseña de hasta 1024 caracteres.", "error")
            return redirect(url_for("register"))

        if _password_strength_level(password) == 0:
            flash(
                "La contraseña es poco segura. Usa al menos 8 caracteres e incluye letras y números.",
                "error",
            )
            return redirect(url_for("register"))

        lookup_started_at = time.perf_counter()
        existing_user = get_user_by_email(email)
        lookup_duration_ms = (time.perf_counter() - lookup_started_at) * 1000
        if existing_user:
            flash("El email ya está registrado", "error")
            return redirect(url_for("register"))

        hash_started_at = time.perf_counter()
        hashed_password = generate_password_hash(password)
        hash_duration_ms = (time.perf_counter() - hash_started_at) * 1000
        user_data = {
            "name": name,
            "email": email,
            "password": hashed_password,
            "role": "usuario",
            "created_at": datetime.now().isoformat()
        }

        persistence_started_at = time.perf_counter()
        if USE_FIREBASE:
            user_id = hashlib.sha256(email.encode("utf-8")).hexdigest()
            try:
                db_firestore.collection("users").document(user_id).create(user_data)
            except AlreadyExists:
                flash("El email ya está registrado", "error")
                return redirect(url_for("register"))
        else:
            conn = conn_db()
            try:
                cursor = conn.execute("""
                    INSERT INTO users(name, email, password, created_at)
                    VALUES (?, ?, ?, datetime('now'))
                """, (name, email, hashed_password))
                user_id = cursor.lastrowid
                conn.commit()
            except sqlite3.IntegrityError:
                flash("El email ya está registrado", "error")
                return redirect(url_for("register"))
            finally:
                conn.close()
        persistence_duration_ms = (time.perf_counter() - persistence_started_at) * 1000
        total_duration_ms = (time.perf_counter() - registration_started_at) * 1000
        if total_duration_ms >= SLOW_REQUEST_THRESHOLD_MS:
            app.logger.warning(
                "Slow registration: email_lookup_ms=%.1f password_hash_ms=%.1f "
                "persistence_ms=%.1f total_ms=%.1f",
                lookup_duration_ms,
                hash_duration_ms,
                persistence_duration_ms,
                total_duration_ms,
            )

        flash("Cuenta creada correctamente. Inicia sesión.", "success")
        _security_log("registration", "success", "user", user_id)
        return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        if len(email) > 254 or len(password) > 1024:
            _security_log("login", "invalid_input")
            flash("Credenciales inválidas", "error")
            return redirect(url_for("login"))
        login_key, rate_limited = _check_login_rate_limit(email)
        if rate_limited:
            _security_log("login", "rate_limited")
            flash("Credenciales inválidas", "error")
            return redirect(url_for("login"))

        user = get_user_by_email(email)

        if not user:
            _record_login_failure(login_key)
            _security_log("login", "failure")
            flash("Credenciales inválidas", "error")
            return redirect(url_for("login"))
        try:
            authentication_method = authenticate_user(user, password)
        except FirebaseAuthUnavailable:
            app.logger.exception("Firebase Authentication unavailable during sign-in.")
            flash("El servicio de autenticación no está disponible. Inténtalo nuevamente.", "error")
            return redirect(url_for("login"))
        except (FirebaseError, GoogleAPIError):
            app.logger.exception("Firebase Authentication operation failed during sign-in.")
            flash("No fue posible verificar la cuenta con Firebase. Inténtalo nuevamente.", "error")
            return redirect(url_for("login"))

        if not authentication_method:
            _record_login_failure(login_key)
            _security_log("login", "failure", "user", user["id"])
            flash("Credenciales inválidas", "error")
            return redirect(url_for("login"))

        _clear_login_failures(login_key)
        session.clear()
        session.permanent = True
        session["user_id"] = user["id"]
        session["name"] = user.get("name")
        session["email"] = user.get("email")
        session["role"] = user.get("role")
        _security_log("login", "success", "user", user["id"])

        if USE_FIREBASE:
            db_firestore.collection("users").document(str(user["id"])).update({
                "last_login": firestore.SERVER_TIMESTAMP
            })
        else:
            last_login_now = datetime.now().astimezone().isoformat(timespec="seconds")
            conn = conn_db()
            conn.execute("UPDATE users SET last_login=? WHERE id=?", (last_login_now, user["id"]))
            conn.commit()
            conn.close()

        if FIREBASE_AUTH_MODE == "progressive" and authentication_method == "legacy":
            flash(
                "Se inició sesión con la cuenta existente. La vinculación con Firebase Auth sigue pendiente.",
                "info",
            )
        return redirect(url_for("inicio"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------- MAIN ----------------------
if __name__ == "__main__":
    app.run(debug=app_environment == "development")