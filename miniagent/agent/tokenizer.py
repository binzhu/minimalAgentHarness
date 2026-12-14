"""Token counts: the model's own vocabulary when it is on disk, else chars/4.

The harness counts characters on purpose: a tokenizer would pin it to one
model's vocabulary, and the provider is swappable. This module keeps that
promise by staying optional — it imports `tiktoken` only if it is installed,
and any model without a vocabulary file keeps the old rule of thumb.

So there are two kinds of count:

* **exact** — `tiktoken` is installed and the model name maps to a BPE file.
  Counted on the text itself, per piece, which is how BPE actually splits it.
* **estimate** — everything else: `chars / 4`, the number this project has
  always reported. It is coarse, but it never fails and needs nothing.

Both paths are exposed through one `Counter`, so the trigger, the `/context`
report, and the compaction figures always use the same rule.
"""

from __future__ import annotations

import os
from functools import lru_cache
from math import ceil
from pathlib import Path

from ..config import PROJECT_ROOT

# Model name -> BPE vocabulary file. The key is looked for anywhere in the name,
# case-insensitively, so `qwen4-35b-a3b-balanced` and
# `unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M` both find it.
#
# Only models whose vocabulary this actually is belong here. A local tag that
# happens to look like another model would be counted wrong, so keep the map
# narrow and let everything else fall back.
MODEL_VOCABULARIES: dict[str, str] = {
    # Qwen4-35B-A3B, and the Unsloth GGUF quants of it: a quant changes the
    # weights, not the tokenizer. The file is Qwen's `tiktoken.model`, fetched
    # into config/ (gitignored) — see the comment there.
    "qwen4": "config/qwen4.tiktoken",
}

# `MINIAGENT_TOKENIZER_FILE` points at one vocabulary file for every mapped
# model. Use it when the file lives outside the project, or to try another
# build without editing code.
VOCAB_ENV = "MINIAGENT_TOKENIZER_FILE"

# Qwen4's own splitter, copied from `tokenization_qwen4.py`. BPE gives different
# tokens for different pre-split strings, so this must match the model exactly.
QWEN4_PAT_STR = (
    r"(?i:'s|'t|'re|'ve|'m|'ll|'d)"
    r"|[^\r\n\p{L}\p{N}]?[\p{L}\p{M}]+"
    r"|\p{N}"
    r"| ?[^\s\p{L}\p{M}\p{N}]+[\r\n]*"
    r"|\s*[\r\n]+"
    r"|\s+(?!\S)"
    r"|\s+"
)
# 248,044 learned tokens, then 276 reserved protocol slots: 248,320 in total.
QWEN4_BASE_TOKENS = 248_044
QWEN4_RESERVED_SPECIALS = 276

# One image, in tokens. The harness charges an image `IMAGE_CHARS` characters
# for display; this is the token cost of the same nominal 1024.
IMAGE_TOKENS = 1024


def vocabulary_prefix(model: str | None) -> str | None:
    """The map key for a model name, or `None` when unmapped."""
    name = (model or "").strip().lower()
    for prefix in sorted(MODEL_VOCABULARIES, key=len, reverse=True):
        if prefix in name:
            return prefix
    return None


def vocabulary_path(prefix: str) -> Path:
    """The BPE file for a mapped model, or the environment override."""
    override = os.environ.get(VOCAB_ENV, "").strip()
    if override:
        return Path(override)
    return PROJECT_ROOT / MODEL_VOCABULARIES[prefix]


@lru_cache(maxsize=4)
def _encoder(prefix: str):
    """A tiktoken encoder for a mapped model, or an exception if unavailable.

    Only Qwen4 is mapped, so the splitter and the reserved slots are its own.
    A different vocabulary would need its own pattern here.
    """
    import tiktoken  # noqa: PLC0415 - optional dependency, imported on demand
    from tiktoken.load import load_tiktoken_bpe  # noqa: PLC0415

    path = vocabulary_path(prefix)
    if not path.is_file():
        raise FileNotFoundError(f"no vocabulary file at {path}")
    ranks = load_tiktoken_bpe(str(path))
    if len(ranks) != QWEN4_BASE_TOKENS:
        raise ValueError(
            f"{path}: expected {QWEN4_BASE_TOKENS} base tokens, "
            f"found {len(ranks)}")
    specials = {f"<|reserved_token_{i}|>": i for i in range(
        QWEN4_BASE_TOKENS, QWEN4_BASE_TOKENS + QWEN4_RESERVED_SPECIALS)}
    return tiktoken.Encoding(
        name=prefix,
        pat_str=QWEN4_PAT_STR,
        mergeable_ranks=ranks,
        special_tokens=specials,
    )


class Counter:
    """Counts tokens for one model: exact when possible, chars/4 otherwise."""

    def __init__(self, model: str | None = None) -> None:
        self.model = model
        self.encoding = None
        self.vocabulary = None
        self._encode = None
        prefix = vocabulary_prefix(model)
        if prefix is not None:
            try:
                encoder = _encoder(prefix)
                # `disallowed_special=()` counts a literal `<|im_start|>` in a
                # message as text. The default would raise on it instead.
                self._encode = lambda text: encoder.encode(
                    text, disallowed_special=())
            except Exception:  # noqa: BLE001 - no tiktoken, or no file: estimate
                self._encode = None
            else:
                self.encoding = prefix
                self.vocabulary = encoder.n_vocab

    @property
    def exact(self) -> bool:
        return self._encode is not None

    @property
    def label(self) -> str:
        """One short line for `/context` and the server banner."""
        if self._encode is None:
            return "estimate: chars / 4"
        return f"exact: {self.encoding}"

    def count(self, text: str) -> int:
        """Tokens in one string."""
        if self._encode is None:
            return ceil(len(text) / 4)
        return len(self._encode(text))

    def measure(self, pieces: list[str | int], chars: int) -> int:
        """Tokens in one section, from its pieces.

        A piece is either text, which the tokenizer counts, or an int, which is
        a nominal cost for something that has no text (an image). The fallback
        ignores the pieces and applies `chars / 4` to the section total, so its
        number is exactly what it was before this module existed.

        Exact counts are summed per piece rather than over one concatenated
        string: messages are sent separately, so their token boundaries really
        are separate, and a BPE merge across two unrelated pieces would be
        fiction.
        """
        if self._encode is None:
            return ceil(chars / 4)
        total = 0
        for piece in pieces:
            total += piece if isinstance(piece, int) else len(self._encode(piece))
        return total


@lru_cache(maxsize=16)
def counter_for(model: str | None) -> Counter:
    """The shared counter for a model. Cached: the encoder load is not free."""
    return Counter(model)
