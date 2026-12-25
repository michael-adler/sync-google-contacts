"""An in-memory imitation of one account on the People API."""

import copy
import itertools

from contacts_sync.errors import ContactChanged, ContactRejected
from contacts_sync.fields import SINGLETONS, SYNC_FIELDS, WRITABLE_SYSTEM_GROUPS

MY_CONTACTS = 'contactGroups/myContacts'
_ids = itertools.count(1)


class FakeApi:
    clock = itertools.count(1)      # Shared, so that times are comparable

    def __init__(self):
        self.people = {}
        self.groups = {g: {'resourceName': g, 'name': g.split('/')[1],
                           'groupType': 'SYSTEM_CONTACT_GROUP'}
                       for g in [*WRITABLE_SYSTEM_GROUPS, 'contactGroups/friends']}
        self.aliases = {}           # Old names of merged contacts
        self.hidden = set()         # Omitted from lists, as after a server failure
        self.reject = set()         # Resource names for which updates fail
        self.writes = []

    # As a user would, without recording writes

    def user_group(self, name):
        return self.create_group(name, [], record=False)['resourceName']

    def user_add(self, name, groups=(MY_CONTACTS,), photo=None, **fields):
        body = dict(fields, memberships=[_member(g) for g in groups])
        if name:
            body['names'] = [{'givenName': name, 'unstructuredName': name}]
        person = self.create_contact(body, record=False)
        if photo:
            self.people[person['resourceName']]['photos'] = [{'url': photo}]
        return person['resourceName']

    def user_edit(self, resource, **fields):
        self._store(self.people[resource], fields)

    def user_set_groups(self, resource, *groups):
        self.user_edit(resource, memberships=[_member(g) for g in groups])

    def user_photo(self, resource, url):
        self.people[resource]['photos'] = [{'url': url}] if url else []
        self._touch(self.people[resource])

    # Queries by tests

    def named(self, name):
        found = [p for p in self.people.values() if p.get('names', [{}])[0].get('givenName') == name]
        assert len(found) <= 1, 'duplicates of ' + name
        return found[0] if found else None

    def names(self):
        return sorted(p['names'][0]['givenName'] for p in self.people.values() if p.get('names'))

    def group_names(self, resource):
        return sorted(self.groups[m['contactGroupMembership']['contactGroupResourceName']]['name']
                      for m in self.people[resource]['memberships'])

    # PeopleApi

    def list_contacts(self):
        return [copy.deepcopy(p) for n, p in self.people.items() if n not in self.hidden]

    def get_contact(self, name):
        return copy.deepcopy(self.people.get(self.aliases.get(name, name)))

    def create_contact(self, body, record=True):
        name = 'people/c{0}'.format(next(_ids))
        person = {'resourceName': name, 'metadata': {'sources': [{'type': 'CONTACT', 'id': name}]}}
        self._store(person, body)
        self.people[name] = person
        if record:
            self.writes.append(('create', name))
        return copy.deepcopy(person)

    def update_contact(self, person, body):
        name = person['resourceName']
        if name not in self.people or self.people[name]['etag'] != person['etag']:
            raise ContactChanged(name)
        if name in self.reject:
            raise ContactRejected(name)
        self._store(self.people[name], body)
        self.writes.append(('update', name, sorted(body)))
        return self.get_contact(name)

    def delete_contact(self, name):
        del self.people[name]
        self.writes.append(('delete', name))

    def set_photo(self, name, data):
        self.user_photo(name, data and 'https://photo/{0}#{1}'.format(next(_ids), data[4:].decode()))
        self.writes.append(('photo', name))
        return self.get_contact(name)

    def list_groups(self):
        return [copy.deepcopy(g) for n, g in self.groups.items() if n not in self.hidden]

    def get_group(self, name):
        return copy.deepcopy(self.groups.get(name))

    def delete_group(self, name, record=True):
        del self.groups[name]
        for person in self.people.values():
            kept = [m for m in person['memberships'] if m != _member(name)]
            if kept != person['memberships']:
                person['memberships'] = kept
                self._touch(person)
        if record:
            self.writes.append(('delete group', name))

    def add_to_my_contacts(self, names):
        for name in names:
            self.user_edit(name, memberships=self.people[name]['memberships'] +
                           [_member(MY_CONTACTS)])
        self.writes.append(('my contacts', names))

    def create_group(self, name, client_data, record=True):
        assert name not in [g['name'] for g in self.groups.values()], '409'
        resource = 'contactGroups/g{0}'.format(next(_ids))
        self.groups[resource] = {'resourceName': resource, 'groupType': 'USER_CONTACT_GROUP'}
        return self._store_group(resource, name, client_data, record)

    def update_group(self, group, name, client_data, record=True):
        resource = group['resourceName']
        assert name not in [g['name'] for r, g in self.groups.items() if r != resource], '409'
        return self._store_group(resource, name, client_data, record)

    def _store_group(self, resource, name, client_data, record):
        self.groups[resource].update(name=name, clientData=copy.deepcopy(client_data), etag='x',
                                     metadata={'updateTime': self._time()})
        if record:
            self.writes.append(('group', name))
        return copy.deepcopy(self.groups[resource])

    @classmethod
    def _time(cls):
        return '2026-01-01T00:00:00.{0:06d}Z'.format(next(cls.clock))

    def _touch(self, person):
        person['metadata']['sources'][0]['updateTime'] = person['etag'] = self._time()

    def _store(self, person, body):
        """Imitate the server's validation and generated values."""
        for field, items in copy.deepcopy(body).items():
            assert field in SYNC_FIELDS, field
            assert field not in SINGLETONS or len(items) <= 1, field
            for item in items:
                if field == 'names':
                    item['displayName'] = item['unstructuredName']
                if field == 'phoneNumbers':
                    item['canonicalForm'] = '+1' + item['value']
                if field == 'addresses':
                    parts = [item[k] for k in ('streetAddress', 'city') if k in item]
                    # The behavior that led to commit f9ec5d67caca
                    if parts and 'formattedValue' in item:
                        item['extendedAddress'] = item['formattedValue']
                    if parts:
                        item['formattedValue'] = '\n'.join(parts)
            if field == 'memberships':
                assert items, 'no groups'
                assert all(i['contactGroupMembership']['contactGroupResourceName'] in self.groups
                           for i in items)
            person[field] = items
        self._touch(person)


def _member(group):
    return {'contactGroupMembership': {'contactGroupResourceName': group}}
