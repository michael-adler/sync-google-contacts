"""Address selection, retries and rate limits."""

import random
import socket
import time

from googleapiclient.errors import HttpError

from . import report

# Retries after a transient failure, with exponential backoff
NUM_RETRIES = 3
# Seconds before each write. Google rejects high request rates.
WRITE_INTERVAL = 1
# Seconds to wait when the rate limit is reached, doubled on each retry
RATE_LIMIT_DELAY = 15


def favor_address_family(family):
    """Make socket.getaddrinfo() return addresses of one family first.

    httplib2 gives up when a connection times out instead of trying the next
    address, so one bad IPv6 route is fatal even when IPv4 works.
    """
    system_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(*args, **kwargs):
        return sorted(system_getaddrinfo(*args, **kwargs),
                      key=lambda info: info[0] != family)

    socket.getaddrinfo = getaddrinfo


def retry(func, transient):
    """Call func, retrying with backoff after exceptions of type transient."""
    for attempt in range(NUM_RETRIES + 1):
        try:
            return func()
        except transient as e:
            if attempt == NUM_RETRIES:
                raise
            report.debug('Retrying after: {0}'.format(e))
            time.sleep(random.random() * 2 ** (attempt + 1))


def execute_read(request):
    return request.execute(num_retries=NUM_RETRIES)


def execute_write(request, is_create=False):
    """Execute a request that changes server state, limiting the rate.

    When only the response to a create is lost, a retry would add a duplicate.
    Creation is retried only when rejected by the rate limit.
    """
    for attempt in range(NUM_RETRIES + 1):
        time.sleep(WRITE_INTERVAL)
        try:
            return request.execute(num_retries=0 if is_create else NUM_RETRIES)
        except HttpError as e:
            if e.resp.status != 429 or attempt == NUM_RETRIES:
                raise
            delay = RATE_LIMIT_DELAY * 2 ** attempt
            report.debug('Rate limit exceeded. Retrying in {0} seconds.'.format(delay))
            time.sleep(delay)
