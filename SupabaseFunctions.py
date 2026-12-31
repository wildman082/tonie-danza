'''Write selected Tonie DANZA playback observations to private PostgreSQL tables.'''

import re
import time

from ToniesFunctions import DiscoveryError


WRITERROLE = 'danza_writer'
SAVEPLAYBACK = '''
    select danza.save_playback(
        %s::uuid, %s::timestamptz, %s::uuid, %s::uuid, %s::double precision,
        %s::text, %s::text, %s::text, %s::text, %s::text, %s::text,
        %s::integer, %s::double precision, %s::double precision, %s::boolean
    )
'''


def GetSupabaseSettings(settings, certificate, timeout=10):
    '''
    Validate the shared session pooler and restrict the login to the writer role.
    settings (dict): Private supabase table with projectRef, host and password
    certificate (Path): Supabase root certificate
    timeout (integer): Connection and statement timeout in seconds, defaults to 10
    returns connection settings or raises DiscoveryError for invalid configuration
    '''
    if not isinstance(settings, dict):
        raise DiscoveryError('Configure [supabase] in secrets/tonies.toml before using --supabase.')
    host = settings.get('host')
    project = settings.get('projectRef')
    password = settings.get('password')
    if not isinstance(host, str) or not re.fullmatch(r'aws-[0-9]+-[a-z0-9-]+\.pooler\.supabase\.com', host):
        raise DiscoveryError('Use the Supabase session pooler hostname without a port or URL.')
    if not isinstance(project, str) or not re.fullmatch(r'[a-z0-9]{20}', project):
        raise DiscoveryError('Check [supabase] projectRef in secrets/tonies.toml.')
    if not isinstance(password, str) or not password.strip() or not password.isprintable():
        raise DiscoveryError('Set the dedicated writer password under [supabase].')
    if not certificate.is_file():
        raise DiscoveryError('Save the Supabase database CA certificate as secrets/supabase-ca.crt.')
    return {
        'host': host, 'port': 5432, 'dbname': 'postgres', 'user': f'{WRITERROLE}.{project}',
        'password': password, 'sslmode': 'verify-full', 'sslrootcert': str(certificate),
        'connect_timeout': timeout, 'autocommit': True, 'prepare_threshold': None,
    }


def ConnectSupabase(settings):
    '''
    Check the writer and its schema before starting observation.
    Requires psycopg
    settings (dict): Validated options from GetSupabaseSettings
    returns an open connection or raises DiscoveryError without printing private details
    '''
    try:
        import psycopg
    except ImportError as error:
        raise DiscoveryError('Install the pinned Psycopg packages from requirements.txt.') from error

    connection = None
    try:
        connection = psycopg.connect(**settings)
        # Session mode preserves this timeout for all following writes.
        connection.execute(
            "select set_config('statement_timeout', %s, false)", (f"{settings['connect_timeout']}s",),
        )
        role, canWrite, directAccess = connection.execute('''
            select current_user,
                   has_function_privilege(to_regproc('danza.save_playback'), 'EXECUTE'),
                   has_table_privilege('danza.playback_events', 'SELECT, INSERT, UPDATE, DELETE')
        ''').fetchone()
        if role != WRITERROLE or not canWrite or directAccess:
            raise DiscoveryError('Unexpected Supabase writer privileges. Check the playback schema.')
        return connection
    except (psycopg.Error, DiscoveryError) as error:
        if connection is not None:
            connection.close()
        if isinstance(error, DiscoveryError):
            raise
        # libpq can report login and TLS failures without a SQLSTATE. Never print its text.
        retryable = isinstance(error, psycopg.OperationalError) and _is_transient(error)
        raise DiscoveryError(
            'Supabase check failed. Check the pooler, certificate, writer and schema.', retryable=retryable,
        ) from error


def _is_transient(error):
    '''
    Recognize statement cancellations and connection outages without repeatedly attempting a rejected login.
    error (exception): PostgreSQL failure
    returns True for a transport outage or temporary service unavailability
    '''
    if error.sqlstate:
        return error.sqlstate in ('08000', '08001', '08003', '08006', '57014', '57P01', '57P02', '57P03')
    message = str(error).lower()
    return any(reason in message for reason in (
        'timeout', 'timed out', 'connection refused', 'connection reset', 'network is unreachable',
        'could not translate host', 'temporary failure in name resolution', 'server closed the connection',
    ))


def SaveSupabasePlayback(database, row):
    '''
    Save a single observation and any known labels in one atomic statement.
    Requires psycopg
    database (dict): Writer connection, settings, box name and title lookup
    row (dict): Filtered playback event with a stable ID for retries
    returns nothing or raises DiscoveryError if the write cannot be confirmed
    '''
    import psycopg

    # Never forward account IDs, MAC addresses, raw messages or authentication data.
    tonie = row.get('tonie')
    values = (
        row['id'], row['timestamp'], row['run'], row['session'], row['elapsedSeconds'],
        row['tonieboxId'], database['name'], tonie, database['titles'].get(tonie),
        row['event'], row.get('state'), row.get('chapter'), row.get('chapterDuration'),
        row.get('chapterUntilMs'), row.get('retained'),
    )
    for attempt in range(2):
        try:
            database['connection'].execute(SAVEPLAYBACK, values)
            database['confirmed'] = database.get('confirmed', 0) + 1
            return
        except psycopg.Error as error:
            # Retry only a lost session. The same event UUID prevents a duplicate.
            lost = database['connection'].broken and error.sqlstate not in ('28000', '28P01')
            if attempt or not lost:
                raise DiscoveryError(
                    'Supabase write unconfirmed. Check history before restarting.', retryable=lost or _is_transient(error),
                ) from error
            database['connection'].close()
            print('Lost Supabase connection. Reconnecting once for this event.')
            time.sleep(1)
            database['connection'] = ConnectSupabase(database['settings'])
