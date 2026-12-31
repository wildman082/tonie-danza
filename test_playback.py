'''Synthetic playback observations for the history filter.'''

import io
import json
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ToniesFunctions import (
    DiscoveryError, EndPlaybackSession, NewPlaybackRecording, ProcessPlaybackReading,
)


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        '''
        Start an empty sample with captured console output.
        returns nothing
        '''
        self.sample = {}
        self.output = self.enterContext(patch('sys.stdout', new_callable=io.StringIO))

    def Observe(self, now, tonie='private-id', chapter=0, duration=90, position=0, paused=False, retained=False):
        '''
        Inject a synthetic playback transition using aligned clocks.
        now (number): Seconds since the test origin
        tonie (string): Synthetic identifier, defaults to private-id
        chapter (integer): Chapter index, defaults to 0
        duration (number): Chapter length in seconds, defaults to 90
        position (number): Offset at receipt in seconds, defaults to 0
        paused (bool): Pause flag, defaults to False
        retained (bool): Retained flag, defaults to False
        returns nothing
        '''
        utc = datetime.fromtimestamp(1700000000 + now, timezone.utc)
        payload = {
            'tonie': tonie, 'chapter': chapter, 'chapterDuration': duration,
            'chapterUntilMs': (utc.timestamp() + duration - position) * 1000,
        }
        if paused:
            payload['paused'] = True
        ProcessPlaybackReading(
            sample=self.sample, payload=json.dumps(payload).encode(), retained=retained, now=now, utc=utc,
        )

    def test_retained_only_is_unknown(self):
        '''
        Exclude snapshots from elapsed time and starts.
        returns nothing
        '''
        self.Observe(now=0, retained=True)
        self.assertFalse(self.sample)
        self.assertIn('excluded from history', self.output.getvalue())

    def StartRecording(self):
        '''
        Use an isolated directory for synthetic recordings.
        returns the temporary directory
        '''
        directory = Path(__file__).parent / f'.test-{uuid.uuid4()}'
        directory.mkdir()
        self.addCleanup(directory.rmdir)
        self.sample['recording'] = NewPlaybackRecording(directory)
        self.sample['recording']['start'] = 0
        return directory

    def test_recordings_append_rotate_and_keep_original_ids(self):
        '''
        Confirm original Tonie IDs survive session changes and UTC midnight.
        returns nothing
        '''
        directory = self.StartRecording()
        for day in ('2023-11-14', '2023-11-15'):
            self.addCleanup((directory / f'{day}.jsonl').unlink, missing_ok=True)
        self.Observe(now=0, retained=True)
        self.Observe(now=1, paused=True)
        self.Observe(now=2, tonie=None)
        self.sample['recording'] = NewPlaybackRecording(directory)
        self.sample['recording']['start'] = 3
        self.Observe(now=3, tonie='other-private')
        self.Observe(now=6400)

        files = sorted(directory.glob('*.jsonl'))
        self.assertEqual([f.name for f in files], ['2023-11-14.jsonl', '2023-11-15.jsonl'])
        contents = ''.join(f.read_text(encoding='utf-8') for f in files)
        self.assertNotIn('private', self.output.getvalue())
        rows = [json.loads(line) for line in contents.splitlines()]
        self.assertEqual([row['state'] for row in rows], ['playing', 'paused', 'cleared', 'playing', 'playing'])
        self.assertTrue(rows[0]['retained'])
        self.assertFalse(rows[1]['retained'])
        self.assertIsNone(rows[2]['tonie'])
        self.assertNotEqual(rows[0]['session'], rows[3]['session'])
        self.assertEqual(rows[0]['tonie'], 'private-id')
        self.assertEqual(rows[3]['tonie'], 'other-private')
        self.assertEqual(rows[0]['tonie'], rows[4]['tonie'])
        self.assertEqual(rows[4]['timestamp'], '2023-11-15T00:00:00+00:00')
        self.assertEqual(rows[4]['elapsedSeconds'], 6397)
        self.assertEqual(rows[4]['chapter'], 0)
        self.assertEqual(rows[4]['chapterDuration'], 90)
        self.assertEqual(rows[4]['chapterUntilMs'], 1700006490000)

    def test_unknown_payload(self):
        '''
        Omit unexpected fields and preserve missing values.
        returns nothing
        '''
        directory = self.StartRecording()
        path = directory / '2023-11-14.jsonl'
        self.addCleanup(path.unlink, missing_ok=True)
        for payload in (b'bad', b'{"chapter":false,"token":"private","chapterDuration":NaN}'):
            ProcessPlaybackReading(
                sample=self.sample, payload=payload, retained=False, now=1,
                utc=datetime.fromtimestamp(1700000000, timezone.utc),
            )
        contents = path.read_text(encoding='utf-8')
        self.assertNotIn('private', contents)
        for line in contents.splitlines():
            row = json.loads(line)
            self.assertEqual(row['state'], 'unknown')
            self.assertIsNone(row['chapter'])
            self.assertIsNone(row['chapterDuration'])
            self.assertIsNone(row['tonie'])

    def test_recording_failure_is_visible(self):
        '''
        Stop on an unwritable recording without exposing filesystem details.
        returns nothing
        '''
        self.StartRecording()
        with patch.object(Path, 'open', side_effect=PermissionError('private-path')):
            with self.assertRaisesRegex(DiscoveryError, 'recording failed') as caught:
                self.Observe(0)
        self.assertNotIn('private-path', str(caught.exception))

    def test_shared_file_failure_preserves_writer(self):
        '''
        Keep sending eligible playback events when the diagnostic file cannot be opened.
        returns nothing
        '''
        saved = []
        recording = NewPlaybackRecording(directory=Path(__file__).parent, writer=saved.append)
        self.sample['recording'] = dict(recording, shared=True)
        with (patch.object(Path, 'open', side_effect=PermissionError('private-path')) as opening,
              patch('sys.stderr', new_callable=io.StringIO) as errors):
            self.Observe(0)
            self.Observe(now=1, paused=True)
        opening.assert_called_once()
        self.assertEqual([row['state'] for row in saved], ['playing', 'paused'])
        self.assertIn('Monitoring continues', errors.getvalue())
        self.assertNotIn('private-path', errors.getvalue())

    def test_playback_state_is_bounded(self):
        '''
        Keep only the latest chapter and clear it on pause.
        returns nothing
        '''
        for chapter in range(100):
            self.Observe(now=chapter, chapter=chapter)
        self.assertEqual(set(self.sample), {'active'})
        self.assertEqual(self.sample['active'], ('private-id', 99, 1700000189000))
        self.Observe(now=100, paused=True)
        self.assertFalse(self.sample)
        self.assertNotIn('private-id', self.output.getvalue())

    def test_history_keeps_changes_and_matching_resume_only(self):
        '''
        Keep all live state changes and only the first matching reconnect snapshot.
        returns nothing
        '''
        history = []
        self.sample['recording'] = NewPlaybackRecording(writer=history.append)
        self.Observe(now=0, retained=True)
        self.Observe(1)
        EndPlaybackSession(self.sample)
        self.Observe(now=12, position=11, retained=True)
        self.Observe(now=13, position=12, retained=True)
        self.Observe(now=14, paused=True)
        self.Observe(now=15, tonie=None)
        self.assertEqual([row['state'] for row in history], ['playing', 'playing', 'paused', 'cleared'])
        self.assertEqual([row['retained'] for row in history], [False, True, False, False])
        self.assertEqual(len({row['id'] for row in history}), 4)
        self.assertEqual(len({row['run'] for row in history}), 1)

    def test_reconnect_requires_exact_first_reading(self):
        '''
        Reject changed, paused or expired snapshots and ignore late matches.
        returns nothing
        '''
        for change in (
            {'tonie': 'other'}, {'chapter': 1}, {'position': 22.001},
            {'paused': True}, {'now': 91, 'position': 91},
        ):
            with self.subTest(change=change):
                history = []
                self.sample = {'recording': NewPlaybackRecording(writer=history.append)}
                self.Observe(0)
                EndPlaybackSession(self.sample)
                reading = {'now': 22, 'position': 22, 'retained': True} | change
                self.Observe(**reading)
                later = reading['now'] + 1
                self.Observe(now=later, position=later, retained=True)
                self.assertNotIn('active', self.sample)
                self.assertNotIn('reconnect', self.sample)
                self.assertEqual(len(history), 1)

    def test_expired_or_missing_timing(self):
        '''
        Never carry expired or incomplete timing into the next session.
        returns nothing
        '''
        self.Observe(now=0, position=80)
        self.assertIn('active', self.sample)
        self.Observe(now=200, position=100)
        self.assertNotIn('active', self.sample)
        self.Observe(now=250, chapter=None)
        self.assertNotIn('active', self.sample)
