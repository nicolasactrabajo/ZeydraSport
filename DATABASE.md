# Firestore data model

Firestore is the authoritative store. The app initializes the shared catalogs in
`communes`, `sports`, and `categories` idempotently. Clubs keep `commune_id`,
`sport_id`, and a list of `category_ids`; users keep `commune_id` rather than
copying catalog labels.
`users.role` is restricted by the app to `admin`, `trabajador`, or `usuario`.
`users.last_login` records the most recent successful sign-in. During the
opt-in Firebase Authentication rollout, `users.auth_uid` and
`users.auth_migration_status` record the verified identity mapping; the
existing password hash remains until a separately approved cutover.

## Sports advertisements

Advertisements are stored in the Firestore `advertisements` collection with
`brand`, `title`, `category`, `description`, `image_url`, `target_url`, and
`active` fields plus creation/update timestamps. The app initializes four
active reference examples in development only when this collection is empty;
`advertisement_metadata/defaults_v1` records that one-time initialization.
The development app also refines the copy of unchanged built-in examples once,
recorded as `advertisement_metadata/specific_copy_v1`; administrator-edited
example records and other advertisements are left untouched.
Only active records with valid HTTP(S) destination and optional image URLs are
eligible for the user/worker feed. The `/manage_advertisements` view is
restricted server-side to administrators.

`memberships` is the many-to-many relation between users and clubs. Each
membership has `user_id`, `club_id`, and `joined_at`; its deterministic document
ID prevents duplicate memberships. Join requests stay separate in
`club_join_requests` and only become memberships after approval. “Mis clubes”
loads memberships for the signed-in user and then resolves only those clubs.

For an existing Firestore project, back up the project before running the
idempotent legacy-data migration once:

```powershell
.\.venv\Scripts\python.exe .\migrate_firestore.py
```

The migration maps existing club/user commune and club sport names to catalog
IDs, removes the copied name fields when a match exists, normalizes invalid or
legacy role names, and consolidates duplicate legacy memberships. Unmatched
legacy names are retained to avoid discarding data.

## Test clubs

`seed_test_clubs.py` creates twelve fictitious clubs using the active commune,
sport, and category catalogs and the current `clubs` document fields. The
default destination is Firestore Emulator. Start it and point both the app and
the script at it:

```powershell
$env:FIRESTORE_EMULATOR_HOST = "127.0.0.1:8080"
.\.venv\Scripts\python.exe .\seed_test_clubs.py seed --target emulator
```

For an explicitly confirmed development Firestore, set `APP_ENV=development`
and opt in to that target. The script rejects production settings and refuses
to run this mode if the emulator host is set:

```powershell
$env:APP_ENV = "development"
.\.venv\Scripts\python.exe .\seed_test_clubs.py seed --target current-development --confirm-current-development
```

When finished, run `clean` with the same target and confirmation option. It
deletes only club IDs recorded by the seed's separate manifest. The seed
refuses to overwrite existing documents and does not modify existing clubs.

```powershell
.\.venv\Scripts\python.exe .\seed_test_clubs.py clean --target current-development --confirm-current-development
```

The seed uses fixed test-only document IDs and a separate manifest, refuses to
overwrite existing documents, and removes only the IDs in that manifest.

SQLite remains in the codebase as the existing local fallback; Firestore is the
configured primary backend.

Activity images are stored under `static/uploads/activities/` with generated
filenames and their `/static/...` URL in each activity's `image_url`. Local
uploads are suitable for a single-server deployment; a multi-instance
production deployment should use shared object storage and persist its public
object URL instead.

Activity promotion requests are stored in `activity_promotion_requests` with
`pendiente`, `aprobada`, or `rechazada` status. Approved promotions expire at
the activity start time, using the `America/Santiago` timezone for local event
dates. The homepage only shows promotions whose event has not started.
`notifications` stores inbox entries for administrators and workers when
requests are submitted or decided, and for users when a scholarship or
mentorship application status changes.

## Becas, mentorías y postulaciones

The opportunity module keeps these processes separate from `club_join_requests`,
`solicitudes`, and `activity_promotion_requests`:

| Collection | Purpose and principal fields |
|---|---|
| `scholarship_opportunities` | Published/borrador opportunities: title, description, requirements, benefits, start/end dates, publisher and timestamps. |
| `scholarship_applications` | One application per user/opportunity: `user_id`, `opportunity_id`, status (`pendiente`, `en_revision`, `aprobada`, `rechazada`), timestamps and optional private attachment path/name. |
| `mentorship_opportunities` | Admin-managed mentor availability: mentor name, title, description, requirements, start/end dates and publication state. |
| `mentorship_requests` | One request per user/opportunity with status and timestamps. |

Application documents use a deterministic ID derived from user and opportunity
IDs to prevent duplicate submissions. SQLite fallback tables use a unique
constraint for the same invariant. Status changes create entries in the
existing `notifications` collection/table; the module does not add a separate
inbox. Private scholarship antecedents are stored in the configured Firebase
Storage bucket, not in Firestore. The application stores only the object path
and original filename. Downloads require the applicant or an administrator and
use a short-lived signed URL.

Configure `FIREBASE_STORAGE_BUCKET` with the bucket name and keep client-side
Storage rules restrictive; the server's service account is the only uploader.
Allowed antecedent extensions are PDF, JPG, PNG and WEBP, capped at 8 MiB and
checked against their file signatures. No files are accepted for mentorship
requests.

### Planes pagados de mentoría

Los planes se cobran en CLP: diagnóstico ($25.000 pago único), trimestral
($40.000 por mes durante 3 meses) y semestral ($50.000 por mes durante 6
meses). Los checkouts y accesos confirmados se guardan en las colecciones
Firestore `mentorship_checkouts` y `mentorship_entitlements`; el respaldo SQLite
usa tablas con los mismos nombres. Un retorno del navegador no activa el acceso
por sí solo: el servidor verifica directamente con Mercado Pago el estado,
referencia externa, moneda e importe antes de activar la mentoría.
Los checkouts aprobados conservan proveedor, monto total contratado y fechas de
creación/aprobación. El perfil permite agendar sesiones y guardar enlaces HTTPS
de Google Meet o Zoom en `mentorship_sessions`; el usuario puede marcar como
realizadas las sesiones cuya fecha ya pasó. El panel del administrador resume
checkouts aprobados por fecha de creación local (Chile), usa el total del plan
en CLP y desglosa las ventas por plan. Las contrataciones de prueba aparecen
identificadas como `Prueba local` y no representan cobros reales.

Configura estas variables en el servidor antes de habilitar los pagos:

- `MERCADOPAGO_ACCESS_TOKEN`: token privado de la aplicación de Mercado Pago.
- `MERCADOPAGO_PUBLIC_BASE_URL`: URL HTTPS pública de esta aplicación, sin ruta
  final; por ejemplo `https://www.ejemplo.cl`.
- `MERCADOPAGO_WEBHOOK_SECRET`: clave secreta de firma de las notificaciones.
- `MERCADOPAGO_WEBHOOK_URL`: URL HTTPS del endpoint
  `/mentorship/checkout/webhook`, en el mismo dominio público de la aplicación,
  configurada en Mercado Pago.

El checkout permanece deshabilitado hasta que se configuren el token, la URL
pública HTTPS y el webhook con su secreto. Las notificaciones con firma inválida
se rechazan. Configura primero las credenciales de prueba y valida pagos,
suscripciones, cancelaciones y notificaciones en un ambiente accesible por HTTPS
antes de habilitar producción.

## Recuperación de contraseña por correo

Las rutas aditivas `/forgot-password` y `/reset-password` envían y validan un
código de seis dígitos. El código se guarda como HMAC, vence en 10 minutos,
admite hasta cinco intentos y se consume una sola vez. La base principal usa la
colección Firestore `password_reset_codes`; el modo SQLite crea su tabla solo
cuando se solicita la recuperación. El correo se envía por SMTP con TLS.

Configura en el entorno del servidor:

- `MAIL_SERVER` y `MAIL_DEFAULT_SENDER` (obligatorias).
- `MAIL_PORT` (opcional; predeterminado `587`).
- `MAIL_USE_TLS` (opcional; predeterminado `true` para STARTTLS).
- `MAIL_USE_SSL` (opcional; para TLS implícito, por ejemplo puerto `465`;
  desactiva `MAIL_USE_TLS` si lo defines explícitamente como `true`).
- `MAIL_USERNAME` y `MAIL_PASSWORD` (opcionales, pero deben definirse juntas).

La app no guarda estas variables en `.env` ni en archivos de configuración.
Sin `MAIL_SERVER` o `MAIL_DEFAULT_SENDER`, el endpoint informa que falta la
configuración y no envía códigos.

Las rutas POST de la aplicación requieren un token CSRF en el formulario (o el
header `X-CSRF-Token` para clientes programáticos); el webhook de Mercado Pago
se valida por su firma. El login limita a diez fallos por combinación de correo
y dirección cliente durante 15 minutos. Ese limitador es local al proceso; un
despliegue con múltiples workers/instancias debe migrarlo a un almacenamiento
compartido antes de depender de él como control distribuido. Las cookies son
HttpOnly, SameSite=Lax y Secure en producción, con una duración de sesión de
12 horas.

## Firebase Authentication rollout

Flask's existing Werkzeug password hashes are retained. The default
`FIREBASE_AUTH_MODE=legacy` does not change current login behavior. Progressive
migration is opt-in and must be tested against a staging Firebase project:

1. Back up Cloud Firestore and SQLite, and inventory user document IDs, roles,
   emails and existing Firebase Auth identities. Do not export plaintext
   passwords.
2. Resolve existing Firebase Auth email/UID conflicts and confirm each legacy
   user document ID is a valid Firebase Auth UID. Conflicts are not linked
   automatically.
3. Enable Email/Password in Firebase Authentication and configure
   `FIREBASE_WEB_API_KEY`; configure the Storage bucket separately.
4. Set `FIREBASE_AUTH_MODE=progressive` in staging. After a successful legacy
   password check, the server creates or verifies a Firebase Auth identity
   using the existing user document ID as its UID, verifies an ID token, then
   records `users.auth_uid` and `auth_migration_status`. User profile and role
   documents are not recreated or deleted.
5. Keep the existing Werkzeug hash during the transition. A verified Firebase
   password change updates both credential stores; switching back to
   `legacy` therefore remains a rollback option. Only plan hash removal after
   a separately approved, measured cutover.
6. Configure a stable `FLASK_SECRET_KEY`; production startup fails without it.
   `serviceAccountKey.json` and local `.env` files are excluded from Git.
   SQLite-only installations can bootstrap an administrator with
   `BOOTSTRAP_ADMIN_EMAIL` and `BOOTSTRAP_ADMIN_PASSWORD` only when the user
   table is empty; no default demonstration credential is created. Existing
   SQLite accounts are preserved, so review and rotate any bootstrap account
   already present before enabling that local fallback.

The server verifies Firebase ID tokens after password sign-in; Flask sessions
continue to carry the application role, refreshed from the authoritative user
profile. The Firebase Auth rollout was not activated or tested against a live
project as part of this code change.

## Verification status

The HTTP response header `X-Response-Time-ms` measures server processing and
logs slow requests at 3000 ms. It does not measure browser rendering, network
download, uptime, or production Firestore latency. The <3-second KPI,
availability objective, Lighthouse results and ISO/IEC 25010 assessment remain
unverified until measured in the deployment environment. Focused offline
opportunity-flow tests are in `tests/test_opportunities.py`.

The `forum_comments` Firestore collection and
`club_discussion_comments` SQLite table store post/activity conversations with
`parent_id` threading. Only accepted club members may comment or reply. Workers
assigned to the club and administrators can hide or restore comments.

Firestore deployments may need composite indexes for the equality-filtered
queries used by discussions and participation metrics: `forum_comments`
(`subject_type`, `subject_id`, `club_id`), and `activity_attendance`
(`activity_id`, `status`) plus (`activity_id`, `user_id`). Create the indexes
requested by Firestore if the project does not already have them.

## Rendimiento HTTP

Las respuestas Flask incluyen `X-Response-Time-ms`, que mide el procesamiento
del servidor, y el registro de la aplicación advierte cuando una ruta supera
los 3000 ms. Esta medición no incluye descarga de recursos ni renderizado del
navegador; la latencia total debe verificarse también desde el cliente y en el
entorno de producción. Los registros de un alta lenta separan búsqueda de
correo, hash de contraseña y persistencia, sin registrar datos personales. Las
lecturas relacionadas de usuarios, clubes y promociones se agrupan mediante
lecturas por lotes de Firestore para reducir los viajes secuenciales a la base
de datos.
