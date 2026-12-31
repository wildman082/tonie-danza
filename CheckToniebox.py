'''
Check Toniebox features, inspect events, sample playback or preview low-battery alerts locally.
Only --live reads secrets/tonies.toml. It requires username and password strings.
Use --live --watch with [battery] and [playback] enabled switches. Set record
and supabase under [playback] to opt into each output for this command.
Optional [battery] settings are low, reset and recipients. Optional [monitor]
settings are timeoutSeconds, sampleSeconds and catalogCooldownSeconds. Battery mode writes an empty
episode marker and uses the box name in alert previews. --record saves local
playback observations with original Tonie and Toniebox IDs. --preview shows
which observations would be kept in playback history without uploading them.
--supabase writes selected playback events to the configured private database.
It requires [supabase] host, projectRef and password plus secrets/supabase-ca.crt.
No device commands or external notifications are sent.
'''

import argparse
import signal
import sys
import time
import tomllib
import uuid
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from queue import Full, Queue
from threading import Thread

from SupabaseFunctions import ConnectSupabase, GetSupabaseSettings, SaveSupabasePlayback
from ToniesFunctions import (
    CheckMQTTDependency, DiscoveryError, GetBatterySettings, GetToniesAccessToken,
    GetToniesBoxData, GetToniesBoxes, ListenForMQTTEvents, NewPlaybackRecording,
)


CONFIG = Path(__file__).resolve().parent / 'secrets' / 'tonies.toml'
WRITERBUFFER = 16


def ReadConfiguration(path):
    '''
    Load local credentials and validate monitoring intervals before authentication.
    path (Path): Private TOML file
    returns the configuration dictionary or raises DiscoveryError on invalid input
    '''
    try:
        config = tomllib.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as error:
        raise DiscoveryError('Check the location and syntax of secrets/tonies.toml.') from error

    # Never include the source line or credential values in an error.
    for key in ('username', 'password'):
        value = config.get(key)
        if not isinstance(value, str) or not value.strip():
            raise DiscoveryError(f'Check {key} in secrets/tonies.toml.')

    # Short checks finish before the broker expects a keepalive ping.
    monitor = config.setdefault('monitor', {})
    if not isinstance(monitor, dict):
        raise DiscoveryError('Use a [monitor] table in secrets/tonies.toml.')
    for key, default, maximum in (
        ('timeoutSeconds', 10, 60), ('sampleSeconds', 45, 55), ('catalogCooldownSeconds', 60, 3600),
    ):
        value = monitor.setdefault(key, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise DiscoveryError(f'Set [monitor] {key} to a whole number from 1 to {maximum}.')
    return config


def ShowBoxSummary(boxes):
    '''
    Report only the feature count and stream eligibility flag for each box.
    boxes (list): Box dictionaries from GetToniesBoxes
    returns nothing
    '''
    print(datetime.now(timezone.utc).isoformat(), f'Boxes returned: {len(boxes)}')
    for number, box in enumerate(boxes, 1):
        flags = box.get('features')
        if isinstance(flags, list) and all(isinstance(flag, str) for flag in flags):
            tng = 'present' if 'tngSettings' in flags else 'absent'
            summary = f'{len(flags)} features, tngSettings {tng}'
        else:
            summary = 'features unavailable'
        print(f'Box {number}: {summary}')


def PreviewPlaybackEvent(row):
    '''
    Describe one selected history row without printing private values.
    row (dict): Filtered playback or session end observation
    returns nothing and performs no writes
    '''
    label = 'matching snapshot' if row.get('retained') else row['event']
    print(row['timestamp'], f'Would save {label} to playback history.')


def GetPlaybackLabels(data, expectedBoxId=None):
    '''
    Select metadata from the one monitored household for database writes.
    data (dict): GraphQL playback target and catalog
    expectedBoxId (string): Require the original box on refresh, defaults to None at startup
    returns the box label and a title map or raises DiscoveryError for an ambiguous box
    '''
    boxes = GetToniesBoxes(data)
    if len(boxes) != 1:
        raise DiscoveryError('Expected exactly one Toniebox for playback history.')
    box = boxes[0]
    boxId = box.get('id')
    if not isinstance(boxId, str) or not boxId.strip() or not boxId.isprintable():
        raise DiscoveryError('Playback history requires a Toniebox ID.')
    if expectedBoxId is not None and boxId != expectedBoxId:
        raise DiscoveryError('The playback target changed during catalog refresh.')

    # Keep only names from the household that contains the box.
    household = next(item for item in data['households'] if item['tonieboxes'])
    titles = {}
    for collection, field in (('contentTonies', 'title'), ('creativeTonies', 'name')):
        items = household.get(collection)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get('id'), str):
                continue
            title = item.get(field)
            if isinstance(title, str) and title.strip():
                titles.setdefault(item['id'], title.strip())
    name = box.get('name')
    return name.strip() if isinstance(name, str) and name.strip() else None, titles


def SavePlaybackWithTitles(row, database, access, monitor):
    '''
    Refresh missing labels on demand before writing an eligible playback event.
    row (dict): Observation selected for Supabase
    database (dict): Writer state, cached titles and next permitted refresh time
    access (dict): Current Tonies access token, updated on watch renewal
    monitor (dict): Request timeout and catalog cooldown in seconds
    returns nothing, raises DiscoveryError on an unconfirmed database write
    '''
    tonie = row.get('tonie')
    if tonie and not database['titles'].get(tonie):
        now = time.monotonic()
        if now >= database.get('nextCatalogRefresh', now):
            # Limit attempts across all missing IDs, including unsuccessful lookups.
            database['nextCatalogRefresh'] = now + monitor['catalogCooldownSeconds']
            try:
                data = GetToniesBoxData(
                    token=access['accessToken'], stream=True, timeout=monitor['timeoutSeconds'], catalog=True,
                )
                _, titles = GetPlaybackLabels(data=data, expectedBoxId=row['tonieboxId'])
                database['titles'].update(titles)
            except DiscoveryError:
                print('Tonie catalog refresh failed. Saving playback without a new title.', file=sys.stderr)

    # Let the caller decide whether an unconfirmed write stops monitoring.
    SaveSupabasePlayback(database=database, row=row)


def QueuePlaybackEvent(row, writer):
    '''
    Queue a playback event without making the listener wait for Supabase.
    row (dict): Selected playback event
    writer (dict): Worker, bounded queue and producer's session state
    returns nothing, raises DiscoveryError if a standalone writer stopped
    '''
    if not writer['thread'].is_alive():
        if writer['shared']:
            return
        raise DiscoveryError('Supabase writer stopped. Check the earlier error.')

    # A dropped event could be a pause. Start a new history session on the
    # next live reading so the gap never counts as playback time.
    if writer.get('gap'):
        if row['event'] != 'playback' or row.get('retained'):
            return
        writer['sourceSession'] = row['session']
        writer['newSession'] = uuid.uuid4().hex
        writer['gap'] = False
    if row['session'] == writer.get('sourceSession'):
        row = dict(row, session=writer['newSession'])
    try:
        writer['pending'].put_nowait(row)
    except Full:
        writer['gap'] = True
        print('Supabase writer busy. Playback event skipped. Check history for gaps.', file=sys.stderr)


def RunPlaybackWriter(database, pending, save):
    '''
    Write queued events to Supabase in the order the listener received them.
    database (dict): Validated writer settings and cached titles
    pending (Queue): Playback events in arrival order. None signals shutdown.
    save (callable): Write one event with catalog labels
    returns when the queue signals shutdown or a permanent error stops the writer
    '''
    retryAt = 0
    delay = 60
    failedSession = None
    row = None
    while True:
        try:
            if database.get('connection') is None:
                database['connection'] = ConnectSupabase(database['settings'])
                print('Supabase playback writes enabled for one Toniebox. No historical files will be uploaded.')
            if row is not None:
                save(row)
            delay = 60
            retryAt = 0
        except Exception as error:
            # A bad database configuration or an unexpected writer error must not stop battery alerts.
            connection = database.pop('connection', None)
            if connection is not None:
                connection.close()
            if isinstance(error, DiscoveryError) and error.retryable:
                retryAt = time.monotonic() + delay
                # Only a failed write can leave a gap in an existing playback session.
                if connection is not None and row is not None:
                    failedSession = row['session']
                print(f'Supabase unavailable. Playback history may have gaps. Retrying on a live event '
                      f'after at least {delay}s outside the failed session.', file=sys.stderr)
                delay = min(delay * 2, 900)
            else:
                print('Supabase writes disabled. Check the connection, certificate and writer permissions, '
                      'then restart.', file=sys.stderr)
                return

        # After a failure, wait out the retry delay and resume on a live
        # reading outside the failed session.
        while True:
            row = pending.get()
            if row is None:
                return
            if not retryAt or (time.monotonic() >= retryAt and row['session'] != failedSession
                               and row['event'] == 'playback' and not row.get('retained')):
                break


def StartPlaybackWriter(database, recording, access, monitor):
    '''
    Start the background Supabase writer for a short check or continuous monitoring.
    database (dict): Validated settings and box labels
    recording (dict): Playback output settings
    access (dict): Current Tonies access token for title lookups
    monitor (dict): Timeouts and title lookup cooldown
    returns the worker state for shutdown
    '''
    pending = Queue(maxsize=WRITERBUFFER)
    save = partial(SavePlaybackWithTitles, database=database, access=access, monitor=monitor)
    thread = Thread(
        target=RunPlaybackWriter, name='supabase', daemon=True,
        kwargs={'database': database, 'pending': pending, 'save': save},
    )
    writer = {'thread': thread, 'pending': pending, 'shared': recording['shared']}
    recording['writer'] = partial(QueuePlaybackEvent, writer=writer)
    thread.start()
    return writer


def StopPlaybackWriter(writer, database):
    '''
    Drain queued observations within the service shutdown window.
    writer (dict): Database worker and pending events
    database (dict): Connection and confirmed event count
    returns True if the writer finished without an outstanding failure
    '''
    thread = writer['thread']
    if thread.is_alive():
        try:
            writer['pending'].put(None, timeout=2)
            thread.join(timeout=20)
        except Full:
            print('Supabase writer backlog at shutdown.', file=sys.stderr)
    if thread.is_alive():
        print('Supabase writes still pending at shutdown. Check history for gaps.', file=sys.stderr)
        return False

    # Close only after the worker has stopped using the connection.
    if database.get('connection') is None:
        return False
    database['connection'].close()
    print(f"Supabase events confirmed this run: {database.get('confirmed', 0)}")
    return True


def GetWatchSwitch(config, section, key, default=False):
    '''
    Read one boolean setting without accepting strings or numbers.
    config (dict): Local TOML settings
    section (string): Feature table
    key (string): Switch name
    default (bool): Fallback when omitted, defaults to False
    returns a boolean or raises DiscoveryError for invalid settings
    '''
    settings = config.get(section, {})
    if not isinstance(settings, dict) or type(settings.get(key, default)) is not bool:
        raise DiscoveryError(f'Set [{section}] {key} to true or false.')
    return settings.get(key, default)


def ConfigureWatch(args, config):
    '''
    Apply watch settings before opening either output.
    args (Namespace): Parsed command options updated in place
    config (dict): Local TOML settings
    returns nothing, raises DiscoveryError for invalid switches or no enabled features
    '''
    # Only a plain --live --watch command reads recording destinations from TOML.
    service = not (args.playback or args.battery)
    args.playback = GetWatchSwitch(config=config, section='playback', key='enabled', default=args.playback)
    args.battery = GetWatchSwitch(config=config, section='battery', key='enabled', default=args.battery)
    if not (args.playback or args.battery):
        raise DiscoveryError('Enable playback or battery monitoring for --watch.')
    if not args.playback:
        args.record = args.preview = args.supabase = False
    elif service:
        args.record = GetWatchSwitch(config=config, section='playback', key='record')
        args.supabase = GetWatchSwitch(config=config, section='playback', key='supabase')


def PrepareRecording(args, config, database):
    '''
    Validate optional playback outputs before login.
    args (Namespace): Enabled recording modes
    config (dict): Local TOML settings
    database (dict): Receives validated writer settings if enabled
    returns recording settings or None, raises DiscoveryError on a standalone output failure
    '''
    if not (args.record or args.preview or args.supabase):
        return None

    # A failed playback output must leave battery monitoring available.
    if args.supabase:
        try:
            database['settings'] = GetSupabaseSettings(
                settings=config.get('supabase'), certificate=CONFIG.parent / 'supabase-ca.crt',
                timeout=config['monitor']['timeoutSeconds'],
            )
        except DiscoveryError as error:
            if not args.battery:
                raise
            print(f'{error} Supabase disabled until restart. Battery monitoring continues.', file=sys.stderr)

    directory = CONFIG.parent.parent / 'data' / 'playback' if args.record else None
    preview = PreviewPlaybackEvent if args.preview else None
    try:
        recording = NewPlaybackRecording(directory=directory, writer=preview)
    except DiscoveryError:
        if not args.battery:
            raise
        print('Cannot prepare local playback files. Check data/ permissions. Monitoring continues.', file=sys.stderr)
        recording = NewPlaybackRecording(writer=preview)
    recording['shared'] = args.battery
    if recording['directory'] is not None:
        print('Recording private playback observations in data/playback/.')
    if args.preview:
        print('Previewing playback history. No database writes.')
    return recording


def ParseArguments(argv):
    '''
    Validate explicit CLI modes before reading credentials.
    argv (list or None): Command arguments or None to use sys.argv
    returns parsed arguments, argparse exits 2 on invalid flags
    '''
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--live', action='store_true', help='Log in and query boxes once')
    parser.add_argument('--listen', action='store_true', help='Inspect event structure (requires --live)')
    parser.add_argument('--battery', action='store_true', help='Preview battery alerts (requires --live)')
    parser.add_argument('--playback', action='store_true', help='Observe playback changes without displaying private IDs')
    parser.add_argument('--record', action='store_true', help='Append playback observations to daily local JSONL files')
    history = parser.add_mutually_exclusive_group()
    history.add_argument('--preview', action='store_true', help='Show which playback events would be saved without uploading')
    history.add_argument('--supabase', action='store_true', help='Write selected live playback events to Supabase')
    parser.add_argument('--watch', action='store_true', help='Monitor enabled features with token renewal and reconnects')
    args = parser.parse_args(argv)
    if args.listen and (args.battery or args.playback or args.watch):
        parser.error('--listen cannot be combined with battery or playback monitoring')
    for name in ('record', 'preview', 'supabase'):
        if getattr(args, name) and not (args.live and args.playback):
            parser.error(f'--{name} requires --live --playback')
    if not args.live:
        parser.print_help()
    return args


def main(argv=None):
    '''
    Authenticate once and run discovery or the selected monitor.
    Requires websockets for streaming modes only
    argv (list): Command arguments, defaults to sys.argv when None
    returns 0 on success or cancellation, 75 on temporary watch failures and 1 on other failures
    '''
    args = ParseArguments(argv)
    if not args.live:
        return 0

    stream = args.listen or args.battery or args.playback or args.watch
    database = {}
    writer = None
    finished = True
    try:
        if stream:
            try:
                CheckMQTTDependency()
            except ImportError as error:
                raise DiscoveryError('Install the reviewed listener dependency from requirements.txt.') from error
        config = ReadConfiguration(CONFIG)
        monitor = config['monitor']
        if args.watch:
            ConfigureWatch(args=args, config=config)
        battery = None
        if args.battery:
            try:
                battery = GetBatterySettings(config.get('battery', {}))
            except ValueError as error:
                raise DiscoveryError(str(error)) from error
            print('Battery monitoring enabled. Preview only. No messages will be sent.')
        recording = PrepareRecording(args=args, config=config, database=database)
        if args.watch and args.playback and not args.preview and 'settings' not in database:
            if recording is None or recording['directory'] is None:
                print('Warning: No playback history will be saved. Enable local recording or Supabase.',
                      file=sys.stderr)

        # Release the configuration containing the password once login succeeds.
        renewal = {} if args.watch else None
        token = GetToniesAccessToken(
            username=config['username'].strip(), password=config['password'], timeout=monitor['timeoutSeconds'],
            renewal=renewal,
        )
        del config

        # The optional catalog is fetched by the writer only when a title is needed.
        data = GetToniesBoxData(token=token, stream=stream, timeout=monitor['timeoutSeconds'])
        if not stream:
            ShowBoxSummary(GetToniesBoxes(data))
            return 0
        if 'settings' in database:
            database['name'], database['titles'] = GetPlaybackLabels(data)
            access = renewal if args.watch else {'accessToken': token}
            writer = StartPlaybackWriter(database=database, recording=recording, access=access, monitor=monitor)
        ListenForMQTTEvents(
            token=token, data=data, battery=battery, watch=args.watch, playback=args.playback, renewal=renewal,
            timeout=monitor['timeoutSeconds'], sampleSeconds=monitor['sampleSeconds'], recording=recording,
        )
    except KeyboardInterrupt:
        print('Check stopped.')
    except DiscoveryError as error:
        print(error, file=sys.stderr)
        return 75 if args.watch and error.retryable else 1
    except Exception:
        # Unexpected library exceptions can contain private URLs or payloads.
        print('Unexpected failure during the Toniebox check. Stopping.', file=sys.stderr)
        return 1
    finally:
        if writer is not None:
            finished = StopPlaybackWriter(writer=writer, database=database)
    if not finished and not args.battery:
        return 1
    return 0


if __name__ == '__main__':
    # Unwind the socket context on service termination as well as Ctrl+C.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main())
