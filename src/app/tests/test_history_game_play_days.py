from datetime import timedelta
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from app import history_cache
from app.models import Game, Item, MediaTypes, Sources, Status


class GamePlayDayTests(TestCase):
    """A game's playtime gain should render on the day it was recorded."""

    def setUp(self):
        cache.clear()
        metadata_patch = patch(
            "app.models.media.providers.services.get_media_metadata",
            return_value={"max_progress": None},
        )
        fetch_releases_patch = patch("app.models.Item.fetch_releases")
        metadata_patch.start()
        fetch_releases_patch.start()
        self.addCleanup(metadata_patch.stop)
        self.addCleanup(fetch_releases_patch.stop)
        self.addCleanup(cache.clear)

        self.user = get_user_model().objects.create_user(
            username="player",
            password="12345",
        )
        self.now = timezone.localtime().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        self.import_day = self.now - timedelta(days=3)
        self.play_day = self.now - timedelta(days=1)

        item = Item.objects.create(
            media_id="1",
            source=Sources.IGDB.value,
            media_type=MediaTypes.GAME.value,
            title="A Game",
            image="http://example.com/game.jpg",
        )
        self.game = Game.objects.create(
            item=item,
            user=self.user,
            status=Status.PAUSED.value,
            progress=600,
        )
        # The import backfilled a lifetime total three days ago.
        Game.objects.filter(pk=self.game.pk).update(created_at=self.import_day)
        self._backdate_latest_history(self.import_day)

    def _historical_game(self):
        return apps.get_model("app", "HistoricalGame").objects.filter(id=self.game.pk)

    def _backdate_latest_history(self, moment):
        latest = self._historical_game().order_by("-history_id").first()
        self._historical_game().filter(history_id=latest.history_id).update(
            history_date=moment,
        )

    def _play(self, minutes, moment):
        self.game.progress += minutes
        self.game._history_user = self.user
        self.game.save(update_fields=["progress"])
        self._backdate_latest_history(moment)

    def _entries(self, moment, logging_style="sessions"):
        day = history_cache.build_history_day(
            self.user,
            history_cache.history_day_key(moment),
            logging_style_override=logging_style,
        )
        return day["entries"] if day else []

    def test_play_day_entry_shows_only_the_minutes_gained(self):
        self._play(90, self.play_day)

        entries = self._entries(self.play_day)

        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["media_type"], MediaTypes.GAME.value)
        self.assertEqual(entry["title"], "A Game")
        self.assertEqual(entry["runtime_minutes"], 90)
        self.assertEqual(entry["progress_display"], "1h")

    def test_play_day_replaces_the_whole_row_entry(self):
        """A game with a play day must not also report its lifetime total."""
        self.game.end_date = self.play_day
        self.game._history_user = self.user
        self.game.save(update_fields=["end_date"])
        self._play(90, self.play_day)

        entries = self._entries(self.play_day)

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["runtime_minutes"], 90)

    def test_several_polls_in_one_day_aggregate(self):
        self._play(30, self.play_day)
        self._play(45, self.play_day + timedelta(hours=2))

        entries = self._entries(self.play_day)

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["runtime_minutes"], 75)

    def test_import_day_keeps_the_lifetime_total(self):
        self._play(90, self.play_day)

        entries = self._entries(self.import_day)

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["runtime_minutes"], 690)

    def test_playtime_arriving_on_the_import_day_is_not_a_play_day(self):
        """The imported backlog is already the import day's entry."""
        same_day_game = Game.objects.create(
            item=Item.objects.create(
                media_id="2",
                source=Sources.IGDB.value,
                media_type=MediaTypes.GAME.value,
                title="Another Game",
                image="http://example.com/other.jpg",
            ),
            user=self.user,
            status=Status.PAUSED.value,
            progress=120,
        )
        same_day_game.progress = 200
        same_day_game._history_user = self.user
        same_day_game.save(update_fields=["progress"])

        entries = [
            entry
            for entry in self._entries(self.now)
            if entry["title"] == "Another Game"
        ]

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["runtime_minutes"], 200)

    def test_status_only_save_is_not_a_play_day(self):
        self.game.status = Status.DROPPED.value
        self.game._history_user = self.user
        self.game.save(update_fields=["status"])
        self._backdate_latest_history(self.play_day)

        self.assertEqual(self._entries(self.play_day), [])

    def test_repeats_style_also_gets_the_play_day(self):
        self._play(90, self.play_day)

        entries = self._entries(self.play_day, logging_style="repeats")

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["runtime_minutes"], 90)
