'''Test read-only discovery through the standard library HTTP handlers.'''

import io
import json
import ssl
import unittest
from email.message import Message
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

import CheckToniebox
from ToniesFunctions import (
    API, BOXQUERY, CALLBACK, LOGIN, DiscoveryError, GetToniesAccessToken,
    GetToniesLoginAction, RefreshToniesAccessToken,
)


def CreateReply(body='', status=200, location=None):
    '''
    Build a synthetic HTTP response for urllib.
    body (string): Response text, defaults to empty
    status (integer): HTTP status, defaults to 200
    location (string): Redirect URL, defaults to None
    returns a readable HTTP response
    '''
    headers = Message()
    if location:
        headers['Location'] = location
    return addinfourl(io.BytesIO(body.encode()), headers, LOGIN, status)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        '''
        Replace the HTTP transport and credentials before any CLI calls.
        returns nothing
        '''
        self.http = self.enterContext(patch.object(HTTPSHandler, 'https_open'))
        self.config = self.enterContext(patch.object(CheckToniebox, 'CONFIG'))
        self.config.read_text.return_value = 'username="fake"\npassword="private-test"'
        self.out = self.enterContext(patch('sys.stdout', new_callable=io.StringIO))
        self.err = self.enterContext(patch('sys.stderr', new_callable=io.StringIO))
        self.enterContext(patch('ToniesFunctions.secrets.token_urlsafe', side_effect=['state', 'verifier']))

    def CreateLoginFlow(self):
        '''
        Simulate the page, form redirect and token exchange.
        returns three synthetic HTTP responses
        '''
        page = CreateReply('<form id="kc-form-login" action="/submit?a=1&amp;b=2"></form>')
        page.headers['Set-Cookie'] = 'session=test; Secure; Path=/'
        return [
            page,
            CreateReply(status=302, location=CALLBACK + '?code=test&state=state'),
            CreateReply('{"access_token":"private-token"}'),
        ]

    def test_watch_refresh_rotation_and_rejection(self):
        '''
        Check deadlines, grant isolation, rotation and a terminal refresh rejection.
        returns nothing
        '''
        self.http.side_effect = self.CreateLoginFlow()[:2] + [
            CreateReply('{"access_token":"first","expires_in":300,"refresh_token":"old"}'),
            CreateReply('{"access_token":"second","expires_in":240,"refresh_token":"new"}'),
            CreateReply('private-body', status=401),
        ]
        renewal = {}
        with patch('ToniesFunctions.time.monotonic', return_value=100):
            token = GetToniesAccessToken(username='fake', password='private', renewal=renewal)
            self.assertEqual(token, 'first')
            self.assertEqual(renewal['accessToken'], 'first')
            self.assertEqual(renewal['renewAt'], 390)
            self.assertEqual(RefreshToniesAccessToken(renewal), 'second')
            self.assertEqual(renewal['accessToken'], 'second')
            self.assertEqual(renewal['renewAt'], 330)
            with self.assertRaisesRegex(DiscoveryError, 'Token refresh.*401') as caught:
                RefreshToniesAccessToken(renewal)

        self.assertNotIn('private', str(caught.exception))
        self.assertEqual(self.http.call_count, 5)
        for call, expected in zip(self.http.call_args_list[3:], ['old', 'new']):
            request = call.args[0]
            self.assertEqual(request.full_url, LOGIN + 'token')
            self.assertEqual(parse_qs(request.data.decode()), {
                'client_id': ['tonie-studio'], 'grant_type': ['refresh_token'], 'refresh_token': [expected],
            })
            self.assertIsNone(request.get_header('Authorization'))
            self.assertIsNone(request.get_header('Cookie'))

    def test_watch_requires_renewable_login(self):
        '''
        Prevent a watcher from starting without usable token metadata.
        returns nothing
        '''
        self.http.side_effect = self.CreateLoginFlow()
        with self.assertRaisesRegex(DiscoveryError, 'refresh token'):
            GetToniesAccessToken(username='fake', password='private', renewal={})
        self.assertEqual(self.http.call_count, 3)

    def test_invalid_refresh_lifetime_stops_the_watcher(self):
        '''
        Avoid a tight refresh loop on a malformed or very short token lifetime.
        returns nothing
        '''
        renewal = {'refreshToken': 'old', 'renewAt': 100}
        for lifetime in (None, True, '300', 0, 59):
            self.http.return_value = CreateReply(json.dumps({
                'access_token': 'private', 'refresh_token': 'new', 'expires_in': lifetime,
            }))
            with self.assertRaisesRegex(DiscoveryError, 'at least 60 seconds'):
                RefreshToniesAccessToken(renewal)
            self.assertEqual(renewal, {'refreshToken': 'old', 'renewAt': 100})

    def test_default_is_offline(self):
        '''
        Check that default help skips configuration and network access.
        returns nothing
        '''
        self.assertEqual(CheckToniebox.main([]), 0)
        self.config.read_text.assert_not_called()
        self.http.assert_not_called()

    def test_empty_password_stops_before_login(self):
        '''
        Reject an empty password before login.
        returns nothing
        '''
        self.config.read_text.return_value = 'username="fake"\npassword="  "'
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.http.assert_not_called()

    def test_missing_config_stops_before_login(self):
        '''
        Stop when the configuration file is absent.
        returns nothing
        '''
        self.config.read_text.side_effect = FileNotFoundError
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.http.assert_not_called()

    def test_bad_config_hides_content(self):
        '''
        Keep malformed TOML out of diagnostics.
        returns nothing
        '''
        self.config.read_text.return_value = 'username="fake"\npassword="private'
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertNotIn('private', self.err.getvalue())
        self.http.assert_not_called()

    def test_read_only_flow(self):
        '''
        Verify session isolation and the feature-only query.
        returns nothing
        '''
        boxes = [{'features': ['tngSettings', 'private-flag']}, {'features': []}, {}]
        data = {'households': [{'tonieboxes': boxes}]}
        self.http.side_effect = self.CreateLoginFlow() + [CreateReply(json.dumps({'data': data}))]
        self.assertEqual(CheckToniebox.main(['--live']), 0, self.err.getvalue())
        page, form, token, api = [call.args[0] for call in self.http.call_args_list]
        self.assertIn('code_challenge', parse_qs(urlsplit(page.full_url).query))
        self.assertEqual(form.full_url, 'https://login.tonies.com/submit?a=1&b=2')
        self.assertEqual(form.get_header('Cookie'), 'session=test')
        self.assertEqual(parse_qs(form.data)[b'password'], [b'private-test'])
        self.assertEqual(token.full_url, LOGIN + 'token')
        self.assertEqual(api.full_url, API)
        self.assertEqual(api.get_header('Authorization'), 'Bearer private-token')
        self.assertIsNone(api.get_header('Cookie'))
        self.assertEqual(json.loads(api.data)['query'], BOXQUERY)
        output = self.out.getvalue()
        for expected in ('Boxes returned: 3', 'present', 'absent', 'features unavailable'):
            self.assertIn(expected, output)
        self.assertNotIn('private', output + self.err.getvalue())

    def test_bad_action_never_receives_credentials(self):
        '''
        Stop before posting credentials to another host.
        returns nothing
        '''
        self.http.return_value = CreateReply('<form id="kc-form-login" action="//other.invalid/">')
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertEqual(self.http.call_count, 1)
        self.assertIsNone(self.http.call_args.args[0].data)

    def test_origin_checks(self):
        '''
        Reject untrusted schemes, authority components and ports.
        returns nothing
        '''
        for origin in ('http://login.tonies.com', 'https://login.tonies.com.invalid',
                       'https://user@login.tonies.com', 'https://login.tonies.com:444'):
            with self.subTest(origin=origin), self.assertRaises(DiscoveryError):
                GetToniesLoginAction(page=LOGIN, html=f'<form id="kc-form-login" action="{origin}">')

    def test_wrong_state_stops_before_exchange(self):
        '''
        Reject a callback for a different login attempt.
        returns nothing
        '''
        self.http.side_effect = [self.CreateLoginFlow()[0], CreateReply(
            status=302, location=CALLBACK + '?code=private-code&state=wrong')]
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertEqual(self.http.call_count, 2)
        self.assertNotIn('private', self.err.getvalue())

    def test_no_refresh_or_redirect(self):
        '''
        Stop on a redirect from the GraphQL endpoint.
        returns nothing
        '''
        self.http.side_effect = self.CreateLoginFlow() + [CreateReply(status=307, location='https://other.invalid')]
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertEqual(self.http.call_count, 4)
        self.assertIn('307', self.err.getvalue())

    def test_token_401_stops(self):
        '''
        Verify a token failure does not recurse.
        returns nothing
        '''
        self.http.side_effect = self.CreateLoginFlow()[:2] + [CreateReply(body='private', status=401)]
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertEqual(self.http.call_count, 3)
        self.assertIn('401', self.err.getvalue())
        self.assertNotIn('private', self.err.getvalue())

    def test_graphql_errors_are_not_empty_results(self):
        '''
        Treat GraphQL errors as unavailable data.
        returns nothing
        '''
        self.http.side_effect = self.CreateLoginFlow() + [CreateReply('{"errors":["private"]}')]
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertEqual(self.out.getvalue(), '')
        self.assertNotIn('private', self.err.getvalue())

    def test_invalid_monitor_settings_stop_before_login(self):
        '''
        Validate monitoring settings before network access.
        returns nothing
        '''
        self.config.read_text.return_value += '\n[monitor]\nsampleSeconds = 0'
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertIn('sampleSeconds', self.err.getvalue())
        self.http.assert_not_called()

    def test_playback_query_includes_both_catalogs(self):
        '''
        Read standard titles and Creative Tonie names from the same household.
        returns nothing
        '''
        self.http.return_value = CreateReply(json.dumps({'data': {'households': [
            {'tonieboxes': [], 'creativeTonies': [{'id': 'other', 'name': 'Other'}]},
            {
                'tonieboxes': [{'id': 'box'}],
                'contentTonies': [{'id': 'one', 'title': ' Story '}],
                'creativeTonies': [
                    {'id': 'two', 'name': ' Mix '}, {'id': 'one', 'name': 'Duplicate'},
                    {'id': 'empty', 'name': ' '}, None,
                ],
            },
        ]}}))
        data = CheckToniebox.GetToniesBoxData(token='test', catalog=True)
        query = json.loads(self.http.call_args.args[0].data)['query']
        self.assertIn('contentTonies { id title }', query)
        self.assertIn('creativeTonies { id name }', query)
        self.assertEqual(CheckToniebox.GetPlaybackLabels(data), (None, {'one': 'Story', 'two': 'Mix'}))

    def test_invalid_catalog_cooldown(self):
        '''
        Reject zero cooldown before contacting Tonies.
        returns nothing
        '''
        self.config.read_text.return_value += '\n[monitor]\ncatalogCooldownSeconds = 0'
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertIn('catalogCooldownSeconds', self.err.getvalue())
        self.http.assert_not_called()

    def test_invalid_token_json_is_sanitized(self):
        '''
        Identify malformed token responses without printing raw data.
        returns nothing
        '''
        self.http.side_effect = self.CreateLoginFlow()[:2] + [CreateReply('private invalid JSON')]
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertIn('Token exchange', self.err.getvalue())
        self.assertNotIn('private', self.err.getvalue())
        self.assertEqual(self.http.call_count, 3)

    def test_missing_data_is_not_an_empty_list(self):
        '''
        Fail visibly on absent GraphQL data.
        returns nothing
        '''
        self.http.side_effect = self.CreateLoginFlow() + [CreateReply('{"data":null}')]
        self.assertEqual(CheckToniebox.main(['--live']), 1)
        self.assertIn('no usable data', self.err.getvalue())
        self.assertEqual(self.out.getvalue(), '')

    def test_watch_restart_status(self):
        '''
        Distinguish temporary service outages from rejected access and invalid certificates.
        returns nothing
        '''
        args = ['--live', '--watch', '--playback']
        self.enterContext(patch('CheckToniebox.CheckMQTTDependency'))
        with patch('ToniesFunctions.secrets.token_urlsafe', return_value='test'):
            for response, status in (
                (URLError(TimeoutError('private')), 75), (CreateReply(status=503), 75),
                (URLError(ssl.SSLCertVerificationError('private')), 1), (CreateReply(status=401), 1),
            ):
                self.http.side_effect = [response]
                self.assertEqual(CheckToniebox.main(args), status)
        self.assertEqual(self.http.call_count, 4)
        self.assertNotIn('private', self.err.getvalue())

    def test_configured_http_timeout(self):
        '''
        Verify every HTTP request uses the configured timeout.
        returns nothing
        '''
        self.config.read_text.return_value += '\n[monitor]\ntimeoutSeconds = 7'
        self.http.side_effect = self.CreateLoginFlow() + [CreateReply('{"data":{"households":[]}}')]
        self.assertEqual(CheckToniebox.main(['--live']), 0)
        self.assertEqual([call.args[0].timeout for call in self.http.call_args_list], [7] * 4)
