#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Veille des sorties : Films, Séries, K-dramas, Films coréens et Animes.

Bibliothèque standard uniquement (urllib.request, json, sqlite3, argparse,
datetime, pathlib, os).

Modes :
  python veille_sorties.py bulletin --mois AAAA-MM   # récapitulatif complet d'un mois
  python veille_sorties.py check --jours N           # sorties des N prochains jours,
                                                     # dédupliquées via sorties.db,
                                                     # JSON propre prêt pour Telegram

Clé API : TMDB_API_KEY=*** dans C:\\Users\\01TAM\\veille_sorties\\.env
(ou variable d'environnement TMDB_API_KEY en fallback).
"""

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
DB_FILE = BASE_DIR / "sorties.db"
API_BASE = "https://api.themoviedb.org/3"
USER_AGENT = "veille-sorties/1.0"
SLEEP = 0.25  # pause entre appels API (politesse / rate limit)

# Catégories internes -> (libellé, pays plateformes, langue originale, genre)
CATEGORIES = {
    "film_us_majeur":  {"label": "Films USA — Majeurs",        "pays": ["US"],       "lang": None, "genre": None, "media": "movie"},
    "film_us":         {"label": "Films USA — Indés & autres", "pays": ["US"],       "lang": None, "genre": None, "media": "movie"},
    "film_fr":         {"label": "Films France",               "pays": ["FR"],       "lang": None, "genre": None, "media": "movie"},
    "film_coreen":     {"label": "Films coréens",              "pays": ["KR"],       "lang": "ko", "genre": None, "media": "movie"},
    "serie_us":        {"label": "Séries USA",                 "pays": ["US"],       "lang": None, "genre": None, "media": "tv"},
    "serie_fr":        {"label": "Séries France",              "pays": ["FR"],       "lang": None, "genre": None, "media": "tv"},
    "serie_coreenne":  {"label": "Séries coréennes (K-dramas)","pays": ["KR"],       "lang": "ko", "genre": None, "media": "tv"},
    "anime_japonais":  {"label": "Animes japonais",            "pays": ["JP"],       "lang": "ja", "genre": "16", "media": "tv"},
}

TYPE_LABELS = {
    "cinema": "🎬 Cinéma",
    "vod": "💿 VOD / Digital",
    "bluray": "💿 Blu-ray / Physique",
    "streaming": "📺 Streaming",
    "tv": "📺 TV",
    "nouvelle_serie": "📺 Nouvelle série",
    "nouvelle_saison": "📺 Nouvelle saison",
}


def diffusion_badge(type_sortie):
    """Retourne le badge de diffusion unifié (Cinéma, VOD / Blu-ray, Streaming)."""
    if type_sortie == "cinema":
        return "🎬 Cinéma"
    if type_sortie in ("vod", "bluray"):
        return "💿 VOD / Blu-ray"
    return "📺 Streaming"

# Identifiants de genres TMDb (films et séries partagent le même référentiel)
# -> libellés français. Les genres inconnus sont simplement ignorés.
GENRES_FR = {
    28: "Action", 12: "Aventure", 16: "Animation", 35: "Comédie", 80: "Crime",
    99: "Documentaire", 18: "Drame", 10751: "Familial", 14: "Fantastique",
    36: "Historique", 27: "Horreur", 10402: "Musique", 9648: "Mystère",
    10749: "Romance", 878: "Science-Fiction", 10770: "Téléfilm", 53: "Thriller",
    10752: "Guerre", 37: "Western",
    # spécifiques séries
    10759: "Action & Aventure", 10762: "Jeunesse", 10763: "Actualités",
    10764: "Télé-réalité", 10765: "Science-Fiction & Fantastique",
    10766: "Feuilleton", 10767: "Talk-show", 10768: "Guerre & Politique",
}


def genres_fr(ids):
    """Liste d'ids de genres TMDb -> libellés français (max 4)."""
    labels = [GENRES_FR[g] for g in (ids or []) if g in GENRES_FR]
    return ", ".join(labels[:4])

# ---------------------------------------------------------------------------
# Infrastructure
# ---------------------------------------------------------------------------

def load_api_key():
    """Lit TMDB_API_KEY depuis .env, sinon depuis l'environnement."""
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            if key.strip() == "TMDB_API_KEY":
                val = val.strip().strip('"').strip("'")
                if val:
                    return val
    env_val = os.environ.get("TMDB_API_KEY", "").strip()
    if env_val:
        return env_val
    sys.exit(
        "Erreur : TMDB_API_KEY introuvable.\n"
        f"Ajoute une ligne `TMDB_API_KEY=*** dans {ENV_FILE}\n"
        "(copie .env.example vers .env et remplis la clé), ou exporte la "
        "variable d'environnement TMDB_API_KEY."
    )


API_STATS = {"tmdb_calls": 0, "tmdb_429": 0, "tmdb_errors": 0}
_RUN_CACHE = {"release_dates": {}, "enrich": {}}


def tmdb_get(api_key, path, params=None):
    """Appel GET à l'API TMDb v3 avec gestion HTTP 429 et comptage d'appels."""
    q = dict(params or {})
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if api_key.startswith("eyJ") and api_key.count(".") == 2:
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        q["api_key"] = api_key
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(q)}"
    for attempt in range(1, 4):
        API_STATS["tmdb_calls"] += 1
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 429:
                API_STATS["tmdb_429"] += 1
                wait_s = float(e.headers.get("Retry-After") or (1.5 * attempt))
                time.sleep(min(wait_s, 10.0))
                continue
            API_STATS["tmdb_errors"] += 1
            sys.stderr.write(f"[TMDb] HTTP {e.code} sur {path} : {e.reason}\n")
            return None
        except Exception as e:  # réseau, timeout, JSON invalide...
            API_STATS["tmdb_errors"] += 1
            sys.stderr.write(f"[TMDb] Erreur sur {path} : {e}\n")
            return None
        finally:
            time.sleep(SLEEP)
    return None


def init_db():
    """Crée la base sorties.db et la table alertes_envoyees si besoin."""
    conn = sqlite3.connect(DB_FILE)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS alertes_envoyees (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            tmdb_id     INTEGER NOT NULL,
            media_type  TEXT NOT NULL CHECK(media_type IN ('movie','tv')),
            categorie   TEXT NOT NULL,
            pays        TEXT NOT NULL,
            type_sortie TEXT NOT NULL,
            titre       TEXT,
            date_sortie TEXT,
            date_envoi  TEXT
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_alertes_unique "
        "ON alertes_envoyees (tmdb_id, media_type, type_sortie)"
    )
    for col in ("genre", "date_cinema"):
        try:
            conn.execute(f"ALTER TABLE alertes_envoyees ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass  # colonne déjà présente
    conn.commit()
    return conn


def deja_envoye(conn, tmdb_id, media_type, type_sortie):
    row = conn.execute(
        "SELECT 1 FROM alertes_envoyees WHERE tmdb_id=? AND media_type=? AND type_sortie=?",
        (tmdb_id, media_type, type_sortie),
    ).fetchone()
    return row is not None


def marquer_envoye(conn, item):
    conn.execute(
        "INSERT OR IGNORE INTO alertes_envoyees "
        "(tmdb_id, media_type, categorie, pays, type_sortie, titre, genre, date_sortie, date_envoi, date_cinema) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            item["tmdb_id"], item["media_type"], item["categorie"], item["pays"],
            item["type_sortie"], item["titre"], item.get("genres"),
            item["date_sortie"],
            datetime.now().isoformat(timespec="seconds"),
            item.get("date_cinema"),
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Récupération / enrichissement des données
# ---------------------------------------------------------------------------

def titre_affiche(item):
    """Titre original, sauf JP/KR -> titre international anglais."""
    media = item["media_type"]
    original = item.get("original_title") or item.get("original_name") or ""
    anglais = item.get("title") or item.get("name") or original
    if item.get("original_language") in ("ja", "ko"):
        return anglais or original
    return original or anglais


def traduction_fr(api_key, item):
    """Résumé français via l'endpoint /translations de TMDb (communauté).

    Renvoie la version fr-FR si elle existe, sinon None.
    """
    media = item["media_type"]
    tid = item["tmdb_id"]
    if tid <= 0:  # id technique (AniList) -> recherche TMDb par titre
        for mt in ("tv", "movie"):
            data = tmdb_get(api_key, f"/search/{mt}",
                            {"query": item.get("titre") or "", "language": "fr-FR"})
            res = (data or {}).get("results") or []
            if res:
                tid = res[0]["id"]
                media = mt
                break
        else:
            return None
    path = f"/movie/{tid}/translations" if media == "movie" else f"/tv/{tid}/translations"
    data = tmdb_get(api_key, path)
    for tr in (data or {}).get("translations", []) or []:
        if (tr.get("iso_639_1") or "").lower().startswith("fr"):
            ov = ((tr.get("data") or {}).get("overview") or "").strip()
            if ov:
                return ov
    return None


def traduire_texte_gtx(text, tl="fr"):
    """Traduction automatique via Google Translate (endpoint gtx, sans clé).

    Renvoie le texte traduit, ou None en cas d'échec (l'appelant garde
    alors le texte d'origine).
    """
    if not text:
        return None
    url = ("https://translate.googleapis.com/translate_a/single"
           f"?client=gtx&sl=auto&tl={tl}&dt=t&q=" + urllib.parse.quote(text))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        return "".join(seg[0] for seg in (data[0] or []) if seg and seg[0]).strip() or None
    except Exception:
        return None


def resume_fr(api_key, item):
    """Résumé en français ; traduction automatique (gtx) si le texte est en anglais."""
    media = item["media_type"]
    path = f"/movie/{item['tmdb_id']}" if media == "movie" else f"/tv/{item['tmdb_id']}"
    # 1) overview dans la langue demandée (fr-FR si dispo)
    ov = (item.get("overview") or "").strip()
    # 2) détails en français
    det = tmdb_get(api_key, path, {"language": "fr-FR"})
    det_ov = (det or {}).get("overview", "").strip()
    # 3) traduction communautaire française TMDb
    tr = traduction_fr(api_key, item)
    # candidat : premier texte disponible (priorité au FR existant)
    cand = tr or det_ov or ov
    if not cand:
        # dernier recours : overview anglais
        det = tmdb_get(api_key, path, {"language": "en-US"})
        cand = (det or {}).get("overview", "").strip()
        if not cand:
            return ""
    # traduction automatique en français (gtx, sans clé) ; si échec, texte d'origine
    return traduire_texte_gtx(cand) or cand


def lien_trailer(api_key, item):
    """Lien YouTube direct (Trailer prioritaire, puis Teaser)."""
    media = item["media_type"]
    path = f"/movie/{item['tmdb_id']}/videos" if media == "movie" else f"/tv/{item['tmdb_id']}/videos"
    data = tmdb_get(api_key, path, {"include_video_language": "fr,en,ja,ko,null"})
    if not data:
        return None
    videos = [v for v in data.get("results", []) if v.get("site") == "YouTube" and v.get("key")]
    if not videos:
        return None
    for type_pref in ("Trailer", "Teaser"):
        for v in videos:
            if v.get("type") == type_pref:
                return f"https://www.youtube.com/watch?v={v['key']}"
    return f"https://www.youtube.com/watch?v={videos[0]['key']}"


def plateformes(api_key, item):
    """Plateformes de diffusion : TMDb watch/providers (FR d'abord, repli US,
    puis pays de la rubrique), networks pour les séries TMDb, externalLinks
    (AniList) / streaming (Jikan) pour les animes. Repli propre si vide."""
    media = item["media_type"]
    tmdb_id = item["tmdb_id"]
    noms = []
    logos = {}

    def add(ns):
        for n in ns:
            if n and n not in noms:
                noms.append(n)

    if media in ("movie", "tv"):
        # Régions : FR en priorité, repli US, puis pays de la rubrique (KR/JP)
        regions = list(dict.fromkeys(
            ["FR", "US"] + list(item.get("pays_plateformes") or [])))
        for region in regions:
            path = (f"/movie/{tmdb_id}/watch/providers" if media == "movie"
                     else f"/tv/{tmdb_id}/watch/providers")
            data = tmdb_get(api_key, path, {"region": region})
            rp = ((data or {}).get("results") or {}).get(region) or {}
            for cle in ("flatrate", "rent", "buy", "free"):
                for p in rp.get(cle) or []:
                    add([p.get("provider_name")])
                    if p.get("logo_path") and p.get("provider_name"):
                        logos[p["provider_name"]] = p["logo_path"]
        # Séries TMDb : si toujours vide, réseau d'origine via /tv/{id}
        if not noms and media == "tv":
            data = tmdb_get(api_key, f"/tv/{tmdb_id}", {})
            add([n.get("name") for n in (data or {}).get("networks") or []])
    elif media == "anime" or item.get("categorie") == "anime_japonais":
        # Anime : externalLinks AniList (type STREAMING), repli Jikan /streaming
        mal_id = abs(item.get("id_mal") or 0)
        if not mal_id:
            # AniList : récupérer idMal puis externalLinks en un seul appel
            try:
                query = """query ($id: Int) {
                  Media(id: $id, type: ANIME) { idMal externalLinks { site type } }
                }"""
                payload = json.dumps({"query": query, "variables": {"id": abs(tmdb_id) - 2000000}}).encode("utf-8")
                req = urllib.request.Request(ANILIST, data=payload, headers={
                    "User-Agent": "veille-sorties/1.0", "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                m = (data.get("data") or {}).get("Media") or {}
                mal_id = m.get("idMal") or 0
                for link in m.get("externalLinks") or []:
                    if link.get("type") == "STREAMING":
                        add([link.get("site")])
            except Exception:
                pass
        if not noms and mal_id:
            try:
                data = json.loads(get_json(
                    f"https://api.jikan.moe/v4/anime/{mal_id}/streaming", timeout=20))
                add([s.get("name") for s in data.get("data", [])])
            except Exception:
                pass
        if not noms:
            noms = ["Diffusion TV / Streaming Japon"]
    if not noms:
        noms = ["Plateforme à confirmer"]
    item["provider_logos"] = logos
    return noms


def enrichir(api_key, item):
    """Ajoute resume_fr, trailer, plateformes à un item brut (avec cache par média)."""
    cache_key = (item.get("media_type"), item.get("tmdb_id"), tuple(item.get("pays_plateformes") or ()))
    cached = _RUN_CACHE["enrich"].get(cache_key)
    if cached is not None:
        item["resume_fr"] = cached["resume_fr"]
        item["trailer"] = cached["trailer"]
        item["plateformes"] = list(cached["plateformes"])
        item["provider_logos"] = dict(cached["provider_logos"])
        item["plateforme"] = cached["plateforme"]
        return item
    item["resume_fr"] = resume_fr(api_key, item)
    item["trailer"] = lien_trailer(api_key, item)
    item["plateformes"] = plateformes(api_key, item)
    item.setdefault("provider_logos", {})
    # Plateforme principale (badge site + ligne Telegram)
    item["plateforme"] = item["plateformes"][0] if item["plateformes"] else "Plateforme à confirmer"
    _RUN_CACHE["enrich"][cache_key] = {
        "resume_fr": item["resume_fr"],
        "trailer": item["trailer"],
        "plateformes": list(item["plateformes"]),
        "provider_logos": dict(item["provider_logos"]),
        "plateforme": item["plateforme"],
    }
    return item


# ---------------------------------------------------------------------------
# Sources complémentaires : TVMaze (séries) et AniList/Jikan (animes)
# ---------------------------------------------------------------------------

def _norm(s):
    """Normalise un titre pour la comparaison (minuscules, sans accents/punctuation)."""
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return "".join(ch for ch in s.lower() if ch.isalnum())


def http_get_json(url, headers=None, timeout=30):
    """GET JSON générique (TVMaze / Jikan). Renvoie None en cas d'erreur."""
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        sys.stderr.write(f"[ext] Erreur sur {url} : {e}\n")
        return None


def tvmaze_get(path, params=None):
    q = urllib.parse.urlencode(params or {})
    url = f"https://api.tvmaze.com{path}" + (f"?{q}" if q else "")
    return http_get_json(url)


def tvmaze_enrich(items, d1, d2):
    """Enrichit les items séries avec les dates/réseaux TVMaze (sans doublons).

    Pour chaque item TMDb dont le titre correspond à une série du planning
    TVMaze sur [d1, d2], on ajoute le réseau/webChannel comme plateforme et
    on n'écrase la date que si TVMaze la donne dans la période.
    """
    if not items:
        return items
    by_name = {}
    # /schedule/web et /schedule donnent le planning complet ; on filtre par date.
    seen = set()
    for path in ("/schedule/web", "/schedule"):
        for entry in tvmaze_get(path) or []:
            show = (entry.get("_embedded") or {}).get("show") or entry.get("show") or {}
            name = show.get("name")
            air = entry.get("airdate")
            if not name or not air:
                continue
            if not (d1.isoformat() <= air[:10] <= d2.isoformat()):
                continue
            key = (show.get("id"), air)
            if key in seen:
                continue
            seen.add(key)
            by_name.setdefault(_norm(name), []).append(entry)
    for it in items:
        entries = by_name.get(_norm(it["titre"]))
        if not entries:
            continue
        for e in entries:
            show = (e.get("_embedded") or {}).get("show") or e.get("show") or {}
            net = show.get("network") or show.get("webChannel") or {}
            nom = net.get("name")
            if nom and nom not in it["plateformes"]:
                it["plateformes"].append(nom)
            # date de diffusion précise si elle tombe dans la période
            air = e.get("airdate") or e.get("airdate_utc")
            if air and d1.isoformat() <= air[:10] <= d2.isoformat():
                it["date_sortie"] = air[:10]
    return items


# Genres AniList (noms anglais) -> français
ANILIST_GENRES_FR = {
    "Action": "Action", "Adventure": "Aventure", "Comedy": "Comédie",
    "Drama": "Drame", "Fantasy": "Fantastique", "Horror": "Horreur",
    "Mystery": "Mystère", "Romance": "Romance", "Sci-Fi": "Science-Fiction",
    "Thriller": "Thriller", "Slice of Life": "Tranche de vie",
    "Sports": "Sport", "Music": "Musique", "Supernatural": "Surnaturel",
    "Psychological": "Psychologique", "School": "Scolaire",
    "Mahou Shoujo": "Magical Girls", "Mecha": "Mecha", "Talk-show": "Talk-show",
    "Historical": "Historique", "Crime": "Crime", "Western": "Western",
}


def anilist_post(query, variables):
    req = urllib.request.Request(
        "https://graphql.anilist.co",
        data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT,
                 "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        sys.stderr.write(f"[AniList] Erreur : {e}\n")
        return None


ANILIST_QUERY = """
query($g:Int!,$l:Int!){
  Page(page:1,perPage:500){
    airingSchedules(airingAt_greater:$g,airingAt_lesser:$l,sort:TIME){
      airingAt
      episode
      media{
        id idMal format countryOfOrigin season
        title{ romaji english }
        genres
        trailer{ id site }
        coverImage{ large }
      }
    }
  }
}
"""


def jikan_trailer(mal_id):
    """Secours Jikan : bande-annonce YouTube d'un anime (rate limit ~1 req/s)."""
    if not mal_id:
        return None
    for tentative in range(2):  # un retry en cas de timeout
        time.sleep(1)
        try:
            data = http_get_json(f"https://api.jikan.moe/v4/anime/{mal_id}/videos", timeout=15)
        except Exception:
            if tentative == 0:
                continue
            return None
        for tr in (data or {}).get("data", {}).get("trailers", []) or []:
            if tr.get("youtube_id"):
                return f"https://www.youtube.com/watch?v={tr['youtube_id']}"
    return None


def anilist_animes(d1, d2):
    """Nouvelles séries/saisons d'animes JP via AniList (prioritaire), Jikan en secours."""
    g = int(time.mktime(d1.timetuple()))
    l = int(time.mktime((d2 + timedelta(days=1)).timetuple()))
    data = anilist_post(ANILIST_QUERY, {"g": g, "l": l})
    data = (data or {}).get("data") or {}
    items = []
    for sch in (data or {}).get("Page", {}).get("airingSchedules", []) or []:
        med = sch.get("media") or {}
        if med.get("countryOfOrigin") != "JP":
            continue
        if med.get("format") not in ("TV", "ONA"):
            continue
        d = date.fromtimestamp(sch.get("airingAt", 0))
        if not (d1 <= d <= d2):
            continue
        t = med.get("title") or {}
        titre = t.get("english") or t.get("romaji") or f"Anime {med.get('id')}"
        trailer = None
        tr = med.get("trailer") or {}
        if (tr.get("site") or "").lower() == "youtube" and tr.get("id"):
            trailer = f"https://www.youtube.com/watch?v={tr['id']}"
        if not trailer:
            trailer = jikan_trailer(med.get("idMal"))
        genres = ", ".join(ANILIST_GENRES_FR.get(g, g) for g in (med.get("genres") or [])[:4])
        items.append({
            "tmdb_id": -2000000 - (med.get("id") or 0), "media_type": "tv",
            "categorie": "anime_japonais", "pays": "JP", "pays_plateformes": ["JP"],
            "date_sortie": d.isoformat(), "genres": genres, "titre": titre,
            "type_sortie": "nouvelle_serie" if sch.get("episode") == 1 else "nouvelle_saison",
            "saison": med.get("season"), "resume_fr": "", "trailer": trailer,
            "plateformes": [], "source": "anilist",
            "poster_url": ((med.get("coverImage") or {}).get("large")) or "",
        })
    return items


# ---------------------------------------------------------------------------
# Découverte TMDb
# ---------------------------------------------------------------------------

def _discover_movie_pages(api_key, cat, base_params, max_items, use_region=False):
    """Interroge /discover/movie (pagination dynamique ceil(max_items/20)) et filtre KO/JA."""
    cfg = CATEGORIES[cat]
    params = dict(base_params)
    if cfg["lang"] and "with_original_language" not in params:
        params["with_original_language"] = cfg["lang"]
    if use_region and cfg["pays"]:
        params["region"] = cfg["pays"][0]
    elif cfg["pays"]:
        params["with_origin_country"] = "|".join(cfg["pays"])
    max_pages = max(1, (max_items + 19) // 20)
    results = []
    for page in range(1, max_pages + 1):
        params["page"] = page
        data = tmdb_get(api_key, "/discover/movie", params)
        if not data:
            break
        results.extend(data.get("results", []))
        if page >= data.get("total_pages", 1) or len(results) >= max_items:
            break
    results = results[:max_items]
    if cat in ("film_us", "film_us_majeur", "film_fr"):
        results = [r for r in results if (r.get("original_language") or "") not in ("ko", "ja")]
    return results


def _get_movie_release_dates(api_key, mid):
    """Récupère /movie/{id}/release_dates avec cache par exécution."""
    if mid not in _RUN_CACHE["release_dates"]:
        _RUN_CACHE["release_dates"][mid] = tmdb_get(api_key, f"/movie/{mid}/release_dates")
    return _RUN_CACHE["release_dates"][mid]


def analyser_release_dates(det, d1_iso, d2_iso, fallback_release_date=None):
    """Extrait les dates TMDb par type (3=Cinéma, 4=VOD/Digital, 5=Blu-ray/Physique).

    Priorité géographique : FR, repli US. Conserve la date cinéma la plus ancienne
    même si elle est antérieure à d1_iso, et détecte les sorties 3/4/5 dans [d1_iso, d2_iso].
    """
    by_country = {"FR": {3: [], 4: [], 5: []}, "US": {3: [], 4: [], 5: []}}
    all_us = []
    all_fr = []
    if det:
        for res in det.get("results", []):
            iso = res.get("iso_3166_1")
            for rd in res.get("release_dates", []) or []:
                rd_date = (rd.get("release_date") or "")[:10]
                if not rd_date or len(rd_date) != 10:
                    continue
                if iso == "US":
                    all_us.append(rd_date)
                elif iso == "FR":
                    all_fr.append(rd_date)
                t = rd.get("type")
                if iso in by_country and t in (3, 4, 5):
                    by_country[iso][t].append(rd_date)

    def pick_earliest(t):
        for iso in ("FR", "US"):
            vals = sorted(by_country[iso][t])
            if vals:
                return vals[0]
        return None

    def pick_in_window(t):
        for iso in ("FR", "US"):
            vals = sorted(d for d in by_country[iso][t] if d1_iso <= d <= d2_iso)
            if vals:
                return vals[0]
        return None

    date_cinema = pick_earliest(3)
    if not date_cinema and fallback_release_date and len(fallback_release_date) == 10:
        date_cinema = fallback_release_date

    return {
        "date_us": min(all_us) if all_us else None,
        "date_fr": min(all_fr) if all_fr else None,
        "date_cinema": date_cinema,
        "date_vod": pick_earliest(4),
        "date_bluray": pick_earliest(5),
        "cinema_win": pick_in_window(3),
        "vod_win": pick_in_window(4),
        "bluray_win": pick_in_window(5),
    }


def discover_films(api_key, cat, d1, d2, max_items, exclude_keys=None):
    """Films : sorties cinéma (3), Digital/VOD (4) et Physique/Blu-ray (5)."""
    cfg = CATEGORIES[cat]
    d1_iso, d2_iso = d1.isoformat(), d2.isoformat()
    exclude_keys = exclude_keys or set()

    if cat == "film_us_majeur":
        pass1 = _discover_movie_pages(api_key, cat, {
            "include_adult": "false", "sort_by": "popularity.desc",
            "primary_release_date.gte": d1_iso, "primary_release_date.lte": d2_iso,
            "language": "fr-FR",
        }, min(max_items, 60))
        # Complément ciblé coproductions anglophones distribuées aux USA
        pass1_coprod = _discover_movie_pages(api_key, cat, {
            "include_adult": "false", "sort_by": "popularity.desc",
            "primary_release_date.gte": d1_iso, "primary_release_date.lte": d2_iso,
            "with_original_language": "en", "language": "fr-FR",
        }, 20, use_region=True)
        pass1 = pass1 + pass1_coprod
        pass2 = _discover_movie_pages(api_key, cat, {
            "include_adult": "false", "sort_by": "popularity.desc",
            "release_date.gte": d1_iso, "release_date.lte": d2_iso,
            "with_release_type": "4|5", "language": "fr-FR",
        }, 40)
        cap_items = min(max_items, 60)
    elif cat == "film_us":
        limit_other = min(max_items, 30)
        pass1 = _discover_movie_pages(api_key, cat, {
            "include_adult": "false", "sort_by": "primary_release_date.asc",
            "primary_release_date.gte": d1_iso, "primary_release_date.lte": d2_iso,
            "language": "fr-FR",
        }, limit_other)
        pass2 = _discover_movie_pages(api_key, cat, {
            "include_adult": "false", "sort_by": "release_date.asc",
            "release_date.gte": d1_iso, "release_date.lte": d2_iso,
            "with_release_type": "4|5", "language": "fr-FR",
        }, limit_other)
        cap_items = limit_other
    else:
        pass1 = _discover_movie_pages(api_key, cat, {
            "include_adult": "false", "sort_by": "popularity.desc",
            "primary_release_date.gte": d1_iso, "primary_release_date.lte": d2_iso,
            "language": "fr-FR",
        }, max_items)
        pass2 = _discover_movie_pages(api_key, cat, {
            "include_adult": "false", "sort_by": "popularity.desc",
            "release_date.gte": d1_iso, "release_date.lte": d2_iso,
            "with_release_type": "4|5", "language": "fr-FR",
        }, max_items)
        cap_items = max_items

    by_id = {}
    pass1_ids = set()
    for r in pass1:
        by_id.setdefault(r["id"], r)
        pass1_ids.add(r["id"])
    for r in pass2:
        by_id.setdefault(r["id"], r)

    candidates = list(by_id.values())
    if cat == "film_us_majeur":
        candidates.sort(key=lambda r: float(r.get("popularity") or 0.0), reverse=True)

    items = []
    for r in candidates:
        if len(items) >= cap_items:
            break
        mid = r["id"]
        if mid in exclude_keys:
            continue
        vcount = int(r.get("vote_count") or 0)
        vavg = round(float(r["vote_average"]), 1) if (vcount > 0 and r.get("vote_average") is not None) else None
        pop = round(float(r.get("popularity") or 0.0), 1)
        base = {
            "tmdb_id": mid, "media_type": "movie", "categorie": cat,
            "pays": ",".join(cfg["pays"]), "pays_plateformes": cfg["pays"],
            "date_sortie": r.get("release_date"),
            "genres": genres_fr(r.get("genre_ids")),
            "titre": titre_affiche({"original_title": r.get("original_title"),
                                    "title": r.get("title"),
                                    "original_language": r.get("original_language"),
                                    "media_type": "movie"}),
            "titre_original": r.get("original_title") or "",
            "overview": r.get("overview"),
            "poster_path": r.get("poster_path"),
            "vote_average": vavg,
            "vote_count": vcount,
            "popularity": pop,
        }
        # Mapping TMDb officiel : 3 = Cinéma, 4 = Digital/VOD, 5 = Physique/Blu-ray
        det = _get_movie_release_dates(api_key, mid)
        info = analyser_release_dates(det, d1_iso, d2_iso, fallback_release_date=r.get("release_date"))
        base["date_us"] = info["date_us"]
        base["date_fr"] = info["date_fr"]
        base["date_cinema"] = info["date_cinema"]
        base["date_vod"] = info["vod_win"] or info["date_vod"]
        base["date_bluray"] = info["bluray_win"] or info["date_bluray"]

        types_win = []
        dates_win = []
        if info["cinema_win"]:
            types_win.append("cinema")
            dates_win.append(info["cinema_win"])
        if info["vod_win"]:
            types_win.append("vod")
            dates_win.append(info["vod_win"])
        if info["bluray_win"]:
            types_win.append("bluray")
            dates_win.append(info["bluray_win"])
        if not types_win and mid in pass1_ids:
            rd = r.get("release_date") or ""
            if not rd or (d1_iso <= rd <= d2_iso):
                types_win.append("cinema")
                if rd:
                    dates_win.append(rd)
        if not types_win:
            continue

        primary_type = types_win[0]
        primary_date = min(dates_win) if dates_win else r.get("release_date")
        ex_cin = bool(info["date_cinema"] and info["date_cinema"] < d1_iso and ("vod" in types_win or "bluray" in types_win))
        badges = list(dict.fromkeys(diffusion_badge(t) for t in types_win))
        it = dict(
            base,
            type_sortie=primary_type,
            types_sortie=types_win,
            diffusion_badges=badges,
            date_sortie=primary_date,
            ex_cinema=ex_cin,
        )
        items.append(enrichir(api_key, it))
    return items


def discover_series_nouvelles(api_key, cat, d1, d2, max_items):
    """Nouvelles séries : first_air_date dans la période."""
    cfg = CATEGORIES[cat]
    params = {
        "include_adult": "false",
        "sort_by": "popularity.desc",
        "first_air_date.gte": d1.isoformat(),
        "first_air_date.lte": d2.isoformat(),
        "with_origin_country": "|".join(cfg["pays"]),
        "language": "fr-FR",
        "page": 1,
    }
    if cfg["lang"]:
        params["with_original_language"] = cfg["lang"]
    data = tmdb_get(api_key, "/discover/tv", params)
    results = (data or {}).get("results", [])[:max_items]
    items = []
    for r in results:
        base = {
            "tmdb_id": r["id"], "media_type": "tv", "categorie": cat,
            "pays": ",".join(cfg["pays"]), "pays_plateformes": cfg["pays"],
            "date_sortie": r.get("first_air_date"),
            "genres": genres_fr(r.get("genre_ids")),
            "titre": titre_affiche({"original_name": r.get("original_name"),
                                    "name": r.get("name"),
                                    "original_language": r.get("original_language"),
                                    "media_type": "tv"}),
            "overview": r.get("overview"),
            "poster_path": r.get("poster_path"),
            "type_sortie": "nouvelle_serie",
        }
        items.append(enrichir(api_key, base))
    return items


def discover_series_saisons(api_key, cat, d1, d2, max_series=20):
    """Nouvelles saisons : séries populaires de la catégorie dont une saison
    a une air_date dans la période."""
    cfg = CATEGORIES[cat]
    params = {
        "include_adult": "false",
        "sort_by": "popularity.desc",
        "language": "fr-FR",
        "page": 1,
    }
    if cfg["lang"]:
        params["with_original_language"] = cfg["lang"]
    if cfg["pays"]:
        params["with_origin_country"] = "|".join(cfg["pays"])
    data = tmdb_get(api_key, "/discover/tv", params)
    candidates = (data or {}).get("results", [])[:max_series]
    items = []
    for r in candidates:
        det = tmdb_get(api_key, f"/tv/{r['id']}")
        if not det:
            continue
        for s in det.get("seasons", []) or []:
            air = s.get("air_date")
            if not air or s.get("season_number", 0) == 0:
                continue
            if d1.isoformat() <= air <= d2.isoformat():
                base = {
                    "tmdb_id": r["id"], "media_type": "tv", "categorie": cat,
                    "pays": ",".join(cfg["pays"]), "pays_plateformes": cfg["pays"],
                    "date_sortie": air,
                    "genres": genres_fr(det.get("genre_ids")),
                    "titre": titre_affiche({"original_name": det.get("original_name"),
                                            "name": det.get("name"),
                                            "original_language": det.get("original_language"),
                                            "media_type": "tv"}),
                    "overview": det.get("overview") or r.get("overview"),
                    "poster_path": det.get("poster_path") or r.get("poster_path"),
                    "type_sortie": "nouvelle_saison",
                    "saison": s.get("season_number"),
                    "episodes": s.get("episode_count"),
                }
                items.append(enrichir(api_key, base))
    return items


def dates_pays(api_key, it, d1, d2):
    """Dates de sortie USA et France d'un film via /movie/{id}/release_dates.

    Retourne {"US": "AAAA-MM-JJ" ou None, "FR": ...}. La date USA est la
    première sortie (théâtre, VOD, etc.) ; la date FR la première sortie
    dans la fenêtre [d1, d2] si possible.
    """
    res = {"US": None, "FR": None}
    try:
        det = _get_movie_release_dates(api_key, it["tmdb_id"])
    except Exception as e:
        print(f"[dates] Erreur sur {it['tmdb_id']} : {e}", file=sys.stderr)
        return res
    if not det:
        return res
    for pays in ("US", "FR"):
        meilleure = None
        for r in det.get("results", []):
            if r.get("iso_3166_1") != pays:
                continue
            for e in r.get("release_dates", []):
                rd = (e.get("release_date") or "")[:10]
                if not rd or len(rd) != 10:
                    continue
                if meilleure is None or rd < meilleure:
                    meilleure = rd
        res[pays] = meilleure
    return res


def collecter(api_key, cat, d1, d2, max_items, max_series, exclude_keys=None):
    """Toutes les sorties d'une catégorie sur [d1, d2].

    Pour les films, inclut les sorties cinéma (3) dans [d1, d2] ainsi que les
    nouvelles sorties Digital/VOD (4) et Physique/Blu-ray (5) dans [d1, d2]
    même si la sortie cinéma était antérieure à d1.
    """
    media = CATEGORIES[cat]["media"]
    items = []
    if media == "movie":
        items = discover_films(api_key, cat, d1, d2, max_items, exclude_keys=exclude_keys)
    else:
        items = discover_series_nouvelles(api_key, cat, d1, d2, max_series)
        items += discover_series_saisons(api_key, cat, d1, d2, max_series)
        # Complément TVMaze : réseaux + dates de diffusion précises (sans doublons)
        items = tvmaze_enrich(items, d1, d2)
        # Animes : AniList en priorité, fusion sans doublon avec TMDb
        if cat == "anime_japonais":
            vus = {_norm(it["titre"]) for it in items}
            for it in anilist_animes(d1, d2):
                if _norm(it["titre"]) not in vus:
                    items.append(it)
                    vus.add(_norm(it["titre"]))
            # Animes complémentaires : plateformes via AniList/Jikan (ne passent pas par enrichir)
            for it in items:
                if it.get("source") == "anilist" and not it.get("plateformes"):
                    it["plateformes"] = plateformes(api_key, it)
                    it["plateforme"] = it["plateformes"][0] if it["plateformes"] else "Plateforme à confirmer"
    # dédup interne (même id + même type) + filtre sur la date de première sortie
    vus = set()
    uniq = []
    for it in items:
        ds = it.get("date_sortie") or ""
        if ds and ds < d1.isoformat():
            continue  # sortie première trop ancienne -> exclu
        k = it["tmdb_id"] if media == "movie" else (it["tmdb_id"], it["type_sortie"])
        if k not in vus:
            vus.add(k)
            uniq.append(it)
    # Films : dates de sortie USA + France (si dispo) via release_dates
    if media == "movie":
        for it in uniq:
            it["dates_pays"] = dates_pays(api_key, it, d1, d2)
    return uniq


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------

def mois_plage(mois):
    try:
        y, m = (int(x) for x in mois.split("-"))
        d1 = date(y, m, 1)
        d2 = date(y + 1, 1, 1) - timedelta(days=1) if m == 12 else date(y, m + 1, 1) - timedelta(days=1)
        return d1, d2
    except Exception:
        sys.exit(f"Mois invalide : {mois} (format attendu AAAA-MM)")


def formater_item(it):
    badge = diffusion_badge(it["type_sortie"])
    lignes = [f"  • {it['titre']} — {it['date_sortie'] or '?'} ({TYPE_LABELS.get(it['type_sortie'], it['type_sortie'])}) [{badge}]"]
    if it.get("saison"):
        lignes[0] += f" — saison {it['saison']}"
    if it.get("ex_cinema") and it.get("date_cinema"):
        lignes.append(f"    🎬 Ex-cinéma : {it['date_cinema']}")
    dp = it.get("dates_pays")
    if dp:
        us = dp.get("US") or "non renseignée"
        fr = dp.get("FR") or "non renseignée"
        lignes.append(f"    🇺🇸 Sortie USA : {us}   🇫🇷 Sortie France : {fr}")
    if it.get("genres"):
        lignes.append(f"    🎭 Genre : {it['genres']}")
    plat = it.get("plateforme") or (", ".join(it["plateformes"]) if it.get("plateformes") else "Plateforme à confirmer")
    lignes.append(f"    📺 Plateforme : {plat}")
    if it["trailer"]:
        lignes.append(f"    Bande-annonce : {it['trailer']}")
    res = it["resume_fr"]
    if res:
        if len(res) > 300:
            res = res[:297].rstrip() + "…"
        lignes.append(f"    Résumé : {res}")
    return "\n".join(lignes)


def mode_bulletin(api_key, mois, max_items, max_series):
    d1, d2 = mois_plage(mois)
    conn = init_db()
    conn.close()
    print(f"BULLETIN DES SORTIES — {mois} ({d1.isoformat()} → {d2.isoformat()})")
    print("=" * 60)
    seen_us = set()
    for cat, cfg in CATEGORIES.items():
        items = collecter(api_key, cat, d1, d2, max_items, max_series, exclude_keys=seen_us if cat == "film_us" else None)
        if cat == "film_us_majeur":
            seen_us.update(it["tmdb_id"] for it in items)
        print(f"\n### {cfg['label']} ({len(items)})")
        if not items:
            print("  (aucune sortie détectée)")
        for it in sorted(items, key=lambda x: x["date_sortie"] or ""):
            print(formater_item(it))
    print("\n" + "=" * 60)
    print(f"Généré le {datetime.now().isoformat(timespec='seconds')}")


def mode_check(api_key, jours, max_items, max_series):
    d1 = date.today()
    d2 = d1 + timedelta(days=jours)
    conn = init_db()
    alertes = []
    seen_us = set()
    for cat, cfg in CATEGORIES.items():
        items_cat = collecter(api_key, cat, d1, d2, max_items, max_series, exclude_keys=seen_us if cat == "film_us" else None)
        if cat == "film_us_majeur":
            seen_us.update(it["tmdb_id"] for it in items_cat)
        for it in items_cat:
            if deja_envoye(conn, it["tmdb_id"], it["media_type"], it["type_sortie"]):
                continue
            marquer_envoye(conn, it)
            alertes.append({
                "tmdb_id": it["tmdb_id"],
                "media_type": it["media_type"],
                "categorie": it["categorie"],
                "categorie_label": cfg["label"],
                "pays": it["pays"],
                "type_sortie": it["type_sortie"],
                "type_sortie_label": TYPE_LABELS.get(it["type_sortie"], it["type_sortie"]),
                "diffusion_badge": diffusion_badge(it["type_sortie"]),
                "date_cinema": it.get("date_cinema"),
                "ex_cinema": bool(it.get("ex_cinema")),
                "vote_average": it.get("vote_average"),
                "vote_count": int(it.get("vote_count") or 0),
                "popularity": it.get("popularity") or 0.0,
                "titre": it["titre"],
                "genres": it.get("genres"),
                "date_sortie": it["date_sortie"],
                "dates_pays": it.get("dates_pays"),
                "saison": it.get("saison"),
                "plateforme": it.get("plateforme") or (", ".join(it["plateformes"]) if it.get("plateformes") else "Plateforme à confirmer"),
                "plateformes": it["plateformes"],
                "resume_fr": it["resume_fr"],
                "trailer": it["trailer"],
            })
    conn.close()
    sortie = {
        "genere_le": datetime.now().isoformat(timespec="seconds"),
        "periode": {"du": d1.isoformat(), "au": d2.isoformat(), "jours": jours},
        "nombre_alertes": len(alertes),
        "alertes": alertes,
    }
    print(json.dumps(sortie, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# Site web statique (GitHub Pages) : docs/data.json + docs/index.html
# ---------------------------------------------------------------------------

def _git(args, timeout=120):
    """Lance git dans BASE_DIR ; renvoie (returncode, sortie combinée)."""
    import subprocess
    try:
        r = subprocess.run(["git"] + args, cwd=str(BASE_DIR),
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        return 1, str(e)


def publier_git():
    """Commit + push de docs/ si data.json a changé ; push avec jusqu'à 3
    tentatives (pause de 15 s entre chaque) ; jamais bloquant pour le script."""
    import time
    if not (BASE_DIR / ".git").exists():
        print("Git : pas de dépôt local, push ignoré")
        return
    _git(["add", "docs/data.json", "docs/index.html"])
    rc, _ = _git(["diff", "--cached", "--quiet"])
    if rc == 0:
        print("Git : docs/ inchangé, pas de commit")
        return
    rc, out = _git(["commit", "-m",
                    f"Site : mise à jour data.json {datetime.now().isoformat(timespec='seconds')}"])
    print("Git commit :", out[:200] or "OK")
    rc, _ = _git(["remote", "get-url", "origin"])
    if rc != 0:
        print("Git : pas de remote origin, push ignoré")
        return
    for essai in range(1, 4):
        rc, out = _git(["push", "origin", "main"], timeout=180)
        if rc == 0:
            print("Git push : OK")
            return
        print(f"Git push : tentative {essai}/3 échouée ({out[:200]})")
        if essai < 3:
            time.sleep(15)
    print("Git push : ÉCHEC APRÈS 3 TENTATIVES — commit conservé localement, "
          "relancer 'git push origin main' plus tard")


def mode_site(api_key, mois, max_items, max_series):
    """Collecte les sorties d'un mois et les exporte vers docs/data.json,
    puis pousse vers GitHub. Les autres mois déjà présents sont conservés."""
    d1, d2 = mois_plage(mois)
    docs = BASE_DIR / "docs"
    docs.mkdir(exist_ok=True)

    # Conserver les items des autres mois déjà exportés
    anciens = []
    data_file = docs / "data.json"
    if data_file.exists():
        try:
            anciens = json.loads(data_file.read_text(encoding="utf-8")).get("items", [])
        except Exception:
            anciens = []
    garde = [it for it in anciens if (it.get("date_sortie") or "")[:7] != mois]

    items = []
    seen_us = set()
    for cat, cfg in CATEGORIES.items():
        items_cat = collecter(api_key, cat, d1, d2, max_items, max_series, exclude_keys=seen_us if cat == "film_us" else None)
        if cat == "film_us_majeur":
            seen_us.update(it["tmdb_id"] for it in items_cat)
        for it in items_cat:
            poster = it.get("poster_url") or ""
            if not poster and it.get("poster_path"):
                poster = f"https://image.tmdb.org/t/p/w500{it['poster_path']}"
            items.append({
                "tmdb_id": it["tmdb_id"],
                "titre": it["titre"],
                "titre_original": it.get("titre_original") or "",
                "categorie": cat,
                "categorie_label": cfg["label"],
                "genre_fr": it.get("genres") or "",
                "plateforme": it.get("plateforme") or (", ".join(it["plateformes"]) if it.get("plateformes") else "Plateforme à confirmer"),
                "plateformes": it.get("plateformes") or [],
                "plateforme_ou_format": ", ".join(it["plateformes"]) or TYPE_LABELS.get(it["type_sortie"], it["type_sortie"]),
                "date_sortie": it.get("date_sortie"),
                "mois": (it.get("date_sortie") or "")[:7],
                "resume_fr": it.get("resume_fr") or "",
                "trailer_url": it.get("trailer") or "",
                "poster_url": poster,
                "type_sortie": TYPE_LABELS.get(it["type_sortie"], it["type_sortie"]),
                "types_sortie": it.get("types_sortie") or [it["type_sortie"]],
                "diffusion_badge": diffusion_badge(it["type_sortie"]),
                "diffusion_badges": it.get("diffusion_badges") or [diffusion_badge(it["type_sortie"])],
                "date_cinema": it.get("date_cinema") or "",
                "date_vod": it.get("date_vod") or "",
                "date_bluray": it.get("date_bluray") or "",
                "ex_cinema": bool(it.get("ex_cinema")),
                "vote_average": it.get("vote_average"),
                "vote_count": int(it.get("vote_count") or 0),
                "popularity": it.get("popularity") or 0.0,
                "provider_logos": it.get("provider_logos") or {},
                "cle": f"{it['tmdb_id']}|{cat}",
            })

    data = {
        "genere_le": datetime.now().isoformat(timespec="seconds"),
        "mois_courant": mois,
        "nb_items": len(items) + len(garde),
        "items": garde + items,
    }
    data_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print(f"Site : {len(items)} items pour {mois} (+{len(garde)} d'autres mois) -> docs/data.json")
    publier_git()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Veille des sorties films/séries/animes via TMDb.")
    sub = ap.add_subparsers(dest="mode", required=True)

    b = sub.add_parser("bulletin", help="Récapitulatif complet d'un mois, par catégorie")
    b.add_argument("--mois", required=True, help="Mois ciblé, format AAAA-MM (ex : 2026-12)")
    b.add_argument("--max-items", type=int, default=40, help="Max films/nouvelles séries par catégorie (défaut 40)")
    b.add_argument("--max-series", type=int, default=20, help="Max séries populaires analysées pour les nouvelles saisons (défaut 20)")

    c = sub.add_parser("check", help="Sorties des N prochains jours, dédupliquées, JSON Telegram")
    c.add_argument("--jours", type=int, default=7, help="Nombre de jours à surveiller (défaut 7)")
    c.add_argument("--max-items", type=int, default=40, help="Max films/nouvelles séries par catégorie (défaut 40)")
    c.add_argument("--max-series", type=int, default=20, help="Max séries populaires analysées pour les nouvelles saisons (défaut 20)")

    s = sub.add_parser("site", help="Export docs/data.json pour le site GitHub Pages + push Git")
    s.add_argument("--mois", required=True, help="Mois ciblé, format AAAA-MM (ex : 2026-12)")
    s.add_argument("--max-items", type=int, default=60, help="Max films/nouvelles séries par catégorie (défaut 60)")
    s.add_argument("--max-series", type=int, default=20, help="Max séries populaires analysées pour les nouvelles saisons (défaut 20)")

    args = ap.parse_args()
    api_key = load_api_key()

    if args.mode == "bulletin":
        mode_bulletin(api_key, args.mois, args.max_items, args.max_series)
    elif args.mode == "site":
        mode_site(api_key, args.mois, args.max_items, args.max_series)
    else:
        mode_check(api_key, args.jours, args.max_items, args.max_series)


if __name__ == "__main__":
    main()