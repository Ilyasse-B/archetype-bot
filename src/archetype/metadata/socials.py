"""
socials found on token metadata.

the old reject for missing twitter / telegram / website is gone.
a coin with none of those can still reach the later filters and the agent.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from archetype.metadata.models import TokenMetadata


@dataclass
class SocialsGateResult:
    """which social slots were filled. always passes now."""

    passed: bool
    reasons: list[str] = field(default_factory=list)
    socials_present: list[str] = field(default_factory=list)


def apply_socials_gate(meta: TokenMetadata) -> SocialsGateResult:
    """
    record twitter / telegram / website when present.

    missing socials no longer reject. incomplete metadata no longer rejects either.
    """
    return SocialsGateResult(
        passed=True,
        socials_present=meta.socials_present(),
    )
