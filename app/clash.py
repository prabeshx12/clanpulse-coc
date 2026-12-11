"""Clash of Clans conventions: tag format and role names. No API calls here."""
import re

# CoC tags only ever use these characters (no O, no 1, no letters like A or B).
TAG_PATTERN = re.compile(r"^#[0289PYLQGRJCUV]+$")

# What the game shows for each API role name.
ROLE_LABELS = {"leader": "Leader", "coLeader": "Co-Leader", "admin": "Elder", "member": "Member"}


def normalize_tag(tag: str) -> str:
    """Clean up a tag typed by a person: add '#', uppercase, and O -> 0.

    People often type the letter O, but tags only contain the digit 0.
    """
    tag = tag.strip().upper().replace("O", "0")
    return tag if tag.startswith("#") else f"#{tag}"


def role_label(role: str | None) -> str | None:
    """API role name -> in-game label, e.g. "admin" -> "Elder"."""
    return ROLE_LABELS.get(role, role) if role else None
