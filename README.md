# sync-google-contacts

Synchronize contacts across a set of GMail accounts. The accounts may be normal
GMail accounts or in Google Apps. The script is tested for synchronizing two
users and only marginally tested for three or more.

Unlike most shared group synchronizers, this script synchronizes all group names
and then all contacts except for contacts in groups named `--private` on the
command line.

> **If you read nothing else:** Take care on the first run. Contacts that are in
> several accounts are merged only when the script can tell that they are the
> same person. Otherwise, each copy is replicated to every account. Use
> `--dry-run --debug` first to see what will change, and see
> [Duplicates](#duplicates) and [Adding a new account](#adding-a-new-account)
> below.

## Installation

The `contacts-sync` Python script uses the Google People API. It may either be
installed with pip or run directly from a copy of the repository. Both methods
use the same files in `~/.google/`, so it is safe to switch between them.

Before the first run, follow the steps in
[Setting up Google access](#setting-up-google-access).

### Installing with pip

From the top of the repository, install in a virtual environment:

```sh
python3 -m venv <venv-path>
<venv-path>/bin/pip install .
```

### Running without installing

The Google packages `google-api-python-client` and `google-auth-oauthlib` must
be installed in the Python environment that will run the script:

```sh
python3 -m pip install google-api-python-client google-auth-oauthlib
```

Run the script from the top of the repository:

```sh
./contacts-sync --user <name1> --user <name2>
```

The script needs the `contacts_sync` directory beside it. To run it from
elsewhere, use its full path or make a symbolic link to it. Changes to the
repository take effect immediately.

### Running the tests

Run this at the top of the repository. The Google packages must be installed.

```sh
python3 -m unittest
```

## Usage

Name each account with a `--user` switch. The name is only a label. The first
time a name is used, the script asks you to log in to the corresponding Google
account and then saves an access token in `~/.google/authdata/`. Each name must
be logged in to a different account. The script stops if two are the same.

Only one copy of the script may run at a time. A second one exits without
synchronizing.

Use `--help` to list all switches.

## Setting up Google access

Google requires contacts-sync to identify itself with an OAuth client, which
you create once. The client identifies the script, not the accounts with
contacts.

### 1. Create the client

Sign in to <https://console.cloud.google.com> with any one of your Google
accounts, then:

1. Create a project. Any name will do. Keep it selected in the steps below.
2. Search for **Google People API**, open it and click **Enable**.
3. Open the menu, then **Google Auth platform > Branding**, and click **Get
   Started**. Enter any app name, such as contacts-sync, and your email address.
   For the audience, choose **External**. (Internal works only if all of the
   accounts are in the same Google Workspace organization. Personal works with
   only one account.) Enter a contact email address, agree to the user data
   policy and click **Create**.
4. Open **Google Auth platform > Audience** and click **Publish app**, so that
   the status is "In production". Don't skip this. While the status is
   "Testing", only listed test users can log in and every login expires after 7
   days. There is no need to submit the app for verification.
5. Open **Google Auth platform > Clients** and click **Create Client**. Choose
   the application type **Desktop app** and click **Create**.
6. Download the JSON file right away. Google does not let you download the full
   client secret again later.

### 2. Install the client file

On the machine that will run contacts-sync:

```sh
mkdir -p -m 700 ~/.google/authdata
mv <downloaded-file>.json ~/.google/authdata/client_secret.json
chmod 600 ~/.google/authdata/client_secret.json
```

### 3. Connect a remote browser, if needed

If your web browser is on a different machine from contacts-sync, connect them
before logging in. Run this on the machine with the browser and leave it open
until you have logged in to every account:

```sh
ssh -L 8765:127.0.0.1:8765 <machine-running-contacts-sync>
```

### 4. Log in

Run contacts-sync from a terminal. Adding `--dry-run` lets you log in and see
what would change without modifying any contacts. With `--debug`, the contents
of changed fields are also shown:

```sh
contacts-sync --user <name1> --user <name2> --dry-run --debug
```

For each new name, the script prints "Need new token for \<name\>" and a web
address. Open the address in your browser and:

1. Choose the Google account that belongs to that name.
2. Google warns that it hasn't verified the app. This is expected, since the app
   is your own. Click **Advanced**, then the link to go to the app.
3. Allow access to your contacts. The browser then reports that authentication
   is complete and the script continues.

Logins are saved, so later runs don't ask again and may run unattended, such
as from cron.

### If something goes wrong

- **The script asks you to log in again:** The saved login expired or was
  revoked. Google ends logins that are unused for six months. If it happens
  every week, the app is still in "Testing". Publish it, as described in
  [Create the client](#1-create-the-client), and log in again.
- **Google reports that the OAuth client was deleted:** Google deletes clients
  that are inactive for six months. Restore it in the Google console or repeat
  steps 1 and 2 to create another, then log in again.
- **"User \<name\> must log in":** A login is needed but the script was run
  unattended. Run it once from a terminal.
- **You logged in to the wrong account:** Delete
  `~/.google/authdata/contacts-credentials-<name>.json` and run the script
  again. If contacts were already synchronized without `--dry-run`, first delete
  `~/.google/contacts-sync-state-<name>.json` too. Otherwise, contacts missing
  from the correct account appear to have been deleted. Do not use
  `--allow-deletes`, which could delete them from the other accounts. Contacts
  already copied to or from the wrong account must be removed by hand.
- **The browser can't connect to 127.0.0.1 after you allow access:** The `ssh`
  command in [step 3](#3-connect-a-remote-browser-if-needed) isn't running on
  the machine with the browser.
- **Port 8765 is already in use:** Choose another by setting the environment
  variable `GOOGLE_OAUTH_LOCAL_PORT` when running contacts-sync. Use the same
  number in both places in the `ssh` command.

## The algorithm

Groups are added and renamed first, followed by all contacts. Groups are deleted
last.

### Groups

- When first seen, groups are tagged with a unique identifier (UID).
- Equivalent groups in each user's account have the same UID.
- For new groups without a UID, look for a group of the same name in one of the
  other user's accounts.
- If a group has been renamed by a user, propagate the name change to all groups
  sharing the UID.
- If a group is deleted in one account it is deleted in all accounts, unless it
  was also renamed in another. In that case it is added back, along with its
  contacts from the other account. When a group is deleted, contacts in the
  group are kept. Those that would be in no group are added to myContacts.
  Another group may be given the deleted group's name.
- If a private group is deleted in one account, the script stops without
  synchronizing anything. The contacts that were in the group are no longer
  marked private and would be copied to the other accounts. To continue, create
  the group again and put the private contacts back in it.

### Contacts

Newly seen contacts are tagged with a unique identifier (UID) and replicated
across all accounts unless:

- they are not in any group or
- they are blank or
- they are in a private group.

#### Duplicates

Contacts newly added to several accounts are given a shared UID and merged only
if they have the same name and share a phone number or email address. If their
notes differ, the notes are joined. The script does not merge them if the match
is unclear, such as when an account has two such contacts. It reports unmerged contacts with the same name as possible
duplicates. Each of them is replicated everywhere. If you then use the Google
tools to merge contacts in one account, the next synchronization will replicate
the merge everywhere. The `--adding-new-account` switch, described next, also
matches contacts by name alone.

#### Adding a new account

Avoid duplicates when adding a new account with the `--adding-new-account`
switch, which attempts to find equivalent names and assign existing UIDs to
them. Private contacts are never matched. The switch takes an optional mode,
which controls what happens when the data in matching contacts differ:

- `merge`: Combine the data in all accounts. This is the default. For names,
  birthdays, genders and notes, the version that was already synchronized is
  kept. When both have photos, both are left alone.
- `overwrite`: Replace the contact in the new account, including its photo, with
  the version that was already synchronized.

Contacts that were not already synchronized in any account are merged in either
mode. Differing notes are joined, with the newest first.

Without the switch, the script stops if more than 5 contacts in an account that
was not previously synchronized would be duplicated.

#### Changes to synchronized contacts

- Once tagged with a UID, contacts are linked by UID and not by name. Renaming a
  contact in one account will replicate properly to other users.
- All fields that Google allows to be both read and written are synchronized,
  including photos. Only modified fields are updated.
- Modifications are detected by comparing contacts with their contents after the
  last synchronization. When a contact is modified in several accounts, changes
  to different fields are all kept. Changes to the same list, such as phone
  numbers, are combined. For names, birthdays, genders, notes and photos, the
  version in the most recently modified contact is kept.
- Contacts edited on Apple devices may have both lines of a street address in the
  first line's field. When a new or changed contact has exactly two lines and
  the second line's field is blank, the second line is moved to its own field
  in all accounts, including the one that was edited.
- Photos that already differed when first seen are left alone until one of them
  is changed or removed. That change is then replicated.
- If a contact was replicated and has been newly added to a private group,
  replicated copies in other user's accounts are deleted. Copies that are also
  in a private group are kept. So are copies that were changed since the last
  synchronization, with a warning. They are no longer synchronized and the
  private contact is not modified. If the contact stops being private, the
  copies are combined.
- If a replicated contact is deleted in one account it is deleted in all
  accounts, unless it was also modified in another. In that case it is added
  back.
- If an account is missing all of its replicated contacts, or more than half of
  them and more than 20, the script stops without synchronizing any contacts.
  This guards against a failure to load contacts or a login to the wrong
  account. If the contacts really were deleted, use the `--allow-deletes` switch
  to delete them in all accounts.
- If a replicated contact is removed from all groups or becomes blank in one
  account, that copy is no longer synchronized. Copies in other accounts are
  kept, even if it is then deleted. If it returns to a group or is no longer
  blank, the copies are combined.

## Files

The script writes these files in `~/.google/`, readable only by the current user:

- `authdata/contacts-credentials-<user>.json` holds each user's access token.
- `contacts-sync-state-<user>.json` holds the contents of each account's shared
  contacts after the last synchronization. If it is lost, contacts remain linked
  by UID and differing copies are combined.
- `contacts-sync-journal.jsonl` holds the previous version of every contact that
  was updated or deleted, one JSON object per line, for recovering from
  mistakes. Only the web address of a photo is saved. The file moves to
  `contacts-sync-journal.jsonl.old` when it grows large.
