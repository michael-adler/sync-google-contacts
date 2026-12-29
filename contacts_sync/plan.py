"""Decide what to change, without writing to the server.

All safety checks are made on the plan, before the first change.
"""

from dataclasses import dataclass, field
from typing import Optional

from . import merge, report
from .account import time_key
from .auth import credentials_path
from .errors import SyncError
from .fields import SYNC_FIELDS, field_key, limit_groups, split_street_lines

# Stop when more than this many contacts, and more than this fraction of an
# account's contacts, were deleted from it since the last run. The limits are
# meant to catch failures, not a user cleaning up contacts.
MAX_DELETES = 20
MAX_DELETE_FRACTION = 0.5
# Stop when more than this many contacts in a new account would be duplicated
MAX_DUPLICATES = 5


@dataclass
class ContactPlan:
    """Changes to all copies of one contact. Accounts are indices."""
    uid: str
    copies: dict                                    # Account to Contact
    deleted_in: list = field(default_factory=list)  # Delete copies if not empty
    content: dict = field(default_factory=dict)     # Merged content
    updates: dict = field(default_factory=dict)     # Account to set of fields
    adds: list = field(default_factory=list)        # Accounts
    photo_source: Optional[int] = None              # Account with the right photo
    photo_targets: list = field(default_factory=list)

    @property
    def label(self):
        return next(iter(self.copies.values())).label


def check_distinct_accounts(accounts):
    """Stop if two users are logged in to the same Google account.

    The only copy of a private contact would be deleted as though it were a
    replica. Asking for the account's ID needs another OAuth scope. Instead,
    compare the server's names for contacts, which differ even for replicas.
    Some might match by chance, so look for more than half in common.
    """
    for i, a in enumerate(accounts):
        for b in accounts[:i]:
            common = len(a.resources & b.resources)
            if 2 * common > min(len(a.resources), len(b.resources)):
                raise SyncError(
                    'Users {0} and {1} are logged in to the same Google account. Nothing was '
                    'synchronized. Delete the credentials of the user with the wrong account '
                    'and run again to log in:\n  {2}\n  {3}'.format(
                        b.user, a.user, credentials_path(b.user), credentials_path(a.user)))


def keep_changed_copies(accounts, private):
    """Mark copies of private contacts that hold changes made since the last
    sync. Deleting them would lose the changes."""
    for account in accounts:
        for contact in account.contacts:
            if contact.shared and contact.uid in private:
                contact.kept = account.is_changed(contact, account.state.contacts.get(contact.uid))


def plan_contacts(accounts, private, groups, overwrite=False):
    """Plan changes to all shared contacts. Private is a set of UIDs.

    Groups is the set of UIDs of groups that no user deleted. The absence of
    other groups doesn't mean that contacts were removed from them.

    Overwrite copies that are new to an account with the synchronized version.
    Otherwise, merge them.
    """
    skip = set(private)
    for account in accounts:
        skip.update(u for c in account.contacts if c.unresolved for u in c.known_uids)

    copies = {}
    for i, account in enumerate(accounts):
        for contact in account.contacts:
            if contact.shared and contact.uid not in skip:
                copies.setdefault(contact.uid, {})[i] = contact
    ignored = [{u for c in a.contacts if c.ignored for u in c.known_uids} for a in accounts]

    plans = []
    for uid, found in copies.items():
        entries = {i: a.state.contacts[uid] for i, a in enumerate(accounts)
                   if uid in a.state.contacts}
        if any(i in entries and time_key(c.updated) < time_key(entries[i].updated)
               for i, c in found.items()):
            # The server returned data older than the last update
            report.debug('Contact: "{0}" is out of date. Waiting for the next run.'.format(
                next(iter(found.values())).label))
            continue
        # A copy that wasn't synchronized may have been deleted. That has no
        # effect on the others and it isn't added again.
        absent = [i for i in range(len(accounts)) if i not in found and uid not in ignored[i]
                  and not (i in entries and entries[i].detached)]
        plans.append(_plan_contact(accounts, uid, found, entries, absent, groups,
                                   overwrite))
    return plans


def _plan_contact(accounts, uid, copies, entries, absent, groups, overwrite):
    plan = ContactPlan(uid, copies)
    deleted_in = [i for i in absent if i in entries]
    if deleted_in:
        if not any(accounts[i].is_changed(c, entries.get(i)) for i, c in copies.items()):
            plan.deleted_in = deleted_in
            return plan
        report.info('Contact: keep "{0}", deleted by {1} but changed elsewhere'.format(
            plan.label, accounts[deleted_in[0]].user))

    # When a copy returns from being ignored, both it and the others may have
    # changed. Merge them all as though never synchronized.
    returned = any(i in entries and entries[i].detached for i in copies)
    bases = {} if returned else {i: limit_groups(e.content, groups)
                                 for i, e in entries.items() if e.content is not None}
    contents = {i: c.content for i, c in copies.items()}
    split = {i: split_street_lines(c) for i, c in contents.items()}
    # Copies that must be corrected on the server, even if nothing else changed
    resplit = {i for i in copies if split[i] is not contents[i]}
    if resplit and any(accounts[i].is_changed(c, entries.get(i)) for i, c in copies.items()):
        # Also split the old contents, so that this isn't mistaken for an edit
        contents = split
        bases = {i: split_street_lines(b) for i, b in bases.items()}
    else:
        resplit = set()
    versions = {i: merge.Version(contents[i], bases.get(i), time_key(c.updated))
                for i, c in copies.items()}
    # There is nothing to overwrite with if all copies are new. After a deletion,
    # the new copy is the reason to keep the contact.
    replaced = set()
    if overwrite and not returned and not deleted_in and copies.keys() & entries.keys():
        replaced = copies.keys() - entries.keys()
    merged = merge.merge([v for i, v in versions.items() if i not in replaced])
    if merged.conflicts:
        report.info('Contact: "{0}" was changed in several accounts. Merging {1}.'.format(
            plan.label, ', '.join(sorted(merged.conflicts))))

    has_base = any(v.base is not None for v in versions.values())
    plan.content = merged.content
    plan.adds = absent
    for i, contact in copies.items():
        # Compare with what is on the server, before splitting street addresses
        changed = merged.changed | ({'addresses'} if i in resplit else set())
        fields = {f for f in changed if _differs(contact.content, merged.content, f, has_base)}
        if has_base and versions[i].base is None or i in replaced:
            # New to the account, so all fields may differ
            fields |= {f for f in SYNC_FIELDS
                       if _differs(contact.content, merged.content, f, False)}
        if 'memberships' not in merged.content:
            # The API requires at least one
            fields.discard('memberships')
        if fields:
            plan.updates[i] = fields

    _plan_photo(plan, accounts, {} if returned else entries, replaced)
    return plan


def _differs(a, b, name, primary):
    return field_key(a, name, primary) != field_key(b, name, primary)


def _plan_photo(plan, accounts, entries, replaced):
    """The latest change to a photo wins. Otherwise, only fill in missing ones,
    except in accounts whose copies are being replaced."""
    copies = plan.copies
    newest_first = sorted(copies, key=lambda i: time_key(copies[i].updated), reverse=True)
    known = [i for i in newest_first if i in entries and entries[i].photo_known]
    changed = [i for i in known if accounts[i].photo_changed(copies[i], entries[i])]
    if changed:
        source = changed[0]
        targets = [i for i in copies if i != source and
                   (copies[source].photo_url or copies[i].photo_url)]
    else:
        kept = [i for i in dict.fromkeys(known + newest_first) if i not in replaced]
        source = next((i for i in kept if copies[i].photo_url), kept[0])
        has_photo = bool(copies[source].photo_url)
        targets = [i for i in replaced if has_photo or copies[i].photo_url]
        if has_photo and len(known) < len(copies):
            targets += [i for i in kept if not copies[i].photo_url and i not in targets]
    if copies[source].photo_url:
        targets = targets + plan.adds
    plan.photo_source = source
    plan.photo_targets = targets


def check_duplicates(duplicates, adding, dry_run):
    """Stop if a new account's contacts appear to be in other accounts already.

    Duplicates is from identity.assign_uids().
    """
    for account in {id(a): a for a, _, _ in duplicates}.values():
        count = sum(a is account for a, _, _ in duplicates)
        if adding or account.state.contacts or count <= MAX_DUPLICATES:
            continue
        msg = ('{0} contacts in {1}, which was not synchronized before, have the same names as '
               'contacts in other accounts and would be duplicated.'.format(count, account.user))
        if not dry_run:
            raise SyncError(msg + ' Nothing was synchronized. Use --adding-new-account.')
        report.warn(msg + ' Without --dry-run, this requires --adding-new-account.')
    for account, contact, other in duplicates:
        report.info('Contact: "{0}" ({1}) may be a duplicate of one in {2}'.format(
            contact.label, account.user, other.user))


def check_deletes(accounts, plans, private, allow):
    """Stop if an unexpectedly large number of contacts are missing.

    The cause may be a login to the wrong account. Private contacts are
    expected to be missing from other accounts.
    """
    for i, account in enumerate(accounts):
        entries = {u for u, e in account.state.contacts.items() if not e.detached} - private
        present = {u for c in account.contacts for u in [c.uid, *c.known_uids]}
        missing = sum(i in p.deleted_in for p in plans)
        if not missing or (entries & present and
                           missing <= max(MAX_DELETES, MAX_DELETE_FRACTION * len(entries))):
            continue
        msg = ('{0} of {1} contacts are missing from {2} and would be deleted from all '
               'accounts.'.format(missing, len(entries), account.user))
        if not allow:
            raise SyncError(msg + ' Nothing was synchronized. If this is expected, use '
                                  '--allow-deletes.')
        report.info(msg)
