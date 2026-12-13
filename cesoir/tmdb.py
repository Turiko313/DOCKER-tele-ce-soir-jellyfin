"""Optional, read-only TMDb search using only the public programme title."""
import json
import re
import urllib.parse
import urllib.request
from http.client import HTTPException

from .config import ExtensionError


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ExtensionError("Redirection TMDb refusée.")


def search(title: str, token: str) -> list[dict]:
    query = urllib.parse.urlencode({"query": title, "language": "fr-FR", "include_adult": "false"})
    request = urllib.request.Request("https://api.themoviedb.org/3/search/movie?" + query,
                                     headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirects()).open(request, timeout=10) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError()
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise ValueError()
        rows = []
        for item in payload["results"]:
            if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0:
                raise ValueError()
            date = item.get("release_date") or ""
            rows.append({"Name": item["title"], "OriginalTitle": item.get("original_title"),
                         "ProductionYear": int(date[:4]) if re.match(r"^\d{4}-", date) else None,
                         "Overview": item.get("overview"), "ProviderIds": {"Tmdb": str(item["id"])}})
        return rows
    except (OSError, ValueError, TypeError, KeyError, HTTPException):
        raise ExtensionError("Recherche TMDb indisponible.") from None
