"""The full transcript on disk: numbered segments written when compaction runs.

Compaction replaces the messages it drops with a summary. That is the point of
it, and it is also the moment the raw transcript would be lost for good. This
module keeps it.

The trigger is compaction, not a clock. Every time `Compactor.compact()`
succeeds, the messages it is about to drop become one numbered segment, the
summary is written beside it, and one line is appended to an index. `reset()`
does *not* write here: it clears the working conversation only, and these
sealed segments — the record — survive it untouched.

Layout, one directory per conversation:

    users/<owner>/memory/<chat id>/
      archive/0001.jsonl      # the messages compaction 1 dropped
      archive/0002.jsonl
      summaries/0001.md       # the summary as of compaction 1
      index.jsonl             # one line per segment
    users/<owner>/transcripts/<chat id>.json  # the live window

The design note calls the last file `live.json`; it is the transcript file the
server already writes. It holds the newest sealed segment plus the live window
(no system prompt and no summary), so `archive/` plus that file is the whole
conversation. The newest segment is in both, on purpose: the file alone is
enough to open a chat, and a reload never reads the archive for its first page.

A segment is JSONL: a header line describing the file, then one message per
line exactly as the transcript holds it. JSONL so `grep` works on it.

Three properties this keeps:

* **A segment boundary is a turn boundary.** Compaction already cuts forward
  to a `user` message, so this module never has to decide where a turn ends.
* **A segment is written before the messages are dropped.** If the write
  fails, `compact()` raises and the transcript is untouched, so the archive can
  never be missing a stretch the live window no longer has.
* **Nothing is ever deleted.** Files are append-only once written, and the next
  sequence number is derived from the folder, so there is no state file to lose
  and no catch-up logic for a process that was not running.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# `0001.jsonl` or `0001.p2.jsonl`. The sequence is a handle, not a key: the
# dates live in the header and the index.
_SEGMENT = re.compile(r"^(\d{4})(?:\.p(\d+))?\.jsonl$")

# `0001.md` — a summary file, numbered to match the segment it was sealed with.
_SUMMARY_FILE = re.compile(r"^(\d{4})\.md$")


class Archive:
    """One conversation's archived segments, summaries and index.

    `max_bytes` is the point at which a segment is split into parts. The design
    picks ~1.5x the context window, so a normal segment (written at 80% of the
    window) never splits; only a turn carrying a huge tool result does.
    """

    def __init__(self, root: Path | str, max_bytes: int = 0) -> None:
        self.root = Path(root)
        self.archive_dir = self.root / "archive"
        self.summaries_dir = self.root / "summaries"
        self.index_path = self.root / "index.jsonl"
        self.max_bytes = max(0, int(max_bytes))
        # Reentrant because the write path asks for the next sequence number,
        # and that is a public method with the same lock.
        self._lock = threading.RLock()

    # -- writing ------------------------------------------------------------ #

    def write_segment(self, messages: list[dict],
                      summary: str | None = None) -> dict | None:
        """Write one segment, its summary and its index line.

        Returns the index line, or `None` when there is nothing to write — an
        empty list, or the same tail this segment already ends on. `compact()`
        calls this before it touches the transcript, so a failure here leaves
        the conversation exactly as it was.
        """
        messages = [message for message in messages if isinstance(message, dict)]
        if not messages:
            return None
        with self._lock:
            # Crash guard: if the newest segment already ends on the last
            # dropped message, this compaction's segment is on disk and only
            # the transcript write was lost. Writing it again would duplicate
            # the conversation instead of recovering it.
            if self._already_written(messages):
                return None
            seq = self.next_seq()
            summary_rel = self._write_summary(seq, summary)
            parts = self._write_parts(seq, messages)
            entry: dict[str, Any] = {
                "seq": seq,
                "from": _iso(_time_of(messages[0])),
                "to": _iso(_time_of(messages[-1])),
                "messages": len(messages),
                "bytes": sum(part["bytes"] for part in parts),
                "summary": summary_rel,
            }
            if summary_rel is not None:
                # Self-describing summary coverage. This file summarises only
                # the chunk sealed with it (incremental, latest-only), not
                # everything before it. Recorded so a future switch to
                # cumulative summaries can tell the two policies apart from
                # the data alone, without archaeology.
                entry["summary_mode"] = "incremental"
            if len(parts) > 1:
                # A rare fallback, not part of the naming scheme: the segment
                # is one block of conversation, stored in pieces because one
                # file would be too big to read comfortably.
                entry["parts"] = [part["path"] for part in parts]
            self._append_index(entry)
            return entry

    def next_seq(self) -> int:
        """The next segment number, derived from the folder."""
        with self._lock:
            return self._next_seq()

    # -- reading ------------------------------------------------------------ #

    def history(self, before: int | None = None, limit: int = 3) -> list[dict]:
        """Whole segments, newest first, for the page's scroll-back.

        `before` is the cursor: the lowest sequence number the page already
        holds. Contiguous numbers are what make the cursor just the number, and
        an empty answer means there is nothing older.
        """
        with self._lock:
            seqs = self._seqs()
            if before is not None:
                seqs = [seq for seq in seqs if seq < before]
            if limit > 0:
                seqs = seqs[-limit:]
            pages = [self._load(seq) for seq in reversed(seqs)]
        return [page for page in pages if page is not None]

    def seqs(self) -> list[int]:
        """Every segment number that exists, oldest first."""
        with self._lock:
            return self._seqs()

    def segment(self, seq: int) -> list[dict]:
        """The messages of one sealed segment, oldest first (empty if absent)."""
        with self._lock:
            page = self._load(seq)
        return list(page["messages"]) if page else []

    def has_before(self, seq: int) -> bool:
        """Is there a segment older than `seq`?"""
        with self._lock:
            return any(number < seq for number in self._seqs())

    def last_seq(self) -> int:
        with self._lock:
            seqs = self._seqs()
        return seqs[-1] if seqs else 0

    def messages(self) -> list[dict]:
        """Every sealed message, oldest first.

        Used once: to put the head back on a version-1 transcript file, which
        held only the active window. New files carry the newest segment and the
        window, so this is not on a normal load path.
        """
        with self._lock:
            out: list[dict] = []
            for seq in self._seqs():
                page = self._load(seq)
                if page:
                    out.extend(page["messages"])
            return out

    def latest_summary(self) -> str | None:
        """The newest summary file's text, or `None` when there is none.

        The context rebuild reads this to put the latest summary on the wire:
        the transcript never carries a summary, so the file is the only copy
        the model sees. Summary files are `summaries/NNNN.md` numbered by
        compaction, so the newest is the highest number present.
        """
        with self._lock:
            try:
                names = [path.name for path in self.summaries_dir.iterdir()]
            except OSError:
                return None
            seqs = [int(match.group(1))
                    for name in names
                    if (match := _SUMMARY_FILE.match(name))]
            if not seqs:
                return None
            try:
                text = (self.summaries_dir / f"{max(seqs):04d}.md"
                        ).read_text(encoding="utf-8").strip()
            except OSError:
                return None
            return text or None

    def attachment_ids(self) -> list[str]:
        """Every attachment id any sealed segment refers to.

        Upload retention uses this so an image or document that only an
        archived message points at is not garbage-collected at the next start.
        Reads each segment line by line and keeps only the ids — the bytes of
        the messages themselves are not needed here.
        """
        ids: list[str] = []
        with self._lock:
            for seq in self._seqs():
                for path in self._parts(seq):
                    try:
                        lines = path.read_text(encoding="utf-8").splitlines()
                    except OSError:
                        continue
                    for line in lines:
                        record = _parse(line)
                        if record is None or record.get("kind") == "segment":
                            continue
                        ids.extend(_attachment_ids_in(record))
        return ids

    # -- internals ---------------------------------------------------------- #

    def _seqs(self) -> list[int]:
        try:
            names = [path.name for path in self.archive_dir.iterdir()]
        except OSError:
            return []
        found: set[int] = set()
        for name in names:
            match = _SEGMENT.match(name)
            if match:
                found.add(int(match.group(1)))
        return sorted(found)

    def _next_seq(self) -> int:
        seqs = self._seqs()
        return (seqs[-1] + 1) if seqs else 1

    def _parts(self, seq: int) -> list[Path]:
        try:
            entries = list(self.archive_dir.iterdir())
        except OSError:
            return []
        parts = [path for path in entries
                 if (match := _SEGMENT.match(path.name))
                 and int(match.group(1)) == seq]
        return sorted(parts)

    def _last_record(self) -> dict | None:
        """The final message of the newest segment, or nothing."""
        seqs = self._seqs()
        if not seqs:
            return None
        for path in reversed(self._parts(seqs[-1])):
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                record = _parse(line)
                if record is not None and record.get("kind") != "segment":
                    return record
        return None

    def _already_written(self, messages: list[dict]) -> bool:
        """Does the newest segment already end on this message?

        One comparison against the last line of the newest file — no marker
        file, no `.seal`, and no catch-up for a process that was not running.
        """
        last = self._last_record()
        if last is None:
            return False
        was, now = _time_of(last), _time_of(messages[-1])
        return was is not None and now is not None and was == now

    def _write_summary(self, seq: int, summary: str | None) -> str | None:
        if summary is None:
            return None
        text = summary.strip()
        if not text:
            return None
        self.summaries_dir.mkdir(parents=True, exist_ok=True)
        rel = f"summaries/{seq:04d}.md"
        _atomic_write(self.root / rel, text + "\n")
        return rel

    def _write_parts(self, seq: int, messages: list[dict]) -> list[dict]:
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        records = [(message, _line(message)) for message in messages]
        groups = _partition(records, self.max_bytes)
        count = len(groups)
        written: list[dict] = []
        for index, group in enumerate(groups, 1):
            suffix = "" if count == 1 else f".p{index}"
            rel = f"archive/{seq:04d}{suffix}.jsonl"
            header = {
                "kind": "segment",
                "seq": seq,
                "from": _iso(_time_of(group[0][0])),
                "to": _iso(_time_of(group[-1][0])),
                "messages": len(group),
            }
            if count > 1:
                header["part"] = index
                header["parts"] = count
            text = "\n".join(
                [json.dumps(header, ensure_ascii=False)]
                + [line for _, line in group]
            ) + "\n"
            _atomic_write(self.root / rel, text)
            written.append({"path": rel, "bytes": len(text.encode("utf-8"))})
        return written

    def _append_index(self, entry: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with open(self.index_path, "a", encoding="utf-8") as handle:
            handle.write(line)

    def _load(self, seq: int) -> dict | None:
        """One segment as a page: the messages plus the header's date range."""
        messages: list[dict] = []
        header: dict = {}
        for path in self._parts(seq):
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                record = _parse(line)
                if record is None:
                    continue
                if record.get("kind") == "segment":
                    header = header or record
                elif isinstance(record.get("role"), str):
                    messages.append(record)
        if not messages:
            return None
        return {
            "seq": seq,
            "from": header.get("from") or _iso(_time_of(messages[0])),
            "to": header.get("to") or _iso(_time_of(messages[-1])),
            "messages": messages,
        }


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _parse(line: str) -> dict | None:
    line = line.strip()
    if not line:
        return None
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _line(message: dict) -> str:
    return json.dumps(message, ensure_ascii=False)


def _attachment_ids_in(message: dict) -> list[str]:
    """The attachment ids one stored message refers to, from its content parts.

    Mirrors `Conversation.attachment_ids` for a sealed record: an image or
    file part carries its id, and the bytes stay in the upload store.
    """
    ids: list[str] = []
    content = message.get("content")
    if not isinstance(content, list):
        return ids
    for part in content:
        if isinstance(part, dict) and part.get("type") in {"image", "file"}:
            value = part.get("id")
            if isinstance(value, str):
                ids.append(value)
    return ids


def _time_of(message: Any) -> float | None:
    """A message's timestamp as epoch seconds, when it has one."""
    if not isinstance(message, dict):
        return None
    value = message.get("time")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _iso(stamp: float | None) -> str | None:
    if stamp is None:
        return None
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _partition(records: Iterable[tuple[dict, str]],
               budget: int) -> list[list[tuple[dict, str]]]:
    """Split at record boundaries so no part is over `budget` bytes.

    At least one message stays in every part, so a single enormous message is
    written whole rather than divided mid-line: a segment a reader can parse is
    worth more than a size that is exact.
    """
    items = list(records)
    if budget <= 0:
        return [items]
    if sum(len(line.encode("utf-8")) + 1 for _, line in items) <= budget:
        return [items]
    groups: list[list[tuple[dict, str]]] = []
    current: list[tuple[dict, str]] = []
    used = 0
    for record in items:
        size = len(record[1].encode("utf-8")) + 1
        if current and used + size > budget:
            groups.append(current)
            current, used = [], 0
        current.append(record)
        used += size
    if current:
        groups.append(current)
    return groups


def _atomic_write(path: Path, text: str) -> None:
    """Write whole, then rename: a crash leaves the previous file intact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


__all__ = ["Archive"]
