# config/settings/base.py
"""
Base settings for the J-ONE HOTEL & LODGE backend.

Everything environment-specific (secrets, hosts, databases, vendors) comes
from environment variables via python-decouple. See .env.example.
"""
import logging
import os
import re
from datetime import timedelta
from pathlib import Path
import dj_database_url

from botocore.config import Config as BotocoreConfig
from corsheaders.defaults import default_headers
from decouple import Csv, config

BASE_DIR = Path(__file__).resolve().parent.parent.parent

# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------
SECRET_KEY = config("DJANGO_SECRET_KEY", default="django-insecure-dev-only-change-me")
DEBUG = config("DJANGO_DEBUG", default=False, cast=bool)
ALLOWED_HOSTS = config("DJANGO_ALLOWED_HOSTS", default="localhost,127.0.0.1", cast=Csv())

DJANGO_APPS = [
    # Restricted admin site (management roles only); see apps/accounts/admin_site.py.
    "apps.accounts.apps.JOneAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS = [
    "corsheaders",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
]

LOCAL_APPS = [
    "apps.core",
    "apps.accounts",
    "apps.portal",
    "apps.hotel",
    "apps.rooms",
    "apps.offers",
    "apps.gallery",
    "apps.tv_rooms_gallery",
    "apps.bookings",
    "apps.stays",
    "apps.payments",
    "apps.finance",
    "apps.pos",
    "apps.guest_services",
    "apps.housekeeping",
    "apps.maintenance",
    "apps.inventory",
    "apps.staff_operations",
    "apps.enquiries",
    "apps.notifications",
    "apps.reports",
    "apps.audit",
    "apps.reviews",
    "apps.events",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "apps.core.request_middleware.RequestContextMiddleware",
    "apps.core.request_middleware.ApiVersionHeaderMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

# ---------------------------------------------------------------------------
# API revision echo
# ---------------------------------------------------------------------------
# Set this on every release (e.g. the git SHA or a date stamp). It is returned
# as X-API-Revision so the independently deployed dashboard can detect that it
# is talking to an API image older than the one it was built against, instead
# of silently rendering an empty list. Informational only — never used for
# authorisation.
API_REVISION = config("API_REVISION", default="")

# The backend is a pure JSON API; Django templates are only used by the
# Django admin fallback UI and drf-spectacular's Swagger UI page.
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# ---------------------------------------------------------------------------
# Database (DATABASE_URL takes priority; legacy settings remain supported)
# ---------------------------------------------------------------------------

def configure_mysql_options(options: dict, *, force_tls: bool = False) -> dict:
    """Enforce utf8mb4, strict SQL mode, and mysqlclient-compatible TLS options."""
    options.setdefault("charset", "utf8mb4")
    options.setdefault("init_command", "SET sql_mode='STRICT_TRANS_TABLES'")
    # Bounded connection/handshake behaviour. Without these, a database that
    # accepts a TCP connection but never completes the MySQL handshake (pool
    # exhausted, host unreachable, failover in progress) parks a gunicorn
    # worker on the socket until the proxy times out — the browser sees a 502
    # or a hung page instead of a fast, honest 503. They are read/write
    # timeouts, not query retries: nothing is ever re-executed automatically,
    # so a slow financial write can never be applied twice.
    for key, env_default in (
        ("connect_timeout", "10"),
        ("read_timeout", "30"),
        ("write_timeout", "30"),
    ):
        if key in options:
            continue
        try:
            value = int(config(f"DB_{key.upper()}", default=env_default))
        except (TypeError, ValueError):
            value = int(env_default)
        if value > 0:
            options[key] = value
    # Managed providers such as Northflank emit `?ssl-mode=REQUIRED` (hyphen) or
    # `mysqls://...`, whereas mysqlclient 2.2+ expects `ssl_mode` (underscore).
    if "ssl-mode" in options:
        ssl_mode_val = options.pop("ssl-mode")
        options.setdefault("ssl_mode", ssl_mode_val)
    env_ssl_mode = config("DB_SSL_MODE", default="").strip()
    if env_ssl_mode:
        options["ssl_mode"] = env_ssl_mode
    elif force_tls:
        options.setdefault("ssl_mode", "REQUIRED")
    env_ssl_ca = config("DB_SSL_CA", default="").strip()
    if env_ssl_ca:
        ssl_dict = dict(options.get("ssl") or {}) if isinstance(options.get("ssl"), dict) else {}
        ssl_dict.setdefault("ca", env_ssl_ca)
        options["ssl"] = ssl_dict
    return options


def parse_database_url_with_mysql_defaults(raw_url: str, *, conn_max_age: int) -> dict:
    cleaned = (raw_url or "").strip()
    force_tls = cleaned.startswith("mysqls://")
    normalized = "mysql://" + cleaned[len("mysqls://"):] if force_tls else cleaned
    parsed = dj_database_url.parse(
        normalized,
        conn_max_age=conn_max_age,
        conn_health_checks=True,
    )
    if "mysql" in parsed.get("ENGINE", ""):
        configure_mysql_options(parsed.setdefault("OPTIONS", {}), force_tls=force_tls)
    return parsed


DATABASE_URL = config("DATABASE_URL", default="").strip()

if DATABASE_URL:
    DATABASES = {
        "default": parse_database_url_with_mysql_defaults(DATABASE_URL, conn_max_age=60)
    }

else:
    # Local SQLite or legacy DB_* environment configuration.
    _DEFAULT_DB = {
        "ENGINE": config(
            "DB_ENGINE",
            default="django.db.backends.sqlite3",
        ),
        "NAME": config("DB_NAME", default=BASE_DIR / "db.sqlite3"),
        "USER": config("DB_USER", default=""),
        "PASSWORD": config("DB_PASSWORD", default=""),
        "HOST": config("DB_HOST", default=""),
        "PORT": config("DB_PORT", default=""),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }

    if "mysql" in _DEFAULT_DB["ENGINE"]:
        _DEFAULT_DB["OPTIONS"] = {
            "charset": "utf8mb4",
            "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
        }

    DATABASES = {"default": _DEFAULT_DB}

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=config("JWT_ACCESS_TOKEN_MINUTES", default=30, cast=int)),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=config("JWT_REFRESH_TOKEN_DAYS", default=7, cast=int)),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "SIGNING_KEY": config("JWT_SIGNING_KEY", default=None) or SECRET_KEY,
    "ALGORITHM": "HS256",
    "AUTH_HEADER_TYPES": ("Bearer",),
    "TOKEN_OBTAIN_SERIALIZER": "apps.accounts.serializers.JOneTokenObtainPairSerializer",
}

# ---------------------------------------------------------------------------
# Django REST Framework
# ---------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ("apps.core.renderers.JOneJSONRenderer",),
    "DEFAULT_PARSER_CLASSES": (
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.MultiPartParser",
    ),
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "apps.accounts.authentication.WorkstationJWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.AllowAny",),
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.StandardPagination",
    "EXCEPTION_HANDLER": "apps.core.exception_handler.jone_exception_handler",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "COERCE_DECIMAL_TO_STRING": True,
    "DEFAULT_THROTTLE_RATES": {
        # Sensitive-endpoint throttle scopes. Views opt in via throttle_scope.
        "login": "5/min",
        "register": "20/hour",
        "password_reset": "10/hour",
        "enquiry": "10/hour",
        "booking_create": "30/hour",
        "availability": "240/hour",
        "payment_init": "20/hour",
        # Emailed booking links: the exchange mints a session token, so it is
        # throttled like a login; the resend sends mail, so it is tighter.
        "booking_access_exchange": "30/hour",
        "booking_access_resend": "6/hour",
        "payment_verify": "60/hour",
        "paystack_webhook": "300/min",
        "review_verify": "20/hour",
        "review_submit": "5/hour",
        # Guest portal magic links are deliberately tighter than ordinary
        # public content: endpoint response stays non-enumerating while the
        # per-email service limit adds a second protection layer.
        "portal_access_request": "10/hour",
        "portal_access_consume": "20/hour",
        # Public bearer links are scoped to one room/table, but still need
        # conservative per-client request limits against QR-form abuse.
        "service_qr_context": "60/min",
        "service_qr_submit": "8/min",
    },
}

SPECTACULAR_SETTINGS = {
    "TITLE": "J-ONE HOTEL & LODGE API",
    "DESCRIPTION": (
        "REST API powering the J-ONE HOTEL & LODGE public website and staff "
        "hotel management dashboard. The frontend is an independently hosted "
        "HTML/CSS/Vanilla-JS application communicating with this API over JSON."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": r"/api/",
}

# ---------------------------------------------------------------------------
# Internationalisation / time
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
# The hotel operates in Nigeria; hotel-local "today" drives booking rules.
TIME_ZONE = "Africa/Lagos"
USE_I18N = True
USE_TZ = True
# Beat schedules use the hotel's business-day boundary, not a worker host's
# timezone or Celery's default UTC boundary.
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True

# ---------------------------------------------------------------------------
# Static & media files
# ---------------------------------------------------------------------------

STATIC_URL = "/static/"
STATIC_ROOT = Path(config("STATIC_ROOT", default=str(BASE_DIR / "staticfiles")))
STATICFILES_DIRS = [
    BASE_DIR / "static",
]


# ============================================
# BACKBLAZE B2 / S3 COMPATIBLE STORAGE
# ============================================

B2_S3_BACKEND = "storages.backends.s3boto3.S3Boto3Storage"
DEFAULT_B2_ENDPOINT = "https://s3.us-east-005.backblazeb2.com"
DEFAULT_B2_REGION = "us-east-005"


def b2_region_from_endpoint(endpoint):
    """``https://s3.us-west-004.backblazeb2.com`` -> ``us-west-004``.

    B2 signs every request against the region in the endpoint. Falling back to
    botocore's default (us-east-1) makes B2 answer ``403 SignatureDoesNotMatch``
    even when the keys are correct.
    """
    match = re.search(r"s3\.([^./]+)\.backblazeb2\.com", endpoint or "")
    return match.group(1) if match else ""


def configure_b2_media_storage(storages_map):
    """Point ``storages_map["default"]`` at Backblaze B2 when it is configured.

    Returns ``{"enabled": bool, "settings": {...}}`` — ``settings`` holds the
    ``AWS_*`` values django-storages reads, including the ``botocore`` client
    config that keeps B2 happy:

      * checksums are only calculated ``when_required`` — botocore >= 1.36
        otherwise sends ``x-amz-sdk-checksum-algorithm`` on every PutObject and
        B2 answers ``400 InvalidArgument``, which is exactly the failure that
        made uploads silently stop reaching the bucket;
      * ``s3v4`` signatures with virtual-host addressing, as B2 requires.

    When the credentials are absent the map is left untouched so local/dev
    environments keep whatever backend they were given.
    """
    key_id = os.environ.get("BACKBLAZE_KEY_ID", "").strip()
    app_key = os.environ.get("BACKBLAZE_APPLICATION_KEY", "").strip()
    bucket = os.environ.get("BACKBLAZE_BUCKET_NAME", "").strip()
    if not (key_id and app_key and bucket):
        return {"enabled": False, "settings": {}}

    endpoint = (os.environ.get("BACKBLAZE_ENDPOINT", "") or "").strip() or DEFAULT_B2_ENDPOINT
    # boto3 builds a malformed URL when the scheme is missing, and an http://
    # endpoint would send the application key in the clear — always https.
    if not re.match(r"^https?://", endpoint):
        endpoint = "https://" + endpoint
    endpoint = re.sub(r"^http://", "https://", endpoint)
    region = ((os.environ.get("BACKBLAZE_REGION", "") or "").strip()
              or b2_region_from_endpoint(endpoint) or DEFAULT_B2_REGION)

    # Backblaze B2 supports canned ACLs at the BUCKET level only, and an object
    # ACL must equal the bucket's. django-storages' default `public-read` header
    # therefore makes a private bucket answer `400 InvalidArgument: Unsupported
    # value for canned acl`, which is one of the two ways uploads silently
    # failed. `None` sends no ACL at all and lets every object inherit the
    # bucket, which is correct for both private and public buckets.
    # Operators on an explicitly public bucket may set BACKBLAZE_OBJECT_ACL=
    # public-read to keep the old header, but it is not required.
    object_acl = (os.environ.get("BACKBLAZE_OBJECT_ACL", "") or "").strip() or None

    settings_out = {
        "AWS_ACCESS_KEY_ID": key_id,
        "AWS_SECRET_ACCESS_KEY": app_key,
        "AWS_STORAGE_BUCKET_NAME": bucket,
        "AWS_S3_REGION_NAME": region,
        "AWS_S3_ENDPOINT_URL": endpoint,
        "AWS_S3_ADDRESSING_STYLE": "virtual",
        "AWS_S3_SIGNATURE_VERSION": "s3v4",
        "AWS_QUERYSTRING_AUTH": False,          # public media bucket — never sign URLs
        "AWS_DEFAULT_ACL": object_acl,
        "AWS_S3_FILE_OVERWRITE": True,
        "AWS_S3_OBJECT_PARAMETERS": {"CacheControl": "public, max-age=86400"},
        "AWS_S3_CLIENT_CONFIG": BotocoreConfig(
            signature_version="s3v4",
            s3={"addressing_style": "virtual"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    }
    # A Backblaze "friendly URL" / CDN host (e.g. media.example.com or
    # f004.backblazeb2.com). Without it every image URL points at the raw
    # bucket host — workable, but it bypasses the CDN and breaks when the
    # bucket is fronted by Cloudflare.
    custom_domain = (os.environ.get("MEDIA_CUSTOM_DOMAIN", "") or "").strip()
    if custom_domain:
        custom_domain = re.sub(r"^https?://", "", custom_domain).rstrip("/")
        if custom_domain:
            settings_out["AWS_S3_CUSTOM_DOMAIN"] = custom_domain
    storages_map.setdefault("default", {})["BACKEND"] = B2_S3_BACKEND
    return {"enabled": True, "settings": settings_out}


# Use S3Boto3Storage directly — same as your Gadgets Store
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

_B2_MEDIA = configure_b2_media_storage(STORAGES)
_B2_SETTINGS = _B2_MEDIA["settings"]

# B2 credentials (from environment variables)
AWS_ACCESS_KEY_ID = config("BACKBLAZE_KEY_ID", default="")
AWS_SECRET_ACCESS_KEY = config("BACKBLAZE_APPLICATION_KEY", default="")
AWS_STORAGE_BUCKET_NAME = config("BACKBLAZE_BUCKET_NAME", default="")
AWS_S3_REGION_NAME = _B2_SETTINGS.get("AWS_S3_REGION_NAME") or config(
    "BACKBLAZE_REGION", default=DEFAULT_B2_REGION
)
AWS_S3_ENDPOINT_URL = _B2_SETTINGS.get("AWS_S3_ENDPOINT_URL") or config(
    "BACKBLAZE_ENDPOINT", default=DEFAULT_B2_ENDPOINT
)

# CRITICAL B2 Settings
AWS_S3_ADDRESSING_STYLE = "virtual"
AWS_S3_SIGNATURE_VERSION = "s3v4"
AWS_QUERYSTRING_AUTH = False
# Inherit the bucket's ACL (B2 has no per-object ACLs). See
# configure_b2_media_storage() above — sending "public-read" to a private
# bucket is rejected outright by Backblaze.
AWS_DEFAULT_ACL = _B2_SETTINGS.get("AWS_DEFAULT_ACL")
AWS_S3_FILE_OVERWRITE = True
AWS_S3_CUSTOM_DOMAIN = _B2_SETTINGS.get("AWS_S3_CUSTOM_DOMAIN", "")
AWS_S3_OBJECT_PARAMETERS = _B2_SETTINGS.get(
    "AWS_S3_OBJECT_PARAMETERS", {"CacheControl": "public, max-age=86400"}
)
# The botocore client config computed above (falls back to the same safe
# defaults when B2 is not configured in this environment).
AWS_S3_CLIENT_CONFIG = _B2_SETTINGS.get("AWS_S3_CLIENT_CONFIG") or BotocoreConfig(
    signature_version="s3v4",
    s3={"addressing_style": "virtual"},
    request_checksum_calculation="when_required",
    response_checksum_validation="when_required",
)

# Media URL. A configured friendly/CDN domain wins; otherwise the bucket's own
# virtual-host endpoint is used. B2 serves these URLs publicly only when the
# bucket is public (the default this project expects for media).
MEDIA_URL = (
    f"https://{AWS_S3_CUSTOM_DOMAIN}/"
    if _B2_MEDIA["enabled"] and AWS_S3_CUSTOM_DOMAIN
    else (
        f"https://{AWS_STORAGE_BUCKET_NAME}.s3.{AWS_S3_REGION_NAME}.backblazeb2.com/"
        if _B2_MEDIA["enabled"] else "/media/"
    )
)
MEDIA_ROOT = Path(config("MEDIA_ROOT", default=str(BASE_DIR / "media")))

# ---------------------------------------------------------------------------
# CORS (development allows everything; production must list exact origins)
# ---------------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = config("CORS_ALLOWED_ORIGINS", default="", cast=Csv())
CSRF_TRUSTED_ORIGINS = config("CSRF_TRUSTED_ORIGINS", default="", cast=Csv())
# Enabled so the Guest Portal's HttpOnly, SameSite=Lax, Secure cookie scoped to
# /api/portal/ is accepted and sent across same-site subdomains
# (https://jonehotels.com -> https://api.jonehotels.com). Production pairs this
# strictly with CORS_ALLOW_ALL_ORIGINS = False and an exact CORS_ALLOWED_ORIGINS
# allowlist — wildcard origins are refused at startup.
CORS_ALLOW_CREDENTIALS = config("CORS_ALLOW_CREDENTIALS", default=True, cast=bool)
CORS_EXPOSE_HEADERS = ["X-Request-ID"]
# Custom request headers the independently hosted frontend sends. Keeping this
# list explicit (instead of CORS_ALLOW_ALL_HEADERS) matters: a browser rejects
# the ENTIRE request when a sent header is not allowed by the preflight —
# losing any of these silently breaks the matching feature cross-origin:
#   x-guest-access-token          legacy booking-scoped self-service access
#   x-cancellation-access-token   cancellation status lookup (Contact flow)
#   x-portal-session              verified-email portal session (non-browser clients)
#   x-portal-request              CSRF marker for cookie-authenticated portal writes
#   idempotency-key               safe booking-creation retries
CORS_ALLOW_HEADERS = (
    *default_headers,
    "x-guest-access-token",
    "x-cancellation-access-token",
    "x-portal-session",
    "x-portal-request",
    "x-service-qr-token",
    "idempotency-key",
    "x-jone-terminal",
    "x-jone-desktop-key",
    "x-jone-device-token",
    "x-jone-department",
    "x-request-id",
)

# ---------------------------------------------------------------------------
# Client address behind the platform proxy
# ---------------------------------------------------------------------------
# A managed host (Render, Fly, Heroku, Railway, nginx/gunicorn) terminates the
# connection itself, so Django's REMOTE_ADDR is the PROXY's address. The real
# client address then only exists in X-Forwarded-For, which any client can
# forge — so it is read only when the connection arrived from one of these
# trusted proxy networks. See apps/core/client_ip.py.
#
# The default (private + shared + loopback ranges) is correct for the hosts
# above and cannot be abused from outside: a public client cannot make its
# connection appear to come from 10.0.0.0/8. A deployment whose proxy uses
# PUBLIC addresses must list them here, or every client will look like the
# proxy.
#
# 100.64.0.0/10 (RFC 6598, carrier-grade NAT) is included because Railway —
# the host this project deploys to — reaches the container from that range.
# Without it, REMOTE_ADDR is the platform's own proxy and the address it
# reports changes on every request, so no desk address could ever be
# registered. Keep this list in sync with apps/core/client_ip.py.
TRUSTED_PROXY_CIDRS = config(
    "TRUSTED_PROXY_CIDRS",
    default="127.0.0.0/8,10.0.0.0/8,100.64.0.0/10,172.16.0.0/12,192.168.0.0/16,::1/128,fc00::/7,fe80::/10",
    cast=Csv(),
)

# Opt-in: also trust the published Cloudflare edge ranges (cloudflare.com/ips-v4
# and /ips-v6) when deciding whether a forwarding header may be believed.
#
# Needed when Cloudflare sits in front of a platform whose ingress reaches the
# container from a PUBLIC address (this project: Cloudflare -> Northflank). The
# private-range defaults above can never match such a peer, so the edge headers
# are ignored, REMOTE_ADDR is the ingress address, and no desk or workstation
# address can ever be enrolled or matched.
#
# OFF by default, deliberately: trusting a public proxy range is a statement
# about how the deployment is actually wired. Turn it on only when every request
# really does arrive through Cloudflare - otherwise a caller who can reach the
# container directly could nominate its own address. Run
# `python manage.py client_ip_check --simulate` to see what the server resolves
# before and after flipping it, and see
# docs/NORTHFLANK_CLOUDFLARE_NAMECHEAP_DEPLOYMENT.md for the recipe.
TRUST_PROXY_HEADERS_FROM_CLOUDFLARE = config(
    "TRUST_PROXY_HEADERS_FROM_CLOUDFLARE", default=False, cast=bool
)

# Single-value headers the deployment's edge rewrites with the client it saw.
# Read ONLY when the connection arrived from a TRUSTED_PROXY_CIDRS address, and
# preferred over X-Forwarded-For because a chain cannot be trusted from the
# left: Render/Cloudflare append to whatever the client sent, so on that host
# the leftmost entry is client-controlled and the entries behind the real
# client are Cloudflare edge addresses (a different one per request). The
# defaults are the two Cloudflare-written headers, which a client cannot
# override. A deployment with its own front end names its header here instead
# (e.g. "x-real-ip" behind nginx with proxy_set_header X-Real-IP $remote_addr).
# An empty value disables the preference and falls back to the forwarding chain.
#
# ``x-real-ip`` is included because Railway's edge OVERWRITES it with the client
# it saw (their documented contract), and because an nginx front end sets it
# with ``proxy_set_header X-Real-IP $remote_addr``. Only list headers your edge
# rewrites: a proxy that forwards a client-supplied value unchanged would let a
# caller nominate its own address, so drop that header from the list there.
TRUSTED_CLIENT_IP_HEADERS = config(
    "TRUSTED_CLIENT_IP_HEADERS",
    default="true-client-ip,cf-connecting-ip,x-real-ip",
    cast=Csv(),
)

# ---------------------------------------------------------------------------
# Application configuration
# ---------------------------------------------------------------------------
FRONTEND_URL = config("FRONTEND_URL", default="http://localhost:8080").rstrip("/")
# An independently hosted guest portal may override this public origin. It
# falls back to FRONTEND_URL for same-origin/public-site deployments.
PORTAL_FRONTEND_URL = (config("PORTAL_FRONTEND_URL", default="") or FRONTEND_URL).rstrip("/")
# Printed service QR links are public frontend URLs; never point them at the API
# origin unless the frontend is actually served there.
SERVICE_QR_FRONTEND_URL = (config("SERVICE_QR_FRONTEND_URL", default="") or FRONTEND_URL).rstrip("/")
# Validity of a printed service QR token. Expired or revoked tokens fail closed
# with a distinct, guest-safe response; staff reissue with rotate.
SERVICE_QR_REQUIRE_HTTPS = config("SERVICE_QR_REQUIRE_HTTPS", default=False, cast=bool)
SERVICE_QR_LINK_TTL_HOURS = min(max(config("SERVICE_QR_LINK_TTL_HOURS", default=720, cast=int), 1), 8760)
PAYMENT_CALLBACK_URL = (
    config("PAYMENT_CALLBACK_URL", default="") or f"{FRONTEND_URL}/payment-verify.html"
)
# Portal access begins with a one-use email link (no elapsed-time expiry while the
# guest is in house) and an opaque session kept in an HttpOnly, SameSite=Lax cookie.
PORTAL_CHALLENGE_MINUTES = config("PORTAL_CHALLENGE_MINUTES", default=15, cast=int)
# Portal session lifetime: a sliding idle timeout (returning guests stay signed in
# while eligible) bounded by an absolute cap. Eligibility is re-checked on every
# request, so checkout ends access regardless of these values.
PORTAL_SESSION_IDLE_HOURS = config("PORTAL_SESSION_IDLE_HOURS", default=168, cast=int)
PORTAL_SESSION_MAX_HOURS = config("PORTAL_SESSION_MAX_HOURS", default=720, cast=int)
# HttpOnly portal session cookie. Secure by default outside DEBUG (HTTPS only).
PORTAL_COOKIE_SECURE = config("PORTAL_COOKIE_SECURE", default=not DEBUG, cast=bool)
# Minimum gap between staff resends of the automatic portal invitation.
# Service categories a guest may request in the portal (comma-separated values from
# ServiceRequest.Category). Empty means all categories.
PORTAL_ENABLED_SERVICE_CATEGORIES = [v.strip().upper() for v in config("PORTAL_ENABLED_SERVICE_CATEGORIES", default="").split(",") if v.strip()]
PORTAL_INVITATION_RESEND_COOLDOWN_MINUTES = config("PORTAL_INVITATION_RESEND_COOLDOWN_MINUTES", default=5, cast=int)
# Facial verification for staff attendance. Enforcement is opt-in until the desk
# capture UI is deployed; when a probe is sent it is always verified.
STAFF_FACE_VERIFICATION_REQUIRED = config("STAFF_FACE_VERIFICATION_REQUIRED", default=False, cast=bool)
# Enable only after staff enrollment, hardware and fallback have been tested.
# The generic switch accepts an enabled face or fingerprint; the fingerprint-
# specific switch is stricter and cannot be satisfied by a face probe.
STAFF_BIOMETRIC_VERIFICATION_REQUIRED = config("STAFF_BIOMETRIC_VERIFICATION_REQUIRED", default=False, cast=bool)
STAFF_FINGERPRINT_VERIFICATION_REQUIRED = config("STAFF_FINGERPRINT_VERIFICATION_REQUIRED", default=False, cast=bool)
FACE_MATCH_MAX_DISTANCE = config("FACE_MATCH_MAX_DISTANCE", default=0.5, cast=float)
FACE_DUPLICATE_MAX_DISTANCE = config("FACE_DUPLICATE_MAX_DISTANCE", default=0.42, cast=float)
FACE_TEMPLATE_RETENTION_DAYS = config("FACE_TEMPLATE_RETENTION_DAYS", default=365, cast=int)
FACE_ATTEMPT_RETENTION_DAYS = config("FACE_ATTEMPT_RETENTION_DAYS", default=365, cast=int)
# The browser flow always answers a one-time motion challenge. Empty keeps
# the safe automatic policy: liveness is mandatory whenever facial verification
# is enabled for staff (AttendanceSettings.enable_face) or globally required.
# Set true/false only to override that policy explicitly.
FACE_LIVENESS_REQUIRED = config("FACE_LIVENESS_REQUIRED", default="")
FACE_LIVENESS_CHALLENGE_TTL_SECONDS = config("FACE_LIVENESS_CHALLENGE_TTL_SECONDS", default=180, cast=int)
# Server-side facial presentation-attack detection and SFace identity matching.
# The browser's motion challenge is necessary but not sufficient: OpenCV
# YuNet + MiniFASNetV2 + SFace inspect a short in-memory JPEG sequence on the
# server. Frames are never persisted. Legacy face-api templates keep their
# original matcher so existing enrollments do not silently change meaning.
FACE_PAD_REQUIRED = config("FACE_PAD_REQUIRED", default=True, cast=bool)
FACE_PAD_MIN_SCORE = config("FACE_PAD_MIN_SCORE", default=0.60, cast=float)
FACE_PAD_FRAME_FLOOR = config("FACE_PAD_FRAME_FLOOR", default=0.35, cast=float)
FACE_PAD_MIN_FRAMES = config("FACE_PAD_MIN_FRAMES", default=3, cast=int)
FACE_PAD_MAX_FRAMES = config("FACE_PAD_MAX_FRAMES", default=8, cast=int)
FACE_PAD_MAX_FRAME_BYTES = config("FACE_PAD_MAX_FRAME_BYTES", default=1200000, cast=int)
FACE_PAD_MAX_FRAME_EDGE = config("FACE_PAD_MAX_FRAME_EDGE", default=960, cast=int)
FACE_PAD_MAX_FRAME_PIXELS = config("FACE_PAD_MAX_FRAME_PIXELS", default=1500000, cast=int)
FACE_PAD_FRAME_IDENTITY_MIN_COSINE = config("FACE_PAD_FRAME_IDENTITY_MIN_COSINE", default=0.30, cast=float)
FACE_SFACE_MAX_DISTANCE = config("FACE_SFACE_MAX_DISTANCE", default=1.128, cast=float)
FACE_SFACE_DUPLICATE_MAX_DISTANCE = config("FACE_SFACE_DUPLICATE_MAX_DISTANCE", default=1.05, cast=float)
FACE_BIOMETRIC_MODEL_DIR = config("FACE_BIOMETRIC_MODEL_DIR", default="")
PORTAL_SESSION_TOUCH_MINUTES = config("PORTAL_SESSION_TOUCH_MINUTES", default=15, cast=int)
PORTAL_CHALLENGES_PER_EMAIL_PER_HOUR = config("PORTAL_CHALLENGES_PER_EMAIL_PER_HOUR", default=5, cast=int)

PAYSTACK_SECRET_KEY = config("PAYSTACK_SECRET_KEY", default="")
PAYSTACK_PUBLIC_KEY = config("PAYSTACK_PUBLIC_KEY", default="")
# Webhook signature validation uses the secret key per Paystack documentation.

MAX_UPLOAD_MB = config("MAX_UPLOAD_MB", default=5, cast=int)
# Receipts and invoices are often multi-page scans; they get a larger ceiling
# than gallery images (the server still validates the real content).
MAX_DOCUMENT_UPLOAD_MB = config("MAX_DOCUMENT_UPLOAD_MB", default=10, cast=int)

# --- TV rooms gallery private storage ---------------------------------------
# The TV gallery keeps originals OUT of the public media root (MEDIA_ROOT is
# served at /media/ and through the B2/CDN domain, and an uploaded video must
# not be world-readable until it has been transcoded and verified). That means
# it needs its own directory, and — critically — that directory must exist.
#
# This setting is why gallery uploads used to fail with HTTP 400
# "Validation failed.": ``apps/tv_rooms_gallery/storage.py`` demanded an
# absolute ``TV_GALLERY_STORAGE_ROOT`` that was NEVER set by the Dockerfile,
# docker-cmd.sh, compose.yaml or these settings, so every upload raised
# ``ImproperlyConfigured`` before the file was written. The value is now
# resolved (and created) here, from the environment when provided.
def _default_tv_gallery_root(media_root: Path) -> Path:
    """Private gallery directory used when TV_GALLERY_STORAGE_ROOT is not set.

    Preference order:
      1. a private sibling of MEDIA_ROOT, when media lives on its own volume
         (a host-mounted /data/media gives /data/gallery-private), or
      2. ``<project>/private/tv-gallery`` — outside MEDIA_ROOT and STATIC_ROOT,
         which is what matters: nothing in that tree is served publicly.
    The directory is created on demand by apps/tv_rooms_gallery/storage.py.
    """
    media = Path(media_root)
    try:
        media.resolve().relative_to(BASE_DIR.resolve())
    except ValueError:
        return media.parent / "gallery-private"
    return Path(BASE_DIR) / "private" / "tv-gallery"


TV_GALLERY_STORAGE_ROOT = config(
    "TV_GALLERY_STORAGE_ROOT",
    default=str(_default_tv_gallery_root(config("MEDIA_ROOT", default=str(BASE_DIR / "media")))),
)
# Where TV gallery bytes DURABLY live (2026-11-22 Rooms Gallery persistence
# repair). The directory above is the private staging/cache/scratch layer;
# "auto" keeps it as the durable home when it sits on a mounted, persistent
# volume (compose volumes, host volumes) and otherwise uses the configured
# private object store (TV_GALLERY_BUCKET_NAME, falling back to the BACKBLAZE_*
# credentials) so uploads survive deploys on container hosts without a volume.
# "fs" and "object" force one backend explicitly. See
# apps/tv_rooms_gallery/storage.py and backend/docs/TV_GALLERY_STORAGE.md.
TV_GALLERY_STORAGE_BACKEND = config("TV_GALLERY_STORAGE_BACKEND", default="auto").strip().lower()
# Hard ceiling for one gallery upload, independent of the per-gallery setting in
# the database (GallerySettings.max_upload_mb). 128 MB is the configured
# business limit; the clamp below only stops an administrator from accidentally
# raising it beyond what the platform accepts.
TV_GALLERY_MAX_UPLOAD_MB = config("TV_GALLERY_MAX_UPLOAD_MB", default=128, cast=int)
# Largest image (pixels) accepted for thumbnail/display generation. Modern phone
# cameras legitimately produce 48 MP / 64 MP / 108 MP stills; the previous
# 32 MP ceiling rejected them as "unsupported".
TV_GALLERY_MAX_IMAGE_PIXELS = config("TV_GALLERY_MAX_IMAGE_PIXELS", default=200_000_000, cast=int)
# Largest image file accepted for re-encoding. Bounded by the upload ceiling.
TV_GALLERY_MAX_IMAGE_BYTES = config(
    "TV_GALLERY_MAX_IMAGE_BYTES", default=TV_GALLERY_MAX_UPLOAD_MB * 1024 * 1024, cast=int
)

# --- Email -----------------------------------------------------------------
EMAIL_HOST = config("EMAIL_HOST", default="")
EMAIL_PORT = config("EMAIL_PORT", default=587, cast=int)
# TLS (STARTTLS, port 587) and SSL (implicit TLS, port 465) are mutually
# exclusive — enabling both makes Django raise at send time. Default to TLS and
# force SSL off whenever TLS is on so a misconfigured env can never enable both.
EMAIL_USE_TLS = config("EMAIL_USE_TLS", default=True, cast=bool)
EMAIL_USE_SSL = config("EMAIL_USE_SSL", default=False, cast=bool)
if EMAIL_USE_TLS and EMAIL_USE_SSL:
    # Contradictory: prefer the port's convention, else fall back to TLS.
    if EMAIL_PORT == 465:
        EMAIL_USE_TLS = False
    else:
        EMAIL_USE_SSL = False
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD", default="")
# Connection timeout so a stuck provider request fails fast. Email delivery is
# SYNCHRONOUS (it runs inside the originating HTTP request), so this MUST stay
# comfortably below the gunicorn request timeout (60s in production): a 60s
# email timeout would let one slow provider call get the whole web worker
# killed mid-request, losing the API response and stranding the EmailLog in
# SENDING. 20s is ample for any provider's HTTPS API.
EMAIL_TIMEOUT = config("EMAIL_TIMEOUT", default=20, cast=int)
# --- Transactional email provider ------------------------------------------

# smtp/django/console | brevo | sendgrid | mailgun | postmark | resend.
# Empty selects an API provider when a key is present, else Django's backend.
EMAIL_PROVIDER = config("EMAIL_PROVIDER", default="").strip().lower()
EMAIL_API_KEY = config("EMAIL_API_KEY", default="")
# Legacy name, still honoured so existing deployments keep working.
BREVO_API_KEY = config("BREVO_API_KEY", default="")
# Mailgun needs the sending domain; regions override the base URL.
EMAIL_API_DOMAIN = config("EMAIL_API_DOMAIN", default="")
EMAIL_API_BASE_URL = config("EMAIL_API_BASE_URL", default="")
EMAIL_API_STREAM = config("EMAIL_API_STREAM", default="outbound")
# Absolute HTTPS logo for providers that cannot deliver inline cid: images.
EMAIL_LOGO_URL = config("EMAIL_LOGO_URL", default="")

# ---------------------------------------------------------------------------
# Maker-checker policy switch (see apps/core/approvals.py).
#
# The hotel's approval architecture requires a different person to authorise a
# controlled transaction. With a single owner/administrator on payroll that rule
# can make the business unable to operate, so the administrator alone may
# authorise their own transaction. Set this to False to require two distinct
# people for EVERY controlled approval, including the administrator. The
# exemption never skips validation, never posts twice and is always recorded as
# ADMIN_OVERRIDE audit evidence on the workflow itself.
# ---------------------------------------------------------------------------
ALLOW_ADMIN_APPROVAL_OVERRIDE = config("ALLOW_ADMIN_APPROVAL_OVERRIDE", default=True, cast=bool)
DEFAULT_FROM_EMAIL = config("DEFAULT_FROM_EMAIL", default="J-one hotel & lodge <support@jonehotels.com>")

# address and every provider rejects the sender.
if (len(DEFAULT_FROM_EMAIL) >= 2 and DEFAULT_FROM_EMAIL[0] == DEFAULT_FROM_EMAIL[-1]
        and DEFAULT_FROM_EMAIL[0] in ("'", '"')):
    DEFAULT_FROM_EMAIL = DEFAULT_FROM_EMAIL[1:-1].strip()
SERVER_EMAIL = DEFAULT_FROM_EMAIL
# Comma-separated operational inbox(es) for cancellation/enquiry alerts.
HOTEL_NOTIFICATION_EMAILS = config("HOTEL_NOTIFICATION_EMAILS", default="", cast=Csv())
EMAIL_BACKEND = config(
    "EMAIL_BACKEND",
    default="django.core.mail.backends.smtp.EmailBackend",
)

# --- Celery / cache --------------------------------------------------------


def _normalize_redis_url(raw_url: str) -> str:
    """Ensure managed TLS Redis URLs (rediss://) satisfy Celery 5.x SSL checks.

    Managed providers such as Northflank expose TLS Redis connection strings in
    the form ``rediss://user:password@host:6379`` without a query string.
    Celery 5's Redis result backend raises ``ValueError`` unless ``ssl_cert_reqs``
    is present on ``rediss://`` URLs, so default to strict certificate
    verification (``required``) whenever the caller did not specify one.
    """
    cleaned = (raw_url or "").strip()
    if cleaned.startswith("rediss://") and "ssl_cert_reqs=" not in cleaned:
        sep = "&" if "?" in cleaned else "?"
        cert_reqs = config("REDIS_SSL_CERT_REQS", default="required").strip() or "required"
        return f"{cleaned}{sep}ssl_cert_reqs={cert_reqs}"
    return cleaned


REDIS_URL = _normalize_redis_url(config("REDIS_URL", default="redis://127.0.0.1:6379/0"))
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = USE_TZ
CELERY_BROKER_CONNECTION_TIMEOUT = config("CELERY_BROKER_CONNECTION_TIMEOUT", default=5, cast=int)
CELERY_BEAT_SCHEDULE_FILENAME = config(
    "CELERY_BEAT_SCHEDULE_FILENAME",
    default="/tmp/celerybeat-schedule",
)
CELERY_TASK_ALWAYS_EAGER = config("CELERY_TASK_ALWAYS_EAGER", default=False, cast=bool)

CELERY_TASK_EAGER_PROPAGATES = config("CELERY_TASK_EAGER_PROPAGATES", default=False, cast=bool)

CELERY_TASK_STORE_EAGER_RESULT = False
# A task is only acknowledged after it returns — a worker crash mid-delivery
# re-queues the job rather than losing it.
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_TASK_TIME_LIMIT = 120
CELERY_TASK_SOFT_TIME_LIMIT = 90

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "jone-cache",
    }
}

# ---------------------------------------------------------------------------
# Logging — structured, leveled, and never contains credentials
# ---------------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        # Full tracebacks are preserved, but a provider payload or a token in
        # an exception message must never become a credential in the log sink.
        "redact_secrets": {
            "()": "apps.core.log_redaction.SecretRedactingFilter",
        },
    },
    "formatters": {
        "standard": {
            "format": "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
            "filters": ["redact_secrets"],
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "apps": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "paystack": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}