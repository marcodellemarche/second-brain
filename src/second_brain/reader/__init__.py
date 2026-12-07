"""The reader: a small service that downloads one link or reads one document and returns its text.

It runs in a container of its own, with no secret, no vault and no volume, because what it parses
is hostile by default. brain_tools is the only service that can reach it. Only the standard
library and the PDF parser are imported here, so the reader image stays small.
"""

from __future__ import annotations


class ReaderError(Exception):
    """A refused or failed read. `code` is stable and machine-readable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message

    def as_dict(self) -> dict[str, object]:
        return {"ok": False, "code": self.code, "message": self.message}


MAX_BYTES = 15 * 1024 * 1024
MAX_CHARS = 200_000
