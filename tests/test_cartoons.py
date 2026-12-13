from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from cesoir.app import run_once
from cesoir.config import Config, ExtensionError, evening_window
from cesoir.guide import GuideCache, parse_guide
from cesoir.series import parse_episode
from test_extension import A, B, C, KEY, NOW, TEMP_ROOT, FakeServer, config, guide_xml
from test_series import EP, SHOW, index


def slot(title, category="Dessin animé", extra=""):
    xml = f"<programme><title>{title}</title><category>{category}</category>{extra}</programme>"
    return parse_episode(ET.fromstring(xml), NOW, "X", "Test")


class CartoonTests(unittest.TestCase):
    def test_title_number_conventions(self):
        for text, season, number in [
            ("Bluey (Les devinettes) S2 (11/52)", 2, 11),
            ("Bluey (Les devinettes) S2 (n°11)", 2, 11),
            ("Bluey (Les devinettes) S2", 2, None),
            ("Bluey (Les devinettes) (11/52)", None, 11),
            ("Bluey (Les devinettes)", None, None),
        ]:
            with self.subTest(text=text):
                p=slot(text)
                self.assertEqual((p.title,p.subtitle,p.season,p.number),("Bluey","Les devinettes",season,number))
                self.assertTrue(p.animated)
                self.assertFalse(p.problem)
        p=slot("Bluey - S02E11")
        self.assertEqual((p.title,p.season,p.number),("Bluey",2,11))

    def test_standard_episode_tags(self):
        for category in ("Dessin animé","Séries d’animation","Animation","Anime","Animated series","Cartoon"):
            p=slot("Marianne",category,'<episode-num system="xmltv_ns">1.0.</episode-num>')
            self.assertTrue(p.animated)
            self.assertEqual(index().match(p)[0],EP)

    def test_conflicts(self):
        for item in (slot("Marianne (Une enquête) S2 (1/8)",extra='<episode-num system="onscreen">S02E02</episode-num>'),
                     slot("Marianne (Une enquête) S2 (1/8)",extra="<sub-title>Autre</sub-title>"),
                     slot("Marianne (Une enquête) S2 (1/0)")):
            self.assertTrue(item.problem)
            self.assertIsNone(index().match(item)[0])

    def test_partial_number_is_checked_even_with_matching_subtitle(self):
        self.assertEqual(index().match(slot("Marianne (Une enquête) S2"))[0],EP)
        self.assertEqual(index().match(slot("Marianne (Une enquête) (1/5)"))[0],EP)
        self.assertIsNone(index().match(slot("Marianne (Une enquête) S3"))[0])
        self.assertIsNone(index().match(slot("Marianne (Une enquête) (2/5)"))[0])

    def test_unrelated_categories_and_features(self):
        for category in ("Documentaire animalier","Magazine jeunesse","Jeunesse","Film d'animation","Animation"):
            self.assertIsNone(slot("Exemple (2020)",category))

    def setUp(self):
        folder=tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(folder.cleanup)
        self.cfg=config(Path(folder.name),include_series=True)

    def guide(self,xml,**options):
        path=self.cfg.data_dir/"guide.xml"
        path.write_bytes(xml)
        return parse_guide(path,replace(self.cfg,**options),*evening_window(NOW,self.cfg))

    def test_films_and_short_unidentified_cartoons(self):
        for category in ("Film d'animation","Animation","Dessin animé","Animated movie"):
            xml=guide_xml(category=category)
            guide=self.guide(xml)
            self.assertTrue(guide.movies[0].animated)
            self.assertFalse(guide.episodes)
            self.assertFalse(self.guide(xml,include_cartoons=False).movies)
            short=self.guide(xml.replace(b"231000",b"212000"))
            if category in ("Dessin animé","Animation"):
                self.assertFalse(short.movies)
            else:
                self.assertEqual(len(short.movies),1)

    def test_disabled_series_never_turn_into_movies(self):
        xml=guide_xml("Bluey (Les devinettes) S2 (11/52)",category="Animation")
        for options in ({"include_series":False},{"include_cartoons":False}):
            guide=self.guide(xml,**options)
            self.assertFalse(guide.movies or guide.episodes)
        self.assertEqual(len(self.guide(xml).episodes),1)
        afternoon = xml.replace(b"211000", b"161000").replace(
            b"</tv>", b'<programme channel="TF1.fr" start="20261025223000 +0100"><category>Journal</category></programme></tv>')
        self.assertFalse(self.guide(afternoon).episodes)

    def test_switch_is_independent_of_non_animated_series(self):
        tv=guide_xml(category="Série",extra='<episode-num system="xmltv_ns">1.0.</episode-num>')
        guide=self.guide(tv,include_cartoons=False)
        self.assertFalse(guide.episodes[0].animated)
        cfg=self.cfg.data_dir/"config.json"
        cfg.write_text("{}")
        key=self.cfg.data_dir/"key"
        key.write_text(KEY)
        with patch.dict(os.environ,dict(CONFIG_FILE=str(cfg),JELLYFIN_API_KEY_FILE=str(key),
                        JELLYFIN_URL=self.cfg.jellyfin_url,INCLUDE_CARTOONS="false"),clear=True):
            self.assertFalse(Config.load().include_cartoons)
            with patch.dict(os.environ,{"INCLUDE_CARTOONS":"yes"}):
                with self.assertRaises(ExtensionError):
                    Config.load()

    def test_common_collection_and_separate_counts(self):
        server=FakeServer()
        self.addCleanup(server.close)
        server.shows=[SHOW]
        server.episodes[SHOW["Id"]]=[EP]
        cfg=replace(self.cfg,jellyfin_url=server.url)
        xml=guide_xml(category="Film d'animation").replace(b"</tv>", """
        <programme channel="TF1.fr" start="20261025232000 +0100"><title>Marianne (Une enquête) S2 (1/8)</title>
        <category>Dessin animé</category></programme></tv>""".encode())
        with patch.object(GuideCache,"_download",lambda _,dest:dest.write_bytes(xml)):
            report=run_once(cfg,False,NOW)
            self.assertEqual(server.collections[C]["items"],[A,B])
            self.assertEqual(report["collection_item_count"],2)
            self.assertEqual(report["matched_animation_count"],2)
            self.assertEqual(report["animated_movie_count"],1)
            self.assertEqual(report["animated_episode_count"],1)
            self.assertTrue(report["episodes"][0]["animated"])
            self.assertTrue(report["broadcasts"][0]["animated"])
            self.assertEqual(run_once(cfg,False,NOW)["changes"]["added"],0)
