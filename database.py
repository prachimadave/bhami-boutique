"""
Bhami Craft Boutique — Dual-Mode Database Module
Supports:
1. Neon PostgreSQL (Cloud Hosted / Vercel Production) when DATABASE_URL is set.
2. Local SQLite (boutique.db) for offline development & testing when DATABASE_URL is not set.

Zero breaking changes: Automatically transparent parameter & dialect adaptation.
"""

import os
import sys
import re
import ssl
import json
import sqlite3
import hashlib
import secrets
from datetime import datetime
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# In serverless environments (e.g. Vercel) or read-only disks, use /tmp for SQLite
if os.environ.get('VERCEL') or (os.path.exists('/tmp') and not os.access(BASE_DIR, os.W_OK)):
    SQLITE_DB_PATH = '/tmp/boutique.db'
else:
    SQLITE_DB_PATH = os.path.join(BASE_DIR, 'boutique.db')

def load_dotenv():
    """Loads key-value pairs from .env into os.environ if not already defined"""
    env_path = os.path.join(BASE_DIR, '.env')
    if os.path.exists(env_path):
        try:
            with open(env_path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith('#') and '=' in line:
                        k, v = line.split('=', 1)
                        k = k.strip()
                        v = v.strip().strip('"').strip("'")
                        if k and k not in os.environ:
                            os.environ[k] = v
        except Exception as e:
            print(f"Notice: Failed to read .env: {e}")

load_dotenv()

def get_database_url():
    """Retrieves normalized DATABASE_URL from environment"""
    url = os.environ.get('DATABASE_URL', '').strip()
    return url

def is_postgres():
    """Checks whether a valid PostgreSQL connection string is configured"""
    url = get_database_url()
    return bool(url and (url.startswith('postgres://') or url.startswith('postgresql://')))

class DictRow(dict):
    """
    Dict-like row wrapper matching sqlite3.Row behavior for PostgreSQL.
    Allows accessing columns by name ('col'), by index (row[0]), or as dict(row).
    """
    def __init__(self, cols, values):
        super().__init__(zip(cols, values))
        self._tuple = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._tuple[key]
        return super().__getitem__(key)

def adapt_sql_for_postgres(sql):
    """Adapts SQLite SQL dialect to standard PostgreSQL dialect"""
    sql_stripped = sql.strip()
    
    # Adapt 'INSERT OR REPLACE INTO orders' for PostgreSQL
    if re.search(r'(?i)INSERT\s+OR\s+REPLACE\s+INTO\s+orders', sql_stripped):
        sql_adapted = re.sub(r'(?i)INSERT\s+OR\s+REPLACE\s+INTO\s+orders', 'INSERT INTO orders', sql_stripped)
        on_conflict = """ ON CONFLICT (id) DO UPDATE SET
            type = EXCLUDED.type,
            title = EXCLUDED.title,
            customer_name = EXCLUDED.customer_name,
            customer_phone = EXCLUDED.customer_phone,
            city = EXCLUDED.city,
            category = EXCLUDED.category,
            custom_text = EXCLUDED.custom_text,
            color = EXCLUDED.color,
            quantity = EXCLUDED.quantity,
            event_date = EXCLUDED.event_date,
            budget = EXCLUDED.budget,
            instructions = EXCLUDED.instructions,
            status = EXCLUDED.status,
            reference_images = EXCLUDED.reference_images,
            updated_at = EXCLUDED.updated_at"""
        sql_adapted += on_conflict
    else:
        sql_adapted = sql_stripped

    # Convert ? placeholders to %s for PostgreSQL DB-API
    sql_adapted = sql_adapted.replace('?', '%s')
    return sql_adapted

class PostgresCursorWrapper:
    """Cursor wrapper for PostgreSQL that converts placeholders and returns DictRow objects"""
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=None):
        adapted_sql = adapt_sql_for_postgres(sql)
        if params is not None:
            # Convert lists/tuples
            return self._cursor.execute(adapted_sql, tuple(params))
        return self._cursor.execute(adapted_sql)

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        cols = [col[0] for col in self._cursor.description]
        return DictRow(cols, row)

    def fetchall(self):
        rows = self._cursor.fetchall()
        if not rows:
            return []
        cols = [col[0] for col in self._cursor.description]
        return [DictRow(cols, r) for r in rows]

    def close(self):
        try:
            self._cursor.close()
        except Exception:
            pass

class PostgresConnectionWrapper:
    """Connection wrapper for PostgreSQL (pg8000 / psycopg2)"""
    def __init__(self, raw_conn):
        self._conn = raw_conn

    def cursor(self):
        return PostgresCursorWrapper(self._conn.cursor())

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        try:
            self._conn.rollback()
        except Exception:
            pass

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

def connect_postgres(db_url):
    """Establishes connection to Neon PostgreSQL using pg8000 or psycopg2"""
    parsed = urlparse(db_url)
    user = parsed.username
    password = parsed.password
    host = parsed.hostname
    port = parsed.port or 5432
    database = parsed.path.lstrip('/')

    # Check for SSL
    ssl_context = ssl.create_default_context()
    
    # Try pg8000 (pure-python, recommended for Vercel)
    try:
        import pg8000.dbapi
        conn = pg8000.dbapi.connect(
            user=user,
            password=password,
            host=host,
            port=port,
            database=database,
            ssl_context=ssl_context,
            timeout=20
        )
        return PostgresConnectionWrapper(conn)
    except ImportError:
        pass

    # Try psycopg2 as fallback if installed
    try:
        import psycopg2
        conn = psycopg2.connect(
            db_url,
            connect_timeout=20
        )
        return PostgresConnectionWrapper(conn)
    except ImportError:
        pass

    raise RuntimeError("No PostgreSQL driver available. Please install pg8000 (pip install pg8000) or psycopg2.")

def connect_sqlite():
    """Establishes local SQLite connection"""
    conn = sqlite3.connect(SQLITE_DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn

def get_db():
    """
    Returns an active database connection:
    - If DATABASE_URL is configured (e.g. Neon PostgreSQL), connects to PostgreSQL.
    - If DATABASE_URL is not set or connection fails gracefully, falls back to local SQLite.
    """
    if is_postgres():
        db_url = get_database_url()
        try:
            return connect_postgres(db_url)
        except Exception as e:
            print(f"Notice: Failed to connect to PostgreSQL ({e}). Falling back to local SQLite.")
            return connect_sqlite()
    return connect_sqlite()

def get_db_info():
    """Returns database connection diagnostic info (safe for display, credentials masked)"""
    if is_postgres():
        url = get_database_url()
        parsed = urlparse(url)
        masked_host = parsed.hostname or 'unknown-host'
        db_name = parsed.path.lstrip('/') or 'default'
        return {
            'mode': 'PostgreSQL',
            'provider': 'Neon / Cloud PostgreSQL',
            'host': masked_host,
            'database': db_name
        }
    return {
        'mode': 'SQLite',
        'provider': 'Local SQLite File',
        'path': SQLITE_DB_PATH
    }

def init_db(conn=None):
    """
    Initializes database tables (orders, enquiries, admin_users, sessions)
    and seeds the admin account if not already present.
    Works seamlessly across PostgreSQL and SQLite.
    """
    should_close = False
    if conn is None:
        conn = get_db()
        should_close = True

    try:
        c = conn.cursor()
        
        c.execute('''CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            title TEXT NOT NULL,
            customer_name TEXT NOT NULL,
            customer_phone TEXT NOT NULL,
            city TEXT,
            category TEXT,
            custom_text TEXT,
            color TEXT,
            quantity INTEGER DEFAULT 1,
            event_date TEXT,
            budget TEXT,
            instructions TEXT,
            status TEXT DEFAULT 'Pending',
            admin_notes TEXT DEFAULT '',
            reference_images TEXT DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )''')
        
        c.execute('''CREATE TABLE IF NOT EXISTS enquiries (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT,
            phone TEXT,
            subject TEXT,
            message TEXT NOT NULL,
            status TEXT DEFAULT 'New',
            admin_notes TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )''')
        
        c.execute('''CREATE TABLE IF NOT EXISTS admin_users (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            role TEXT DEFAULT 'Owner',
            created_at TEXT NOT NULL
        )''')
        
        c.execute('''CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )''')
        
        # Initialize admin user account (environment variables take precedence if provided)
        env_user = os.environ.get('ADMIN_USERNAME', '').strip() or os.environ.get('DEMO_ADMIN_USERNAME', '').strip()
        env_pass = os.environ.get('ADMIN_PASSWORD', '').strip() or os.environ.get('DEMO_ADMIN_PASSWORD', '').strip()
        target_user = env_user or 'admin'

        c.execute("SELECT username FROM admin_users WHERE LOWER(username) = ?", (target_user.lower(),))
        existing_admin = c.fetchone()
        if not existing_admin:
            if env_pass:
                target_pass = env_pass
                print(f"Initialized admin owner account from environment: '{target_user}'")
            else:
                # Generate a secure temporary demo access key if no password is configured in environment
                target_pass = secrets.token_urlsafe(12)
                print(f"[DEMO ACCESS] Temporary admin password generated for '{target_user}': {target_pass}")
                print("[DEMO ACCESS] Tip: Set ADMIN_PASSWORD in environment variables to use your chosen password.")

            salt = secrets.token_hex(16)
            pw_hash = hashlib.sha256((target_pass + salt).encode('utf-8')).hexdigest()
            now = datetime.now().isoformat()
            c.execute("INSERT INTO admin_users (username, password_hash, salt, role, created_at) VALUES (?, ?, ?, ?, ?)",
                      (target_user, pw_hash, salt, 'Owner', now))
        elif env_pass:
            salt = secrets.token_hex(16)
            pw_hash = hashlib.sha256((env_pass + salt).encode('utf-8')).hexdigest()
            c.execute("UPDATE admin_users SET password_hash = ?, salt = ? WHERE LOWER(username) = ?",
                      (pw_hash, salt, target_user.lower()))

        # Seed initial sample demo order if orders table is empty
        c.execute("SELECT COUNT(*) FROM orders")
        if c.fetchone()[0] == 0:
            now_iso = datetime.now().isoformat()
            demo_images = json.dumps([{
                "id": "ref_demo_1",
                "name": "Bespoke_Mundavalya_Sample.jpg",
                "size": 80172,
                "url": "/images/bhami-bridal-mundavalya.jpg",
                "dataUrl": "/images/bhami-bridal-mundavalya.jpg"
            }])
            c.execute("""INSERT INTO orders (
                id, type, title, customer_name, customer_phone, city,
                category, custom_text, color, quantity, event_date, budget,
                instructions, status, admin_notes, reference_images, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                'BCB-DEMO-1001', 'custom', 'Mundavalya - Traditional Marathi Motifs',
                'Ananya Kulkarni', '98220 12345', 'Pune (Demo)',
                'Mundavalya', 'Traditional Marathi Motifs', '', 1,
                datetime.now().strftime('%Y-%m-%d'), '₹150',
                'Sample demo order: Custom pearl mundavalya with gold zari for wedding ceremony.',
                'Accepted', 'Sample demo order for demonstration purposes.', demo_images, now_iso, now_iso
            ))

        # Seed initial sample demo enquiry if enquiries table is empty
        c.execute("SELECT COUNT(*) FROM enquiries")
        if c.fetchone()[0] == 0:
            now_iso = datetime.now().isoformat()
            c.execute("""INSERT INTO enquiries (
                id, name, email, phone, subject, message, status, admin_notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                'ENQ-DEMO-2001', 'Meera Patil', 'meera.patil@example.com', '98220 54321',
                'Customized Kurti Availability',
                'Sample demo inquiry: Inquiring about fabric options and stitching timelines for a Paithani motif kurti.',
                'New', 'Sample demo enquiry.', now_iso, now_iso
            ))
            
        conn.commit()
    finally:
        if should_close:
            conn.close()
