"""Exercise the board profiles and serial decisions without MicroPython hardware."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class EndOfCommands(BaseException):
    pass


class Input(StringIO):
    def read(self, size=-1):
        value = super().read(size)
        if not value:
            raise EndOfCommands()
        return value


class FirmwareProfileTests(unittest.TestCase):
    def execute(self, pin, active_high, commands):
        pins = []

        class Pin:
            OUT = 1

            def __init__(self, number, mode, value):
                self.number, self.level = number, value
                pins.append(self)

            def value(self, level=None):
                if level is not None:
                    self.level = level
                return self.level

        source = Path(__file__).resolve().parents[1] / 'firmware' / 'locker_demo' / 'main.py'
        output = StringIO()
        modules = {'machine': SimpleNamespace(Pin=Pin),
                   'select': SimpleNamespace(POLLIN=1, poll=lambda: SimpleNamespace(
                       register=lambda *args: None, poll=lambda *args: True)),
                   'board_config': SimpleNamespace(BOARD_NAME='test board',
                       INDICATOR_PIN=pin, INDICATOR_ACTIVE_HIGH=active_high)}
        with patch.dict('sys.modules', modules), \
                patch('sys.stdin', Input('\n'.join(commands) + '\n')), redirect_stdout(output):
            with self.assertRaises(EndOfCommands):
                runpy.run_path(str(source))
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        return replies, pins

    def test_feather_and_devkit_profiles_switch_correct_pin_and_exit_off(self):
        commands = [json.dumps({'id': 'open', 'action': 'decision', 'allow': True}),
                    json.dumps({'id': 'close', 'action': 'decision', 'allow': False})]
        for pin, active_high in [(13, True), (2, True), (2, False)]:
            with self.subTest(pin=pin, active_high=active_high):
                replies, pins = self.execute(pin, active_high, commands)
                self.assertEqual([r['indicator_on'] for r in replies], [False, True, False])
                self.assertEqual(replies[1]['result'], 'lock open')
                self.assertEqual(replies[2]['result'], 'lock unopen')
                self.assertEqual(pins[0].number, pin)
                self.assertEqual(pins[0].level, 0 if active_high else 1)

    def test_invalid_command_after_open_turns_indicator_off(self):
        replies, _ = self.execute(2, True, [
            json.dumps({'id': 'open', 'action': 'decision', 'allow': True}), 'invalid JSON'])
        self.assertTrue(replies[1]['indicator_on'])
        self.assertFalse(replies[2]['indicator_on'])
        self.assertEqual(replies[2]['result'], 'lock unopen')

    def test_no_led_profile_still_returns_simulated_result_without_gpio(self):
        replies, pins = self.execute(None, True, [
            json.dumps({'id': 'open', 'action': 'decision', 'allow': True})])
        self.assertEqual(pins, [])
        self.assertEqual(replies[1]['result'], 'lock open')
        self.assertFalse(replies[1]['indicator_on'])
