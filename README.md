# NewsBot

Agent de veille local. Il parcourt des flux RSS, des subreddits et arXiv,
filtre selon des centres d'intérêt, résume chaque article retenu en français
et envoie un digest par mail au rythme choisi. Une application web affiche
chaque journée et permet de régler le bot depuis le téléphone.

![Digest du jour](docs/apercu.png)

## Pipeline

```
 1. collecte          68 sources : RSS, subreddits, arXiv
 2. dédup exacte      URL canonique (paramètres de suivi retirés)
 3. dédup historique  titre trop proche d'un article des 10 derniers jours
 4. score             embedding 45 %, mots-clés 35 %, source 10 %, fraîcheur 10 %
 5. seuil             propre à chaque catégorie
 6. dédup reprises    la même actualité sur plusieurs sites ─► une entrée
 7. quotas            par source, par catégorie, puis global
 8. résumé            2 ou 3 phrases en français (LLM local, repli extractif)
 9. rendu             page HTML, Markdown, mail HTML
10. persistance       SQLite : articles vus, digests, cache de vecteurs
11. envoi             mail selon la fréquence réglée
```

## Points notables

- Aucune API payante : filtrage sémantique et résumés tournent sur la machine
  via Ollama.
- Mode essai à blanc qui montre ce qui a été écarté et pourquoi, pour régler
  les seuils.
- Bilan hebdomadaire sans nouvelle collecte ni appel au modèle.
- Identifiants mail lus dans les variables d'environnement.

## Stack

Python, Ollama (`qwen2.5:7b`, `bge-m3`), feedparser, SQLite, SMTP.

## Installation

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
ollama pull qwen2.5:7b
ollama pull bge-m3
```

Sources, centres d'intérêt et réglages : `config/sources.yaml`,
`config/interests.yaml`, `config/settings.yaml`.

## Utilisation

```powershell
python -m newsbot run --dry-run --show-rejected   # essai, rien n'est envoyé
python -m newsbot run --no-mail --open            # digest local dans le navigateur
python -m newsbot run                             # digest et mail
```

## Documentation

[docs/GUIDE.md](docs/GUIDE.md) : choix techniques, réglage de la pertinence,
planification, ressources consommées, robustesse.
