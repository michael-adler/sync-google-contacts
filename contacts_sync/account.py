"""One account's contacts and groups, as loaded from the server."""

import hashlib
from dataclasses import dataclass, field
from typing import Optional

from . import people_api, report
from .errors import ContactRejected
from .fields import MY_CONTACTS, get_content, get_group_names, get_tags, limit_groups
from .merge import changed_fields
from .state import Entry


@dataclass
class Contact:
    person: dict                    # From the API
    uid: Optional[str] = None       # Set by identity.assign_uids()
    # In a private group. Never copied to other accounts.
    private: bool = False
    # Is blank or in no group. Not synchronized, but not deleted either.
    ignored: bool = False
    # In a group created or deleted while loading. Wait for the next run.
    unresolved: bool = False
    # Is private in another account but was changed here, so isn't deleted
    kept: bool = False
    # Was deleted from the server by this run
    deleted: bool = False
    # UIDs on the server, or from the last sync if the server lost them
    known_uids: list = field(default_factory=list)
    content: dict = field(default_factory=dict)

    @property
    def resource(self):
        return self.person['resourceName']

    @property
    def tags(self):
        return get_tags(self.person)

    @property
    def shared(self):
        return not (self.private or self.ignored or self.unresolved)

    @property
    def name(self):
        """Name of a person or organization or None."""
        for item in self.person.get('names', []):
            if item.get('displayName') or item.get('unstructuredName'):
                return item.get('displayName') or item['unstructuredName']
        for item in self.person.get('organizations', []):
            if item.get('name'):
                return item['name']
        return None

    @property
    def label(self):
        """Describes the contact in messages, even if it has no name."""
        values = (i.get('value') for f in ('nicknames', 'emailAddresses', 'phoneNumbers')
                  for i in self.person.get(f, []))
        return self.name or next(filter(None, values), '[no name]')

    @property
    def blank(self):
        return not self.content.keys() - {'clientData', 'memberships'}

    @property
    def updated(self):
        return max((s.get('updateTime', '') for s in
                    self.person.get('metadata', {}).get('sources', [])),
                   key=time_key, default='')

    @property
    def photo_url(self):
        """Address of the photo or None. Default photos are drawn by Google."""
        return next((p['url'] for p in self.person.get('photos', [])
                     if p.get('url') and not p.get('default')), None)


def time_key(updated):
    """Sortable form of an API time, which may or may not have a fraction."""
    seconds, _, fraction = updated.rstrip('Z').partition('.')
    return seconds, fraction.ljust(9, '0')


class Account:
    def __init__(self, user, api, state):
        self.user = user
        self.api = api
        self.state = state
        # Load groups last so that they include the groups of all contacts
        self.contacts = [Contact(p) for p in api.list_contacts()]
        self.groups = api.list_groups()
        self.resources = {c.resource for c in self.contacts}
        self.group_uids = {}        # Resource name to UID
        self.group_resources = {}   # UID to resource name
        self.deleted_groups = {}    # To be deleted. Resource name to UID.
        self._photos = {}

    def classify_contacts(self, group_uids, deleted_groups, private_uids):
        """Interpret contacts, once the UIDs of groups are known."""
        self.set_group_uids(group_uids)
        self.deleted_groups = deleted_groups
        known = {g['resourceName'] for g in self.groups}
        old_uids = {e.resource: uid for uid, e in self.state.contacts.items() if e.resource}
        tagged = {t for c in self.contacts for t in c.tags}
        for contact in self.contacts:
            groups = get_group_names(contact.person)
            contact.private = any(group_uids.get(g) in private_uids for g in groups)
            contact.unresolved = any(g not in known for g in groups)
            contact.content = self._get_content(contact.person)
            contact.ignored = not contact.private and (not groups or contact.blank)
            old = old_uids.get(contact.resource)
            contact.known_uids = contact.tags or ([old] if old and old not in tagged else [])

    def set_group_uids(self, group_uids):
        self.group_uids = group_uids
        self.group_resources = {uid: name for name, uid in group_uids.items()}

    def replace_person(self, contact, person):
        """Store the server's response to an update."""
        contact.person = person
        contact.content = self._get_content(person)

    def _get_content(self, person):
        content = get_content(person, self.group_uids)
        if self.loses_all_groups(person):
            content['memberships'] = [MY_CONTACTS]
        return content

    def loses_all_groups(self, person):
        """Is a contact only in groups that will be deleted? It must be moved to
        myContacts, since a contact in no group isn't synchronized."""
        groups = get_group_names(person)
        return bool(groups) and all(g in self.deleted_groups for g in groups)

    def is_changed(self, contact, entry):
        """Was a contact changed since the last sync, as far as is known?"""
        if entry is None or entry.detached:
            return True
        if entry.content is None:
            return time_key(contact.updated) > time_key(entry.updated)
        # Losing a group that was deleted isn't a change to the contact
        base = limit_groups(entry.content, self.group_uids.values())
        return bool(changed_fields(contact.content, base) or self.photo_changed(contact, entry))

    def get_photo(self, url):
        if url not in self._photos:
            self._photos[url] = people_api.download_photo(url)
        return self._photos[url]

    def photo_changed(self, contact, entry):
        """Has the photo changed since the last sync?"""
        old = entry.photo
        url = contact.photo_url
        if not url or not old:
            return bool(url) != bool(old)
        if url == old['url'] or not old['sha256']:
            return False
        # The address might change even though the photo hasn't
        try:
            return _sha256(self.get_photo(url)) != old['sha256']
        except ContactRejected as e:
            # The saved state is kept, so the next run will compare them again
            report.warn('unable to check the photo of "{0}" ({1}): {2}'.format(
                contact.label, self.user, e))
            return False

    def make_entry(self, contact, old):
        """Describe a contact that is now synchronized."""
        url = contact.photo_url
        photo = None
        photo_known = True
        if url and old and old.photo and old.photo['url'] == url and old.photo['sha256']:
            photo = old.photo
        elif url:
            try:
                photo = {'url': url, 'sha256': _sha256(self.get_photo(url))}
            except ContactRejected:
                # Keep the old state, so that a change is noticed by the next run
                photo = old.photo if old else None
                photo_known = bool(old and old.photo_known)
        return Entry(updated=contact.updated, resource=contact.resource,
                     content=contact.content, photo=photo, photo_known=photo_known)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()
