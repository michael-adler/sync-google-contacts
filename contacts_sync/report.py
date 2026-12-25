"""Messages to the user. Actions go to stdout and problems to stderr."""

import sys

_level = 0


def set_level(level):
    global _level
    _level = level


def info(msg):
    print(msg, flush=True)


def debug(msg, level=1):
    if _level >= level:
        print(msg, flush=True)


def warn(msg):
    # Keep the order of messages when both streams go to one file
    sys.stdout.flush()
    print('Warning: ' + msg, file=sys.stderr, flush=True)
