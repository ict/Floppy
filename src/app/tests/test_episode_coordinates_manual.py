from django.test import SimpleTestCase

from app.models import Sources
from app.services.episode_coordinates import (
    InvalidEpisodeCoordinateError,
    resolve_episode_coordinate,
)

SEASON_METADATA = {"episodes": [{"episode_number": 1, "name": "Pilot"}]}


class ManualEpisodeCoordinateTests(SimpleTestCase):
    """Manual seasons must be able to gain episodes they don't have yet."""

    def test_known_episode_resolves_for_any_source(self):
        coordinate = resolve_episode_coordinate(
            "1",
            Sources.TMDB.value,
            1,
            1,
            season_metadata=SEASON_METADATA,
        )
        self.assertEqual(coordinate.episode["name"], "Pilot")

    def test_unknown_manual_episode_resolves_with_empty_metadata(self):
        coordinate = resolve_episode_coordinate(
            "1",
            Sources.MANUAL.value,
            1,
            2,
            season_metadata=SEASON_METADATA,
        )
        self.assertEqual(coordinate.episode, {})
        self.assertIs(coordinate.season_metadata, SEASON_METADATA)

    def test_unknown_provider_episode_still_raises(self):
        with self.assertRaises(InvalidEpisodeCoordinateError):
            resolve_episode_coordinate(
                "1",
                Sources.TMDB.value,
                1,
                2,
                season_metadata=SEASON_METADATA,
            )
