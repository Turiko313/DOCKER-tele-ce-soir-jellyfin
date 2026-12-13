from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from cesoir.app import run_once
from cesoir.config import Config, ExtensionError
from cesoir.guide import GuideCache
from cesoir.series import EpisodeMatcher, parse_episode
from test_extension import A, B, C, NOW, TEMP_ROOT, FakeServer, config, guide_xml

SHOW = {"Id": "d"*32, "Type": "Series", "Name": "Marianne", "ProductionYear": 2022}
EP = {"Id": B, "Type": "Episode", "Name": "Une enquête", "ParentIndexNumber": 2, "IndexNumber": 1}
TV = """<programme start="20261025221000 +0100" channel="TF1.fr">
<title>Marianne *2022</title><category>Série policière</category>
<sub-title>Une enquête</sub-title><episode-num system="xmltv_ns">1.0.</episode-num></programme>"""


def parse(xml=TV):
    return parse_episode(ET.fromstring(xml), NOW, "X", "Test")


def index(shows=None, episodes=None):
    client = Mock()
    client.items.side_effect = [shows or [SHOW], episodes or [EP]]
    return EpisodeMatcher(client)


class SeriesTests(unittest.TestCase):
    def test_namespace_and_year(self):
        for value in ("1.0.", "1/4 . 0/10 . 0/1", "1.0"):
            slot = parse(TV.replace("1.0.", value))
            self.assertEqual((slot.title, slot.year, slot.season, slot.number), ("Marianne", 2022, 2, 1))
        self.assertEqual(index().match(slot)[0], EP)

    def test_onscreen_and_conflicting_codes(self):
        for value in ("S02E01", "2x01", "Saison 2 - Épisode 1"):
            slot = parse(TV.replace("xmltv_ns", "onscreen").replace("1.0.",value))
            self.assertEqual((slot.season,slot.number), (2,1))
        slot = parse(TV.replace("</programme>",'<episode-num system="onscreen">S02E02</episode-num></programme>'))
        self.assertIsNone(index().match(slot)[0])
        self.assertIsNone(index().match(parse(TV.replace("1.0.", "1.0.0/2")))[0])

    def test_nonfiction_number_is_not_a_series(self):
        for category in ("Journal","Magazine","Série documentaire","Documentaire","Sport","Film"):
            self.assertIsNone(parse(TV.replace("Série policière",category)))

    def test_ambiguous_show_and_wrong_year(self):
        older = dict(SHOW, Id=A, ProductionYear=2019)
        self.assertIsNone(index([older]).match(parse())[0])
        self.assertIsNone(index([older,SHOW]).match(parse(TV.replace(" *2022","")))[0])
        self.assertEqual(index([older,SHOW]).match(parse())[0], EP)

    def test_unique_subtitle_only_and_missing_details(self):
        slot = parse(TV.replace('<episode-num system="xmltv_ns">1.0.</episode-num>',""))
        self.assertEqual(index().match(slot)[0],EP)
        self.assertIsNone(index(episodes=[EP,dict(EP,Id=A)]).match(slot)[0])
        self.assertIsNone(index().match(parse("<programme><title>Kaamelott</title><category>Série</category></programme>"))[0])

    def test_unavailable_episode_and_conflicting_title(self):
        for fields in ({"IsMissing":True},{"LocationType":"Virtual"},{"IsPlaceHolder":True},
                       {"SeriesId":A},{"Type":"Season"},{"ParentIndexNumber":1}):
            self.assertIsNone(index(episodes=[dict(EP,**fields)]).match(parse())[0])
        other = dict(EP,Id=A,IndexNumber=2,Name="Autre")
        self.assertIsNone(index(episodes=[EP,other]).match(replace(parse(),subtitle="Autre"))[0])

    def test_multi_episode_file_and_cache(self):
        matcher=index(episodes=[dict(EP,IndexNumberEnd=2)])
        for number in (1,2):
            self.assertEqual(matcher.match(replace(parse(),number=number))[0]["Id"],B)
        self.assertEqual(matcher.client.items.call_count,2)

    def test_opt_in(self):
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as tmp:
            folder=Path(tmp)
            (folder/"config.json").write_text("{}")
            (folder/"key").write_text("a"*32)
            with patch.dict("os.environ",{"JELLYFIN_URL":"http://localhost","CONFIG_FILE":str(folder/"config.json"),
                        "JELLYFIN_API_KEY_FILE":str(folder/"key"),"INCLUDE_SERIES":"true"},clear=True):
                self.assertTrue(Config.load().include_series)
                with patch.dict("os.environ",{"INCLUDE_SERIES":"yes"}):
                    with self.assertRaises(ExtensionError):
                        Config.load()


class MixedCollectionTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(tmp.cleanup)
        self.server=FakeServer()
        self.addCleanup(self.server.close)
        self.server.shows=[SHOW]
        self.server.episodes[SHOW["Id"]]=[EP]
        self.cfg=replace(config(Path(tmp.name)),jellyfin_url=self.server.url,include_series=True)
        xml=guide_xml().replace(b"</tv>",(TV+TV.replace("221000","231000")+"</tv>").encode())
        patcher=patch.object(GuideCache,"_download",lambda _,dest:dest.write_bytes(xml))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_mixed_preview_sync_repeat_and_disable(self):
        preview=run_once(self.cfg,True,NOW)
        self.assertFalse(self.server.mutations)
        self.assertEqual(preview["changes"]["added"],2)
        report=run_once(self.cfg,False,NOW)
        self.assertEqual(self.server.collections[C]["items"],[A,B])
        self.assertEqual(report["collection_movie_count"],1)
        self.assertEqual(report["collection_episode_count"],1)
        self.assertEqual(len(report["episodes"]),2)
        self.assertEqual(report["guide_episode_count"],2)
        self.assertEqual(report["episodes"][0]["season"],2)
        self.assertFalse(self.server.remote_searches)
        self.assertEqual(run_once(self.cfg,False,NOW)["changes"]["added"],0)
        run_once(replace(self.cfg,include_series=False),False,NOW)
        self.assertEqual(self.server.collections[C]["items"],[A])

    def test_series_read_error_does_not_change_existing_collection(self):
        run_once(self.cfg,False,NOW)
        mutations=list(self.server.mutations)
        self.server.episodes[SHOW["Id"]]=[dict(EP,Id="invalid")]
        with self.assertRaises(ExtensionError):
            run_once(self.cfg,False,NOW)
        self.assertEqual(mutations,self.server.mutations)
        self.assertEqual(self.server.collections[C]["items"],[A,B])
