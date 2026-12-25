from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET
import zipfile

from cesoir.app import main, resolve_programme, run_once
from cesoir.config import Config, ExtensionError, atomic_json, evening_window
from cesoir.guide import GuideCache, Programme, normalize, parse_guide, xmltv_datetime
from cesoir.jellyfin import Jellyfin
from cesoir.locking import instance_lock
from cesoir.matching import Matcher
from cesoir.lookup import MetadataLookup
from cesoir.reporting import log_startup

A, B, C = "a" * 32, "b" * 32, "c" * 32
NOW = datetime(2026, 10, 25, 14, 0, tzinfo=timezone.utc)
KEY = "unittest000000000000000000000000"
TEMP_ROOT = Path(os.environ.get("TEST_TEMP_DIR", str(Path(__file__).resolve().parent / "temporary")))
TEMP_ROOT.mkdir(parents=True, exist_ok=True)


def config(data: Path, **kwargs) -> Config:
    kwargs.setdefault("metadata_lookup", False)
    return Config("http://127.0.0.1:8096", KEY, data_dir=data, **kwargs)


def movie(mid=A, title="Le Cinéma des étoiles", year=2001, **kwargs):
    return {"Id": mid, "Name": title, "ProductionYear": year, "Type": "Movie", **kwargs}


def programme(title="Le Cinéma des étoiles", year=2001, providers=None):
    return Programme(title, (title,), "TF1.fr", "TF1", xmltv_datetime("20261025211000 +0100"), year, providers or {})


def guide_xml(title="Le Cinéma des étoiles", category="Film", day="20261025", extra=""):
    title = title.replace("&", "&amp;")
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE tv SYSTEM "xmltv.dtd">
<tv><channel id="TF1.fr"><display-name>TF1</display-name></channel>
<programme start="{day}211000 +0100" stop="{day}231000 +0100" channel="TF1.fr">
<title lang="fr">{title}</title><date>2001</date><category>{category}</category>{extra}</programme></tv>'''.encode()


class TimeTests(unittest.TestCase):
    def test_after_midnight_keeps_previous_evening(self):
        cfg = config(Path("unused"))
        start, end = evening_window(datetime(2026, 10, 26, 0, 30, tzinfo=timezone.utc), cfg)
        self.assertEqual(start.isoformat(), "2026-10-25T20:00:00+01:00")
        self.assertEqual(end.isoformat(), "2026-10-26T04:00:00+01:00")

    def test_end_switches_to_next_evening(self):
        start, _ = evening_window(datetime(2026, 10, 26, 3, 0, tzinfo=timezone.utc), config(Path("unused")))
        self.assertEqual(start.date().isoformat(), "2026-10-26")

    def test_summer_and_winter_offsets(self):
        cfg = config(Path("unused"))
        self.assertEqual(evening_window(datetime(2026, 7, 1, tzinfo=timezone.utc), cfg)[0].utcoffset().total_seconds(), 7200)
        self.assertEqual(evening_window(NOW, cfg)[0].utcoffset().total_seconds(), 3600)

    def test_xmltv_utc_default_and_explicit_offsets(self):
        self.assertEqual(xmltv_datetime("202610252100 +0200"), xmltv_datetime("20261025190000 +0000"))
        self.assertEqual(xmltv_datetime("20261025210000").utcoffset().total_seconds(), 0)
        with self.assertRaises(ValueError):
            xmltv_datetime("20261025210000 +0199")


class GuideTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.cfg = config(Path(self.temporary.name))
        self.path = self.cfg.data_dir / "source.xml"
        self.start, self.end = evening_window(NOW, self.cfg)

    def parse(self, xml):
        self.path.write_bytes(xml)
        return parse_guide(self.path, self.cfg, self.start, self.end)

    def test_movie_categories_and_series_exclusion(self):
        self.assertEqual(len(self.parse(guide_xml(category="Cinéma")).movies), 1)
        self.assertEqual(len(self.parse(guide_xml(category="Téléfilm dramatique")).movies), 1)
        self.assertEqual(len(self.parse(guide_xml(category="Série TV")).movies), 0)
        self.assertEqual(len(self.parse(guide_xml(category="Magazine de cinéma")).movies), 0)
        self.assertEqual(len(self.parse(guide_xml(extra='<episode-num system="xmltv_ns">1.2.</episode-num>')).movies), 0)
        self.cfg = replace(self.cfg, include_tv_movies=False)
        self.assertEqual(len(self.parse(guide_xml(category="Téléfilm")).movies), 0)

    def test_youth_feature_requires_confirmed_local_year_and_director(self):
        xml = guide_xml(category="Jeunesse", extra="<credits><director>Éva Roy</director></credits>")
        feature, = self.parse(xml).movies
        director = [{"Name": "Eva Roy", "Type": "Director"}]
        lookup = Mock()
        match, _ = resolve_programme(feature, Matcher([movie(People=director)]), lookup)
        self.assertEqual(match.movie["Id"], A)
        for other in (movie(), movie(year=None, People=director), movie(year=2002, People=director),
                      movie(People=[{"Name": "Eva Roy", "Type": "Actor"}]),
                      movie(People=[{"Name": "Jean Brun", "Type": "Director"}]),
                      movie(title="Le Cinéma des étoile", People=director)):
            with self.subTest(other=other):
                self.assertIsNone(resolve_programme(feature, Matcher([other]), lookup)[0])
        lookup.match.assert_not_called()

    def test_youth_feature_id_cannot_override_conflicting_credits(self):
        xml = guide_xml(category="Jeunesse", extra=(
            '<credits><director>Éva Roy</director></credits><uniqueid system="tmdb">42</uniqueid>'))
        feature, = self.parse(xml.replace(b"231000", b"221000")).movies
        director = [{"Name": "Eva Roy", "Type": "Director"}]
        for year, people in ((2002, director), (2001, [])):
            matcher = Matcher([movie(year=year, People=people, ProviderIds={"Tmdb": "42"})])
            self.assertIsNone(resolve_programme(feature, matcher, None)[0])

    def test_youth_category_does_not_turn_other_shows_into_films(self):
        xml = guide_xml(category="Jeunesse", extra="<credits><director>Éva Roy</director></credits>")
        for other in (guide_xml(category="Jeunesse"), xml.replace(b"<date>2001</date>", b""),
                      xml.replace(b"231000", b"220900"), xml.replace(b' stop="20261025231000 +0100"', b""),
                      xml.replace(b"Jeunesse", b"Magazine jeunesse"),
                      xml.replace(b"Jeunesse", b"Jeunesse</category><category>Jeu"),
                      xml.replace(b"</title>", b" S02E03</title>"),
                      xml.replace(b"</title>", b"</title><sub-title>Partie 2</sub-title>"),
                      xml.replace(b"</title>", b"</title><episode-num>3</episode-num>")):
            with self.subTest(xml=other):
                self.assertFalse(self.parse(other).movies)
        self.assertEqual(len(self.parse(guide_xml(category="Films jeunesse")).movies), 1)

    def test_empty_valid_evening_is_distinct_from_missing_guide(self):
        guide = self.parse(guide_xml(category="Série"))
        self.assertEqual(guide.slot_count, 1)
        self.assertFalse(guide.movies)
        with self.assertRaises(ExtensionError):
            self.parse(guide_xml(day="20261024"))

    def test_invalid_or_unknown_channels_rejected(self):
        self.cfg = replace(self.cfg, channels=("Wrong.fr",))
        with self.assertRaisesRegex(ExtensionError, "inconnus"):
            self.parse(guide_xml())
        self.cfg = replace(self.cfg, channels=())
        with self.assertRaisesRegex(ExtensionError, "horaire"):
            self.parse(guide_xml().replace(b"20261025211000", b"not-a-time"))

    def test_bounds_include_start_exclude_end_and_include_second_half(self):
        xml = guide_xml().decode().replace("</tv>", '''
<programme start="20261026033000 +0100" channel="TF1.fr"><title>Suite</title><category>Film</category></programme>
<programme start="20261026040000 +0100" channel="TF1.fr"><title>Trop tard</title><category>Film</category></programme>
<programme start="20261025200000 +0100" channel="TF1.fr"><title>Début</title><category>Film</category></programme>
</tv>''')
        guide = self.parse(xml.encode())
        self.assertEqual([p.title for p in guide.movies], ["Début", "Le Cinéma des étoiles", "Suite"])

    def test_external_ids(self):
        guide = self.parse(guide_xml(extra='<url>https://www.imdb.com/title/tt1234567/</url><url>https://www.themoviedb.org/movie/123</url>'))
        self.assertEqual(guide.movies[0].provider_ids, {"imdb": "tt1234567", "tmdb": "123"})

    def test_gzip_zip_and_plain_downloads(self):
        xml = guide_xml()
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, "w") as archive:
            archive.writestr("guide.xml", xml)
        cache = GuideCache(self.cfg)
        for raw in (xml, gzip.compress(xml), zipped.getvalue()):
            response = io.BytesIO(raw)
            class Opener:
                def open(self, *_args, **_kwargs):
                    return response
            with patch("cesoir.guide.urllib.request.build_opener", return_value=Opener()):
                cache._download(self.path)
            self.assertEqual(self.path.read_bytes(), xml)

    def test_unsafe_xml_and_oversized_xml_rejected(self):
        with self.assertRaises(ExtensionError):
            GuideCache._copy_xml(io.BytesIO(b'<!DOCTYPE tv [<!ENTITY x "test">]><tv/>'), self.path)
        with patch("cesoir.guide.MAX_XML", 10):
            with self.assertRaises(ExtensionError):
                GuideCache._copy_xml(io.BytesIO(guide_xml()), self.path)

    def test_bad_refresh_preserves_valid_cache(self):
        cache = GuideCache(self.cfg)
        cache.path.write_bytes(guide_xml())
        atomic_json(cache.meta, {"url": self.cfg.guide_url, "downloaded_at": NOW.timestamp() - 13 * 3600})
        def invalid_download(destination):
            destination.write_bytes(b"<tv/>")
        with patch.object(cache, "_download", side_effect=invalid_download):
            result, fallback = cache.load(NOW, self.start, self.end)
        self.assertTrue(fallback)
        self.assertEqual(len(result.movies), 1)
        self.assertEqual(cache.path.read_bytes(), guide_xml())

    def test_old_or_changed_source_cache_cannot_be_used(self):
        cache = GuideCache(self.cfg)
        cache.path.write_bytes(guide_xml())
        for url, age in ((self.cfg.guide_url, 49), ("https://another.invalid/guide.gz", 1)):
            atomic_json(cache.meta, {"url": url, "downloaded_at": NOW.timestamp() - age * 3600})
            with patch.object(cache, "_download", side_effect=OSError("offline")):
                with self.assertRaises(ExtensionError):
                    cache.load(NOW, self.start, self.end)


class MatchingTests(unittest.TestCase):
    def test_accents_punctuation_original_title(self):
        match, _ = Matcher([movie(OriginalTitle="A Night's Tale")]).match(programme("LE CINEMA DES ETOILES"))
        self.assertEqual(match.movie["Id"], A)
        match, _ = Matcher([movie(OriginalTitle="A Night's Tale")]).match(programme("A Night’s Tale"))
        self.assertEqual(match.movie["Id"], A)
        self.assertEqual(normalize("L’Œuvre"), normalize("L'Oeuvre"))

    def test_no_fuzzy_matching(self):
        match, _ = Matcher([movie(title="La route des étoiles 2")]).match(programme("La route des étoiles"))
        self.assertIsNone(match)

    def test_remakes_require_unambiguous_year(self):
        matcher = Matcher([movie(year=2001), movie(B, year=2020)])
        match, _ = matcher.match(programme(year=2020))
        self.assertEqual(match.movie["Id"], B)
        match, reason = matcher.match(programme(year=None))
        self.assertIsNone(match)
        self.assertIn("ambigu", reason)
        self.assertIsNone(matcher.match(programme(year=1990))[0])

    def test_provider_id_and_conflicts(self):
        matcher = Matcher([movie(ProviderIds={"Tmdb": "42"})])
        match, _ = matcher.match(programme("Titre traduit différent", providers={"tmdb": "42"}))
        self.assertEqual(match.method, "identifiant")
        self.assertIsNone(matcher.match(programme(providers={"tmdb": "99"}))[0])

    def test_duplicate_editions_require_common_provider_id(self):
        matcher = Matcher([movie(ProviderIds={"Imdb": "tt1234567"}), movie(B, ProviderIds={"Imdb": "tt1234567"})])
        self.assertIsNotNone(matcher.match(programme())[0])
        matcher = Matcher([movie(), movie(B)])
        self.assertIsNone(matcher.match(programme())[0])

    def test_manual_override_and_unavailable_movie(self):
        matcher = Matcher([movie()], {"Titre TV alternatif": A})
        match, _ = matcher.match(programme("Titre TV alternatif"))
        self.assertEqual(match.method, "manuel")
        with self.assertRaises(ExtensionError):
            Matcher([movie()], {"Titre": B})
        self.assertIsNone(Matcher([movie(IsPlaceHolder=True)]).match(programme())[0])


class FakeServer:
    def __init__(self):
        self.movies = [movie()]
        self.shows = []
        self.episodes = {}
        self.collections = {}
        self.mutations = []
        self.requests = []
        self.fail_add = False
        self.bad_page = False
        self.redirect = False
        self.collapse_collection_items = False
        self.collapse_library_items = False
        self.ignore_add = False
        self.ignore_remove = False
        self.delay_add_reads = 0
        self.pending_additions = []
        self.pending_reads = 0
        self.remote_results = []
        self.remote_failure = False
        self.remote_searches = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, status, payload=None, location=None):
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                if payload is not None:
                    self.send_header("Content-Type", "application/json")
                self.end_headers()
                if payload is not None:
                    self.wfile.write(json.dumps(payload).encode())

            def dispatch(self):
                parts = urlsplit(self.path)
                path = parts.path.removeprefix("/jellyfin")
                query = {k.lower(): v[0] for k, v in parse_qs(parts.query).items()}
                owner.requests.append((self.command, self.path, self.headers.get("Authorization", "")))
                if owner.redirect:
                    self.respond(302, location="http://127.0.0.1:1/leak")
                    return
                if f'Token="{KEY}"' not in self.headers.get("Authorization", ""):
                    self.respond(401)
                    return
                if self.command == "GET" and path == "/System/Info/Public":
                    self.respond(200, {"Id": "test-server", "Version": "12.0.0"})
                elif self.command == "GET" and path == "/Items":
                    if "ids" in query:
                        items = [dict(Id=k, Name=v["name"], Type="BoxSet") for k, v in owner.collections.items() if k in query["ids"].split(",")]
                    elif query.get("includeitemtypes") == "Series":
                        items = owner.shows
                    elif query.get("includeitemtypes") == "Episode":
                        items = owner.episodes.get(query["parentid"], [])
                    elif "parentid" in query:
                        collection = owner.collections[query["parentid"]]
                        if owner.pending_additions:
                            if owner.pending_reads:
                                owner.pending_reads -= 1
                            else:
                                collection["items"].extend(i for i in owner.pending_additions if i not in collection["items"])
                                owner.pending_additions = []
                        if query.get("recursive") != "true" and not query.get("userid"):
                            # Reproduce Jellyfin's API-key / linked-child behaviour.
                            items = []
                        elif owner.collapse_collection_items and query.get("collapseboxsetitems") != "false":
                            items = [{"Id": query["parentid"], "Type": "BoxSet"}]
                        else:
                            items = [{"Id": i, "Type": "Movie"} for i in collection["items"]]
                    elif query.get("includeitemtypes") == "BoxSet":
                        items = [dict(Id=k, Name=v["name"], Type="BoxSet") for k, v in owner.collections.items()]
                    else:
                        if owner.collapse_library_items and query.get("collapseboxsetitems") != "false" and owner.collections:
                            items = [{"Id": k, "Name": v["name"], "Type": "BoxSet"} for k, v in owner.collections.items()]
                        else:
                            items = owner.movies
                    total = len(items)
                    offset, limit = int(query.get("startindex", 0)), int(query.get("limit", 200))
                    self.respond(200, {"Items": [] if owner.bad_page else items[offset:offset + limit], "TotalRecordCount": total})
                elif self.command == "POST" and path == "/Items/RemoteSearch/Movie":
                    owner.remote_searches.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0")))))
                    self.respond(500 if owner.remote_failure else 200, owner.remote_results)
                elif self.command == "POST" and path == "/Collections":
                    owner.mutations.append((self.command, path))
                    owner.collections[C] = {"name": query["name"], "items": query.get("ids", "").split(",") if query.get("ids") else []}
                    self.respond(200, {"Id": C})
                elif path == f"/Collections/{C}/Items" and self.command in {"POST", "DELETE"}:
                    owner.mutations.append((self.command, path))
                    if self.command == "POST" and owner.fail_add:
                        self.respond(500)
                        return
                    ids = query["ids"].split(",")
                    current = owner.collections[C]["items"]
                    if self.command == "POST":
                        if owner.ignore_add:
                            pass
                        elif owner.delay_add_reads:
                            owner.pending_additions.extend(ids)
                            owner.pending_reads = owner.delay_add_reads
                        else:
                            current.extend(i for i in ids if i not in current)
                    elif not owner.ignore_remove:
                        owner.collections[C]["items"] = [i for i in current if i not in ids]
                    self.respond(204)
                else:
                    self.respond(404)

            do_GET = do_POST = do_DELETE = dispatch

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/jellyfin"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        self.cfg = replace(config(Path(self.temporary.name)), jellyfin_url=self.server.url)
        self.cfg.validate()

    def feed(self, xml=None):
        xml = guide_xml() if xml is None else xml
        def download(_self, destination):
            destination.write_bytes(xml)
        return patch.object(GuideCache, "_download", download)

    def owned_collection(self, members):
        self.server.collections[C] = {"name": self.cfg.collection_name, "items": list(members)}
        atomic_json(self.cfg.data_dir / "state.json", {"server_id": "test-server", "collection_id": C})

    def test_full_sync_idempotent_auth_and_base_url(self):
        with self.feed():
            report = run_once(self.cfg, now=NOW)
        self.assertTrue(report["changes"]["created"])
        self.assertEqual(report["collection_movie_count"], 1)
        self.assertEqual(self.server.collections[C]["items"], [A])
        self.assertTrue(all("/jellyfin/" in path and KEY not in path for _, path, _ in self.server.requests))
        first_mutations = list(self.server.mutations)
        report = run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.mutations, first_mutations)
        self.assertEqual(report["changes"]["added"], 0)
        self.assertTrue((self.cfg.data_dir / "report.json").exists())

    def test_unchanged_checks_keep_summary_and_skip_repeated_details(self):
        with self.feed(), self.assertLogs(level="INFO") as first:
            run_once(self.cfg, now=NOW)
        self.assertTrue(any("RETENU |" in line for line in first.output))
        with self.assertLogs(level="INFO") as following:
            run_once(self.cfg, now=NOW)
        self.assertEqual(len(following.output), 1)
        self.assertIn("Collection inchangée", following.output[0])
        self.assertFalse(any("RETENU |" in line for line in following.output))
        with self.assertLogs(level="INFO") as restarted:
            run_once(self.cfg, now=NOW, force_details=True)
        self.assertTrue(any("RETENU |" in line for line in restarted.output))

    def test_exclusions_include_reason_channel_and_date_after_midnight(self):
        extra = '''<programme start="20261026001000 +0100" channel="TF1.fr">
<title>Un film absent</title><category>Film</category><date>2025</date></programme>'''
        xml = guide_xml().replace(b"</tv>", extra.encode() + b"</tv>")
        with self.feed(xml), self.assertLogs(level="INFO") as logs:
            report = run_once(self.cfg, now=NOW)
        skipped = report["skipped"][0]
        self.assertEqual(skipped["start"], "2026-10-26T00:10:00+01:00")
        self.assertEqual(skipped["channel_id"], "TF1.fr")
        self.assertEqual(report["skipped_reason_counts"], {"absent": 1})
        self.assertTrue(any("ÉCARTÉ | 26/10 00:10 | TF1 | Un film absent (2025)" in line and "aucun titre ou identifiant" in line for line in logs.output))

    def test_changed_rejection_details_are_logged_without_collection_changes(self):
        self.owned_collection([A])
        for title in ("Premier film absent", "Autre film absent"):
            (self.cfg.data_dir / "guide-cache.json").unlink(missing_ok=True)
            extra = f'<programme start="20261025230000 +0100" channel="TF1.fr"><title>{title}</title><category>Film</category></programme>'
            with self.feed(guide_xml().replace(b"</tv>", extra.encode() + b"</tv>")), self.assertLogs(level="INFO") as logs:
                report = run_once(self.cfg, now=NOW)
            self.assertEqual(report["changes"]["added"], 0)
            self.assertTrue(any("ÉCARTÉ |" in line and title in line for line in logs.output))

    def test_multiple_broadcasts_of_one_movie_are_counted_separately(self):
        extra = '''<programme start="20261025233000 +0100" channel="TF1.fr">
<title>Le Cinéma des étoiles</title><category>Film</category><date>2001</date></programme>'''
        xml = guide_xml().replace(b"</tv>", extra.encode() + b"</tv>")
        with self.feed(xml), self.assertLogs(level="INFO") as logs:
            report = run_once(self.cfg, now=NOW)
        self.assertEqual(report["collection_movie_count"], 1)
        self.assertEqual(report["matched_broadcast_count"], 2)
        self.assertTrue(any("1 film(s) disponible(s), 2 diffusion(s) retenue(s) sur 2" in line for line in logs.output))

    def test_dry_run_makes_no_jellyfin_writes_or_state(self):
        with self.feed():
            report = run_once(self.cfg, dry_run=True, now=NOW)
        self.assertEqual(report["collection_movie_count"], 1)
        self.assertFalse(self.server.mutations)
        self.assertFalse((self.cfg.data_dir / "state.json").exists())
        self.assertTrue((self.cfg.data_dir / "preview.json").exists())

    def test_translated_tv_title_resolves_to_existing_movie_id(self):
        self.cfg = replace(self.cfg, metadata_lookup=True)
        self.server.movies = [movie(title="The Original Film", ProviderIds={"Tmdb": "42"})]
        self.server.remote_results = [{"Name": "Titre français du programme", "ProductionYear": 2001, "ProviderIds": {"Tmdb": "42"}}]
        with self.feed(guide_xml(title="Titre français du programme")):
            report = run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.collections[C]["items"], [A])
        self.assertEqual(report["broadcasts"][0]["match_method"], "métadonnées Jellyfin + identifiant")
        self.assertEqual(self.server.remote_searches[0]["SearchInfo"], {"Name":"Titre français du programme", "Year":2001, "MetadataLanguage":"fr", "MetadataCountryCode":"FR"})
        self.assertFalse(self.server.remote_searches[0]["IncludeDisabledProviders"])
        self.assertTrue(all("RemoteSearch/Apply" not in path for _,path,_ in self.server.requests))

    def test_metadata_failure_preserves_previous_collection(self):
        self.cfg = replace(self.cfg, metadata_lookup=True)
        self.owned_collection([B])
        self.server.remote_failure = True
        with self.feed(guide_xml(title="Titre à résoudre")), self.assertRaisesRegex(ExtensionError, "collection conservée"):
            run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.collections[C]["items"], [B])
        self.assertFalse(self.server.mutations)

    def test_metadata_search_in_dry_run_does_not_apply_or_modify_items(self):
        self.cfg = replace(self.cfg, metadata_lookup=True)
        self.server.movies = [movie(title="Original", ProviderIds={"Tmdb":"42"})]
        self.server.remote_results = [{"Name":"Titre TV", "ProductionYear":2001, "ProviderIds":{"Tmdb":"42"}}]
        with self.feed(guide_xml(title="Titre TV")):
            report = run_once(self.cfg, dry_run=True, now=NOW)
        self.assertEqual(report["collection_movie_count"], 1)
        self.assertEqual(len(self.server.remote_searches), 1)
        self.assertFalse(self.server.mutations)

    def test_existing_unmanaged_collection_not_adopted(self):
        self.server.collections[C] = {"name": self.cfg.collection_name, "items": [B]}
        with self.feed(), self.assertRaisesRegex(ExtensionError, "existe déjà"):
            run_once(self.cfg, now=NOW)
        self.assertFalse(self.server.mutations)

    def test_add_then_remove_only_collection_links(self):
        self.owned_collection([B])
        with self.feed():
            run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.collections[C]["items"], [A])
        self.assertEqual(self.server.mutations, [("POST", f"/Collections/{C}/Items"), ("DELETE", f"/Collections/{C}/Items")])

    def test_failed_add_does_not_remove_previous_selection(self):
        self.owned_collection([B])
        self.server.fail_add = True
        with self.feed(), self.assertRaises(ExtensionError):
            run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.collections[C]["items"], [B])
        self.assertTrue(all(method != "DELETE" for method, _ in self.server.mutations))

    def test_api_key_linked_children_are_read_recursively(self):
        self.owned_collection([A])
        self.assertEqual(Jellyfin(self.cfg).items(ParentId=C, Recursive="false"), [])
        with self.feed():
            report = run_once(self.cfg, now=NOW)
        self.assertEqual(report["collection_movie_count"], 1)
        self.assertFalse(self.server.mutations)

    def test_collection_members_are_not_hidden_behind_a_boxset(self):
        self.owned_collection([A])
        self.server.collapse_collection_items = True
        with self.feed():
            run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.collections[C]["items"], [A])
        self.assertFalse(self.server.mutations)

    def test_library_movies_remain_visible_after_collection_creation(self):
        self.owned_collection([A])
        self.server.collapse_library_items = True
        self.assertEqual([m["Id"] for m in Jellyfin(self.cfg).movies()], [A])

    def test_unconfirmed_add_keeps_previous_selection(self):
        self.owned_collection([B])
        self.server.ignore_add = True
        with self.feed(), patch("cesoir.jellyfin.time.sleep"), self.assertRaisesRegex(ExtensionError, "1 manquant"):
            run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.collections[C]["items"], [B])
        self.assertTrue(all(method != "DELETE" for method, _ in self.server.mutations))

    def test_delayed_add_is_confirmed_before_removing_previous_films(self):
        self.owned_collection([B])
        self.server.delay_add_reads = 2
        with self.feed(), patch("cesoir.jellyfin.time.sleep"):
            run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.collections[C]["items"], [A])
        self.assertEqual(self.server.mutations[-1], ("DELETE", f"/Collections/{C}/Items"))

    def test_unconfirmed_removal_reports_actual_difference(self):
        self.owned_collection([A, B])
        self.server.ignore_remove = True
        with self.feed(), patch("cesoir.jellyfin.time.sleep"), self.assertRaisesRegex(ExtensionError, "0 manquant.*1 inattendu"):
            run_once(self.cfg, now=NOW)
        self.assertEqual(set(self.server.collections[C]["items"]), {A, B})

    def test_incomplete_library_or_missing_guide_never_clears(self):
        self.owned_collection([B])
        self.server.bad_page = True
        with self.feed(), self.assertRaises(ExtensionError):
            run_once(self.cfg, now=NOW)
        self.assertFalse(self.server.mutations)
        (self.cfg.data_dir / "guide-cache.json").unlink(missing_ok=True)
        self.server.bad_page = False
        with self.feed(guide_xml(day="20261024")), self.assertRaises(ExtensionError):
            run_once(self.cfg, now=NOW)
        self.assertEqual(self.server.collections[C]["items"], [B])

    def test_valid_guide_with_no_matching_film_clears_stale_selection(self):
        self.owned_collection([B])
        with self.feed(guide_xml(title="Un film absent")):
            result = run_once(self.cfg, now=NOW)
        self.assertEqual(result["collection_movie_count"], 0)
        self.assertEqual(self.server.collections[C]["items"], [])

    def test_server_change_requires_separate_state(self):
        atomic_json(self.cfg.data_dir / "state.json", {"server_id": "another-server", "collection_id": C})
        with self.feed(), self.assertRaisesRegex(ExtensionError, "autre serveur"):
            run_once(self.cfg, now=NOW)
        self.assertFalse(self.server.mutations)

    def test_pagination_reads_entire_library(self):
        self.server.movies = [movie(f"{i:032x}", f"Film {i}") for i in range(401)]
        movies = Jellyfin(self.cfg).movies()
        self.assertEqual(len(movies), 401)
        self.assertEqual(len(self.server.requests), 3)

    def test_redirect_never_forwards_api_key(self):
        self.server.redirect = True
        with self.assertRaisesRegex(ExtensionError, "redirige"):
            Jellyfin(self.cfg).movies()
        self.assertEqual(len(self.server.requests), 1)


class MetadataLookupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.cfg = config(Path(self.temporary.name), metadata_lookup=True)
        self.matcher = Matcher([movie(title="Original", ProviderIds={"Tmdb":"42"})])
        self.client = Mock()
        self.client.search_movie.return_value = [{"Name":"Titre TV", "ProductionYear":2001, "ProviderIds":{"Tmdb":"42"}}]

    def lookup(self, now=NOW):
        return MetadataLookup(self.cfg, self.client, self.matcher, now)

    def test_missing_year_rejects_remote_remakes_even_if_only_one_is_owned(self):
        self.client.search_movie.return_value += [{"Name":"Titre TV", "ProductionYear":2020, "ProviderIds":{"Tmdb":"99"}}]
        self.assertEqual(self.lookup().match(programme("Titre TV", year=None)), (None, "métadonnées ambiguës"))
        match, _ = self.lookup().match(programme("Titre TV", year=2001))
        self.assertEqual(match.movie["Id"], A)

    def test_similar_titles_and_wrong_year_are_not_selected(self):
        self.assertIsNone(self.lookup().match(programme("Titre TV 2"))[0])
        self.assertIsNone(self.lookup().match(programme("Titre TV", year=1999))[0])

    def test_identified_film_must_exist_in_the_library(self):
        self.client.search_movie.return_value[0]["ProviderIds"] = {"Tmdb":"99"}
        self.assertEqual(self.lookup().match(programme("Titre TV")), (None, "identifiant absent"))

    def test_conflicting_identifiers_are_rejected(self):
        self.client.search_movie.return_value = [
            {"Name":"Titre TV", "ProductionYear":2001, "ProviderIds":{"Tmdb":"42", "Imdb":"tt1234567"}},
            {"Name":"Titre TV", "ProductionYear":2001, "ProviderIds":{"Tmdb":"42", "Imdb":"tt7654321"}},
        ]
        self.assertIsNone(self.lookup().match(programme("Titre TV"))[0])

    def test_cache_avoids_repeating_searches_and_has_a_bounded_fallback(self):
        self.assertIsNotNone(self.lookup().match(programme("Titre TV"))[0])
        second = self.lookup()
        self.assertIsNotNone(second.match(programme("Titre TV"))[0])
        self.assertEqual(self.client.search_movie.call_count, 1)
        self.assertEqual(second.cache_hits, 1)
        self.client.search_movie.side_effect = ExtensionError("offline")
        fallback = self.lookup(NOW + timedelta(days=2))
        with self.assertLogs(level="WARNING"):
            self.assertIsNotNone(fallback.match(programme("Titre TV"))[0])
        self.assertTrue(fallback.used_fallback)
        with self.assertRaisesRegex(ExtensionError, "collection conservée"):
            self.lookup(NOW + timedelta(days=8)).match(programme("Titre TV"))

    def test_large_unqualified_result_set_is_not_assumed_unambiguous(self):
        self.client.search_movie.return_value += [{"Name":f"Autre film {i}", "ProviderIds":{"Tmdb":str(100+i)}} for i in range(19)]
        self.assertIsNone(self.lookup().match(programme("Titre TV", year=None))[0])


class ConfigAndLockTests(unittest.TestCase):
    def test_rapid_relaunch_is_distinguished_from_regular_checks(self):
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            cfg = config(Path(directory))
            with self.assertLogs(level="INFO"):
                log_startup(cfg, "service continu", NOW)
            with self.assertLogs(level="INFO") as logs:
                log_startup(cfg, "service continu", NOW.replace(second=29))
            self.assertTrue(any("Nouveau lancement 29 secondes" in line for line in logs.output))
            with self.assertLogs(level="INFO") as later:
                log_startup(cfg, "service continu", NOW.replace(minute=15))
            self.assertFalse(any("Nouveau lancement" in line for line in later.output))

    def test_healthcheck_does_not_announce_or_record_a_service_start(self):
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            cfg = config(Path(directory))
            atomic_json(cfg.data_dir / "health.json", {"ok": True, "checked_at": datetime.now(timezone.utc).timestamp()})
            with patch("sys.argv", ["cesoir", "--healthcheck"]), patch.object(Config, "load", return_value=cfg), self.assertNoLogs(level="INFO"):
                self.assertEqual(main(), 0)
            self.assertFalse((cfg.data_dir / "service.json").exists())

    def test_credentials_and_insecure_guide_are_rejected(self):
        cfg = config(Path("unused"))
        cfg.validate()
        for invalid in (replace(cfg, api_key="COLLER_LA_CLE_API_JELLYFIN_ICI"), replace(cfg, guide_url="http://untrusted.invalid/tv.xml"), replace(cfg, jellyfin_url="http://user:password@nas:8096"), replace(cfg, start="25:00")):
            with self.assertRaises(ValueError):
                invalid.validate()
        self.assertNotIn(KEY, repr(cfg))

    def test_os_lock_prevents_parallel_writers_and_is_released(self):
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            path = Path(directory)
            with instance_lock(path):
                with self.assertRaises(ExtensionError):
                    with instance_lock(path):
                        self.fail("second writer obtained lock")
            with instance_lock(path):
                pass


if __name__ == "__main__":
    unittest.main()
