"""Command line interface."""

import argparse
import logging
import re
import socket
import sys

from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError

from . import network, report
from .errors import SyncError
from .storage import sync_lock
from .sync import load_account, synchronize


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='contacts-sync', description='Synchronize Google contacts between accounts')
    parser.add_argument('--user', type=str, required=True, action='append',
                        help='Name of a Google account.')
    parser.add_argument('--private', type=str, action='append', default=[],
                        help='Mark a group that should not be synchronized across accounts. '
                             'Marking an existing shared contact private in one account will '
                             'cause it to be removed from all other accounts.')
    parser.add_argument('--adding-new-account', nargs='?', const='merge',
                        choices=['merge', 'overwrite'],
                        help='Adding a new account not previously synchronized. Match its '
                             'contacts by name with those in other accounts. Either merge '
                             'the data in matching contacts (the default) or overwrite the '
                             'new account\'s version.')
    parser.add_argument('--allow-deletes', action='store_true',
                        help='Synchronize even if a large number of contacts were deleted from '
                             'an account. They will be deleted from all accounts.')
    parser.add_argument('--dry-run', action='store_true',
                        help='Show changes without writing to the Google servers. Add --debug to '
                             'show the contents of changed fields.')
    parser.add_argument('--debug', nargs='?', const=1, default=0, type=int,
                        help='Set debug level (0=off). If specified without a value, sets to 1.')
    family = parser.add_mutually_exclusive_group()
    family.add_argument('-4', dest='family', action='store_const', const=socket.AF_INET,
                        help='Favor IPv4 when connecting to servers.')
    family.add_argument('-6', dest='family', action='store_const', const=socket.AF_INET6,
                        help='Favor IPv6 when connecting to servers. '
                             'With neither -4 nor -6, use the system address order.')
    args = parser.parse_args(argv)

    if len(set(args.user)) != len(args.user):
        parser.error('each --user must be different')
    # Names are used in file names
    if not all(re.fullmatch(r'[^/\0]+', u) for u in args.user):
        parser.error('invalid --user name')
    return args


def main(argv=None):
    """Returns the exit status."""
    args = parse_args(argv)
    report.set_level(args.debug)
    if args.family:
        network.favor_address_family(args.family)
    if not args.debug:
        # Don't report retries. A final failure is still an exception.
        logging.getLogger('googleapiclient.http').setLevel(logging.ERROR)

    try:
        with sync_lock():
            accounts = [load_account(user, args.dry_run) for user in args.user]
            ok = synchronize(accounts, args.private, args.adding_new_account,
                             args.allow_deletes, args.dry_run)
    except (SyncError, HttpError, GoogleAuthError, OSError) as e:
        if args.debug > 1:
            raise
        sys.stdout.flush()
        print('contacts-sync: {0}'.format(e), file=sys.stderr)
        return 1
    return 0 if ok else 1
