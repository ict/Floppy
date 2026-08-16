import logging
import time
from collections import defaultdict

import requests
from django.conf import settings
from django.core.cache import cache

import app
from app.models import MediaTypes, Sources, Status
from app.providers import services
from app.providers.igdb import ExternalGameSource, external_game
from integrations.imports import helpers
from integrations.imports.helpers import MediaImportError, MediaImportUnexpectedError

logger = logging.getLogger(__name__)

STEAM_API_BASE_URL = "https://api.steampowered.com"
IMPORT_NOTE = "Imported from Steam"

# Steam only ever reports cumulative playtime, so a play day is the difference
# between two runs. Frequent runs are what makes the resolution useful, and a
# run is only cheap if it does not re-resolve every owned game against IGDB —
# hence the appid -> IGDB id map cached here. NO_IGDB_MATCH is cached too, so
# the handful of titles IGDB doesn't know don't cost a request every run.
APPID_MAP_CACHE_PREFIX = "steam_appid_igdb"
APPID_MAP_CACHE_TIMEOUT = 60 * 60 * 24 * 30  # 30 days
NO_IGDB_MATCH_CACHE_TIMEOUT = 60 * 60 * 24 * 7  # 7 days
NO_IGDB_MATCH = "__no_igdb_match__"


def importer(steam_id, user, mode):
    """Import the user's games from Steam."""
    steam_importer = SteamImporter(steam_id, user, mode)
    return steam_importer.import_data()


class SteamImporter:
    """Class to handle importing user game data from Steam."""

    def __init__(self, steam_id, user, mode):
        """Initialize the importer with user details and mode.

        Args:
            steam_id (str): Steam user ID (64-bit SteamID) to import from
            user: Django user object to import data for
            mode (str): Import mode ("new" or "overwrite")
        """
        self.steam_id = steam_id
        self.user = user
        self.mode = mode
        self.warnings = []
        self.api_key = settings.STEAM_API_KEY

        if not self.api_key:
            msg = "Steam API key not configured in environment variables"
            raise MediaImportError(msg)

        self.existing_media = helpers.get_existing_media(user)

        self.played = 0
        self.minutes_played = 0

        self.bulk_media = defaultdict(list)

        logger.info(
            "Initialized Steam importer for Steam ID %s with mode %s",
            steam_id,
            mode,
        )

    def import_data(self):
        """Import user's Steam game library."""
        owned_games = self._get_owned_games()

        if not owned_games:
            logger.info("No games found for Steam user %s", self.steam_id)
            return {}, ""

        for game_data in owned_games:
            self._process_game(game_data)

        helpers.bulk_create_media(self.bulk_media, self.user)

        if self.played:
            logger.info(
                "Recorded %d minutes of play across %d games for user %s",
                self.minutes_played,
                self.played,
                self.user.username,
            )

        imported_counts = {
            media_type: len(media_list)
            for media_type, media_list in self.bulk_media.items()
        }

        # A run that only records playtime creates no media, so without these
        # the task result reads "No media was imported" on the very runs that
        # did the useful work.
        if self.played:
            imported_counts["playtime_games"] = self.played
            imported_counts["playtime_minutes"] = self.minutes_played

        logger.info(
            "Steam import completed for user %s: %s",
            self.user.username,
            imported_counts,
        )

        return imported_counts, "\n".join(self.warnings) if self.warnings else ""

    def _get_owned_games(self):
        """Fetch owned games from Steam API with retry logic for rate limiting."""
        url = f"{STEAM_API_BASE_URL}/IPlayerService/GetOwnedGames/v0001/"
        params = {
            "key": self.api_key,
            "steamid": self.steam_id,
            "include_appinfo": 1,
            "include_played_free_games": 1,
            "format": "json",
        }

        max_retries = 3
        base_delay = 15

        for attempt in range(max_retries):
            try:
                response = services.api_request("STEAM", "GET", url, params=params)

                if "response" not in response:
                    msg = "Invalid response from Steam API"
                    raise MediaImportError(msg)

                if "games" not in response["response"]:
                    # User might have private profile or no games
                    logger.warning(
                        "No games found in Steam response for user %s",
                        self.steam_id,
                    )
                    return []

                games = response["response"]["games"]
                logger.info(
                    "Found %d games for Steam user %s",
                    len(games),
                    self.steam_id,
                )
                return games  # noqa: TRY300

            except requests.HTTPError as e:
                if e.response.status_code == requests.codes.too_many_requests:
                    if attempt < max_retries - 1:
                        delay = base_delay * (2**attempt)
                        logger.warning(
                            "Steam API rate limited (429). "
                            "Retrying in %d seconds (attempt %d/%d)",
                            delay,
                            attempt + 1,
                            max_retries,
                        )
                        time.sleep(delay)
                        continue
                    msg = "Steam API rate limit exceeded. Please try again later."
                    raise MediaImportError(msg) from e
                if e.response.status_code == requests.codes.forbidden:
                    msg = "Steam profile is private or invalid"
                    raise MediaImportError(msg) from e
                if e.response.status_code == requests.codes.bad_request:
                    msg = "Bad request to Steam API. Please check the Steam ID."
                    raise MediaImportError(msg) from e
                if e.response.status_code == requests.codes.unauthorized:
                    msg = "Invalid Steam API key"
                    raise MediaImportError(msg) from e
                msg = f"Steam API error: {e.response.status_code}"
                raise MediaImportError(msg) from e

        msg = "Steam API request failed after all retries"
        raise MediaImportUnexpectedError(msg)

    def _process_game(self, game_data):
        """Process a single game from Steam API response."""
        appid = str(game_data["appid"])
        name = game_data.get("name", f"Unknown Game {appid}")
        playtime_forever = game_data.get("playtime_forever", 0)  # in minutes
        playtime_2weeks = game_data.get("playtime_2weeks", 0)  # in minutes

        try:
            media_id = self._igdb_id_for_appid(appid, name)

            if media_id is None:
                # Skip games that can't be matched to IGDB
                logger.debug(
                    "Skipping Steam game %s (appid: %s) - no IGDB match found",
                    name,
                    appid,
                )
                self.warnings.append(
                    f"{name} ({appid}): Couldn't find a match in {Sources.IGDB.label}",
                )
                return

            existing = self.existing_media[MediaTypes.GAME.value][
                Sources.IGDB.value
            ].get(media_id)
            if existing:
                # Playtime is applied in both modes: a Steam playtime increase
                # is new information, not a value of the user's to clobber.
                # Decreases are ignored, so manually raised playtime survives.
                self._apply_playtime(existing, playtime_forever, playtime_2weeks)
            else:
                igdb_game = self._fetch_igdb_metadata(media_id, name)
                item, _ = app.models.Item.objects.get_or_create(
                    media_id=media_id,
                    source=Sources.IGDB.value,
                    media_type=MediaTypes.GAME.value,
                    defaults={
                        "title": igdb_game["title"],
                        "image": igdb_game["image"],
                    },
                )
                game = app.models.Game(
                    item=item,
                    user=self.user,
                    status=self._determine_game_status(
                        playtime_forever, playtime_2weeks
                    ),
                    score=None,
                    progress=playtime_forever,
                    notes=IMPORT_NOTE,
                    start_date=None,
                    end_date=None,
                )

                self.bulk_media[MediaTypes.GAME.value].append(game)

        except services.ProviderAPIError as e:
            msg = str(e).lower()
            is_not_found = "game with id" in msg and "not found" in msg
            if not is_not_found:
                # still raise all other errors
                raise

            logger.debug(
                "Skipping Steam game %s (appid: %s) - IGDB not found: %s",
                name,
                appid,
                e,
            )
            self.warnings.append(
                f"{name} ({appid}): Couldn't find a match in {Sources.IGDB.label}"
            )

        except (ValueError, KeyError, TypeError) as e:
            logger.warning("Failed to process Steam game %s (%s): %s", name, appid, e)
            self.warnings.append(f"{name} ({appid}): {e!s}")

    def _determine_game_status(self, playtime_forever, playtime_2weeks):
        """Determine game status based on Steam playtime data.

        Args:
            playtime_forever (int): Total playtime in minutes
            playtime_2weeks (int): Playtime in last 2 weeks in minutes

        Returns:
            str: Status value from Status choices
        """
        # Games with no playtime are considered "Planning"
        if playtime_forever == 0:
            return Status.PLANNING.value

        # Games played in the last 2 weeks are "In Progress"
        if playtime_2weeks > 0:
            return Status.IN_PROGRESS.value

        # Games with total playtime but no recent activity are "On Hold"
        return Status.PAUSED.value

    def _apply_playtime(self, game, playtime_forever, playtime_2weeks):
        """Record the playtime a tracked game gained since the last run.

        The save is deliberately per-game rather than a bulk update: only a
        real save writes the ``HistoricalGame`` row that the history and
        statistics builders read a play day out of. A run that finds nothing
        new writes nothing, so history stays free of empty entries.
        """
        previous = game.progress or 0
        delta = playtime_forever - previous

        # Status is only ever touched on real activity, or to retire a game
        # from "In progress" once Steam reports no play in the last 2 weeks.
        # Anything else is the user's own filing and stays as they left it.
        stale_in_progress = (
            game.status == Status.IN_PROGRESS.value and not playtime_2weeks
        )
        new_status = game.status
        # Conscious choice: User manually set status to Completed/Dropped, we should not change it
        if (delta > 0 or stale_in_progress) and game.status not in {
            Status.COMPLETED.value,
            Status.DROPPED.value,
        }:
            new_status = self._determine_game_status(
                playtime_forever or previous,
                playtime_2weeks,
            )

        update_fields = []
        if delta > 0:
            game.progress = playtime_forever
            update_fields.append("progress")
        if new_status != game.status:
            game.status = new_status
            update_fields.append("status")

        if not update_fields:
            return

        # Media.save() would fetch this from the DB per game otherwise.
        game._history_user = self.user
        game.save(update_fields=update_fields)

        if delta > 0:
            self.played += 1
            self.minutes_played += delta
            logger.info(
                "%s: +%d minutes (%d total) for user %s",
                game.item.title,
                delta,
                playtime_forever,
                self.user.username,
            )

    def _igdb_id_for_appid(self, steam_appid, game_name):
        """Resolve a Steam appid to an IGDB id, caching both hit and miss.

        Returns the IGDB id as a string, or None when IGDB doesn't know the
        appid. The cache is what keeps a run that only needs to notice new
        playtime from costing one IGDB request per owned game.
        """
        cache_key = f"{APPID_MAP_CACHE_PREFIX}_{steam_appid}"
        cached = cache.get(cache_key)

        if cached == NO_IGDB_MATCH:
            return None
        if cached:
            return cached

        igdb_game_id = external_game(steam_appid, ExternalGameSource.STEAM)

        if not igdb_game_id:
            cache.set(cache_key, NO_IGDB_MATCH, NO_IGDB_MATCH_CACHE_TIMEOUT)
            return None

        media_id = str(igdb_game_id)
        cache.set(cache_key, media_id, APPID_MAP_CACHE_TIMEOUT)
        logger.debug(
            "Matched Steam game %s (appid: %s) with IGDB ID %s via external_game",
            game_name,
            steam_appid,
            media_id,
        )
        return media_id

    def _fetch_igdb_metadata(self, media_id, game_name):
        """Fetch the title and image for a game about to be created."""
        game_details = services.get_media_metadata(
            MediaTypes.GAME.value,
            media_id,
            Sources.IGDB.value,
        )
        return {
            "title": game_details.get("title", game_name),
            "image": game_details["image"],
        }
