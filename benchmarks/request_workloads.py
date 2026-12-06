"""Offline request-scaling workloads; input construction is outside timing.

The public route workload keeps SDK and requests preparation intact and
replaces only Session.send. No socket, provider, or real credential is used.
"""

from contextlib import contextmanager
from functools import partial

import requests

from route4me import Route4Me
from route4me._params import nested_query
from route4me.utils import clean_dict


DUMMY_KEY = "1" * 32
ROUTE_ID = "C0FFEE00C0FFEE00C0FFEE00C0FFEE00"


class InMemorySession(requests.Session):
    """Prepare real requests, then return a fixed response without transport.

    Retain only the latest request, not an ever-growing mock call history.
    The fixed response avoids measuring response size alongside request size.
    """

    def __init__(self):
        super().__init__()
        self.trust_env = False
        self.last_request = None
        self.last_send_options = None
        self.send_count = 0
        self.closed = False

    def send(self, request, **kwargs):
        if self.closed:
            raise RuntimeError("The offline session is closed")
        self.last_request = request
        self.last_send_options = kwargs
        self.send_count += 1
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = "application/json"
        response.encoding = "utf-8"
        response._content = b'{"ok":true}'
        return response

    def close(self):
        self.closed = True
        super().close()


def _inputs(size):
    """Build fixed-depth fixtures with ordering, duplicates and empty values."""
    cleanup = {
        "rows": [
            {
                "id": index % 4,
                "zero": 0,
                "coordinate": 0.0,
                "enabled": False,
                "unset": None,
                "empty": "",
                "empty_list": [],
                "empty_dict": {},
                "tags": ["", "same", "same", None],
                "windows": [[0, 3600]],
            }
            for index in range(size)
        ]
    }
    # A plain list must be checked for containers, copied, and later encoded.
    # Duplicates are intentional: replacing it with a set is not equivalent.
    query = {"ids": [index % 4 for index in range(size)]}
    mixed = {"ids": [index % 4 for index in range(size)]}
    if size:
        # Put the container last, making the initial container search visit
        # every item before the indexed flattening traversal begins.
        mixed["ids"][-1] = {"active": False, "tags": ["", "same", "same"]}
    payload = {
        "addresses": [
            {
                "address": "Synthetic stop " + str(index % 4),
                "lat": 0.0,
                "lng": 0.0,
                "sequence_no": index,
                "is_depot": False,
            }
            for index in range(size)
        ]
    }
    return cleanup, query, mixed, payload


@contextmanager
def make_workloads(size):
    """Yield named zero-argument callables over reusable inputs of ``size``.

    Names are ``clean_dict``, ``nested_query``, ``nested_query_mixed`` and
    ``route_update``. Size is a nonnegative integer record/list-element count,
    not an exact count of recursive nodes or serialized bytes. The route
    workload returns ``{"ok": True}``; the other workloads return their
    transformed input. Callers must not mutate returned values.

    Client construction and cleanup are outside the callable timing window.
    The client is closed even if the caller raises inside the context.
    """
    if isinstance(size, bool) or not isinstance(size, int):
        raise TypeError("size must be an integer")
    if size < 0:
        raise ValueError("size must be nonnegative")
    cleanup, query, mixed, payload = _inputs(size)
    session = InMemorySession()
    client = Route4Me(
        DUMMY_KEY,
        session=session,
        use_session=True,
        retry_count=0,
        enable_circuit_breaker=False,
        timeout=(6.05, 30.0),
    )
    try:
        yield {
            "clean_dict": partial(clean_dict, cleanup),
            "nested_query": partial(nested_query, query),
            "nested_query_mixed": partial(nested_query, mixed),
            "route_update": partial(
                client.route.update_route,
                payload,
                ROUTE_ID,
                reoptimize=False,
                remaining=0,
            ),
        }
    finally:
        client.close()
