'''Offline checks for battery state and local notification previews.'''

import io
import json
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from ToniesFunctions import GetBatterySettings, ProcessBatteryReading


class BatteryTests(unittest.TestCase):
    def setUp(self):
        '''
        Isolate the episode marker and capture previews for this test.
        returns nothing
        '''
        self.marker = Path(__file__).parent / f'.test-{uuid.uuid4()}.active'
        self.addCleanup(self.marker.unlink, missing_ok=True)
        self.settings = GetBatterySettings(settings={}, marker=self.marker)
        self.output = self.enterContext(patch('sys.stdout', new_callable=io.StringIO))

    def SendReading(self, percent, status=None, retained=False):
        '''
        Feed a synthetic event into the preview logic.
        percent (number): Test percentage or invalid input
        status (string): Charging label, defaults to None
        retained (bool): Replay flag, defaults to False
        returns nothing
        '''
        payload = json.dumps({'percent': percent, 'status': status})
        ProcessBatteryReading(settings=self.settings, payload=payload, retained=retained)

    def test_two_previews_once_across_restarts_and_reset(self):
        '''
        Verify a stored episode survives restart until a live recovery.
        returns nothing
        '''
        self.SendReading(21)
        self.assertFalse(self.marker.exists())
        self.SendReading(20)
        self.assertTrue(self.marker.exists())
        self.settings = GetBatterySettings(settings={}, marker=self.marker)
        self.SendReading(29)
        self.SendReading(percent=100, retained=True)
        self.SendReading(1)
        self.assertEqual(self.output.getvalue().count('WhatsApp preview'), 2)
        self.SendReading(30)
        self.SendReading(0)
        self.assertEqual(self.output.getvalue().count('WhatsApp preview'), 4)

    def test_missing_and_retained_are_not_zero(self):
        '''
        Ignore stale or invalid percentages without creating a marker.
        returns nothing
        '''
        self.SendReading(percent=0, retained=True)
        for percent in (None, False, '0', -1, 101, float('nan')):
            self.SendReading(percent)
        for payload in (b'garbage', b'{}', b'[]'):
            ProcessBatteryReading(settings=self.settings, payload=payload, retained=False)
        self.assertFalse(self.marker.exists())
        self.assertNotIn('WhatsApp preview', self.output.getvalue())

    def test_charging_and_configured_limits(self):
        '''
        Check charging suppression, configured limits and output privacy.
        returns nothing
        '''
        self.settings = GetBatterySettings(
            settings={'low': 10, 'reset': 15, 'recipients': ['private1', 'private2']},
            marker=self.marker,
        )
        self.SendReading(percent=10, status='CHARGING')
        self.SendReading(11)
        self.assertFalse(self.marker.exists())
        self.SendReading(percent=10, status='private-status')
        self.assertTrue(self.marker.exists())
        self.SendReading(15)
        self.assertFalse(self.marker.exists())
        self.assertNotIn('private', self.output.getvalue())

    def test_invalid_box_names_use_a_generic_label(self):
        '''
        Keep previews readable when the API returns blank or unsafe names.
        returns nothing
        '''
        for name in (None, 123, '   ', 'private\ntext', '\x1b[31mprivate'):
            self.settings['tonieboxName'] = name
            self.SendReading(20)
            self.SendReading(30)
        output = self.output.getvalue()
        self.assertEqual(output.count('Toniebox is at 20% battery'), 10)
        self.assertNotIn('private', output)

    def test_invalid_config(self):
        '''
        Reject invalid thresholds and recipient lists.
        returns nothing
        '''
        for config in (
            {'low': -1}, {'low': True}, {'reset': 101}, {'reset': 20},
            {'recipients': ['one']}, {'recipients': ['same', 'same']},
        ):
            with self.assertRaises(ValueError):
                GetBatterySettings(settings=config, marker=self.marker)

    def test_each_recipient_gets_one_preview(self):
        '''
        Verify one separate preview per configured recipient.
        returns nothing
        '''
        self.settings = GetBatterySettings(settings={'recipients': ['alpha', 'beta']}, marker=self.marker)
        with patch('ToniesFunctions.ShowBatteryPreview') as preview:
            self.SendReading(percent=20, status='discharging')
            self.SendReading(19)
            self.assertEqual([call.kwargs['recipient'] for call in preview.call_args_list], ['alpha', 'beta'])
            self.assertIn('20%', preview.call_args.kwargs['message'])
