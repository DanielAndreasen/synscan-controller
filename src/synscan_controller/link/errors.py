"""Link-layer errors for synscan-controller."""

from __future__ import annotations


class LinkError(Exception):
    """Base class for all link-layer errors."""


class LinkUnreachable(LinkError):
    """The mount (WiFi adapter) could not be reached at all."""


class LinkTimeout(LinkError):
    """The mount did not answer a command within the timeout."""


class NotConnectedError(LinkError):
    """A command was issued while no link to the mount was open."""


class MountError(LinkError):
    """The mount answered with an error reply (``!code#``)."""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"mount error !{code:X}: {message}")
