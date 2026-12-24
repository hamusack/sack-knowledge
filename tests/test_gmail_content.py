import base64
from datetime import UTC, datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP
from hashlib import sha256

import pytest

from sack_knowledge.gmail_content import extract_gmail_content


FETCHED = datetime(2026, 1, 1, 9, tzinfo=timezone(timedelta(hours=9)))


def response(raw):
    return {
        "id": "synthetic-id",
        "threadId": "synthetic-thread",
        "internalDate": "1767225600123",
        "raw": base64.urlsafe_b64encode(raw).decode().rstrip("="),
    }


def extract(message):
    return extract_gmail_content(message, account="synthetic-account", fetched_at=FETCHED)


def test_japanese_mime_and_provenance():
    message = EmailMessage()
    message["Subject"] = "注文確認"
    message["Date"] = "Thu, 1 Jan 1970 00:00:00 +0000"
    message.set_content("注文番号 A-001\n合計 1,200円", charset="shift_jis", cte="base64")
    message.add_alternative("<p>注文番号 A-001</p><p>合計 1,200円</p>", subtype="html")
    raw = message.as_bytes(policy=SMTP)
    result = extract(response(raw))

    assert result.subject == "注文確認"
    assert result.body == "注文番号 A-001\n合計 1,200円"
    assert result.raw_bytes == raw
    assert result.raw_sha256 == sha256(raw).hexdigest()
    assert (result.source, result.account, result.source_id, result.thread_id) == (
        "gmail", "synthetic-account", "synthetic-id", "synthetic-thread",
    )
    assert result.internal_date_ms == 1767225600123
    assert result.fetched_at.isoformat() == "2026-01-01T00:00:00+00:00"
    assert result.fetched_at.tzinfo is UTC


@pytest.mark.parametrize("plain", ["HTML版でご確認ください", "ご注文ありがとうございます"])
def test_nonempty_plain_alternative_keeps_additional_html_receipt_details(plain):
    message = EmailMessage()
    message.set_content(plain)
    message.add_alternative(
        f"<p>{plain}</p><table>"
        "<tr><th>注文番号</th><td>A-005</td></tr>"
        "<tr><td>商品</td><td>ノート 2冊</td><td>600円</td></tr>"
        "<tr><td>合計</td><td>1,200円</td></tr></table>",
        subtype="html",
    )
    assert extract(response(message.as_bytes())).body == (
        f"{plain}\n注文番号 A-005\n商品 ノート 2冊 600円\n合計 1,200円"
    )


def test_equivalent_alternatives_with_different_line_breaks_keep_plain_only():
    message = EmailMessage()
    plain = "注文番号 A-006\n合計 1,200円"
    message.set_content(plain)
    message.add_alternative("<p>注文番号&nbsp;A-006 合計 1,200円</p>", subtype="html")
    assert extract(response(message.as_bytes())).body == plain


def test_alternatives_preserve_repeated_receipt_rows():
    message = EmailMessage()
    message.set_content("ノート 600円")
    message.add_alternative(
        "<table><tr><td>ノート</td><td>600円</td></tr>"
        "<tr><td>ノート</td><td>600円</td></tr></table>",
        subtype="html",
    )
    assert extract(response(message.as_bytes())).body == "ノート 600円\nノート 600円"


def test_html_receipt_with_related_root_and_attachments():
    message = EmailMessage()
    message.make_related()
    message.set_param("start", "<receipt>")
    resource = EmailMessage()
    resource.set_content("RELATED RESOURCE")
    message.attach(resource)
    receipt = EmailMessage()
    receipt.set_content("   ")
    receipt.add_alternative(
        '<head><title>PAGE TITLE</title><style>CSS TEXT</style><body><script>SCRIPT TEXT</script>'
        '<table><tr><th>注文番号<td>A-002'
        '<tr><td>合計<td>&yen;2,345</table>'
        '<blockquote>購入条件</blockquote>'
        '<div class="gmail_quote"><div>OLD REPLY</div></div>'
        '<div class="gmail_signature">SIGNATURE</div>'
        '<img src="https://example.invalid/image"><p>内訳</p>',
        subtype="html", charset="iso-2022-jp", cte="base64",
    )
    receipt["Content-ID"] = "<receipt>"
    message.attach(receipt)
    message.add_attachment("TEXT ATTACHMENT", filename="synthetic.txt")
    attached = EmailMessage()
    attached.set_content("ATTACHED MESSAGE")
    message.add_attachment(attached)
    assert extract(response(message.as_bytes())).body == "注文番号 A-002\n合計 ¥2,345\n購入条件\n内訳"


@pytest.mark.parametrize("tail", [
    "\n\nOn Monday, Example wrote:\n> Previous order\n> Previous amount\n",
    "\n\n月曜日に例さんは書きました：\n> 以前の注文\n",
    "\n\n-- \nSynthetic signature\n",
])
def test_plain_reply_and_signature_markers_preserve_order_details(tail):
    message = EmailMessage()
    current = "注文番号 A-003\n--\n合計 4,200円\n> 3,000円で送料無料"
    message.set_content(current + tail)
    assert extract(response(message.as_bytes())).body == current


def test_folded_english_reply_removes_quoted_purchase_only_from_search_text():
    message = EmailMessage()
    current = "注文番号 A-007\n合計 4,200円\n> 3,000円で送料無料"
    message.set_content(
        current + "\n\nOn Monday, December 21, 2026,\n"
        "Example Sender <sender@example.invalid> wrote:\n> Previous total: 500\n"
    )
    raw = message.as_bytes(policy=SMTP)

    result = extract(response(raw))
    assert result.body == current
    assert result.raw_bytes == raw
    assert result.raw_sha256 == sha256(raw).hexdigest()


@pytest.mark.parametrize("tail", [
    "On Monday,\nExample Sender wrote:\nCurrent item: 4,200円",
    "On Monday,\n\nExample Sender wrote:\n> 3,000円で送料無料",
    "On Monday, shipping is free.\nExample Sender wrote:\n> 3,000円で送料無料",
    "> 3,000円で送料無料",
])
def test_purchase_text_without_folded_reply_marker_is_preserved(tail):
    message = EmailMessage()
    current = "注文番号 A-008\n合計 4,200円\n\n" + tail
    message.set_content(current)

    assert extract(response(message.as_bytes())).body == current


def test_padded_urlsafe_raw_and_unknown_charset():
    raw = b"Content-Type: text/plain; charset=unknown-test\r\n\r\n" + "注文".encode()
    message = response(raw)
    message["raw"] = base64.urlsafe_b64encode(raw).decode()
    assert extract(message).body == "注文"


def test_damaged_charset_preserves_surrounding_japanese():
    raw = b"Content-Type: text/plain; charset=shift_jis\r\n\r\n"
    raw += "注文番号 A-004 合計 800円".encode("shift_jis") + b"\xff"
    assert extract(response(raw)).body == "注文番号 A-004 合計 800円�"


@pytest.mark.parametrize(("field", "value", "diagnostic"), [
    ("id", "\nSENSITIVE", "Invalid Gmail account or message identifiers"),
    ("threadId", None, "Invalid Gmail account or message identifiers"),
    ("internalDate", True, "Invalid Gmail internalDate"),
    ("internalDate", "9223372036854775808", "Invalid Gmail internalDate"),
    ("raw", "SENSITIVE+", "Invalid Gmail RAW encoding"),
    ("raw", "a", "Invalid Gmail RAW encoding"),
    ("raw", "AA=", "Invalid Gmail RAW encoding"),
    ("raw", response(b"SENSITIVE garbage")["raw"], "Invalid Gmail MIME message"),
])
def test_invalid_input_has_sanitized_error(field, value, diagnostic):
    message = response(b"Subject: synthetic\r\n\r\nbody")
    message[field] = value
    with pytest.raises(ValueError) as error:
        extract(message)
    assert str(error.value) == diagnostic
    assert error.value.__cause__ is None


def test_fetch_timestamp_must_be_aware():
    with pytest.raises(ValueError, match="^Invalid Gmail fetch timestamp$"):
        extract_gmail_content(response(b"Subject: synthetic\n\nbody"), account="synthetic", fetched_at=datetime(2026, 1, 1))
