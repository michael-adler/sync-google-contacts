"""Record contacts before they are overwritten or deleted, for recovery."""

import datetime
import json
import os

from .storage import google_path, open_private

MAX_SIZE = 20 * 1024 * 1024


class Journal:
    def __init__(self, enabled=True):
        self._enabled = enabled
        self._path = google_path('contacts-sync-journal.jsonl')

    def record(self, user, action, person):
        """Save the API's full version of a contact. Must precede the change."""
        if not self._enabled:
            return
        if os.path.exists(self._path) and os.path.getsize(self._path) > MAX_SIZE:
            os.replace(self._path, self._path + '.old')
        with open_private(self._path, 'a') as f:
            f.write(json.dumps({'time': datetime.datetime.now().isoformat(timespec='seconds'),
                                'user': user, 'action': action, 'person': person}) + '\n')
            f.flush()
            os.fsync(f.fileno())
