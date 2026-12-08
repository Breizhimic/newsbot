# NewsBot

Agent de veille local. Il scanne des flux RSS, des subreddits et arXiv,
filtre selon tes centres d'intérêt, résume chaque article retenu **en
français**, et t'envoie un digest par mail au rythme choisi. Une app
iPhone (via Tailscale) affiche chaque journée et règle le bot.

**Aucune API payante.** Le filtrage sémantique et le résumé tournent sur
ta machine via Ollama. Coût marginal d'un run : l'électricité.

---

## Sommaire

- [Ce que fait le pipeline](#ce-que-fait-le-pipeline)
- [Pourquoi ces choix techniques](#pourquoi-ces-choix-techniques)
- [Installation](#installation)
- [Utilisation](#utilisation)
- [Configuration](#configuration)
- [Régler la pertinence](#régler-la-pertinence)
- [Interface web (iPhone)](#interface-web-iphone)
- [Planification](#planification)
- [Ressources consommées](#ressources-consommées)
- [Robustesse](#robustesse)
- [Dépannage](#dépannage)

---

## Ce que fait le pipeline

```
 1. COLLECTE          68 sources : RSS, subreddits (.rss public), arXiv
        |             flux classiques en parallèle, Reddit en séquentiel
        v
 2. DÉDUP EXACTE      hash de l'URL canonique (paramètres utm_ retirés)
        |             un item déjà en base ne repasse jamais
        v
 3. DÉDUP HISTORIQUE  titre trop proche d'un article des 10 derniers jours
        |
        v
 4. SCORING           4 composantes pondérées, dans [0,1] :
        |               embedding  45%  cosinus bge-m3 article <-> profil
        |               mots-clés  35%  termes 'boost', saturés
        |               source     10%  confiance accordée au site
        |               fraîcheur  10%  décroissance exponentielle
        |             les termes 'exclude' sont éliminatoires
        v
 5. SEUIL             min_score propre à chaque catégorie
        v
 6. DÉDUP REPRISES    la même actu sur cinq sites -> une seule entrée
        |             seuils différents même-site / sites-différents
        v
 7. QUOTAS            plafond par source, puis par catégorie, puis
        |             plafond global en tourniquet
        v
 8. RÉSUMÉ            qwen2.5:7b via Ollama, 2-3 phrases en français
        |             repli extractif sans modèle si Ollama est absent
        v
 9. RENDU             page HTML locale + Markdown + HTML e-mail
        v
10. PERSISTANCE       SQLite : items vus, digests, cache de vecteurs
        v
11. MAIL              selon la fréquence : meilleurs articles depuis le
                      mail précédent, sous les quotas réglés dans l'app
```

---

## Pourquoi ces choix techniques

**Embeddings via Ollama plutôt que `sentence-transformers`.** Ollama est
déjà installé et les deux approches donnent la même qualité. Passer par
Ollama évite d'installer PyTorch (≈ 2,5 Go) et une seconde copie des
modèles. Les dépendances Python tiennent en 4 paquets.

**`bge-m3` pour les vecteurs.** Multilingue : un article en anglais et sa
reprise en français tombent au même endroit de l'espace vectoriel. Un
modèle anglophone aurait raté la moitié des sources.

**`qwen2.5:7b` pour le résumé.** 4,7 Go, tient entièrement dans les 12 Go
de VRAM de la RTX 4080, français correct, et pas de mode « réflexion »
qui polluerait la sortie. `qwen3.5:9b` est une alternative valable
(change `llm.model` dans `settings.yaml`) ; les balises `<think>`
éventuelles sont retirées de toute façon.

**Scoring hybride plutôt que mots-clés seuls.** Les mots-clés sont précis
mais aveugles : ils ratent un article pertinent qui n'emploie pas ton
vocabulaire. Les embeddings rattrapent ça. Inversement, les embeddings
seuls confondent « proche du sujet » et « pertinent ». Les deux ensemble
séparent nettement : sur les mesures de calibration, les articles retenus
sortent à 90-98 % et les écartés à 45-50 %.

**Les seuils sont mesurés, pas devinés.** Les bornes d'embedding
(`0.42` / `0.60`) viennent d'un échantillon de ~1 400 paires
article/profil réelles : les articles pertinents ont un cosinus médian de
0,53, le bruit de 0,39. Même chose pour la déduplication — voir le
commentaire en tête de `newsbot/dedup.py`.

---

## Installation

Prérequis : Python 3.11+, et [Ollama](https://ollama.com) pour le mode
nominal (facultatif : sans lui, NewsBot bascule en résumé extractif).

```powershell
cd newsbot
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Modèles Ollama (≈ 7 Go au total, une seule fois) :

```powershell
ollama pull qwen2.5:7b
ollama pull bge-m3
```

Vérification :

```powershell
.\.venv\Scripts\python.exe -m newsbot check-llm
.\.venv\Scripts\python.exe -m newsbot check-mail
```

### Identifiants e-mail

Rien n'est stocké dans le dépôt. `settings.yaml` ne contient que le *nom*
des variables d'environnement :

| Variable | Rôle |
|---|---|
| `NOVA_EMAIL2_ADDRESS` | adresse d'expédition (Gmail) |
| `NOVA_EMAIL2_PASSWORD` | **mot de passe d'application** Gmail, pas le mot de passe du compte |
| `NOVA_EMAIL_ADDRESS` | destinataire |

Pour expédier depuis La Poste plutôt que Gmail, remplace dans
`settings.yaml` :

```yaml
mail:
  from_env_address: NOVA_EMAIL_ADDRESS
  from_env_password: NOVA_EMAIL_PASSWORD
  smtp_host: smtp.laposte.net
  smtp_port: 465
  to: "destinataire@exemple.fr"
```

---

## Utilisation

```powershell
# Essai à blanc : rien n'est écrit, rien n'est envoyé, la base est intacte
python -m newsbot run --dry-run

# Idem, en montrant ce qui a été écarté et pourquoi (pour régler les seuils)
python -m newsbot run --dry-run --show-rejected

# Une seule catégorie, pour itérer vite
python -m newsbot run --dry-run --only golf
python -m newsbot run --dry-run --only tech_ia --verbose

# Run réel : digest + mail
python -m newsbot run

# Digest local sans mail, ouvert dans le navigateur
python -m newsbot run --no-mail --open

# Sans Ollama (résumé extractif, beaucoup plus rapide)
python -m newsbot run --dry-run --no-llm
```

Diagnostic :

```powershell
python -m newsbot check-sources     # teste les 68 flux, un par un
python -m newsbot check-llm         # Ollama + modèles + test de résumé
python -m newsbot check-mail --send # envoie un mail de test
python -m newsbot history           # digests précédents
python -m newsbot health            # sources qui échouent à répétition
python -m newsbot weekly            # rétrospective de la semaine
python -m newsbot resend            # renvoyer le dernier digest par mail
```

`--dry-run` est le mode à utiliser pour tout réglage : il exécute la
totalité du pipeline — collecte, scoring, dédup, résumé — mais n'écrit
aucun fichier, n'envoie aucun mail et ne marque aucun item comme « déjà
vu ». Tu peux le relancer autant de fois que nécessaire sur les mêmes
articles.

---

## Configuration

Trois fichiers, aucun code à toucher.

### `config/sources.yaml`

Une ligne par source. Ajouter un flux :

```yaml
  - {id: mon_blog, name: "Mon blog", type: rss, category: tech_ia,
     weight: 0.8, url: "https://exemple.fr/feed"}
```

| Champ | Détail |
|---|---|
| `type` | `rss` (+ `url`), `reddit` (+ `subreddit`), `arxiv` (+ `arxiv_category`) |
| `category` | doit exister dans `interests.yaml` |
| `weight` | confiance dans la source, `0.0` à `1.0` |
| `enabled` | `false` pour désactiver sans supprimer |

La configuration est validée au démarrage : une catégorie inexistante ou
un `type` inconnu arrête le programme avec un message explicite, avant
toute collecte.

### `config/interests.yaml`

Le cœur du filtrage.

```yaml
  - id: golf
    label: "Golf"
    min_score: 0.50        # seuil de retenue
    max_items: 6           # plafond dans le digest
    profile:               # -> vecteurs, filtre sémantique
      - "Tournoi de golf professionnel, PGA Tour, DP World Tour"
      - "Matériel de golf : drivers, fers, putters, balles"
    boost:                 # -> filtre lexical
      "ryder cup": 3.0
      "putter": 2.5
    exclude:               # éliminatoire
      - "best bets"
```

### `config/settings.yaml`

Réglages d'exécution : fenêtre temporelle, pondérations du score, seuils
de déduplication, modèles Ollama, paramètres SMTP, quotas du digest.

---

## Régler la pertinence

Le réglage se fait par itérations de quelques minutes :

```powershell
python -m newsbot run --dry-run --only manga_anime --show-rejected --no-llm
```

La sortie liste les articles retenus avec leur score, puis les 25
écartés les plus proches du seuil. Ensuite :

| Symptôme | Correctif |
|---|---|
| Du bruit passe | monter `min_score` de la catégorie (+0,03 à la fois) |
| Des articles pertinents sont ratés | descendre `min_score`, ou ajouter leurs mots-clés dans `boost` |
| Un thème précis revient sans arrêt | l'ajouter à `exclude` |
| Une catégorie est sous-représentée | monter son `max_items` |
| Une source produit surtout du bruit | baisser son `weight`, ou `enabled: false` |
| Une source monopolise une catégorie | baisser son `max_per_digest` dans `sources.yaml` |

Le plafond par source (`digest.max_items_per_source`, 3 par défaut) est ce
qui garantit la diversité. Les flux arXiv sont à `max_per_digest: 1` :
sans ça, leurs abstracts — denses en mots-clés *et* parfaitement alignés
sur le profil sémantique — occupaient 10 des 12 places de « Tech & IA ».
Monte-le si tu veux plus de recherche et moins d'actualité.

Ajouter une phrase à `profile` est souvent plus efficace qu'ajouter dix
mots-clés : la phrase capte tout un champ sémantique, y compris dans
l'autre langue.

Avec `--verbose`, le détail de chaque score s'affiche
(`embe=0.72 keyw=0.57 sour=0.80 fres=0.91`), ce qui indique quelle
composante manque.

---

## Interface web (iPhone)

**Adresse : https://mon-pc.tailnet-xxxx.ts.net:8800** — accessible depuis
tout appareil du tailnet, nulle part ailleurs.

Sur l'iPhone : ouvrir l'adresse dans Safari → Partager → **Sur l'écran
d'accueil**. L'application s'ouvre ensuite en plein écran, comme une app
native, avec sa propre icône.

| Onglet | Contenu |
|---|---|
| **Aujourd'hui** | dernier digest : « À la une » (le meilleur article de 3 catégories différentes), filtres par catégorie, prochain envoi, bouton « Collecter » |
| **Historique** | résumé des 7 derniers jours par catégorie, une page par jour (flèches ‹ › pour naviguer), bilans hebdomadaires, derniers mails |
| **Sources** | état de chaque flux (vert / orange / rouge) et interrupteur pour l'activer ou le couper |
| **Réglages** | fréquence, heure, quantités, catégories, actions immédiates |

### Réglages disponibles

- **Fréquence des mails** : quotidien, 1 jour sur 2, 1 jour sur 3,
  hebdomadaire (jour au choix), jamais (consultation dans l'app seulement)
- **Heure** de collecte et d'envoi
- **Bilan de la semaine** : oui / non, et son jour
- **Quantité** : articles maximum par mail, par source, dans le bilan
- **Par catégorie** : active ou non, nombre d'articles maximum,
  sélectivité (plus stricte = moins d'articles mieux ciblés)
- **Actions** : collecter maintenant, envoyer le mail maintenant

**La collecte a lieu tous les jours**, quelle que soit la fréquence : chaque
jour a sa page dans l'app. Seul le mail suit la fréquence. Chaque mail
contient les meilleurs articles collectés **depuis le mail précédent** :
en « 1 jour sur 3 », rien des deux jours intermédiaires n'est perdu, et
aucun article n'est jamais envoyé deux fois.

Les réglages faits dans l'app sont écrits dans `config/overrides.json`,
qui se superpose aux YAML. Les YAML — et leurs commentaires — ne sont
jamais réécrits. « Rétablir » dans l'app efface ces surcharges.

### Sécurité

- Le serveur n'écoute que sur `127.0.0.1:8800`. L'accès distant passe par
  `tailscale serve` (HTTPS, tailnet uniquement, **pas** de Funnel).
- Toute action (POST) exige un en-tête que seule l'app envoie : une page
  web malveillante ouverte sur l'iPhone ne peut ni déclencher d'envoi ni
  modifier les réglages.
- Les sites des articles ne reçoivent pas l'adresse du tailnet
  (`Referrer-Policy: no-referrer`).

---

## Planification

Deux tâches Windows, **déjà installées**, sans fenêtre (`pythonw`) :

| Tâche | Quand | Rôle |
|---|---|---|
| `NewsBot - planificateur` | toutes les 15 min | collecte à l'heure réglée, mail selon la fréquence, bilan hebdomadaire |
| `NewsBot - interface web` | à l'ouverture de session | serveur de l'app, relancé automatiquement s'il s'arrête |

Pourquoi un passage toutes les 15 minutes plutôt qu'une tâche à 20:00 ?
Parce que l'heure se règle depuis l'iPhone : la tâche n'a jamais à être
modifiée, seul le réglage change. Un passage sans rien à faire dure moins
d'une seconde.

**Rattrapage** : si le PC était éteint ou en veille à l'heure prévue, le
premier passage suivant — le soir même ou le lendemain matin — fait la
collecte manquée et envoie le mail s'il était dû.

**Aucun chevauchement** : un verrou empêche la collecte planifiée et le
bouton « Collecter » de tourner en même temps.

Réinstaller, changer de port ou tout retirer :

```powershell
cd newsbot
.\install_task.ps1                  # taches + tailscale serve :8800
.\install_task.ps1 -Port 8810       # autre port
.\install_task.ps1 -Uninstall       # tout retirer (taches et tailscale serve)
```

Commandes utiles :

```powershell
python -m newsbot tick --dry-run    # ce que le planificateur ferait maintenant
python -m newsbot send-now          # envoyer les articles pas encore envoyes
python -m newsbot weekly --dry-run  # apercu du bilan de la semaine
Get-Content .\data\newsbot.log -Tail 30
```

### Le bilan hebdomadaire

Il ne rejoue pas les digests bout à bout : il relit la base et garde les
meilleurs articles de chaque catégorie sur 7 jours (quantité réglable dans
l'app, 6 par catégorie et 2 par source au maximum). Les résumés existant
déjà, il ne collecte rien et n'appelle pas le LLM. Il est automatiquement
désactivé quand la fréquence est déjà hebdomadaire.

---

## Ressources consommées

Mesuré sur la configuration cible (Core Ultra 9 185H, 32 Go de RAM,
RTX 4080 Laptop 12 Go) :

| Phase | VRAM | RAM | Durée mesurée |
|---|---|---|---|
| Collecte des 68 sources | — | ~150 Mo | 70 s en parallèle + 30 à 110 s pour Reddit (séquentiel, plafonné à 180 s) |
| Vectorisation (`bge-m3`) | ~1,2 Go | ~150 Mo | ~60 s au premier run, **15 s** ensuite grâce au cache |
| Résumé de 40 items (`qwen2.5:7b`) | ~5,5 Go | ~150 Mo | **86 s** (2 requêtes en parallèle) |
| Rendu + mail | — | — | < 1 s |
| **Total** | | | **3 à 5 min** |

Sur ~1 000 articles collectés par jour, 40 sont retenus.

Pic VRAM : environ **6 Go**, les deux modèles cohabitant. Il reste 6 Go
libres sur la carte. En dehors du run, NewsBot ne consomme rien (Ollama
décharge les modèles après `keep_alive`, 10 min par défaut).

Sans GPU, tout fonctionne encore sur CPU : compter 10 à 20 s par résumé
au lieu de 3 à 5 s, soit 10 à 15 min pour un digest complet. Si c'est
trop, `--no-llm` ramène le run à environ 2 min avec des résumés
extractifs (sans traduction).

Disque : la base grossit d'environ 2 Mo par semaine. Le cache de vecteurs
est purgé au-delà de 30 jours (`dedup.embedding_cache_days`).

---

## Robustesse

**Coupure réseau pendant un run.** Les sources tombées en erreur réseau
sont retentées en groupe 30 s plus tard. Mesure à l'origine de ce
mécanisme : le 15/09 à 20:03, une coupure d'environ une minute avait fait
échouer 22 sources d'affilée — le digest n'avait eu que 2 articles
Sciences.

**Aucune source ne peut faire tomber un run.** Chaque collecteur capture
ses exceptions et renvoie un rapport d'échec. Le digest se construit avec
ce qui a répondu, et la page HTML liste les sources en erreur.

**Repli sur le dernier contenu connu.** Si un flux tombe, NewsBot rejoue
son dernier contenu connu (moins de 48 h) plutôt que de perdre la source.

**Reddit.** Reddit limite agressivement par IP : en rafale, on récolte
des `429` en série. Les subreddits sont donc appelés **séquentiellement**
avec 8 s de pause, et un backoff progressif en cas de refus. Les 11
subreddits configurés passent sans une seule erreur. Ces valeurs sont
dans `fetch.reddit` si tu veux les ajuster.

**Ollama absent.** Le scoring retombe sur le lexical seul (les
pondérations sont renormalisées) et les résumés deviennent extractifs. Le
digest part quand même.

**Configuration invalide.** Détectée au démarrage, avec la liste des
problèmes, avant toute requête réseau.

Surveillance : `python -m newsbot health` signale les sources qui
échouent plusieurs runs d'affilée.

### Limite connue de la déduplication

Quand plusieurs sites couvrent la même actualité, NewsBot les regroupe si
leurs textes se ressemblent assez — ce qui marche très bien pour les
dépêches reprises telles quelles, y compris d'une langue à l'autre.

En revanche, deux sites qui rédigent *vraiment* différemment sur la même
annonce ne sont pas rapprochés. Mesure faite sur les sources anime : pour
une même annonce, ANN, MyAnimeList et Anime Corner tombent entre 0,58 et
0,79 de similarité, alors que le seuil de reprise est à 0,83 — et le
descendre à 0,78 fusionnerait *Final Fantasy 7 Revelation* avec
*Final Fantasy 7 Rebirth*, deux jeux distincts. Il n'existe pas de seuil
qui attrape les uns sans casser les autres.

Le compromis retenu : un seuil prudent (aucun faux regroupement) plus un
plafond par source. Si une annonce t'arrive quand même en double, le
réflexe le plus efficace est de désactiver la source la plus redondante
dans `sources.yaml` — c'est ce qui est fait par défaut pour Anime Corner,
qui doublonnait Anime News Network.

---

## Dépannage

**« authentification SMTP refusée »** — Gmail exige un *mot de passe
d'application* (validation en deux étapes activée, puis
`myaccount.google.com` → Sécurité → Mots de passe des applications). Le
mot de passe du compte ne fonctionne pas.

**« Ollama injoignable »** — `ollama serve` dans un terminal, puis
`python -m newsbot check-llm`.

**Digest vide ou trop maigre** — la fenêtre est de 2 jours
(`fetch.max_age_days`). Lance `--dry-run --show-rejected` : si tout est
juste sous le seuil, baisse `min_score`.

**Un flux renvoie une erreur** — `python -m newsbot check-sources` donne
le détail. Un flux qui change d'URL se corrige dans `sources.yaml` ;
`enabled: false` le met de côté.

**Rien n'est envoyé** — en dessous de `digest.min_items_to_send` (3 par
défaut), le mail n'est pas expédié. Le message de fin de run l'indique.

---

## Structure

```
newsbot/
  cli.py            interface ligne de commande
  pipeline.py       orchestration du run
  config.py         chargement et validation YAML
  models.py         Item, FetchReport
  store.py          SQLite : items, digests, vecteurs, santé des sources
  fetchers/
    base.py         HTTP, parsing, conversion flux -> Item
    rss.py          flux RSS/Atom génériques
    reddit.py       subreddits, avec gestion du rate-limit
    arxiv.py        arXiv, avec nettoyage des métadonnées
  scoring.py        scoring hybride et choix de catégorie
  dedup.py          déduplication à trois niveaux
  summarize.py      résumé LLM + repli extractif
  render.py         HTML local, HTML e-mail, Markdown, index
  weekly.py         bilan hebdomadaire, renvoi d'un digest
  delivery.py       fréquence d'envoi, composition du mail agrégé
  scheduler.py      passage du planificateur (toutes les 15 min)
  quotas.py         sélection sous quotas (source, catégorie, total)
  runlock.py        verrou : une seule collecte à la fois
  web/
    server.py       serveur HTTP (stdlib), API, tâches lancées depuis l'app
    views.py        pages HTML rendues côté serveur
    icons.py        icônes PNG de l'écran d'accueil (sans Pillow)
    static/         app.css, app.js
  mailer.py         SMTP
  ollama_client.py  embeddings et génération
  textutil.py       nettoyage HTML, URLs canoniques, Jaccard
config/             sources.yaml, interests.yaml, settings.yaml,
                    overrides.json (écrit par l'app)
data/
  newsbot.db        base SQLite
  digests/          digests datés + index.html
  task.log          journal de la tâche planifiée
```

Ajouter un **type** de source (Mastodon, YouTube, newsletter…) : créer un
module dans `fetchers/` exposant
`fetch(source, cfg, store) -> (List[Item], FetchReport)`, puis
l'enregistrer dans le dictionnaire `FETCHERS` de `fetchers/__init__.py`.
