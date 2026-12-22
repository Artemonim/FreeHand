"""New attachments must never replace an existing saved image."""
from __future__ import annotations

from edit_helpers import expected_webp, make_png
from freehand import export


def test_saving_after_an_image_was_removed_keeps_every_remaining_attachment(tmp_path):
    first = export.store_image(tmp_path, make_png(tag=b"first"))
    second = export.store_image(tmp_path, make_png(tag=b"second"))
    third = export.store_image(tmp_path, make_png(tag=b"third"))
    second.unlink()
    newest = export.store_image(tmp_path, make_png(tag=b"newest"))
    assert first.read_bytes() == expected_webp(make_png(tag=b"first"))
    assert third.read_bytes() == expected_webp(make_png(tag=b"third"))
    assert newest.read_bytes() == expected_webp(make_png(tag=b"newest"))
    assert newest.name == "0004.webp"


def test_numbering_continues_across_image_formats(tmp_path):
    folder = tmp_path / "images"
    folder.mkdir()
    (folder / "0007.jpg").write_bytes(b"saved jpeg")
    (folder / "notes.txt").write_text("ignore me")
    image = export.store_image(tmp_path, make_png())
    assert image.name == "0008.webp"
    assert (folder / "0007.jpg").read_bytes() == b"saved jpeg"
