"""Order QR + local HTTP bridge tests. Optional real ESP32 via LOCKER_TEST_PORT."""
from contextlib import closing, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
from werkzeug.serving import make_server

from app import create_app
from scripts.locker_demo import Board, ScanGate, process_code, submit_scan, main
from firmware.locker_demo.board_config import INDICATOR_PIN


class USBBridgeSafetyTests(unittest.TestCase):
    def test_close_cli_works_without_camera_api_key_or_database(self):
        with patch('sys.argv', ['locker_demo.py', '--close']), \
                patch('scripts.locker_demo.find_port', return_value='COM5'), \
                patch('scripts.locker_demo.Board') as constructor, \
                patch('scripts.locker_demo.locker_key') as key, \
                patch('scripts.locker_demo.submit_scan') as submit, \
                patch('scripts.locker_demo.camera_loop') as camera, \
                redirect_stdout(StringIO()) as output:
            constructor.return_value.exchange.return_value = {'result': 'lock unopen'}
            self.assertEqual(main(), 0)
        constructor.return_value.exchange.assert_any_call('decision', False)
        constructor.return_value.close.assert_called_once()
        key.assert_not_called()
        submit.assert_not_called()
        camera.assert_not_called()
        self.assertEqual(output.getvalue().strip(), 'lock unopen')

    def test_continuous_qr_is_suppressed_until_removed(self):
        gate = ScanGate()
        self.assertTrue(gate.accept('SS1-P-1-2', 0))
        self.assertFalse(gate.accept('SS1-P-1-2', 0.5))
        self.assertFalse(gate.accept('SS1-P-1-2', 1.5))
        self.assertTrue(gate.accept('SS1-P-1-2', 3.1))
        self.assertTrue(gate.accept('SS1-R-1-2', 3.2))

    def test_disconnected_board_does_not_submit_or_change_database(self):
        board = Mock()
        board.exchange.side_effect = RuntimeError('disconnected')
        output = StringIO()
        with patch('scripts.locker_demo.submit_scan') as submit, redirect_stdout(output):
            self.assertFalse(process_code(board, 'http://127.0.0.1:5000', 'test', 'SS1-P-1-2'))
        submit.assert_not_called()
        self.assertEqual(output.getvalue().strip(), 'lock unopen')

    def test_local_key_is_not_sent_to_remote_hosts(self):
        with self.assertRaises(RuntimeError):
            submit_scan('http://example.com', 'test', 'SS1-P-1-2')


class USBOrderWorkflowTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / 'instance'
        root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.database = str(Path(self.temp.name) / 'demo-test.sqlite')
        self.app = create_app({'TESTING': True, 'SECRET_KEY': 'usb-test-only',
                               'DATABASE': self.database, 'SAML_SETTINGS_PATH': '',
                               'LOCAL_AUTH_ENABLED': True, 'SEED_DEMO_DATA': True,
                               'LOCKER_API_KEY': 'usb-test-key'})
        self.student = self.register('usb_student')
        self.staff = self.register('usb_staff')
        with closing(sqlite3.connect(self.database)) as db:
            self.student_id = db.execute("SELECT id FROM users WHERE principal='local:usb_student'").fetchone()[0]
            self.staff_id = db.execute("SELECT id FROM users WHERE principal='local:usb_staff'").fetchone()[0]
            db.execute("UPDATE users SET role='ta' WHERE id=?", (self.staff_id,))
            db.commit()
        for item_id in (1, 2):
            self.student.post(f'/items/{item_id}/checkout', data={
                'csrf_token': self.csrf(self.student, f'/items/{item_id}'), 'quantity': '1'})
        response = self.student.post('/cart/request-checkout', data={
            'csrf_token': self.csrf(self.student, '/cart')})
        self.assertEqual(response.status_code, 303)
        self.order_id = int(response.headers['Location'].rsplit('/', 1)[1])
        with closing(sqlite3.connect(self.database)) as db:
            self.loan_id = db.execute('SELECT id FROM loans WHERE order_id=? ORDER BY id',
                                      (self.order_id,)).fetchone()[0]
        self.server = make_server('127.0.0.1', 0, self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.base_url = f'http://127.0.0.1:{self.server.server_port}'

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()

    def csrf(self, client, path):
        return re.search(r'name="csrf_token" value="([^"]+)"',
                         client.get(path).get_data(as_text=True)).group(1)

    def register(self, username):
        client = self.app.test_client()
        client.post('/register', data={'csrf_token': self.csrf(client, '/register'),
                    'username': username, 'name': username, 'password': 'usb-demo-test-123',
                    'confirm_password': 'usb-demo-test-123'})
        client.post('/auth/local/login', data={'csrf_token': self.csrf(client, '/login'),
                    'username': username, 'password': 'usb-demo-test-123'})
        return client

    def qr(self, action):
        client = self.staff if action == 'D' else self.student
        path_action = {'D': 'dropoff', 'P': 'pickup', 'R': 'return'}[action]
        response = client.get(f'/loans/{self.loan_id}/{path_action}-qr.png')
        self.assertEqual(response.status_code, 200)
        image = cv2.imdecode(np.frombuffer(response.data, np.uint8), cv2.IMREAD_COLOR)
        code, _, _ = cv2.QRCodeDetector().detectAndDecode(image)
        self.assertEqual(code, response.headers['X-SmartStorage-Code'])
        self.assertTrue(code.startswith(f'SS1-{action}-{self.order_id}-{self.student_id}'))
        return code

    def workflow(self, board):
        for action, status in [('D', 'ready_for_pickup'), ('P', 'checked_out'), ('R', 'returned')]:
            code = self.qr(action)
            output = StringIO()
            with redirect_stdout(output):
                self.assertTrue(process_code(board, self.base_url, 'usb-test-key', code))
            self.assertEqual(output.getvalue().strip(), 'lock open')
            with closing(sqlite3.connect(self.database)) as db:
                states = db.execute('SELECT status FROM loans WHERE order_id=?', (self.order_id,)).fetchall()
            self.assertEqual(states, [(status,), (status,)])
            with redirect_stdout(StringIO()) as repeated:
                self.assertFalse(process_code(board, self.base_url, 'usb-test-key', code))
            self.assertEqual(repeated.getvalue().strip(), 'lock unopen')
        with closing(sqlite3.connect(self.database)) as db:
            quantities = db.execute('SELECT quantity_available,quantity_total FROM items WHERE id IN (1,2)').fetchall()
            self.assertTrue(all(available == total for available, total in quantities))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0], 8)

    def test_actual_qr_pngs_http_order_workflow(self):
        board = Mock()
        board.exchange.side_effect = lambda action, allow=None: {
            'result': 'lock open' if allow else 'lock unopen'}
        self.workflow(board)

    @unittest.skipUnless(os.getenv('LOCKER_TEST_PORT'), 'Set LOCKER_TEST_PORT for actual ESP32 test')
    def test_real_esp32_with_temporary_database_and_actual_qrs(self):
        board = Board(os.environ['LOCKER_TEST_PORT'])
        self.addCleanup(board.close)
        for allow in (True, False):
            reply = board.exchange('decision', allow)
            expected_pin = int(os.getenv('LOCKER_TEST_LED_PIN', str(INDICATOR_PIN)))
            self.assertEqual(reply['indicator_pin'], expected_pin)
            self.assertIs(reply['indicator_on'], allow)
            self.assertIs(board.exchange('ping')['indicator_on'], allow)
        self.workflow(board)

    def test_backend_failure_clears_previous_indicator(self):
        board = Mock()
        with patch('scripts.locker_demo.submit_scan', side_effect=RuntimeError('offline')):
            with redirect_stdout(StringIO()):
                self.assertFalse(process_code(board, self.base_url, 'usb-test-key', 'SS1-P-1-2'))
        self.assertEqual(board.exchange.call_args_list[-1].args, ('decision', False))

    def test_wrong_api_key_does_not_change_order(self):
        with self.assertRaises(RuntimeError):
            submit_scan(self.base_url, 'wrong-key', f'SS1-D-{self.order_id}-{self.student_id}-{self.staff_id}')
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT DISTINCT status FROM loans').fetchall(), [('awaiting_dropoff',)])
