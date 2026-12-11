"""Outbound port: domain guardrail for turns with images (#327, SPEC-05 Req. 3 and 9, SPEC-23 Req. 5 and 6).

Provider-neutral: no SDK imports here. Errors reuse the LLMError family so callers can fail open uniformly.
"""
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from src.modules.mod_chat.ports.llm_provider_port import ImagePart


@dataclass(frozen=True)
class DomainVerdict:
    """Whether the customer request (text plus images) belongs to the sports store domain."""

    in_domain: bool
    category: str = ""  # short machine-friendly label, for logs only
    reason: str = ""  # short free-text justification, for logs only


class DomainClassifier(Protocol):
    async def classify(self, text: str, images: Sequence[ImagePart]) -> DomainVerdict:
        """Raises LLMTimeoutError or LLMUnavailableError (including unusable output); callers fail open."""
        ...
