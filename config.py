import os
import ssl
from datetime import timedelta
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse
from dotenv import load_dotenv
from sqlalchemy.pool import NullPool
import pymysql

# Enable PyMySQL as universal pure-python MySQLdb dialect
try:
    pymysql.install_as_MySQLdb()
except Exception:
    pass

load_dotenv()


def _normalize_mysql_uri_and_ssl(raw_uri):
    """
    Normalizes a database URI for PyMySQL compatibility.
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
        else:
            clean_items.append((key, val))

    # Apply env-level SSL overrides if not already present in URL
    ssl_mode = ssl_mode or (os.environ.get('MYSQL_SSL_MODE') or os.environ.get('DB_SSL_MODE') or '').upper() or None
    ssl_ca = ssl_ca or os.environ.get('MYSQL_SSL_CA') or os.environ.get('DB_SSL_CA') or None

    if parsed.scheme.startswith('mysql'):
        if ssl_ca:
            connect_args['ssl'] = {'ca': ssl_ca}
        elif ssl_mode in ('REQUIRED', 'VERIFY_CA', 'VERIFY_IDENTITY', 'PREFERRED'):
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


def _get_database_config():
    # 1. Check if individual MySQL connection parameters are provided (e.g. Aiven, Railway, AWS RDS, TiDB)
    host = os.environ.get('MYSQLHOST') or os.environ.get('DB_HOST')
    if host:
        user = quote_plus(os.environ.get('MYSQLUSER') or os.environ.get('DB_USER', 'root'))
        password = quote_plus(os.environ.get('MYSQLPASSWORD') or os.environ.get('DB_PASSWORD', ''))
        port = os.environ.get('MYSQLPORT') or os.environ.get('DB_PORT', '3306')
        database = os.environ.get('MYSQLDATABASE') or os.environ.get('DB_NAME', 'oms_db')
        raw_uri = f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}?charset=utf8mb4"
    else:
        # 2. Check unified database connection strings
        raw_uri = os.environ.get('DATABASE_URL') or os.environ.get('MYSQL_URL')
        if not raw_uri:
            # Local development fallback
            raw_uri = 'mysql+pymysql://root:@localhost:3306/oms_db?charset=utf8mb4'

    return _normalize_mysql_uri_and_ssl(raw_uri)


_DB_URI, _DB_CONNECT_ARGS = _get_database_config()
_IS_VERCEL = bool(os.environ.get('VERCEL'))


def _build_engine_options():
    if _IS_VERCEL:
        # On Vercel serverless, use NullPool so ephemeral instances do not exhaust MySQL max_connections
        opts = {
            'poolclass': NullPool,
            'pool_pre_ping': True,
        }
    else:
        opts = {
            'pool_pre_ping': True,
            'pool_recycle': 280,
            'pool_timeout': 20,
            'pool_size': int(os.environ.get('DB_POOL_SIZE', 5)),
            'max_overflow': int(os.environ.get('DB_MAX_OVERFLOW', 2)),
        }
    if _DB_CONNECT_ARGS:
        opts['connect_args'] = _DB_CONNECT_ARGS
    return opts


class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY', 'oms-super-secret-key-enterprise-2026')
    SQLALCHEMY_DATABASE_URI = _DB_URI
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ECHO = False
    SQLALCHEMY_ENGINE_OPTIONS = _build_engine_options()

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
