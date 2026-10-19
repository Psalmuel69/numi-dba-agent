"""Identity provider selection (`IDENTITY_PROVIDER`).

The analogue of `execution.credentials.provider.build_credential_provider`,
and it exists for the same reason: *which* implementation a deployment runs
is a configuration decision, made in exactly one place, so no service ever
grows its own `if settings.identity_provider == ...` ladder. Every call
site — the Gateway's `GatewayState`, the Channels app — constructs its
provider through this function and is otherwise written purely against the
`IdentityProvider` interface.

Lives in its own module rather than in `provider.py` so that importing the
interface never drags in the OIDC implementation and its transitive HTTP
machinery.
"""

from __future__ import annotations

from numi.common.config import Settings
from numi.common.identity.provider import FileIdentityProvider, IdentityProvider
from numi.common.models.failures import FailureCode, NumiError


def build_identity_provider(settings: Settings) -> IdentityProvider:
    """`file`: the people in the identity file's `directory`. `oidc`: the
    real `OIDCIdentityProvider`, rejected here, at startup, if `OIDC_ISSUER`
    is unset — a provider that could never resolve anyone would otherwise
    fail closed on every request instead, which is safe but diagnosable only
    from request logs."""
    if settings.identity_provider == "oidc":
        # Imported here, not at module scope, so `file` deployments never
        # load the OIDC implementation at all.
        from numi.common.identity.oidc_provider import OIDCIdentityProvider

        if not settings.oidc_issuer:
            raise NumiError(
                FailureCode.DEPENDENCY_UNAVAILABLE,
                "IDENTITY_PROVIDER=oidc but OIDC_ISSUER is not set. Refusing to start "
                "with an identity provider that could never resolve anyone.",
            )
        return OIDCIdentityProvider(
            issuer=settings.oidc_issuer,
            client_id=settings.oidc_client_id,
            client_secret=settings.oidc_client_secret,
            identity_config_path=settings.identity_config_path,
        )
    return FileIdentityProvider(settings.identity_config_path)
