#!/usr/bin/env python3
"""
deezer_vers_youtube.py  (v3)
Crée une playlist YouTube avec les CLIPS (vraies vidéos, pas les images fixes)
des morceaux d'une playlist Deezer.

INSTALLATION
    pip install google-api-python-client google-auth-oauthlib requests pillow

UTILISATION
    python deezer_vers_youtube.py 16046394143          (identifiant ou lien de la playlist)

    Options utiles :
      --essai            cherche les clips et écrit le rapport, sans rien ajouter sur YouTube
      --prive / --public / --non-repertoriee   visibilité de la playlist (privée par défaut)
      --nom "Mon nom"    nom de la playlist YouTube (par défaut : nom Deezer + " (clips)")

    Le script reprend là où il s'est arrêté (fichier etat_<id>.json).
    Quand le quota YouTube du jour est épuisé, il s'arrête proprement :
    relance la même commande le lendemain (le quota repart à 9h, heure française).

    Un rapport rapport_<id>.csv (ouvrable dans Excel) liste chaque titre,
    la vidéo choisie, un statut (OK / à vérifier / pas de clip trouvé) et la raison.

COMMENT IL RECONNAÎT UN CLIP
    Éliminatoire :
      - le titre du morceau n'apparaît pas dans le titre de la vidéo (mauvais son)
      - image fixe : les 3 images publiées par YouTube (à 25/50/75 % de la vidéo) sont identiques
      - "official audio", lyrics, visualizer, type beat, slowed, bass boosted, réaction, cover,
        remix, non officiel... (sauf si le mot est aussi dans le titre Deezer)
      - chaîne "- Topic" (audio auto-généré), extrait de moins d'une minute
    Points :
      - artiste ou featuring dans le titre (+2) ou le nom de la chaîne (+3), absent partout (-6)
        (un nom comme "ST6 JodyBoof" reconnaît aussi "Jodyboof")
      - vraie vidéo (+5), plus de vues (+2), VEVO (+3), "official video"/"clip officiel" (+2), live (-4)

Les fichiers client_secret.json et token.json doivent être dans le même dossier que ce script.
"""
import argparse
import csv
import html
import io
import json
import re
import sys
import unicodedata
from pathlib import Path

import requests
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from PIL import Image, ImageChops, ImageStat

SCOPES = ["https://www.googleapis.com/auth/youtube"]
ICI = Path(__file__).resolve().parent

SCORE_OK = 12        # au-dessus : clip quasi certain
SCORE_MIN = 7        # en dessous : on n'ajoute pas
SEUIL_FIXE = 3.0     # écart entre images en dessous duquel la vidéo est une image fixe
NB_A_VERIFIER = 5    # nombre de candidats dont on vérifie les images

MOTS_CLIP = [
    "official video", "official music video", "official mv", "official clip",
    "clip officiel", "video officielle", "videoclip", "video oficial",
]
# éliminatoires (sauf si le mot est aussi dans le titre Deezer)
MOTS_PAS_CLIP = [
    "audio", "lyrics", "lyric", "paroles", "letra", "visualizer", "visualiser",
    "type beat", "fl studio", "flp", "remake", "remade", "recreation", "how to", "mashup", "how i made", "was made", "making of", "breakdown", "tutorial",
    "react", "reacts", "reaction", "interview", "vod", "amv",
    "432hz", "528hz", "bass boosted", "boosted", "slowed", "sped up", "reverb", "nightcore",
    "8d", "karaoke", "instrumental", "cover", "remix", "extended", "snippet", "teaser",
    "unofficial", "non officiel", "non-officiel", "fan made", "fanmade",
    "traducida", "traduction", "subtitulada", "subtitulado", "sub espanol", "legendado", "legendada",
    "remaster", "remastered", "leak", "leaked", "unreleased", "rmx", "edit", "inverse",
    "live", "concert", "festival", "tour", "reacting", "breaking down",
]
REGEX_PAS_CLIP = [r"how\b.{0,40}\bmade"]
MOTS_MALUS = []
MOTS_GENERIQUES = {"production", "productions", "music", "musique", "official", "records",
                   "officiel", "gang", "family", "crew", "the", "band"}


class QuotaEpuise(Exception):
    pass


# ---------- texte ----------

def sans_accents(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", sans_accents(s))


def contient_mot(mot: str, texte: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(mot) + r"(?![a-z0-9])", sans_accents(texte)) is not None


def nom_present(nom: str, texte: str) -> bool:
    """Le nom d'artiste apparaît-il dans le texte ? Mot entier pour les noms courts (ex. "22")."""
    c = compact(nom)
    if not c:
        return False
    if len(c) <= 3:
        mots = re.sub(r"[^a-z0-9]", " ", sans_accents(nom)).split()
        motif = r"(?<![a-z0-9])" + r"\W*".join(map(re.escape, mots)) + r"(?![a-z0-9])"
        return re.search(motif, sans_accents(texte)) is not None
    return c in compact(texte)


def variantes_artiste(nom: str):
    """"ST6 JodyBoof" -> ["ST6 JodyBoof", "jodyboof"] : pour les artistes qui changent de nom."""
    v = [nom]
    mots = re.findall(r"[a-z0-9]+", sans_accents(nom))
    if len(mots) > 1:
        v += [m for m in mots if len(m) >= 5 and m not in MOTS_GENERIQUES]
    return v


def titre_present(titre: str, texte: str) -> bool:
    c = compact(titre)
    if c and len(c) <= 3:  # titres très courts ("K", "IA") : mot entier obligatoire
        return nom_present(titre, texte)
    if c and c in compact(texte):
        return True
    mots = [m for m in re.findall(r"[a-z0-9]+", sans_accents(titre)) if len(m) > 1]
    if not mots:
        return False
    t = set(re.findall(r"[a-z0-9]+", sans_accents(texte)))
    return sum(m in t for m in mots) / len(mots) >= 0.7


RE_FEAT = re.compile(r"\s*[(\[]\s*(?:feat\.?|ft\.?|featuring|with|avec)\s+([^)\]]+)[)\]]", re.I)


def featurings(titre_complet: str):
    noms = []
    for m in RE_FEAT.finditer(titre_complet):
        noms += [n.strip() for n in re.split(r",|&| et | x | and ", m.group(1)) if n.strip()]
    return noms


def nettoyer_titre(titre: str) -> str:
    return RE_FEAT.sub("", titre).strip() or titre


# ---------- image fixe ou vraie vidéo ----------

def ecart_images(video_id: str):
    """Écart moyen entre les images à 25/50/75 % de la vidéo. ~0 = image fixe. None si inconnu."""
    imgs = []
    try:
        for n in (1, 2, 3):
            r = requests.get(f"https://i.ytimg.com/vi/{video_id}/hq{n}.jpg", timeout=10)
            if r.status_code != 200:
                r = requests.get(f"https://i.ytimg.com/vi/{video_id}/{n}.jpg", timeout=10)
            if r.status_code != 200:
                return None
            imgs.append(Image.open(io.BytesIO(r.content)).convert("L").resize((64, 36)))
    except Exception:
        return None
    paires = [(imgs[0], imgs[1]), (imgs[1], imgs[2]), (imgs[0], imgs[2])]
    return max(ImageStat.Stat(ImageChops.difference(a, b)).mean[0] for a, b in paires)


# ---------- score ----------

def evaluer(c: dict, artistes: list, titre: str, duree_deezer: int):
    """Score de base et raison d'élimination (None si la vidéo reste en course)."""
    vt, ch = c.get("video_titre", ""), c.get("chaine", "")
    ch_n = sans_accents(ch)
    if not titre_present(titre, vt):
        return -50, "mauvais titre"
    for m in MOTS_PAS_CLIP:
        if contient_mot(m, vt) and not contient_mot(m, titre):
            return -50, f"pas un clip ({m})"
    for r in REGEX_PAS_CLIP:
        if re.search(r, sans_accents(vt)):
            return -50, "pas un clip (making-of)"
    if ch_n.endswith("- topic") or ch_n.endswith(" topic"):
        return -50, "audio auto-généré (Topic)"
    d = c.get("duree") or 0
    if d and d < 60:
        return -50, "extrait trop court"

    noms = [v for a in artistes for v in variantes_artiste(a)]
    s = 4
    dans_titre = any(nom_present(n, vt) for n in noms)
    dans_chaine = any(nom_present(n, ch) for n in noms)
    if not dans_titre and not dans_chaine:
        return -50, "artiste absent"
    s += 2 if dans_titre else 0
    s += 3 if dans_chaine else 0
    if ch_n.replace(" ", "").endswith("vevo"):
        s += 3
    if any(m in sans_accents(vt) for m in MOTS_CLIP):
        s += 2
    for m in MOTS_MALUS:
        if contient_mot(m, vt) and not contient_mot(m, titre):
            s -= 4
    if d and duree_deezer and d > duree_deezer + 300:
        s -= 3
    return s, None


def choisir(candidats: list, artistes: list, titre: str, duree_deezer: int, verifier_images=ecart_images):
    if not candidats:
        return {"video_id": None, "score": -99, "raison": "aucun résultat", "candidats": []}
    for c in candidats:
        c["score"], c["raison"] = evaluer(c, artistes, titre, duree_deezer)
    en_course = [c for c in candidats if not c["raison"]]
    if en_course:
        max(en_course, key=lambda c: c.get("vues") or 0)["score"] += 2
    # image fixe ou vraie vidéo, sur les meilleurs candidats encore en course
    for c in sorted(en_course, key=lambda c: -c["score"])[:NB_A_VERIFIER]:
        if "ecart" not in c:
            e = verifier_images(c["video_id"])
            c["ecart"] = None if e is None else round(e, 1)
        if c["ecart"] is None:
            continue
        if c["ecart"] < SEUIL_FIXE:
            c["score"], c["raison"] = -50, "image fixe"
        else:
            c["score"] += 5
    for c in candidats:
        if not c["raison"] and c["score"] < SCORE_MIN:
            c["raison"] = "score trop bas"
    valides = [c for c in candidats if not c["raison"]]
    meilleur = max(valides or candidats, key=lambda c: c["score"])
    choix = {k: meilleur.get(k) for k in ("video_id", "video_titre", "chaine", "vues", "score", "raison", "ecart")}
    choix["candidats"] = candidats
    return choix


# ---------- Deezer ----------

def id_playlist(lien: str) -> str:
    lien = lien.strip()
    if re.fullmatch(r"\d+", lien):
        return lien
    m = re.search(r"playlist/(\d+)", lien)
    if not m:  # lien court type link.deezer.com/s/... : on lit juste la redirection
        r = requests.get(lien, allow_redirects=False, timeout=20)
        m = re.search(r"playlist/(\d+)", r.headers.get("Location", "")) or re.search(r"playlist/(\d+)", r.text)
    if not m:
        sys.exit("Impossible de trouver l'identifiant de la playlist dans ce lien.")
    return m.group(1)


def lire_deezer(pid: str):
    info = requests.get(f"https://api.deezer.com/playlist/{pid}", timeout=20).json()
    if "error" in info:
        sys.exit("Deezer refuse l'accès à cette playlist "
                 f"({info['error'].get('message', '?')}). Vérifie qu'elle est PUBLIQUE.")
    morceaux = []
    url = f"https://api.deezer.com/playlist/{pid}/tracks?limit=100"
    while url:
        data = requests.get(url, timeout=20).json()
        if "error" in data:
            sys.exit(f"Erreur Deezer : {data['error']}")
        for t in data.get("data", []):
            artiste = t["artist"]["name"]
            feats = [f for f in featurings(t["title"]) if compact(f) != compact(artiste)]
            morceaux.append({
                "id": str(t["id"]),
                "artiste": artiste,
                "feats": feats,
                "titre": nettoyer_titre(t.get("title_short") or t["title"]),
                "duree": t.get("duration", 0),
            })
        url = data.get("next")
    return info.get("title", f"Playlist {pid}"), morceaux


# ---------- YouTube ----------

def client_youtube():
    secret = ICI / "client_secret.json"
    jeton = ICI / "token.json"
    creds = None
    if jeton.exists():
        creds = Credentials.from_authorized_user_file(str(jeton), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            creds = None  # jeton expiré (normal après 7 jours en mode "test") -> nouvelle connexion
    if not creds or not creds.valid:
        if not secret.exists():
            sys.exit(f"Fichier client_secret.json introuvable dans {ICI}. Voir les étapes de configuration.")
        flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
        creds = flow.run_local_server(port=0)
    jeton.write_text(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def appel(requete):
    try:
        return requete.execute()
    except HttpError as e:
        contenu = (e.content or b"").lower()
        if e.resp.status in (403, 429) and (b"quota" in contenu or b"ratelimit" in contenu):
            raise QuotaEpuise() from e
        raise


def duree_iso(s: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m:
        return 0
    j, h, mi, se = (int(x or 0) for x in m.groups())
    return ((j * 24 + h) * 60 + mi) * 60 + se


def chercher_candidats(yt, artiste, titre):
    rep = appel(yt.search().list(part="snippet", q=f"{artiste} {titre}", type="video", maxResults=10))
    candidats = [{
        "video_id": it["id"]["videoId"],
        "video_titre": html.unescape(it["snippet"]["title"]),
        "chaine": html.unescape(it["snippet"]["channelTitle"]),
    } for it in rep.get("items", [])]
    if candidats:  # durée + vues : 1 seule unité de quota pour les 10
        details = appel(yt.videos().list(part="contentDetails,statistics",
                                         id=",".join(c["video_id"] for c in candidats)))
        par_id = {d["id"]: d for d in details.get("items", [])}
        for c in candidats:
            d = par_id.get(c["video_id"], {})
            c["duree"] = duree_iso(d.get("contentDetails", {}).get("duration", ""))
            c["vues"] = int(d.get("statistics", {}).get("viewCount", 0) or 0)
    return candidats


def creer_playlist(yt, nom, visibilite):
    rep = appel(yt.playlists().insert(part="snippet,status", body={
        "snippet": {"title": nom[:150], "description": "Clips, créée à partir d'une playlist Deezer."},
        "status": {"privacyStatus": visibilite},
    }))
    return rep["id"]


def ajouter_video(yt, playlist_id, video_id):
    appel(yt.playlistItems().insert(part="snippet", body={
        "snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}},
    }))


# ---------- état & rapport ----------

def acceptable(e):
    return bool(e.get("video_id")) and not e.get("raison") and e.get("score", -99) >= SCORE_MIN


def statut(e):
    if "score" not in e:
        return "en attente"
    if not acceptable(e):
        return "pas de clip trouvé"
    base = "OK" if e["score"] >= SCORE_OK else "à vérifier"
    if e.get("ajoute"):
        return base + " (ajouté)"
    if e.get("doublon"):
        return base + " (doublon, ignoré)"
    return base


def reevaluer(etat, morceaux):
    """Applique les règles actuelles aux recherches déjà faites, sans quota.
    Les titres de l'ancienne version qui étaient acceptés mais ne le sont plus
    sont recherchés à nouveau (le vrai clip était peut-être 2e ou 3e)."""
    a_rechercher = 0
    for m in morceaux:
        e = etat["morceaux"].get(m["id"])
        if not e or "score" not in e:
            continue
        artistes = [m["artiste"]] + m["feats"]
        if e.get("ajoute"):  # déjà dans la playlist : toujours valable ?
            candidats = e.get("candidats") or [{k: e.get(k) for k in ("video_id", "video_titre", "chaine", "vues", "ecart")}]
            ancienne = e["video_id"]
            nouveau = choisir(candidats, artistes, m["titre"], m["duree"])
            if acceptable(nouveau) and nouveau["video_id"] == ancienne:
                nouveau.update(ajoute=True, fini=True)
            elif ancienne not in etat.setdefault("a_retirer", []):
                etat["a_retirer"].append(ancienne)
            e.clear()
            e.update(nouveau)
            continue
        if "candidats" in e:
            candidats = e["candidats"]
        else:  # état de l'ancienne version : seul le meilleur candidat était gardé
            ancien_ok = bool(e.get("video_id")) and not e.get("fixe") and e["score"] >= SCORE_MIN
            candidats = [{k: e.get(k) for k in ("video_id", "video_titre", "chaine", "vues", "ecart")}] if e.get("video_id") else []
            nouveau = choisir(candidats, artistes, m["titre"], m["duree"], verifier_images=lambda _: None)
            if ancien_ok and not acceptable(nouveau):
                e.clear()
                a_rechercher += 1
                continue
        fini = e.get("fini")
        e.clear()
        e.update(choisir(candidats, artistes, m["titre"], m["duree"]))
        if fini and not acceptable(e):
            e["fini"] = True
    return a_rechercher


def retirer_videos(yt, playlist_id, video_ids):
    """Retire de la playlist les vidéos listées. Renvoie les IDs effectivement retirés."""
    elements, page = [], None
    while True:  # on liste tout d'abord, puis on supprime (sinon la pagination se décale)
        rep = appel(yt.playlistItems().list(part="id,snippet", playlistId=playlist_id,
                                            maxResults=50, pageToken=page))
        elements += [(it["id"], it["snippet"]["resourceId"]["videoId"]) for it in rep.get("items", [])]
        page = rep.get("nextPageToken")
        if not page:
            break
    retires = set()
    for item_id, vid in elements:
        if vid in video_ids:
            appel(yt.playlistItems().delete(id=item_id))
            retires.add(vid)
    return retires


def ecrire_rapport(chemin, morceaux, etat):
    with open(chemin, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["n°", "artiste", "titre", "statut", "raison", "vidéo choisie", "chaîne", "vues", "lien", "score"])
        for i, m in enumerate(morceaux, 1):
            e = etat["morceaux"].get(m["id"], {})
            lien = f"https://www.youtube.com/watch?v={e['video_id']}" if e.get("video_id") else ""
            w.writerow([i, m["artiste"], m["titre"], statut(e), e.get("raison") or "", e.get("video_titre") or "",
                        e.get("chaine") or "", e.get("vues") or "", lien, e.get("score", "")])


def main():
    p = argparse.ArgumentParser(description="Playlist Deezer -> playlist YouTube de clips")
    p.add_argument("lien", help="lien (ou identifiant) de la playlist Deezer publique")
    p.add_argument("--nom", help="nom de la playlist YouTube")
    p.add_argument("--essai", action="store_true", help="chercher seulement, ne rien ajouter sur YouTube")
    p.add_argument("--nettoyer", action="store_true",
                   help="retirer de la playlist les vidéos ajoutées qui ne passent plus les règles")
    v = p.add_mutually_exclusive_group()
    v.add_argument("--prive", dest="visibilite", action="store_const", const="private")
    v.add_argument("--public", dest="visibilite", action="store_const", const="public")
    v.add_argument("--non-repertoriee", dest="visibilite", action="store_const", const="unlisted")
    p.set_defaults(visibilite="private")
    args = p.parse_args()

    pid = id_playlist(args.lien)
    nom_deezer, morceaux = lire_deezer(pid)
    print(f"Playlist Deezer « {nom_deezer} » : {len(morceaux)} titres.")

    f_etat = ICI / f"etat_{pid}.json"
    f_rapport = ICI / f"rapport_{pid}.csv"
    etat = json.loads(f_etat.read_text(encoding="utf-8")) if f_etat.exists() else {"playlist_youtube": None, "morceaux": {}}

    def sauver():
        f_etat.write_text(json.dumps(etat, ensure_ascii=False, indent=1), encoding="utf-8")

    n = reevaluer(etat, morceaux)
    sauver()
    if n:
        print(f"{n} titres déjà cherchés ne passent plus les nouvelles règles : ils seront recherchés à nouveau.")

    yt = client_youtube()
    deja_ajoutees = {e["video_id"] for e in etat["morceaux"].values() if e.get("ajoute")}
    # ne jamais retirer une vidéo encore choisie pour un autre titre
    etat["a_retirer"] = [v for v in etat.get("a_retirer", []) if v not in deja_ajoutees]
    sauver()
    quota = False

    try:
        if etat["a_retirer"] and etat["playlist_youtube"]:
            if args.nettoyer and not args.essai:
                retires = retirer_videos(yt, etat["playlist_youtube"], set(etat["a_retirer"]))
                etat["a_retirer"] = []  # celles qu'on n'a pas trouvées ont déjà été retirées à la main
                sauver()
                print(f"{len(retires)} vidéos retirées de la playlist.")
            else:
                print(f"{len(etat['a_retirer'])} vidéos déjà dans la playlist ne passent plus les règles."
                      " Relance avec --nettoyer pour les retirer.")
        for i, m in enumerate(morceaux, 1):
            e = etat["morceaux"].setdefault(m["id"], {})
            if e.get("fini"):
                continue
            if "score" not in e:
                candidats = chercher_candidats(yt, m["artiste"], m["titre"])
                e.update(choisir(candidats, [m["artiste"]] + m["feats"], m["titre"], m["duree"]))
                sauver()
            detail = ""
            if acceptable(e):
                detail = f" | {e['video_titre']} ({e['chaine']})"
            elif e.get("raison"):
                detail = f" | {e['raison']}"
            print(f"[{i}/{len(morceaux)}] {m['artiste']} - {m['titre']} -> {statut(e)}{detail}")
            if args.essai:
                continue
            if acceptable(e):
                if e["video_id"] in deja_ajoutees:
                    e["doublon"] = True
                else:
                    if not etat["playlist_youtube"]:
                        etat["playlist_youtube"] = creer_playlist(yt, args.nom or f"{nom_deezer} (clips)", args.visibilite)
                        sauver()
                    ajouter_video(yt, etat["playlist_youtube"], e["video_id"])
                    e["ajoute"] = True
                    deja_ajoutees.add(e["video_id"])
            e["fini"] = True
            sauver()
    except QuotaEpuise:
        quota = True
    finally:
        sauver()
        ecrire_rapport(f_rapport, morceaux, etat)

    st = [statut(etat["morceaux"].get(m["id"], {})) for m in morceaux]
    print("\n--- Bilan ---")
    print(f"OK : {sum(s.startswith('OK') for s in st)} | à vérifier : {sum(s.startswith('à vérifier') for s in st)}"
          f" | pas de clip : {st.count('pas de clip trouvé')} | en attente : {st.count('en attente')}")
    print(f"Rapport : {f_rapport}")
    if etat["playlist_youtube"]:
        print(f"Playlist YouTube : https://www.youtube.com/playlist?list={etat['playlist_youtube']}")
    if quota:
        print("\nQuota YouTube du jour épuisé (il repart à 9h, heure française)."
              " Relance la même commande à ce moment-là : le script reprendra où il s'est arrêté.")


if __name__ == "__main__":
    main()
