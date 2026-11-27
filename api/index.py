"""
Bhami Craft Boutique — Vercel Serverless API Handler
Serverless entry point for Vercel deployment: handles all /api/* routes.
Preserves all customer and admin functionality, authentication, and security defenses.
"""

import os
import sys
import json
import sqlite3
import hashlib
import secrets
import mimetypes
import base64
import re
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler

# Ensure repository root is on sys.path for database module
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Automatic .env loader for local/preview environment variables
def load_dotenv():
    env_path = os.path.join(ROOT_DIR, '.env')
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

from database import get_db, init_db, get_db_info

# Initialize database schema on cold start
try:
    init_db()
except Exception as e:
    print(f"Notice: init_db deferred or failed on cold start: {e}")

# Rate limiting for admin login attempts (in-memory per serverless container)
LOGIN_ATTEMPTS = {}
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_DURATION_SECONDS = 60

# In serverless environments (e.g. Vercel) or read-only disks, use /tmp for uploads
if os.environ.get('VERCEL') or (os.path.exists('/tmp') and not os.access(ROOT_DIR, os.W_OK)):
    UPLOAD_DIR = '/tmp/uploads'
else:
    UPLOAD_DIR = os.path.join(ROOT_DIR, 'uploads')

try:
    os.makedirs(UPLOAD_DIR, exist_ok=True)
except OSError:
    pass

def hash_password(password, salt):
    return hashlib.sha256((password + salt).encode('utf-8')).hexdigest()

def check_login_rate_limit(ip):
    now = time.time()
    record = LOGIN_ATTEMPTS.get(ip)
    if record and record.get('lock_until', 0) > now:
        remaining = int(record['lock_until'] - now)
        return False, remaining
    return True, 0

def record_login_attempt(ip, success):
    now = time.time()
    if success:
        if ip in LOGIN_ATTEMPTS:
            del LOGIN_ATTEMPTS[ip]
        return
    record = LOGIN_ATTEMPTS.get(ip)
    if not record or (now - record.get('last_failed', 0) > 300):
        record = {'count': 0, 'last_failed': now, 'lock_until': 0}
        LOGIN_ATTEMPTS[ip] = record
    record['count'] += 1
    record['last_failed'] = now
    if record['count'] >= MAX_FAILED_ATTEMPTS:
        record['lock_until'] = now + LOCKOUT_DURATION_SECONDS

def verify_admin(username, password):
    """
    Verifies admin credentials securely:
    1. Checks production environment variables (ADMIN_USERNAME / ADMIN_PASSWORD / ADMIN_PASSWORD_HASH).
    2. Checks database admin_users table (salted SHA-256 hash with constant-time comparison).
    3. Falls back to demo credentials (admin / bhami@craft2026) when running in demo/development mode
       (or unless ALLOW_DEMO_LOGIN is explicitly set to 'false').
    4. Computes dummy hash on failure to eliminate timing side-channel attacks.
    """
    if not username or not password:
        return False, None

    u_clean = str(username).strip()
    p_clean = str(password)

    # 1. Check production / demo environment variables (takes priority if configured)
    env_user = os.environ.get('ADMIN_USERNAME', '').strip() or os.environ.get('DEMO_ADMIN_USERNAME', '').strip()
    env_pass = os.environ.get('ADMIN_PASSWORD', '').strip() or os.environ.get('DEMO_ADMIN_PASSWORD', '').strip()
    env_hash = os.environ.get('ADMIN_PASSWORD_HASH', '').strip()
    env_salt = os.environ.get('ADMIN_SALT', '').strip()
    allow_demo = os.environ.get('ALLOW_DEMO_LOGIN', '').strip().lower()

    if env_user:
        user_matches = secrets.compare_digest(u_clean.lower(), env_user.lower())
        if user_matches:
            if env_pass and secrets.compare_digest(p_clean, env_pass):
                return True, env_user
            if env_hash:
                computed_hash = hash_password(p_clean, env_salt) if env_salt else hashlib.sha256(p_clean.encode('utf-8')).hexdigest()
                if secrets.compare_digest(computed_hash, env_hash):
                    return True, env_user

    # 2. Check database admin_users table (salted SHA-256 hash)
    u_lower = u_clean.lower()
    try:
        conn = get_db()
        c = conn.cursor()
        c.execute("SELECT username, password_hash, salt FROM admin_users WHERE LOWER(username) = ?", (u_lower,))
        row = c.fetchone()
        conn.close()
        if row:
            expected_hash = hash_password(p_clean, row['salt'])
            if secrets.compare_digest(row['password_hash'], expected_hash):
                if allow_demo == 'false' and (not env_user or u_clean.lower() != env_user.lower()):
                    return False, None
                return True, row['username']
    except Exception as e:
        print(f"Error verifying admin in database: {e}")

    # 3. Dummy hash calculation on failure (mitigate timing attack)
    dummy_salt = 'dummy_timing_mitigation_salt_16'
    _ = hash_password(p_clean, dummy_salt)

    return False, None

def create_session(username):
    token = secrets.token_hex(32)
    now = datetime.now()
    expires = (now + timedelta(days=2)).isoformat()
    conn = get_db()
    c = conn.cursor()
    c.execute("INSERT INTO sessions (token, username, created_at, expires_at) VALUES (?, ?, ?, ?)",
              (token, username, now.isoformat(), expires))
    conn.commit()
    conn.close()
    return token

def validate_token(token):
    if not token or not isinstance(token, str):
        return None
    token_clean = token.strip()
    if not token_clean or len(token_clean) < 16:
        return None
    conn = get_db()
    c = conn.cursor()
    now = datetime.now().isoformat()
    c.execute("SELECT username, expires_at FROM sessions WHERE token = ?", (token_clean,))
    row = c.fetchone()
    if row:
        if row['expires_at'] > now:
            conn.close()
            return row['username']
        else:
            c.execute("DELETE FROM sessions WHERE token = ?", (token_clean,))
            conn.commit()
    conn.close()
    return None

def invalidate_session(token):
    if not token:
        return
    conn = get_db()
    c = conn.cursor()
    c.execute("DELETE FROM sessions WHERE token = ?", (token,))
    conn.commit()
    conn.close()

def save_base64_image(data_url, order_id, idx, original_name):
    """Saves a base64 image dataUrl with strict validation. Returns URL or original dataUrl in serverless."""
    try:
        if not data_url or not isinstance(data_url, str) or not data_url.startswith('data:image/'):
            return None
        
        # Max payload ceiling: 8MB base64
        if len(data_url) > 8 * 1024 * 1024:
            return None

        header, encoded = data_url.split(',', 1)
        mime = header.split(';')[0].replace('data:', '').strip().lower()
        allowed_mimes = {
            'image/jpeg': '.jpg',
            'image/jpg': '.jpg',
            'image/png': '.png',
            'image/webp': '.webp',
            'image/gif': '.gif'
        }
        if mime not in allowed_mimes:
            return None
        
        ext = allowed_mimes[mime]
        img_bytes = base64.b64decode(encoded)

        # Magic byte verification
        if mime in ('image/jpeg', 'image/jpg') and not img_bytes.startswith(b'\xff\xd8\xff'):
            return None
        if mime == 'image/png' and not img_bytes.startswith(b'\x89PNG\r\n\x1a\n'):
            return None
        if mime == 'image/webp' and not (img_bytes.startswith(b'RIFF') and img_bytes[8:12] == b'WEBP'):
            return None
        if mime == 'image/gif' and not img_bytes.startswith((b'GIF87a', b'GIF89a')):
            return None

        # In persistent disk environments, save to uploads/
        try:
            clean_order_id = re.sub(r'[^A-Za-z0-9_-]', '', order_id)
            safe_orig_name = re.sub(r'[^A-Za-z0-9_.-]', '_', original_name or f"photo_{idx+1}")
            filename = f"{clean_order_id}_{idx}_{safe_orig_name}"
            if not filename.endswith(ext):
                filename += ext
            
            filepath = os.path.join(UPLOAD_DIR, filename)
            if filepath.startswith(UPLOAD_DIR):
                with open(filepath, 'wb') as f:
                    f.write(img_bytes)
                return f"/uploads/{filename}"
        except Exception:
            pass

        # In read-only serverless environment (Vercel), preserve validated dataUrl
        return data_url
    except Exception as e:
        print(f"Error validating base64 image: {e}")
        return None

class handler(BaseHTTPRequestHandler):
    """Vercel Serverless Function HTTP Handler"""

    def end_headers(self):
        # Defensive security headers
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'SAMEORIGIN')
        self.send_header('Referrer-Policy', 'strict-origin-when-cross-origin')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, PATCH, DELETE, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def send_json_response(self, data, status=200):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        body = json.dumps(data, default=str).encode('utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self):
        content_length = self.headers.get('Content-Length')
        if not content_length:
            return {}
        try:
            length = int(content_length)
            if length > 15 * 1024 * 1024: # 15MB limit
                return {}
            data = self.rfile.read(length)
            return json.loads(data.decode('utf-8'))
        except Exception as e:
            print(f"Error parsing JSON body: {e}")
            return {}

    def get_client_ip(self):
        forwarded = self.headers.get('X-Forwarded-For')
        if forwarded:
            return forwarded.split(',')[0].strip()
        real_ip = self.headers.get('X-Real-IP')
        if real_ip:
            return real_ip.strip()
        if hasattr(self, 'client_address') and self.client_address:
            return self.client_address[0]
        return '127.0.0.1'

    def get_auth_token(self):
        auth_header = self.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            return auth_header[7:].strip()
        cookie_header = self.headers.get('Cookie', '')
        if 'bhami_admin_token=' in cookie_header:
            match = re.search(r'bhami_admin_token=([^;]+)', cookie_header)
            if match:
                return match.group(1).strip()
        return None

    def require_auth(self):
        token = self.get_auth_token()
        username = validate_token(token)
        if not username:
            self.send_json_response({'success': False, 'error': 'Unauthorized. Please log in as owner.'}, 401)
            return None
        return username

    def get_parsed_path(self):
        # Extract path accurately across local, proxy, and Vercel serverless environments
        raw_path = self.headers.get('x-matched-path') or self.headers.get('x-forwarded-uri') or self.path
        if raw_path in ('/api/index.py', '/api/index', '/api'):
            raw_path = self.path
        parsed = urlparse(raw_path)
        query_str = parsed.query or urlparse(self.path).query
        return parsed.path, parse_qs(query_str)

    def serve_static_file(self, rel_path, content_type=None):
        safe_rel = rel_path.lstrip('/').replace('\\', '/')
        file_path = os.path.join(ROOT_DIR, safe_rel)
        if not os.path.abspath(file_path).startswith(ROOT_DIR) or not os.path.isfile(file_path):
            return self.send_json_response({'error': 'File not found'}, 404)

        if not content_type:
            content_type, _ = mimetypes.guess_type(file_path)
            if not content_type:
                if file_path.endswith('.css'):
                    content_type = 'text/css; charset=utf-8'
                elif file_path.endswith('.js'):
                    content_type = 'application/javascript; charset=utf-8'
                elif file_path.endswith('.html'):
                    content_type = 'text/html; charset=utf-8'
                elif file_path.endswith('.svg'):
                    content_type = 'image/svg+xml'
                elif file_path.endswith('.ico'):
                    content_type = 'image/x-icon'
                else:
                    content_type = 'application/octet-stream'
            elif content_type.startswith('text/') and 'charset' not in content_type:
                content_type += '; charset=utf-8'

        try:
            with open(file_path, 'rb') as f:
                content = f.read()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return True
        except Exception as e:
            print(f"Error serving static file {rel_path}: {e}")
            return self.send_json_response({'error': 'Internal server error'}, 500)

    def do_GET(self):
        path, query = self.get_parsed_path()

        # Frontend Route: Homepage (Root URL)
        if path in ('/', '/index.html', ''):
            return self.serve_static_file('index.html', 'text/html; charset=utf-8')

        # Frontend Route: Categories
        if path in ('/categories', '/categories/', '/categories/index.html'):
            return self.serve_static_file('categories/index.html', 'text/html; charset=utf-8')

        # Admin Routes: Login & Dashboard HTML
        if path in ('/admin/login', '/admin/login/', '/admin/login.html'):
            return self.serve_static_file('admin/login.html', 'text/html; charset=utf-8')

        if path in ('/admin', '/admin/', '/admin/index.html'):
            return self.serve_static_file('admin/index.html', 'text/html; charset=utf-8')

        # Static Assets: CSS, JS, Media, Icons
        if path in ('/style.css', '/script.js', '/favicon.ico', '/favicon.svg') or \
           path.startswith('/images/') or path.startswith('/admin/') or path.startswith('/uploads/'):
            safe_rel = path.lstrip('/')
            file_path = os.path.join(ROOT_DIR, safe_rel)
            if os.path.isfile(file_path):
                return self.serve_static_file(safe_rel)

        # API: Auth check
        if path == '/api/auth-check':
            token = self.get_auth_token()
            user = validate_token(token)
            if user:
                return self.send_json_response({'authenticated': True, 'username': user})
            else:
                return self.send_json_response({'authenticated': False}, 401)

        # API: Dashboard Stats
        if path == '/api/stats':
            if not self.require_auth():
                return
            conn = get_db()
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM orders")
            total_orders = c.fetchone()[0]
            
            c.execute("SELECT COUNT(*) FROM orders WHERE status IN ('Pending', 'New Inquiry', 'Under Review')")
            pending_orders = c.fetchone()[0]
            
            c.execute("SELECT COUNT(*) FROM orders WHERE status IN ('Accepted', 'Approved', 'In Progress')")
            accepted_orders = c.fetchone()[0]
            
            c.execute("SELECT COUNT(*) FROM orders WHERE status = 'Completed'")
            completed_orders = c.fetchone()[0]
            
            c.execute("SELECT COUNT(*) FROM orders WHERE type IN ('custom', 'outfit')")
            custom_orders = c.fetchone()[0]

            c.execute("SELECT COUNT(*) FROM enquiries WHERE status = 'New'")
            new_enquiries = c.fetchone()[0]

            conn.close()
            return self.send_json_response({
                'success': True,
                'stats': {
                    'totalOrders': total_orders,
                    'pendingOrders': pending_orders,
                    'acceptedOrders': accepted_orders,
                    'completedOrders': completed_orders,
                    'customOrders': custom_orders,
                    'newCustomEnquiries': custom_orders + new_enquiries,
                    'newEnquiries': new_enquiries
                }
            })

        # API: Get Orders
        if path == '/api/orders':
            if not self.require_auth():
                return
            status_filter = query.get('status', [None])[0]
            type_filter = query.get('type', [None])[0]
            search_query = query.get('q', [None])[0]

            sql = "SELECT * FROM orders WHERE 1=1"
            params = []

            if status_filter and status_filter != 'all':
                sql += " AND status = ?"
                params.append(status_filter)
            if type_filter and type_filter != 'all':
                sql += " AND type = ?"
                params.append(type_filter)
            if search_query:
                q = f"%{search_query.strip()}%"
                sql += " AND (id LIKE ? OR customer_name LIKE ? OR customer_phone LIKE ? OR city LIKE ? OR category LIKE ? OR custom_text LIKE ? OR instructions LIKE ? OR admin_notes LIKE ?)"
                params.extend([q]*8)

            sql += " ORDER BY created_at DESC"

            conn = get_db()
            c = conn.cursor()
            c.execute(sql, params)
            rows = c.fetchall()
            orders = []
            for r in rows:
                o = dict(r)
                try:
                    o['referenceImages'] = json.loads(o['reference_images'] or '[]')
                except Exception:
                    o['referenceImages'] = []
                orders.append(o)
            conn.close()
            return self.send_json_response({'success': True, 'orders': orders, 'count': len(orders)})

        # API: Single Order
        if path.startswith('/api/orders/'):
            order_id = path[len('/api/orders/'):]
            if not self.require_auth():
                return
            conn = get_db()
            c = conn.cursor()
            c.execute("SELECT * FROM orders WHERE id = ?", (order_id,))
            row = c.fetchone()
            conn.close()
            if not row:
                return self.send_json_response({'success': False, 'error': 'Order not found'}, 404)
            order = dict(row)
            try:
                order['referenceImages'] = json.loads(order['reference_images'] or '[]')
            except Exception:
                order['referenceImages'] = []
            return self.send_json_response({'success': True, 'order': order})

        # API: Get Enquiries
        if path == '/api/enquiries':
            if not self.require_auth():
                return
            conn = get_db()
            c = conn.cursor()
            c.execute("SELECT * FROM enquiries ORDER BY created_at DESC")
            rows = c.fetchall()
            enquiries = [dict(r) for r in rows]
            conn.close()
            return self.send_json_response({'success': True, 'enquiries': enquiries})

        return self.send_json_response({'error': 'Endpoint not found'}, 404)

    def do_POST(self):
        path, _ = self.get_parsed_path()
        body = self.read_json_body()

        # API: Login
        if path == '/api/login':
            client_ip = self.get_client_ip()
            allowed, remaining = check_login_rate_limit(client_ip)
            if not allowed:
                return self.send_json_response({
                    'success': False,
                    'error': f'Too many failed login attempts. Please wait {remaining} seconds before trying again.'
                }, 429)

            username = body.get('username', '').strip()
            password = body.get('password', '')

            is_valid, authed_user = verify_admin(username, password)
            if is_valid:
                record_login_attempt(client_ip, success=True)
                effective_user = authed_user or username or 'Owner'
                token = create_session(effective_user)

                is_https = self.headers.get('X-Forwarded-Proto') == 'https'
                secure_flag = '; Secure' if is_https else ''

                self.send_response(200)
                self.send_header('Set-Cookie', f'bhami_admin_token={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=172800{secure_flag}')
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                resp = json.dumps({'success': True, 'token': token, 'username': effective_user}).encode('utf-8')
                self.send_header('Content-Length', str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            else:
                record_login_attempt(client_ip, success=False)
                return self.send_json_response({'success': False, 'error': 'Invalid owner credentials. Please check your username and password.'}, 401)

        # API: Logout
        if path == '/api/logout':
            token = self.get_auth_token()
            invalidate_session(token)
            self.send_response(200)
            self.send_header('Set-Cookie', 'bhami_admin_token=; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT')
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            resp = json.dumps({'success': True}).encode('utf-8')
            self.send_header('Content-Length', str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return

        # API: Save Customer Order
        if path == '/api/orders':
            order_id = body.get('id') or body.get('orderId') or f"BCB-{secrets.token_hex(4).upper()}"
            order_type = body.get('type', 'custom')
            title = body.get('title', 'Bespoke Order')
            name = body.get('customerName') or body.get('name', 'Valued Customer')
            phone = body.get('customerPhone') or body.get('phone', '')
            city = body.get('city', '')
            category = body.get('category', title)
            custom_text = body.get('customText', '')
            color = body.get('color', '')
            qty = body.get('quantity', 1)
            event_date = body.get('eventDate', '')
            budget = body.get('budget', '')
            instructions = body.get('instructions', '')
            status = body.get('status', 'Pending')
            created_at = body.get('createdAt') or datetime.now().isoformat()
            updated_at = datetime.now().isoformat()

            raw_images = body.get('referenceImages') or []
            saved_images = []
            for idx, img in enumerate(raw_images):
                if isinstance(img, dict):
                    data_url = img.get('dataUrl', '')
                    orig_name = img.get('name', f"upload_{idx+1}.jpg")
                    img_size = img.get('size', 0)
                    saved_url = save_base64_image(data_url, order_id, idx, orig_name)
                    if saved_url:
                        saved_images.append({
                            'id': img.get('id') or f"img_{idx+1}",
                            'name': orig_name,
                            'size': img_size,
                            'url': saved_url,
                            'dataUrl': data_url if saved_url.startswith('data:') else saved_url
                        })
                    else:
                        saved_images.append({
                            'id': img.get('id') or f"img_{idx+1}",
                            'name': orig_name,
                            'size': img_size,
                            'url': data_url,
                            'dataUrl': data_url
                        })

            conn = get_db()
            c = conn.cursor()
            c.execute('''INSERT OR REPLACE INTO orders 
                (id, type, title, customer_name, customer_phone, city, category, custom_text, color, 
                 quantity, event_date, budget, instructions, status, admin_notes, reference_images, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (order_id, order_type, title, name, phone, city, category, custom_text, color,
                 qty, event_date, budget, instructions, status, '', json.dumps(saved_images), created_at, updated_at))
            conn.commit()
            conn.close()

            return self.send_json_response({'success': True, 'orderId': order_id})

        # API: Save Contact Enquiry
        if path == '/api/enquiries':
            enq_id = f"ENQ-{secrets.token_hex(4).upper()}"
            name = body.get('name', 'Customer')
            email = body.get('email', '')
            phone = body.get('phone', '')
            subject = body.get('subject', 'General Inquiry')
            message = body.get('message', '')
            status = 'New'
            now = datetime.now().isoformat()

            conn = get_db()
            c = conn.cursor()
            c.execute('''INSERT INTO enquiries (id, name, email, phone, subject, message, status, admin_notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (enq_id, name, email, phone, subject, message, status, '', now, now))
            conn.commit()
            conn.close()

            return self.send_json_response({'success': True, 'enquiryId': enq_id})

        return self.send_json_response({'error': 'Endpoint not found'}, 404)

    def do_PATCH(self):
        path, _ = self.get_parsed_path()
        body = self.read_json_body()

        if not self.require_auth():
            return

        if path.startswith('/api/orders/'):
            order_id = path[len('/api/orders/'):]
            status = body.get('status')
            admin_notes = body.get('admin_notes')
            now = datetime.now().isoformat()

            conn = get_db()
            c = conn.cursor()
            if status is not None and admin_notes is not None:
                c.execute("UPDATE orders SET status = ?, admin_notes = ?, updated_at = ? WHERE id = ?", (status, admin_notes, now, order_id))
            elif status is not None:
                c.execute("UPDATE orders SET status = ?, updated_at = ? WHERE id = ?", (status, now, order_id))
            elif admin_notes is not None:
                c.execute("UPDATE orders SET admin_notes = ?, updated_at = ? WHERE id = ?", (admin_notes, now, order_id))
            conn.commit()
            conn.close()
            return self.send_json_response({'success': True, 'orderId': order_id})

        if path.startswith('/api/enquiries/'):
            enq_id = path[len('/api/enquiries/'):]
            status = body.get('status')
            admin_notes = body.get('admin_notes')
            now = datetime.now().isoformat()

            conn = get_db()
            c = conn.cursor()
            if status is not None and admin_notes is not None:
                c.execute("UPDATE enquiries SET status = ?, admin_notes = ?, updated_at = ? WHERE id = ?", (status, admin_notes, now, enq_id))
            elif status is not None:
                c.execute("UPDATE enquiries SET status = ?, updated_at = ? WHERE id = ?", (status, now, enq_id))
            elif admin_notes is not None:
                c.execute("UPDATE enquiries SET admin_notes = ?, updated_at = ? WHERE id = ?", (admin_notes, now, enq_id))
            conn.commit()
            conn.close()
            return self.send_json_response({'success': True, 'enquiryId': enq_id})

        return self.send_json_response({'error': 'Endpoint not found'}, 404)

    def do_DELETE(self):
        path, _ = self.get_parsed_path()

        if not self.require_auth():
            return

        if path.startswith('/api/orders/'):
            order_id = path[len('/api/orders/'):]
            conn = get_db()
            c = conn.cursor()
            c.execute("DELETE FROM orders WHERE id = ?", (order_id,))
            conn.commit()
            conn.close()
            return self.send_json_response({'success': True, 'deleted': order_id})

        if path.startswith('/api/enquiries/'):
            enq_id = path[len('/api/enquiries/'):]
            conn = get_db()
            c = conn.cursor()
            c.execute("DELETE FROM enquiries WHERE id = ?", (enq_id,))
            conn.commit()
            conn.close()
            return self.send_json_response({'success': True, 'deleted': enq_id})

        return self.send_json_response({'error': 'Endpoint not found'}, 404)
