"""
errors the cloud chat raises when the model could not answer.

the graph treats these as a system skip, not as the agent choosing reject.
"""

from __future__ import annotations


class CloudError(Exception):
    """base for cloud call failures."""


class CloudUnavailable(CloudError):
    """
    the cloud could not produce a reply after the allowed tries.

    exhausted means every rotation model is out of free quota (or disabled).
    fatal means the key or the account cannot be used at all.
    """

    def __init__(
        self,
        message: str,
        *,
        exhausted: bool = False,
        fatal: bool = False,
        moderation: bool = False,
    ) -> None:
        super().__init__(message)
        self.exhausted = exhausted
        self.fatal = fatal
        self.moderation = moderation
