"""Link the copies of each contact by giving them the same UID."""

import uuid

from . import report
from .fields import share_address


def assign_uids(accounts, match_names):
    """Set the UID of every shared contact. Tags on the server aren't changed.

    After this, a UID is on at most one shared or private contact in each
    account and is private in at most one account.

    Returns the set of private UIDs and a list of possible duplicates. The list
    holds (account, contact, other account) for each new contact with the same
    name as an unrelated contact in the other account.
    """
    private = _separate_private(accounts)
    used = [{t for c in a.contacts if c.private for t in c.known_uids} for a in accounts]
    by_name = {}        # Lists of (account index, contact)
    untagged = []       # The same
    for i, account in enumerate(accounts):
        # When a contact was duplicated, keep the UID on the original
        shared = sorted((c for c in account.contacts if c.shared),
                        key=lambda c: (not _is_original(account, c), c.resource))
        for contact in shared:
            # Merging contacts can leave several tags. Always pick the lowest,
            # so the choice is the same if they were merged in several accounts.
            # Avoid those of private contacts, since this would be deleted.
            contact.uid = min((t for t in contact.known_uids if t not in used[i]),
                              key=lambda t: (t in private, t), default=None)
            if contact.uid:
                used[i].add(contact.uid)
            else:
                untagged.append((i, contact))
            if contact.name and contact.uid not in private:
                by_name.setdefault(_name_key(contact), []).append((i, contact))
        used[i].update(t for c in account.contacts if not c.shared for t in c.known_uids)

    for same_name in by_name.values():
        _link_same_people(accounts, same_name, used)

    duplicates = []
    for i, contact in untagged:
        if contact.uid:
            continue
        others = [(j, c) for j, c in by_name.get(_name_key(contact), []) if j != i and c.uid]
        if match_names and not contact.known_uids:
            # Several contacts may share a name
            contact.uid = next((c.uid for _, c in others if c.uid not in used[i]), None)
        if contact.uid:
            report.debug('Contact: "{0}" ({1}) matches an existing name'.format(
                contact.label, accounts[i].user))
        else:
            contact.uid = str(uuid.uuid4())
            if others:
                duplicates.append((accounts[i], contact, accounts[others[0][0]]))
        used[i].add(contact.uid)
    return private, duplicates


def _name_key(contact):
    return ' '.join((contact.name or '').casefold().split())


def _link_same_people(accounts, same_name, used):
    """Link new contacts that share a name and a phone number or email address.

    Do nothing if it is unclear which contacts match.
    """
    # Exclude duplicates of tagged contacts within an account
    remaining = [(i, c) for i, c in same_name if c.uid or not c.known_uids]
    while remaining:
        # Collect everything connected to one contact
        linked = [remaining.pop()]
        for _, contact in linked:
            found = [x for x in remaining if share_address(contact.content, x[1].content)]
            linked += found
            remaining = [x for x in remaining if x not in found]

        uids = {c.uid for _, c in linked if c.uid}
        if (len(linked) < 2 or len(uids) > 1 or all(c.uid for _, c in linked) or
                len({i for i, _ in linked}) < len(linked)):
            continue
        uid = uids.pop() if uids else str(uuid.uuid4())
        for i, contact in linked:
            if not contact.uid and uid not in used[i]:
                report.info('Contact: "{0}" ({1}) is the same person as in {2}'.format(
                    contact.label, accounts[i].user,
                    ', '.join(accounts[j].user for j, _ in linked if j != i)))
                contact.uid = uid
                used[i].add(uid)


def _is_original(account, contact):
    return any(uid in account.state.contacts and
               account.state.contacts[uid].resource == contact.resource
               for uid in contact.known_uids)


def _separate_private(accounts):
    """Return the UIDs of private contacts.

    When users independently make their copies of a contact private, the copies
    are no longer related. Give one a new UID, so that when the other stops
    being private this one isn't seen as its replica.
    """
    private = set()
    for account in accounts:
        for contact in account.contacts:
            if contact.private and private.intersection(contact.known_uids):
                contact.uid = str(uuid.uuid4())
        private.update(t for c in account.contacts if c.private
                       for t in ([c.uid] if c.uid else c.known_uids))
    return private
