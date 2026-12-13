"""Optional, read-only TMDb search using only the public programme title."""
import json
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException

from .config import ExtensionError


class TMDbError(ExtensionError):
    """Only locally defined messages, never a URL, response body or credential."""


def _network_error(reason: object) -> TMDbError:
    if isinstance(reason, socket.gaierror):
        return TMDbError("TMDb : résolution DNS impossible.")
    if isinstance(reason, ssl.SSLError):
        return TMDbError("TMDb : échec de la connexion TLS. Vérifie la date et les certificats du NAS.")
    if isinstance(reason, TimeoutError):
        return TMDbError("TMDb : délai de connexion dépassé.")
    return TMDbError("TMDb : connexion réseau impossible.")


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise TMDbError("Redirection TMDb refusée.")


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
    except urllib.error.HTTPError as error:
        error.close()
        hint = {
            401: "authentification refusée. Vérifie le jeton d’accès en lecture API",
            403: "accès refusé",
            429: "limite de requêtes atteinte",
        }.get(error.code, "erreur du service")
        if error.code == 401 and re.fullmatch(r"[a-fA-F0-9]{32}", token):
            hint = "clé API classique détectée. Utilise le jeton d’accès en lecture API"
        raise TMDbError(f"TMDb : HTTP {error.code}, {hint}.") from None
    except urllib.error.URLError as error:
        raise _network_error(error.reason) from None
    except OSError as error:
        raise _network_error(error) from None
    except (ValueError, TypeError, KeyError, HTTPException):
        raise TMDbError("TMDb : réponse invalide ou incomplète.") from None
