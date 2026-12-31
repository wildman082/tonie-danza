'''Exercise the playback writer with synthetic values and no live database.'''

import unittest
from unittest.mock import Mock, patch

import psycopg

from SupabaseFunctions import ConnectSupabase, GetSupabaseSettings, SaveSupabasePlayback
from ToniesFunctions import DiscoveryError


class SupabaseTests(unittest.TestCase):
    def setUp(self):
        '''
        Provide synthetic connection settings and an isolated event.
        returns nothing
        '''
        self.settings = {
            'projectRef': 'a' * 20, 'host': 'aws-0-us-west-1.pooler.supabase.com', 'password': 'private',
        }
        self.certificate = Mock()
        self.certificate.is_file.return_value = True
        self.connect = self.enterContext(patch('psycopg.connect'))
        self.connection = self.connect.return_value
        self.database = {
            'connection': self.connection, 'settings': {}, 'name': 'Demo', 'titles': {'test': "A's Story"},
        }
        self.row = {
            'id': 'a' * 32, 'session': 'b' * 32, 'run': 'c' * 32, 'timestamp': '2026-01-01T00:00:00+00:00',
            'elapsedSeconds': 3.25, 'tonieboxId': 'box', 'tonie': 'test', 'event': 'playback',
            'state': 'playing', 'chapter': 0, 'chapterDuration': 73.5,
            'chapterUntilMs': 1767225673500, 'retained': False, 'extra': 'private',
        }

    def test_verified_writer_only(self):
        '''
        Lock the endpoint, role and TLS settings regardless of extra configuration.
        returns nothing
        '''
        settings = GetSupabaseSettings(
            settings=dict(self.settings, user='postgres', sslmode='disable'), certificate=self.certificate,
        )
        self.assertEqual(settings['user'], 'danza_writer.' + 'a' * 20)
        self.assertEqual(settings['sslmode'], 'verify-full')
        self.assertEqual(settings['sslrootcert'], str(self.certificate))
        self.connection.execute.return_value.fetchone.return_value = ('danza_writer', True, False)
        self.assertIs(ConnectSupabase(settings), self.connection)
        self.connect.assert_called_once_with(**settings)

    def test_bad_target_and_missing_certificate(self):
        '''
        Reject misleading hosts, project references and missing credentials.
        returns nothing
        '''
        for changes in ({'host': self.settings['host'] + '.invalid'}, {'projectRef': 'bad'}, {'password': ''}):
            with self.assertRaises(DiscoveryError):
                GetSupabaseSettings(settings=self.settings | changes, certificate=self.certificate)
        self.certificate.is_file.return_value = False
        with self.assertRaises(DiscoveryError):
            GetSupabaseSettings(settings=self.settings, certificate=self.certificate)
        self.connect.assert_not_called()

    def test_connect_distinguishes_outages_from_rejected_credentials(self):
        '''
        Retry transport outages and keep authentication and certificate failures terminal.
        returns nothing
        '''
        for message, retryable in (
            ('connection refused', True), ('connection timeout expired', True),
            ('password authentication failed', False), ('certificate verify failed', False),
        ):
            self.connect.side_effect = psycopg.OperationalError(f'private {message}')
            with self.assertRaises(DiscoveryError) as caught:
                ConnectSupabase({'connect_timeout': 10})
            self.assertEqual(caught.exception.retryable, retryable)
            self.assertNotIn('private', str(caught.exception))

    def test_wrong_privileges_close_connection(self):
        '''
        Fail before observation when the writer is unauthorized or overprivileged.
        returns nothing
        '''
        for result in [('postgres', True, True), ('danza_writer', False, False), ('danza_writer', True, True)]:
            self.connection.execute.return_value.fetchone.return_value = result
            with self.assertRaisesRegex(DiscoveryError, 'privileges'):
                ConnectSupabase({'connect_timeout': 10})
        self.assertEqual(self.connection.close.call_count, 3)

    def test_parameters_and_nulls(self):
        '''
        Keep values outside SQL, preserve zero and use nulls for session boundaries.
        returns nothing
        '''
        SaveSupabasePlayback(database=self.database, row=self.row)
        query, values = self.connection.execute.call_args.args
        self.assertNotIn("A's Story", query)
        self.assertNotIn('private', values)
        self.assertEqual(values[5:9], ('box', 'Demo', 'test', "A's Story"))
        self.assertEqual(values[11:], (0, 73.5, 1767225673500, False))
        boundary = {key: self.row[key] for key in ('id', 'session', 'run', 'timestamp', 'elapsedSeconds', 'tonieboxId')}
        SaveSupabasePlayback(database=self.database, row=dict(boundary, event='stopped'))
        self.assertEqual(self.connection.execute.call_args.args[1][7:], (None, None, 'stopped') + (None,) * 5)

    def test_lost_connection_reuses_event_id_once(self):
        '''
        Reconnect once and submit identical parameters after an uncertain outcome.
        returns nothing
        '''
        self.connection.broken = True
        self.connection.execute.side_effect = psycopg.OperationalError('private')
        with (patch('SupabaseFunctions.ConnectSupabase') as reconnect,
              patch('SupabaseFunctions.time.sleep'), patch('builtins.print')):
            SaveSupabasePlayback(database=self.database, row=self.row)
            reconnect.assert_called_once()
            self.assertEqual(reconnect.return_value.execute.call_args, self.connection.execute.call_args)
            self.connection.close.assert_called_once()

    def test_rejection_is_sanitized_and_terminal(self):
        '''
        Stop on permission errors without exposing the database response.
        returns nothing
        '''
        self.connection.broken = False
        self.connection.execute.side_effect = psycopg.errors.InsufficientPrivilege('private')
        with self.assertRaises(DiscoveryError) as caught:
            SaveSupabasePlayback(database=self.database, row=self.row)
        self.assertNotIn('private', str(caught.exception))
        self.connection.execute.assert_called_once()

    def test_statement_timeout_is_retryable(self):
        '''
        Allow recovery after a canceled statement without repeating the write.
        returns nothing
        '''
        self.connection.broken = False
        self.connection.execute.side_effect = psycopg.errors.QueryCanceled('private')
        with self.assertRaises(DiscoveryError) as caught:
            SaveSupabasePlayback(database=self.database, row=self.row)
        self.assertTrue(caught.exception.retryable)
        self.assertNotIn('private', str(caught.exception))
        self.connection.execute.assert_called_once()
