import re
from typing import Literal

from ..config import DOMAIN, SafetyConfig

Purpose = Literal["confirmation", "clarification", "alternatives"]


def draft_reason(config: SafetyConfig, recipient: str, purpose: Purpose, verified: bool) -> str | None:
    if purpose not in ("confirmation", "clarification", "alternatives"):
        raise ValueError("Unknown reply purpose")
    if config.send_mode == "draft":
        return "Draft-only mode"
    # The sandbox has exactly one recipient, bound to the thread's original sender.
    address = re.fullmatch(r"[\w.!#$%&'*+/=?^_{}|~-]+@([a-zA-Z0-9.-]+)", recipient, re.ASCII)
    domain = address[1].lower() if address else ""
    if not DOMAIN.fullmatch(domain) or not any(
        domain == item or domain.endswith("." + item) for item in config.send_allowlist
    ):
        return "Recipient outside the allowlist"
    if purpose == "confirmation" and not verified:
        return "No verified hold for this thread and booking key"
    return None
