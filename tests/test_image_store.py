"""Tests for the image storage layer (agency/images/store.py).

Covers what the transcript actually depends on: an image survives long
enough to be rendered, it is scoped to the right people, saving it exempts
it from the sweep, and a swept image degrades to a placeholder instead of a
broken link. Also covers the v39 -> v40 migration, since it carries real
saved memories across.

Real temp SQLite and real files on disk — the store's whole job is the
boundary between those two, so mocking either would test nothing.
"""

import io
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

from PIL import Image

import config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_png(width=800, height=600, color=(30, 40, 50)) -> bytes:
    """A PNG of a given size — stands in for a pasted screenshot."""
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def image_store(fresh_db, tmp_path, monkeypatch):
    """Store bound to a temp database and a temp image directory."""
    import config
    monkeypatch.setattr(config, "IMAGE_STORAGE_DIR", tmp_path / "images")
    from agency.images import store
    return store


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

def test_ingest_stores_reencoded_image_with_thumbnail(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste",
                                      username="alex")

    assert record is not None
    assert record.mime_type == "image/webp"
    assert record.width == 800 and record.height == 600
    assert record.absolute_path().exists()
    assert record.absolute_thumb_path().exists()
    assert record.retained is False
    assert record.deleted_at is None


def test_ingest_downscales_past_the_long_edge(image_store, monkeypatch):
    import config
    monkeypatch.setattr(config, "IMAGE_MAX_EDGE", 500)

    record = image_store.ingest_image(make_png(1600, 900), source_type="paste")

    assert record.width == 500
    assert record.height == 281  # aspect ratio held


def test_ingest_shrinks_the_stored_bytes(image_store):
    """WebP re-encode is the storage lever; a PNG screenshot should shrink."""
    original = make_png(1200, 900)
    record = image_store.ingest_image(original, source_type="paste")

    assert record.bytes < len(original)


def test_ingest_rejects_oversized_images(image_store, monkeypatch):
    import config
    monkeypatch.setattr(config, "IMAGE_MAX_UPLOAD_BYTES", 128)

    assert image_store.ingest_image(make_png(), source_type="paste") is None


def test_ingest_rejects_empty_bytes(image_store):
    assert image_store.ingest_image(b"", source_type="paste") is None


def test_ingest_rejects_bytes_it_can_neither_decode_nor_identify(image_store):
    """An undecodable, unidentifiable file (e.g. an iPhone HEIC paste on a
    Pillow build with no HEIF plugin) must be refused, not stored under a
    guessed type — that would break in the browser and again at the API."""
    assert image_store.ingest_image(b"this is not an image",
                                    source_type="paste") is None
    # And nothing was left on disk.
    if config.IMAGE_STORAGE_DIR.exists():
        assert not list(config.IMAGE_STORAGE_DIR.glob("*"))


def test_ingest_keeps_an_undecodable_file_whose_format_is_recognized(image_store):
    """A decoder gap on our side shouldn't cost the user their image, as long
    as we can still name the format honestly."""
    truncated = make_png()[:40]   # valid PNG magic, unusable payload

    record = image_store.ingest_image(truncated, source_type="paste")

    assert record is not None
    assert record.mime_type == "image/png"
    assert record.thumb_path is None
    assert record.absolute_path().exists()


def test_ingest_rejects_a_decompression_bomb(image_store, monkeypatch):
    """Bytes are a poor proxy for decode cost: a few hundred KB of PNG can
    expand to a gigabyte of bitmap."""
    monkeypatch.setattr(config, "IMAGE_MAX_PIXELS", 100_000)

    assert image_store.ingest_image(make_png(2000, 2000),
                                    source_type="paste") is None
    assert not list(config.IMAGE_STORAGE_DIR.glob("*.webp"))


def test_ingest_bakes_in_exif_orientation(image_store):
    """Phone cameras record rotation in EXIF rather than rotating pixels, and
    WebP output drops EXIF — so it has to be applied before encoding, or the
    image is stored, shown, and sent to the model sideways, with width/height
    transposed against what the sender saw."""
    landscape = Image.new("RGB", (120, 60), (10, 20, 30))
    exif = landscape.getexif()
    exif[274] = 6                      # Orientation: rotate 90° clockwise
    buf = io.BytesIO()
    landscape.save(buf, format="JPEG", exif=exif)

    record = image_store.ingest_image(buf.getvalue(), source_type="telegram")

    # Orientation applied: the stored image is portrait, not landscape.
    assert (record.width, record.height) == (60, 120)


def test_tokens_are_unguessable_and_unique(image_store):
    """URLs carry the token, so it must not be derivable from the row id —
    sequential ids in an image URL would be walkable."""
    a = image_store.ingest_image(make_png(), source_type="paste")
    b = image_store.ingest_image(make_png(), source_type="paste")

    assert a.token != b.token
    assert len(a.token) >= 20            # >= 128 bits of base64url
    assert a.token != str(a.id)
    # Consecutive ids must not produce adjacent tokens.
    assert b.id == a.id + 1
    assert not b.token.startswith(a.token[:8])


# ---------------------------------------------------------------------------
# Lookup and visibility
# ---------------------------------------------------------------------------

def test_lookup_by_token_round_trips(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")

    assert image_store.get_image_by_token(record.token).id == record.id
    assert image_store.get_image_by_token("no-such-token") is None
    assert image_store.get_image_by_token("") is None


def test_public_image_is_visible_to_everyone(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste",
                                      username="alex")

    assert record.is_visible_to("alex")
    assert record.is_visible_to("jordan")
    assert record.is_visible_to(None)


def test_whispered_image_is_visible_only_to_its_sender(image_store):
    """Card routing scopes the payload; this scopes the bytes."""
    record = image_store.ingest_image(make_png(), source_type="paste",
                                      username="alex", visibility="alex")

    assert record.is_visible_to("alex")
    assert not record.is_visible_to("jordan")
    assert not record.is_visible_to(None)


def test_replay_map_filters_by_visibility(image_store):
    public = image_store.ingest_image(make_png(), source_type="paste",
                                      username="alex")
    private = image_store.ingest_image(make_png(), source_type="paste",
                                       username="alex", visibility="alex")
    image_store.link_image_to_conversation(public.id, 1)
    image_store.link_image_to_conversation(private.id, 2)

    for_alex = image_store.get_images_for_conversations([1, 2], "alex")
    for_jordan = image_store.get_images_for_conversations([1, 2], "jordan")

    assert set(for_alex) == {1, 2}
    assert set(for_jordan) == {1}


def test_replay_map_is_empty_for_no_turns(image_store):
    assert image_store.get_images_for_conversations([], "alex") == {}


def test_payload_carries_token_urls_not_row_ids(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")
    payload = record.to_payload()

    assert payload["url"] == f"/api/images/{record.token}"
    assert payload["thumb_url"] == f"/api/images/{record.token}/thumb"
    assert payload["expired"] is False


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

def _age(store, image_id, days):
    """Backdate a row so the sweep sees it as old."""
    from core.database import get_database
    stamp = (datetime.now() - timedelta(days=days)).isoformat()
    get_database().execute("UPDATE images SET created_at = ? WHERE id = ?",
                           (stamp, image_id))


def test_sweep_deletes_unretained_images_past_the_window(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")
    _age(image_store, record.id, 10)

    assert image_store.sweep_expired_images() == 1

    after = image_store.get_image(record.id)
    assert after.is_deleted
    assert not after.absolute_path().exists()
    assert not record.absolute_thumb_path().exists()


def test_sweep_spares_recent_images(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")
    _age(image_store, record.id, 2)

    assert image_store.sweep_expired_images() == 0
    assert image_store.get_image(record.id).is_deleted is False


def test_sweep_never_touches_a_saved_image(image_store):
    """A visual memory whose file was swept is a memory that stops working."""
    record = image_store.ingest_image(make_png(), source_type="paste")
    image_store.mark_retained(record.id)
    _age(image_store, record.id, 400)

    assert image_store.sweep_expired_images() == 0

    after = image_store.get_image(record.id)
    assert after.retained is True
    assert after.absolute_path().exists()


def test_sweep_is_idempotent(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")
    _age(image_store, record.id, 10)

    assert image_store.sweep_expired_images() == 1
    assert image_store.sweep_expired_images() == 0


def test_swept_image_keeps_its_row_and_reports_expired(image_store):
    """The row outliving the file is what lets the transcript say so."""
    record = image_store.ingest_image(make_png(), source_type="paste")
    image_store.link_image_to_conversation(record.id, 7)
    _age(image_store, record.id, 10)
    image_store.sweep_expired_images()

    payload = image_store.get_images_for_conversations([7], None)[7]
    assert payload["expired"] is True


def test_loading_a_swept_image_returns_none(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")
    image_store.soft_delete_image(record.id)

    assert image_store.load_image_content(record.id) is None


def test_load_image_content_round_trips(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")

    content = image_store.load_image_content(record.id)
    assert content is not None
    assert content.media_type == "image/webp"
    assert content.source_type == "paste"
    assert content.to_api_format()["type"] == "image"


def test_load_image_content_survives_a_missing_file(image_store):
    record = image_store.ingest_image(make_png(), source_type="paste")
    record.absolute_path().unlink()

    assert image_store.load_image_content(record.id) is None


# ---------------------------------------------------------------------------
# Legacy migration (v39 -> v40)
# ---------------------------------------------------------------------------

def _jpeg(width, height) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (90, 90, 90)).save(buf, format="JPEG")
    return buf.getvalue()

