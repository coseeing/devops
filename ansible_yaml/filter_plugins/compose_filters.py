"""Filters used by common/post-common.yml."""

from __future__ import annotations

import re
from typing import Iterable, Optional

# user:password@ in any URL (DSNs, SMTP URIs).
_URL_CREDENTIALS = re.compile(r"(?P<head>[A-Za-z][A-Za-z0-9+.-]*://[^:/@\s]+:)[^@\s]+@")
# Shorter values would also mask ordinary words in the logs.
MIN_SECRET_LENGTH = 6


def redact_secrets(text: Optional[str], values: Optional[Iterable[object]] = None) -> str:
    """Mask URL credentials and every known secret value in diagnostic output."""
    text = "" if text is None else str(text)
    text = _URL_CREDENTIALS.sub(r"\g<head>***@", text)
    secrets = {str(value) for value in values or [] if value and len(str(value)) >= MIN_SECRET_LENGTH}
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


class FilterModule:
    def filters(self):
        return {"redact_secrets": redact_secrets}
