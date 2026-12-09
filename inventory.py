"""Inventory, lending, QR credential, and staff administration workflows."""
from datetime import datetime, timedelta, timezone
from functools import wraps
from io import BytesIO
import re
import secrets
import sqlite3

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect,
                   render_template, request, send_file, session, url_for)
import qrcode


inventory_bp = Blueprint('inventory', __name__)
ACTIVE_LOAN_STATUSES = ('awaiting_dropoff', 'ready_for_pickup', 'checked_out')


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(value):
    return value.isoformat().replace('+00:00', 'Z')


def _for_update(connection):
    return ' FOR UPDATE' if getattr(connection, 'dialect', 'sqlite') == 'mariadb' else ''


def _create_lending_tables(connection):
    connection.executescript('''
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS loans (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            item_id INTEGER NOT NULL REFERENCES items(id),
            quantity INTEGER NOT NULL CHECK(quantity > 0),
            status TEXT NOT NULL CHECK(status IN
                ('awaiting_dropoff','ready_for_pickup','checked_out','returned')),
            fulfillment_method TEXT NOT NULL DEFAULT 'locker'
                CHECK(fulfillment_method IN ('locker','manual')),
            checked_out_at TEXT NOT NULL,
            manual_selected_at TEXT,
            dropoff_confirmed_at TEXT,
            dropoff_ta_id INTEGER REFERENCES users(id),
            picked_up_at TEXT,
            due_at TEXT,
            returned_at TEXT,
            pickup_token TEXT UNIQUE NOT NULL,
            order_id INTEGER REFERENCES orders(id),
            cancelled_at TEXT,
            cancelled_by INTEGER REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY,
            loan_id INTEGER NOT NULL REFERENCES loans(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            item_id INTEGER NOT NULL REFERENCES items(id),
            action TEXT NOT NULL CHECK(action IN ('checkout','dropoff','pickup','return')),
            quantity INTEGER NOT NULL CHECK(quantity > 0),
            created_at TEXT NOT NULL
        );
    ''')


def _migrate_lending_tables(connection):
    """Expand older two-state loans without losing prototype records."""
    loan_sql = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='loans'"
    ).fetchone()
    if not loan_sql or 'awaiting_dropoff' in loan_sql[0]:
        return
    connection.commit()
    connection.execute('PRAGMA foreign_keys=OFF')
    try:
        connection.executescript('''
            ALTER TABLE transactions RENAME TO transactions_legacy;
            ALTER TABLE loans RENAME TO loans_legacy;
        ''')
        _create_lending_tables(connection)
        connection.executescript('''
            INSERT INTO loans
                (id,user_id,item_id,quantity,status,checked_out_at,
                 dropoff_confirmed_at,picked_up_at,due_at,returned_at,pickup_token)
            SELECT id,user_id,item_id,quantity,status,checked_out_at,
                   checked_out_at,checked_out_at,due_at,returned_at,pickup_token
            FROM loans_legacy;
            INSERT INTO transactions
                (id,loan_id,user_id,item_id,action,quantity,created_at)
            SELECT id,loan_id,user_id,item_id,action,quantity,created_at
            FROM transactions_legacy;
            DROP TABLE transactions_legacy;
            DROP TABLE loans_legacy;
        ''')
        connection.commit()
    finally:
        connection.execute('PRAGMA foreign_keys=ON')


def _ensure_lending_columns(connection):
    """Add fulfillment fields to databases created by earlier prototypes."""
    columns = {row['name'] for row in connection.execute('PRAGMA table_info(loans)')}
    if 'fulfillment_method' not in columns:
        connection.execute('''
            ALTER TABLE loans ADD COLUMN fulfillment_method TEXT NOT NULL DEFAULT 'locker'
                CHECK(fulfillment_method IN ('locker','manual'))
        ''')
    if 'manual_selected_at' not in columns:
        connection.execute('ALTER TABLE loans ADD COLUMN manual_selected_at TEXT')
    if 'dropoff_ta_id' not in columns:
        connection.execute('ALTER TABLE loans ADD COLUMN dropoff_ta_id INTEGER REFERENCES users(id)')
    if 'order_id' not in columns:
        connection.execute('ALTER TABLE loans ADD COLUMN order_id INTEGER REFERENCES orders(id)')
    if 'cancelled_at' not in columns:
        connection.execute('ALTER TABLE loans ADD COLUMN cancelled_at TEXT')
    if 'cancelled_by' not in columns:
        connection.execute('ALTER TABLE loans ADD COLUMN cancelled_by INTEGER REFERENCES users(id)')


def init_inventory_schema(connection, seed_demo_data=True):
    """Create additive prototype tables and migrate existing local data."""
    if getattr(connection, 'dialect', 'sqlite') == 'mariadb':
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS items (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                sku VARCHAR(40) NOT NULL UNIQUE,
                name VARCHAR(100) NOT NULL,
                category VARCHAR(20) NOT NULL,
                description TEXT NOT NULL,
                storage_location VARCHAR(120) NOT NULL,
                quantity_total INTEGER NOT NULL,
                quantity_available INTEGER NOT NULL,
                low_stock_threshold INTEGER NOT NULL DEFAULT 1,
                active TINYINT(1) NOT NULL DEFAULT 1,
                created_at VARCHAR(32) NOT NULL,
                CHECK (quantity_available <= quantity_total),
                INDEX idx_items_name (name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            CREATE TABLE IF NOT EXISTS orders (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                created_at VARCHAR(32) NOT NULL,
                CONSTRAINT fk_orders_user FOREIGN KEY (user_id) REFERENCES users(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            CREATE TABLE IF NOT EXISTS loans (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                item_id BIGINT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                status VARCHAR(32) NOT NULL,
                fulfillment_method VARCHAR(16) NOT NULL DEFAULT 'locker',
                checked_out_at VARCHAR(32) NOT NULL,
                manual_selected_at VARCHAR(32),
                dropoff_confirmed_at VARCHAR(32),
                dropoff_ta_id BIGINT,
                picked_up_at VARCHAR(32),
                due_at VARCHAR(32),
                returned_at VARCHAR(32),
                pickup_token VARCHAR(128) NOT NULL UNIQUE,
                order_id BIGINT,
                cancelled_at VARCHAR(32),
                cancelled_by BIGINT,
                INDEX idx_loans_user_status (user_id, status),
                INDEX idx_loans_due (status, due_at),
                INDEX idx_loans_order (order_id, status),
                CONSTRAINT fk_loans_user FOREIGN KEY (user_id) REFERENCES users(id),
                CONSTRAINT fk_loans_item FOREIGN KEY (item_id) REFERENCES items(id),
                CONSTRAINT fk_loans_ta FOREIGN KEY (dropoff_ta_id) REFERENCES users(id),
                CONSTRAINT fk_loans_order FOREIGN KEY (order_id) REFERENCES orders(id),
                CONSTRAINT fk_loans_cancelled_by FOREIGN KEY (cancelled_by) REFERENCES users(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            CREATE TABLE IF NOT EXISTS transactions (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                loan_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                item_id BIGINT NOT NULL,
                action VARCHAR(16) NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                created_at VARCHAR(32) NOT NULL,
                INDEX idx_transactions_created (created_at),
                CONSTRAINT fk_transactions_loan FOREIGN KEY (loan_id) REFERENCES loans(id),
                CONSTRAINT fk_transactions_user FOREIGN KEY (user_id) REFERENCES users(id),
                CONSTRAINT fk_transactions_item FOREIGN KEY (item_id) REFERENCES items(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            CREATE TABLE IF NOT EXISTS loan_extension_requests (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                order_id BIGINT NULL,
                loan_id BIGINT NULL,
                user_id BIGINT NOT NULL,
                scope VARCHAR(12) NOT NULL,
                status VARCHAR(12) NOT NULL DEFAULT 'pending',
                requested_at VARCHAR(32) NOT NULL,
                resolved_at VARCHAR(32),
                resolved_by BIGINT,
                INDEX idx_extension_status (status, requested_at),
                INDEX idx_extension_order (order_id, status),
                CONSTRAINT fk_extensions_order FOREIGN KEY (order_id) REFERENCES orders(id),
                CONSTRAINT fk_extensions_loan FOREIGN KEY (loan_id) REFERENCES loans(id),
                CONSTRAINT fk_extensions_user FOREIGN KEY (user_id) REFERENCES users(id),
                CONSTRAINT fk_extensions_resolver FOREIGN KEY (resolved_by) REFERENCES users(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        ''')
        if seed_demo_data and connection.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 0:
            _seed_demo_items(connection)
        connection.commit()
        return

    user_columns = {row['name'] for row in connection.execute('PRAGMA table_info(users)')}
    if 'active' not in user_columns:
        connection.execute('ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1')
    connection.executescript('''
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY,
            sku TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL CHECK(category IN ('tool','component','consumable')),
            description TEXT NOT NULL DEFAULT '',
            storage_location TEXT NOT NULL,
            quantity_total INTEGER NOT NULL CHECK(quantity_total >= 0),
            quantity_available INTEGER NOT NULL CHECK(quantity_available >= 0),
            low_stock_threshold INTEGER NOT NULL DEFAULT 1 CHECK(low_stock_threshold >= 0),
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            CHECK(quantity_available <= quantity_total)
        );
        CREATE INDEX IF NOT EXISTS idx_items_name ON items(name);
    ''')
    _migrate_lending_tables(connection)
    _create_lending_tables(connection)
    _ensure_lending_columns(connection)
    connection.executescript('''
        CREATE TABLE IF NOT EXISTS loan_extension_requests (
            id INTEGER PRIMARY KEY,
            order_id INTEGER REFERENCES orders(id),
            loan_id INTEGER REFERENCES loans(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            scope TEXT NOT NULL CHECK(scope IN ('order','item')),
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','denied','cancelled')),
            requested_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_by INTEGER REFERENCES users(id)
        );
        CREATE INDEX IF NOT EXISTS idx_extension_status ON loan_extension_requests(status, requested_at);
        CREATE INDEX IF NOT EXISTS idx_extension_order ON loan_extension_requests(order_id, status);
        CREATE INDEX IF NOT EXISTS idx_loans_user_status ON loans(user_id, status);
        CREATE INDEX IF NOT EXISTS idx_loans_due ON loans(status, due_at);
        CREATE INDEX IF NOT EXISTS idx_loans_order ON loans(order_id, status);
        CREATE INDEX IF NOT EXISTS idx_transactions_created ON transactions(created_at);
    ''')
    if seed_demo_data and connection.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 0:
        _seed_demo_items(connection)
    connection.commit()


def _seed_demo_items(connection):
    created = iso(utc_now())
    connection.executemany('''
        INSERT INTO items
        (sku,name,category,description,storage_location,quantity_total,
         quantity_available,low_stock_threshold,created_at)
        VALUES (?,?,?,?,?,?,?,?,?)
    ''', [
        ('TOOL-DRILL-01', 'Cordless Drill Kit', 'tool',
         '18V drill, two batteries, charger, and hard case.', 'Main Storage · Shelf A1', 4, 4, 1, created),
        ('TOOL-METER-01', 'Digital Multimeter', 'tool',
         'Auto-ranging meter with probes for electronics troubleshooting.', 'Main Storage · Shelf A2', 8, 8, 2, created),
        ('TOOL-CALIPER-01', 'Digital Caliper', 'tool',
         'Stainless steel 150 mm caliper with metric and inch modes.', 'Main Storage · Drawer B3', 6, 6, 2, created),
        ('COMP-ARDUINO-01', 'Arduino Uno R4 WiFi', 'component',
         'Microcontroller development board with Wi-Fi and Bluetooth.', 'Main Storage · Bin C4', 10, 10, 2, created),
        ('COMP-RPI-01', 'Raspberry Pi 5 Kit', 'component',
         '8 GB board, power supply, case, microSD card, and HDMI cable.', 'Main Storage · Cabinet D2', 3, 3, 1, created),
        ('CONS-JUMPER-01', 'Jumper Wire Pack', 'consumable',
         'Mixed male/female Dupont jumper wires, 40 pieces per pack.', 'Main Storage · Bin E1', 20, 20, 5, created),
    ])


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not g.user:
            return redirect(url_for('login'))
        return view(*args, **kwargs)
    return wrapper


def staff_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not g.user:
            return redirect(url_for('login'))
        if g.user['role'] != 'ta':
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def group_order_rows(rows):
    """Collapse item-level loan or transaction rows into their cart orders."""
    grouped = {}
    for row in rows:
        keys = row.keys()
        order_id = row['order_id'] if 'order_id' in keys else None
        loan_id = row['loan_id'] if 'loan_id' in keys else row['id']
        action = row['action'] if 'action' in keys else None
        key = ('order', order_id, action) if order_id else ('loan', loan_id, action)
        if key not in grouped:
            grouped[key] = dict(row)
            grouped[key]['order_id'] = order_id
            grouped[key]['loan_id'] = loan_id
            grouped[key]['items'] = []
            grouped[key]['quantity'] = 0
        item = {'item_name': row['item_name'], 'sku': row['sku'] if 'sku' in keys else '',
                'quantity': row['quantity']}
        if 'cancelled_at' in keys:
            item['cancelled_at'] = row['cancelled_at']
        grouped[key]['items'].append(item)
        grouped[key]['quantity'] += row['quantity']
        if 'due_at' in keys and row['due_at']:
            grouped[key].setdefault('_due_dates', []).append(row['due_at'])
    result = list(grouped.values())
    for entry in result:
        entry['item_count'] = len(entry['items'])
        entry['summary'] = ', '.join(
            f"{item['item_name']} × {item['quantity']}" for item in entry['items'])
        due_dates = entry.pop('_due_dates', [])
        if due_dates:
            entry['due_at'] = min(due_dates)
        if 'cancelled_at' in entry and all(item.get('cancelled_at') for item in entry['items']):
            entry['status'] = 'cancelled'
    return result


def get_dashboard_data(connection, user):
    if user['role'] == 'ta':
        pending_dropoffs = group_order_rows(connection.execute('''
            SELECT l.*,i.name AS item_name,i.sku,i.storage_location,
                   u.name AS user_name,u.id AS borrower_id
            FROM loans l JOIN items i ON i.id=l.item_id
            JOIN users u ON u.id=l.user_id
            WHERE l.status='awaiting_dropoff' ORDER BY l.checked_out_at
        ''').fetchall())
        recent_transactions = group_order_rows(connection.execute('''
            SELECT t.*,l.status,l.due_at,l.returned_at,l.cancelled_at,l.fulfillment_method,l.order_id,
                   i.name AS item_name,i.sku,u.name AS user_name
            FROM transactions t JOIN loans l ON l.id=t.loan_id
            JOIN items i ON i.id=t.item_id JOIN users u ON u.id=t.user_id
            ORDER BY t.created_at DESC
        ''').fetchall())[:5]
        extension_requests = connection.execute('''
            SELECT r.*,u.name AS user_name,l.item_id,i.name AS item_name
            FROM loan_extension_requests r JOIN users u ON u.id=r.user_id
            LEFT JOIN loans l ON l.id=r.loan_id LEFT JOIN items i ON i.id=l.item_id
            WHERE r.status='pending' ORDER BY r.requested_at
        ''').fetchall()
        return {
            'active_items': connection.execute('SELECT COUNT(*) FROM items WHERE active=1').fetchone()[0],
            'units_out': connection.execute(
                "SELECT COALESCE(SUM(quantity),0) FROM loans WHERE status!='returned'"
            ).fetchone()[0],
            'low_stock': connection.execute('SELECT COUNT(*) FROM items WHERE active=1 AND quantity_available<=low_stock_threshold').fetchone()[0],
            'overdue': connection.execute("SELECT COUNT(DISTINCT COALESCE(order_id,-id)) FROM loans WHERE status='checked_out' AND due_at<?", (iso(utc_now()),)).fetchone()[0],
            'pending_dropoffs': pending_dropoffs,
            'extension_requests': extension_requests,
            'ready_pickups': connection.execute(
                "SELECT COUNT(DISTINCT COALESCE(order_id,-id)) FROM loans WHERE status='ready_for_pickup'"
            ).fetchone()[0],
            'recent_transactions': recent_transactions,
        }
    active_loans = connection.execute('''
            SELECT l.*, i.name AS item_name, i.storage_location
            FROM loans l JOIN items i ON i.id=l.item_id
            WHERE l.user_id=? AND l.status!='returned'
            ORDER BY CASE l.status WHEN 'ready_for_pickup' THEN 0
                     WHEN 'awaiting_dropoff' THEN 1 ELSE 2 END, l.checked_out_at DESC
        ''', (user['id'],)).fetchall()
    overdue_rows = connection.execute('''
        SELECT l.*,i.name AS item_name,i.sku,i.storage_location
        FROM loans l JOIN items i ON i.id=l.item_id
        WHERE l.user_id=? AND l.status='checked_out' AND l.due_at<?
        ORDER BY l.due_at
    ''', (user['id'], iso(utc_now()))).fetchall()
    return {
        'active_loans': group_order_rows(active_loans),
        'overdue_orders': group_order_rows(overdue_rows),
        'recent_items': connection.execute('''
            SELECT * FROM items WHERE active=1 ORDER BY created_at DESC, name LIMIT 3
        ''').fetchall(),
    }


@inventory_bp.get('/catalog')
@login_required
def catalog():
    query = request.args.get('q', '').strip()[:80]
    category = request.args.get('category', '')
    availability = request.args.get('availability', '')
    clauses = ['active=1']
    parameters = []
    if query:
        clauses.append('(name LIKE ? OR sku LIKE ? OR description LIKE ? OR storage_location LIKE ?)')
        term = f'%{query}%'
        parameters.extend([term] * 4)
    if category in {'tool', 'component', 'consumable'}:
        clauses.append('category=?')
        parameters.append(category)
    else:
        category = ''
    if availability == 'available':
        clauses.append('quantity_available>0')
    elif availability == 'unavailable':
        clauses.append('quantity_available=0')
    else:
        availability = ''
    items = g.db.execute(
        f"SELECT * FROM items WHERE {' AND '.join(clauses)} ORDER BY name", parameters
    ).fetchall()
    return render_template('catalog.html', items=items, query=query,
                           category=category, availability=availability)


@inventory_bp.get('/items/<int:item_id>')
@login_required
def item_detail(item_id):
    item = g.db.execute('SELECT * FROM items WHERE id=? AND active=1', (item_id,)).fetchone()
    if not item:
        abort(404)
    active_loan = g.db.execute('''
        SELECT * FROM loans WHERE user_id=? AND item_id=? AND status!='returned'
        ORDER BY checked_out_at DESC LIMIT 1
    ''', (g.user['id'], item_id)).fetchone()
    next_return = g.db.execute('''
        SELECT MIN(due_at) FROM loans
        WHERE item_id=? AND status='checked_out' AND due_at IS NOT NULL
    ''', (item_id,)).fetchone()[0]
    cart_data = session.get('cart', {})
    cart_quantity = int(cart_data.get(str(item_id), 0)) if isinstance(cart_data, dict) else 0
    return render_template('item_detail.html', item=item, active_loan=active_loan,
                           cart_quantity=cart_quantity, next_return=next_return)


@inventory_bp.post('/items/<int:item_id>/checkout')
@login_required
def checkout_item(item_id):
    if g.user['role'] == 'student' and g.db.execute(
            "SELECT 1 FROM loans WHERE user_id=? AND status='checked_out' AND due_at<? LIMIT 1",
            (g.user['id'], iso(utc_now()))).fetchone():
        flash('Return your overdue equipment or wait for a TA to approve your extension before requesting more items.', 'error')
        return redirect(url_for('dashboard'))
    try:
        quantity = int(request.form.get('quantity', '1'))
    except ValueError:
        quantity = 0
    if quantity < 1 or quantity > 20:
        flash('Choose a quantity between 1 and 20.', 'error')
        return redirect(url_for('inventory.item_detail', item_id=item_id))
    item = g.db.execute('SELECT * FROM items WHERE id=? AND active=1', (item_id,)).fetchone()
    if not item:
        abort(404)
    if quantity > item['quantity_available']:
        flash('That quantity is not currently available.', 'error')
        return redirect(url_for('inventory.item_detail', item_id=item_id))
    existing = g.db.execute("SELECT id FROM loans WHERE user_id=? AND item_id=? AND status!='returned'",
                            (g.user['id'], item_id)).fetchone()
    if existing:
        flash('You already have an active request for this item.', 'error')
        return redirect(url_for('inventory.loan_detail', loan_id=existing['id']))
    cart_data = session.get('cart', {})
    if not isinstance(cart_data, dict):
        cart_data = {}
    cart_data[str(item_id)] = quantity
    session['cart'] = cart_data
    flash('Added to your cart. Review your items and request checkout when ready.', 'success')
    return redirect(url_for('inventory.cart'), code=303)


@inventory_bp.get('/cart')
@login_required
def cart():
    cart_data = session.get('cart', {})
    cart_items = []
    if isinstance(cart_data, dict):
        for raw_id, quantity in cart_data.items():
            if str(raw_id).isdigit():
                item = g.db.execute('SELECT * FROM items WHERE id=? AND active=1', (int(raw_id),)).fetchone()
                if item:
                    cart_items.append({'item': item, 'quantity': int(quantity)})
    return render_template('cart.html', cart_items=cart_items)


@inventory_bp.post('/cart/items/<int:item_id>')
@login_required
def update_cart_item(item_id):
    cart_data = session.get('cart', {})
    if not isinstance(cart_data, dict):
        cart_data = {}
    if request.form.get('remove') == '1':
        cart_data.pop(str(item_id), None)
    else:
        try:
            quantity = int(request.form.get('quantity', '0'))
        except ValueError:
            quantity = 0
        item = g.db.execute('SELECT quantity_available FROM items WHERE id=? AND active=1', (item_id,)).fetchone()
        if not item or quantity < 1 or quantity > min(20, item['quantity_available']):
            flash('Choose a quantity that is currently available.', 'error')
            return redirect(url_for('inventory.cart'))
        cart_data[str(item_id)] = quantity
    session['cart'] = cart_data
    return redirect(url_for('inventory.cart'), code=303)


@inventory_bp.post('/cart/request-checkout')
@login_required
def request_cart_checkout():
    cart_data = session.get('cart', {})
    if not isinstance(cart_data, dict) or not cart_data:
        flash('Your cart is empty.', 'error')
        return redirect(url_for('inventory.cart'))
    connection = g.db
    try:
        connection.execute('BEGIN IMMEDIATE')
        if g.user['role'] == 'student' and connection.execute(
                "SELECT 1 FROM loans WHERE user_id=? AND status='checked_out' AND due_at<? LIMIT 1",
                (g.user['id'], iso(utc_now()))).fetchone():
            connection.rollback()
            flash('Return your overdue equipment or wait for a TA to approve your extension before requesting more items.', 'error')
            return redirect(url_for('inventory.cart'))
        normalized = []
        for raw_id, raw_quantity in sorted(cart_data.items(), key=lambda pair: int(pair[0])):
            if not str(raw_id).isdigit():
                raise ValueError
            item_id, quantity = int(raw_id), int(raw_quantity)
            item = connection.execute('SELECT * FROM items WHERE id=? AND active=1' + _for_update(connection),
                                      (item_id,)).fetchone()
            active_loan = connection.execute("SELECT 1 FROM loans WHERE user_id=? AND item_id=? AND status!='returned'" + _for_update(connection),
                                             (g.user['id'], item_id)).fetchone()
            if not item or quantity < 1 or quantity > 20 or quantity > item['quantity_available'] or active_loan:
                raise ValueError
            normalized.append((item, quantity))
        now = iso(utc_now())
        order_id = connection.execute('INSERT INTO orders(user_id,created_at) VALUES (?,?)',
                                      (g.user['id'], now)).lastrowid
        for item, quantity in normalized:
            loan_id = connection.execute('''
                INSERT INTO loans(user_id,item_id,quantity,status,checked_out_at,due_at,pickup_token,order_id)
                VALUES (?,?,?,'awaiting_dropoff',?,NULL,?,?)
            ''', (g.user['id'], item['id'], quantity, now, secrets.token_urlsafe(24), order_id)).lastrowid
            connection.execute('UPDATE items SET quantity_available=quantity_available-? WHERE id=?',
                               (quantity, item['id']))
            connection.execute('''INSERT INTO transactions(loan_id,user_id,item_id,action,quantity,created_at)
                                  VALUES (?,?,?,'checkout',?,?)''',
                               (loan_id, g.user['id'], item['id'], quantity, now))
        connection.commit()
    except (sqlite3.Error, ValueError):
        connection.rollback()
        flash('Your cart could not be checked out. Review item availability and any active requests, then try again.', 'error')
        return redirect(url_for('inventory.cart'))
    session['cart'] = {}
    flash('Order requested. A TA will prepare your items for pickup.', 'success')
    return redirect(url_for('inventory.order_detail', order_id=order_id), code=303)


def permitted_order(order_id):
    order = g.db.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
    if not order:
        abort(404)
    if order['user_id'] != g.user['id'] and g.user['role'] != 'ta':
        abort(403)
    items = g.db.execute('''SELECT l.*,i.name AS item_name,i.sku,i.storage_location
                            FROM loans l JOIN items i ON i.id=l.item_id
                            WHERE l.order_id=? ORDER BY i.name''', (order_id,)).fetchall()
    return order, items


@inventory_bp.get('/orders/<int:order_id>')
@login_required
def order_detail(order_id):
    order, items = permitted_order(order_id)
    extension_requests = g.db.execute('''
        SELECT r.*,i.name AS item_name FROM loan_extension_requests r
        LEFT JOIN loans l ON l.id=r.loan_id LEFT JOIN items i ON i.id=l.item_id
        WHERE r.order_id=? ORDER BY r.requested_at DESC
    ''', (order_id,)).fetchall()
    pending_extension_order = any(row['status'] == 'pending' and row['scope'] == 'order'
                                  for row in extension_requests)
    pending_extension_loan_ids = {row['loan_id'] for row in extension_requests
                                  if row['status'] == 'pending' and row['scope'] == 'item'}
    has_pending_extension = any(row['status'] == 'pending' for row in extension_requests)
    overdue_items = {item['id'] for item in items if item['status'] == 'checked_out'
                     and item['due_at'] and item['due_at'] < iso(utc_now())}
    return render_template('order_detail.html', order=order, items=items,
                           now=iso(utc_now()), is_staff=g.user['role'] == 'ta',
                           extension_requests=extension_requests, overdue_items=overdue_items,
                           pending_extension_order=pending_extension_order,
                           pending_extension_loan_ids=pending_extension_loan_ids,
                           has_pending_extension=has_pending_extension)


@inventory_bp.get('/loans')
@login_required
def loans():
    records = g.db.execute('''
        SELECT l.*, i.name AS item_name, i.sku, i.storage_location
        FROM loans l JOIN items i ON i.id=l.item_id
        WHERE l.user_id=? ORDER BY l.checked_out_at DESC
    ''', (g.user['id'],)).fetchall()
    grouped = {}
    for record in records:
        key = ('order', record['order_id']) if record['order_id'] else ('loan', record['id'])
        if key not in grouped:
            grouped[key] = {
                'order_id': record['order_id'], 'loan_id': record['id'],
                'checked_out_at': record['checked_out_at'], 'items': [],
            }
        grouped[key]['items'].append(record)
    entries = []
    for group in grouped.values():
        items = group['items']
        statuses = {item['status'] for item in items}
        group['item_count'] = len(items)
        group['quantity'] = sum(item['quantity'] for item in items)
        group['status'] = ('cancelled' if all(item['cancelled_at'] for item in items)
                           else next(iter(statuses)) if len(statuses) == 1 else 'in_progress')
        due_dates = [item['due_at'] for item in items if item['due_at']]
        group['due_at'] = min(due_dates) if due_dates else None
        group['cancelled_at'] = next((item['cancelled_at'] for item in items if item['cancelled_at']), None)
        group['returned_at'] = next((item['returned_at'] for item in items if item['returned_at']), None) \
            if group['status'] == 'returned' else None
        group['summary'] = ', '.join(item['item_name'] for item in items)
        entries.append(group)
    entries.sort(key=lambda entry: entry['checked_out_at'], reverse=True)
    return render_template('loans.html', loans=entries, now=iso(utc_now()))


def permitted_loan(loan_id):
    loan = g.db.execute('''
        SELECT l.*, i.name AS item_name, i.sku, i.storage_location,
               u.name AS user_name, u.principal,
               staff.name AS dropoff_ta_name
        FROM loans l JOIN items i ON i.id=l.item_id JOIN users u ON u.id=l.user_id
        LEFT JOIN users staff ON staff.id=l.dropoff_ta_id
        WHERE l.id=?
    ''', (loan_id,)).fetchone()
    if not loan:
        abort(404)
    if loan['user_id'] != g.user['id'] and g.user['role'] != 'ta':
        abort(403)
    return loan


@inventory_bp.get('/loans/<int:loan_id>')
@login_required
def loan_detail(loan_id):
    loan = permitted_loan(loan_id)
    if loan['order_id']:
        return redirect(url_for('inventory.order_detail', order_id=loan['order_id']))
    extension_requests = g.db.execute('''SELECT * FROM loan_extension_requests
                                         WHERE loan_id=? ORDER BY requested_at DESC''', (loan_id,)).fetchall()
    return render_template('loan_detail.html', loan=loan, now=iso(utc_now()),
                           extension_requests=extension_requests)


def locker_code(action, item_id, user_id, ta_id=None):
    """Return a hardware-readable drop-off, pickup, or return code."""
    if action not in {'D', 'P', 'R'}:
        raise ValueError('Unknown locker action.')
    if action == 'D':
        if ta_id is None:
            raise ValueError('A TA ID is required for a drop-off code.')
        return f'D-{item_id}-{user_id}-{ta_id}'
    return f'{action}-{item_id}-{user_id}'


def _qr_response(payload, filename):
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M,
                       box_size=8, border=3)
    qr.add_data(payload)
    qr.make(fit=True)
    image = qr.make_image(fill_color='#20211e', back_color='#fafaf7')
    output = BytesIO()
    image.save(output, format='PNG')
    output.seek(0)
    response = send_file(output, mimetype='image/png', download_name=filename)
    response.headers['X-SmartStorage-Code'] = payload
    return response


@inventory_bp.get('/loans/<int:loan_id>/pickup-qr.png')
@login_required
def pickup_qr(loan_id):
    loan = permitted_loan(loan_id)
    if loan['order_id']:
        order, items = permitted_order(loan['order_id'])
        if not items or any(item['status'] != 'ready_for_pickup' for item in items):
            abort(409, description='The order pickup QR becomes available after every item is ready.')
        code = f"SS1-P-{order['id']}-{order['user_id']}"
        return _qr_response(code, f"smartstorage-order-{order['id']}-pickup.png")
    if loan['status'] != 'ready_for_pickup':
        abort(409, description='The pickup QR becomes available after TA drop-off confirmation.')
    code = locker_code('P', loan['item_id'], loan['user_id'])
    return _qr_response(code, f'smartstorage-pickup-{loan_id}.png')


@inventory_bp.get('/loans/<int:loan_id>/dropoff-qr.png')
@staff_required
def dropoff_qr(loan_id):
    loan = permitted_loan(loan_id)
    if loan['order_id']:
        order, items = permitted_order(loan['order_id'])
        if not items or any(item['status'] != 'awaiting_dropoff' or item['fulfillment_method'] != 'locker' for item in items):
            abort(409, description='The order drop-off QR is available while every item is awaiting locker drop-off.')
        code = f"SS1-D-{order['id']}-{order['user_id']}-{g.user['id']}"
        return _qr_response(code, f"smartstorage-order-{order['id']}-dropoff.png")
    if loan['status'] != 'awaiting_dropoff' or loan['fulfillment_method'] != 'locker':
        abort(409, description='The TA drop-off QR is only available for a pending locker drop-off.')
    code = locker_code('D', loan['item_id'], loan['user_id'], g.user['id'])
    return _qr_response(code, f'smartstorage-dropoff-{loan_id}-ta-{g.user["id"]}.png')


@inventory_bp.get('/loans/<int:loan_id>/return-qr.png')
@login_required
def return_qr(loan_id):
    loan = permitted_loan(loan_id)
    if loan['order_id']:
        order, items = permitted_order(loan['order_id'])
        if not items or any(item['status'] != 'checked_out' for item in items):
            abort(409, description='The order return QR becomes available after every item is picked up.')
        code = f"SS1-R-{order['id']}-{order['user_id']}"
        return _qr_response(code, f"smartstorage-order-{order['id']}-return.png")
    if loan['status'] != 'checked_out':
        abort(409, description='The return QR is available after the item is picked up.')
    code = locker_code('R', loan['item_id'], loan['user_id'])
    return _qr_response(code, f'smartstorage-return-{loan_id}.png')


def process_locker_scan(connection, code):
    """Apply one authenticated locker scan and return the updated loan."""
    order_match = re.fullmatch(r'SS1-([DPR])-(\d+)-(\d+)(?:-(\d+))?', (code or '').strip().upper())
    if order_match:
        action, order_id, user_id = order_match.group(1), int(order_match.group(2)), int(order_match.group(3))
        ta_id = int(order_match.group(4)) if order_match.group(4) else None
        if (action == 'D') != (ta_id is not None):
            raise ValueError('Order drop-off codes require a TA ID; pickup and return codes do not.')
        try:
            connection.execute('BEGIN IMMEDIATE')
            if action == 'D' and not connection.execute(
                    "SELECT 1 FROM users WHERE id=? AND role='ta' AND active=1", (ta_id,)).fetchone():
                connection.rollback()
                raise ValueError('The drop-off code does not identify an active TA account.')
            required, updated = {
                'D': ('awaiting_dropoff', 'ready_for_pickup'),
                'P': ('ready_for_pickup', 'checked_out'),
                'R': ('checked_out', 'returned'),
            }[action]
            loans = connection.execute('''SELECT * FROM loans WHERE order_id=? AND user_id=? ORDER BY id''' +
                                       _for_update(connection),
                                       (order_id, user_id)).fetchall()
            if not loans or any(loan['status'] != required or
                                (action == 'D' and loan['fulfillment_method'] != 'locker') for loan in loans):
                connection.rollback()
                raise ValueError('The order is not at the required stage for this scan.')
            now_value, now = utc_now(), iso(utc_now())
            for loan in loans:
                if action == 'D':
                    connection.execute("UPDATE loans SET status=?,dropoff_confirmed_at=?,dropoff_ta_id=? WHERE id=?",
                                       (updated, now, ta_id, loan['id']))
                elif action == 'P':
                    connection.execute("UPDATE loans SET status=?,picked_up_at=?,due_at=? WHERE id=?",
                                       (updated, now, iso(now_value + timedelta(days=7)), loan['id']))
                else:
                    connection.execute("UPDATE loans SET status=?,returned_at=? WHERE id=?",
                                       (updated, now, loan['id']))
                    connection.execute('UPDATE items SET quantity_available=quantity_available+? WHERE id=?',
                                       (loan['quantity'], loan['item_id']))
                transaction_action = {'D': 'dropoff', 'P': 'pickup', 'R': 'return'}[action]
                connection.execute('''INSERT INTO transactions(loan_id,user_id,item_id,action,quantity,created_at)
                                      VALUES (?,?,?,?,?,?)''',
                                   (loan['id'], user_id, loan['item_id'], transaction_action, loan['quantity'], now))
            connection.commit()
        except sqlite3.Error:
            connection.rollback()
            raise
        return connection.execute('SELECT * FROM loans WHERE order_id=? ORDER BY id LIMIT 1', (order_id,)).fetchone()
    match = re.fullmatch(r'([DPR])-(\d+)-(\d+)(?:-(\d+))?', (code or '').strip().upper())
    if not match:
        raise ValueError('Use D-ITEM_ID-STUDENT_ID-TA_ID, P-ITEM_ID-USER_ID, or R-ITEM_ID-USER_ID.')
    action, item_id, user_id = match.group(1), int(match.group(2)), int(match.group(3))
    ta_id = int(match.group(4)) if match.group(4) else None
    if (action == 'D') != (ta_id is not None):
        raise ValueError('Drop-off codes require a TA ID; pickup and return codes do not.')
    try:
        connection.execute('BEGIN IMMEDIATE')
        if action == 'D':
            ta = connection.execute('''
                SELECT id FROM users WHERE id=? AND role='ta' AND active=1
            ''', (ta_id,)).fetchone()
            if not ta:
                connection.rollback()
                raise ValueError('The drop-off code does not identify an active TA account.')
            loan = connection.execute('''
                SELECT * FROM loans
                WHERE item_id=? AND user_id=? AND status='awaiting_dropoff'
                      AND fulfillment_method='locker'
                ORDER BY id DESC LIMIT 1
            ''' + _for_update(connection), (item_id, user_id)).fetchone()
        else:
            required_status = 'ready_for_pickup' if action == 'P' else 'checked_out'
            loan = connection.execute('''
                SELECT * FROM loans WHERE item_id=? AND user_id=? AND status=?
                ORDER BY id DESC LIMIT 1
            ''' + _for_update(connection), (item_id, user_id, required_status)).fetchone()
        if not loan:
            connection.rollback()
            expected = {'D': 'waiting for locker drop-off', 'P': 'ready for pickup',
                        'R': 'currently picked up'}[action]
            raise ValueError(f'No matching loan is {expected}.')
        now_value = utc_now()
        now = iso(now_value)
        if action == 'D':
            connection.execute('''
                UPDATE loans SET status='ready_for_pickup',dropoff_confirmed_at=?,
                    dropoff_ta_id=? WHERE id=?
            ''', (now, ta_id, loan['id']))
            transaction_action = 'dropoff'
        elif action == 'P':
            connection.execute('''
                UPDATE loans SET status='checked_out',picked_up_at=?,due_at=? WHERE id=?
            ''', (now, iso(now_value + timedelta(days=7)), loan['id']))
            transaction_action = 'pickup'
        else:
            connection.execute('''
                UPDATE loans SET status='returned',returned_at=? WHERE id=?
            ''', (now, loan['id']))
            connection.execute('''
                UPDATE items SET quantity_available=quantity_available+? WHERE id=?
            ''', (loan['quantity'], loan['item_id']))
            transaction_action = 'return'
        connection.execute('''
            INSERT INTO transactions(loan_id,user_id,item_id,action,quantity,created_at)
            VALUES (?,?,?,?,?,?)
        ''', (loan['id'], loan['user_id'], loan['item_id'], transaction_action,
              loan['quantity'], now))
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise
    return connection.execute('SELECT * FROM loans WHERE id=?', (loan['id'],)).fetchone()


@inventory_bp.post('/api/locker/scan')
def locker_scan():
    expected_key = current_app.config.get('LOCKER_API_KEY', '')
    supplied_key = request.headers.get('X-Locker-Key', '')
    if not expected_key:
        return jsonify(error='Locker API is not configured.'), 503
    if not secrets.compare_digest(supplied_key, expected_key):
        return jsonify(error='Locker authentication failed.'), 401
    payload = request.get_json(silent=True) or {}
    try:
        loan = process_locker_scan(g.db, payload.get('code', ''))
    except ValueError as error:
        return jsonify(error=str(error)), 409
    return jsonify(loan_id=loan['id'], order_id=loan['order_id'], status=loan['status'])


@inventory_bp.post('/admin/loans/<int:loan_id>/select-manual-checkout')
@staff_required
def select_manual_checkout(loan_id):
    connection = g.db
    try:
        connection.execute('BEGIN IMMEDIATE')
        loan = connection.execute('SELECT * FROM loans WHERE id=?' + _for_update(connection), (loan_id,)).fetchone()
        if not loan:
            connection.rollback()
            abort(404)
        order_loans = (connection.execute('SELECT * FROM loans WHERE order_id=?' + _for_update(connection), (loan['order_id'],)).fetchall()
                       if loan['order_id'] else [loan])
        if any(row['status'] != 'awaiting_dropoff' or row['fulfillment_method'] != 'locker' for row in order_loans):
            connection.rollback()
            flash('This checkout can no longer switch to a manual handoff.', 'error')
            return redirect(url_for('inventory.loan_detail', loan_id=loan_id))
        now = iso(utc_now())
        connection.executemany("UPDATE loans SET fulfillment_method='manual',manual_selected_at=? WHERE id=?",
                               [(now, row['id']) for row in order_loans])
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise
    flash('Manual checkout selected. Confirm the face-to-face handoff when the student receives the item.',
          'success')
    return redirect(url_for('inventory.loan_detail', loan_id=loan_id), code=303)


@inventory_bp.post('/admin/loans/<int:loan_id>/cancel')
@login_required
def cancel_checkout_request(loan_id):
    connection = g.db
    try:
        connection.execute('BEGIN IMMEDIATE')
        loan = connection.execute('SELECT * FROM loans WHERE id=?' + _for_update(connection), (loan_id,)).fetchone()
        if not loan:
            connection.rollback()
            abort(404)
        if loan['user_id'] != g.user['id'] and g.user['role'] != 'ta':
            connection.rollback()
            abort(403)
        order_loans = (connection.execute('SELECT * FROM loans WHERE order_id=?' + _for_update(connection), (loan['order_id'],)).fetchall()
                       if loan['order_id'] else [loan])
        if any(row['status'] != 'awaiting_dropoff' or row['cancelled_at'] for row in order_loans):
            connection.rollback()
            flash('Only a request that is still waiting for TA handoff can be cancelled.', 'error')
            return redirect(url_for('inventory.order_detail', order_id=loan['order_id']) if loan['order_id'] else url_for('inventory.loan_detail', loan_id=loan_id))
        now = iso(utc_now())
        for order_loan in order_loans:
            connection.execute('UPDATE items SET quantity_available=quantity_available+? WHERE id=?',
                               (order_loan['quantity'], order_loan['item_id']))
            connection.execute('''UPDATE loans SET status='returned',cancelled_at=?,cancelled_by=?
                                  WHERE id=?''', (now, g.user['id'], order_loan['id']))
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise
    flash('Checkout request cancelled and reserved inventory restored.', 'success')
    return redirect(url_for('inventory.order_detail', order_id=loan['order_id']) if loan['order_id'] else url_for('inventory.loan_detail', loan_id=loan_id), code=303)


def _create_extension_request(order_id=None, loan_id=None):
    if g.user['role'] != 'student':
        abort(403)
    if order_id:
        order, items = permitted_order(order_id)
        if order['user_id'] != g.user['id']:
            abort(403)
        scope = request.form.get('scope', 'order')
        if scope == 'order':
            targets = [item for item in items if item['status'] == 'checked_out']
            overdue = [item for item in targets if item['due_at'] and item['due_at'] < iso(utc_now())]
            target_loan_id = None
        elif scope == 'item':
            try:
                target_loan_id = int(request.form.get('loan_id', ''))
            except ValueError:
                abort(400)
            targets = [item for item in items if item['id'] == target_loan_id
                       and item['status'] == 'checked_out']
            overdue = [item for item in targets if item['due_at'] and item['due_at'] < iso(utc_now())]
        else:
            abort(400)
        redirect_to = url_for('inventory.order_detail', order_id=order_id)
    else:
        loan = permitted_loan(loan_id)
        scope = 'item'
        target_loan_id = loan_id
        targets = [loan] if loan['status'] == 'checked_out' else []
        overdue = [loan] if targets and loan['due_at'] and loan['due_at'] < iso(utc_now()) else []
        order_id = None
        redirect_to = url_for('inventory.loan_detail', loan_id=loan_id)
    if not overdue:
        flash('An extension can be requested only for an overdue item that is still checked out.', 'error')
        return redirect(redirect_to)
    pending_sql = "SELECT 1 FROM loan_extension_requests WHERE status='pending' AND "
    if scope == 'order':
        pending = g.db.execute(pending_sql + 'order_id=?', (order_id,)).fetchone()
    else:
        pending = g.db.execute(pending_sql + '(loan_id=? OR (order_id=? AND scope=\'order\'))',
                                (target_loan_id, order_id)).fetchone() if order_id else g.db.execute(
                                    pending_sql + 'loan_id=?', (target_loan_id,)).fetchone()
    if pending:
        flash('An extension request for this item or order is already waiting for a TA.', 'error')
        return redirect(redirect_to)
    g.db.execute('''INSERT INTO loan_extension_requests
                    (order_id,loan_id,user_id,scope,status,requested_at)
                    VALUES (?,?,?,?,'pending',?)''',
                 (order_id, target_loan_id, g.user['id'], scope, iso(utc_now())))
    g.db.commit()
    flash('Your 7-day extension request was sent to a TA.', 'success')
    return redirect(redirect_to, code=303)


@inventory_bp.post('/orders/<int:order_id>/extensions')
@login_required
def request_order_extension(order_id):
    return _create_extension_request(order_id=order_id)


@inventory_bp.post('/loans/<int:loan_id>/extensions')
@login_required
def request_loan_extension(loan_id):
    return _create_extension_request(loan_id=loan_id)


@inventory_bp.post('/admin/extension-requests/<int:request_id>/<decision>')
@staff_required
def resolve_extension_request(request_id, decision):
    if decision not in {'approve', 'deny'}:
        abort(404)
    connection = g.db
    try:
        connection.execute('BEGIN IMMEDIATE')
        extension = connection.execute('SELECT * FROM loan_extension_requests WHERE id=?' + _for_update(connection),
                                       (request_id,)).fetchone()
        if not extension:
            connection.rollback()
            abort(404)
        if extension['status'] != 'pending':
            connection.rollback()
            flash('That extension request has already been handled.', 'error')
            return redirect(url_for('inventory.admin_dashboard'))
        if decision == 'approve':
            if extension['scope'] == 'order':
                targets = connection.execute("SELECT id FROM loans WHERE order_id=? AND status='checked_out'" + _for_update(connection),
                                             (extension['order_id'],)).fetchall()
            else:
                targets = connection.execute("SELECT id FROM loans WHERE id=? AND status='checked_out'" + _for_update(connection),
                                             (extension['loan_id'],)).fetchall()
            if not targets:
                connection.execute("UPDATE loan_extension_requests SET status='cancelled',resolved_at=?,resolved_by=? WHERE id=?",
                                   (iso(utc_now()), g.user['id'], request_id))
                connection.commit()
                flash('The loan was already returned, so that extension request was closed.', 'error')
                return redirect(url_for('inventory.admin_dashboard'))
            new_due = iso(utc_now() + timedelta(days=7))
            connection.executemany('UPDATE loans SET due_at=? WHERE id=?',
                                   [(new_due, target['id']) for target in targets])
            status = 'approved'
        else:
            status = 'denied'
        connection.execute('UPDATE loan_extension_requests SET status=?,resolved_at=?,resolved_by=? WHERE id=?',
                           (status, iso(utc_now()), g.user['id'], request_id))
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise
    flash('Extension approved for 7 days.' if decision == 'approve' else 'Extension request denied.', 'success')
    return redirect(url_for('inventory.admin_dashboard'), code=303)


@inventory_bp.post('/admin/loans/<int:loan_id>/confirm-manual-handoff')
@staff_required
def confirm_manual_handoff(loan_id):
    connection = g.db
    try:
        connection.execute('BEGIN IMMEDIATE')
        loan = connection.execute('SELECT * FROM loans WHERE id=?' + _for_update(connection), (loan_id,)).fetchone()
        if not loan:
            connection.rollback()
            abort(404)
        order_loans = (connection.execute('SELECT * FROM loans WHERE order_id=?' + _for_update(connection), (loan['order_id'],)).fetchall()
                       if loan['order_id'] else [loan])
        if any(row['status'] != 'awaiting_dropoff' or row['fulfillment_method'] != 'manual' for row in order_loans):
            connection.rollback()
            flash('This checkout is not waiting for a manual handoff.', 'error')
            return redirect(url_for('inventory.loan_detail', loan_id=loan_id))
        now_value = utc_now()
        now = iso(now_value)
        for order_loan in order_loans:
            connection.execute('''
                UPDATE loans SET status='checked_out',dropoff_confirmed_at=?,dropoff_ta_id=?,
                    picked_up_at=?,due_at=? WHERE id=?
            ''', (now, g.user['id'], now, iso(now_value + timedelta(days=7)), order_loan['id']))
            connection.execute('''
                INSERT INTO transactions(loan_id,user_id,item_id,action,quantity,created_at)
                VALUES (?,?,?,'dropoff',?,?)
            ''', (order_loan['id'], order_loan['user_id'], order_loan['item_id'], order_loan['quantity'], now))
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        raise
    flash('Face-to-face handoff confirmed. The student return QR is now active.', 'success')
    return redirect(url_for('inventory.loan_detail', loan_id=loan_id), code=303)


@inventory_bp.get('/admin')
@staff_required
def admin_dashboard():
    summary = get_dashboard_data(g.db, g.user)
    return render_template('admin/dashboard.html', **summary)


@inventory_bp.get('/admin/items')
@staff_required
def admin_items():
    items = g.db.execute('SELECT * FROM items ORDER BY active DESC, name').fetchall()
    return render_template('admin/items.html', items=items)


def item_form_values():
    values = {
        'sku': request.form.get('sku', '').strip().upper(),
        'name': request.form.get('name', '').strip(),
        'category': request.form.get('category', ''),
        'description': request.form.get('description', '').strip(),
        'storage_location': request.form.get('storage_location', '').strip(),
        'active': 1 if request.form.get('active') == '1' else 0,
    }
    try:
        values['quantity_total'] = int(request.form.get('quantity_total', ''))
        values['quantity_available'] = int(request.form.get('quantity_available', ''))
        values['low_stock_threshold'] = int(request.form.get('low_stock_threshold', ''))
    except ValueError:
        return values, 'Quantities and thresholds must be whole numbers.'
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9_-]{2,39}', values['sku']):
        return values, 'SKU must contain 3–40 letters, numbers, hyphens, or underscores.'
    if not 2 <= len(values['name']) <= 100:
        return values, 'Item name must contain 2–100 characters.'
    if values['category'] not in {'tool', 'component', 'consumable'}:
        return values, 'Choose a valid category.'
    if not 2 <= len(values['storage_location']) <= 120:
        return values, 'Storage location must contain 2–120 characters.'
    if not 0 <= values['quantity_available'] <= values['quantity_total'] <= 100000:
        return values, 'Available quantity must be between zero and total quantity.'
    if not 0 <= values['low_stock_threshold'] <= 100000:
        return values, 'Low-stock threshold must be zero or greater.'
    return values, None


@inventory_bp.route('/admin/items/new', methods=['GET', 'POST'])
@staff_required
def admin_item_new():
    if request.method == 'GET':
        return render_template('admin/item_form.html', item=None)
    values, error = item_form_values()
    if error:
        return render_template('admin/item_form.html', item=values, error=error), 400
    try:
        g.db.execute('''
            INSERT INTO items(sku,name,category,description,storage_location,quantity_total,
                              quantity_available,low_stock_threshold,active,created_at)
            VALUES (:sku,:name,:category,:description,:storage_location,:quantity_total,
                    :quantity_available,:low_stock_threshold,:active,:created_at)
        ''', {**values, 'created_at': iso(utc_now())})
        g.db.commit()
    except sqlite3.IntegrityError:
        g.db.rollback()
        return render_template('admin/item_form.html', item=values,
                               error='That SKU is already in use.'), 400
    flash('Item added to inventory.', 'success')
    return redirect(url_for('inventory.admin_items'), code=303)


@inventory_bp.route('/admin/items/<int:item_id>/edit', methods=['GET', 'POST'])
@staff_required
def admin_item_edit(item_id):
    item = g.db.execute('SELECT * FROM items WHERE id=?', (item_id,)).fetchone()
    if not item:
        abort(404)
    if request.method == 'GET':
        return render_template('admin/item_form.html', item=item)
    values, error = item_form_values()
    outstanding = g.db.execute("SELECT COALESCE(SUM(quantity),0) FROM loans WHERE item_id=? AND status!='returned'",
                               (item_id,)).fetchone()[0]
    if not error and values.get('quantity_total', -1) - values.get('quantity_available', -1) < outstanding:
        error = f'Inventory must account for {outstanding} unit(s) currently checked out.'
    if error:
        return render_template('admin/item_form.html', item={**values, 'id': item_id}, error=error), 400
    try:
        g.db.execute('''
            UPDATE items SET sku=:sku,name=:name,category=:category,description=:description,
                storage_location=:storage_location,quantity_total=:quantity_total,
                quantity_available=:quantity_available,low_stock_threshold=:low_stock_threshold,
                active=:active WHERE id=:id
        ''', {**values, 'id': item_id})
        g.db.commit()
    except sqlite3.IntegrityError:
        g.db.rollback()
        return render_template('admin/item_form.html', item={**values, 'id': item_id},
                               error='That SKU is already in use.'), 400
    flash('Inventory item updated.', 'success')
    return redirect(url_for('inventory.admin_items'), code=303)


@inventory_bp.get('/admin/transactions')
@staff_required
def admin_transactions():
    clauses = ['1=1']
    parameters = []
    action = request.args.get('action', '')
    query = request.args.get('q', '').strip()[:80]
    date_from = request.args.get('from', '')
    date_to = request.args.get('to', '')
    if action in {'checkout', 'dropoff', 'pickup', 'return'}:
        clauses.append('t.action=?')
        parameters.append(action)
    else:
        action = ''
    if query:
        clauses.append('(i.name LIKE ? OR i.sku LIKE ? OR u.name LIKE ? OR u.principal LIKE ?)')
        parameters.extend([f'%{query}%'] * 4)
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', date_from):
        clauses.append('t.created_at>=?')
        parameters.append(date_from + 'T00:00:00Z')
    else:
        date_from = ''
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', date_to):
        clauses.append('t.created_at<?')
        parameters.append(date_to + 'T23:59:59Z')
    else:
        date_to = ''
    transactions = g.db.execute(f'''
        SELECT t.*,l.status,l.due_at,l.returned_at,l.cancelled_at,l.fulfillment_method,l.order_id,
               i.name AS item_name,i.sku,
               u.name AS user_name,u.principal
        FROM transactions t JOIN loans l ON l.id=t.loan_id
        JOIN items i ON i.id=t.item_id JOIN users u ON u.id=t.user_id
        WHERE {' AND '.join(clauses)} ORDER BY t.created_at DESC
    ''', parameters).fetchall()
    transactions = group_order_rows(transactions)[:250]
    return render_template('admin/transactions.html', transactions=transactions,
                           action=action, query=query, date_from=date_from, date_to=date_to)


@inventory_bp.get('/admin/alerts')
@staff_required
def admin_alerts():
    low_stock = g.db.execute('''
        SELECT * FROM items WHERE active=1 AND quantity_available<=low_stock_threshold
        ORDER BY quantity_available, name
    ''').fetchall()
    overdue = g.db.execute('''
        SELECT l.*,i.name AS item_name,i.sku,u.name AS user_name,u.principal
        FROM loans l JOIN items i ON i.id=l.item_id JOIN users u ON u.id=l.user_id
        WHERE l.status='checked_out' AND l.due_at<? ORDER BY l.due_at
    ''', (iso(utc_now()),)).fetchall()
    overdue = group_order_rows(overdue)
    return render_template('admin/alerts.html', low_stock=low_stock, overdue=overdue,
                           now=iso(utc_now()))


@inventory_bp.get('/admin/users')
@staff_required
def admin_users():
    users = g.db.execute('''
        SELECT u.*,COUNT(DISTINCT CASE WHEN l.status!='returned'
                    THEN COALESCE(l.order_id,-l.id) END) AS active_orders
        FROM users u LEFT JOIN loans l ON l.user_id=u.id
        GROUP BY u.id ORDER BY u.active DESC,u.name
    ''').fetchall()
    return render_template('admin/users.html', users=users)


@inventory_bp.post('/admin/users/<int:user_id>')
@staff_required
def admin_user_update(user_id):
    target = g.db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
    if not target:
        abort(404)
    role = request.form.get('role', '')
    active = 1 if request.form.get('active') == '1' else 0
    if role not in {'student', 'ta'}:
        abort(400, description='Choose a valid role.')
    if target['id'] == g.user['id'] and (role != 'ta' or not active):
        flash('You cannot remove your own staff access or deactivate your account.', 'error')
        return redirect(url_for('inventory.admin_users'))
    if target['role'] == 'ta' and (role != 'ta' or not active):
        active_staff = g.db.execute("SELECT COUNT(*) FROM users WHERE role='ta' AND active=1").fetchone()[0]
        if active_staff <= 1:
            flash('At least one active staff account is required.', 'error')
            return redirect(url_for('inventory.admin_users'))
    g.db.execute('UPDATE users SET role=?,active=? WHERE id=?', (role, active, user_id))
    if not active:
        g.db.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))
    g.db.commit()
    flash('User access updated.', 'success')
    return redirect(url_for('inventory.admin_users'), code=303)
