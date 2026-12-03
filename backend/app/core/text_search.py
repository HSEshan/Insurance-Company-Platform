"""Helpers for building LIKE/ILIKE patterns from user input."""

from __future__ import annotations

# Passed explicitly as ``escape=`` so the pattern does not rely on the
# database's default LIKE escape character.
LIKE_ESCAPE = "\\"


def escape_like(value: str, escape: str = LIKE_ESCAPE) -> str:
    """Escape LIKE wildcards so user input only ever matches literally.

    ``%`` and ``_`` would otherwise act as wildcards, and a stray escape
    character would swallow the character after it.
    """
    return (
        value.replace(escape, escape * 2)
        .replace("%", f"{escape}%")
        .replace("_", f"{escape}_")
    )
