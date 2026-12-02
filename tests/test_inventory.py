import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app


class InventoryWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp_root = Path(__file__).resolve().parents[1] / 'instance'
        temp_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=temp_root)
        self.database = str(Path(self.temp.name) / 'inventory.sqlite')
        self.app = create_app({'TESTING': True, 'SECRET_KEY': 'test-secret-only',
                               'DATABASE': self.database, 'SAML_SETTINGS_PATH': '',
                               'LOCAL_AUTH_ENABLED': True, 'SEED_DEMO_DATA': True,
                               'LOCKER_API_KEY': 'locker-test-key'})
        self.client = self.app.test_client()
        self.register_and_login('student', 'Student User')

    def tearDown(self):
        self.temp.cleanup()

    def csrf(self, path='/dashboard'):
        page = self.client.get(path).get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def register_and_login(self, username, name):
        token = self.csrf('/register')
        self.client.post('/register', data={'csrf_token': token, 'username': username,
                         'name': name, 'password': 'prototype-123',
                         'confirm_password': 'prototype-123'})
        token = self.csrf('/login')
        self.client.post('/auth/local/login', data={'csrf_token': token,
                         'username': username, 'password': 'prototype-123'})

    def logout(self):
        self.client.post('/logout', data={'csrf_token': self.csrf()})

    def item(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute('SELECT * FROM items ORDER BY id LIMIT 1').fetchone()

    def test_catalog_search_and_item_details(self):
        self.assertIn(b'Cordless Drill Kit', self.client.get('/catalog?q=drill').data)
        self.assertNotIn(b'Raspberry Pi 5 Kit', self.client.get('/catalog?q=drill').data)
        item = self.item()
        response = self.client.get(f"/items/{item['id']}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(item['name'].encode(), response.data)

    def test_staged_dropoff_pickup_and_return_qr_workflow(self):
        item = self.item()
        response = self.client.post(f"/items/{item['id']}/checkout",
                                    data={'csrf_token': self.csrf(f"/items/{item['id']}"), 'quantity': '2'})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['Location'], '/cart')
        response = self.client.post('/cart/request-checkout',
                                    data={'csrf_token': self.csrf('/cart')})
        loan_url = response.headers['Location']
        order_id = int(loan_url.rsplit('/', 1)[1])
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            loan_id = connection.execute('SELECT id FROM loans WHERE order_id=?', (order_id,)).fetchone()[0]
            available = connection.execute('SELECT quantity_available FROM items WHERE id=?',
                                           (item['id'],)).fetchone()[0]
            self.assertEqual(available, item['quantity_available'] - 2)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM transactions').fetchone()[0], 1)
            loan = connection.execute('SELECT * FROM loans WHERE id=?', (loan_id,)).fetchone()
            user_id = loan['user_id']
            self.assertEqual(loan['status'], 'awaiting_dropoff')
            self.assertEqual(loan['fulfillment_method'], 'locker')
            self.assertIsNone(loan['due_at'])
        self.assertEqual(self.client.get(f'/loans/{loan_id}/pickup-qr.png').status_code, 409)
        self.assertEqual(self.client.get(f'/loans/{loan_id}/dropoff-qr.png').status_code, 403)
        student_page = self.client.get(loan_url).data
        self.assertNotIn(b'TA order drop-off QR', student_page)

        self.logout()
        self.register_and_login('staff', 'Staff User')
        runner = self.app.test_cli_runner()
        self.assertEqual(runner.invoke(args=['set-role', 'local:staff', 'ta']).exit_code, 0)
        self.logout()
        token = self.csrf('/login')
        self.client.post('/auth/local/login', data={'csrf_token': token,
                         'username': 'staff', 'password': 'prototype-123'})
        with closing(sqlite3.connect(self.database)) as connection:
            staff_id = connection.execute(
                "SELECT id FROM users WHERE principal='local:staff'"
            ).fetchone()[0]
        dropoff_qr = self.client.get(f'/loans/{loan_id}/dropoff-qr.png')
        self.assertEqual(dropoff_qr.status_code, 200)
        self.assertEqual(dropoff_qr.headers['X-SmartStorage-Code'],
                         f"SS1-D-{order_id}-{user_id}-{staff_id}")
        invalid_ta = self.client.post('/api/locker/scan',
            json={'code': f"SS1-D-{order_id}-{user_id}-{user_id}"},
            headers={'X-Locker-Key': 'locker-test-key'})
        self.assertEqual(invalid_ta.status_code, 409)
        dropoff = self.client.post('/api/locker/scan',
            json={'code': f"SS1-D-{order_id}-{user_id}-{staff_id}"},
            headers={'X-Locker-Key': 'locker-test-key'})
        self.assertEqual(dropoff.status_code, 200)
        self.assertEqual(dropoff.json['status'], 'ready_for_pickup')

        self.logout()
        token = self.csrf('/login')
        self.client.post('/auth/local/login', data={'csrf_token': token,
                         'username': 'student', 'password': 'prototype-123'})
        pickup_qr = self.client.get(f'/loans/{loan_id}/pickup-qr.png')
        self.assertEqual(pickup_qr.status_code, 200)
        self.assertEqual(pickup_qr.headers['X-SmartStorage-Code'], f"SS1-P-{order_id}-{user_id}")
        self.assertGreater(len(pickup_qr.data), 500)
        self.assertEqual(self.client.get(f'/loans/{loan_id}/return-qr.png').status_code, 409)

        pickup = self.client.post('/api/locker/scan', json={'code': f"SS1-P-{order_id}-{user_id}"},
                                  headers={'X-Locker-Key': 'locker-test-key'})
        self.assertEqual(pickup.status_code, 200)
        self.assertEqual(pickup.json['status'], 'checked_out')
        return_qr = self.client.get(f'/loans/{loan_id}/return-qr.png')
        self.assertEqual(return_qr.status_code, 200)
        self.assertEqual(return_qr.headers['X-SmartStorage-Code'], f"SS1-R-{order_id}-{user_id}")
        self.assertNotEqual(pickup_qr.data, return_qr.data)
        returned = self.client.post('/api/locker/scan', json={'code': f"SS1-R-{order_id}-{user_id}"},
                                    headers={'X-Locker-Key': 'locker-test-key'})
        self.assertEqual(returned.status_code, 200)
        self.assertEqual(returned.json['status'], 'returned')
        duplicate = self.client.post('/api/locker/scan', json={'code': f"SS1-R-{order_id}-{user_id}"},
                                     headers={'X-Locker-Key': 'locker-test-key'})
        self.assertEqual(duplicate.status_code, 409)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute('SELECT quantity_available FROM items WHERE id=?',
                                                (item['id'],)).fetchone()[0], item['quantity_available'])
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM transactions').fetchone()[0], 4)

    def test_manual_checkout_skips_dropoff_and_pickup_scans(self):
        item = self.item()
        response = self.client.post(f"/items/{item['id']}/checkout",
                                    data={'csrf_token': self.csrf(f"/items/{item['id']}"),
                                          'quantity': '1'})
        self.assertEqual(response.headers['Location'], '/cart')
        response = self.client.post('/cart/request-checkout',
                                    data={'csrf_token': self.csrf('/cart')})
        loan_url = response.headers['Location']
        order_id = int(loan_url.rsplit('/', 1)[1])
        with closing(sqlite3.connect(self.database)) as connection:
            loan_id = connection.execute('SELECT id FROM loans WHERE order_id=?', (order_id,)).fetchone()[0]
            student_id = connection.execute(
                "SELECT id FROM users WHERE principal='local:student'"
            ).fetchone()[0]
        token = self.csrf(loan_url)
        self.assertEqual(self.client.post(f'/admin/loans/{loan_id}/select-manual-checkout',
                                         data={'csrf_token': token}).status_code, 403)

        self.logout()
        self.register_and_login('staff', 'Staff User')
        runner = self.app.test_cli_runner()
        self.assertEqual(runner.invoke(args=['set-role', 'local:staff', 'ta']).exit_code, 0)
        self.logout()
        token = self.csrf('/login')
        self.client.post('/auth/local/login', data={'csrf_token': token,
                         'username': 'staff', 'password': 'prototype-123'})
        with closing(sqlite3.connect(self.database)) as connection:
            staff_id = connection.execute(
                "SELECT id FROM users WHERE principal='local:staff'"
            ).fetchone()[0]

        token = self.csrf(loan_url)
        selected = self.client.post(f'/admin/loans/{loan_id}/select-manual-checkout',
                                    data={'csrf_token': token})
        self.assertEqual(selected.status_code, 303)
        self.assertEqual(self.client.get(f'/loans/{loan_id}/dropoff-qr.png').status_code, 409)
        self.assertIn(b'Confirm manual handoff', self.client.get(loan_url).data)
        token = self.csrf(loan_url)
        confirmed = self.client.post(f'/admin/loans/{loan_id}/confirm-manual-handoff',
                                     data={'csrf_token': token})
        self.assertEqual(confirmed.status_code, 303)

        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            loan = connection.execute('SELECT * FROM loans WHERE id=?', (loan_id,)).fetchone()
            self.assertEqual(loan['status'], 'checked_out')
            self.assertEqual(loan['fulfillment_method'], 'manual')
            self.assertEqual(loan['dropoff_ta_id'], staff_id)
            self.assertIsNotNone(loan['due_at'])
            self.assertIsNone(loan['returned_at'])

        self.logout()
        token = self.csrf('/login')
        self.client.post('/auth/local/login', data={'csrf_token': token,
                         'username': 'student', 'password': 'prototype-123'})
        page = self.client.get(loan_url).data
        self.assertIn(b'Order return QR code', page)
        self.assertNotIn(b'Order pickup QR code', page)
        return_qr = self.client.get(f'/loans/{loan_id}/return-qr.png')
        self.assertEqual(return_qr.headers['X-SmartStorage-Code'],
                         f"SS1-R-{order_id}-{student_id}")
        returned = self.client.post('/api/locker/scan',
            json={'code': f"SS1-R-{order_id}-{student_id}"},
            headers={'X-Locker-Key': 'locker-test-key'})
        self.assertEqual(returned.status_code, 200)
        self.assertEqual(returned.json['status'], 'returned')
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                'SELECT quantity_available FROM items WHERE id=?', (item['id'],)
            ).fetchone()[0], item['quantity_available'])
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM transactions').fetchone()[0], 3)

    def test_locker_api_requires_key_and_valid_code(self):
        self.assertEqual(self.client.post('/api/locker/scan', json={'code': 'P-1-1'}).status_code, 401)
        response = self.client.post('/api/locker/scan', json={'code': 'invalid'},
                                    headers={'X-Locker-Key': 'locker-test-key'})
        self.assertEqual(response.status_code, 409)

    def test_cannot_checkout_more_than_available(self):
        item = self.item()
        response = self.client.post(f"/items/{item['id']}/checkout",
                                    data={'csrf_token': self.csrf(f"/items/{item['id']}"),
                                          'quantity': str(item['quantity_available'] + 1)})
        self.assertEqual(response.status_code, 302)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM loans').fetchone()[0], 0)

    def test_student_cannot_access_admin_or_other_users_loan(self):
        self.assertEqual(self.client.get('/admin').status_code, 403)
        item = self.item()
        with closing(sqlite3.connect(self.database)) as connection:
            other_id = connection.execute("INSERT INTO users(principal,name,email,password_hash) VALUES ('local:other','Other User','',NULL)").lastrowid
            loan_id = connection.execute('''INSERT INTO loans(user_id,item_id,quantity,status,checked_out_at,due_at,pickup_token)
                VALUES (?, ?, 1, 'checked_out', '2026-01-01T00:00:00Z', '2026-01-08T00:00:00Z', 'abcdefghijklmnopqrstuvwxyz')''',
                (other_id, item['id'])).lastrowid
            connection.commit()
        self.assertEqual(self.client.get(f'/loans/{loan_id}').status_code, 403)
        self.assertEqual(self.client.get(f'/loans/{loan_id}/return-qr.png').status_code, 403)

    def test_ta_inventory_and_user_management(self):
        self.logout()
        self.register_and_login('staff', 'Staff User')
        runner = self.app.test_cli_runner()
        self.assertEqual(runner.invoke(args=['set-role', 'local:staff', 'ta']).exit_code, 0)
        self.logout()
        token = self.csrf('/login')
        self.client.post('/auth/local/login', data={'csrf_token': token,
                         'username': 'staff', 'password': 'prototype-123'})
        self.assertEqual(self.client.get('/admin').status_code, 200)
        token = self.csrf('/admin/items/new')
        response = self.client.post('/admin/items/new', data={
            'csrf_token': token, 'sku': 'TOOL-TEST-01', 'name': 'Test Fixture',
            'category': 'tool', 'description': 'A test inventory fixture.',
            'storage_location': 'Lab Shelf T1', 'quantity_total': '2',
            'quantity_available': '2', 'low_stock_threshold': '1', 'active': '1'})
        self.assertEqual(response.status_code, 303)
        self.assertIn(b'Test Fixture', self.client.get('/admin/items').data)
        with closing(sqlite3.connect(self.database)) as connection:
            student_id = connection.execute("SELECT id FROM users WHERE principal='local:student'").fetchone()[0]
        token = self.csrf('/admin/users')
        response = self.client.post(f'/admin/users/{student_id}', data={
            'csrf_token': token, 'role': 'student'})
        self.assertEqual(response.status_code, 303)
        with closing(sqlite3.connect(self.database)) as connection:
            active = connection.execute('SELECT active FROM users WHERE id=?', (student_id,)).fetchone()[0]
            self.assertEqual(active, 0)


if __name__ == '__main__':
    unittest.main()
