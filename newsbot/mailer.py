"""Envoi du digest par e-mail (SMTP, gratuit).

Aucun identifiant n'est stocke dans le depot : les adresses et mots de
passe sont lus dans les variables d'environnement nommees par
settings.yaml (mail.from_env_address / mail.from_env_password / ...).
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Optional, Tuple

from .config import Config

log = logging.getLogger("newsbot.mail")


class MailError(RuntimeError):
    pass


@dataclass
class MailCredentials:
    address: str
    password: str
    recipient: str
    host: str
    port: int
    use_ssl: bool
    from_name: str = "NewsBot"

    def masked(self) -> str:
        return (f"{self.address} -> {self.recipient} via {self.host}:{self.port} "
                f"({'SSL' if self.use_ssl else 'STARTTLS'})")


def load_credentials(cfg: Config) -> MailCredentials:
    """Resout les identifiants depuis l'environnement. Leve MailError si incomplet."""
    addr_var = str(cfg.get("mail.from_env_address", ""))
    pwd_var = str(cfg.get("mail.from_env_password", ""))
    to_var = str(cfg.get("mail.to_env_address", ""))

    address = os.environ.get(addr_var, "").strip()
    password = os.environ.get(pwd_var, "").strip()
    recipient = (cfg.get("mail.to") or "").strip() if cfg.get("mail.to") else ""
    if not recipient and to_var:
        recipient = os.environ.get(to_var, "").strip()

    missing = []
    if not address:
        missing.append(f"{addr_var} (adresse d'expedition)")
    if not password:
        missing.append(f"{pwd_var} (mot de passe d'application)")
    if not recipient:
        missing.append(f"{to_var} (destinataire) ou mail.to dans settings.yaml")
    if missing:
        raise MailError("Variables d'environnement manquantes :\n  - " + "\n  - ".join(missing))

    return MailCredentials(
        address=address,
        password=password,
        recipient=recipient,
        host=str(cfg.get("mail.smtp_host", "smtp.gmail.com")),
        port=int(cfg.get("mail.smtp_port", 465)),
        use_ssl=bool(cfg.get("mail.smtp_ssl", True)),
        from_name=str(cfg.get("mail.from_name", "NewsBot")),
    )


def build_message(creds: MailCredentials, subject: str, html_body: str,
                  text_body: str, attach_html: bool = False,
                  attachment_name: str = "digest.html") -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((creds.from_name, creds.address))
    msg["To"] = creds.recipient
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=creds.address.split("@")[-1])
    msg["X-Mailer"] = "NewsBot (local)"

    msg.set_content(text_body or "Digest NewsBot")
    msg.add_alternative(html_body, subtype="html")

    if attach_html:
        msg.add_attachment(html_body.encode("utf-8"), maintype="text",
                           subtype="html", filename=attachment_name)
    return msg


def send(cfg: Config, subject: str, html_body: str, text_body: str,
         attachment_name: str = "digest.html") -> Tuple[bool, str]:
    """Envoie le digest. Renvoie (succes, message). Ne leve jamais."""
    try:
        creds = load_credentials(cfg)
    except MailError as exc:
        return False, str(exc)

    attach = bool(cfg.get("mail.attach_html", False))
    try:
        msg = build_message(creds, subject, html_body, text_body, attach, attachment_name)
        context = ssl.create_default_context()
        if creds.use_ssl:
            with smtplib.SMTP_SSL(creds.host, creds.port, context=context, timeout=45) as smtp:
                smtp.login(creds.address, creds.password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(creds.host, creds.port, timeout=45) as smtp:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
                smtp.login(creds.address, creds.password)
                smtp.send_message(msg)
        return True, f"envoye a {creds.recipient}"
    except smtplib.SMTPAuthenticationError:
        return False, (
            f"authentification SMTP refusee pour {creds.address}. "
            "Sur Gmail, il faut un mot de passe d'application (et non le mot de "
            "passe du compte), avec la validation en deux etapes activee."
        )
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"


def check(cfg: Config) -> Tuple[bool, str]:
    """Verifie la connexion et l'authentification, sans rien envoyer."""
    try:
        creds = load_credentials(cfg)
    except MailError as exc:
        return False, str(exc)

    try:
        context = ssl.create_default_context()
        if creds.use_ssl:
            with smtplib.SMTP_SSL(creds.host, creds.port, context=context, timeout=30) as smtp:
                smtp.login(creds.address, creds.password)
        else:
            with smtplib.SMTP(creds.host, creds.port, timeout=30) as smtp:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
                smtp.login(creds.address, creds.password)
        return True, f"connexion SMTP OK : {creds.masked()}"
    except smtplib.SMTPAuthenticationError:
        return False, f"authentification refusee pour {creds.address} (mot de passe d'application ?)"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"
