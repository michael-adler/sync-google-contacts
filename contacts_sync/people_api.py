"""Requests to the Google People API for one account."""

import base64
import copy
import json
import re
import urllib.error
import urllib.request
import uuid

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from . import network
from .errors import ContactChanged, ContactRejected, SyncError
from .fields import MY_CONTACTS, SYNC_FIELDS
from .network import execute_read, execute_write

READ_FIELDS = ','.join(sorted(SYNC_FIELDS | {'metadata', 'photos'}))
GROUP_FIELDS = 'clientData,groupType,metadata,name'
# Only data the user stored in the contact, not the person's own profile
SOURCE = 'READ_SOURCE_TYPE_CONTACT'

PAGE_SIZE = 500
# Contacts in one change to a group's members
MAX_MODIFY = 1000
# Lists of contacts hold only this many of a contact's items in some fields
LIST_LIMIT = 100
LIMITED_FIELDS = ('emailAddresses', 'phoneNumbers')


class PeopleApi:
    def __init__(self, credentials):
        service = build('people', 'v1', credentials=credentials)
        self._people = service.people()
        self._groups = service.contactGroups()

    def list_contacts(self):
        """Load all contacts. An incomplete list must never be returned, since
        missing contacts would appear to have been deleted."""
        found = {}
        total = None
        connections = self._people.connections()
        request = connections.list(resourceName='people/me', pageSize=PAGE_SIZE,
                                   sources=SOURCE, personFields=READ_FIELDS)
        while request:
            response = execute_read(request)
            total = response.get('totalItems', total)
            for person in response.get('connections', []):
                found[person['resourceName']] = person
            request = connections.list_next(request, response)
        if total is not None and len(found) < total:
            raise SyncError('Loaded only {0} of {1} contacts. No contacts were '
                            'synchronized.'.format(len(found), total))

        for name, person in found.items():
            if any(len(person.get(f, [])) >= LIST_LIMIT for f in LIMITED_FIELDS):
                found[name] = self.get_contact(name) or person
        return list(found.values())

    def get_contact(self, name):
        """Load one contact. Returns None if it doesn't exist."""
        try:
            return execute_read(self._people.get(
                resourceName=name, sources=SOURCE, personFields=READ_FIELDS))
        except HttpError as e:
            if e.resp.status == 404:
                return None
            raise

    def create_contact(self, body):
        return _write_contact(self._people.createContact(
            body=body, sources=SOURCE, personFields=READ_FIELDS), is_create=True)

    def update_contact(self, person, body):
        """Replace the fields in body. Fails if person is out of date."""
        # The server compares these tags with the current contact
        source = next((s for s in person['metadata']['sources'] if s['type'] == 'CONTACT'))
        fields = ','.join(sorted(body))
        body = dict(body, etag=person['etag'], resourceName=person['resourceName'],
                    metadata={'sources': [{k: source[k] for k in ('type', 'id', 'etag')
                                           if k in source}]})
        return _write_contact(self._people.updateContact(
            resourceName=person['resourceName'], body=body, updatePersonFields=fields,
            sources=SOURCE, personFields=READ_FIELDS))

    def delete_contact(self, name):
        try:
            execute_write(self._people.deleteContact(resourceName=name))
        except HttpError as e:
            # Already gone, perhaps because the response to a request was lost
            if e.resp.status != 404:
                raise

    def set_photo(self, name, data):
        """Set a contact's photo or, if data is None, delete it."""
        if data is None:
            response = _write_contact(self._people.deleteContactPhoto(
                resourceName=name, sources=SOURCE, personFields=READ_FIELDS))
        else:
            body = {'photoBytes': base64.b64encode(data).decode('ascii'),
                    'personFields': READ_FIELDS, 'sources': [SOURCE]}
            response = _write_contact(self._people.updateContactPhoto(
                resourceName=name, body=body))
        return response['person']

    def list_groups(self):
        found = []
        request = self._groups.list(groupFields=GROUP_FIELDS, pageSize=PAGE_SIZE)
        while request:
            response = execute_read(request)
            found += response.get('contactGroups', [])
            request = self._groups.list_next(request, response)
        return found

    def get_group(self, name):
        """Load one group. Returns None if it doesn't exist."""
        try:
            return execute_read(self._groups.get(resourceName=name, groupFields=GROUP_FIELDS))
        except HttpError as e:
            if e.resp.status == 404:
                return None
            raise

    def delete_group(self, name):
        """Delete a group but not its contacts."""
        try:
            execute_write(self._groups.delete(resourceName=name, deleteContacts=False))
        except HttpError as e:
            # Already gone, as in delete_contact()
            if e.resp.status != 404:
                raise

    def add_to_my_contacts(self, names):
        for i in range(0, len(names), MAX_MODIFY):
            execute_write(self._groups.members().modify(
                resourceName=MY_CONTACTS,
                body={'resourceNamesToAdd': names[i:i + MAX_MODIFY]}))

    def create_group(self, name, client_data):
        return execute_write(self._groups.create(
            body={'contactGroup': {'name': name, 'clientData': client_data},
                  'readGroupFields': GROUP_FIELDS}), is_create=True)

    def update_group(self, group, name, client_data):
        return execute_write(self._groups.update(
            resourceName=group['resourceName'],
            body={'contactGroup': {'resourceName': group['resourceName'],
                                   'etag': group['etag'],
                                   'name': name, 'clientData': client_data},
                  'updateGroupFields': 'clientData,name',
                  'readGroupFields': GROUP_FIELDS}))


def _write_contact(request, is_create=False):
    """Execute a write, distinguishing errors that affect only this contact."""
    try:
        return execute_write(request, is_create)
    except HttpError as e:
        if e.resp.status == 404 or 'failedPrecondition' in _error_reasons(e):
            raise ContactChanged(str(e)) from e
        if e.resp.status == 400:
            raise ContactRejected(str(e)) from e
        raise


def _error_reasons(error):
    try:
        details = json.loads(error.content)['error']
        reasons = {e.get('reason') for e in details.get('errors', [])}
        if details.get('status') == 'FAILED_PRECONDITION':
            reasons.add('failedPrecondition')
        return reasons
    except (ValueError, KeyError, TypeError, AttributeError):
        return set()


def download_photo(url):
    """Download a photo at its original size. No credentials are needed."""
    if not url.startswith('https://'):
        raise ContactRejected('unexpected photo address ' + url)
    # The address from the API is for a thumbnail
    url = re.sub(r'=s\d+$', '=s0', url)

    def get():
        with urllib.request.urlopen(url, timeout=60) as response:
            return response.read()

    try:
        return network.retry(get, OSError)
    except OSError as e:
        raise ContactRejected('photo download failed: {0}'.format(e)) from e


class DryRunApi:
    """Reads from the server but only imitates the results of writes."""

    def __init__(self, api):
        self._api = api
        self.list_contacts = api.list_contacts
        self.list_groups = api.list_groups
        self.get_contact = api.get_contact
        self.get_group = api.get_group

    def create_contact(self, body):
        name = 'people/dry-run-' + uuid.uuid4().hex
        return dict(copy.deepcopy(body), resourceName=name, etag='',
                    metadata={'sources': [{'type': 'CONTACT'}]})

    def update_contact(self, person, body):
        return {**person, **copy.deepcopy(body)}

    def delete_contact(self, name):
        pass

    def set_photo(self, name, data):
        return None

    def delete_group(self, name):
        pass

    def add_to_my_contacts(self, names):
        pass

    def create_group(self, name, client_data):
        return {'resourceName': 'contactGroups/dry-run-' + uuid.uuid4().hex,
                'name': name, 'clientData': client_data}

    def update_group(self, group, name, client_data):
        return dict(group, name=name, clientData=client_data)
