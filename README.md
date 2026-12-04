# Deezer → YouTube Clips

Script Python qui transforme une playlist **Deezer** en playlist **YouTube** contenant les **clips** des morceaux, et pas les versions audio, lyrics ou réuploads en image fixe.

```
Playlist Deezer « souls tied » : 222 titres.
[13/222] Glokk40Spaz - I Choose Violence -> OK | Glokk40Spaz - I Choose Violence [Dir. ITM] (GL4 Spaz)
[31/222] ST6 JodyBoof - FRIED -> OK | Jodyboof - FRIED (Official Video) Dir. @Kiirusly (KIIRU)
[47/222] Jaeychino - TUESDAY -> pas de clip trouvé | audio auto-généré (Topic)
[96/222] Hyroshii - TESLA -> OK | HYROSHII -TESLA (Official Music Video) (Hyroshii HL0)
```

## Fonctionnement

1. **Lecture de la playlist Deezer** via l'API REST publique (avec pagination).
2. **Connexion au compte YouTube** en OAuth 2.0 (flux « application de bureau » : serveur de redirection local, PKCE, jeton d'accès et jeton de rafraîchissement).
3. Pour chaque titre :
   - recherche via l'**API YouTube Data v3**, puis récupération de la durée et des vues des 10 résultats en une seule requête ;
   - **élimination** des mauvais candidats : titre absent, artiste absent, chaîne « Topic », versions audio, lyrics, live, remix, réactions, réuploads…
   - **détection des images fixes** : YouTube publie 3 miniatures prises à 25, 50 et 75 % de chaque vidéo. Si elles sont identiques (comparaison pixel à pixel avec Pillow), la vidéo n'est pas un clip. Ce test ne consomme aucun quota ;
   - **score heuristique** (artiste dans le titre ou la chaîne, chaîne VEVO, nombre de vues, « official video »…) pour départager les candidats restants ;
   - ajout du meilleur à la playlist YouTube.
4. **Rapport CSV** : statut et raison du choix pour chaque titre.

### Points techniques

- **Quota de l'API** (10 000 unités par jour) : une recherche coûte 100 unités. Les appels sont groupés, et quand le quota est épuisé le script s'arrête proprement.
- **Reprise après interruption** : l'état est sauvegardé après chaque titre dans un fichier JSON (checkpoint). Relancer la même commande reprend là où le script s'était arrêté.
- **Réévaluation sans quota** : les candidats trouvés sont conservés. Si les règles de sélection changent, les choix déjà faits sont recalculés, et les vidéos ajoutées à tort peuvent être retirées (`--nettoyer`).
- **Comparaison de texte robuste** : normalisation Unicode (NFKD), suppression des accents, regex avec mots entiers pour les noms courts (« 22 » ne doit pas matcher « 2022 »), reconnaissance des featurings et des variantes de noms d'artistes.

## Installation

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Accès à l'API YouTube (une seule fois)

1. Sur [console.cloud.google.com](https://console.cloud.google.com), créer un projet et activer **YouTube Data API v3**.
2. Dans **Google Auth Platform** : configurer l'application (audience **Externe**), puis ajouter son adresse Gmail dans **Audience → Utilisateurs test**.
3. Dans **Clients**, créer un client de type **Application de bureau** et télécharger le JSON.
4. Le renommer en `client_secret.json` et le placer à côté du script.

## Utilisation

```bash
python deezer_vers_youtube.py <lien ou identifiant de la playlist Deezer>
```

| Option | Effet |
|---|---|
| `--essai` | cherche les clips et écrit le rapport, sans rien ajouter sur YouTube |
| `--nettoyer` | retire de la playlist les vidéos qui ne passent plus les règles |
| `--prive` / `--public` / `--non-repertoriee` | visibilité de la playlist (privée par défaut) |
| `--nom "..."` | nom de la playlist YouTube |

La playlist Deezer doit être **publique**. Au premier lancement, le navigateur s'ouvre pour autoriser l'accès au compte YouTube.

## Technologies

Python · API REST (Deezer, YouTube Data v3) · OAuth 2.0 · Pillow · JSON · CSV
