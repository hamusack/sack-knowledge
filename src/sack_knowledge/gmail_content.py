"""Extract searchable content from a Gmail users.messages.get RAW response.

The caller supplies the account alias and an aware fetch timestamp. Gmail IDs
are preserved verbatim and scoped by account. internal_date_ms is epoch
milliseconds from Gmail, independent of the message's Date header. raw_bytes
are the unchanged RFC message, including any attachments, and raw_sha256
identifies those bytes. Only subject and body are intended for text indexing.

Extraction is in memory with no I/O. Within MIME alternatives, it keeps plain
text first and adds HTML lines with additional content. Deduplication compares
whole bodies and individual lines after normalizing whitespace. It reads only
the root of related parts and skips attached messages and named parts. HTML is
read as text with basic table boundaries, without CSS
layout or remote content. Quote and signature removal uses explicit markers
and can leave unmarked history. Unknown or damaged charsets may yield replacement
characters. This is best-effort MIME extraction, with no message size policy.
"""

import base64
import binascii
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from hashlib import sha256
from html.parser import HTMLParser


@dataclass(frozen=True)
class GmailContent:
    source: str
    account: str = field(repr=False)
    source_id: str = field(repr=False)
    thread_id: str = field(repr=False)
    internal_date_ms: int
    fetched_at: datetime
    raw_sha256: str
    raw_bytes: bytes = field(repr=False)
    subject: str = field(repr=False)
    body: str = field(repr=False)


class _HTMLText(HTMLParser):
    _blocks = frozenset("address article br div h1 h2 h3 h4 h5 h6 hr li p pre section table tr".split())
    _ignored = frozenset({"title", "script", "style", "template"})
    _markers = frozenset({"gmail_quote", "gmail_quote_container", "gmail_signature", "moz-cite-prefix"})

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip_tag = None
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if self._skip_tag:
            if tag == self._skip_tag:
                self._skip_depth += 1
            return
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if (tag in self._ignored or tag == "blockquote" and attributes.get("type") == "cite"
                or tag in {"div", "span", "blockquote"} and self._markers.intersection(classes)):
            self._skip_tag = tag
            self._skip_depth = 1
            self.parts.append("\n")
        elif tag in self._blocks:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self._skip_tag:
            if tag == self._skip_tag:
                self._skip_depth -= 1
                if not self._skip_depth:
                    self._skip_tag = None
        elif tag in self._blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_tag:
            self.parts.append(re.sub(r"\s+", " ", data))


def _strip_reply(text: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line == "-- ":
            return "\n".join(lines[:index]).strip()
    # Remove a quoted tail only when an attribution confirms it is a reply.
    end = len(lines)
    while end and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith(">")):
        end -= 1
    if end and any(line.lstrip().startswith(">") for line in lines[end:]):
        attribution = lines[end - 1].strip()
        if re.fullmatch(r"(?:On .+ wrote:|.+(?:さん|様)は書きました[:：])", attribution):
            lines = lines[:end - 1]
        # shortcut: recognize one comma fold, extend if other folds occur in receipts.
        elif (end >= 2 and re.fullmatch(r"On .+,", lines[end - 2].strip())
                and re.fullmatch(r".+ wrote:", attribution)):
            lines = lines[:end - 2]
    return "\n".join(lines).strip()


def _combine_alternatives(plain: str, html: str) -> str:
    if not html or plain.split() == html.split():
        return plain
    # shortcut: compare lines when bodies differ, revisit if receipts need paragraph alignment.
    plain_lines = Counter(" ".join(line.split()) for line in plain.splitlines())
    extra = []
    for line in html.splitlines():
        normalized = " ".join(line.split())
        if plain_lines[normalized]:
            plain_lines[normalized] -= 1
        elif normalized:
            extra.append(line)
    return "\n".join([plain, *extra])


def _body(part: EmailMessage) -> tuple[str, bool]:
    if part.is_attachment() or part.get_filename() is not None:
        return "", False
    kind = part.get_content_type()
    if part.is_multipart() and part.get_content_maintype() == "multipart":
        children = list(part.iter_parts())
        if kind == "multipart/related" and children:
            start = part.get_param("start")
            root = next((child for child in children if start and child["Content-ID"] == start), children[0])
            return _body(root)
        bodies = [_body(child) for child in children]
        if kind == "multipart/alternative":
            plain = next((body for body, is_plain in reversed(bodies) if body and is_plain), "")
            html = next((body for body, is_plain in reversed(bodies) if body and not is_plain), "")
            return (_combine_alternatives(plain, html), True) if plain else (html, False)
        return "\n\n".join(body for body, _ in bodies if body), any(plain for _, plain in bodies)
    if kind not in {"text/plain", "text/html"} or part.is_multipart():
        return "", False

    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        text = payload.decode(charset)
    except LookupError:
        text = payload.decode("utf-8", errors="replace")
    except UnicodeError:
        try:
            text = payload.decode("utf-8")
        except UnicodeError:
            text = payload.decode(charset, errors="replace")
    if kind == "text/plain":
        body = _strip_reply(text)
        return body, bool(body)
    parser = _HTMLText()
    parser.feed(text)
    parser.close()
    return "\n".join(line for row in "".join(parser.parts).splitlines() if (line := row.strip())), False


def extract_gmail_content(message: dict, *, account: str, fetched_at: datetime) -> GmailContent:
    """Return content and provenance or raise ValueError with a fixed diagnostic."""
    if not isinstance(message, dict):
        raise ValueError("Invalid Gmail message")
    for value in (account, message.get("id"), message.get("threadId")):
        if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
            raise ValueError("Invalid Gmail account or message identifiers")
    if not isinstance(fetched_at, datetime) or fetched_at.utcoffset() is None:
        raise ValueError("Invalid Gmail fetch timestamp")
    try:
        fetched_at = fetched_at.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ValueError("Invalid Gmail fetch timestamp") from None

    date = message.get("internalDate")
    if not isinstance(date, str) or not re.fullmatch(r"[0-9]{1,19}", date) or int(date) > 2**63 - 1:
        raise ValueError("Invalid Gmail internalDate")
    raw = message.get("raw")
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", raw):
        raise ValueError("Invalid Gmail RAW encoding")
    if "=" in raw and len(raw) % 4:
        raise ValueError("Invalid Gmail RAW encoding")
    try:
        raw_bytes = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
    except binascii.Error:
        raise ValueError("Invalid Gmail RAW encoding") from None

    try:
        parsed = BytesParser(policy=policy.default).parsebytes(raw_bytes)
        if not parsed.keys():
            raise ValueError("Missing RFC message headers")
        subject = str(parsed.get("Subject", "")).strip()
        body, _ = _body(parsed)
    except (ValueError, LookupError, IndexError, TypeError, AssertionError, RecursionError):
        raise ValueError("Invalid Gmail MIME message") from None
    return GmailContent(
        source="gmail", account=account, source_id=message["id"], thread_id=message["threadId"],
        internal_date_ms=int(date), fetched_at=fetched_at, raw_sha256=sha256(raw_bytes).hexdigest(),
        raw_bytes=raw_bytes, subject=subject, body=body,
    )
