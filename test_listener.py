'''Exercise the MQTT listener without network traffic or real credentials.'''

import io
import json
import ssl
import time
import unittest
import uuid
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from queue import Queue
from threading import Event
from unittest.mock import Mock, call, patch

from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK, InvalidStatus
from websockets.frames import Close
from websockets.http11 import Response
from websockets.sync.client import connect

import CheckToniebox
from ToniesFunctions import (
    CreateMQTTPacket, DiscoveryError, EncodeMQTTString, GetBatterySettings,
    GetMQTTShape, ListenForMQTTEvents, NewPlaybackRecording,
)


class ListenerTests(unittest.TestCase):
    def setUp(self):
        '''
        Replace the network and capture output for each test.
        returns nothing
        '''
        self.out = self.enterContext(patch('sys.stdout', new_callable=io.StringIO))
        self.err = self.enterContext(patch('sys.stderr', new_callable=io.StringIO))
        self.socket = self.enterContext(patch('ToniesFunctions.socket.create_connection'))
        self.connect = self.enterContext(patch('websockets.sync.client.connect'))
        self.ws = self.connect.return_value.__enter__.return_value
        self.ws.subprotocol = 'mqtt'
        self.box = {'id': 'test-box', 'features': ['tngSettings'], 'macAddress': '000000000000'}
        self.data = {'me': {'uuid': 'private-user'}, 'households': [{'tonieboxes': [self.box]}]}
        self.ack = b'\x20\x02\x00\x00'
        self.suback = b'\x90\x03\x00\x01\x00'

    def test_listener_requires_live(self):
        '''
        Keep listener help offline until live access is requested.
        returns nothing
        '''
        with patch.object(CheckToniebox, 'CONFIG') as config:
            self.assertEqual(CheckToniebox.main(['--listen']), 0)
            config.read_text.assert_not_called()
        self.socket.assert_not_called()

    def test_stream(self):
        '''
        Check the complete read-only MQTT packet sequence and privacy.
        returns nothing
        '''
        topic = EncodeMQTTString('external/toniebox/000000000000/private-topic')
        payload = b'{"private-name":[{"battery":0,"tonieId":"private-value","charging":false}]}'
        event = CreateMQTTPacket(kind=0x31, body=topic + payload + b' ' * 100)
        other = CreateMQTTPacket(kind=0x30, body=EncodeMQTTString("other") + b'{"volume":1}')
        self.ws.recv.side_effect = [
            self.ack, self.suback + event[:2], event[2:] + other, TimeoutError,
        ]
        with (patch.object(CheckToniebox, 'CONFIG') as config,
              patch('CheckToniebox.GetToniesAccessToken', return_value='private-token'),
              patch('CheckToniebox.GetToniesBoxData', return_value=self.data) as query):
            config.read_text.return_value = 'username="fake"\npassword="private-password"'
            self.assertEqual(CheckToniebox.main(['--live', '--listen']), 0, self.err.getvalue())
        query.assert_called_once_with(token='private-token', stream=True, timeout=10)
        self.socket.assert_called_once_with(('ici.tonie.cloud', 443), timeout=10)
        self.assertIs(self.connect.call_args.kwargs['sock'], self.socket.return_value.__enter__.return_value)
        packets = [c.args[0] for c in self.ws.send.call_args_list]
        self.assertEqual([p[0] for p in packets], [0x10, 0x82, 0xe0])
        self.assertIn(b'external/toniebox/000000000000/#', packets[1])
        self.assertLessEqual(self.ws.recv.call_args.kwargs['timeout'], 45)
        output = self.out.getvalue() + self.err.getvalue()
        self.assertIn('Retained topic 1 (?)', output)
        self.assertIn('battery: number, tonieId: text, charging: bool', output)
        self.assertIn('Matching messages: 1 (1 retained, 0 non-retained)', output)
        for sensitive in ('private', '000000000000', 'volume'):
            self.assertNotIn(sensitive, output)

    def test_schema_and_topic_aliases(self):
        '''
        Keep topic numbers consistent while hiding unknown keys.
        returns nothing
        '''
        topic = EncodeMQTTString('external/toniebox/000000000000/private/battery-status')
        retained = CreateMQTTPacket(kind=0x31, body=topic + b'{"private":{"battery_level":null}}')
        event = CreateMQTTPacket(kind=0x30, body=topic + b'{"private":{"battery_level":73}}')
        self.ws.recv.side_effect = [self.ack, self.suback, retained, event, TimeoutError]
        ListenForMQTTEvents(token='fake', data=self.data)
        output = self.out.getvalue()
        self.assertIn('Retained topic 1 (?/batteryStatus) {?: {batteryLevel: null}}', output)
        self.assertIn('Event topic 1 (?/batteryStatus) {?: {batteryLevel: number}}', output)
        self.assertIn('1 retained, 1 non-retained', output)
        self.assertNotIn('private', output)
        self.assertNotIn('000000000000', output)

    def test_schema_hides_scalar_values_and_limits_nesting(self):
        '''
        Cap recursion and avoid exposing values.
        returns nothing
        '''
        self.assertEqual(GetMQTTShape({'tonie': 'private', 'unknown': 73}), '{tonie: text, ?: number}')
        self.assertEqual(GetMQTTShape([[[[[{'volume': 5}]]]]]), '[[[[[...]]]]]')

    def test_silence_is_unknown(self):
        '''
        Keep a quiet stream distinct from a zero reading.
        returns nothing
        '''
        self.ws.recv.side_effect = [self.ack, self.suback, TimeoutError]
        ListenForMQTTEvents(token='fake', data=self.data)
        self.assertIn('Matching messages: 0', self.out.getvalue())

    def test_playback_cli_filters_and_ignores_retained_state(self):
        '''
        Verify isolated playback sampling through the command and MQTT transport.
        returns nothing
        '''
        prefix = 'external/toniebox/000000000000/'
        topic = EncodeMQTTString(prefix + 'playback/state')
        snapshot = CreateMQTTPacket(kind=0x31, body=topic + b'{"tonie":"private-id"}')
        other = CreateMQTTPacket(kind=0x30, body=EncodeMQTTString(prefix + 'state/battery') + b'{}')
        self.ws.recv.side_effect = [self.ack, self.suback, snapshot, other, TimeoutError]
        with (patch.object(CheckToniebox, 'NewPlaybackRecording') as recording,
              patch.object(CheckToniebox, 'CONFIG') as config,
              patch('CheckToniebox.GetToniesAccessToken', return_value='private-token'),
              patch('CheckToniebox.GetToniesBoxData', return_value=self.data)):
            config.read_text.return_value = 'username="fake"\npassword="private-password"'
            self.assertEqual(CheckToniebox.main(['--live', '--playback']), 0)
            recording.assert_not_called()
        output = self.out.getvalue()
        self.assertIn('Matching messages: 1 (1 retained, 0 non-retained)', output)
        self.assertIn('excluded from history', output)
        self.assertNotIn('private', output)
        self.assertNotIn('battery', output)

    def test_record_requires_live_playback(self):
        '''
        Reject accidental recording in unrelated modes before touching credentials.
        returns nothing
        '''
        with patch.object(CheckToniebox, 'CONFIG') as config:
            for args in (['--playback'], ['--live', '--listen'], ['--live', '--battery']):
                with self.assertRaises(SystemExit):
                    CheckToniebox.main([*args, '--record'])
            config.read_text.assert_not_called()
        self.socket.assert_not_called()

    def test_history_flags_are_explicit(self):
        '''
        Reject accidental uploads and stop on missing configuration before login.
        returns nothing
        '''
        with patch.object(CheckToniebox, 'CONFIG') as config, patch('CheckToniebox.GetToniesAccessToken') as login:
            for args in (
                ['--supabase'], ['--playback', '--supabase'], ['--live', '--battery', '--supabase'],
                ['--live', '--playback', '--preview', '--supabase'], ['--listen', '--preview'],
            ):
                with self.assertRaises(SystemExit):
                    CheckToniebox.main(args)
            config.read_text.assert_not_called()
            config.read_text.return_value = 'username="fake"\npassword="private"'
            self.assertEqual(CheckToniebox.main(['--live', '--playback', '--supabase']), 1)
            self.assertIn('[supabase]', self.err.getvalue())
            login.assert_not_called()
        self.socket.assert_not_called()

    def test_preview_skips_idle_sessions_and_does_not_connect_to_supabase(self):
        '''
        Keep preview offline from the database and ignore stale playback snapshots.
        returns nothing
        '''
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="fake"\npassword="private"'
        self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='private'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        database = self.enterContext(patch('CheckToniebox.ConnectSupabase'))
        topic = EncodeMQTTString('external/toniebox/000000000000/playback/state')
        snapshot = CreateMQTTPacket(kind=0x31, body=topic + b'{"tonie":"private"}')
        clear = CreateMQTTPacket(kind=0x30, body=topic + b'{"tonie":null}')
        self.ws.recv.side_effect = [self.ack, self.suback, snapshot, TimeoutError]
        args = ['--live', '--playback', '--preview']
        self.assertEqual(CheckToniebox.main(args), 0)
        self.assertNotIn('Would save', self.out.getvalue())
        self.ws.recv.side_effect = [self.ack, self.suback, clear, TimeoutError]
        self.assertEqual(CheckToniebox.main(args), 0)
        self.assertEqual(self.out.getvalue().count('Would save'), 1)
        self.assertNotIn('private', self.out.getvalue())
        database.assert_not_called()

    def test_supabase_command_filters_events_and_closes_writer(self):
        '''
        Exercise catalog selection and an active boundary without real services.
        returns nothing
        '''
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="fake"\npassword="private"'
        self.enterContext(patch('CheckToniebox.GetSupabaseSettings', return_value={}))
        connectDb = self.enterContext(patch('CheckToniebox.ConnectSupabase'))
        self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='private'))
        query = self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        save = self.enterContext(patch('CheckToniebox.SaveSupabasePlayback'))
        self.box['name'] = 'private-box'
        catalog = {'tonieboxes': [self.box], 'contentTonies': [{'id': 'sample', 'title': 'private-title'}]}
        query.side_effect = [self.data, {'households': [catalog]}]
        topic = EncodeMQTTString('external/toniebox/000000000000/playback/state')
        body = topic + json.dumps({
            'tonie': 'sample', 'chapter': 0, 'chapterDuration': 120, 'extra': 'private-extra',
            'chapterUntilMs': int((time.time() + 90) * 1000),
        }).encode()
        self.ws.recv.side_effect = [
            self.ack, self.suback, CreateMQTTPacket(kind=0x31, body=body),
            CreateMQTTPacket(kind=0x30, body=body), TimeoutError,
        ]
        self.assertEqual(CheckToniebox.main(['--live', '--playback', '--supabase']), 0)
        self.assertEqual(query.call_args_list, [
            call(token='private', stream=True, timeout=10),
            call(token='private', stream=True, timeout=10, catalog=True),
        ])
        database = save.call_args.kwargs['database']
        self.assertEqual(database['titles'], {'sample': 'private-title'})
        self.assertEqual(database['name'], 'private-box')
        rows = [call.kwargs['row'] for call in save.call_args_list]
        self.assertEqual([row['event'] for row in rows], ['playback', 'stopped'])
        self.assertEqual(rows[0]['chapter'], 0)
        self.assertNotEqual(rows[0]['id'], rows[1]['id'])
        self.assertEqual(rows[0]['run'], rows[1]['run'])
        self.assertNotIn('extra', rows[0])
        self.assertNotIn('private', self.out.getvalue() + self.err.getvalue())
        connectDb.return_value.close.assert_called_once()

    def test_missing_title_refresh_uses_current_grant_and_preserves_writes(self):
        '''
        Share a cooldown across IDs and retries, then resolve a title on the triggering event.
        returns nothing
        '''
        clock = self.enterContext(patch('CheckToniebox.time.monotonic', return_value=100))
        query = self.enterContext(patch('CheckToniebox.GetToniesBoxData'))
        query.side_effect = [DiscoveryError('private error'), self.data]
        self.data['households'][0]['creativeTonies'] = [{'id': 'new', 'name': 'Mix'}]
        access = {'accessToken': 'old'}
        database = {'titles': {'known': 'Story'}}
        save = partial(
            CheckToniebox.SavePlaybackWithTitles, database=database, access=access,
            monitor={'timeoutSeconds': 7, 'catalogCooldownSeconds': 90},
        )
        writer = self.enterContext(patch('CheckToniebox.SaveSupabasePlayback'))
        row = {'tonieboxId': 'test-box', 'tonie': 'new'}
        save(row)
        self.assertNotIn('new', database['titles'])
        self.assertNotIn('private', self.err.getvalue())
        clock.return_value = 189
        save(dict(row, tonie='another'))
        query.assert_called_once()

        # A grant rotation must not leave the writer using the first token.
        clock.return_value = 190
        access['accessToken'] = 'latest'
        save(row)
        query.assert_called_with(token='latest', stream=True, timeout=7, catalog=True)
        self.assertEqual(writer.call_args.kwargs['database']['titles'], {'known': 'Story', 'new': 'Mix'})
        clock.return_value = 300
        save(row)
        save({'event': 'stopped'})
        self.assertEqual(query.call_count, 2)
        self.assertEqual(writer.call_count, 5)

    def test_changed_catalog_target_and_failed_write(self):
        '''
        Keep a changed household out of the cache and propagate database failures.
        returns nothing
        '''
        database = {'titles': {}}
        self.data['households'][0]['contentTonies'] = [{'id': 'new', 'title': 'Wrong box'}]
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        self.enterContext(patch('CheckToniebox.SaveSupabasePlayback', side_effect=DiscoveryError('write failed')))
        with self.assertRaisesRegex(DiscoveryError, 'write failed'):
            CheckToniebox.SavePlaybackWithTitles(
                row={'tonieboxId': 'original', 'tonie': 'new'}, database=database,
                access={'accessToken': 'token'}, monitor={'timeoutSeconds': 10, 'catalogCooldownSeconds': 60},
            )
        self.assertEqual(database['titles'], {})

    def test_recorded_session_boundaries(self):
        '''
        Confirm that bounded stops, Ctrl+C and transport failures close separate sessions.
        returns nothing
        '''
        root = Path(__file__).parent / f'.test-{uuid.uuid4()}'
        root.mkdir()
        self.addCleanup(root.rmdir)
        # Exercise creation of a new recording directory on the first run.
        directory = root / 'playback'
        self.box['name'] = 'private-display-name'
        self.addCleanup(directory.rmdir)
        self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='private-token'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="fake"\npassword="private-password"'
        topic = EncodeMQTTString('external/toniebox/000000000000/playback/state')
        event = CreateMQTTPacket(kind=0x31, body=topic + b'{"tonie":"test-tonie","extra":"private-value"}')
        for stop, code in ((TimeoutError, 0), (KeyboardInterrupt, 0), (OSError, 1)):
            recording = NewPlaybackRecording(directory)
            self.ws.recv.side_effect = [self.ack, self.suback, event, stop]
            with patch('CheckToniebox.NewPlaybackRecording', return_value=recording):
                self.assertEqual(CheckToniebox.main(['--live', '--playback', '--record']), code)

        rows = []
        for path in sorted(directory.glob('*.jsonl')):
            self.addCleanup(path.unlink, missing_ok=True)
            text = path.read_text(encoding='utf-8')
            self.assertNotIn('private', text)
            self.assertNotIn('000000000000', text)
            rows.extend(json.loads(line) for line in text.splitlines())
        self.assertEqual(len({row['session'] for row in rows}), 3)
        self.assertEqual({row['tonieboxId'] for row in rows}, {'test-box'})
        self.assertNotIn('test-box', self.out.getvalue())
        self.assertNotIn('private-display-name', self.out.getvalue())
        self.assertEqual([row['tonie'] for row in rows if row['event'] == 'playback'], ['test-tonie'] * 3)
        self.assertNotIn('test-tonie', self.out.getvalue())
        self.assertEqual([row['event'] for row in rows], [
            'connected', 'subscribed', 'playback', 'stopped',
            'connected', 'subscribed', 'playback', 'stopped',
            'connected', 'subscribed', 'playback', 'disconnected',
        ])

    def test_battery_command_with_local_settings(self):
        '''
        Exercise TOML validation, MQTT routing and duplicate suppression together.
        returns nothing
        '''
        # Keep preview state isolated from any live monitor.
        marker = Path(__file__).parent / f'.test-{uuid.uuid4()}.active'
        self.addCleanup(marker.unlink, missing_ok=True)
        settings = partial(GetBatterySettings, marker=marker)
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = '''
            username = "fake"
            password = "private-password"
            [monitor]
            timeoutSeconds = 6
            sampleSeconds = 12
            [battery]
            low = 25
            reset = 35
            recipients = ["private-one", "private-two"]
        '''
        self.enterContext(patch('CheckToniebox.GetBatterySettings', settings))
        self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='private-token'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))

        # The custom threshold should produce exactly two previews for two events.
        self.box['name'] = '  Kitchen  '
        topic = EncodeMQTTString('external/toniebox/000000000000/state/battery')
        event = CreateMQTTPacket(kind=0x30, body=topic + b'{"percent":24,"status":"discharging"}')
        self.ws.recv.side_effect = [self.ack, self.suback, event, event, TimeoutError]
        self.assertEqual(CheckToniebox.main(['--live', '--battery']), 0, self.err.getvalue())
        self.assertEqual(self.connect.call_args.kwargs['open_timeout'], 6)
        self.assertLessEqual(self.ws.recv.call_args.kwargs['timeout'], 12)
        self.assertTrue(marker.is_file())
        self.assertEqual(self.out.getvalue().count('WhatsApp preview'), 2)
        self.assertEqual(self.out.getvalue().count('Kitchen is at 24% battery'), 2)
        self.assertNotIn('test-box', self.out.getvalue())
        self.assertNotIn('private', self.out.getvalue() + self.err.getvalue())

    def test_shared_subscription_isolates_slow_previews_and_database(self):
        '''
        Keep processing live events while both workers are busy on the same subscription.
        returns nothing
        '''
        marker = Path(__file__).parent / f'.test-{uuid.uuid4()}.active'
        self.addCleanup(marker.unlink, missing_ok=True)
        self.enterContext(patch('CheckToniebox.GetBatterySettings', partial(GetBatterySettings, marker=marker)))
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="fake"\npassword="private"'
        self.enterContext(patch('CheckToniebox.GetSupabaseSettings', return_value={}))
        self.enterContext(patch('CheckToniebox.ConnectSupabase'))
        login = self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='token'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', side_effect=[self.data, DiscoveryError('private')]))
        self.box['name'] = 'Kitchen'
        previewStarted, writeStarted, received = Event(), Event(), Event()
        finished = []

        def SlowPreview(**kwargs):
            '''
            Delay the first recipient and fail without exposing details.
            kwargs (dict): Preview arguments
            returns nothing or raises on the first preview
            '''
            if not previewStarted.is_set():
                previewStarted.set()
                finished.append(received.wait(2))
                raise RuntimeError('private')

        def SlowWrite(database, row):
            '''
            Delay the database until the listener has received another event.
            database (dict): Mock writer state
            row (dict): Selected playback event
            returns nothing
            '''
            writeStarted.set()
            finished.append(received.wait(2))

        preview = self.enterContext(patch('ToniesFunctions.ShowBatteryPreview', side_effect=SlowPreview))
        save = self.enterContext(patch('CheckToniebox.SaveSupabasePlayback', side_effect=SlowWrite))
        prefix = 'external/toniebox/000000000000/'
        low = EncodeMQTTString(prefix + 'state/battery') + b'{"percent":15}'
        playback = EncodeMQTTString(prefix + 'playback/state')
        playing = playback + json.dumps({
            'tonie': 'test', 'chapter': 0, 'chapterDuration': 120, 'chapterUntilMs': (time.time() + 90) * 1000,
        }).encode()

        def Packets():
            '''
            Interleave retained, battery and playback messages in a single session.
            returns an iterator of MQTT packets
            '''
            yield self.ack
            yield self.suback
            yield CreateMQTTPacket(kind=0x31, body=low)
            yield CreateMQTTPacket(kind=0x30, body=playing)
            yield CreateMQTTPacket(kind=0x30, body=low)
            yield CreateMQTTPacket(kind=0x30, body=low)
            finished.append(writeStarted.wait(2) and previewStarted.wait(2))
            yield CreateMQTTPacket(kind=0x30, body=playback + b'{"paused":true}')
            received.set()
            yield TimeoutError

        self.ws.recv.side_effect = Packets()
        self.assertEqual(CheckToniebox.main(['--live', '--playback', '--battery', '--supabase']), 0)
        login.assert_called_once()
        self.connect.assert_called_once()
        self.assertEqual([call.kwargs['row']['state'] for call in save.call_args_list], ['playing', 'paused'])
        self.assertIn('catalog refresh failed', self.err.getvalue())
        self.assertEqual(finished, [True] * 4)
        self.assertEqual(preview.call_count, 2)
        self.assertIn('Kitchen', preview.call_args.kwargs['message'])
        self.assertIn('Battery preview 1 failed', self.err.getvalue())
        self.assertNotIn('private', self.err.getvalue())
        self.assertNotIn('15%', self.out.getvalue())

    def test_watch_feature_switches(self):
        '''
        Enable previews on the existing Pi command or turn playback off without opening a writer.
        returns nothing
        '''
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="x"\npassword="y"\n[battery]\nenabled=true'
        self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='token'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        listen = self.enterContext(patch('CheckToniebox.ListenForMQTTEvents'))
        connect = self.enterContext(patch('CheckToniebox.ConnectSupabase'))
        args = ['--live', '--watch', '--playback']
        self.assertEqual(CheckToniebox.main(args), 0)
        self.assertTrue(listen.call_args.kwargs['playback'])
        self.assertEqual(listen.call_args.kwargs['battery']['low'], 20)
        config.read_text.return_value += '\n[playback]\nenabled=false'
        self.assertEqual(CheckToniebox.main([*args, '--record', '--supabase']), 0)
        self.assertFalse(listen.call_args.kwargs['playback'])
        self.assertIsNone(listen.call_args.kwargs['recording'])
        connect.assert_not_called()
        for value in ('false', '"yes"'):
            config.read_text.return_value = f'username="x"\npassword="y"\n[playback]\nenabled={value}'
            self.assertEqual(CheckToniebox.main(args), 1)
        with self.assertRaises(SystemExit):
            CheckToniebox.main(['--live', '--listen', '--battery'])
        self.assertEqual(listen.call_count, 2)

    def test_watch_warns_when_playback_is_not_saved(self):
        '''
        Warn once when the service observes playback without a recording destination.
        returns nothing
        '''
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="x"\npassword="y"\n[playback]\nenabled=true\n[battery]\nenabled=true'
        self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='token'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        listen = self.enterContext(patch('CheckToniebox.ListenForMQTTEvents'))
        connect = self.enterContext(patch('CheckToniebox.ConnectSupabase'))
        args = ['--live', '--watch']
        self.assertEqual(CheckToniebox.main(args), 0)
        self.assertIsNone(listen.call_args.kwargs['recording'])
        self.assertIn('No playback history will be saved', self.err.getvalue())

        # Explicit previews and battery-only watches need no playback warning.
        self.assertEqual(CheckToniebox.main([*args, '--playback', '--preview']), 0)
        config.read_text.return_value = 'username="x"\npassword="y"\n[battery]\nenabled=true'
        self.assertEqual(CheckToniebox.main(args), 0)
        self.assertEqual(self.err.getvalue().count('No playback history will be saved'), 1)
        connect.assert_not_called()

    def test_service_outputs_and_preview(self):
        '''
        Enable outputs via TOML only for the service command and protect diagnostic previews.
        returns nothing
        '''
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="x"\npassword="y"\n[playback]\nenabled=true\nrecord=true\nsupabase=true'
        self.enterContext(patch('CheckToniebox.GetSupabaseSettings', return_value={}))
        connect = self.enterContext(patch('CheckToniebox.ConnectSupabase'))
        login = self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='token'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        listen = self.enterContext(patch('CheckToniebox.ListenForMQTTEvents'))
        args = ['--live', '--watch']
        self.assertEqual(CheckToniebox.main(args), 0)
        connect.assert_called_once()
        connect.return_value.close.assert_called_once()
        self.assertIsNotNone(listen.call_args.kwargs['recording']['directory'])
        self.assertNotIn('No playback history will be saved', self.err.getvalue())

        self.assertEqual(CheckToniebox.main([*args, '--playback', '--preview']), 0)
        self.assertIsNone(listen.call_args.kwargs['recording']['directory'])
        self.assertIs(listen.call_args.kwargs['recording']['writer'], CheckToniebox.PreviewPlaybackEvent)
        connect.assert_called_once()
        config.read_text.return_value = 'username="x"\npassword="y"\n[playback]\nenabled=true\nsupabase="false"'
        self.assertEqual(CheckToniebox.main(args), 1)
        self.assertEqual(login.call_count, 2)

    def test_shared_marker_failure_preserves_playback(self):
        '''
        Keep the playback handler online when the battery marker is unwritable.
        returns nothing
        '''
        prefix = 'external/toniebox/000000000000/'
        low = EncodeMQTTString(prefix + 'state/battery') + b'{"percent":10}'
        pause = EncodeMQTTString(prefix + 'playback/state') + b'{"paused":true}'
        self.ws.recv.side_effect = [
            self.ack, self.suback, CreateMQTTPacket(kind=0x30, body=low),
            CreateMQTTPacket(kind=0x30, body=pause), TimeoutError,
        ]
        with patch('ToniesFunctions.ProcessBatteryReading', side_effect=PermissionError('private')):
            ListenForMQTTEvents(token='token', data=self.data, battery={}, playback=True)
        self.assertIn('Playback continues', self.err.getvalue())
        self.assertNotIn('private', self.err.getvalue())
        self.assertIn('Playback paused', self.out.getvalue())

    def test_shared_monitor_survives_rejected_database_login(self):
        '''
        Keep processing battery readings and local events when Supabase cannot start.
        returns nothing
        '''
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="x"\npassword="y"\n[battery]\nenabled=true'
        self.enterContext(patch('CheckToniebox.GetSupabaseSettings', return_value={}))
        connect = self.enterContext(patch('CheckToniebox.ConnectSupabase', side_effect=DiscoveryError('private')))
        self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='token'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        reading = self.enterContext(patch('ToniesFunctions.ProcessBatteryReading'))
        playback = self.enterContext(patch('ToniesFunctions.ProcessPlaybackReading'))
        prefix = 'external/toniebox/000000000000/'
        self.ws.recv.side_effect = [
            self.ack, self.suback,
            CreateMQTTPacket(kind=0x30, body=EncodeMQTTString(prefix + 'state/battery') + b'{"percent":24}'),
            CreateMQTTPacket(kind=0x30, body=EncodeMQTTString(prefix + 'playback/state') + b'{"paused":true}'),
            TimeoutError,
        ]
        self.assertEqual(CheckToniebox.main(['--live', '--playback', '--battery', '--supabase']), 0)
        connect.assert_called_once()
        reading.assert_called_once()
        playback.assert_called_once()
        self.assertIn('Supabase writes disabled', self.err.getvalue())
        self.assertNotIn('private', self.err.getvalue())

    def test_playback_only_reports_rejected_database_login(self):
        '''
        Fail a standalone playback check when the background writer cannot log in.
        returns nothing
        '''
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="x"\npassword="y"'
        self.enterContext(patch('CheckToniebox.GetSupabaseSettings', return_value={}))
        connect = self.enterContext(patch('CheckToniebox.ConnectSupabase', side_effect=DiscoveryError('private')))
        self.enterContext(patch('CheckToniebox.GetToniesAccessToken', return_value='token'))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        self.ws.recv.side_effect = [self.ack, self.suback, TimeoutError]
        self.assertEqual(CheckToniebox.main(['--live', '--playback', '--supabase']), 1)
        connect.assert_called_once()
        self.assertIn('Supabase writes disabled', self.err.getvalue())
        self.assertNotIn('private', self.err.getvalue())

    def test_writer_overflow_splits_history(self):
        '''
        A dropped pause must break timing without changing the local session.
        returns nothing
        '''
        pending = Queue(maxsize=1)
        row = {'event': 'playback', 'session': 'first', 'retained': False}
        writer = {'pending': pending, 'thread': Mock()}
        CheckToniebox.QueuePlaybackEvent(row=dict(row, state='playing'), writer=writer)
        CheckToniebox.QueuePlaybackEvent(row=dict(row, state='paused'), writer=writer)
        self.assertIn('skipped', self.err.getvalue())
        before = pending.get_nowait()
        CheckToniebox.QueuePlaybackEvent(row=dict(row, event='disconnected'), writer=writer)
        CheckToniebox.QueuePlaybackEvent(row=dict(row, retained=True), writer=writer)
        self.assertTrue(pending.empty())
        CheckToniebox.QueuePlaybackEvent(row=row, writer=writer)
        after = pending.get_nowait()
        self.assertNotEqual(before['session'], after['session'])
        self.assertEqual(row['session'], 'first')
        CheckToniebox.QueuePlaybackEvent(row=dict(row, event='stopped'), writer=writer)
        self.assertEqual(pending.get_nowait()['session'], after['session'])

    def test_writer_startup_backoff(self):
        '''
        Recover on a live reading after two temporary startup failures.
        returns nothing
        '''
        pending = Queue()
        row = {'event': 'playback', 'session': 'first', 'retained': False}
        for event in (row, row, row, row, None):
            pending.put(event)
        outage = DiscoveryError('offline', retryable=True)
        save = Mock()
        with (patch('CheckToniebox.ConnectSupabase', side_effect=[outage, outage, Mock()]) as connect,
              patch('CheckToniebox.time.monotonic', side_effect=[0, 10, 61, 61, 130, 182])):
            CheckToniebox.RunPlaybackWriter(database={'settings': {}}, pending=pending, save=save)
        self.assertEqual(connect.call_count, 3)
        save.assert_called_once_with(row)

    def test_shared_writer_recovers_without_bridging_sessions(self):
        '''
        Drop missed events during an outage and resume with a fresh live event.
        returns nothing
        '''
        pending = Queue()
        for session, retained in [('a', False), ('a', False), ('b', True), ('b', False)]:
            pending.put({'session': session, 'event': 'playback', 'retained': retained})
        pending.put(None)
        save = Mock(side_effect=[DiscoveryError('private', retryable=True), None])
        with (patch('CheckToniebox.ConnectSupabase') as connect,
              patch('CheckToniebox.time.monotonic', side_effect=[0, 10, 65, 66])):
            CheckToniebox.RunPlaybackWriter(database={'settings': {}}, pending=pending, save=save)
        self.assertEqual(connect.call_count, 2)
        self.assertEqual([call.args[0]['session'] for call in save.call_args_list], ['a', 'b'])
        self.assertFalse(save.call_args.args[0]['retained'])
        self.assertIn('history may have gaps', self.err.getvalue())
        self.assertNotIn('private', self.err.getvalue())

    def test_watch_keeps_connection_alive_and_stops_on_missing_ping(self):
        '''
        Confirm the watcher stops when the broker stops answering.
        returns nothing
        '''
        self.ws.recv.side_effect = [self.ack, self.suback, TimeoutError, b'\xd0\x00',
                                    TimeoutError, TimeoutError]
        with self.assertRaisesRegex(DiscoveryError, 'keepalive'):
            ListenForMQTTEvents(token='fake', data=self.data, battery={}, watch=True)
        packets = [call.args[0] for call in self.ws.send.call_args_list]
        self.assertEqual(packets[2:], [b'\xc0\x00', b'\xc0\x00'])
        self.connect.assert_called_once()

    def test_watch_renews_twice_in_ten_minutes(self):
        '''
        Simulate ten minutes of MQTT traffic and check each clean session boundary.
        returns nothing
        '''
        clock = self.enterContext(patch('ToniesFunctions.time.monotonic', return_value=0))
        acknowledged = 0

        def Receive(timeout):
            '''
            Acknowledge requests and advance the test clock through idle periods.
            timeout (number): Remaining time to the next protocol deadline
            returns a packet, raises TimeoutError when idle or KeyboardInterrupt at ten minutes
            '''
            nonlocal acknowledged
            if self.ws.send.call_count != acknowledged:
                acknowledged = self.ws.send.call_count
                kind = self.ws.send.call_args.args[0][0]
                return {0x10: self.ack, 0x82: self.suback, 0xc0: b'\xd0\x00'}[kind]
            clock.return_value += timeout
            if clock.return_value >= 600:
                raise KeyboardInterrupt
            raise TimeoutError

        # Exercise the command with a synthetic login and two refresh grants.
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="fake"\npassword="private-password"'
        self.enterContext(patch('ToniesFunctions.secrets.token_urlsafe', return_value='state'))
        self.enterContext(patch('ToniesFunctions._exchange', side_effect=[
            '<form id="kc-form-login" action="/submit"></form>',
            'com.tonies.app:/oauthredirect?code=test&state=state',
            '{"access_token":"private1","expires_in":300,"refresh_token":"private-refresh"}',
            '{"access_token":"private2","expires_in":300}',
            '{"access_token":"private3","expires_in":300}',
        ]))
        query = self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        recording = NewPlaybackRecording(Path(__file__).parent)
        self.enterContext(patch('CheckToniebox.NewPlaybackRecording', return_value=recording))
        write = self.enterContext(patch('ToniesFunctions.WritePlaybackRecord'))
        self.ws.recv.side_effect = Receive
        result = CheckToniebox.main(['--live', '--playback', '--watch', '--record'])

        self.assertEqual(result, 0, self.err.getvalue())
        query.assert_called_once()
        rows = [call.kwargs for call in write.call_args_list]
        self.assertEqual([row['event'] for row in rows], ['connected', 'subscribed', 'stopped'] * 3)
        self.assertEqual([row['now'] for row in rows[::3]], [0, 290, 580])
        self.assertEqual(len({row['recording']['session'] for row in rows}), 3)
        self.assertEqual({row['recording']['tonieboxId'] for row in rows}, {'test-box'})
        headers = [call.kwargs['additional_headers']['Authorization'] for call in self.connect.call_args_list]
        self.assertEqual(headers, ['Bearer private1', 'Bearer private2', 'Bearer private3'])
        packets = [call.args[0] for call in self.ws.send.call_args_list]
        self.assertEqual(packets.count(b'\xe0\x00'), 2)
        for number, packet in enumerate((packet for packet in packets if packet[0] == 0x10), 1):
            self.assertIn(f'private{number}'.encode(), packet)
        self.assertNotRegex(self.out.getvalue() + self.err.getvalue(), r'private[-123]')

    def test_watch_drops_open_playback_across_a_server_close(self):
        '''
        Verify that close code 1000 leads to resubscription without crediting a gap.
        returns nothing
        '''
        topic = EncodeMQTTString('external/toniebox/000000000000/playback/state')
        until = int((datetime.now(timezone.utc).timestamp() + 90) * 1000)
        body = topic + json.dumps({
            'tonie': 'private', 'chapter': 0, 'chapterDuration': 120, 'chapterUntilMs': until,
        }).encode()
        close = ConnectionClosedOK(Close(1000, 'private'), Close(1000, 'private'), True)
        clock = self.enterContext(patch('ToniesFunctions.time.monotonic', return_value=0))

        def Packets():
            '''
            Simulate an interrupted interval, a reconnect gap and five observed seconds.
            returns an iterator of synthetic packets and exceptions
            '''
            yield self.ack
            yield self.suback
            yield CreateMQTTPacket(kind=0x30, body=body)
            clock.return_value = 20
            yield close
            clock.return_value = 23
            yield self.ack
            yield self.suback
            yield CreateMQTTPacket(kind=0x31, body=body)
            clock.return_value = 28
            yield KeyboardInterrupt

        self.ws.recv.side_effect = Packets()
        history = []
        with patch('ToniesFunctions.time.sleep') as sleep:
            with self.assertRaises(KeyboardInterrupt):
                ListenForMQTTEvents(
                    token='fake', data=self.data, watch=True, playback=True,
                    recording=NewPlaybackRecording(writer=history.append),
                    renewal={'renewAt': time.monotonic() + 250},
                )
        sleep.assert_called_once()
        self.assertEqual(self.connect.call_count, 2)
        self.assertEqual([row['event'] for row in history], ['playback', 'disconnected', 'playback', 'stopped'])
        self.assertTrue(history[2]['retained'])
        self.assertNotEqual(history[0]['session'], history[2]['session'])
        self.assertEqual(history[3]['elapsedSeconds'] - history[2]['elapsedSeconds'], 5)
        self.assertNotIn('private', self.out.getvalue())

    def test_watch_retries_transient_disconnects_with_a_limit(self):
        '''
        Limit backoff even when a server accepts each subscription then disconnects.
        returns nothing
        '''
        close = ConnectionClosedError(Close(1011, 'private'), Close(1011, 'private'), True)
        self.ws.recv.side_effect = [self.ack, self.suback, close] * 4
        renewal = {'renewAt': time.monotonic() + 250}
        with patch('ToniesFunctions.time.sleep') as sleep:
            with self.assertRaisesRegex(DiscoveryError, 'received 1011, sent 1011') as caught:
                ListenForMQTTEvents(token='private', data=self.data, watch=True, renewal=renewal)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual([int(call.args[0]) for call in sleep.call_args_list], [2, 4, 8])
        self.assertEqual(self.connect.call_count, 4)
        self.assertNotIn('private', self.out.getvalue() + str(caught.exception))

    def test_watch_retries_unavailable_mqtt_server(self):
        '''
        Resubscribe after a temporary broker refusal without retrying rejected credentials.
        returns nothing
        '''
        renewal = {'renewAt': time.monotonic() + 250}
        self.ws.recv.side_effect = [b'\x20\x02\x00\x03', self.ack, self.suback, KeyboardInterrupt]
        with patch('ToniesFunctions.time.sleep') as sleep:
            with self.assertRaises(KeyboardInterrupt):
                ListenForMQTTEvents(token='fake', data=self.data, watch=True, renewal=renewal)
            self.assertEqual([int(item.args[0]) for item in sleep.call_args_list], [2])
            self.assertEqual([item.args[0][0] for item in self.ws.send.call_args_list], [0x10, 0x10, 0x82])
            for code in (4, 5):
                self.ws.recv.side_effect = [bytes([0x20, 2, 0, code])]
                with self.assertRaises(DiscoveryError) as caught:
                    ListenForMQTTEvents(token='fake', data=self.data, watch=True, renewal=renewal)
                self.assertFalse(caught.exception.retryable)
            sleep.assert_called_once()

    def test_watch_backs_off_on_websocket_rate_limit(self):
        '''
        Honor server delays, fall back on malformed headers and limit attempts.
        returns nothing
        '''
        renewal = {'renewAt': time.monotonic() + 600}
        self.connect.side_effect = [
            InvalidStatus(Response(429, 'private', Headers(headers)))
            for headers in ({'Retry-After': '90'}, {'Retry-After': 'private'}, {'Retry-After': '3'}, {})
        ]
        with patch('ToniesFunctions.time.sleep') as sleep:
            with self.assertRaisesRegex(DiscoveryError, '429') as caught:
                ListenForMQTTEvents(token='fake', data=self.data, watch=True, renewal=renewal)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual([int(item.args[0]) for item in sleep.call_args_list], [90, 120, 240])
        self.assertEqual(self.connect.call_count, 4)
        self.assertNotIn('private', self.out.getvalue() + str(caught.exception))

    def test_watch_honors_rate_limit_deadline_before_service_restart(self):
        '''
        Check the HTTP date, delay cap and temporary exit status with the Pi command.
        returns nothing
        '''
        config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        config.read_text.return_value = 'username="x"\npassword="y"\n[battery]\nenabled=true'
        self.enterContext(patch('ToniesFunctions.secrets.token_urlsafe', return_value='state'))
        self.enterContext(patch('ToniesFunctions._exchange', side_effect=[
            '<form id="kc-form-login" action="/submit"></form>',
            'com.tonies.app:/oauthredirect?code=test&state=state',
            '{"access_token":"test","expires_in":300,"refresh_token":"test"}',
        ]))
        self.enterContext(patch('CheckToniebox.GetToniesBoxData', return_value=self.data))
        clock = self.enterContext(patch('ToniesFunctions.datetime'))
        clock.now.return_value = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.connect.side_effect = [
            InvalidStatus(Response(429, 'private', Headers({'Retry-After': value})))
            for value in ('Fri, 01 Jan 2027 00:01:30 GMT', '0', '99999', '180')
        ]
        with patch('ToniesFunctions.time.sleep') as sleep:
            self.assertEqual(CheckToniebox.main(['--live', '--watch']), 75)
        self.assertEqual([int(item.args[0]) for item in sleep.call_args_list], [90, 120, 3600, 180])

    def test_watch_stops_on_rejections_and_tls_errors(self):
        '''
        Avoid retrying permanent failures or exposing private response details.
        returns nothing
        '''
        renewal = {'renewAt': time.monotonic() + 250}
        for failure in (
            InvalidStatus(Response(401, 'private', Headers())),
            ssl.SSLCertVerificationError('private'),
            ConnectionClosedError(Close(1008, 'private'), None),
        ):
            self.connect.side_effect = failure
            with patch('ToniesFunctions.time.sleep') as sleep:
                with self.assertRaises(DiscoveryError) as caught:
                    ListenForMQTTEvents(token='private', data=self.data, watch=True, renewal=renewal)
            sleep.assert_not_called()
            self.assertFalse(caught.exception.retryable)
            self.assertNotIn('private', str(caught.exception))

    def test_battery_subscription_filters_other_topics(self):
        '''
        Discard unrelated topics before reading battery JSON.
        returns nothing
        '''
        reading = self.enterContext(patch('ToniesFunctions.ProcessBatteryReading'))
        prefix = 'external/toniebox/000000000000/'
        event = CreateMQTTPacket(kind=0x31, body=EncodeMQTTString(prefix + "state/battery") + b'{"percent":0}')
        other = CreateMQTTPacket(kind=0x30, body=EncodeMQTTString(prefix + "volume/state") + b'{"level":10}')
        self.ws.recv.side_effect = [self.ack, self.suback, other, event, TimeoutError]
        ListenForMQTTEvents(token='fake', data=self.data, battery={})
        subscribe = self.ws.send.call_args_list[1].args[0]
        self.assertIn((prefix + '#').encode(), subscribe)
        reading.assert_called_once_with(settings={}, payload=b'{"percent":0}', retained=True)
        self.assertNotIn('volume', self.out.getvalue())

    def test_no_subscription_after_rejected_connection(self):
        '''
        Do not subscribe after failed MQTT authentication.
        returns nothing
        '''
        self.ws.recv.return_value = b'\x20\x02\x00\x05'
        with self.assertRaises(DiscoveryError):
            ListenForMQTTEvents(token='fake', data=self.data)
        self.assertEqual(self.ws.send.call_count, 1)

    def test_requires_matching_successful_suback(self):
        '''
        Reject missing, failed and mismatched acknowledgements.
        returns nothing
        '''
        for reply in (b'\x90\x03\x00\x01\x80', b'\x90\x03\x00\x02\x00', TimeoutError):
            self.ws.recv.side_effect = [self.ack, reply]
            with self.assertRaises(DiscoveryError):
                ListenForMQTTEvents(token='fake', data=self.data)
        self.assertNotIn('Subscription accepted', self.out.getvalue())

    def test_target_restrictions(self):
        '''
        Reject ambiguous or invalid subscription targets before connecting.
        returns nothing
        '''
        for boxes in ([], [self.box, self.box], [{'features': []}],
                      [dict(self.box, macAddress='+/#')]):
            self.data['households'][0]['tonieboxes'] = boxes
            with self.assertRaises(DiscoveryError):
                ListenForMQTTEvents(token='fake', data=self.data)
        self.socket.assert_not_called()

    def test_failure_does_not_retry_or_print_exception(self):
        '''
        Keep a failed connection private and bounded.
        returns nothing
        '''
        self.connect.side_effect = OSError('private')
        with self.assertRaises(DiscoveryError) as error:
            ListenForMQTTEvents(token='fake', data=self.data)
        self.assertNotIn('private', str(error.exception))
        self.connect.assert_called_once()

    def test_transport_refuses_redirect(self):
        '''
        Verify the installed transport refuses cross-origin redirects.
        returns nothing
        '''
        headers = Headers({'Location': 'wss://other.invalid/'})
        redirect = InvalidStatus(Response(302, 'Found', headers))
        self.connect.side_effect = connect
        with patch('websockets.sync.client.reconnect.open_connection', side_effect=redirect) as opening:
            with self.assertRaises(DiscoveryError):
                ListenForMQTTEvents(token='fake', data=self.data)
            opening.assert_called_once()

    def test_preview_storage_error_is_not_a_connection_error(self):
        '''
        Distinguish marker failures from connection failures.
        returns nothing
        '''
        prefix = 'external/toniebox/000000000000/'
        event = CreateMQTTPacket(kind=0x30, body=EncodeMQTTString(prefix + 'state/battery') + b'{}')
        self.ws.recv.side_effect = [self.ack, self.suback, event]
        with patch('ToniesFunctions.ProcessBatteryReading', side_effect=PermissionError('private')):
            with self.assertRaisesRegex(DiscoveryError, 'marker') as caught:
                ListenForMQTTEvents(token='fake', data=self.data, battery={})
        self.assertNotIn('private', str(caught.exception))

    def test_version_checked_before_login(self):
        '''
        Check dependency compatibility before reading local credentials.
        returns nothing
        '''
        with patch('websockets.__version__', 'unexpected'), patch('CheckToniebox.CONFIG') as config:
            self.assertEqual(CheckToniebox.main(['--live', '--battery']), 1)
            config.read_text.assert_not_called()
        self.socket.assert_not_called()
        self.assertIn('requirements.txt', self.err.getvalue())
