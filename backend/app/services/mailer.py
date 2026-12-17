"""Envio de correo por la API de Gmail (HTTPS), no por SMTP.

Se eligio la API sobre SMTP por dos razones concretas:

  1. Render bloquea los puertos SMTP 25, 465 y 587 en el plan gratuito
     (cambio de septiembre de 2025). La API va por HTTPS al puerto 443,
     que no esta bloqueado, asi que esto SI funciona en produccion.
  2. No necesita "contrasena de aplicacion", que exige verificacion en
     dos pasos y que Google no ofrece en todas las cuentas.

VARIAS CUENTAS REMITENTES. Cada cuenta tiene su propio juego de variables;
la cuenta por defecto (Bellaflor: Armellini y los correos de clientes sin
marca propia) usa las variables sin sufijo, y cualquier otra cuenta usa las
mismas con el sufijo _<CUENTA>:

    cuenta por defecto (None)     cuenta "LAHACIENDA"
    -------------------------     ---------------------------------
    GMAIL_CLIENT_ID               GMAIL_CLIENT_ID_LAHACIENDA
    GMAIL_CLIENT_SECRET           GMAIL_CLIENT_SECRET_LAHACIENDA
    GMAIL_REFRESH_TOKEN           GMAIL_REFRESH_TOKEN_LAHACIENDA
    GMAIL_USER                    GMAIL_USER_LAHACIENDA
    MAIL_FROM_NAME                MAIL_FROM_NAME_LAHACIENDA

GMAIL_REFRESH_TOKEN* se obtiene UNA sola vez por cuenta con
`python scripts/gmail_autorizar.py`, iniciando sesion con ESA cuenta.

Una cuenta con sufijo NUNCA cae a las credenciales de la cuenta por
defecto: un correo de La Hacienda que saliera desde la cuenta de Bellaflor
seria peor que un error.

El refresh token no caduca por tiempo, pero SI se invalida si se revoca
el acceso, se cambia la contrasena de la cuenta o el proyecto de Google
Cloud sigue en modo "Testing" (ahi Google lo caduca a los 7 dias). Para
uso permanente, publicar la app en Google Cloud Console.

Alcance pedido: gmail.send, que solo permite ENVIAR. No da acceso a leer
el buzon: si el token se filtrara, no expone la correspondencia.
"""

import base64
import os
import re
import time
from email.message import EmailMessage
from email.utils import formataddr

import httpx

TOKEN_URL = "https://oauth2.googleapis.com/token"
ENVIO_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SCOPE = "https://www.googleapis.com/auth/gmail.send"
TIMEOUT = float(os.getenv("GMAIL_TIMEOUT", "30"))

# Validacion deliberadamente laxa: solo descarta lo que no puede ser un
# correo. Rechazar direcciones validas por una regex estricta es peor que
# dejar pasar una dudosa, que el servidor rebotara igual.
_CORREO = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Token de acceso cacheado en memoria POR CUENTA: dura una hora y se pide
# uno nuevo solo cuando esta por vencer.
_tokens: dict = {}


class CorreoNoConfigurado(RuntimeError):
    """Faltan las credenciales de OAuth de Gmail."""


class CorreoNoEnviado(RuntimeError):
    """Google rechazo el envio. El mensaje trae el motivo que dio."""


def _var(nombre: str, cuenta: str | None) -> str:
    return os.getenv(f"{nombre}_{cuenta}" if cuenta else nombre, "").strip()


def _sufijo(cuenta: str | None) -> str:
    return f"_{cuenta}" if cuenta else ""


def usuario(cuenta: str | None = None) -> str:
    return _var("GMAIL_USER", cuenta)


def nombre_remitente(cuenta: str | None = None) -> str:
    return _var("MAIL_FROM_NAME", cuenta) or "BLIS"


def configurado(cuenta: str | None = None) -> bool:
    return all(_var(v, cuenta) for v in
               ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN"))


def es_valido(correo: str) -> bool:
    return bool(_CORREO.match((correo or "").strip()))


def normalizar(correos) -> list[str]:
    """Limpia, valida y quita repetidos conservando el orden."""
    vistos, salida = set(), []
    for bruto in correos or []:
        c = (bruto or "").strip()
        clave = c.lower()
        if c and clave not in vistos and es_valido(c):
            vistos.add(clave)
            salida.append(c)
    return salida


def _access_token(cuenta: str | None = None, forzar: bool = False) -> str:
    """Cambia el refresh token por uno de acceso, cacheado hasta que venza."""
    cache = _tokens.setdefault(cuenta, {"valor": None, "vence": 0.0})
    if not forzar and cache["valor"] and time.time() < cache["vence"]:
        return cache["valor"]

    if not configurado(cuenta):
        s = _sufijo(cuenta)
        raise CorreoNoConfigurado(
            f"Faltan GMAIL_CLIENT_ID{s}, GMAIL_CLIENT_SECRET{s} y/o GMAIL_REFRESH_TOKEN{s} "
            "en el servidor. Ver backend/.env.example."
        )

    datos = {
        "client_id": _var("GMAIL_CLIENT_ID", cuenta),
        "client_secret": _var("GMAIL_CLIENT_SECRET", cuenta),
        "refresh_token": _var("GMAIL_REFRESH_TOKEN", cuenta),
        "grant_type": "refresh_token",
    }

    with httpx.Client(timeout=TIMEOUT) as cliente:
        r = cliente.post(TOKEN_URL, data=datos)

    if r.status_code >= 400:
        # El caso tipico es invalid_grant: el refresh token fue revocado, o
        # el proyecto sigue en modo Testing y Google lo caduco a los 7 dias.
        raise CorreoNoConfigurado(
            f"Google rechazo las credenciales{' de ' + cuenta if cuenta else ''} "
            f"({r.status_code}): {r.text[:300]}. "
            "Si dice 'invalid_grant', vuelva a generar el refresh token con "
            "scripts/gmail_autorizar.py."
        )

    cuerpo = r.json()
    cache["valor"] = cuerpo["access_token"]
    # 60 s de margen para no usar un token que vence en el camino.
    cache["vence"] = time.time() + int(cuerpo.get("expires_in", 3600)) - 60
    return cache["valor"]


def verificar(cuenta: str | None = None) -> str:
    """Comprueba las credenciales pidiendo un token, SIN enviar nada.
    Devuelve la direccion remitente configurada."""
    _access_token(cuenta, forzar=True)
    return usuario(cuenta)


def _mensaje(destinatarios: list[str], asunto: str, texto: str, html: str | None,
             imagenes: dict[str, bytes] | None = None, cuenta: str | None = None) -> str:
    mensaje = EmailMessage()
    remitente = usuario(cuenta)
    if remitente:
        mensaje["From"] = formataddr((nombre_remitente(cuenta), remitente))
    mensaje["To"] = ", ".join(destinatarios)
    mensaje["Subject"] = asunto
    mensaje.set_content(texto)
    if html:
        mensaje.add_alternative(html, subtype="html")
        # Imagenes en linea (PNG), referenciadas en el HTML como src="cid:<clave>".
        # Gmail bloquea las imagenes data:base64 dentro del cuerpo, asi que un
        # logo tiene que viajar como parte "related" del HTML.
        parte_html = mensaje.get_payload()[-1]
        for cid, contenido in (imagenes or {}).items():
            parte_html.add_related(contenido, maintype="image", subtype="png", cid=f"<{cid}>")
    return base64.urlsafe_b64encode(mensaje.as_bytes()).decode()


def enviar(destinatarios: list[str], asunto: str, texto: str, html: str | None = None,
           imagenes: dict[str, bytes] | None = None, cuenta: str | None = None) -> list[str]:
    """Envia el correo desde `cuenta` (None = la de Bellaflor) y devuelve
    la lista real de destinatarios.

    Lanza CorreoNoConfigurado si faltan credenciales, ValueError si no
    queda ningun destinatario valido, y CorreoNoEnviado si Google rechaza
    el envio. Aqui no se traga ningun error: un correo que no sale sin
    avisar es peor que un error.
    """
    limpios = normalizar(destinatarios)
    if not limpios:
        raise ValueError("No hay ninguna direccion de correo valida.")

    crudo = _mensaje(limpios, asunto, texto, html, imagenes, cuenta)

    def _post(token: str):
        with httpx.Client(timeout=TIMEOUT) as cliente:
            return cliente.post(
                ENVIO_URL,
                headers={"Authorization": f"Bearer {token}"},
                json={"raw": crudo},
            )

    try:
        r = _post(_access_token(cuenta))
        # Un token cacheado puede haberse invalidado del lado de Google
        # (revocacion, cambio de clave). Se reintenta una vez con uno nuevo.
        if r.status_code == 401:
            r = _post(_access_token(cuenta, forzar=True))
    except httpx.RequestError as exc:
        raise CorreoNoEnviado(f"No se pudo contactar a Google: {exc}")

    if r.status_code >= 400:
        raise CorreoNoEnviado(f"Gmail rechazo el envio ({r.status_code}): {r.text[:300]}")

    return limpios
