from dataclasses import replace
from pathlib import Path
import socket
import ssl
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from cesoir import tmdb
from cesoir.app import resolve_programme
from cesoir.config import ExtensionError, evening_window
from cesoir.guide import parse_guide
from cesoir.lookup import MetadataLookup
from cesoir.matching import Matcher
from test_extension import A, B, NOW, TEMP_ROOT, config, movie, programme


PLOT = "Un présentateur météo poursuit un cyclone dévastateur avec une spécialiste des tornades en instance de divorce."
TOKEN = "fake_test_token_" * 4


class RecognitionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(tmp.cleanup)
        self.cfg = config(Path(tmp.name), metadata_lookup=True)
        self.client = Mock()
        self.client.search_movie.return_value = [
            {"Name": "Twister", "ProductionYear": 1996, "ProviderIds": {"Tmdb": "42"}},
            {"Name": "Twister", "ProductionYear": 1989, "ProviderIds": {"Tmdb": "99"}},
        ]
        self.film = movie(title="Twister", year=1996, ProviderIds={"Tmdb": "42"},
                          People=[{"Type": "Director", "Name": "Jan de Bont"}])
        self.tv = replace(programme("Twister", year=None), description=PLOT)

    def repeat(self, channel="A", plot=PLOT, conflict=False):
        path = self.cfg.data_dir / "test.xml"
        other = f"""<programme channel="{channel}" start="20261028211000 +0100">
            <title>Twister</title><desc>{plot}</desc><date>1996</date>
            <credits><director>Jan de Bont</director></credits><category>Films catastrophe</category></programme>"""
        if conflict:
            other += other.replace("1996","1989")
        path.write_text(f"""<tv><channel id="A"/><channel id="B"/>{other}
            <programme channel="A" start="20261025211000 +0100"><title>Twister</title>
            <desc>{PLOT}</desc><category>Film</category></programme></tv>""", encoding="utf-8")
        guide = parse_guide(path, self.cfg, *evening_window(NOW,self.cfg))
        self.assertEqual(len(guide.movies),1)
        return guide.movies[0]

    def test_confirmed_repeat_distinguishes_homonyms(self):
        other = movie(B, "Twister", 1989)
        match, _ = resolve_programme(self.repeat(), Matcher([other,self.film]), None)
        self.assertEqual(match.movie["Id"], A)
        self.assertIn("rediffusion",match.method)
        self.assertIsNone(match.programme.year)

    def test_repeat_requires_consistent_channel_plot_year_and_director(self):
        for tv in (self.repeat(channel="B"), self.repeat(plot="Autre intrigue"), self.repeat(conflict=True)):
            self.assertIsNone(tv.repeat_year)
        for film in (dict(self.film,ProductionYear=1989),dict(self.film,People=[{"Type":"Director","Name":"Autre"}])):
            self.assertIsNone(resolve_programme(self.repeat(), Matcher([film]), None)[0])
        self.assertIsNone(Matcher([dict(self.film,People=[])]).match_repeat(self.repeat()))
        self.assertIsNone(Matcher([dict(self.film,Name="Twisters")]).match_repeat(self.repeat()))

    def test_duration_requires_two_days_and_consistent_identity(self):
        self.repeat(plot="Autre synopsis")
        path = self.cfg.data_dir / "test.xml"
        xml = path.read_text(encoding="utf8").replace('211000 +0100"', '211000 +0100" stop="20261028234000 +0100"')
        xml = xml.replace('20261025211000 +0100" stop="20261028', '20261025211000 +0100" stop="20261025')
        other = xml[xml.index("<programme"):xml.index("</programme>")+12]
        def parse(extra):
            path.write_text(xml.replace("</tv>", extra + "</tv>"), encoding="utf8")
            return parse_guide(path, self.cfg, *evening_window(NOW, self.cfg)).movies[0]
        second = other.replace("20261028", "20261029")
        for extra in ("", other, second.replace("1996", "1989"), second.replace("234000", "235000")):
            self.assertIsNone(parse(extra).repeat_year)
        tv = parse(second)
        self.assertTrue(tv.repeat_by_duration)
        self.assertIsNotNone(Matcher([self.film]).match_repeat(tv))
        self.assertIsNone(Matcher([dict(self.film, People=[])]).match_repeat(tv))

    @patch("cesoir.tmdb.search")
    def test_exact_genre_tmdb_requires_unique_identity(self, search):
        rows = self.client.search_movie.return_value
        self.client.search_movie.return_value = []
        search.return_value = [rows[0]]
        tv = replace(self.tv, genre_only=True)
        self.assertIsNotNone(self.lookup().match(tv)[0])
        self.assertIsNone(self.lookup().match(self.tv)[0])
        lookup = self.lookup()
        lookup.entries.clear()
        search.return_value = rows
        self.assertIsNone(lookup.match(tv)[0])

    @patch("cesoir.tmdb.search")
    def test_multi_provider_page_needs_unique_exact_confirmation(self, search):
        film, remake = self.client.search_movie.return_value
        noise = [dict(film, Name=f"Different {i}", ProviderIds={"Tmdb": str(100+i)}) for i in range(21)]
        tv = replace(self.tv, genre_only=True, description="")
        for hits, extra, expected in (
            ([film] + noise, [film], True),
            ([film, remake] + noise, [film], False),
            ([film] + noise, [film, remake], False),
            ([film] + noise, [film] + noise, False),
            (noise, [film], False),
            ([film] + noise, [dict(film, ProductionYear=1989)], False),
        ):
            lookup = self.lookup()
            lookup.entries.clear()
            self.client.search_movie.return_value = hits
            search.return_value = extra
            self.assertEqual(bool(lookup.match(tv)[0]), expected)

    def test_explicit_decisions_take_priority(self):
        tv = self.repeat()
        other = movie(B,"Twister",1989,ProviderIds={"Tmdb":"99"})
        matcher = Matcher([self.film,other],{"Twister":B})
        self.assertEqual(resolve_programme(tv, matcher, None)[0].movie["Id"],B)
        tv = replace(tv,provider_ids={"tmdb":"99"})
        self.assertEqual(resolve_programme(tv, Matcher([self.film,other]), None)[0].movie["Id"],B)

    def lookup(self, token=TOKEN):
        return MetadataLookup(replace(self.cfg,tmdb_token=token), self.client, Matcher([self.film]), NOW)

    @patch("cesoir.tmdb.search")
    def test_opt_in_and_cache(self, search):
        self.assertIsNone(self.lookup("").match(self.tv)[0])
        search.assert_not_called()
        search.return_value=[dict(self.client.search_movie.return_value[0],Overview=PLOT)]
        for _ in range(2):
            match, _ = self.lookup().match(self.tv)
            self.assertEqual(match.movie["Id"],A)
            self.assertIn("TMDb",match.method)
        search.assert_called_once_with("Twister",TOKEN)
        self.assertNotIn(TOKEN,(self.cfg.data_dir/"metadata-cache.json").read_text())
        self.assertNotIn(TOKEN,repr(replace(self.cfg,tmdb_token=TOKEN)))

    @patch("cesoir.tmdb.search")
    def test_unknown_remake_is_never_replaced_by_owned_film(self, search):
        search.return_value=[dict(self.client.search_movie.return_value[1],Overview=PLOT)]
        self.assertIsNone(self.lookup().match(self.tv)[0])

    @patch("cesoir.tmdb.search")
    def test_tmdb_id_cannot_overrule_conflicting_library_year(self, search):
        self.film["ProductionYear"] = 2024
        search.return_value=[dict(self.client.search_movie.return_value[0],Overview=PLOT)]
        self.assertIsNone(self.lookup().match(self.tv)[0])

    @patch("cesoir.tmdb.search")
    def test_same_synopsis_still_ambiguous(self, search):
        search.return_value=[dict(r,Overview=PLOT) for r in self.client.search_movie.return_value]
        self.assertIsNone(self.lookup().match(self.tv)[0])

    @patch("cesoir.tmdb.search")
    def test_outage_without_cache_stops_before_sync(self, search):
        search.side_effect=ExtensionError("unavailable")
        with self.assertRaisesRegex(ExtensionError,"conservée"):
            self.lookup().match(self.tv)

    @patch("cesoir.tmdb.urllib.request.build_opener")
    def test_only_public_query_sent(self, build):
        response=build.return_value.open.return_value.__enter__.return_value
        response.read.return_value=b'{"results":[{"id":42,"title":"Twister","release_date":"1996-05-10"}]}'
        row=tmdb.search("Twister",TOKEN)[0]
        self.assertEqual(row["ProviderIds"],{"Tmdb":"42"})
        self.assertEqual(row["ProductionYear"],1996)
        request=build.return_value.open.call_args.args[0]
        url=urlsplit(request.full_url)
        self.assertEqual(url.hostname,"api.themoviedb.org")
        self.assertEqual(parse_qs(url.query),{"query":["Twister"],"language":["fr-FR"],"include_adult":["false"]})
        self.assertEqual(request.get_header("Authorization"),"Bearer "+TOKEN)
        with self.assertRaises(ExtensionError):
            tmdb.NoRedirects().redirect_request()

    @patch("cesoir.tmdb.urllib.request.build_opener")
    def test_transport_error_redacted(self, build):
        build.return_value.open.side_effect=OSError(TOKEN)
        with self.assertRaises(ExtensionError) as error:
            tmdb.search("Twister",TOKEN)
        self.assertNotIn(TOKEN,str(error.exception))

    @patch("cesoir.tmdb.urllib.request.build_opener")
    def test_tmdb_diagnostics_are_safe_through_lookup(self, build):
        for error, label in [
            (HTTPError(TOKEN, 401, TOKEN, {}, None), "HTTP 401"),
            (HTTPError(TOKEN, 403, TOKEN, {}, None), "HTTP 403"),
            (HTTPError(TOKEN, 429, TOKEN, {}, None), "HTTP 429"),
            (URLError(socket.gaierror(TOKEN)), "DNS"),
            (URLError(ssl.SSLError(TOKEN)), "TLS"),
            (TimeoutError(TOKEN), "délai"),
            (ValueError(TOKEN), "réponse invalide"),
        ]:
            with self.subTest(label=label):
                build.return_value.open.side_effect=error
                with self.assertRaisesRegex(ExtensionError,label) as raised:
                    self.lookup().match(self.tv)
                self.assertNotIn(TOKEN,str(raised.exception))
                self.assertIn("Collection conservée",str(raised.exception))

    def test_timeout_is_longer_only_for_library_reads(self):
        from cesoir.jellyfin import Jellyfin
        client=Jellyfin(self.cfg)
        client.opener=Mock()
        client.opener.open.return_value.__enter__=Mock(return_value=Mock(read=Mock(return_value=b"{}")))
        client.opener.open.return_value.__exit__=Mock(return_value=False)
        for method,path,expected in [("GET","/Items",60),("GET","/System/Info/Public",30),("POST","/Collections",30)]:
            client.request(method,path)
            self.assertEqual(client.opener.open.call_args.kwargs["timeout"],expected)

    def test_token_loaded_only_from_secret_file(self):
        from cesoir.config import Config
        from test_extension import KEY
        folder=self.cfg.data_dir
        (folder/"config.json").write_text("{}")
        (folder/"jf").write_text(KEY)
        (folder/"token").write_text(TOKEN)
        env=dict(CONFIG_FILE=str(folder/"config.json"),JELLYFIN_URL=self.cfg.jellyfin_url,
                 JELLYFIN_API_KEY_FILE=str(folder/"jf"),TMDB_TOKEN_FILE=str(folder/"token"))
        with patch.dict("os.environ",env):
            self.assertEqual(Config.load().tmdb_token,TOKEN)
            (folder/"config.json").write_text('{"tmdb_token":"disallowed"}')
            with self.assertRaises(ExtensionError):
                Config.load()
