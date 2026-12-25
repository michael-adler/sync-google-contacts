"""Location, privacy and integrity of local files, all under ~/.google."""

import contextlib
import fcntl
import os

from .errors import SyncError


def google_path(*names):
    return os.path.join(os.path.expanduser('~'), '.google', *names)


def open_private(path, mode):
    """Open for writing a file that only the current user may access."""
    f = open(path, mode, opener=lambda p, flags: os.open(p, flags, 0o600))
    try:
        # The file may already exist with other permissions
        os.fchmod(f.fileno(), 0o600)
    except OSError:
        f.close()
        raise
    return f


def replace_private(path, text):
    """Atomically replace a private file, so interruption can't damage it."""
    tmp = path + '.tmp'
    with open_private(tmp, 'w') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


@contextlib.contextmanager
def sync_lock():
    """Allow one synchronization at a time.

    Contacts added by an overlapping run could appear to have been deleted.
    The file is not removed, since another run may already have it open.
    """
    os.makedirs(google_path('authdata'), mode=0o700, exist_ok=True)
    with open_private(google_path('contacts-sync.lock'), 'w') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError('Another contacts-sync is running. '
                            'No contacts were synchronized.') from None
        yield
