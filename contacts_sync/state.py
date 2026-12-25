"""What each account held after the last sync, used to detect changes."""

import json
import os
import pickle
from dataclasses import asdict, dataclass
from typing import Optional

from .errors import SyncError
from .storage import google_path, replace_private

VERSION = 2


@dataclass
class Entry:
    """A synchronized contact, as last seen in one account."""
    updated: str                    # Server's modification time
    resource: Optional[str] = None  # Server's name for the contact
    content: Optional[dict] = None  # See fields.py. None if unknown.
    photo: Optional[dict] = None    # Address (url) and hash (sha256)
    photo_known: bool = False
    # The contact is in the account but not synchronized. See Contact.ignored.
    detached: bool = False


@dataclass
class GroupEntry:
    """A synchronized group, as last seen in one account."""
    name: str
    resource: str                   # Server's name for the group


class State:
    def __init__(self, user):
        self._path = google_path('contacts-sync-state-' + user + '.json')
        self.contacts = {}      # UID to Entry
        self.groups = {}        # UID to GroupEntry

        try:
            with open(self._path) as f:
                data = json.load(f)
            if data['version'] != VERSION:
                raise SyncError('{0} is from another version of contacts-sync'.format(self._path))
            self.contacts = {uid: Entry(**e) for uid, e in data['contacts'].items()}
            self.groups = {uid: GroupEntry(**g) for uid, g in data['groups'].items()}
        except FileNotFoundError:
            self._import_v1(google_path('contacts-sync-state-' + user))
        except (ValueError, KeyError, TypeError) as e:
            raise SyncError('Damaged file {0}: {1!r}'.format(self._path, e)) from e

    def _import_v1(self, path):
        """Read state from versions before 1.0, which held only update times."""
        if os.path.exists(path):
            with open(path, 'rb') as f:
                self.contacts = {uid: Entry(updated=e['updated'])
                                 for uid, e in pickle.load(f).items()}

    def save(self):
        replace_private(self._path, json.dumps(
            {'version': VERSION,
             'groups': {uid: asdict(g) for uid, g in self.groups.items()},
             'contacts': {uid: asdict(e) for uid, e in self.contacts.items()}}))
