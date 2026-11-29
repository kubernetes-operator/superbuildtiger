"""Principal and access-policy interfaces.

Sprint 01 has NO authentication provider. The HTTP server is therefore restricted to
loopback and uses one explicit development principal. A client-supplied customer_id or
simulation header is never treated as authentication; all customer checks are done on
the server against `principal_grants`. Tests inject fake principals explicitly.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol


@dataclass(frozen=True)
class Principal:
    id: str
    tenant_id: str = "dev"
    can_create_customers: bool = False
    authenticated_by: str = "none"


DEV_LOCAL_PRINCIPAL = Principal(
    id="dev-local",
    tenant_id="dev",
    can_create_customers=True,
    authenticated_by="loopback-only-development",
)


class PrincipalProvider(Protocol):
    def __call__(self, headers) -> Principal | None: ...


def dev_local_provider(headers) -> Principal:
    """Single development tenant. Valid only because the server binds to loopback."""
    return DEV_LOCAL_PRINCIPAL


class AccessDenied(Exception):
    """Raised when a principal may not see/act on a customer-scoped resource."""


ProviderFn = Callable[[object], "Principal | None"]
