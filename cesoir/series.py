"""Match TV schedules to individual local Jellyfin episodes without remote searches."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
import xml.etree.ElementTree as ET

from .jellyfin import Jellyfin
from .titles import normalize


@dataclass(frozen=True)
class EpisodeSlot:
    title: str
    channel_id: str
    channel_name: str
    start: datetime
    year: int | None
    season: int | None
    number: int | None
    subtitle: str
    problem: str = ""
    animated: bool = False


_ANIMATION = re.compile(
    r"^(?:(?:films?|telefilm|long metrage|court metrage|(?:mini )?series?) (?:d )?animation"
    r"|(?:films?|series?) anime(?:e)?s?|dessins? animes?|animation|animes?|manga|cartoons?"
    r"|animated (?:movie|film|series)|tv animation)\b"
)


def is_animation(node: ET.Element) -> bool:
    return any(_ANIMATION.match(normalize(c.text or "")) for c in node.findall("category"))


# Some XMLTV channels store the entire episode in the title instead of episode-num.
_EMBEDDED = re.compile(
    r"(?P<title>.+?)\s+\((?P<subtitle>.+?)\)"
    r"(?:\s+S(?P<season>\d{1,4}))?"
    r"(?:\s+\((?:n[°º]\s*)?(?P<number>\d{1,5})(?:/(?P<total>\d{1,5}))?\))?", re.I
)
_CODE = re.compile(r"(?P<title>.+?)\s*(?:[-:–]\s*|\s+)S(?P<season>\d{1,4})\s*E(?P<number>\d{1,5})", re.I)


def _animated_title(title: str, subtitle: str, season: int | None, number: int | None
                    ) -> tuple[str, str, int | None, int | None, str]:
    match = _CODE.fullmatch(title) or _EMBEDDED.fullmatch(title)
    if not match:
        return title, subtitle, season, number, ""
    fields = match.groupdict()
    extra = fields.get("subtitle", "").strip()
    if extra.isdecimal() or re.fullmatch(r"n[°º]\s*\d+|\d+/\d+", extra, re.I):
        return title, subtitle, season, number, ""
    s = int(fields["season"]) if fields["season"] else None
    n = int(fields["number"]) if fields["number"] else None
    problem = ""
    if (s is not None and season is not None and s != season
            or n is not None and number is not None and n != number
            or n == 0 or fields.get("total") and n > int(fields["total"])):
        problem = "numéros contradictoires"
    if subtitle and extra and normalize(subtitle) != normalize(extra):
        problem = "titres d’épisode contradictoires"
    return fields["title"].strip(), subtitle or extra, season if season is not None else s, number or n, problem


def _series_title(text: str) -> tuple[str, int | None]:
    match = re.fullmatch(r"(.+?)\s*(?:\*((?:19|20)\d{2})|\(((?:19|20)\d{2})\))", text.strip())
    if match:
        return match[1].strip(), int(match[2] or match[3])
    return text.strip(), None


def _number(node: ET.Element) -> tuple[int | None, int | None, str]:
    numbers = set()
    for tag in node.findall("episode-num"):
        system = (tag.get("system") or "").lower()
        value = (tag.text or "").strip()
        if system == "xmltv_ns":
            # Zero-based indices, optional totals, third component denotes a part.
            m = re.fullmatch(r"(\d{1,4})(?:/\d+)?\.(\d{1,5})(?:/\d+)?(?:\.(.*))?", re.sub(r"\s+", "", value))
            if not m:
                continue
            if m[3] not in (None, "", "0", "0/1"):
                return None, None, "épisode en plusieurs parties"
            numbers.add((int(m[1]) + 1, int(m[2]) + 1))
        elif system == "onscreen":
            m = re.fullmatch(r"(?:s(?:aison)?\s*(\d{1,4})\s*[-,.: ]*\s*[eé](?:pisode)?\s*(\d{1,5})|(\d{1,4})x(\d{1,5}))", value, re.I)
            if m:
                numbers.add((int(m[1] or m[3]), int(m[2] or m[4])))
    if len(numbers) > 1:
        return None, None, "numéros contradictoires"
    if numbers:
        season, number = numbers.pop()
        if number > 0:
            return season, number, ""
    return None, None, ""


def parse_episode(node: ET.Element, stamp: datetime, channel_id: str, channel_name: str) -> EpisodeSlot | None:
    categories = [normalize(c.text or "") for c in node.findall("category")]
    animated = is_animation(node)
    series = any(re.match(r"^(?:series?|tv series|mini series?|animated series)\b", c) for c in categories)
    if not (series or animated):
        return None
    if any(re.match(r"^(?:magazine|journal|sport|documentaire|serie documentaire|tele realite|emission|spectacle|bande annonce|making of)\b", c)
           for c in categories):
        return None
    if not series and any(re.match(r"^(?:films?|cinema|telefilm|movies?|animated (?:movie|film)|court metrage|long metrage)\b", c)
                          for c in categories):
        return None

    def preferred(tag: str) -> str:
        choices = [(t.text.strip(), (t.get("lang") or "").lower()) for t in node.findall(tag)
                   if t.text and t.text.strip()]
        return next((t for t, lang in choices if lang.startswith("fr")), choices[0][0] if choices else "")

    title = preferred("title")
    season, number, problem = _number(node)
    subtitle = preferred("sub-title")
    if animated:
        title, subtitle, season, number, conflict = _animated_title(title, subtitle, season, number)
        if not series and node.find("episode-num") is None and not subtitle and number is None:
            return None
        problem = problem or conflict
    title, year = _series_title(title)
    if not problem and (season is None or number is None) and not normalize(subtitle):
        problem = "épisode non précisé"
    return EpisodeSlot(title, channel_id, channel_name, stamp, year, season, number, subtitle, problem, animated)


class EpisodeMatcher:
    def __init__(self, client: Jellyfin):
        self.client = client
        self.shows: dict[str, dict[str, int | None]] = {}
        self.episodes: dict[str, list[dict]] = {}
        for show in client.items(IncludeItemTypes="Series", Recursive="true", Fields="OriginalTitle",
                                 CollapseBoxSetItems="false", SortBy="SortName", SortOrder="Ascending"):
            if show.get("Type") != "Series":
                continue
            for name in (show.get("Name"), show.get("OriginalTitle")):
                if isinstance(name, str) and name.strip():
                    title, year = _series_title(name)
                    self.shows.setdefault(normalize(title), {})[show["Id"]] = show.get("ProductionYear") or year

    def _episodes(self, series_id: str) -> list[dict]:
        if series_id not in self.episodes:
            rows = self.client.items(ParentId=series_id, IncludeItemTypes="Episode", Recursive="true",
                                     IsMissing="false", IsPlaceHolder="false", ExcludeLocationTypes="Virtual",
                                     CollapseBoxSetItems="false", SortBy="SortName", SortOrder="Ascending")
            self.episodes[series_id] = [
                e for e in rows if e.get("Type") == "Episode" and not e.get("IsMissing")
                and not e.get("IsPlaceHolder") and e.get("LocationType") != "Virtual"
                and (not e.get("SeriesId") or e["SeriesId"].replace("-", "").lower() == series_id)
            ]
        return self.episodes[series_id]

    def match(self, slot: EpisodeSlot) -> tuple[dict | None, str]:
        if slot.problem:
            return None, slot.problem
        shows = self.shows.get(normalize(slot.title), {})
        if not shows:
            return None, "série absente"
        if slot.year:
            shows = {sid: year for sid, year in shows.items() if year == slot.year}
            if not shows:
                return None, "année de série différente ou inconnue"
        if len(shows) != 1:
            return None, "série ambiguë"
        rows = self._episodes(next(iter(shows)))
        subtitle = normalize(slot.subtitle)
        named = [e for e in rows if subtitle and normalize(e.get("Name") or "") == subtitle]
        if slot.number is None or slot.season is None:
            if slot.season is not None:
                named = [e for e in named if e.get("ParentIndexNumber") == slot.season]
            if slot.number is not None:
                named = [e for e in named if e.get("IndexNumber") == slot.number]
            if len(named) == 1:
                return named[0], "série + titre d’épisode"
            return None, "titre d’épisode ambigu" if named else "épisode non identifié"
        matches = []
        for episode in rows:
            first = episode.get("IndexNumber")
            last = episode.get("IndexNumberEnd") or first
            if (episode.get("ParentIndexNumber") == slot.season and type(first) is int
                    and type(last) is int and first <= slot.number <= last):
                matches.append(episode)
        if not matches:
            return None, "épisode absent"
        if named:
            matches = [e for e in matches if e in named]
            if not matches:
                return None, "titre et numéro contradictoires"
        if len(matches) != 1:
            return None, "épisode ambigu"
        return matches[0], "série + saison + épisode"
