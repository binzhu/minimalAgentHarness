"""The caps that keep an attachment from becoming a bill.

Policy, not logic: a page costs the model tokens, and a 200-page report attached
by accident is money nobody agreed to spend. Kept apart from the formats so a
limit can change without editing a handler, and so `/capabilities` can hand the
browser the same numbers it enforces.
"""

# Bytes on disk. One cap for both kinds: the page uploads images byte for
# byte now (no client-side shrink), so a phone photo counts for what it is.
MAX_IMAGE_BYTES = 40 * 1024 * 1024
# Documents are capped by bytes, not page count alone: a 40 MB scanned
# contract is one attachment the reader meant to send. Images and text keep
# their own caps below.
MAX_DOC_BYTES = 40 * 1024 * 1024

# Text is attached to be read and sent to the model, so it gets a smaller cap
# than the rasterised document formats: a megabyte of prose is already far
# past what one attachment should contribute to a conversation's context.
MAX_TEXT_BYTES = 1024 * 1024

# Attachments per turn. A turn is one question; four images or three documents
# is already a lot of context to answer it with.
MAX_TURN_IMAGES = 4
MAX_TURN_FILES = 3

# How a document's pages reach the model. "auto" is the per-page verdict from
# classification; the other two are the one-click override, for the case where
# a page has a text layer that is technically readable and practically useless
# (a table of numbers, a column order `pdftotext` mangles).
DOC_MODES = ("auto", "text", "image")
