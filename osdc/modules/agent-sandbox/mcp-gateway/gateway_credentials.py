"""How the gateway gets each service's credential, shared by the gateway and the services'
credential modules (github_app.py), so both raise and catch the same exceptions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from gateway_registry import ServiceGrant


class Refused(Exception):
    """The service's credential cannot be had for this grant (GitHub refused the token)."""


class NotConfigured(Exception):
    """The service's credential is not installed on this cluster."""


class Credentials(Protocol):
    def prepare(self, task_id: str, grant: ServiceGrant) -> None:
        """Make sure a credential can be had for the grant; Refused or NotConfigured if not."""

    def header(self, grant: ServiceGrant) -> str:
        """The Authorization value for one call under the grant."""
