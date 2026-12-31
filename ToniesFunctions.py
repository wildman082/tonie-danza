'''Read Tonies metadata, monitor MQTT events and preview battery alerts locally.'''

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import ssl
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import (
    HTTPCookieProcessor, HTTPErrorProcessor, ProxyHandler, Request, build_opener,
)


LOGIN = 'https://login.tonies.com/auth/realms/tonies/protocol/openid-connect/'
CALLBACK = 'com.tonies.app:/oauthredirect'
API = 'https://api.tonie.cloud/v2/graphql'
BOXQUERY = 'query GetHouseholdsBoxes { households { tonieboxes { features } } }'
STREAMQUERY = 'query StreamTarget { me { uuid } households { tonieboxes { id name features macAddress } } }'
HISTORYQUERY = '''query PlaybackTarget {
    me { uuid }
    households {
        tonieboxes { id name features macAddress }
        contentTonies { id title }
        creativeTonies { id name }
    }
}'''


PREVIEWMARKER = Path(__file__).resolve().parent / 'data' / 'battery-preview.active'
HOST = 'ici.tonie.cloud'
RENEWBEFORESECONDS = 10
RETRYDELAYS = (2, 4, 8)
RATELIMITDELAYS = (60, 120, 240)
MAXRETRYAFTER = 3600
LIMIT = 256 * 1024
FIELDS = {
    'battery', 'batteryLevel', 'batteryPercentage', 'batteryPercent', 'batteryStatus',
    'charging', 'isCharging', 'chargingState', 'online', 'isOnline', 'connected',
    'playing', 'isPlaying', 'playback', 'playbackState', 'playerState', 'position',
    'chapter', 'chapterDuration', 'chapterUntilMs',
    'volume', 'currentVolume', 'tonie', 'tonieId', 'contentId', 'tagId', 'tagPresent',
    'power', 'powerSource', 'batteryState', 'batteryVoltage', 'batteryCharge',
    'charge', 'chargeLevel', 'charger', 'soc', 'percent', 'percentage', 'level',
    'voltage', 'pluggedIn', 'usb', 'presence', 'connection', 'connectivity',
    'audio', 'player', 'track', 'duration', 'progress', 'paused', 'tag',
    'status', 'state', 'reported', 'data', 'payload', 'value', 'timestamp', 'type',
}
LABELS = {name.lower(): name for name in FIELDS}


# Authentication and read-only GraphQL queries
class DiscoveryError(Exception):
    '''A discovery failure with a message safe for console output.'''

    def __init__(self, message, *, retryable=False):
        '''
        Mark recoverable errors explicitly for the affected operation.
        message (string): Sanitized failure description
        retryable (bool): Allow a watcher to reconnect, defaults to False
        returns nothing
        '''
        super().__init__(message)
        self.retryable = retryable


class NoRedirects(HTTPErrorProcessor):
    '''Leave redirect and error handling to the caller.'''

    def https_response(self, request, response):
        '''
        Prevent urllib from following redirects, including the login callback.
        request (Request): Outgoing request
        response (HTTPResponse): Original response
        returns the unchanged response
        '''
        return response

    http_response = https_response


class LoginForm(HTMLParser):
    '''Collect login actions without submitting form fields.'''

    def __init__(self):
        '''
        Initialize the HTML parser for a single login page.
        returns nothing
        '''
        super().__init__()
        self.actions = []

    def handle_starttag(self, tag, attrs):
        '''
        Record the action of each matching login form.
        tag (string): HTML element name
        attrs (list): Attribute pairs from HTMLParser
        returns nothing
        '''
        fields = dict(attrs)
        if tag == 'form' and fields.get('id') == 'kc-form-login':
            self.actions.append(fields.get('action'))


def GetToniesLoginAction(page, html):
    '''
    Resolve the form action and check the origin before attaching credentials.
    page (string): Trusted login page URL
    html (string): Login page body
    returns the validated URL or raises DiscoveryError for an unexpected form
    '''
    form = LoginForm()
    form.feed(html)
    form.close()
    if len(form.actions) != 1 or not form.actions[0]:
        raise DiscoveryError('Expected one login form with an action.')

    # Match the entire authority to reject user information and alternate ports.
    try:
        url = urljoin(page, form.actions[0])
        parts = urlsplit(url)
    except ValueError as error:
        raise DiscoveryError('Invalid login destination. Credentials withheld.') from error
    if (parts.scheme != 'https' or parts.fragment
            or parts.netloc.lower() not in {'login.tonies.com', 'login.tonies.com:443'}):
        raise DiscoveryError('Unexpected login destination. Credentials withheld.')
    return url


def _exchange(opener, request, stage, timeout, expected=200):
    '''
    Make a single bounded request without logging response content.
    opener (OpenerDirector): Session for this operation
    request (Request or string): Prepared request or trusted URL
    stage (string): Safe operation name for diagnostics
    timeout (integer): Socket timeout in seconds
    expected (integer): Required status, defaults to 200
    returns decoded text or the 302 callback URL, raises DiscoveryError on failure
    '''
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != expected:
                raise DiscoveryError(
                    f'{stage} stopped (HTTP {response.status}).',
                    retryable=response.status in (408, 429) or 500 <= response.status < 600,
                )
            if expected == 302:
                return response.headers.get('Location', '')
            body = response.read(1_000_001)
            if len(body) > 1_000_000:
                raise DiscoveryError(f'{stage} response too large.')
            return body.decode('utf-8')
    except (HTTPException, OSError, ValueError) as error:
        # urllib wraps TLS failures in URLError. A new login will not fix a bad certificate.
        reason = getattr(error, 'reason', error)
        transient = isinstance(error, (HTTPException, OSError)) and not isinstance(reason, ssl.SSLError)
        raise DiscoveryError(
            f'{stage} failed. Check connectivity and the service response.', retryable=transient,
        ) from error


def _read_object(body, stage):
    '''
    Decode a JSON object without exposing its content on failure.
    body (string): Response text
    stage (string): Safe operation name
    returns a dictionary or raises DiscoveryError for malformed data
    '''
    try:
        result = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise DiscoveryError(f'{stage} returned invalid JSON.') from error
    if not isinstance(result, dict):
        raise DiscoveryError(f'{stage} returned an unexpected response.')
    return result


def _exchange_token(session, fields, timeout, renewal):
    '''
    Exchange a login code or refresh token for an access token without following redirects.
    session (OpenerDirector): HTTPS session for this request
    fields (dict): Authorization code or refresh token form fields
    timeout (integer): Socket timeout in seconds
    renewal (dict or None): In-memory renewal state for a watcher
    returns an access token or raises DiscoveryError on a rejected or invalid response
    '''
    stage = 'Token refresh' if fields['grant_type'] == 'refresh_token' else 'Token exchange'
    request = Request(LOGIN + 'token', urlencode(fields).encode())
    started = time.monotonic()
    response = _exchange(opener=session, request=request, stage=stage, timeout=timeout)
    result = _read_object(body=response, stage=stage)
    token = result.get('access_token')
    if not isinstance(token, str) or not token or not token.isprintable():
        raise DiscoveryError('Missing or invalid access token.')

    # Keep the current refresh token if Tonies omits it from the response.
    if renewal is not None:
        refresh = result.get('refresh_token', renewal.get('refreshToken'))
        lifetime = result.get('expires_in')
        if not isinstance(refresh, str) or not refresh or not refresh.isprintable():
            raise DiscoveryError('Watch requires a valid refresh token.')
        if type(lifetime) is not int or lifetime < 60:
            raise DiscoveryError('Watch requires an access token valid for at least 60 seconds.')
        # The playback writer reads this token when it looks up missing titles.
        renewal.update(accessToken=token, refreshToken=refresh, renewAt=started + lifetime - RENEWBEFORESECONDS)
    return token


def GetToniesAccessToken(username, password, timeout=10, renewal=None):
    '''
    Perform one login and authorization code exchange using PKCE.
    username (string): Account email
    password (string): Account password
    timeout (integer): Socket timeout in seconds, defaults to 10
    renewal (dict): Store refresh details in memory for watch mode, defaults to None
    returns the access token or raises DiscoveryError if authentication fails
    '''
    # Keep cookies and the PKCE verifier local to this login.
    session = build_opener(ProxyHandler({}), NoRedirects(), HTTPCookieProcessor())
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    common = {
        'client_id': 'tonie-studio',
        'redirect_uri': CALLBACK,
        'scope': 'openid profile email',
    }
    page = LOGIN + 'auth?' + urlencode({
        **common, 'response_type': 'code', 'kc_locale': 'en-US', 'webview': 'app',
        'utm_source': 'app', 'cookieConsent': '0', 'state': state,
        'code_challenge': base64.urlsafe_b64encode(digest).decode().rstrip('='),
        'code_challenge_method': 'S256',
    })

    # Validate the destination before constructing the password POST.
    html = _exchange(opener=session, request=page, stage='Login page', timeout=timeout)
    action = GetToniesLoginAction(page=page, html=html)
    fields = urlencode({'username': username, 'password': password}).encode()
    location = _exchange(
        opener=session, request=Request(action, fields), stage='Login', timeout=timeout, expected=302,
    )

    # Parse the callback locally and bind it to this login attempt.
    target, _, query = location.partition('?')
    params = parse_qs(query, keep_blank_values=True)
    codes = params.get('code', [])
    if (target != CALLBACK or '#' in location or 'error' in params
            or params.get('state') != [state] or len(codes) != 1 or not codes[0]):
        raise DiscoveryError('Invalid login callback. Stopped before token exchange.')

    # Exchange the code only at the fixed token endpoint.
    fields = {
        **common, 'grant_type': 'authorization_code', 'code': codes[0], 'code_verifier': verifier,
    }
    return _exchange_token(session=session, fields=fields, timeout=timeout, renewal=renewal)


def RefreshToniesAccessToken(renewal, timeout=10):
    '''
    Refresh once without cookies, bearer headers or password fallback.
    renewal (dict): In-memory refresh token and deadline, updated on success
    timeout (integer): Socket timeout in seconds, defaults to 10
    returns the new access token or raises DiscoveryError if renewal fails
    '''
    fields = {
        'client_id': 'tonie-studio', 'grant_type': 'refresh_token',
        'refresh_token': renewal['refreshToken'],
    }
    return _exchange_token(
        session=build_opener(ProxyHandler({}), NoRedirects()), fields=fields,
        timeout=timeout, renewal=renewal,
    )


def _get_headers(token):
    '''
    Build headers for the fixed GraphQL endpoint.
    token (string): Tonies access token
    returns a dictionary of request headers
    '''
    return {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}


def GetToniesBoxData(token, stream=False, timeout=10, catalog=False):
    '''
    Request only the fields required for discovery or streaming.
    token (string): Tonies access token
    stream (bool): Include account UUID, box IDs, names and addresses, defaults to False
    timeout (integer): Socket timeout in seconds, defaults to 10
    catalog (bool): Include catalog labels for playback history, defaults to False
    returns the GraphQL data dictionary or raises DiscoveryError for failed or partial results
    '''
    # Use a separate session without login cookies and allow only fixed read queries.
    query = STREAMQUERY if stream else BOXQUERY
    if catalog:
        query = HISTORYQUERY
    request = Request(API, json.dumps({'query': query}).encode(), _get_headers(token))
    session = build_opener(ProxyHandler({}), NoRedirects())
    body = _exchange(opener=session, request=request, stage='Box query', timeout=timeout)
    result = _read_object(body=body, stage='Box query')
    if result.get('errors'):
        raise DiscoveryError('GraphQL reported errors. Box availability unknown.')
    if not isinstance(result.get('data'), dict):
        raise DiscoveryError('Box query returned no usable data.')
    return result['data']


def GetToniesBoxes(data):
    '''
    Flatten the household lists while distinguishing empty from unavailable.
    data (dict): GraphQL data returned by GetToniesBoxData
    returns a list of box dictionaries or raises DiscoveryError on incomplete data
    '''
    households = data.get('households')
    if not isinstance(households, list):
        raise DiscoveryError('Household list unavailable.')
    boxes = []
    for household in households:
        items = household.get('tonieboxes') if isinstance(household, dict) else None
        if not isinstance(items, list) or not all(isinstance(box, dict) for box in items):
            raise DiscoveryError('Box list unavailable.')
        boxes.extend(items)
    return boxes


# Battery readings and local alert previews
def GetBatterySettings(settings, marker=PREVIEWMARKER):
    '''
    Validate the optional battery section before connecting.
    settings (dict): Battery thresholds and recipient aliases from TOML
    marker (Path): Local episode marker, defaults to PREVIEWMARKER
    returns a validated dictionary or raises ValueError for invalid settings
    '''
    if not isinstance(settings, dict):
        raise ValueError('Use a [battery] table in secrets/tonies.toml.')

    # Keep a gap between the low threshold and the next eligible episode.
    low = settings.get('low', 20)
    reset = settings.get('reset', 30)
    if type(low) is not int or type(reset) is not int or not 0 <= low < reset <= 100:
        raise ValueError('Set whole percentages with 0 <= low < reset <= 100 in [battery].')

    recipients = settings.get('recipients', ['first', 'second'])
    if (not isinstance(recipients, list) or len(recipients) != 2
            or not all(isinstance(alias, str) and alias.strip() for alias in recipients)
            or recipients[0].strip() == recipients[1].strip()):
        raise ValueError('Set two distinct recipient aliases in [battery].')
    return {'low': low, 'reset': reset, 'recipients': recipients, 'marker': marker}


def ShowBatteryPreview(recipient, recipients, message):
    '''
    Display a WhatsApp preview without exposing recipient details.
    recipient (string): Alias for this preview
    recipients (list): Configured aliases in display order
    message (string): Preview text
    returns nothing and sends no notification
    '''
    print(f'WhatsApp preview {recipients.index(recipient) + 1}: {message}')


def PreviewBatteryAlerts(recipients, message):
    '''
    Preview each alert independently without logging recipient or exception details.
    recipients (list): Configured aliases in display order
    message (string): Low battery preview text
    returns nothing, reports individual failures and continues
    '''
    for number, recipient in enumerate(recipients, start=1):
        try:
            ShowBatteryPreview(recipient=recipient, recipients=recipients, message=message)
        except Exception:
            print(f'Battery preview {number} failed. Check the notification output.', file=sys.stderr)


def ProcessBatteryReading(settings, payload, retained):
    '''
    Report one battery event and preview alerts once per low episode.
    settings (dict): Validated battery settings
    payload (bytes): Battery JSON from the subscribed box
    retained (bool): Whether MQTT replayed a stored reading
    returns nothing, raises OSError if the episode marker cannot be updated
    '''
    # Missing or malformed data cannot trigger or reset an episode.
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError):
        data = None
    percent = data.get('percent') if isinstance(data, dict) else None
    if type(percent) not in (int, float) or not 0 <= percent <= 100:
        if not settings.get('quiet'):
            print(datetime.now(timezone.utc).isoformat(), 'Battery unavailable.')
        return

    # Limit diagnostic output to known status names.
    status = data.get('status')
    status = status.strip().lower() if isinstance(status, str) else ''
    if status not in {'charging', 'discharging', 'full', 'not_charging', 'unplugged'}:
        status = 'unknown'
    if not settings.get('quiet'):
        source = 'Retained (age unknown)' if retained else 'Event'
        print(datetime.now(timezone.utc).isoformat(), source, f'battery {percent}% ({status})')
    if retained:
        return

    # Allow another alert once the battery reaches the reset threshold.
    marker = settings['marker']
    if percent >= settings['reset']:
        marker.unlink(missing_ok=True)
        return
    if percent > settings['low'] or status in {'charging', 'full'}:
        return

    # Exclusive creation prevents duplicate previews across restarts.
    marker.parent.mkdir(exist_ok=True)
    try:
        marker.touch(exist_ok=False)
    except FileExistsError:
        if marker.is_file():
            return
        raise

    # Use the display name only in the alert. Reject control characters in API text.
    name = settings.get('tonieboxName')
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        name = 'Toniebox'
    message = f'{name.strip()} is at {percent}% battery. Please charge it.'
    worker = settings.get('worker')
    if worker is None:
        PreviewBatteryAlerts(recipients=settings['recipients'], message=message)
    else:
        worker.submit(PreviewBatteryAlerts, recipients=settings['recipients'], message=message)


# Optional playback recording
def NewPlaybackRecording(directory=None, writer=None):
    '''
    Prepare independent diagnostic and playback history outputs.
    directory (Path): Private daily JSONL directory, defaults to None
    writer (callable): Receives selected history rows, defaults to None
    returns recording settings or raises DiscoveryError if storage is unavailable
    '''
    if directory is not None:
        try:
            # On Windows, inherit the parent directory's permissions.
            directory.mkdir(mode=0o777 if os.name == 'nt' else 0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise DiscoveryError('Cannot prepare playback recording. Check data/playback/ permissions.') from error
    return {
        'directory': directory, 'writer': writer, 'run': uuid.uuid4().hex,
        'session': uuid.uuid4().hex, 'start': time.monotonic(),
    }


def WritePlaybackRecord(recording, event, utc, now, reading=None, keep=False):
    '''
    Save diagnostics locally and send selected events to the history writer.
    recording (dict): Recording settings from NewPlaybackRecording
    event (string): Connection, subscription, playback or termination event
    utc (datetime): UTC receipt time
    now (number): Monotonic receipt time
    reading (dict): Validated playback fields, defaults to None for session events
    keep (bool): Include in playback history, defaults to False
    returns nothing, raises DiscoveryError on writer failure or a playback-only file error
    '''
    row = {
        'timestamp': utc.isoformat(), 'session': recording['session'],
        'tonieboxId': recording.get('tonieboxId'),
        'elapsedSeconds': round(now - recording['start'], 6), 'event': event,
    }
    if reading is not None:
        # Keep the Tonie ID for catalog lookups. Omit the topic and raw payload.
        row.update({
            'tonie': reading['tonie'], 'retained': reading['retained'], 'state': reading['state'],
            'chapter': reading['chapter'], 'chapterDuration': reading['duration'],
            'chapterUntilMs': reading['until'],
        })

    # Close after each line and choose the file by receipt date, even across midnight.
    if recording['directory'] is not None:
        path = recording['directory'] / f'{utc.date()}.jsonl'
        try:
            with path.open('a', encoding='utf-8', newline='\n') as output:
                output.write(json.dumps(row, allow_nan=False) + '\n')
        except OSError as error:
            if not recording.get('shared'):
                raise DiscoveryError('Playback recording failed. Check free space and data/playback/ permissions.') from error
            recording['directory'] = None
            print('Local playback file unavailable. Check space and permissions. Monitoring continues.', file=sys.stderr)

    # A database failure must not trigger another upload from socket cleanup.
    if keep and recording['writer'] is not None:
        try:
            recording['writer'](dict(row, id=uuid.uuid4().hex, run=recording['run']))
        except DiscoveryError:
            recording['writer'] = None
            raise


def GetPlaybackObservation(payload, retained):
    '''
    Extract only recognized fields from a playback message.
    payload (bytes): Playback JSON
    retained (bool): Whether the broker replayed an earlier state
    returns normalized fields with unknown values represented by None
    '''
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        data = {}

    tonie = data.get('tonie')
    chapter = data.get('chapter')
    duration = data.get('chapterDuration')
    until = data.get('chapterUntilMs')
    if not isinstance(tonie, str) or not tonie or not tonie.isprintable():
        tonie = None
    if type(chapter) is not int or chapter < 0:
        chapter = None
    if type(duration) not in (int, float) or not 0 < duration <= 86400:
        duration = None
    if type(until) not in (int, float) or not 0 < until < 10**14:
        until = None

    # An explicit clear differs from an absent field or an unreadable message.
    state = 'unknown'
    if 'tonie' in data and data['tonie'] in (None, ''):
        state = 'cleared'
    elif data.get('paused') is True:
        state = 'paused'
    elif tonie and data.get('paused', False) is False and None not in (chapter, duration, until):
        state = 'playing'
    return {
        'tonie': tonie, 'state': state, 'retained': retained,
        'chapter': chapter, 'duration': duration, 'until': until,
    }


def EndPlaybackSession(sample):
    '''
    Keep only the last active chapter for the next connection.
    sample (dict): Playback state for one box
    returns nothing
    '''
    sample['reconnect'] = sample.pop('active', None)


def ProcessPlaybackReading(sample, payload, retained, now, utc):
    '''
    Record playback changes and check whether the same chapter is playing after a reconnect.
    sample (dict): Playback state for one box
    payload (bytes): Playback JSON
    retained (bool): Whether the broker replayed an earlier state
    now (number): Monotonic receipt time
    utc (datetime): UTC receipt time for comparing chapterUntilMs
    returns nothing, propagates recording errors
    '''
    # Only the first reading after reconnect can confirm the interrupted chapter.
    reading = GetPlaybackObservation(payload=payload, retained=retained)
    reconnect = sample.pop('reconnect', None)
    active = None
    if reading['state'] == 'playing':
        remaining = reading['until'] / 1000 - utc.timestamp()
        if 0 < remaining <= reading['duration'] + 2:
            active = (reading['tonie'], reading['chapter'], reading['until'])
    keep = not retained or (active is not None and active == reconnect)

    # Keep all local observations, including snapshots excluded from history.
    if sample.get('recording') is not None:
        WritePlaybackRecord(
            recording=sample['recording'], event='playback', utc=utc, now=now, reading=reading, keep=keep,
        )
    if not keep:
        print(utc.isoformat(), 'Retained playback snapshot excluded from history.')
        return

    # Every live change closes the previous interval, even if timing is unavailable.
    sample.pop('active', None)
    if active is not None:
        sample['active'] = active
        print(utc.isoformat(), f"Playing chapter {reading['chapter']}.")
    elif reading['state'] == 'playing':
        print(utc.isoformat(), 'Chapter timing inconsistent. Check the system clock.')
    else:
        print(utc.isoformat(), 'Playback paused, cleared or unavailable.')


# MQTT framing, event inspection and subscription handling
def CheckMQTTDependency():
    '''
    Check the transport version before reading credentials.
    Requires websockets
    returns nothing or raises ImportError for an unreviewed version
    '''
    import websockets

    if websockets.__version__ != '17.4':
        raise ImportError('Expected websockets 17.4.')


def GetMQTTLabel(key):
    '''
    Normalize known labels without echoing arbitrary names.
    key (string): Topic segment or JSON key
    returns a known label or a question mark
    '''
    return LABELS.get(key.lower().replace('_', '').replace('-', ''), '?')


def GetMQTTShape(value, depth=0):
    '''
    Describe a bounded sample of a JSON structure without its values.
    value (JSON value): Decoded data
    depth (integer): Current nesting level, defaults to 0
    returns a sanitized description
    '''
    if depth >= 5:
        return '...'
    if isinstance(value, dict):
        parts = []
        length = 0
        for key, child in value.items():
            part = f'{GetMQTTLabel(key)}: {GetMQTTShape(value=child, depth=depth + 1)}'
            length += len(part) + 2
            parts.append(part)
            if length >= 300:
                return '{' + ', '.join(parts)[:300] + '...}'
        return '{' + ', '.join(parts) + '}'
    if isinstance(value, list):
        return '[' + (GetMQTTShape(value=value[0], depth=depth + 1) if value else '') + ']'
    return {str: 'text', int: 'number', float: 'number', bool: 'bool', type(None): 'null'}[type(value)]


def EncodeMQTTString(value):
    '''
    Prefix a UTF-8 string with its two-byte MQTT length.
    value (string): Text to encode
    returns bytes or raises OverflowError if too long
    '''
    data = value.encode()
    return len(data).to_bytes(2, 'big') + data


def CreateMQTTPacket(kind, body):
    '''
    Frame a binary MQTT packet with a variable-length size.
    kind (integer): Packet type and flags
    body (bytes): Variable header and payload
    returns packet bytes
    '''
    size = len(body)
    header = bytearray([kind])
    while size >= 128:
        header.append(128 | (size % 128))
        size //= 128
    header.append(size)
    return bytes(header) + body


def ReceiveMQTTPacket(ws, buffer, deadline):
    '''
    Read one complete MQTT packet across WebSocket message boundaries.
    Requires websockets
    ws (WebSocket): Connected transport
    buffer (bytearray): Unconsumed bytes for this connection
    deadline (number): Absolute monotonic deadline in seconds
    returns kind and body, raises TimeoutError or DiscoveryError for invalid framing
    '''
    start = 0

    def ReadBytes(count):
        '''
        Advance the packet cursor without discarding partial input.
        count (integer): Required byte count
        returns bytes or raises TimeoutError when the deadline expires
        '''
        nonlocal start
        while len(buffer) < start + count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            message = ws.recv(timeout=remaining)
            if not isinstance(message, bytes):
                raise DiscoveryError('Expected binary MQTT data.')
            buffer.extend(message)
        result = bytes(buffer[start:start + count])
        start += count
        return result

    kind = ReadBytes(1)[0]
    # Each length byte carries seven bits. The high bit signals another byte.
    length = 0
    for shift in (0, 7, 14, 21):
        byte = ReadBytes(1)[0]
        length += (byte & 127) << shift
        if length > LIMIT:
            raise DiscoveryError('MQTT packet too large.')
        if byte < 128:
            # Keep partial packets in the buffer if the read times out.
            body = ReadBytes(length)
            del buffer[:start]
            return kind, body
    raise DiscoveryError('Invalid MQTT length.')


def ReportMQTTMessage(body, prefix, retained, topics, battery=None, sample=None):
    '''
    Route a publish to its enabled monitor, or inspect the schema in listen mode.
    body (bytes): QoS 0 MQTT publish body
    prefix (bytes): Subscribed box topic prefix
    retained (bool): Broker retained flag
    topics (dict): Per-run anonymous topic numbers
    battery (dict): Validated preview settings, defaults to None for schema reports
    sample (dict): Playback state for the run, defaults to None
    returns whether the message matched, raises DiscoveryError on marker failure in battery-only mode
    '''
    size = int.from_bytes(body[:2], 'big')
    topic = body[2:2 + size]
    if len(topic) != size or not topic.startswith(prefix):
        return False

    if sample is not None and topic == prefix + b'playback/state':
        ProcessPlaybackReading(
            sample=sample, payload=body[2 + size:], retained=retained,
            now=time.monotonic(), utc=datetime.now(timezone.utc),
        )
        return True

    # Skip unrelated payloads before decoding data in battery mode.
    if battery is not None:
        suffix = topic.rsplit(b'/', 1)[-1].decode('utf-8', errors='replace')
        if GetMQTTLabel(suffix) != 'battery':
            return False
        try:
            ProcessBatteryReading(settings=battery, payload=body[2 + size:], retained=retained)
        except OSError as error:
            if sample is None:
                raise DiscoveryError('Cannot update the battery preview marker. Check data/ permissions.') from error
            print('Battery preview skipped. Check data/ permissions. Playback continues.', file=sys.stderr)
        return True

    if sample is not None:
        return False

    # Expose schema and receipt time only.
    number = topics.setdefault(topic, len(topics) + 1)
    suffix = topic[len(prefix):].decode('utf-8', errors='replace')
    category = '/'.join(GetMQTTLabel(part) for part in suffix.split('/', 5)[:5])
    try:
        summary = GetMQTTShape(json.loads(body[2 + size:]))
    except (ValueError, RecursionError):
        summary = 'unrecognized payload'
    print(
        datetime.now(timezone.utc).isoformat(), 'Retained' if retained else 'Event',
        f'topic {number} ({category})', summary,
    )
    return True


def SubscribeToMQTTBox(token, ws, user, mac, timeout, buffer):
    '''
    Connect a clean MQTT session and request one read-only subscription.
    Requires websockets
    token (string): Access token for the MQTT password
    ws (WebSocket): Connected transport
    user (string): Account UUID
    mac (string): Validated box address
    timeout (integer): Connection acknowledgement timeout in seconds
    buffer (bytearray): Unconsumed bytes for this connection
    returns the requested topic prefix or raises DiscoveryError if the broker rejects the connection
    '''
    if ws.subprotocol != 'mqtt':
        raise DiscoveryError('MQTT subprotocol unavailable.')

    # MQTT 3.1 with a clean session and a 60-second keepalive.
    client = f'{user}_com.tonies.app_2.153.2_{uuid.uuid4()}'
    body = (
        EncodeMQTTString('MQIsdp') + b'\x03\xc2\x00\x3c'
        + EncodeMQTTString(client) + EncodeMQTTString(user) + EncodeMQTTString(token)
    )
    ws.send(CreateMQTTPacket(kind=0x10, body=body))
    ack = ReceiveMQTTPacket(ws=ws, buffer=buffer, deadline=time.monotonic() + timeout)
    # Only CONNACK code 3 indicates a temporarily unavailable broker.
    if ack == (0x20, b'\x00\x03'):
        raise DiscoveryError('MQTT server unavailable.', retryable=True)
    if ack != (0x20, b'\x00\x00'):
        raise DiscoveryError('MQTT connection not accepted.')

    # Subscribe to all topics for this box to receive retained snapshots.
    # The broker must acknowledge packet ID 1 at QoS 0.
    prefix = f'external/toniebox/{mac}/'
    body = b'\x00\x01' + EncodeMQTTString(prefix + '#') + b'\x00'
    ws.send(CreateMQTTPacket(kind=0x82, body=body))
    return prefix.encode()


def ObserveMQTTEvents(token, ws, user, mac, battery, watch, timeout, sampleSeconds, sample=None, renewAt=None):
    '''
    Observe the selected box until the sample ends or the watcher stops.
    Requires websockets
    token (string): Tonies access token
    ws (WebSocket): Connected transport
    user (string): Account UUID
    mac (string): Validated box address
    battery (dict or None): Preview settings or None for schema reports
    watch (bool): Continue with MQTT keepalives after subscription
    timeout (integer): Acknowledgement timeout in seconds
    sampleSeconds (integer): Seconds to listen when watch is False
    sample (dict): Playback state for the run, defaults to None
    renewAt (number): Monotonic time to end the session for renewal, defaults to None
    returns nothing, raises DiscoveryError on rejection or missed keepalive
    '''
    buffer = bytearray()
    prefix = SubscribeToMQTTBox(token=token, ws=ws, user=user, mac=mac, timeout=timeout, buffer=buffer)
    deadline = time.monotonic() + timeout
    subscribed = False
    topics = {}
    retained = events = ignored = 0
    awaitingPing = False

    # Playback and battery messages can arrive before the subscription acknowledgement.
    while True:
        if subscribed and renewAt is not None:
            if time.monotonic() >= renewAt:
                break
            deadline = min(deadline, renewAt)
        try:
            kind, body = ReceiveMQTTPacket(ws=ws, buffer=buffer, deadline=deadline)
        except TimeoutError as error:
            if not subscribed:
                raise DiscoveryError('No subscription acknowledgement.', retryable=True) from error
            if not watch:
                break
            if deadline == renewAt:
                # Recheck the monotonic clock before closing for renewal.
                continue
            if awaitingPing:
                raise DiscoveryError('MQTT keepalive timed out.', retryable=True) from error
            # Send PINGREQ and allow ten seconds for the broker's PINGRESP.
            ws.send(b'\xc0\x00')
            awaitingPing = True
            deadline = time.monotonic() + 10
            continue

        # SUBACK must match the packet ID and requested delivery level.
        if kind == 0x90 and not subscribed:
            if body != b'\x00\x01\x00':
                raise DiscoveryError('MQTT subscription not accepted.')
            subscribed = True
            if sample is not None and sample.get('recording') is not None:
                WritePlaybackRecord(
                    recording=sample['recording'], event='subscribed',
                    utc=datetime.now(timezone.utc), now=time.monotonic(),
                )
            mode = 'Watching for events.' if watch else f'Listening for {sampleSeconds} seconds.'
            print('Subscription accepted.', mode)
            deadline = time.monotonic() + (45 if watch else sampleSeconds)
        elif kind == 0xd0 and awaitingPing and body == b'':
            # PINGRESP confirms the connection is alive even when the box is idle.
            awaitingPing = False
            deadline = time.monotonic() + 45
        elif kind in (0x30, 0x31):
            # Both are QoS 0 PUBLISH packets. Only 0x31 marks a retained snapshot.
            matched = ReportMQTTMessage(
                body=body, prefix=prefix, retained=kind == 0x31, topics=topics, battery=battery, sample=sample,
            )
            if not matched:
                ignored += 1
            elif kind == 0x31:
                retained += 1
            else:
                events += 1

    ws.send(b'\xe0\x00')
    print(f'Matching messages: {retained + events} ({retained} retained, {events} non-retained).')
    if battery is not None:
        print(f'Other messages ignored: {ignored}.')
    print('Silence does not establish offline status.')


def _retry_after_seconds(headers):
    '''
    Read a bounded Retry-After delay without logging the response.
    headers (Headers): WebSocket handshake response headers
    returns seconds to wait or zero for a missing, ambiguous or invalid value
    '''
    values = headers.get_all('Retry-After')
    if len(values) != 1:
        return 0
    value = values[0].strip()
    try:
        if value.isascii() and value.isdecimal():
            return min(int(value), MAXRETRYAFTER)
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        return min(max(remaining, 0), MAXRETRYAFTER)
    except (ValueError, OverflowError):
        return 0


def _stream_failure(error):
    '''
    Classify a stream error without exposing server text, URLs or frame bodies.
    Requires websockets
    error (exception): Failure from one connection attempt
    returns a safe description and whether a watcher can retry
    '''
    from websockets.exceptions import ConnectionClosed, InvalidStatus

    if isinstance(error, ConnectionClosed):
        received = int(error.rcvd.code) if error.rcvd else None
        sent = int(error.sent.code) if error.sent else None
        message = f'WebSocket closed (received {received}, sent {sent}).'
        code = received if received is not None else sent
        return message, code in (None, 1000, 1001, 1011, 1012, 1013)
    if isinstance(error, InvalidStatus):
        status = error.response.status_code
        return f'WebSocket handshake failed (HTTP {status}).', status in (429, 500, 502, 503, 504)
    if isinstance(error, ssl.SSLError):
        return 'Stream TLS negotiation failed.', False
    if isinstance(error, DiscoveryError):
        return str(error), error.retryable
    if isinstance(error, OSError):
        return f'Stream connection failed ({type(error).__name__}).', True
    return 'Stream protocol error.', False


def ListenForMQTTEvents(
    token, data, battery=None, *, watch=False, timeout=10, sampleSeconds=45, playback=False, recording=None,
    renewal=None,
):
    '''
    Listen to one eligible box, renewing the connection for long-running watches.
    Requires websockets
    token (string): Tonies access token
    data (dict): GraphQL stream target response
    battery (dict): Preview settings, defaults to None for schema reports
    watch (bool): Continue listening with MQTT keepalives, defaults to False
    timeout (integer): Connection timeout in seconds, defaults to 10
    sampleSeconds (integer): Seconds to listen when watch is False, defaults to 45
    playback (bool): Observe chapter changes, defaults to False
    recording (dict): Playback file and history settings, defaults to None
    renewal (dict): In-memory token details for automatic reconnects, defaults to None
    returns nothing or raises DiscoveryError for a target or connection failure
    '''
    from websockets.exceptions import InvalidStatus, WebSocketException

    # Fail closed if the account has multiple boxes or invalid topic components.
    boxes = GetToniesBoxes(data)
    if len(boxes) != 1:
        raise DiscoveryError('Expected exactly one box with tngSettings.')
    features = boxes[0].get('features')
    if not isinstance(features, list) or 'tngSettings' not in features:
        raise DiscoveryError('Expected exactly one box with tngSettings.')
    mac = boxes[0].get('macAddress')
    if not isinstance(mac, str) or not re.fullmatch(r'[0-9a-fA-F]{12}|(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', mac):
        raise DiscoveryError('Unexpected box address format.')
    account = data.get('me')
    user = account.get('uuid') if isinstance(account, dict) else None
    if not isinstance(user, str) or not user:
        raise DiscoveryError('Account identifier unavailable.')

    if battery is not None and 'name' in boxes[0]:
        battery = dict(battery, tonieboxName=boxes[0]['name'])
    if recording is not None and not playback:
        raise ValueError('Recording requires playback mode.')
    sample = None
    if playback:
        # Use the box ID so a rename keeps its playback history together.
        boxId = boxes[0].get('id')
        if not isinstance(boxId, str) or not boxId.strip() or not boxId.isprintable():
            boxId = None
            print('Toniebox ID unavailable. Local recordings will omit box attribution.')
        sample = {'recording': recording, 'tonieboxId': boxId}
    # Keep one preview worker across renewals. Only the listener updates the marker.
    previewWorker = None
    if battery is not None and playback:
        previewWorker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='battery')
        battery = dict(battery, worker=previewWorker, quiet=True)
    retries = 0
    try:
        while True:
            # Refresh before reconnecting. A failed refresh stops this watch.
            renewAt = None
            if watch and renewal is not None:
                if time.monotonic() >= renewal['renewAt']:
                    print('Renewing Tonies access and resubscribing.')
                    token = RefreshToniesAccessToken(renewal=renewal, timeout=timeout)
                renewAt = renewal['renewAt']

            started = time.monotonic()
            try:
                _listen_once(
                    token=token, user=user, mac=mac, battery=battery, sample=sample,
                    watch=watch, timeout=timeout, sampleSeconds=sampleSeconds, renewAt=renewAt,
                )
                if renewAt is None:
                    return
                # A successful subscription alone must not reset the retry budget.
                retries = 0
            except (DiscoveryError, OSError, WebSocketException, ValueError) as error:
                message, transient = _stream_failure(error)
                if isinstance(error, DiscoveryError) and not transient:
                    raise
                if renewAt is None or not transient:
                    raise DiscoveryError(message) from error
                # Rate limits need a longer pause than a dropped connection.
                delays = RETRYDELAYS
                retryAfter = 0
                if isinstance(error, InvalidStatus) and error.response.status_code == 429:
                    delays = RATELIMITDELAYS
                    retryAfter = _retry_after_seconds(error.response.headers)
                if retries >= len(delays):
                    # Respect a final server delay before systemd can start a new login.
                    if retryAfter:
                        print(f'{message} Waiting {retryAfter:.1f}s before exiting.')
                        time.sleep(retryAfter)
                    raise DiscoveryError(f'{message} Reconnect limit reached.', retryable=True) from error

                elapsed = time.monotonic() - started
                delay = max(delays[retries], retryAfter) + secrets.randbelow(1000) / 1000
                retries += 1
                print(f'{message} Attempt lasted {elapsed:.1f}s.',
                      f'Retrying in {delay:.1f}s ({retries}/{len(delays)}).')
                time.sleep(delay)

            # Start a new session so disconnected time never counts as playback.
            if recording is not None:
                sample['recording'] = dict(recording, session=uuid.uuid4().hex, start=time.monotonic())
    finally:
        if previewWorker is not None:
            previewWorker.shutdown()


def _listen_once(token, user, mac, battery, sample, watch, timeout, sampleSeconds, renewAt):
    '''
    Open a verified WebSocket and close out this recording session on exit.
    Requires websockets
    token (string): Tonies access token
    user (string): Account UUID
    mac (string): Validated box address
    battery (dict or None): Battery preview settings
    sample (dict or None): Current playback and recording state
    watch (bool): Enable MQTT keepalives
    timeout (integer): Connection timeout in seconds
    sampleSeconds (integer): Seconds to listen when watch is False
    renewAt (number or None): Monotonic deadline for a planned reconnect
    returns nothing, propagates connection and recording errors
    '''
    from websockets.sync.client import connect

    recording = sample.get('recording') if sample is not None else None
    if recording is not None:
        recording['tonieboxId'] = sample['tonieboxId']

    # Wire logs can include credentials. A preconnected socket prevents redirects.
    logger = logging.Logger('listener')
    logger.disabled = True
    print('Opening read-only event stream.')
    with socket.create_connection((HOST, 443), timeout=timeout) as sock, connect(
        f'wss://{HOST}/', sock=sock, proxy=None, subprotocols=['mqtt'],
        additional_headers={'Authorization': f'Bearer {token}'},
        compression=None, open_timeout=timeout, close_timeout=3, max_size=LIMIT,
        logger=logger,
    ) as ws:
        if recording is not None:
            WritePlaybackRecord(
                recording=recording, event='connected', utc=datetime.now(timezone.utc), now=time.monotonic(),
            )
        # Distinguish a clean stop from a lost connection in history.
        finishInterval = False
        try:
            ObserveMQTTEvents(
                token=token, ws=ws, user=user, mac=mac, battery=battery, sample=sample,
                watch=watch, timeout=timeout, sampleSeconds=sampleSeconds, renewAt=renewAt,
            )
            finishInterval = True
        except KeyboardInterrupt:
            finishInterval = True
            raise
        finally:
            if sample is not None:
                now = time.monotonic()
                if recording is not None:
                    WritePlaybackRecord(
                        recording=recording, event='stopped' if finishInterval else 'disconnected',
                        utc=datetime.now(timezone.utc), now=now, keep='active' in sample,
                    )
                EndPlaybackSession(sample)
