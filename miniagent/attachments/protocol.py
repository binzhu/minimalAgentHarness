"""What an attachment format is, in one place.

A format used to be a branch in `sniff()` plus a branch in `describe()` plus a
line in a MIME table — the same fact, written four times, only one copy of which
the browser could see. Here it is data:

* `Format` says what bytes it claims (`detect`), what to call the kind and the
  labels a person reads, which extensions belong to it, and how to load the
  stored file into a `Media`.
* `Media` is one stored file, as its format sees it. It knows how to describe
  itself on an attachment chip (`summary`), what reading modes it offers, what
  transcript part it becomes, and how to expand into the wire parts the model
  receives.

Everything that is not format-specific — writing bytes under an id, the page
cache, the `/file/<id>` route — lives in the store and never asks what kind of
file it is holding. Adding zip, or a `.odt` reader, or a text-only handler is
one new module in `formats/`; nothing below this line changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class AttachmentError(ValueError):
    """The bytes are not something this server is willing to store.

    One exception for images and documents alike: the caller has one message to
    show the person who attached the file, and no reason to care which half
    refused it.
    """


class Media:
    """One stored attachment. Subclasses are the only format-aware code."""

    kind: str = ""  # the extension the bytes are stored under
    mime: str = ""

    def __init__(self, name: str = "") -> None:
        self.name = name

    def summary(self) -> str:
        """One line for the attachment chip: "4 pages · text"."""
        return ""

    def modes(self) -> tuple[str, ...]:
        """Reading modes this attachment understands; empty when none apply."""
        return ()

    def upload(self, attachment_id: str) -> dict:
        """The `attachment` object `/upload` answers with."""
        raise NotImplementedError

    def transcript_part(self, attachment_id: str,
                        mode: str = "auto") -> dict | None:
        """The reference the transcript keeps — ids, never bytes."""
        raise NotImplementedError

    def wire_parts(self, attachment_id: str, part: dict) -> list[dict]:
        """The text/image parts the provider actually receives."""
        raise NotImplementedError


@dataclass(frozen=True)
class Format:
    """One readable file kind: how to recognise it and how to load it."""

    category: str  # "image" | "document"
    kind: str  # storage extension, e.g. "docx"
    mime: str
    label: str  # what a person calls it: "PDF", "Word", "PNG"
    extensions: tuple[str, ...]
    detect: Callable[[bytes], bool]
    load: Callable[[Path, str], Media]
    modes: tuple[str, ...] = ()

    def capability(self) -> dict:
        """This format as the browser needs it: no Python, just facts."""
        return {
            "kind": self.kind,
            "mime": self.mime,
            "label": self.label,
            "extensions": list(self.extensions),
            "modes": list(self.modes),
        }
