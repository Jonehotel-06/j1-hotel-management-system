"""Regression tests for versioned Rooms Gallery media URLs.

A rebuilt thumbnail/display or replaced video keeps the same API path. Before
the versioned URL repair the browser and the gallery's service-worker media
cache could therefore keep using old bytes after a repair/replacement. The
catalog now adds ``?v=<immutable storage key>`` so new bytes are a new URL,
while the unversioned path remains valid for existing integrations.
"""
from io import BytesIO
import os
import tempfile
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image
from rest_framework.test import APIClient, APIRequestFactory

from apps.tv_rooms_gallery import storage
from apps.tv_rooms_gallery.models import GalleryMedia, GalleryRoom
from apps.tv_rooms_gallery.views import public_url

from .factories import make_room, make_room_type, make_user


class GalleryMediaUrlVersioningTests(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="gallery-versioning-")
        self.addCleanup(self.directory.cleanup)
        self.env = patch.dict(os.environ, {"TV_GALLERY_STORAGE_ROOT": self.directory.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = APIClient()
        self.admin = make_user("gallery-version-admin@example.com", role="ADMIN")
        self.room = make_room(make_room_type("Versioned room"), "V-101")

    def png(self):
        out = BytesIO()
        Image.new("RGB", (32, 24), "navy").save(out, "PNG")
        return out.getvalue()

    def test_url_version_follows_the_immutable_rendition_key(self):
        item = GalleryMedia(
            id=42, kind="image", storage_key="c" * 32,
            thumbnail_key="a" * 32, display_key="b" * 32,
        )
        request = APIRequestFactory().get("/")
        thumb = public_url(request, item, "thumb")
        display = public_url(request, item, "display")
        self.assertIn("/api/rooms-gallery/media/42/thumb/?v=" + "a" * 32, thumb)
        self.assertIn("/api/rooms-gallery/media/42/display/?v=" + "b" * 32, display)
        item.thumbnail_key = "d" * 32
        self.assertNotEqual(thumb, public_url(request, item, "thumb"))
        self.assertIn("?v=" + "d" * 32, public_url(request, item, "thumb"))

    def test_catalog_exposes_versioned_urls_without_private_fields(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(
            "/api/rooms-gallery/manage/media/",
            {"file": SimpleUploadedFile("room.png", self.png()), "room_id": str(self.room.pk)},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content)
        item = GalleryMedia.objects.get()
        GalleryRoom.objects.create(room=self.room, active=True)
        self.client.force_authenticate(user=None)
        catalog = self.client.get("/api/rooms-gallery/catalog/")
        self.assertEqual(catalog.status_code, 200)
        media = catalog.data["rooms"][0]["media"][0]
        self.assertIn("?v=" + item.display_key, media["url"])
        self.assertIn("?v=" + item.thumbnail_key, media["thumbnail"])
        self.assertNotIn("storage_key", str(catalog.data))

    def _upload_and_publish(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(
            "/api/rooms-gallery/manage/media/",
            {"file": SimpleUploadedFile("room.png", self.png()), "room_id": str(self.room.pk)},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content)
        GalleryRoom.objects.create(room=self.room, active=True)
        self.client.force_authenticate(user=None)
        return GalleryMedia.objects.get()

    def test_missing_thumbnail_does_not_hide_playable_main_media(self):
        item = self._upload_and_publish()
        storage.remove(item.thumbnail_key)
        catalog = self.client.get("/api/rooms-gallery/catalog/")
        self.assertEqual(catalog.status_code, 200)
        media = catalog.data["rooms"][0]["media"][0]
        self.assertTrue(media["available"])
        self.assertFalse(media["thumbnail_available"])
        self.assertIsNotNone(media["thumbnail"])
        # The image's display rendition is still perfectly playable.
        self.assertEqual(self.client.get(media["url"]).status_code, 200)
        missing = self.client.get(media["thumbnail"])
        self.assertEqual(missing.status_code, 500)
        self.assertIn("no-store", missing["Cache-Control"])

    def test_public_404s_are_not_cacheable(self):
        missing = self.client.get("/api/rooms-gallery/media/999999/display/")
        self.assertEqual(missing.status_code, 404)
        self.assertIn("no-store", missing["Cache-Control"])

    def test_versioned_media_supports_uncached_byte_ranges(self):
        item = self._upload_and_publish()
        url = f"/api/rooms-gallery/media/{item.pk}/display/?v={item.display_key}"
        response = self.client.get(url, HTTP_RANGE="bytes=0-9")
        self.assertEqual(response.status_code, 206)
        self.assertTrue(response["Content-Range"].startswith("bytes 0-9/"))
        self.assertEqual(response["Content-Length"], "10")
        self.assertEqual(response["Accept-Ranges"], "bytes")
        self.assertEqual(response["Cache-Control"], "public, max-age=31536000, immutable")
