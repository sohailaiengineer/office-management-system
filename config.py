import logging
import os
import ssl
from datetime import timedelta
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse
from dotenv import load_dotenv
from sqlalchemy.pool import NullPool
import pymysql

logger = logging.getLogger(__name__)

# Enable PyMySQL as universal pure-python MySQLdb dialect
try:
    pymysql.install_as_MySQLdb()
except Exception:
    pass

_IS_VERCEL = bool(os.environ.get('VERCEL'))

if not _IS_VERCEL:
    load_dotenv()

_LOCAL_FALLBACK_URI = 'mysql+pymysql://root:@localhost:3306/oms_db?charset=utf8mb4'


def _get_default_ca_path():
    """Returns a portable CA bundle path for TLS verification (TiDB Cloud, etc.)."""
    try:
        import certifi
        return certifi.where()
    except Exception:
        for candidate in (
            '/etc/ssl/certs/ca-certificates.crt',
            '/etc/pki/tls/certs/ca-bundle.crt',
            '/etc/ssl/cert.pem',
        ):
            if os.path.exists(candidate):
                return candidate
    return None


def _normalize_mysql_uri_and_ssl(raw_uri):
    """
    Normalizes a database URI for PyMySQL compatibility (including TiDB Cloud Starter).
    PyMySQL does NOT accept `ssl_mode` as a URL query argument; instead it
    requires `connect_args['ssl']`. This helper strips unsupported SSL query
    params and returns (clean_uri, connect_args).
    """
    connect_args = {}

    if raw_uri.startswith('mysql://'):
        raw_uri = raw_uri.replace('mysql://', 'mysql+pymysql://', 1)
    elif raw_uri.startswith('postgres://'):
        raw_uri = raw_uri.replace('postgres://', 'postgresql://', 1)

    parsed = urlparse(raw_uri)
    query_items = parse_qsl(parsed.query, keep_blank_values=True)
    clean_items = []
    ssl_mode = None
    ssl_ca = None

    for key, val in query_items:
        k_lower = key.lower()
        if k_lower in ('ssl_mode', 'ssl-mode', 'sslmode'):
            ssl_mode = val.upper()
        elif k_lower in ('ssl_ca', 'sslca'):
            ssl_ca = val
        elif k_lower in ('ssl_verify_identity', 'ssl-verify-identity'):
            if val.lower() in ('true', '1', 'yes'):
                ssl_mode = ssl_mode or 'VERIFY_IDENTITY'
        elif k_lower in ('ssl_verify_cert', 'ssl-verify-cert'):
            if val.lower() in ('true', '1', 'yes'):
                ssl_mode = ssl_mode or 'VERIFY_CA'
        else:
            clean_items.append((key, val))

    # Apply env-level SSL overrides if not already present in URL
    ssl_mode = ssl_mode or (os.environ.get('MYSQL_SSL_MODE') or os.environ.get('DB_SSL_MODE') or '').upper() or None
    ssl_ca = ssl_ca or os.environ.get('MYSQL_SSL_CA') or os.environ.get('DB_SSL_CA') or None

    hostname = (parsed.hostname or '').lower()
    is_tidb_cloud = hostname.endswith('.tidbcloud.com')

    if parsed.scheme.startswith('mysql'):
        connect_args['connect_timeout'] = int(os.environ.get('DB_CONNECT_TIMEOUT', 10))

        # Auto-require verified TLS for TiDB Cloud Starter/Serverless public endpoints
        if is_tidb_cloud and not ssl_mode and not ssl_ca:
            ssl_mode = 'VERIFY_IDENTITY'

        if ssl_ca:
            connect_args['ssl'] = {'ca': ssl_ca}
        elif ssl_mode in ('VERIFY_IDENTITY', 'VERIFY_CA', 'TRUE', 'REQUIRED', 'PREFERRED'):
            ca_file = _get_default_ca_path()
            if ssl_mode in ('VERIFY_IDENTITY', 'VERIFY_CA', 'TRUE') and ca_file:
                ctx = ssl.create_default_context(cafile=ca_file)
                if ssl_mode == 'VERIFY_CA':
                    ctx.check_hostname = False
                connect_args['ssl'] = ctx
            else:
                ctx = ssl.create_default_context()
                if ssl_mode in ('REQUIRED', 'PREFERRED'):
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                connect_args['ssl'] = ctx

        # Ensure utf8mb4 charset is present
        if not any(k.lower() == 'charset' for k, _ in clean_items):
            clean_items.append(('charset', 'utf8mb4'))

    clean_uri = urlunparse(parsed._replace(query=urlencode(clean_items)))
    return clean_uri, connect_args


def _resolve_raw_database_uri():
    """
    Returns (raw_uri, is_explicitly_configured).
    Does NOT silently fall back to localhost on Vercel/production.
    """
    # 1. Unified connection string (preferred for TiDB Cloud / Vercel)
    unified = (os.environ.get('DATABASE_URL') or os.environ.get('MYSQL_URL') or '').strip()
    if unified:
        if _IS_VERCEL and (urlparse(unified).hostname or '').lower() in ('localhost', '127.0.0.1', '::1'):
            logger.error("[CONFIG ERROR] DATABASE_URL points to localhost on Vercel serverless runtime.")
            return 'mysql+pymysql://unconfigured:unconfigured@127.0.0.1:0/unconfigured?charset=utf8mb4', False
        return unified, True

    # 2. Discrete connection parameters (e.g. TiDB, Aiven, Railway, AWS RDS)
    host = (os.environ.get('MYSQLHOST') or os.environ.get('DB_HOST') or '').strip()
    if host:
        user = quote_plus(os.environ.get('MYSQLUSER') or os.environ.get('DB_USER', 'root'))
        password = quote_plus(os.environ.get('MYSQLPASSWORD') or os.environ.get('DB_PASSWORD', ''))
        port = os.environ.get('MYSQLPORT') or os.environ.get('DB_PORT', '4000' if host.endswith('.tidbcloud.com') else '3306')
        database = os.environ.get('MYSQLDATABASE') or os.environ.get('DB_NAME', 'oms_db')
        return f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}?charset=utf8mb4", True

    # 3. Local development fallback only (never silently target localhost on Vercel)
    if _IS_VERCEL:
        logger.error(
            "[CONFIG ERROR] DATABASE_URL (or DB_HOST/DB_USER/DB_PASSWORD/DB_NAME) is not set in Vercel environment variables. "
            "Refusing to silently connect to localhost inside serverless runtime."
        )
        return 'mysql+pymysql://unconfigured:unconfigured@127.0.0.1:0/unconfigured?charset=utf8mb4', False

    return _LOCAL_FALLBACK_URI, True


def _build_engine_options(connect_args):
    if _IS_VERCEL:
        # On Vercel serverless, NullPool avoids exhausting TiDB/MySQL connection limits across ephemeral instances
        opts = {
            'poolclass': NullPool,
            'pool_pre_ping': True,
        }
    else:
        opts = {
            'pool_pre_ping': True,
            'pool_recycle': 280,  # TiDB Cloud Starter closes idle connections after ~300s
            'pool_timeout': 20,
            'pool_size': int(os.environ.get('DB_POOL_SIZE', 5)),
            'max_overflow': int(os.environ.get('DB_MAX_OVERFLOW', 2)),
        }
    if connect_args:
        opts['connect_args'] = connect_args
    return opts


_RAW_URI, _DB_CONFIGURED = _resolve_raw_database_uri()
_DB_URI, _DB_CONNECT_ARGS = _normalize_mysql_uri_and_ssl(_RAW_URI)


class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY', 'oms-super-secret-key-enterprise-2026')
    DATABASE_CONFIGURED = _DB_CONFIGURED
    SQLALCHEMY_DATABASE_URI = _DB_URI
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ECHO = False
    SQLALCHEMY_ENGINE_OPTIONS = _build_engine_options(_DB_CONNECT_ARGS)

    # Session configurations
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_SECURE = os.environ.get('SESSION_COOKIE_SECURE', 'false').lower() in ('true', '1')

    # File upload configurations (use /tmp/uploads on Vercel serverless)
    IS_VERCEL = _IS_VERCEL
    if IS_VERCEL:
        UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER', '/tmp/uploads')
    else:
        UPLOAD_FOLDER = os.path.join(os.path.abspath(os.path.dirname(__file__)), 'app', 'static', 'uploads')

    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB max upload
    ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'pdf', 'docx', 'xlsx', 'csv', 'txt'}

    # Pagination
    ITEMS_PER_PAGE = 10


class DevelopmentConfig(Config):
    DEBUG = True


class ProductionConfig(Config):
    DEBUG = False
    SESSION_COOKIE_SECURE = True


class TestingConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False


config_by_name = {
    'development': DevelopmentConfig,
    'production': ProductionConfig,
    'testing': TestingConfig,
    'default': DevelopmentConfig
}
