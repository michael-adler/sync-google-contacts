"""Check the form of requests against Google's description of the API."""

import json
import unittest
from unittest import mock

import httplib2
from google.auth.credentials import AnonymousCredentials
from googleapiclient.discovery_cache import get_static_doc
from googleapiclient.errors import HttpError

from contacts_sync import people_api
from contacts_sync.errors import ContactChanged, ContactRejected, SyncError

SCHEMAS = json.loads(get_static_doc('people', 'v1'))['schemas']
PERSON = {'resourceName': 'people/c1', 'etag': 'e',
          'metadata': {'sources': [{'type': 'CONTACT', 'id': '1', 'etag': 's', 'updateTime': 't'}]}}


def http_error(status, reason='', name=''):
    return HttpError(httplib2.Response({'status': status}), json.dumps(
        {'error': {'status': name, 'errors': [{'reason': reason}]}}).encode())


class PeopleApiTest(unittest.TestCase):
    def setUp(self):
        self.api = people_api.PeopleApi(AnonymousCredentials())
        self.response = {'person': {}}
        patch = mock.patch.object(people_api, 'execute_write', self.execute)
        patch.start()
        self.addCleanup(patch.stop)

    def execute(self, request, is_create=False):
        self.request, self.is_create = request, is_create
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    def check(self, method, schema=None):
        self.assertEqual(self.request.method, method)
        if schema:
            self.check_schema(json.loads(self.request.body), schema)

    def check_schema(self, value, name):
        for k, v in value.items():
            info = SCHEMAS[name]['properties'][k]
            ref = info.get('$ref') or info.get('items', {}).get('$ref')
            for item in (v if isinstance(v, list) else [v]) if ref else []:
                self.check_schema(item, ref)

    def test_contacts(self):
        fields = {'names': [{'givenName': 'A'}], 'clientData': [{'key': 'k', 'value': 'v'}],
                  'memberships': [{'contactGroupMembership': {
                      'contactGroupResourceName': 'contactGroups/myContacts'}}]}
        self.api.create_contact(fields)
        self.check('POST', 'Person')
        self.assertTrue(self.is_create)
        self.api.update_contact(PERSON, fields)
        self.check('PATCH', 'Person')
        self.assertFalse(self.is_create)
        self.assertIn('updatePersonFields=clientData%2Cmemberships%2Cnames', self.request.uri)
        body = json.loads(self.request.body)
        self.assertEqual((body['etag'], body['metadata']['sources'][0]['etag']), ('e', 's'))
        self.api.delete_contact('people/c1')
        self.check('DELETE')

    def test_photos(self):
        self.api.set_photo('people/c1', b'x')
        self.check('PATCH', 'UpdateContactPhotoRequest')
        self.api.set_photo('people/c1', None)
        self.check('DELETE')

    def test_groups(self):
        self.api.create_group('G', [{'key': 'k', 'value': 'v'}])
        self.check('POST', 'CreateContactGroupRequest')
        self.assertTrue(self.is_create)
        self.api.update_group({'resourceName': 'contactGroups/1', 'etag': 'e'}, 'G', [])
        self.check('PUT', 'UpdateContactGroupRequest')
        self.api.delete_group('contactGroups/1')
        self.check('DELETE')
        self.assertIn('deleteContacts=false', self.request.uri)
        self.api.add_to_my_contacts(['people/c1'])
        self.check('POST', 'ModifyContactGroupMembersRequest')

    def test_errors(self):
        for error, expected in ((http_error(400, 'failedPrecondition'), ContactChanged),
                                (http_error(400, name='FAILED_PRECONDITION'), ContactChanged),
                                (http_error(404), ContactChanged),
                                (http_error(400, 'invalid'), ContactRejected),
                                (http_error(403), HttpError)):
            self.response = error
            with self.assertRaises(expected):
                self.api.update_contact(PERSON, {})
        self.response = http_error(404)
        self.api.delete_contact('people/c1')

    def test_incomplete_list(self):
        responses = [{'totalItems': 3, 'connections': [PERSON], 'nextPageToken': 'x'},
                     {'totalItems': 3, 'connections': [dict(PERSON, resourceName='people/c2')]}]
        with mock.patch.object(people_api, 'execute_read', side_effect=responses):
            with self.assertRaises(SyncError):
                self.api.list_contacts()


if __name__ == '__main__':
    unittest.main()
