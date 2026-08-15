"""Poster resolution for episode history cards."""

from types import SimpleNamespace

from django.conf import settings
from django.test import SimpleTestCase

from app.history_entry_builders import _resolve_episode_poster

SHOW_POSTER = "https://example.com/show.jpg"
STILL = "https://i.ytimg.com/vi/abc123/hqdefault.jpg"


def _episode(source, episode_image, show_image=SHOW_POSTER, season_image=None):
    return SimpleNamespace(
        item=SimpleNamespace(source=source, image=episode_image),
        related_season=SimpleNamespace(
            item=SimpleNamespace(image=season_image),
            related_tv=SimpleNamespace(item=SimpleNamespace(image=show_image)),
        ),
    )


class EpisodePosterTests(SimpleTestCase):
    """Provider shows keep their poster, manual shows use the episode still."""

    def test_provider_episode_keeps_show_poster(self):
        poster, wide = _resolve_episode_poster(_episode("tmdb", STILL))

        self.assertEqual(poster, SHOW_POSTER)
        self.assertFalse(wide)

    def test_manual_episode_uses_its_own_still(self):
        poster, wide = _resolve_episode_poster(_episode("manual", STILL))

        self.assertEqual(poster, STILL)
        self.assertTrue(wide)

    def test_manual_episode_without_still_falls_back_to_show_poster(self):
        poster, wide = _resolve_episode_poster(_episode("manual", None))

        self.assertEqual(poster, SHOW_POSTER)
        self.assertFalse(wide)

    def test_manual_episode_inheriting_show_poster_is_not_wide(self):
        poster, wide = _resolve_episode_poster(_episode("manual", SHOW_POSTER))

        self.assertEqual(poster, SHOW_POSTER)
        self.assertFalse(wide)

    def test_manual_episode_with_placeholder_still_falls_back(self):
        poster, wide = _resolve_episode_poster(
            _episode("manual", settings.IMG_NONE, show_image=None),
        )

        self.assertEqual(poster, settings.IMG_NONE)
        self.assertFalse(wide)
