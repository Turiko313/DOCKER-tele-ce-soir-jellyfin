from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import logging
import signal
import sys
import threading

from .config import Config, ExtensionError, atomic_json, evening_window
from .guide import GuideCache, Programme
from .jellyfin import Jellyfin
from .matching import Match, Matcher
from .locking import instance_lock
from .lookup import MetadataLookup
from .reporting import log_report, log_startup, read_report
from .series import EpisodeMatcher

LOG = logging.getLogger(__name__)


def resolve_programme(programme: Programme, matcher: Matcher, lookup: MetadataLookup | None, approximate_matching: bool = True) -> tuple[Match | None, str]:
    match, reason = matcher.match(programme)
    if programme.youth_only:
        # Never promote a generic youth listing through a fuzzy or remote hit.
        return match, reason
    if reason in {"correspondances manuelles contradictoires", "identifiants différents", "réalisateur différent"}:
        return match, reason
    if programme.repeat_year and not (programme.year or programme.provider_ids or programme.directors):
        if match and match.method == "manuel":
            return match, reason
        confirmed = matcher.match_repeat(programme)
        if confirmed:
            return confirmed, ""
        if match and match.movie.get("ProductionYear") != programme.repeat_year:
            return None, "année de rediffusion non confirmée"
        if match and matcher.directors(match.movie):
            return None, "réalisateur de rediffusion non confirmé"
    unverified_genre = programme.genre_only and not programme.year and not programme.provider_ids
    if unverified_genre and (not match or match.method != "manuel"):
        # A unique owned title is not a unique work globally (e.g. Addams 1991
        # versus the owned 2019 animation). Confirm the work before ownership.
        return lookup.match(programme) if lookup else (None, "identité à confirmer")
    if not match and reason in {"absent", "titre ambigu", "année différente"} and not programme.provider_ids and lookup:
        match, reason = lookup.match(programme)
    if not match and reason in {"absent", "métadonnées non concluantes"} and approximate_matching:
        approximate, approximate_reason = matcher.match_approximate(programme)
        if approximate:
            match, reason = approximate, ""
        elif approximate_reason == "titre ambigu":
            reason = approximate_reason
    return match, reason


def run_once(config: Config, dry_run: bool = False, now: datetime | None = None, *, force_details: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    start, end = evening_window(now, config)
    guide, used_fallback = GuideCache(config).load(now, start, end)
    client = Jellyfin(config)
    server_id, version = client.server_identity()
    movies = client.movies()
    matcher = Matcher(movies, config.title_overrides)
    lookup = MetadataLookup(config, client, matcher, now) if config.metadata_lookup else None
    matches, skipped = [], []
    for programme in guide.movies:
        match, reason = resolve_programme(programme, matcher, lookup, config.approximate_matching)
        if match:
            matches.append(match)
        else:
            skipped.append({"title": programme.title, "channel": programme.channel_name, "reason": reason,
                            "animated": programme.animated,
                            "channel_id": programme.channel_id, "year": programme.year, "genre_only": programme.genre_only,
                            "start": programme.start.astimezone(start.tzinfo).isoformat(),
                            "suggestions": matcher.suggestions(programme)})
    # Finish all reads before touching the collection. A failed series page
    # must not replace a mixed collection with a partial film-only selection.
    episodes, skipped_episodes = [], []
    if config.include_series and guide.episodes:
        series = EpisodeMatcher(client)
        for slot in guide.episodes:
            episode, reason = series.match(slot)
            row = {"series": slot.title, "tv_subtitle": slot.subtitle, "channel": slot.channel_name,
                   "animated": slot.animated,
                   "channel_id": slot.channel_id, "start": slot.start.astimezone(start.tzinfo).isoformat(),
                   "season": slot.season, "number": slot.number}
            if episode:
                row.update(jellyfin_id=episode["Id"], title=episode.get("Name"), match_method=reason,
                           season=slot.season if slot.season is not None else episode.get("ParentIndexNumber"),
                           number=slot.number or episode.get("IndexNumber"))
                episodes.append(row)
            else:
                skipped_episodes.append(dict(row, reason=reason))
    movie_ids = list(dict.fromkeys(m.movie["Id"] for m in matches))
    episode_ids = list(dict.fromkeys(row["jellyfin_id"] for row in episodes))
    desired = movie_ids + episode_ids
    collection_id = client.collection(server_id, desired, dry_run)
    changes = client.sync(collection_id, desired, dry_run)
    report = {
        "updated_at": now.isoformat(),
        "evening": start.date().isoformat(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "timezone": config.timezone,
        "jellyfin_version": version,
        "dry_run": dry_run,
        "cached_guide_fallback": used_fallback,
        "metadata_lookup_enabled": bool(lookup),
        "tmdb_enabled": bool(lookup and config.tmdb_token),
        "approximate_matching_enabled": config.approximate_matching,
        "metadata_lookup_requests": lookup.requests if lookup else 0,
        "tmdb_requests": lookup.tmdb_requests if lookup else 0,
        "metadata_lookup_cache_hits": lookup.cache_hits if lookup else 0,
        "cached_metadata_fallback": lookup.used_fallback if lookup else False,
        "library_movie_count": len(matcher.movies),
        "guide_movie_count": len(guide.movies),
        "guide_genre_only_count": sum(p.genre_only for p in guide.movies),
        "covered_channel_count": len(guide.covered_channels),
        "collection_movie_count": len(movie_ids),
        "include_series": config.include_series,
        "include_cartoons": config.include_cartoons,
        "animated_movie_count": sum(p.animated for p in guide.movies),
        "animated_episode_count": sum(p.animated for p in guide.episodes),
        "matched_animation_count": sum(m.programme.animated for m in matches) + sum(e["animated"] for e in episodes),
        "guide_episode_count": len(guide.episodes),
        "collection_episode_count": len(episode_ids),
        "collection_item_count": len(desired),
        "episodes": episodes,
        "skipped_episodes": skipped_episodes,
        "matched_broadcast_count": len(matches),
        "skipped_reason_counts": dict(Counter(p["reason"] for p in skipped)),
        "changes": changes,
        "broadcasts": [
            {"title": m.movie["Name"], "jellyfin_id": m.movie["Id"], "tv_title": m.programme.title,
             "animated": m.programme.animated,
             "channel": m.programme.channel_name, "channel_id": m.programme.channel_id,
             "start": m.programme.start.astimezone(start.tzinfo).isoformat(), "match_method": m.method,
             "year": m.movie.get("ProductionYear"), "title_similarity": m.score, "genre_only": m.programme.genre_only}
            for m in matches
        ],
        "skipped": skipped,
    }
    report_path = config.data_dir / ("preview.json" if dry_run else "report.json")
    previous = read_report(report_path)
    atomic_json(report_path, report)
    log_report(report, previous, report_path, force_details)
    return report


def healthcheck(config: Config) -> int:
    try:
        status = json.loads((config.data_dir / "health.json").read_text(encoding="utf-8"))
        age = datetime.now(timezone.utc).timestamp() - float(status["checked_at"])
        return 0 if status["ok"] and age < config.interval_seconds * 3 + 120 else 1
    except (OSError, ValueError, KeyError, TypeError):
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Films de ta médiathèque diffusés à la télé ce soir.")
    parser.add_argument("--once", action="store_true", help="Effectue une seule synchronisation.")
    parser.add_argument("--dry-run", action="store_true", help="Simule une synchronisation sans écrire dans Jellyfin.")
    parser.add_argument("--healthcheck", action="store_true", help="Vérifie le dernier passage du service.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    try:
        config = Config.load()
    except (ExtensionError, ValueError, KeyError) as error:
        LOG.error("%s", error)
        return 1
    if args.healthcheck:
        return healthcheck(config)
    stop = threading.Event()
    def request_stop(signum, _frame):
        LOG.info("Arrêt demandé (%s).", signal.Signals(signum).name)
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)
    try:
        with instance_lock(config.data_dir):
            log_startup(config, "simulation" if args.dry_run else ("passage unique" if args.once else "service continu"))
            first_pass = True
            while not stop.is_set():
                success = False
                try:
                    run_once(config, args.dry_run, force_details=first_pass)
                    success = True
                    first_pass = False
                except Exception as error:
                    # Redact the secret even for unexpected exception messages.
                    message = str(error).replace(config.api_key, "[clé masquée]")
                    if config.tmdb_token:
                        message = message.replace(config.tmdb_token, "[jeton masqué]")
                    LOG.error("%s : %s", type(error).__name__, message)
                    if not args.once and not args.dry_run:
                        LOG.info("Nouvelle tentative automatique dans %d seconde(s).", config.interval_seconds)
                if not args.dry_run:
                    atomic_json(config.data_dir / "health.json", {"ok": success, "checked_at": datetime.now(timezone.utc).timestamp()})
                if args.once or args.dry_run:
                    return 0 if success else 1
                stop.wait(config.interval_seconds)
    except ExtensionError as error:
        LOG.error("%s", error)
        return 1
    LOG.info("Service arrêté.")
    return 0
