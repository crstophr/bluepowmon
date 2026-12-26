"""What a client may ask of the running service, independent of the protocol."""
from __future__ import annotations


class ApiError(Exception):
    """A request that cannot be carried out. The message is meant for the client."""
