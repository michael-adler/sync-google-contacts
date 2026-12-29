"""Synchronize imitation accounts. Run with: python -m unittest"""

import contextlib
import io
import os
import pickle
import stat
import tempfile
import unittest
from unittest import mock

from contacts_sync import cli, storage
from contacts_sync.account import Account, time_key
from contacts_sync.errors import ContactRejected, SyncError
from contacts_sync.fields import get_content, get_tags, make_tag, split_street_lines
from contacts_sync.people_api import DryRunApi
from contacts_sync.state import State
from contacts_sync.sync import synchronize

from .fake_api import MY_CONTACTS, FakeApi


def phone(number, kind='home'):
    return {'value': number, 'type': kind}


def values(person, field):
    return sorted(i['value'] for i in person.get(field, []))


class SyncTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = home.name
        os.mkdir(os.path.join(self.home, '.google'))
        # A photo's content is the part of its address after #
        for p in (mock.patch.dict(os.environ, HOME=self.home),
                  mock.patch('contacts_sync.people_api.download_photo',
                             lambda url: b'\xff\xd8\xff\xe0' + url.split('#')[1].encode())):
            p.start()
            self.addCleanup(p.stop)
        self.a, self.b, self.c = FakeApi(), FakeApi(), FakeApi()

    def sync(self, *private, users='ab', dry_run=False, ok=True, **kwargs):
        """Returns all writes."""
        apis = [getattr(self, u) for u in users]
        for api in apis:
            api.writes = []
        self.output = io.StringIO()
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            accounts = [Account(u, DryRunApi(api) if dry_run else api, State(u))
                        for u, api in zip(users, apis)]
            result = synchronize(accounts, private, dry_run=dry_run, **kwargs)
        self.assertEqual(result, ok, self.output.getvalue())
        return [w for api in apis for w in api.writes]

    def settle(self, *private, **kwargs):
        """Synchronize, checking that nothing remains to be done after that."""
        writes = self.sync(*private, **kwargs)
        self.output_of_first_run = self.output.getvalue()
        kwargs.pop('adding', None)
        kwargs.pop('allow_deletes', None)
        self.assertEqual(self.sync(*private, **kwargs), [], 'not settled')
        return writes

    def shared_contact(self, name='Ann', **fields):
        """Returns resource names in both accounts."""
        ra = self.a.user_add(name, **fields)
        self.settle()
        return ra, self.b.named(name)['resourceName']

    # Copying

    def test_new_contacts_are_copied_both_ways(self):
        self.a.user_add('Ann', phoneNumbers=[phone('1')])
        self.b.user_add('Bob', emailAddresses=[{'value': 'b@x'}])
        self.settle()
        self.assertEqual(self.a.names(), ['Ann', 'Bob'])
        self.assertEqual(self.b.names(), ['Ann', 'Bob'])
        self.assertEqual(values(self.b.named('Ann'), 'phoneNumbers'), ['1'])

    def test_all_fields_are_copied(self):
        fields = {f: [{'value': f, 'type': 't'}] for f in (
            'externalIds', 'interests', 'locales', 'locations', 'miscKeywords', 'nicknames',
            'occupations', 'sipAddresses', 'urls', 'biographies', 'genders')}
        fields.update(
            birthdays=[{'date': {'month': 1, 'day': 2}}], calendarUrls=[{'url': 'u'}],
            clientData=[{'key': 'other', 'value': 'v'}], events=[{'date': {'year': 1}}],
            imClients=[{'username': 'i'}], organizations=[{'name': 'o'}],
            relations=[{'person': 'r'}], userDefined=[{'key': 'k', 'value': 'v'}])
        ra, rb = self.shared_contact(**fields)
        for f, items in fields.items():
            copied = [i for i in self.b.people[rb][f] if i.get('key') != 'csync-uid']
            self.assertEqual(copied, items, f)
        # Changes and removals
        for f in fields:
            self.a.user_edit(ra, **{f: [d for d in self.a.people[ra][f] if d.get('key') == 'csync-uid']})
            self.assertEqual(len(self.settle()), 1, f)
            self.assertEqual(len(self.b.people[rb][f]), f == 'clientData', f)

    def test_update_writes_only_changed_fields(self):
        ra, rb = self.shared_contact(phoneNumbers=[phone('1')], nicknames=[{'value': 'n'}])
        self.b.user_edit(rb, phoneNumbers=[phone('2')])
        self.assertEqual(self.settle(), [('update', ra, ['phoneNumbers'])])
        self.assertEqual(values(self.a.people[ra], 'phoneNumbers'), ['2'])

    def test_rename_contact(self):
        ra, rb = self.shared_contact()
        self.a.user_edit(ra, names=[{'givenName': 'Eve', 'unstructuredName': 'Eve'}])
        self.settle()
        self.assertEqual(self.b.names(), ['Eve'])

    def test_three_accounts(self):
        self.a.user_add('Ann')
        self.settle(users='abc')
        self.c.user_edit(self.c.named('Ann')['resourceName'], urls=[{'value': 'u'}])
        self.settle(users='abc')
        self.assertEqual(values(self.a.named('Ann'), 'urls'), ['u'])
        self.assertEqual(values(self.b.named('Ann'), 'urls'), ['u'])

    def test_formatted_address_is_not_duplicated(self):
        """See commit f9ec5d67caca."""
        address = {'streetAddress': '1 Main', 'city': 'X', 'type': 'home'}
        ra, rb = self.shared_contact(addresses=[address])
        self.a.user_edit(ra, addresses=[dict(address, streetAddress='2 Main')])
        self.settle()
        for api, r in ((self.a, ra), (self.b, rb)):
            self.assertEqual(api.people[r]['addresses'], [
                dict(address, streetAddress='2 Main', formattedValue='2 Main\nX')])

    def test_unstructured_addresses(self):
        def clean(**address):
            return get_content({'addresses': [address]}, {})['addresses'][0]
        self.assertEqual(clean(formattedValue='Here'), {'formattedValue': 'Here'})
        self.assertEqual(clean(formattedValue='CA\nUSA', region='CA', country='USA'),
                         {'region': 'CA', 'country': 'USA'})
        # Partly parsed. Never send both.
        self.assertEqual(clean(formattedValue='By the sea\nUSA', country='USA'),
                         {'formattedValue': 'By the sea\nUSA'})

    # Street addresses with two lines, as written by Apple devices

    JOINED = {'streetAddress': 'Elm House\n1 Main', 'city': 'X', 'type': 'home'}
    SPLIT = dict(JOINED, streetAddress='Elm House', extendedAddress='1 Main')

    def check_addresses(self, *expected):
        for api in (self.a, self.b):
            found = [{k: v for k, v in i.items() if k != 'formattedValue'}
                     for i in api.named('Ann')['addresses']]
            self.assertCountEqual(found, expected)

    def test_split_street_lines(self):
        def split(**address):
            return split_street_lines({'addresses': [address]})['addresses'][0]
        self.assertEqual(split(streetAddress='a\nb'),
                         {'streetAddress': 'a', 'extendedAddress': 'b'})
        for address in ({'streetAddress': 'a'}, {'streetAddress': 'a\nb\nc'},
                        {'streetAddress': 'a\n'}, {'city': 'X'},
                        {'streetAddress': 'a\nb', 'extendedAddress': 'c'}):
            self.assertEqual(split(**address), address)

    def test_street_lines_of_edited_contact_are_split(self):
        ra, rb = self.shared_contact(addresses=[self.SPLIT])
        self.a.user_edit(ra, addresses=[dict(self.JOINED, city='Y')])
        self.assertEqual(self.settle(), [('update', ra, ['addresses']),
                                         ('update', rb, ['addresses'])])
        self.check_addresses(dict(self.SPLIT, city='Y'))

    def test_street_lines_of_new_contact_are_split(self):
        self.a.user_add('Ann', addresses=[self.JOINED])
        self.settle()
        self.check_addresses(self.SPLIT)

    def test_joining_street_lines_is_only_corrected_in_that_account(self):
        ra, rb = self.shared_contact(addresses=[self.SPLIT])
        self.a.user_edit(ra, addresses=[self.JOINED])
        self.assertEqual(self.settle(), [('update', ra, ['addresses'])])
        self.check_addresses(self.SPLIT)

    def synchronized_joined(self):
        """Both accounts have the joined lines, from before they were split."""
        with mock.patch('contacts_sync.plan.split_street_lines', lambda content: content):
            return self.shared_contact(addresses=[self.JOINED])

    def test_street_lines_are_split_only_when_contact_changes(self):
        ra, rb = self.synchronized_joined()
        self.assertEqual(self.sync(), [])
        self.a.user_edit(ra, phoneNumbers=[phone('1')])
        self.assertEqual(self.settle(), [('update', ra, ['addresses']),
                                         ('update', rb, ['addresses', 'phoneNumbers'])])
        self.check_addresses(self.SPLIT)

    def test_splitting_street_lines_does_not_conflict_with_an_edit(self):
        ra, rb = self.synchronized_joined()
        new = {'streetAddress': '2 Oak', 'city': 'Z', 'type': 'home'}
        self.b.user_edit(rb, addresses=[new])
        self.a.user_edit(ra, phoneNumbers=[phone('1')])
        self.settle()
        self.check_addresses(new)

    # Conflicts

    def test_edits_of_different_fields_are_merged(self):
        ra, rb = self.shared_contact(phoneNumbers=[phone('1')])
        self.a.user_edit(ra, phoneNumbers=[phone('2')])
        self.b.user_edit(rb, urls=[{'value': 'u'}])
        self.settle()
        for p in (self.a.people[ra], self.b.people[rb]):
            self.assertEqual((values(p, 'phoneNumbers'), values(p, 'urls')), (['2'], ['u']))

    def test_edits_of_the_same_list_are_merged(self):
        ra, rb = self.shared_contact(phoneNumbers=[phone('1'), phone('2')])
        self.a.user_edit(ra, phoneNumbers=[phone('2'), phone('3')])
        self.b.user_edit(rb, phoneNumbers=[phone('1'), phone('2'), phone('4')])
        self.settle()
        for p in (self.a.people[ra], self.b.people[rb]):
            self.assertEqual(values(p, 'phoneNumbers'), ['2', '3', '4'])

    def test_newest_name_wins(self):
        ra, rb = self.shared_contact()
        for api, r, n in ((self.b, rb, 'Old'), (self.a, ra, 'New')):
            api.user_edit(r, names=[{'givenName': n, 'unstructuredName': n}])
        self.settle()
        self.assertEqual((self.a.names(), self.b.names()), (['New'], ['New']))

    def test_out_of_date_list_is_not_a_change(self):
        ra, rb = self.shared_contact(phoneNumbers=[phone('1')])
        old = self.b.people[rb]
        self.b.people[rb] = self.b.get_contact(rb)
        self.a.user_edit(ra, phoneNumbers=[phone('2')])
        self.settle()
        new, self.b.people[rb] = self.b.people[rb], old
        self.assertEqual(self.sync(), [])
        self.b.people[rb] = new
        self.assertEqual(self.sync(), [])

    # Deletion

    def test_delete(self):
        ra, rb = self.shared_contact()
        self.shared_contact('Bob')
        del self.a.people[ra]
        self.settle()
        self.assertEqual(self.b.names(), ['Bob'])
        with open(storage.google_path('contacts-sync-journal.jsonl')) as f:
            self.assertIn('Ann', f.read())

    def test_edit_survives_deletion_elsewhere(self):
        ra, rb = self.shared_contact()
        self.shared_contact('Bob')
        del self.a.people[ra]
        self.b.user_edit(rb, urls=[{'value': 'u'}])
        self.settle()
        self.assertEqual(values(self.a.named('Ann'), 'urls'), ['u'])

    def test_contact_missing_from_list_is_not_deleted(self):
        ra, rb = self.shared_contact()
        self.shared_contact('Bob')
        self.a.hidden = {ra}
        self.assertEqual(self.sync(), [])
        self.a.hidden = set()
        self.assertEqual(self.sync(), [])

    def test_changed_contact_missing_from_list_is_not_duplicated(self):
        self.a.user_add('Bob')
        ra, rb = self.shared_contact()
        self.a.user_edit(ra, phoneNumbers=[phone('1')])
        self.b.hidden.add(rb)
        self.assertEqual(self.sync(), [])
        self.assertIn('still exists', self.output.getvalue())
        self.b.hidden.clear()
        self.assertEqual(self.settle(), [('update', rb, ['phoneNumbers'])])

    def test_contact_changed_during_run_is_not_deleted(self):
        ra, rb = self.shared_contact()
        self.shared_contact('Bob')
        del self.a.people[ra]
        get, edit = self.b.get_contact, self.b.user_edit

        def get_contact(name):
            edit(rb, urls=[{'value': 'u'}])
            return get(name)
        with mock.patch.object(self.b, 'get_contact', get_contact):
            self.assertEqual(self.sync(), [])
        self.settle()
        self.assertEqual(values(self.a.named('Ann'), 'urls'), ['u'])

    def test_mass_deletion_stops(self):
        for i in range(50):
            self.a.user_add('N{0}'.format(i))
        self.settle()
        gone = list(self.a.people)[:26]
        for r in gone:
            del self.a.people[r]
        with self.assertRaisesRegex(SyncError, 'allow-deletes'):
            self.sync()
        self.assertEqual((len(self.b.people), self.b.writes), (50, []))
        self.sync(dry_run=True)
        self.assertEqual(len(self.b.people), 50)
        self.settle(allow_deletes=True)
        self.assertEqual(len(self.b.people), 24)

    def test_missing_all_contacts_stops(self):
        ra, _ = self.shared_contact()
        del self.a.people[ra]
        with self.assertRaises(SyncError):
            self.sync()

    def test_merged_contacts(self):
        ra1, _ = self.shared_contact('Ann', phoneNumbers=[phone('1')])
        ra2, _ = self.shared_contact('Annie', phoneNumbers=[phone('2')])
        gone = self.a.people.pop(ra1)
        self.a.aliases[ra1] = ra2
        self.a.user_edit(ra2, phoneNumbers=[phone('1'), phone('2')],
                         clientData=self.a.people[ra2]['clientData'] + gone['clientData'])
        self.settle()
        self.assertEqual((self.a.names(), self.b.names()), (['Annie'], ['Annie']))
        self.assertEqual(values(self.b.named('Annie'), 'phoneNumbers'), ['1', '2'])
        self.assertEqual(len(get_tags(self.a.people[ra2])), 1)

    # Private and ignored contacts

    def private_groups(self):
        """Returns the private group in each account."""
        self.a.user_group('P')
        self.sync('P')
        return [next(r for r, g in api.groups.items() if g['name'] == 'P')
                for api in (self.a, self.b)]

    def test_merged_contact_is_kept_until_replicated(self):
        self.a.user_add('Bob')
        r1 = self.a.user_add('Ann', phoneNumbers=[phone('1')])
        r2 = self.a.user_add('Annie', phoneNumbers=[phone('2')])
        self.settle()
        self.a.user_edit(r1, phoneNumbers=[phone('1'), phone('2')],
                         clientData=self.a.people[r1]['clientData'] +
                         self.a.people[r2]['clientData'])
        del self.a.people[r2]
        self.a.aliases[r2] = r1
        self.b.reject = set(self.b.people)
        # The second run no longer sees both tags
        for _ in range(2):
            self.sync(ok=False)
            self.assertEqual(self.b.names(), ['Ann', 'Annie', 'Bob'])
        self.b.reject = set()
        self.settle()
        for api in (self.a, self.b):
            self.assertEqual(len(api.people), 2)
            phones = [values(p, 'phoneNumbers') for p in api.people.values()]
            self.assertIn(['1', '2'], phones)

    def test_private_contact_is_untouched(self):
        pa, _ = self.private_groups()
        r = self.a.user_add('Secret', groups=[pa, MY_CONTACTS])
        before = self.a.get_contact(r)
        self.assertEqual(self.settle('P'), [])
        self.assertEqual((self.a.people[r], self.b.people), (before, {}))

    def test_contact_becomes_private_then_shared(self):
        pa, _ = self.private_groups()
        ra = self.a.user_add('Ann')
        self.settle('P')
        self.a.user_set_groups(ra, pa, MY_CONTACTS)
        self.settle('P')
        self.assertEqual((self.a.names(), self.b.names()), (['Ann'], []))
        self.a.user_set_groups(ra, MY_CONTACTS)
        self.settle('P')
        self.assertEqual((self.a.names(), self.b.names()), (['Ann'], ['Ann']))

    def private_with_edited_copy(self):
        """Ann becomes private in A after B and A both change her."""
        pa, _ = self.private_groups()
        ra = self.a.user_add('Ann', phoneNumbers=[phone('1')])
        self.settle('P', users='abc')
        rb = self.b.named('Ann')['resourceName']
        self.b.user_edit(rb, phoneNumbers=[phone('1'), phone('2')])
        self.a.user_edit(ra, biographies=[{'value': 'secret'}])
        self.a.user_set_groups(ra, pa)
        return ra, rb

    def test_changed_copy_of_private_contact_is_kept(self):
        ra, rb = self.private_with_edited_copy()
        before = [dict(self.a.people[ra]), dict(self.b.people[rb])]
        self.assertEqual([w[0] for w in self.settle('P', users='abc')], ['delete'])
        self.assertIn('Keeping the copy in b', self.output_of_first_run)
        self.assertNotIn('Keeping', self.output.getvalue())
        self.assertEqual([self.a.people[ra], self.b.people[rb]], before)
        self.assertIsNone(self.c.named('Ann'))
        # Combine them when no longer private
        self.a.user_set_groups(ra, MY_CONTACTS)
        self.settle('P', users='abc')
        for api in (self.a, self.b, self.c):
            self.assertEqual(values(api.named('Ann'), 'phoneNumbers'), ['1', '2'])
            self.assertEqual(values(api.named('Ann'), 'biographies'), ['secret'])

    def test_deleting_kept_copy_of_private_contact(self):
        ra, rb = self.private_with_edited_copy()
        self.settle('P', users='abc')
        del self.b.people[rb]
        self.settle('P', users='abc')
        self.assertIsNotNone(self.a.named('Ann'))

    def test_interrupted_deletion_of_private_copies(self):
        pa, _ = self.private_groups()
        ra = self.a.user_add('Ann')
        self.settle('P')
        self.a.user_set_groups(ra, pa)
        with mock.patch.object(self.b, 'delete_contact', side_effect=OSError):
            with self.assertRaises(OSError):
                self.sync('P')
        self.settle('P')
        self.assertIsNone(self.b.named('Ann'))

    def test_private_in_both_accounts_keeps_both(self):
        pa, pb = self.private_groups()
        ra = self.a.user_add('Ann')
        self.settle('P')
        rb = self.b.named('Ann')['resourceName']
        self.a.user_set_groups(ra, pa)
        self.b.user_set_groups(rb, pb)
        self.settle('P')
        self.assertEqual((self.a.names(), self.b.names()), (['Ann'], ['Ann']))
        # They are now unrelated
        self.a.user_set_groups(ra, MY_CONTACTS)
        self.settle('P')
        self.assertIn(ra, self.a.people)
        self.assertIn(rb, self.b.people)

    def test_merge_with_newly_private_contact_keeps_shared_data(self):
        pa, _ = self.private_groups()
        # The lowest tag is usually kept, but here it belongs to a private contact
        ra1, ra2 = (self.a.user_add(n, clientData=[make_tag(t)])
                    for n, t in (('Ann', '1'), ('Bob', '2')))
        self.settle('P')
        rb1, rb2 = (self.b.named(n)['resourceName'] for n in ('Ann', 'Bob'))
        self.a.user_set_groups(ra1, pa)
        gone = self.b.people.pop(rb1)
        self.b.aliases[rb1] = rb2
        self.b.user_edit(rb2, clientData=self.b.people[rb2]['clientData'] + gone['clientData'])
        self.settle('P')
        self.assertEqual((self.a.names(), self.b.names()), (['Ann', 'Bob'], ['Bob']))

    def test_unknown_or_deleted_private_group_stops(self):
        with self.assertRaisesRegex(SyncError, 'No group'):
            self.sync('P')
        pa, _ = self.private_groups()
        r = self.a.user_add('Secret', groups=[pa, MY_CONTACTS])
        self.settle('P')
        self.a.user_set_groups(r, MY_CONTACTS)
        del self.a.groups[pa]
        with self.assertRaisesRegex(SyncError, 'deleted'):
            self.sync('P')
        self.assertEqual((self.a.writes, self.b.writes, self.b.people), ([], [], {}))
        # Creating the group again permits the contacts to be shared
        self.a.user_group('P')
        self.settle('P')
        self.assertEqual(self.b.names(), ['Secret'])

    def test_ignored_contact(self):
        """Contacts in no group aren't synchronized, but are not deleted."""
        ra, rb = self.shared_contact(phoneNumbers=[phone('1')])
        self.a.people[ra]['memberships'] = []
        self.a._touch(self.a.people[ra])
        self.assertEqual(self.settle(), [])
        self.b.user_edit(rb, phoneNumbers=[phone('1'), phone('2')])
        self.assertEqual(self.settle(), [])
        # Changes while it was ignored are merged when it returns
        self.a.user_edit(ra, urls=[{'value': 'u'}])
        self.a.user_set_groups(ra, MY_CONTACTS)
        self.settle()
        for p in (self.a.people[ra], self.b.people[rb]):
            self.assertEqual((values(p, 'phoneNumbers'), values(p, 'urls')), (['1', '2'], ['u']))

    def test_deleting_ignored_contact_keeps_others(self):
        ra, rb = self.shared_contact()
        self.a.people[ra]['memberships'] = []
        self.a._touch(self.a.people[ra])
        self.settle()
        del self.a.people[ra]
        self.assertEqual(self.settle(), [])
        self.b.user_edit(rb, urls=[{'value': 'u'}])
        self.assertEqual(self.settle(), [])
        self.assertEqual((self.a.people, list(self.b.people)), ({}, [rb]))

    def test_contacts_without_names(self):
        ra = self.a.user_add(None, emailAddresses=[{'value': 'x@y'}])
        # These must not match each other for lack of a name
        rb = self.b.user_add(None, emailAddresses=[{'value': 'z@y'}])
        self.settle(adding='merge')
        self.assertIn('add "x@y" (b)', self.output_of_first_run)
        for api in (self.a, self.b):
            self.assertEqual(sorted(values(p, 'emailAddresses') for p in api.people.values()),
                             [['x@y'], ['z@y']])
        del self.a.people[ra]
        self.settle()
        self.assertEqual(list(self.b.people), [rb])

    def test_removing_name(self):
        ra, rb = self.shared_contact(phoneNumbers=[phone('1')])
        self.a.user_edit(ra, names=[])
        self.settle()
        self.assertEqual(self.b.people[rb]['names'], [])
        self.assertEqual(values(self.b.people[rb], 'phoneNumbers'), ['1'])

    def test_blank_contact_is_ignored(self):
        self.a.user_add(None)
        self.assertEqual(self.settle(), [])
        self.assertEqual(self.b.people, {})

    # Identity

    def add_account(self, adding):
        """Add account c, where Ann matches the established contact."""
        ra, _ = self.shared_contact(photo='https://p/1#old', phoneNumbers=[phone('617-555-1234')],
                                    biographies=[{'value': 'old'}])
        self.shared_contact('Dan')
        rc = self.c.user_add('Ann', photo='https://p/2#new', urls=[{'value': 'u'}],
                             phoneNumbers=[phone('+1 (617) 555-1234', 'work'), phone('9')],
                             biographies=[{'value': 'new'}],
                             birthdays=[{'date': {'month': 1, 'day': 2}}])
        self.c.user_add('Dan', photo='https://p/3#dan')
        self.c.user_add('Cat')
        self.settle(users='abc', adding=adding)
        for api in (self.a, self.b, self.c):
            self.assertEqual(api.names(), ['Ann', 'Cat', 'Dan'])
        self.assertEqual(self.a.named('Ann')['resourceName'], ra)
        self.assertEqual(self.c.named('Ann')['resourceName'], rc)

    def photo_of(self, api, name):
        photos = api.named(name).get('photos')
        return photos[0]['url'].split('#')[1] if photos else None

    def test_adding_account_merge(self):
        self.add_account('merge')
        for api in (self.a, self.b, self.c):
            ann = api.named('Ann')
            self.assertEqual(ann['phoneNumbers'][0]['type'], 'home')
            self.assertEqual(values(ann, 'phoneNumbers'), ['617-555-1234', '9'])
            self.assertEqual(values(ann, 'urls'), ['u'])
            self.assertEqual(values(ann, 'biographies'), ['old'])
            self.assertEqual(len(ann['birthdays']), 1)
            self.assertEqual(self.photo_of(api, 'Dan'), 'dan')
        self.assertEqual([self.photo_of(x, 'Ann') for x in (self.a, self.b, self.c)],
                         ['old', 'old', 'new'])

    def test_adding_account_overwrite(self):
        self.add_account('overwrite')
        for api in (self.a, self.b, self.c):
            ann = api.named('Ann')
            self.assertEqual(values(ann, 'phoneNumbers'), ['617-555-1234'])
            self.assertEqual(values(ann, 'biographies'), ['old'])
            self.assertFalse(ann.get('urls') or ann.get('birthdays'))
            self.assertEqual((self.photo_of(api, 'Ann'), self.photo_of(api, 'Dan')), ('old', None))

    def test_overwrite_keeps_contact_deleted_elsewhere(self):
        self.shared_contact('Dan')
        ra, _ = self.shared_contact(phoneNumbers=[phone('1')])
        del self.a.people[ra]
        self.c.user_add('Ann', phoneNumbers=[phone('2')])
        self.settle(users='abc', adding='overwrite')
        for api in (self.a, self.b, self.c):
            self.assertEqual(values(api.named('Ann'), 'phoneNumbers'), ['1', '2'])

    def test_lost_state_of_one_account_loses_nothing(self):
        ra, rb = self.shared_contact()
        os.remove(storage.google_path('contacts-sync-state-b.json'))
        self.b.user_edit(rb, urls=[{'value': 'u'}])
        self.settle()
        self.assertEqual(values(self.a.people[ra], 'urls'), ['u'])

    def test_match_names_of_two_new_accounts_keeps_everything(self):
        self.a.user_add('Ann', phoneNumbers=[phone('(1) 2')])
        self.b.user_add('Ann', phoneNumbers=[phone('12'), phone('3')])
        self.settle(adding='merge')
        for api in (self.a, self.b):
            self.assertEqual(len(api.named('Ann')['phoneNumbers']), 2)

    def test_private_names_are_not_matched(self):
        pa, _ = self.private_groups()
        self.a.user_add('Ann', groups=[pa])
        rb = self.b.user_add('Ann', nicknames=[{'value': 'other'}])
        self.sync('P', adding='merge')
        self.assertIn(rb, self.b.people)
        self.assertEqual(len(self.a.people), 2)

    def test_same_person_added_to_both_accounts(self):
        email = [{'value': 'Ann@x'}]
        self.a.user_add('Ann', phoneNumbers=[phone('617-555-1234')], urls=[{'value': 'u'}])
        self.b.user_add('ANN ', phoneNumbers=[phone('+1 617 555 1234')], emailAddresses=email)
        self.settle()
        for api in (self.a, self.b):
            person, = api.people.values()
            self.assertEqual((len(person['phoneNumbers']), values(person, 'urls'),
                              person['emailAddresses']), (1, ['u'], email))
        # A new account's copy is also linked
        self.c.user_add('Ann', emailAddresses=[{'value': 'ann@X'}], nicknames=[{'value': 'n'}])
        self.settle(users='abc')
        for api in (self.a, self.b, self.c):
            person, = api.people.values()
            self.assertEqual(values(person, 'nicknames'), ['n'])

    def test_notes_of_same_person_are_joined(self):
        for a, b, expected in (
                ('one', 'two', 'two\n\none'),
                ('one', 'one', 'one'),
                ('one\ntwo', 'two', 'one\ntwo'),      # Already included
                ('one', 'zero\r\none\r\n', 'zero\r\none\r\n'),
                ('5', '555', '555\n\n5'),             # Only part of a line
                (None, 'two', 'two')):
            with self.subTest(a=a, b=b):
                self.setUp()
                for api, note in ((self.a, a), (self.b, b)):
                    fields = {'biographies': [{'value': note, 'contentType': 'TEXT_PLAIN'}]}
                    api.user_add('Ann', phoneNumbers=[phone('1')], **(fields if note else {}))
                self.settle()
                for api in (self.a, self.b):
                    self.assertEqual(api.named('Ann')['biographies'],
                                     [{'value': expected, 'contentType': 'TEXT_PLAIN'}])

    def test_joining_notes_after_interruption(self):
        for name, api in (('a', self.a), ('b', self.b), ('c', self.c)):
            api.user_add('Ann', phoneNumbers=[phone('1')], biographies=[{'value': name}])
        update = self.b.update_contact

        def update_contact(person, body):
            if 'biographies' in body:
                raise OSError
            return update(person, body)
        with mock.patch.object(self.b, 'update_contact', update_contact):
            with self.assertRaises(OSError):
                self.sync(users='abc')
        self.assertEqual([values(api.named('Ann'), 'biographies')
                          for api in (self.a, self.b, self.c)], [['c\n\nb\n\na'], ['b'], ['c']])
        self.settle(users='abc')
        for api in (self.a, self.b, self.c):
            self.assertEqual(values(api.named('Ann'), 'biographies'), ['c\n\nb\n\na'])

    def test_different_people_are_not_linked(self):
        self.a.user_add('Ann', phoneNumbers=[phone('1')])
        self.b.user_add('Ann', phoneNumbers=[phone('2')])
        self.b.user_add('Bob', phoneNumbers=[phone('1')])
        self.settle()
        self.assertIn('"Ann" (b) may be a duplicate of one in a', self.output_of_first_run)
        self.assertEqual((len(self.a.people), len(self.b.people)), (3, 3))

    def test_ambiguous_people_are_not_linked(self):
        self.a.user_add('Ann', phoneNumbers=[phone('1')])
        self.b.user_add('Ann', phoneNumbers=[phone('1')])
        self.b.user_add('Ann', phoneNumbers=[phone('1')])
        self.settle()
        self.assertEqual((len(self.a.people), len(self.b.people)), (3, 3))

    def test_private_people_are_not_linked(self):
        pa, _ = self.private_groups()
        ra = self.a.user_add('Ann', groups=[pa], phoneNumbers=[phone('1')])
        rb = self.b.user_add('Ann', phoneNumbers=[phone('1')])
        before = self.a.get_contact(ra)
        self.settle('P')
        self.assertEqual(self.a.people[ra], before)
        self.assertEqual((len(self.a.people), list(self.b.people)), (2, [rb]))

    def test_new_contact_is_not_linked_to_newly_private_one(self):
        """Linking would delete it with the replicas of the private contact."""
        pa, _ = self.private_groups()
        ra = self.a.user_add('Ann', phoneNumbers=[phone('1')])
        self.settle('P')
        self.a.user_set_groups(ra, pa)
        rc = self.c.user_add('Ann', phoneNumbers=[phone('1')])
        self.settle('P', users='abc')
        self.assertEqual(list(self.c.people), [rc])
        self.assertIn(ra, self.a.people)

    def test_new_contact_matching_several_uids_is_not_linked(self):
        for api, tag in ((self.a, '1'), (self.b, '2'), (self.c, None)):
            api.user_add('Ann', phoneNumbers=[phone('1')],
                         clientData=[make_tag(tag)] if tag else [])
        self.settle(users='abc')
        self.assertEqual([len(x.people) for x in (self.a, self.b, self.c)], [3, 3, 3])

    def test_new_contact_does_not_replace_ignored_copy(self):
        ra, rb = self.shared_contact(phoneNumbers=[phone('1')])
        self.a.people[ra]['memberships'] = []
        self.a._touch(self.a.people[ra])
        new = self.a.user_add('Ann', phoneNumbers=[phone('1')])
        self.settle()
        self.assertNotEqual(get_tags(self.a.people[new]), get_tags(self.a.people[ra]))
        self.assertEqual(len(self.b.people), 2)

    def test_forgotten_new_account_option_stops(self):
        for i in range(6):
            self.a.user_add('N{0}'.format(i))
            self.c.user_add('N{0}'.format(i))
        self.settle()
        with self.assertRaisesRegex(SyncError, 'adding-new-account'):
            self.sync(users='abc')
        self.assertEqual((self.a.writes, self.c.writes), ([], []))
        self.sync(users='abc', dry_run=True)
        self.assertIn('requires --adding-new-account', self.output.getvalue())
        self.settle(users='abc', adding='merge')
        self.assertEqual([len(x.people) for x in (self.a, self.b, self.c)], [6, 6, 6])

    def test_lost_tag_is_restored(self):
        ra, rb = self.shared_contact()
        self.a.user_edit(ra, clientData=[])
        self.settle()
        self.assertEqual((len(self.a.people), list(self.b.people)), (1, [rb]))

    def test_duplicate_tag(self):
        ra, _ = self.shared_contact()
        self.a.user_add('Copy', clientData=self.a.people[ra]['clientData'])
        self.settle()
        self.assertEqual(self.b.names(), ['Ann', 'Copy'])

    def test_same_account_twice_stops(self):
        self.a.user_add('Ann')
        self.b = self.a
        with self.assertRaisesRegex(SyncError, 'same Google account'):
            self.sync()
        self.assertEqual(self.a.writes, [])

    # Groups

    def test_groups_are_matched_added_and_renamed(self):
        ga = self.a.user_group('G')
        self.b.user_group('G')
        self.b.user_group('H')
        r = self.a.user_add('Ann', groups=[ga])
        self.settle()
        rb = self.b.named('Ann')['resourceName']
        self.assertEqual(self.b.group_names(rb), ['G'])
        self.assertIn('H', [g['name'] for g in self.a.groups.values()])
        self.a.update_group(self.a.groups[ga], 'New', self.a.groups[ga]['clientData'], False)
        self.settle()
        self.assertEqual(self.b.group_names(rb), ['New'])
        gb = next(n for n, g in self.b.groups.items() if g['name'] == 'H')
        self.b.user_set_groups(rb, gb)
        self.settle()
        self.assertEqual(self.a.group_names(r), ['H'])

    def test_chained_renames(self):
        g1, g2 = self.a.user_group('1'), self.a.user_group('2')
        self.settle()
        for g, n in ((g2, '3'), (g1, '2')):
            self.a.update_group(self.a.groups[g], n, self.a.groups[g]['clientData'], False)
        self.settle()
        self.assertEqual(sorted(g['name'] for g in self.b.groups.values())[:2], ['2', '3'])

    def test_group_name_conflict_stops(self):
        g = self.a.user_group('1')
        self.settle()
        self.a.update_group(self.a.groups[g], '2', self.a.groups[g]['clientData'], False)
        self.b.user_group('2')
        with self.assertRaisesRegex(SyncError, 'Two groups'):
            self.sync()

    def group_names(self, api):
        return sorted(g['name'] for g in api.groups.values() if g['groupType'].startswith('USER'))

    def group_with_contacts(self):
        """Returns group G in each account. Bob is in no other group."""
        ga = self.a.user_group('G')
        self.a.user_add('Ann', groups=[ga, MY_CONTACTS])
        self.a.user_add('Bob', groups=[ga])
        self.settle()
        return ga, next(n for n, g in self.b.groups.items() if g['name'] == 'G')

    def test_deleted_group_is_deleted_everywhere(self):
        for deleter in 'ab':
            with self.subTest(deleter=deleter):
                self.setUp()
                groups = dict(zip('ab', self.group_with_contacts()))
                api = getattr(self, deleter)
                api.delete_group(groups[deleter], record=False)
                self.a.user_edit(self.a.named('Ann')['resourceName'], urls=[{'value': 'u'}])
                self.settle()
                other = self.b if deleter == 'a' else self.a
                for x in (self.a, self.b):
                    self.assertEqual((self.group_names(x), x.names()), ([], ['Ann', 'Bob']))
                self.assertEqual(other.group_names(other.named('Bob')['resourceName']),
                                 ['myContacts'])
                self.assertEqual(values(self.b.named('Ann'), 'urls'), ['u'])

    def test_group_deleted_with_its_contacts(self):
        for other_groups in ((), (MY_CONTACTS,)):
            for in_both in (False, True):
                with self.subTest(other_groups=other_groups, in_both=in_both):
                    ga = self.a.user_group('Club')
                    self.a.user_add('Bob')
                    ra, rb = self.shared_contact(groups=(ga, *other_groups))
                    del self.a.people[ra]
                    self.a.delete_group(ga, record=False)
                    if in_both and other_groups:
                        gb = next(r for r, g in self.b.groups.items() if g['name'] == 'Club')
                        self.b.delete_group(gb, record=False)
                    self.settle()
                    self.assertEqual(self.a.names(), ['Bob'])
                    self.assertEqual(self.b.names(), ['Bob'])
                    self.setUp()

    def rename_and_delete_group(self):
        """Club is deleted from A and renamed in B. Returns Ann in B."""
        ga = self.a.user_group('Club')
        self.a.user_add('Bob')
        ra, rb = self.shared_contact(groups=(ga, MY_CONTACTS))
        gb = next(r for r, g in self.b.groups.items() if g['name'] == 'Club')
        self.a.delete_group(ga, record=False)
        self.b.update_group(self.b.groups[gb], 'New', self.b.groups[gb]['clientData'], False)
        return ra, rb

    def check_restored_group(self, ra, rb):
        self.assertEqual(self.a.group_names(ra), ['New', 'myContacts'])
        self.assertEqual(self.b.group_names(rb), ['New', 'myContacts'])

    def test_restored_group_keeps_its_contacts(self):
        for newest in 'ab':
            with self.subTest(newest=newest):
                self.setUp()
                ra, rb = self.rename_and_delete_group()
                getattr(self, newest).user_edit(ra if newest == 'a' else rb, urls=[{'value': 'u'}])
                self.settle()
                self.check_restored_group(ra, rb)

    def test_restored_group_and_other_group_changes(self):
        ra, rb = self.rename_and_delete_group()
        self.a.user_set_groups(ra, MY_CONTACTS, 'contactGroups/starred')
        self.settle()
        for api, r in ((self.a, ra), (self.b, rb)):
            self.assertEqual(api.group_names(r), ['New', 'myContacts', 'starred'])
        # Removal from the group works after that
        self.b.user_set_groups(rb, MY_CONTACTS)
        self.settle()
        self.assertEqual(self.a.group_names(ra), ['myContacts'])

    def test_restored_group_interrupted(self):
        ra, rb = self.rename_and_delete_group()
        create = self.a.create_group

        def lost_response(*args):
            create(*args)
            raise OSError
        for patch in (mock.patch.object(self.a, 'create_group', lost_response),
                      mock.patch.object(self.a, 'update_contact', side_effect=OSError)):
            with patch, self.assertRaises(OSError):
                self.sync()
        self.settle()
        self.check_restored_group(ra, rb)

    def test_contact_deleted_from_restored_group(self):
        ra, rb = self.rename_and_delete_group()
        del self.a.people[ra]
        self.settle()
        self.assertEqual((self.a.names(), self.b.names()), (['Bob'], ['Bob']))

    def test_edit_survives_deletion_of_group_and_contact(self):
        ga = self.a.user_group('Club')
        self.a.user_add('Bob')
        ra, rb = self.shared_contact(groups=(ga, MY_CONTACTS))
        del self.a.people[ra]
        self.a.delete_group(ga, record=False)
        self.b.user_edit(rb, phoneNumbers=[phone('1')])
        self.settle()
        self.assertEqual(values(self.a.named('Ann'), 'phoneNumbers'), ['1'])

    def test_renamed_group_survives_deletion_elsewhere(self):
        ga, gb = self.group_with_contacts()
        self.a.delete_group(ga, record=False)
        self.b.update_group(self.b.groups[gb], 'H', self.b.groups[gb]['clientData'], False)
        self.settle()
        self.assertEqual((self.group_names(self.a), self.group_names(self.b)), (['H'], ['H']))

    def test_group_missing_from_list_is_not_deleted(self):
        ga, _ = self.group_with_contacts()
        self.a.hidden = {ga}
        with self.assertRaisesRegex(SyncError, 'still exists'):
            self.sync()
        self.assertEqual(self.b.writes, [])

    def test_deleted_and_created_group_is_kept(self):
        ga, _ = self.group_with_contacts()
        self.a.delete_group(ga, record=False)
        self.a.user_group('G')
        self.settle()
        self.assertEqual((self.group_names(self.a), self.group_names(self.b)), (['G'], ['G']))

    def delete_and_rename(self):
        """In one account, delete G and give its name to H, holding Cat."""
        ga, _ = self.group_with_contacts()
        ha = self.a.user_group('H')
        self.a.user_add('Cat', groups=[ha, MY_CONTACTS])
        self.settle()
        self.a.delete_group(ga, record=False)
        self.a.update_group(self.a.groups[ha], 'G', self.a.groups[ha]['clientData'], False)
        return next(n for n, g in self.b.groups.items() if g['name'] == 'H')

    def check_delete_and_rename(self, hb):
        for api in (self.a, self.b):
            self.assertEqual((self.group_names(api), api.names()), (['G'], ['Ann', 'Bob', 'Cat']))
        self.assertEqual(self.b.groups[hb]['name'], 'G')
        self.assertEqual([self.b.group_names(self.b.named(n)['resourceName'])
                          for n in ('Ann', 'Bob', 'Cat')],
                         [['myContacts'], ['myContacts'], ['G', 'myContacts']])

    def test_group_renamed_to_a_deleted_group(self):
        hb = self.delete_and_rename()
        self.settle()
        self.check_delete_and_rename(hb)

    def test_group_renamed_to_a_deleted_group_and_replaced(self):
        hb = self.delete_and_rename()
        self.a.user_group('H')
        self.settle()
        self.assertEqual((self.group_names(self.a), self.group_names(self.b)),
                         (['G', 'H'], ['G', 'H']))
        self.assertEqual(self.b.groups[hb]['name'], 'G')

    def test_group_renamed_to_a_deleted_group_interrupted(self):
        for limit in range(3):
            with self.subTest(limit=limit):
                self.setUp()
                hb = self.delete_and_rename()
                update, count = self.b.update_group, 0

                def update_group(*args):
                    nonlocal count
                    count += 1
                    if count > limit:
                        raise OSError
                    return update(*args)
                with mock.patch.object(self.b, 'update_group', update_group), \
                        mock.patch.object(self.b, 'delete_group', side_effect=OSError):
                    with self.assertRaises(OSError):
                        self.sync()
                self.settle()
                self.check_delete_and_rename(hb)

    def test_private_group_renamed_to_a_deleted_group_stops(self):
        hb = self.delete_and_rename()
        # H was private and G was not, then the reverse
        for private in ('H', 'G'):
            with self.assertRaises(SyncError):
                self.sync(private)
            self.assertEqual(self.b.writes, [])
        self.assertEqual(self.b.groups[hb]['name'], 'H')

    def test_group_deletion_with_new_account(self):
        ga, _ = self.group_with_contacts()
        self.a.delete_group(ga, record=False)
        self.settle(users='abc')
        self.assertEqual([self.group_names(x) for x in (self.a, self.b, self.c)], [[], [], []])

    def test_interrupted_group_deletion(self):
        ga, _ = self.group_with_contacts()
        self.a.delete_group(ga, record=False)
        with mock.patch.object(self.b, 'delete_group', side_effect=OSError):
            with self.assertRaises(OSError):
                self.sync()
        self.settle()
        self.assertEqual((self.group_names(self.b), self.b.names()), ([], ['Ann', 'Bob']))

    def test_group_deleted_while_loading(self):
        g = self.a.user_group('G')
        ra = self.a.user_add('Ann', groups=[g, MY_CONTACTS])
        self.settle()
        rb = self.b.named('Ann')['resourceName']
        # The contact was loaded before the group was deleted
        with mock.patch.object(self.a, 'list_contacts', return_value=self.a.list_contacts()):
            self.a.delete_group(g, record=False)
            self.a.user_edit(ra, urls=[{'value': 'u'}])
            self.assertEqual([w[0] for w in self.sync()], ['delete group'])
        self.settle()
        self.assertEqual(self.b.group_names(rb), ['myContacts'])
        self.assertEqual(values(self.b.people[rb], 'urls'), ['u'])

    # Photos

    def test_photos(self):
        ra, rb = self.shared_contact(photo='https://p/1#one')
        url = self.b.people[rb]['photos'][0]['url']
        self.assertTrue(url.endswith('#one'))
        # A new address for the same photo is not a change
        self.a.user_photo(ra, 'https://p/2#one')
        self.assertEqual(self.settle(), [])
        self.b.user_photo(rb, 'https://p/3#two')
        self.settle()
        self.assertTrue(self.a.people[ra]['photos'][0]['url'].endswith('#two'))
        self.a.user_photo(ra, None)
        self.settle()
        self.assertEqual(self.b.people[rb]['photos'], [])

    # Failures and state

    def test_failed_photo_download_is_tried_again(self):
        def failure():
            return mock.patch('contacts_sync.people_api.download_photo',
                              side_effect=ContactRejected('no network'))
        # A new contact
        ra = self.a.user_add('Ann', photo='https://photo/1#one')
        with failure():
            self.sync(ok=False)
        rb = self.b.named('Ann')['resourceName']
        self.assertEqual(self.settle(), [('photo', rb)])
        # A changed photo
        self.a.user_photo(ra, 'https://photo/2#two')
        with failure():
            self.assertEqual(self.sync(), [])
        self.assertIn('unable to check the photo', self.output.getvalue())
        self.assertEqual(self.settle(), [('photo', rb)])
        self.assertTrue(self.b.people[rb]['photos'][0]['url'].endswith('#two'))

    def test_failed_contact_is_tried_again(self):
        ra, rb = self.shared_contact()
        self.a.user_edit(ra, urls=[{'value': 'u'}])
        self.b.reject = {rb}
        self.a.user_add('Bob')
        self.sync(ok=False)
        self.assertEqual(self.b.names(), ['Ann', 'Bob'])
        self.b.reject = set()
        self.settle()
        self.assertEqual(values(self.b.people[rb], 'urls'), ['u'])

    def test_interrupted_run(self):
        """Fail at each write in turn. Never lose or duplicate contacts."""
        for limit in range(8):
            with self.subTest(limit=limit):
                self.setUp()
                self.shared_contact('Gone')
                ra, _ = self.shared_contact('Ann')
                del self.a.people[next(iter(self.a.people))]
                self.a.user_edit(ra, urls=[{'value': 'u'}])
                self.b.user_add('Bob')
                self.a.user_add('Cat')
                count = 0

                def limited(func):
                    def write(*args):
                        nonlocal count
                        count += 1
                        if count > limit:
                            raise OSError('network')
                        return func(*args)
                    return write
                patches = [mock.patch.object(api, f, limited(getattr(api, f)))
                           for api in (self.a, self.b)
                           for f in ('create_contact', 'update_contact', 'delete_contact')]
                with contextlib.ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    with contextlib.suppress(OSError):
                        self.sync()
                self.settle()
                for api in (self.a, self.b):
                    self.assertEqual(api.names(), ['Ann', 'Bob', 'Cat'])
                    self.assertEqual(values(api.named('Ann'), 'urls'), ['u'])

    def test_dry_run(self):
        self.a.user_group('G')
        self.a.user_add('Ann', photo='https://p/1#one', phoneNumbers=[phone('617')])
        self.assertEqual(self.sync(dry_run=True), [])
        output = self.output.getvalue()
        self.assertIn('add "Ann" (b): memberships, names, phoneNumbers\n', output)
        self.assertIn('Contacts to be tagged with a UID: 1 (a)\n', output)
        self.assertNotIn('617', output)
        with mock.patch('contacts_sync.report._level', 1):
            self.assertEqual(self.sync(dry_run=True), [])
        self.assertIn('617', self.output.getvalue())
        self.assertEqual(os.listdir(storage.google_path()), [])

    def test_v1_state(self):
        ra, rb = self.shared_contact()
        self.shared_contact('Bob')
        for user, api in (('a', self.a), ('b', self.b)):
            state = {get_tags(p)[0]: {'updated': p['etag']} for p in api.people.values()}
            os.remove(storage.google_path('contacts-sync-state-' + user + '.json'))
            with open(storage.google_path('contacts-sync-state-' + user), 'wb') as f:
                pickle.dump(state, f)
        del self.a.people[ra]
        self.settle()
        self.assertEqual(self.b.names(), ['Bob'])

    def test_files_are_private(self):
        self.shared_contact()
        for name in os.listdir(storage.google_path()):
            mode = os.stat(storage.google_path(name)).st_mode
            self.assertEqual(stat.S_IMODE(mode), 0o600, name)

    def test_damaged_state_stops(self):
        self.shared_contact()
        with open(storage.google_path('contacts-sync-state-a.json'), 'w') as f:
            f.write('{')
        with self.assertRaisesRegex(SyncError, 'Damaged'):
            self.sync()

    def test_lock(self):
        with storage.sync_lock():
            with self.assertRaisesRegex(SyncError, 'Another'):
                with storage.sync_lock():
                    pass

    def test_time_key(self):
        self.assertLess(time_key('2026-01-01T00:00:01Z'), time_key('2026-01-01T00:00:01.5Z'))

    def test_command_line(self):
        args = cli.parse_args('-4 --user=a --user=b --private=P --debug'.split())
        self.assertEqual((args.user, args.private, args.debug), (['a', 'b'], ['P'], 1))
        for option, mode in (('', None), ('--adding-new-account', 'merge'),
                             ('--adding-new-account merge', 'merge'),
                             ('--adding-new-account=overwrite', 'overwrite')):
            args = cli.parse_args(option.split() + ['--user=a', '--user=b'])
            self.assertEqual(args.adding_new_account, mode)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.parse_args(['--user=a', '--user=a'])


if __name__ == '__main__':
    unittest.main()
