"""Exceptions shared by all modules."""


class SyncError(Exception):
    """Synchronization can't continue. The message is shown to the user."""


class ContactChanged(Exception):
    """A contact changed on the server after it was loaded."""


class ContactRejected(Exception):
    """The server refused a request that affects only one contact."""
