"""Synchronize accounts: load everything, plan, check the plan and apply it."""

from . import report
from .account import Account, Contact
from .auth import get_credentials
from .errors import ContactChanged, ContactRejected
from .fields import field_key, get_group_names, limit_groups, make_tag
from .groups import find_private, plan_groups, tagged_client_data
from .identity import assign_uids
from .journal import Journal
from .people_api import DryRunApi, PeopleApi
from .plan import (check_deletes, check_distinct_accounts, check_duplicates,
                   keep_changed_copies, plan_contacts)
from .state import Entry, GroupEntry, State

# Image formats accepted by the API: JPEG and PNG
PHOTO_SIGNATURES = (b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n')


def load_account(user, dry_run):
    state = State(user)
    api = PeopleApi(get_credentials(user))
    return Account(user, DryRunApi(api) if dry_run else api, state)


def synchronize(accounts, private_names=(), adding=None, allow_deletes=False, dry_run=False):
    """Synchronize loaded accounts. Returns False if some contacts failed.

    Adding is 'merge' or 'overwrite' when adding an account. See cli.py.
    """
    check_distinct_accounts(accounts)
    groups = plan_groups(accounts)
    private_groups = find_private(private_names, groups, accounts)
    for account, uids, deletes in zip(accounts, groups.uids, groups.deletes):
        account.classify_contacts(uids, deletes, private_groups)
    private, duplicates = assign_uids(accounts, match_names=bool(adding))
    check_duplicates(duplicates, adding, dry_run)
    keep_changed_copies(accounts, private)
    plans = plan_contacts(accounts, private, groups.names.keys() - groups.restored,
                          overwrite=adding == 'overwrite')
    check_deletes(accounts, plans, private, allow_deletes or dry_run)

    # Nothing has been written to the server before this point
    writer = ContactWriter(accounts, Journal(not dry_run), dry_run)
    try:
        apply_groups(accounts, groups)
        writer.apply(plans, private)
        # Last, since deleting a group changes its contacts
        delete_groups(accounts, groups)
    finally:
        # Even after a failure, remember the contacts that were completed
        if not dry_run:
            for account in accounts:
                account.state.save()
    return not writer.failed


def apply_groups(accounts, plan):
    for i, account in enumerate(accounts):
        free_deleted_names(account, plan, plan.deletes[i])
        for group, uid in plan.updates[i]:
            name = plan.names[uid]
            if name != group['name']:
                report.info('Group: rename "{0}" to "{1}" ({2})'.format(
                    group['name'], name, account.user))
            else:
                report.debug('Group: set UID of "{0}" ({1})'.format(name, account.user))
            account.api.update_group(group, name, tagged_client_data(group, uid))
        uids = dict(plan.uids[i])
        for uid in plan.adds[i]:
            report.info('Group: add "{0}" ({1})'.format(plan.names[uid], account.user))
            group = account.api.create_group(plan.names[uid], [make_tag(uid)])
            uids[group['resourceName']] = uid
        account.set_group_uids(uids)
    for account in accounts:
        # Keep entries of groups to be deleted, in case of interruption
        account.state.groups = {
            **{uid: g for uid, g in account.state.groups.items() if uid in plan.deleted},
            **{uid: GroupEntry(name, account.group_resources[uid])
               for uid, name in plan.names.items()}}
        # The groups added back now look like any other. Until a contact is
        # synchronized, remember that it wasn't removed from them.
        if plan.restored:
            kept = plan.names.keys() - plan.restored
            for entry in account.state.contacts.values():
                if entry.content:
                    entry.content = limit_groups(entry.content, kept)


def free_deleted_names(account, plan, deletes):
    """Rename groups that will be deleted if other groups have their names.

    They can't be deleted yet, since that would change their contacts.
    """
    for group in account.groups:
        uid = deletes.get(group['resourceName'])
        if uid and group['name'] in plan.names.values():
            name = '{0} (deleted {1})'.format(group['name'], uid[:8])
            report.debug('Group: rename "{0}" to "{1}" ({2})'.format(
                group['name'], name, account.user))
            account.api.update_group(group, name, group.get('clientData', []))
            # If interrupted, this must not look like a user renaming the group
            account.state.groups[uid].name = name


def delete_groups(accounts, plan):
    """Delete groups that were deleted in another account, but not contacts."""
    for account, deletes in zip(accounts, plan.deletes):
        if not deletes:
            continue
        only = [c.resource for c in account.contacts
                if not c.deleted and account.loses_all_groups(c.person)]
        if only:
            report.info('Group: add {0} contacts to myContacts ({1})'.format(
                len(only), account.user))
            account.api.add_to_my_contacts(only)
        for name, uid in deletes.items():
            report.info('Group: delete "{0}" ({1})'.format(plan.deleted[uid], account.user))
            account.api.delete_group(name)
    for account in accounts:
        for uid in plan.deleted:
            account.state.groups.pop(uid, None)


class ContactWriter:
    """Applies plans. A problem with one contact doesn't stop the others. Its
    saved state is kept, so the next run will try again."""

    def __init__(self, accounts, journal, dry_run):
        self.accounts = accounts
        self.journal = journal
        self.dry_run = dry_run
        self.failed = False
        self.replicated = set()     # UIDs of contacts now the same everywhere

    def apply(self, plans, private):
        # Tag contacts before copying them. After an interruption, untagged
        # contacts would be copied again.
        untagged = set()
        for account in self.accounts:
            to_tag = [c for c in account.contacts if c.uid and c.tags != [c.uid]]
            if to_tag:
                report.info('Contacts to be tagged with a UID: {0} ({1})'.format(
                    len(to_tag), account.user))
            untagged.update(c.uid for c in to_tag
                            if not self._attempt(c, self._tag, account, c))
        self._delete_private_copies(private)
        # Finish all copying before deleting
        for plan in sorted(plans, key=lambda p: bool(p.deleted_in)):
            if plan.uid in untagged or not self._confirm_missing(plan):
                continue
            contact = next(iter(plan.copies.values()))
            if plan.deleted_in:
                self._attempt(contact, self._delete, plan)
            elif self._attempt(contact, self._replicate, plan):
                self.replicated.add(plan.uid)
        self._update_unshared_state()

    def _attempt(self, contact, func, *args):
        try:
            func(*args)
            return True
        except ContactChanged as e:
            report.info('Contact: "{0}" changed while synchronizing. '
                        'Waiting for the next run.'.format(contact.label))
            report.debug(e)
        except ContactRejected as e:
            report.warn('failed to synchronize "{0}": {1}'.format(contact.label, e))
            self.failed = True
        return False

    def _tag(self, account, contact):
        report.debug('Contact: set UID of "{0}" ({1})'.format(contact.label, account.user))
        account.replace_person(contact, account.api.update_contact(contact.person, {
            'clientData': contact.content.get('clientData', []) + [make_tag(contact.uid)]}))

    def _replicate(self, plan):
        """Update and add copies of a contact."""
        copies = dict(plan.copies)
        for i, fields in plan.updates.items():
            account, contact = self.accounts[i], copies[i]
            report.info('Contact: update "{0}" ({1}): {2}'.format(
                contact.label, account.user, ', '.join(sorted(fields))))
            for f in sorted(fields):
                report.debug('  {0}:\n    old: {1}\n    new: {2}'.format(
                    f, field_key(contact.content, f), field_key(plan.content, f)))
            body = self._make_body(account, plan, fields, contact)
            self.journal.record(account.user, 'update', contact.person)
            account.replace_person(contact, account.api.update_contact(contact.person, body))

        for i in plan.adds:
            account = self.accounts[i]
            fields = sorted(f for f, items in plan.content.items() if items)
            report.info('Contact: add "{0}" ({1}): {2}'.format(
                plan.label, account.user, ', '.join(fields)))
            for f in fields:
                report.debug('  {0}: {1}'.format(f, field_key(plan.content, f)))
            body = self._make_body(account, plan, set(plan.content) | {'clientData'})
            copies[i] = Contact({}, uid=plan.uid)
            account.replace_person(copies[i], account.api.create_contact(body))

        if plan.photo_targets:
            self._copy_photo(plan, copies)
        if not self.dry_run:
            for i, contact in copies.items():
                state = self.accounts[i].state.contacts
                state[plan.uid] = self.accounts[i].make_entry(contact, state.get(plan.uid))

    @staticmethod
    def _make_body(account, plan, fields, contact=None):
        """Merged content of some fields, in the API's form for an account."""
        body = {f: plan.content.get(f, []) for f in fields}
        if 'clientData' in body:
            body['clientData'] = body['clientData'] + [make_tag(plan.uid)]
        if 'memberships' in body:
            groups = [account.group_resources[uid] for uid in body['memberships']]
            if contact:
                # Keep groups that aren't synchronized, such as old system groups
                groups += [g for g in get_group_names(contact.person)
                           if g not in account.group_uids]
            body['memberships'] = [{'contactGroupMembership': {'contactGroupResourceName': g}}
                                   for g in groups]
        return body

    def _copy_photo(self, plan, copies):
        source = self.accounts[plan.photo_source]
        url = copies[plan.photo_source].photo_url
        try:
            photo = source.get_photo(url) if url else None
            if photo and not photo.startswith(PHOTO_SIGNATURES):
                raise ContactRejected('unsupported image format')
            for i in plan.photo_targets:
                account, contact = self.accounts[i], copies[i]
                report.info('Contact: {0} photo of "{1}" ({2})'.format(
                    'update' if url else 'delete', plan.label, account.user))
                if contact.photo_url:
                    self.journal.record(account.user, 'photo', contact.person)
                person = account.api.set_photo(contact.resource, photo)
                if person:
                    account.replace_person(contact, person)
        except ContactRejected as e:
            # Try again only if the download failed or the photo changes
            report.warn('failed to copy photo of "{0}": {1}'.format(plan.label, e))
            self.failed = True

    def _delete(self, plan):
        """Delete all copies of a contact that was deleted in some account."""
        for i, contact in plan.copies.items():
            self._delete_copy(self.accounts[i], contact, 'deleted by ' + ', '.join(
                self.accounts[j].user for j in plan.deleted_in))
        for account in self.accounts:
            account.state.contacts.pop(plan.uid, None)

    def _confirm_missing(self, plan):
        """Check that a contact is really gone from accounts that had it, before
        deleting the other copies or adding it again."""
        for i in plan.deleted_in + plan.adds:
            account = self.accounts[i]
            entry = account.state.contacts.get(plan.uid)
            if not entry:
                continue
            person = account.api.get_contact(entry.resource) if entry.resource else None
            # After merging contacts, an old name returns the merged contact
            resource = person and person['resourceName']
            if resource and resource not in account.resources:
                report.warn('"{0}" is missing from the contacts of {1} but still exists. '
                            'Not synchronizing it.'.format(plan.label, account.user))
                return False
            if plan.deleted_in and not self._confirm_merged(plan, account, resource):
                return False
        return True

    def _confirm_merged(self, plan, account, resource):
        """If a contact is missing because it was merged with another, check that
        the other accounts have the merged contact. They may otherwise lose data."""
        for contact in account.contacts:
            if ((contact.resource == resource or plan.uid in contact.known_uids) and
                    (contact.shared or contact.unresolved) and
                    contact.uid not in self.replicated):
                report.info('Contact: keep "{0}" until "{1}", with which {2} merged it, is '
                            'synchronized'.format(plan.label, contact.label, account.user))
                return False
        return True

    def _delete_copy(self, account, contact, reason):
        current = account.api.get_contact(contact.resource)
        if current:
            # Deletion, unlike an update, isn't rejected if the contact changed
            now = Contact(current)
            if not self.dry_run and (now.resource, now.updated) != (contact.resource,
                                                                    contact.updated):
                raise ContactChanged('modified at ' + now.updated)
            report.info('Contact: delete "{0}" ({1}), {2}'.format(
                contact.label, account.user, reason))
            self.journal.record(account.user, 'delete', current)
            account.api.delete_contact(contact.resource)
        contact.deleted = True

    def _delete_private_copies(self, private):
        """Delete other accounts' copies of contacts now in a private group."""
        for account in self.accounts:
            remaining = set()
            for contact in account.contacts:
                if not contact.shared or contact.uid not in private:
                    continue
                if contact.kept:
                    self._keep_private_copy(account, contact)
                    remaining.add(contact.uid)
                elif not self._attempt(contact, self._delete_copy, account, contact,
                                       'now private in another account'):
                    # The next run needs the state to look for changes
                    remaining.add(contact.uid)
            for uid in private - remaining:
                # Forget private contacts, so that the absence of copies isn't
                # mistaken for a user deleting the contact
                account.state.contacts.pop(uid, None)

    @staticmethod
    def _keep_private_copy(account, contact):
        """Leave a copy alone while the contact is private in another account."""
        old = account.state.contacts.get(contact.uid)
        # Don't repeat the warning in every run
        (report.debug if old and old.detached else report.warn)(
            '"{0}" is now private in another account but was changed by {1}. Keeping the copy '
            'in {1} without synchronizing it.'.format(contact.label, account.user))
        # If the contact is shared again, combine the copies
        account.state.contacts[contact.uid] = Entry(
            updated=contact.updated, resource=contact.resource, detached=True)

    def _update_unshared_state(self):
        """Update the state of UIDs that weren't replicated."""
        for account in self.accounts:
            used = {c.uid for c in account.contacts if c.uid}
            for contact in account.contacts:
                if contact.ignored:
                    for uid in set(contact.known_uids) - used:
                        # Notice if it becomes shared later
                        account.state.contacts[uid] = Entry(
                            updated=contact.updated, resource=contact.resource, detached=True)
        # Forget contacts that are gone from all accounts
        present = {u for a in self.accounts for c in a.contacts for u in [c.uid, *c.known_uids]}
        for account in self.accounts:
            for uid in set(account.state.contacts) - present:
                del account.state.contacts[uid]
