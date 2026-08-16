"""Cache-key constants, key-derivation utilities, and low-level helpers for the History cache."""

import logging
import sys
from datetime import datetime, timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from app.models import MediaTypes, Music

logger = logging.getLogger(__name__)


class UnsupportedHistoryMediaTypeError(ValueError):
    """Raised when a history API media-type filter is unknown."""

    def __init__(self, token):
        """Build an error containing the rejected token."""
        super().__init__(f"Unsupported history media type: {token}")


# ── Constants ────────────────────────────────────────────────────────────────


def _coerce_timedelta(value, default):
    if value is None:
        return default
    if isinstance(value, timedelta):
        return value
    try:
        return timedelta(seconds=int(value))
    except (TypeError, ValueError):
        return default


# Bumped past upstream's 21: episode entries now carry `poster_wide` and manual
# episodes resolve to their own still, and games get a per-day play entry from
# HistoricalGame playtime gains, so day blobs cached under v21 hold stale
# posters and the old whole-row game entry.
HISTORY_CACHE_VERSION = 22
HISTORY_INDEX_PREFIX = f"history_index_v{HISTORY_CACHE_VERSION}"
HISTORY_DAY_PREFIX = f"history_day_v{HISTORY_CACHE_VERSION}"
HISTORY_CACHE_PREFIX = HISTORY_INDEX_PREFIX
HISTORY_CACHE_TIMEOUT = 60 * 60 * 6  # 6 hours for the history index
HISTORY_DAY_CACHE_TIMEOUT = getattr(settings, "HISTORY_DAY_CACHE_TIMEOUT", None)
HISTORY_STALE_AFTER = _coerce_timedelta(
    getattr(settings, "HISTORY_CACHE_STALE_AFTER", None),
    timedelta(hours=1),
)
HISTORY_DAYS_PER_PAGE = 30
HISTORY_ENTRIES_PER_DAY_PAGE = 30
HISTORY_WARM_DAYS = getattr(settings, "HISTORY_CACHE_WARM_DAYS", 0)
HISTORY_COLD_MISS_WARM_DAYS = getattr(
    settings,
    "HISTORY_CACHE_COLD_MISS_WARM_DAYS",
    HISTORY_DAYS_PER_PAGE,
)
HISTORY_REFRESH_LOCK_PREFIX = f"history_refresh_lock_v{HISTORY_CACHE_VERSION}"
HISTORY_REFRESH_LOCK_MAX_AGE = timedelta(minutes=5)  # safety to clear stuck locks
HISTORY_COVERAGE_REPAIR_PREFIX = f"history_day_coverage_v{HISTORY_CACHE_VERSION}"
HISTORY_COVERAGE_REPAIR_BATCH_SIZE = getattr(
    settings,
    "HISTORY_COVERAGE_REPAIR_BATCH_SIZE",
    120,
)
HISTORY_COVERAGE_REPAIR_LOCK_TTL = getattr(
    settings,
    "HISTORY_COVERAGE_REPAIR_LOCK_TTL",
    60 * 30,
)

DAY_KEY_LENGTH = 8  # length of a YYYYMMDD day key string


def apply_history_entry_cap(history_days, cap):
    """Truncate each day's entries to `cap`, annotating entry_count/entries_truncated.

    A day's raw entry count is unbounded (imports, binge sessions, frequent
    podcast scrobbles), so every history read path that returns per-day
    entries must cap them before serialization — shared here so the windowed
    API path and the flat/date-filtered bypass path stay in sync (#1004).
    """
    total_entries = 0
    for day_payload in history_days:
        entries = day_payload.get("entries", [])
        entry_count = len(entries)
        total_entries += entry_count
        if entry_count > cap:
            day_payload["entries"] = entries[:cap]
        day_payload["entry_count"] = entry_count
        day_payload["entries_truncated"] = entry_count > cap
    return total_entries


_HISTORY_MEDIA_TYPE_ALIASES = {
    "show": MediaTypes.TV.value,
    "shows": MediaTypes.TV.value,
    "tvs": MediaTypes.TV.value,
    "episodes": MediaTypes.EPISODE.value,
    "movies": MediaTypes.MOVIE.value,
    "animes": MediaTypes.ANIME.value,
    "mangas": MediaTypes.MANGA.value,
    "games": MediaTypes.GAME.value,
    "books": MediaTypes.BOOK.value,
    "comics": MediaTypes.COMIC.value,
    "boardgames": MediaTypes.BOARDGAME.value,
    "board_games": MediaTypes.BOARDGAME.value,
    "musics": MediaTypes.MUSIC.value,
    "podcasts": MediaTypes.PODCAST.value,
}


def normalize_history_media_type_tokens(values):
    """Normalize history media-type values without expanding TV aliases."""
    if values is None:
        return None
    if isinstance(values, str):
        values = [values]

    normalized = set()
    for value in values:
        for raw_token in str(value or "").split(","):
            token = raw_token.strip().lower()
            if not token:
                continue
            canonical = _HISTORY_MEDIA_TYPE_ALIASES.get(token, token)
            if canonical not in {media_type.value for media_type in MediaTypes}:
                raise UnsupportedHistoryMediaTypeError(token)
            normalized.add(canonical)
    return normalized


def expand_history_media_types(values):
    """Return the concrete history entry types represented by a filter."""
    normalized = normalize_history_media_type_tokens(values)
    if normalized is None:
        return None
    expanded = set(normalized)
    if MediaTypes.TV.value in normalized:
        expanded.update(
            {
                MediaTypes.TV.value,
                MediaTypes.SEASON.value,
                MediaTypes.EPISODE.value,
            },
        )
    return expanded


# ── Query helpers ─────────────────────────────────────────────────────────────


def _music_history_user_q(user):
    user_id = getattr(user, "id", user)
    owned_music_ids = Music.objects.filter(user_id=user_id).values("id")
    return models.Q(history_user_id=user_id) | (
        models.Q(history_user__isnull=True) & models.Q(id__in=owned_music_ids)
    )


def game_play_minutes(user, day_start, day_end):
    """Return the playtime each game gained on one day.

    A Game row only ever carries lifetime playtime, so a day of play exists
    solely as the difference between two ``HistoricalGame`` revisions — the
    same shape the music and podcast history branches rely on. Result maps
    game id to ``{"minutes", "played_at"}``, where ``played_at`` is the last
    revision of the day.

    Two kinds of rows are deliberately not play:
    - creation rows, and every later row of a game created that same day: the
      playtime a game arrives with is an imported backlog, and the importer's
      own entry already accounts for it;
    - rows where progress did not increase (a status change, a manual edit).
    """
    from django.apps import apps

    HistoricalGame = apps.get_model("app", "HistoricalGame")
    Game = apps.get_model("app", "Game")

    user_q = models.Q(history_user=user) | models.Q(history_user__isnull=True)
    day_game_ids = set(
        HistoricalGame.objects.filter(
            user_q,
            history_type="~",
            history_date__gte=day_start,
            history_date__lt=day_end,
        ).values_list("id", flat=True)
    )
    if not day_game_ids:
        return {}

    owned_ids = set(
        Game.objects.filter(id__in=day_game_ids, user=user).values_list("id", flat=True)
    )
    if not owned_ids:
        return {}

    revisions = {}
    for row in (
        HistoricalGame.objects.filter(
            id__in=owned_ids,
            history_date__lt=day_end,
        )
        .values("id", "history_type", "history_date", "progress")
        .order_by("id", "history_date", "history_id")
    ):
        revisions.setdefault(row["id"], []).append(row)

    played = {}
    for game_id, rows in revisions.items():
        created_at = rows[0]["history_date"] if rows else None
        if created_at and day_start <= created_at < day_end:
            continue

        previous = None
        for row in rows:
            progress = row["progress"] or 0
            gained = progress - previous if previous is not None else 0
            previous = progress
            if gained <= 0 or not (day_start <= row["history_date"] < day_end):
                continue
            entry = played.setdefault(game_id, {"minutes": 0, "played_at": None})
            entry["minutes"] += gained
            entry["played_at"] = row["history_date"]

    return played


# ── Cache key functions ───────────────────────────────────────────────────────


def _cache_key(user_id: int, logging_style: str) -> str:
    return f"{HISTORY_CACHE_PREFIX}_{user_id}_{logging_style or 'repeats'}"


def _typed_history_index_key(user_id: int, logging_style: str, media_types) -> str:
    """Return a cache key for an index narrowed to concrete media types."""
    signature = ",".join(sorted(media_types))
    return f"{_cache_key(user_id, logging_style)}_types_{signature}"


def _typed_history_index_registry_key(user_id: int, logging_style: str) -> str:
    """Return the registry key used to invalidate typed history indexes."""
    return f"{_cache_key(user_id, logging_style)}_typed_registry"


def _refresh_lock_key(user_id: int, logging_style: str) -> str:
    return f"{HISTORY_REFRESH_LOCK_PREFIX}_{user_id}_{logging_style or 'repeats'}"


def _coverage_repair_key(user_id: int, logging_style: str) -> str:
    return f"{HISTORY_COVERAGE_REPAIR_PREFIX}_{user_id}_{logging_style or 'repeats'}"


def _day_cache_key(user_id: int, logging_style: str, day_key: str) -> str:
    return f"{HISTORY_DAY_PREFIX}_{user_id}_{logging_style or 'repeats'}_{day_key}"


# ── Day key functions ─────────────────────────────────────────────────────────


def _day_key_for_date(day_value):
    return day_value.strftime("%Y%m%d")


def _date_from_day_key(day_key: str):
    return datetime.strptime(day_key, "%Y%m%d").date()  # noqa: DTZ007  # date-only value; no timezone applies


def _day_key_from_value(value):
    if value is None:
        return None
    if isinstance(value, (int, bytes)):
        try:
            value = value.decode() if isinstance(value, bytes) else str(value)
        except Exception:
            return None
    if isinstance(value, str):
        value = value.strip().strip("'").strip('"')
        if value.isdigit() and len(value) == DAY_KEY_LENGTH:
            return value
        try:
            return _day_key_for_date(datetime.strptime(value, "%Y-%m-%d").date())  # noqa: DTZ007  # date-only value; no timezone applies
        except ValueError:
            return None
    if isinstance(value, datetime):
        localized = _localize_datetime(value)
        if localized:
            return _day_key_for_date(localized.date())
        return None
    if hasattr(value, "strftime"):
        return _day_key_for_date(value)
    return None


def history_day_key(value):
    """Return the history day key."""
    return _day_key_from_value(value)


def history_day_keys_for_range(start_dt, end_dt):
    """Return the history day keys for range."""
    if not start_dt or not end_dt:
        return []
    start_local = _localize_datetime(start_dt)
    end_local = _localize_datetime(end_dt)
    if not start_local or not end_local:
        return []
    start_date = start_local.date()
    end_date = end_local.date()
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    day_count = (end_date - start_date).days + 1
    return [
        _day_key_for_date(start_date + timedelta(days=offset))
        for offset in range(day_count)
    ]


# ── Logging style ─────────────────────────────────────────────────────────────


def _normalize_logging_style(logging_style, user=None):
    if logging_style in ("sessions", "repeats"):
        return logging_style
    if user is not None:
        return getattr(user, "game_logging_style", "repeats")
    return "repeats"


# ── Diagnostics ───────────────────────────────────────────────────────────────


def _get_rss_kb():
    try:
        import resource
    except Exception:
        return None
    try:
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return rss // 1024 if sys.platform == "darwin" else rss
    except Exception:
        return None


# ── Timezone / datetime ───────────────────────────────────────────────────────


def _localize_datetime(value):
    """Convert a datetime to the current timezone if possible."""
    if value is None:
        return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return timezone.localtime(value)


# ── Genre helpers ─────────────────────────────────────────────────────────────


def _coerce_genre_list(value):
    """Normalize a genre field (string, dict, or list) into a list of strings."""

    def _coerce_one(v):
        if not v:
            return None
        if isinstance(v, str):
            return v
        if isinstance(v, dict):
            return v.get("name") or v.get("tag") or v.get("label")
        return str(v)

    if not value:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        coerced = _coerce_one(value)
        return [coerced] if coerced else []
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            coerced = _coerce_one(v)
            if coerced:
                out.append(coerced)
        return out
    coerced = _coerce_one(value)
    return [coerced] if coerced else []


def _resolve_genres(*items):
    """Pick the first usable genres value from the provided items."""
    for item in items:
        if not item:
            continue
        genres = getattr(item, "genres", None)
        if genres:
            return _coerce_genre_list(genres)
    return []


def _resolve_implied_genres(*items):
    """Pick the first usable implied-genres value from the provided items."""
    for item in items:
        if not item:
            continue
        implied_genres = getattr(item, "implied_genres", None)
        if implied_genres:
            return _coerce_genre_list(implied_genres)
    return []


def _resolve_music_genres(album=None, artist=None, track=None):
    if album and album.genres:
        return _coerce_genre_list(album.genres)
    if artist and artist.genres:
        return _coerce_genre_list(artist.genres)
    if track and track.genres:
        return _coerce_genre_list(track.genres)
    return []
