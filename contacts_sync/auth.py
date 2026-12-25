"""OAuth credentials, saved for each user in ~/.google/authdata."""

import os
import sys

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from . import network, report, storage
from .errors import SyncError

SCOPES = ['https://www.googleapis.com/auth/contacts']
LOCAL_HOST = '127.0.0.1'
LOCAL_PORT_ENV = 'GOOGLE_OAUTH_LOCAL_PORT'


def credentials_path(user):
    return storage.google_path('authdata', 'contacts-credentials-' + user + '.json')


def get_credentials(user):
    """Return valid credentials, asking the user to log in when necessary."""
    path = credentials_path(user)
    creds = None
    if os.path.exists(path):
        try:
            creds = Credentials.from_authorized_user_file(path, SCOPES)
        except ValueError as e:
            report.warn('ignoring {0}: {1}'.format(path, e))
    if creds and creds.valid:
        return creds

    if not (creds and creds.refresh_token and _refresh(creds, user)):
        creds = _login(user)
    storage.replace_private(path, creds.to_json())
    return creds


def _refresh(creds, user):
    """Refresh an access token. Return False if a new login is needed."""
    try:
        network.retry(lambda: creds.refresh(Request()), TransportError)
        return True
    except RefreshError as e:
        # The token was revoked or has expired, unless the error is transient
        if getattr(e, 'retryable', False):
            raise
        report.warn('token refresh failed for {0}: {1}'.format(user, e))
        return False


def _login(user):
    if not sys.stdin.isatty():
        raise SyncError('User {0} must log in. Run contacts-sync from a terminal.'.format(user))
    port = _local_port()
    print('Need new token for {0}:'.format(user))
    print('If browser runs on a different host, tunnel callback port first:')
    print('  ssh -L {0}:127.0.0.1:{0} <this-host>'.format(port))
    flow = InstalledAppFlow.from_client_secrets_file(
        storage.google_path('authdata', 'client_secret.json'), SCOPES)
    return flow.run_local_server(host=LOCAL_HOST, port=port, open_browser=False)


def _local_port():
    try:
        return int(os.environ.get(LOCAL_PORT_ENV, '8765'))
    except ValueError:
        raise SyncError(LOCAL_PORT_ENV + ' must be an integer port number') from None
