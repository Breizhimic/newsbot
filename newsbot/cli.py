"""Interface en ligne de commande.

    python -m newsbot run [--dry-run] [--no-mail] [--no-llm] [--only X] ...
    python -m newsbot check-sources
    python -m newsbot check-mail [--send]
    python -m newsbot history
    python -m newsbot health
    python -m newsbot serve            interface web (iPhone via Tailscale)
    python -m newsbot tick             passage du planificateur
    python -m newsbot send-now         envoyer maintenant les articles non envoyes
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from . import __version__, mailer, render
from .config import Config, ConfigError, load_config
from .fetchers import fetch_all
from .models import FetchReport, Item
from .ollama_client import OllamaClient
from .pipeline import RunResult, run as run_pipeline
from .store import Store
from .runlock import RunLocked
from .weekly import resend_last, run_weekly


# --------------------------------------------------------------------------
# Console
# --------------------------------------------------------------------------

def _prepare_console() -> None:
    """La console Windows est en cp1252 par defaut : les accents cassent."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def setup_logging(verbose: bool, quiet: bool, log_file: Optional[Path] = None) -> None:
    level = logging.DEBUG if verbose else (logging.WARNING if quiet else logging.INFO)
    handlers: List[logging.Handler] = []

    if sys.stderr is not None:  # None sous pythonw (tache planifiee sans console)
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(level)
        console.setFormatter(logging.Formatter("%(levelname)-7s %(name)-16s %(message)s"))
        handlers.append(console)

    if log_file:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(log_file, encoding="utf-8")
            fh.setLevel(logging.DEBUG if verbose else logging.INFO)
            fh.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)-7s %(name)-16s %(message)s"))
            handlers.append(fh)
        except OSError:
            pass

    logging.basicConfig(level=logging.DEBUG, handlers=handlers, force=True)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def hr(char: str = "-", width: int = 74) -> str:
    return char * width


def p(text: str = "") -> None:
    print(text, flush=True)


# --------------------------------------------------------------------------
# Commande : run
# --------------------------------------------------------------------------

def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    start = datetime.now()
    p(hr("="))
    mode = "DRY-RUN (aucune ecriture, aucun mail)" if args.dry_run else "RUN"
    p(f"NewsBot {__version__} - {mode} - {start.strftime('%d/%m/%Y %H:%M:%S')}")
    p(hr("="))

    n_sources = len(cfg.enabled_sources)
    p(f"{n_sources} sources actives, {len(cfg.categories)} categories")
    p("")

    state = {"phase": "", "sources_done": 0, "t0": time.monotonic()}

    def on_event(kind: str, payload) -> None:
        if kind == "phase":
            state["phase"] = str(payload)
            p(f"[{time.monotonic() - state['t0']:>5.1f}s] -> {payload}")
        elif kind == "source":
            rep: FetchReport = payload  # type: ignore[assignment]
            state["sources_done"] += 1
            flag = "  ok " if rep.ok else "  !! "
            detail = f"{rep.n_fresh:>3} items" if rep.ok else rep.error[:52]
            if not args.quiet:
                p(f"{flag}[{state['sources_done']:>2}/{n_sources}] "
                  f"{rep.source_name[:26]:<26} {detail}")
        elif kind == "dedup":
            d = payload  # type: ignore[assignment]
            p(f"        {d['deja_vus']} deja vus, {d['historique']} doublons "
              f"historiques, {d['restants']} a scorer")
        elif kind == "scored":
            d = payload  # type: ignore[assignment]
            p(f"        {d['retenus']} au-dessus du seuil, {d['ecartes']} ecartes")
        elif kind == "warning":
            p(f"  /!\\ {payload}")
        elif kind == "summary" and args.verbose:
            i, total, item = payload  # type: ignore[misc]
            p(f"     [{i}/{total}] {item.title[:58]}")

    try:
        result = run_pipeline(
            cfg,
            dry_run=args.dry_run,
            no_mail=args.no_mail,
            no_llm=args.no_llm,
            only=args.only,
            limit=args.limit,
            on_event=on_event,
            force_mail=args.force_mail,
        )
    except RunLocked as exc:
        p(f"Impossible de lancer la collecte : {exc}")
        return 3

    _print_report(cfg, result, args)

    if not args.dry_run and args.open and result.html_path:
        webbrowser.open(result.html_path.resolve().as_uri())

    return 0 if result.sources_ok else 1


def _print_report(cfg: Config, r: RunResult, args: argparse.Namespace) -> None:
    p("")
    p(hr())
    p("BILAN")
    p(hr())
    p(f"  collectes ................ {r.n_fetched}")
    p(f"  deja vus (runs anterieurs) {r.n_already_seen}")
    p(f"  doublons historiques ..... {r.n_hist_dupes}")
    p(f"  sous le seuil ............ {r.n_below_threshold}")
    p(f"  reprises regroupees ...... {r.n_batch_dupes}")
    p(f"  hors quota (reportes) .... {len(r.overflow)}")
    p(f"  RETENUS .................. {len(r.digest_items)}")
    p("")
    p(f"  embeddings : {'bge-m3 (semantique)' if r.embeddings_used else 'desactives (lexical seul)'}")
    p(f"  resume     : {cfg.get('llm.model') if r.llm_used else 'extractif (sans LLM)'}")
    p(f"  sources    : {r.sources_ok}/{len(r.reports)} OK")
    p(f"  duree      : {r.duration_s:.1f}s")

    if r.sources_ko:
        p("")
        p(f"  {len(r.sources_ko)} source(s) en erreur (le run continue) :")
        for rep in r.sources_ko:
            p(f"    - {rep.source_name:<26} {rep.error[:60]}")

    # --- contenu du digest ---
    if r.digest_items:
        p("")
        p(hr())
        p("DIGEST")
        p(hr())
        grouped = render.group_by_category(r.digest_items, cfg)
        for cat, rows in grouped:
            p("")
            p(f"{cat.label} ({len(rows)})")
            for it in rows:
                tag = "" if it.summary_method == "llm" else "  [extrait]"
                p(f"  {it.score * 100:>3.0f}%  {it.title[:62]}{tag}")
                p(f"        {it.source_name} - {it.url[:70]}")
                if args.verbose and it.summary_fr:
                    p(f"        > {it.summary_fr[:200]}")
                if args.verbose and it.score_parts:
                    parts = " ".join(f"{k[:4]}={v:.2f}" for k, v in it.score_parts.items())
                    p(f"        ({parts})")

    # --- items ecartes, utile pour regler les seuils ---
    if args.show_rejected and r.dropped:
        p("")
        p(hr())
        p("ECARTES (les 25 plus proches du seuil)")
        p(hr())
        near = sorted([d for d in r.dropped if not d.rejected_by.startswith("exclude")],
                      key=lambda i: i.score, reverse=True)[:25]
        for it in near:
            p(f"  {it.score * 100:>3.0f}%  [{it.category:<11}] {it.title[:52]}")
            p(f"        {it.rejected_by}")
        excluded = [d for d in r.dropped if d.rejected_by.startswith("exclude")]
        if excluded:
            p("")
            p(f"  + {len(excluded)} exclus par mot-cle :")
            for it in excluded[:12]:
                p(f"      {it.rejected_by:<28} {it.title[:44]}")

    # --- sorties ---
    p("")
    p(hr())
    if r.dry_run:
        p("DRY-RUN : aucun fichier ecrit, aucun mail envoye, base inchangee.")
        p("Relance sans --dry-run pour generer et envoyer le digest.")
    else:
        if r.html_path:
            p(f"  page HTML   {r.html_path}")
        if r.md_path:
            p(f"  markdown    {r.md_path}")
        if r.index_path:
            p(f"  historique  {r.index_path}")
        status = "envoye" if r.mail_sent else "NON envoye"
        p(f"  mail        {status} - {r.mail_message}")
    p(hr())


# --------------------------------------------------------------------------
# Commande : check-sources
# --------------------------------------------------------------------------

def cmd_check_sources(cfg: Config, args: argparse.Namespace) -> int:
    p(hr("="))
    p("Verification des sources")
    p(hr("="))
    sources = cfg.enabled_sources
    if args.only:
        wanted = set(args.only)
        sources = [s for s in sources
                   if s.id in wanted or s.category in wanted or s.type in wanted]
    p(f"{len(sources)} source(s) a tester "
      "(Reddit est sequentiel avec pause : comptez ~1 min de plus)")
    p("")

    db_path = cfg.path("paths.database", "data/newsbot.db")
    store = Store(db_path, readonly=True)
    try:
        done = {"n": 0}

        def on_progress(rep: FetchReport) -> None:
            done["n"] += 1
            flag = "ok " if rep.ok else "ERR"
            detail = f"{rep.n_fresh:>3} recents / {rep.n_items:>3} lus" if rep.ok else rep.error[:48]
            p(f"  {flag} [{done['n']:>2}/{len(sources)}] "
              f"{rep.source_name[:28]:<28} {detail}  ({rep.duration_s:.1f}s)")

        _items, reports = fetch_all(
            cfg, store, only=args.only, on_progress=on_progress)
    finally:
        store.close()

    ok = [r for r in reports if r.ok]
    ko = [r for r in reports if not r.ok]
    p("")
    p(hr())
    p(f"{len(ok)}/{len(reports)} sources OK")
    if ko:
        p("")
        p("En erreur :")
        for r in ko:
            p(f"  - {r.source_name:<28} {r.error}")
        p("")
        p("Une source en erreur ne bloque jamais un run : elle est ignoree, et")
        p("son dernier contenu connu est rejoue s'il date de moins de 48 h.")
        p("Pour la desactiver : enabled: false dans config/sources.yaml")
    return 0


# --------------------------------------------------------------------------
# Commande : check-mail
# --------------------------------------------------------------------------

def cmd_check_mail(cfg: Config, args: argparse.Namespace) -> int:
    p(hr("="))
    p("Configuration e-mail")
    p(hr("="))
    try:
        creds = mailer.load_credentials(cfg)
    except mailer.MailError as exc:
        p(f"  ECHEC : {exc}")
        return 1

    p(f"  expediteur   {creds.address}  (variable {cfg.get('mail.from_env_address')})")
    p(f"  destinataire {creds.recipient}")
    p(f"  serveur      {creds.host}:{creds.port} "
      f"({'SSL' if creds.use_ssl else 'STARTTLS'})")
    p("")
    p("  test de connexion et d'authentification...")
    ok, msg = mailer.check(cfg)
    p(f"  {'OK' if ok else 'ECHEC'} : {msg}")
    if not ok:
        return 1

    if args.send:
        p("")
        p(f"  envoi d'un mail de test a {creds.recipient}...")
        now = datetime.now()
        sample = [Item(
            id="test", source_id="test", source_name="NewsBot",
            source_type="rss", home_category=cfg.categories[0].id,
            category=cfg.categories[0].id,
            title="Mail de test NewsBot",
            url="https://localhost/newsbot",
            canonical_url="https://localhost/newsbot",
            summary_fr=("Si tu lis ceci, la chaine d'envoi fonctionne : "
                        "SMTP, authentification et rendu HTML sont operationnels. "
                        "Le digest quotidien arrivera dans ce format."),
            summary_method="llm", score=1.0, published_at=now,
        )]
        ok, msg = mailer.send(
            cfg, "NewsBot - mail de test",
            render.render_email(sample, cfg, now, [], 1),
            render.render_email_text(sample, cfg, now),
        )
        p(f"  {'OK' if ok else 'ECHEC'} : {msg}")
        return 0 if ok else 1

    p("")
    p("  (aucun mail envoye. Ajoute --send pour envoyer un mail de test.)")
    return 0


# --------------------------------------------------------------------------
# Commande : check-llm
# --------------------------------------------------------------------------

def cmd_check_llm(cfg: Config, args: argparse.Namespace) -> int:
    p(hr("="))
    p("Configuration Ollama")
    p(hr("="))
    client = OllamaClient(
        base_url=str(cfg.get("llm.base_url", "http://localhost:11434")),
        model=str(cfg.get("llm.model", "qwen2.5:7b")),
        embed_model=str(cfg.get("llm.embed_model", "bge-m3")),
        timeout=float(cfg.get("llm.timeout_seconds", 120)),
    )
    p(f"  serveur         {client.base_url}")
    if not client.available:
        p("  ECHEC : Ollama ne repond pas.")
        p("  Demarre-le avec :  ollama serve")
        p("  Sans Ollama, NewsBot fonctionne quand meme (scoring lexical +")
        p("  resume extractif), mais sans traduction ni reformulation.")
        return 1
    p("  OK : Ollama repond")
    p(f"  modele resume   {client.model}")
    p(f"  modele vecteurs {client.embed_model}")

    missing = client.missing_models()
    if missing:
        p("")
        p(f"  /!\\ modeles absents : {', '.join(missing)}")
        for m in missing:
            p(f"      ollama pull {m}")
        return 1

    p("")
    p("  test d'embedding...")
    vec = client.embed(["Test de vectorisation en francais."])[0]
    p(f"  {'OK' if vec else 'ECHEC'} : dimension {len(vec) if vec else 0}")

    p("  test de resume (peut prendre quelques secondes au premier appel)...")
    out = client.chat(
        "Tu resumes en francais, en une phrase, sans preambule.",
        "Titre : OpenAI publie un nouveau modele\n"
        "Contenu : The company released a new model that runs faster and costs less.")
    if out:
        p(f"  OK : {out[:160]}")
    else:
        p("  ECHEC : pas de reponse du modele")
        return 1
    return 0


# --------------------------------------------------------------------------
# Commandes : history / health / stats
# --------------------------------------------------------------------------

def cmd_history(cfg: Config, args: argparse.Namespace) -> int:
    store = Store(cfg.path("paths.database", "data/newsbot.db"), readonly=True)
    try:
        rows = store.history(limit=args.limit or 30)
        if not rows:
            p("Aucun digest genere pour l'instant.")
            return 0
        p(hr("="))
        p(f"{len(rows)} dernier(s) digest(s)")
        p(hr("="))
        p(f"  {'date':<12} {'items':>6} {'mail':>6}   fichier")
        for row in rows:
            mail = "oui" if row["mail_sent"] else "non"
            fname = Path(row["html_path"]).name if row["html_path"] else "-"
            p(f"  {row['run_date']:<12} {row['n_items']:>6} {mail:>6}   {fname}")
        st = store.stats()
        p("")
        p(f"  base : {st['items']} items connus, {st['digests']} digests, "
          f"{st['embeddings']} vecteurs en cache")
        index = cfg.path("paths.digests_dir", "data/digests") / "index.html"
        if index.exists():
            p(f"  historique navigable : {index}")
    finally:
        store.close()
    return 0


def cmd_health(cfg: Config, args: argparse.Namespace) -> int:
    store = Store(cfg.path("paths.database", "data/newsbot.db"), readonly=True)
    try:
        rows = store.health()
        if not rows:
            p("Aucune donnee : lance d'abord 'run' ou 'check-sources'.")
            return 0
        p(hr("="))
        p("Sante des sources")
        p(hr("="))
        p(f"  {'source':<30} {'items':>6} {'echecs':>7} {'serie':>6}")
        for row in rows:
            streak = row["consecutive_errors"]
            flag = " <-- a verifier" if streak >= 3 else ""
            p(f"  {(row['source_name'] or row['source_id'])[:30]:<30} "
              f"{row['last_n_items']:>6} "
              f"{row['total_errors']:>3}/{row['total_runs']:<3} {streak:>6}{flag}")
            if streak >= 3 and row["last_error"]:
                p(f"      {row['last_error'][:66]}")
    finally:
        store.close()
    return 0


# --------------------------------------------------------------------------
# Commandes : weekly / resend
# --------------------------------------------------------------------------

def cmd_weekly(cfg: Config, args: argparse.Namespace) -> int:
    p(hr("="))
    mode = "DRY-RUN" if args.dry_run else "RETROSPECTIVE HEBDOMADAIRE"
    p(f"NewsBot {__version__} - {mode}")
    p(hr("="))

    r = run_weekly(cfg, dry_run=args.dry_run, no_mail=args.no_mail)

    p(f"  periode .................. {r.period_start:%d/%m} au {r.period_end:%d/%m}")
    p(f"  digests quotidiens ....... {r.n_daily_digests}")
    p(f"  items candidats .......... {r.n_candidates}")
    p(f"  RETENUS .................. {len(r.items)}")

    if not r.items:
        p("")
        p("  Aucun item sur la periode : lance d'abord des digests quotidiens.")
        return 0

    p("")
    for cat, rows in render.group_by_category(r.items, cfg):
        p(f"{cat.label} ({len(rows)})")
        for it in rows:
            p(f"  {it.score * 100:>3.0f}%  {it.title[:64]}")
            if args.verbose and it.summary_fr:
                p(f"        > {it.summary_fr[:180]}")
        p("")

    p(hr())
    if r.dry_run:
        p("DRY-RUN : aucun fichier ecrit, aucun mail envoye.")
    else:
        if r.html_path:
            p(f"  page HTML   {r.html_path}")
        if r.md_path:
            p(f"  markdown    {r.md_path}")
        p(f"  mail        {'envoye' if r.mail_sent else 'NON envoye'} - {r.mail_message}")
    p(hr())
    return 0


def cmd_resend(cfg: Config, args: argparse.Namespace) -> int:
    p("Renvoi du dernier digest genere (aucune collecte, aucun appel au LLM)...")
    ok, msg, n = resend_last(cfg)
    p(f"  {'OK' if ok else 'ECHEC'} : {msg}" + (f" ({n} items)" if n else ""))
    return 0 if ok else 1


# --------------------------------------------------------------------------
# Commandes : serve / tick / send-now
# --------------------------------------------------------------------------

def cmd_serve(cfg: Config, args: argparse.Namespace) -> int:
    from .web.server import serve

    host = args.host or str(cfg.get("web.host", "127.0.0.1"))
    port = int(args.port or cfg.get("web.port", 8800))
    p(f"Interface web : http://{host}:{port}")
    public = cfg.get("web.public_url")
    if public:
        p(f"Depuis l'iPhone (tailnet) : {public}")
    try:
        serve(host, port, args.config)
    except OSError as exc:
        logging.getLogger("newsbot.web").error("demarrage impossible sur %s:%s : %s", host, port, exc)
        p(f"Demarrage impossible sur {host}:{port} : {exc}")
        return 1
    return 0


def cmd_tick(cfg: Config, args: argparse.Namespace) -> int:
    from .scheduler import tick

    for note in tick(cfg, dry_run=args.dry_run):
        p(note)
    return 0


def cmd_send_now(cfg: Config, args: argparse.Namespace) -> int:
    from . import delivery

    p("Envoi des articles pas encore envoyes...")
    store = Store(cfg.path("paths.database", "data/newsbot.db"))
    try:
        out = delivery.deliver(cfg, store, force=True)
    finally:
        store.close()
    p(f"  {'OK' if out.sent else 'NON ENVOYE'} : {out.message}"
      + (f" ({len(out.items)} articles)" if out.items else ""))
    return 0 if out.sent else 1


# --------------------------------------------------------------------------
# Parseur
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="newsbot",
        description="Agent de veille local : RSS / Reddit / arXiv -> digest quotidien "
                    "resume en francais. 100% local, aucune API payante.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exemples :\n"
            "  python -m newsbot run --dry-run --show-rejected   essai a blanc, sans rien ecrire\n"
            "  python -m newsbot run                             digest complet + mail\n"
            "  python -m newsbot run --no-mail --open            digest local, ouvre la page\n"
            "  python -m newsbot run --only golf --dry-run       ne teste qu'une categorie\n"
            "  python -m newsbot check-sources                   teste tous les flux\n"
            "  python -m newsbot check-llm                       verifie Ollama\n"
            "  python -m newsbot check-mail --send               envoie un mail de test\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"NewsBot {__version__}")
    parser.add_argument("--config", metavar="DIR", default=None,
                        help="repertoire de configuration (defaut : ./config)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="detail du scoring et des resumes")
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="masque la progression source par source")

    # -v / -q acceptes des deux cotes de la sous-commande : "newsbot -v run"
    # comme "newsbot run -v". SUPPRESS evite que le defaut du sous-parseur
    # n'ecrase une valeur donnee avant la sous-commande.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="store_true",
                        default=argparse.SUPPRESS,
                        help="detail du scoring et des resumes")
    common.add_argument("-q", "--quiet", action="store_true",
                        default=argparse.SUPPRESS,
                        help="masque la progression source par source")

    sub = parser.add_subparsers(dest="command")

    # ---- run ----
    run_p = sub.add_parser("run", parents=[common],
                           help="collecte, filtre, resume et envoie le digest")
    run_p.add_argument("--dry-run", action="store_true",
                       help="tout executer sauf l'ecriture des fichiers, la base et le mail")
    run_p.add_argument("--no-mail", action="store_true",
                       help="generer le digest sans l'envoyer")
    run_p.add_argument("--no-llm", action="store_true",
                       help="forcer le resume extractif (sans Ollama)")
    run_p.add_argument("--only", nargs="+", metavar="X", default=None,
                       help="restreindre a des id de source, categories ou types")
    run_p.add_argument("--limit", type=int, default=None, metavar="N",
                       help="plafonner le digest a N items, quotas ignores")
    run_p.add_argument("--show-rejected", action="store_true",
                       help="lister les items ecartes (pour regler les seuils)")
    run_p.add_argument("--open", action="store_true",
                       help="ouvrir la page HTML a la fin")
    run_p.add_argument("--force-mail", action="store_true",
                       help="envoyer le mail meme si la frequence ne le prevoit pas")
    run_p.set_defaults(func=cmd_run)

    # ---- weekly ----
    wk = sub.add_parser("weekly", parents=[common],
                        help="retrospective de la semaine (sans recollecte)")
    wk.add_argument("--dry-run", action="store_true",
                    help="afficher sans ecrire ni envoyer")
    wk.add_argument("--no-mail", action="store_true", help="ne pas envoyer")
    wk.set_defaults(func=cmd_weekly)

    # ---- serve ----
    sv = sub.add_parser("serve", parents=[common],
                        help="interface web (a exposer via tailscale serve)")
    sv.add_argument("--host", default=None, help="defaut : web.host (127.0.0.1)")
    sv.add_argument("--port", type=int, default=None, help="defaut : web.port (8800)")
    sv.set_defaults(func=cmd_serve)

    # ---- tick ----
    tk = sub.add_parser("tick", parents=[common],
                        help="passage du planificateur (tache toutes les 15 min)")
    tk.add_argument("--dry-run", action="store_true", help="afficher les decisions sans agir")
    tk.set_defaults(func=cmd_tick)

    # ---- send-now ----
    sn = sub.add_parser("send-now", parents=[common],
                        help="envoyer maintenant les articles pas encore envoyes")
    sn.set_defaults(func=cmd_send_now)

    # ---- resend ----
    rs = sub.add_parser("resend", parents=[common],
                        help="renvoyer par mail le dernier digest genere")
    rs.set_defaults(func=cmd_resend)

    # ---- check-sources ----
    cs = sub.add_parser("check-sources", parents=[common], help="tester tous les flux configures")
    cs.add_argument("--only", nargs="+", metavar="X", default=None,
                    help="restreindre a des id de source, categories ou types")
    cs.set_defaults(func=cmd_check_sources)

    # ---- check-mail ----
    cm = sub.add_parser("check-mail", parents=[common], help="verifier la configuration SMTP")
    cm.add_argument("--send", action="store_true",
                    help="envoyer reellement un mail de test")
    cm.set_defaults(func=cmd_check_mail)

    # ---- check-llm ----
    cl = sub.add_parser("check-llm", parents=[common], help="verifier Ollama et les modeles")
    cl.set_defaults(func=cmd_check_llm)

    # ---- history ----
    hi = sub.add_parser("history", parents=[common], help="lister les digests precedents")
    hi.add_argument("--limit", type=int, default=30, metavar="N")
    hi.set_defaults(func=cmd_history)

    # ---- health ----
    he = sub.add_parser("health", parents=[common], help="etat de sante des sources")
    he.set_defaults(func=cmd_health)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _prepare_console()
    parser = build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "command", None):
        parser.print_help()
        return 0

    # valeurs par defaut pour les sous-commandes qui n'ont pas ces options
    for attr, default in (("dry_run", False), ("no_mail", False), ("no_llm", False),
                          ("only", None), ("limit", None), ("force_mail", False),
                          ("show_rejected", False), ("open", False)):
        if not hasattr(args, attr):
            setattr(args, attr, default)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        _prepare_console()
        print(f"Configuration invalide :\n{exc}", file=sys.stderr)
        return 2

    setup_logging(args.verbose, args.quiet, cfg.path("paths.log_file", "data/newsbot.log"))

    try:
        return int(args.func(cfg, args))
    except KeyboardInterrupt:
        print("\nInterrompu.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
