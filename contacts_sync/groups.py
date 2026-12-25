"""Match groups across accounts and plan changes to them.

Groups are linked by a UID in clientData or, when first seen, by name. System
groups exist in all accounts, with the same resource names.
"""

import uuid
from dataclasses import dataclass, field

from . import report
from .errors import SyncError
from .fields import SYNC_ID_TAG, WRITABLE_SYSTEM_GROUPS, get_tags, make_tag


@dataclass
class GroupPlan:
    names: dict = field(default_factory=dict)   # UID to name in all accounts
    deleted: dict = field(default_factory=dict)  # The same, for groups to delete
    # UIDs of groups that a user deleted but that are added back
    restored: set = field(default_factory=set)
    # The rest are lists, indexed by account
    uids: list = field(default_factory=list)    # Resource name to UID
    updates: list = field(default_factory=list)  # (group, uid) in a safe order
    adds: list = field(default_factory=list)    # UIDs
    deletes: list = field(default_factory=list)  # Resource name to UID


def is_system(group):
    return group.get('groupType') == 'SYSTEM_CONTACT_GROUP'


def tagged_client_data(group, uid):
    return [d for d in group.get('clientData', []) if d.get('key') != SYNC_ID_TAG] + [make_tag(uid)]


def plan_groups(accounts):
    clusters, untagged = _link_by_uid(accounts)
    names = {uid: _choose_name(uid, members, accounts) for uid, members in clusters.items()}

    # Before matching names, since another group may have been given the name of
    # a deleted group. A new group with the name takes the place of the old one.
    plan = GroupPlan(names=names, deletes=[{} for _ in accounts])
    new_names = {group['name'] for _, group in untagged}
    for uid in list(clusters):
        if names[uid] not in new_names and _is_deleted(uid, clusters[uid], accounts):
            plan.deleted[uid] = names.pop(uid)
            for i, group in clusters.pop(uid).items():
                plan.deletes[i][group['resourceName']] = uid

    # Combine groups that have the same name but were given separate UIDs
    by_name = {}
    for uid in sorted(clusters):
        first = by_name.setdefault(names[uid], uid)
        if first != uid:
            _join(clusters[first], clusters[uid], names[uid], accounts)
            del clusters[uid], names[uid]
    for i, group in untagged:
        uid = by_name.setdefault(group['name'], str(uuid.uuid4()))
        names[uid] = group['name']
        _join(clusters.setdefault(uid, {}), {i: group}, group['name'], accounts)

    for i, account in enumerate(accounts):
        plan.uids.append({g['resourceName']: uid for uid, members in clusters.items()
                          for j, g in members.items() if j == i})
        plan.uids[i].update((g['resourceName'], g['resourceName']) for g in account.groups
                            if g['resourceName'] in WRITABLE_SYSTEM_GROUPS)
        plan.updates.append(_plan_updates(account, plan.uids[i], plan.deletes[i], names))
        plan.adds.append([uid for uid in clusters if i not in clusters[uid]])
        plan.restored.update(uid for uid, members in clusters.items()
                             if _is_restored(uid, members.get(i), account))
    return plan


def _link_by_uid(accounts):
    """Return ({uid: {account index: group}}, [(account index, group)])."""
    clusters = {}
    untagged = []
    for i, account in enumerate(accounts):
        for group in account.groups:
            if is_system(group):
                continue
            uid = min(get_tags(group), default=None)
            if uid and i not in clusters.get(uid, {}):
                clusters.setdefault(uid, {})[i] = group
            else:
                untagged.append((i, group))
    return clusters, untagged


def _is_deleted(uid, members, accounts):
    """Was a group deleted from some account and not renamed in another?"""
    deleted_in = [a for i, a in enumerate(accounts) if i not in members and uid in a.state.groups]
    if not deleted_in:
        return False
    for account in deleted_in:
        entry = account.state.groups[uid]
        if account.api.get_group(entry.resource):
            raise SyncError('Group "{0}" is missing from the groups of {1} but still exists. '
                            'Nothing was synchronized.'.format(entry.name, account.user))
    for i, group in members.items():
        entry = accounts[i].state.groups.get(uid)
        # Without an entry, the group is new to the account or its state was lost
        if not entry or entry.name != group['name']:
            report.info('Group: keep "{0}", deleted by {1} but changed by {2}'.format(
                group['name'], deleted_in[0].user, accounts[i].user))
            return False
    return True


def _is_restored(uid, group, account):
    """Must a group be added back to an account or, if group isn't None, was it
    added back by a run that was then interrupted?"""
    entry = account.state.groups.get(uid)
    return bool(entry) and (group is None or (uid in get_tags(group) and
                                              group['resourceName'] != entry.resource))


def _choose_name(uid, members, accounts):
    """Use the name given by the user who last renamed the group."""
    renamed = [g for i, g in members.items() if uid in accounts[i].state.groups and
               g['name'] != accounts[i].state.groups[uid].name]
    return max(renamed or members.values(),
               key=lambda g: g.get('metadata', {}).get('updateTime', ''))['name']


def _join(members, more, name, accounts):
    for i, group in more.items():
        if i in members:
            raise SyncError(
                'Two groups in {0} would be named "{1}", since one was renamed in another '
                'account. Rename or delete one. Nothing was synchronized.'.format(
                    accounts[i].user, name))
        members[i] = group


def _plan_updates(account, uids, deletes, names):
    """List groups with the wrong name or UID. Names in an account must always
    be unique, so rename each group only after its new name is free. The names
    of groups to be deleted are freed first."""
    kept = [(g, uids[g['resourceName']]) for g in account.groups
            if not is_system(g) and g['resourceName'] not in deletes]
    pending = [(g, uid) for g, uid in kept if get_tags(g) != [uid] or g['name'] != names[uid]]
    in_use = {g['name'] for g in account.groups if g['resourceName'] not in deletes}
    updates = []
    while pending:
        ready = next((p for p in pending
                      if names[p[1]] == p[0]['name'] or names[p[1]] not in in_use), None)
        if not ready:
            raise SyncError('Groups in {0} must exchange names: {1}. Rename them to match the '
                            'other accounts. Nothing was synchronized.'.format(
                                account.user, ', '.join(g['name'] for g, _ in pending)))
        pending.remove(ready)
        updates.append(ready)
        in_use.remove(ready[0]['name'])
        in_use.add(names[ready[1]])
    return updates


def find_private(private_names, plan, accounts):
    """Return the UIDs of private groups. Stop if private contacts are at risk."""
    names = {**plan.names, **plan.deleted}
    unknown = sorted(set(private_names) - set(names.values()))
    if unknown:
        raise SyncError('No group matches --private: {0}. Nothing was synchronized.'.format(
            ', '.join(unknown)))
    private = {uid for uid, name in names.items() if name in private_names}

    # Its contacts would no longer be private and would be copied everywhere
    for i, account in enumerate(accounts):
        for uid in private & account.state.groups.keys():
            if uid in plan.adds[i] or (uid in plan.deleted and
                                       uid not in plan.deletes[i].values()):
                raise SyncError(
                    'Private group "{0}" was deleted from {1}. Nothing was synchronized, since '
                    'contacts that were in it would be copied to other accounts. If that is '
                    'intended, create an empty group with the same name in {1}.'.format(
                        names[uid], account.user))
    return private
