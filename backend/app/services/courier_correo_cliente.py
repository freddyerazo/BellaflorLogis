"""Correo al cliente con el estado de su envio por UPS/FedEx (Fedex-Ups See).

Un correo por FACTURA COMERCIAL (dartis_ventas.id_comercializadora), no por
id_pedido: una factura comercial agrupa de 1 a 3 id_pedido -- uno por finca
(Expoflor, Oasisflower, Amazingroses) -- y siempre de un mismo cliente. El
cliente piensa en su factura, no en los pedidos internos de cada finca, asi
que el correo lleva todos los trackings de todos esos pedidos juntos.

Contenido (en ingles, como el resto de correos a clientes de EEUU):
  - tallos por finca y producto (dartis_ventas.total_tallos), con total
  - cada tracking con su estado del manifiesto del courier y la entrega
    programada, con enlace a la pagina de rastreo de UPS/FedEx

El estado del courier es el que trae el MANIFIESTO (no hay tracking en vivo,
ver courier_reconciliation). El PDF de FedEx no trae estado: para FedEx el
correo dice "See tracking link" en vez de inventar uno.

Destinatarios: customers.email del cliente generico de ese nombre Dartis
(ver _CORREOS_CLIENTE: NO se usa dartis_ventas.customer_id). La columna
admite varios correos separados por coma o punto y coma. Se pueden
sobrescribir al enviar.

Estilo: el de la plantilla que paso el usuario el 2026-12-08 (paleta
espresso/oliva/terracota, titulos en Georgia, esquinas rectas). La MARCA
depende del cliente: LA HACIENDA FLOWERS INC lleva la suya (logo, sello,
barra y pie con su web); cualquier otro cliente lleva el mismo estilo con
marca Bellaflor. Para agregar otra marca, sumar una entrada en MARCAS.

El logo va en dos formas: como data:base64 en el .html descargado (y en la
vista previa), y como imagen en linea cid: en el correo enviado -- Gmail
bloquea las imagenes data:base64 dentro del cuerpo de un correo.
"""

import base64
import re
from datetime import datetime
from html import escape
from pathlib import Path

from sqlalchemy import text

from app.database.connection import engine
from app.services import mailer
from app.services.courier_reconciliation import _normalizar_courier

_LINEAS = """
    SELECT dv.id_pedido, dv.empresa, dv.cliente, dv.destinatario, dv.fecha,
           dv.agencia_carga, dv.especie, dv.tipo_caja,
           dv.total_piezas, dv.total_tallos, dv.customer_id
    FROM dartis_ventas dv
    WHERE dv.id_comercializadora = :ic AND dv.active = true
    ORDER BY dv.empresa, dv.id_pedido, dv.especie
"""

_BULTOS = """
    SELECT factura, courier, detalle_bultos, estado_csv, entrega_programada, tracking
    FROM courier_reconciliation
    WHERE factura = ANY(:pedidos)
    ORDER BY factura
"""

# El cliente GENERICO de ese nombre Dartis (sin destinatario puntual), no
# dartis_ventas.customer_id: cuando un cliente tiene sub-clientes de
# Auditoria de Etiquetas (DST-..., mismo dartis_name con destinatario), el
# importador vincula customer_id a cualquiera de ellos -- LA HACIENDA FLOWERS
# quedo apuntando a su sub-cliente EVERYDAY FLOWERS. Si no hay generico, se
# cae a customer_name igual al nombre Dartis.
_CORREOS_CLIENTE = """
    SELECT customer_name, email FROM customers
    WHERE active AND (
          (LOWER(TRIM(dartis_name)) = LOWER(TRIM(:cliente)) AND COALESCE(TRIM(destinatario), '') = '')
       OR (LOWER(TRIM(customer_name)) = LOWER(TRIM(:cliente))
           AND NOT EXISTS (SELECT 1 FROM customers g WHERE g.active
                           AND LOWER(TRIM(g.dartis_name)) = LOWER(TRIM(:cliente))
                           AND COALESCE(TRIM(g.destinatario), '') = ''))
    )
"""

# La FLORISTERIA DESTINO (Ship to): el sub-cliente DST-... de ese nombre
# Dartis cuyo destinatario (o nombre) coincide con dartis_ventas.destinatario
# de la factura. Decision del usuario (2026-12-17): el correo es para el
# destino; si el destino no tiene correo, se cae al cliente generico.
_CORREOS_DESTINO = """
    SELECT customer_name, email FROM customers
    WHERE active
      AND LOWER(TRIM(dartis_name)) = LOWER(TRIM(:cliente))
      AND COALESCE(TRIM(destinatario), '') <> ''
      AND (LOWER(TRIM(destinatario)) = ANY(:destinos) OR LOWER(TRIM(customer_name)) = ANY(:destinos))
"""

_ULTIMO_ENVIO = """
    SELECT enviado_at, destinatarios FROM courier_correos_cliente
    WHERE id_comercializadora = :ic ORDER BY enviado_at DESC LIMIT 1
"""

_SEPARADOR = re.compile(r"[,;\s]+")

_URL_TRACKING = {
    "UPS": "https://www.ups.com/track?track=yes&trackNums={}&loc=en_US",
    "FEDEX": "https://www.fedex.com/fedextrack/?trknbr={}",
}


def _correos(texto: str | None) -> list[str]:
    return [c for c in _SEPARADOR.split(texto or "") if c]


def _tallos(v) -> int:
    return int(v or 0)


def datos(ic: int) -> dict | None:
    with engine.connect() as conn:
        lineas = [dict(r) for r in conn.execute(text(_LINEAS), {"ic": ic}).mappings()]
        if not lineas:
            return None
        pedidos = sorted({l["id_pedido"] for l in lineas})
        conciliacion = [dict(r) for r in conn.execute(
            text(_BULTOS), {"pedidos": pedidos}).mappings()]
        cliente = lineas[0]["cliente"]
        destinos_venta = sorted({" ".join(l["destinatario"].lower().split())
                                 for l in lineas if l["destinatario"]})
        destinos = [dict(r) for r in conn.execute(
            text(_CORREOS_DESTINO), {"cliente": cliente, "destinos": destinos_venta}).mappings()
        ] if destinos_venta else []
        clientes = [dict(r) for r in conn.execute(
            text(_CORREOS_CLIENTE), {"cliente": cliente}).mappings()]
        ultimo = conn.execute(text(_ULTIMO_ENVIO), {"ic": ic}).mappings().first()

    # --- tallos por finca + producto -------------------------------------
    productos: dict[tuple, int] = {}
    cajas_pedido: dict[int, float] = {}
    for l in lineas:
        clave = (l["empresa"] or "", l["especie"] or "")
        productos[clave] = productos.get(clave, 0) + _tallos(l["total_tallos"])
        cajas_pedido[l["id_pedido"]] = cajas_pedido.get(l["id_pedido"], 0) + float(l["total_piezas"] or 0)

    # --- trackings -------------------------------------------------------
    trackings = []
    for c in conciliacion:
        courier = c["courier"]
        detalle = c["detalle_bultos"] or (
            [{"tracking": c["tracking"], "estado": c["estado_csv"],
              "entrega_programada": c["entrega_programada"]}] if c["tracking"] else [])
        for b in detalle:
            if not b.get("tracking"):
                continue
            trackings.append({
                "id_pedido": c["factura"],
                "courier": courier,
                "tracking": b["tracking"],
                "estado": b.get("estado") or None,
                "entrega_programada": b.get("entrega_programada") or None,
            })
    pedidos_con_tracking = {t["id_pedido"] for t in trackings}
    pedidos_sin_tracking = [p for p in pedidos if p not in pedidos_con_tracking]

    couriers = sorted({_normalizar_courier(l["agencia_carga"]) for l in lineas})
    destinatarios_venta = sorted({l["destinatario"] for l in lineas if l["destinatario"]})
    # Primero la floristeria destino; si ninguna tiene correo, el cliente general.
    correos_destino = mailer.normalizar([c for x in destinos for c in _correos(x["email"])])
    correos_cliente = mailer.normalizar([c for x in clientes for c in _correos(x["email"])])
    if correos_destino:
        correos, origen = correos_destino, "destino"
    elif correos_cliente:
        correos, origen = correos_cliente, "cliente"
    else:
        correos, origen = [], None
    # Para el aviso del modal: que registros existen pero sin correo, y que
    # Ship to no tiene ningun registro DST-... en customers.
    sin_correo = sorted({x["customer_name"] for x in destinos + clientes if not _correos(x["email"])})
    con_registro = {" ".join((x["customer_name"] or "").lower().split()) for x in destinos}
    destinos_sin_registro = [d for d in destinatarios_venta
                             if " ".join(d.lower().split()) not in con_registro]

    return {
        "id_comercializadora": ic,
        "cliente": lineas[0]["cliente"],
        "ship_to": ", ".join(destinatarios_venta),
        "fecha": max(l["fecha"] for l in lineas if l["fecha"]) if any(l["fecha"] for l in lineas) else None,
        "couriers": couriers,
        "pedidos": pedidos,
        "pedidos_sin_tracking": pedidos_sin_tracking,
        "productos": [{"finca": f, "producto": p, "tallos": t}
                      for (f, p), t in productos.items()],
        "total_tallos": sum(productos.values()),
        "total_cajas": round(sum(cajas_pedido.values())),
        "trackings": trackings,
        "destinatarios": correos,
        "origen_correo": origen,  # "destino" | "cliente" | None
        "clientes_sin_correo": sin_correo,
        "destinos_sin_registro": destinos_sin_registro,
        "ultimo_envio": dict(ultimo) if ultimo else None,
    }


def _fecha_txt(d) -> str:
    return d.strftime("%b %d, %Y") if d else "—"


def _asunto(d: dict) -> str:
    return f"Shipment status - Invoice {d['id_comercializadora']} - {d['cliente']}"


# --- Marcas --------------------------------------------------------------

_DIR_MARCAS = Path(__file__).parent / "marcas"

# "cuenta" = cuenta remitente en mailer (None = la de Bellaflor, variables
# GMAIL_* sin sufijo; "LAHACIENDA" = variables GMAIL_*_LAHACIENDA).
MARCA_BELLAFLOR = {
    "cuenta": None,
    "logo": None,
    "logo_alt": "Bellaflor Group",
    "barra": "Direct from Ecuador &middot; Fresh Highland Flowers",
    "sello_1": "Bellaflor",
    "sello_2": "Group",
    "sello_3": "Ecuador",
    "pie_nombre": "Bellaflor Group",
    "pie_lema": "Logistics Department",
    "web": None,
}

# Clave: nombre del cliente en Dartis, en minusculas y sin espacios extra.
MARCAS = {
    "la hacienda flowers inc": {
        "cuenta": "LAHACIENDA",
        "logo": "la_hacienda_logo.png",
        "logo_alt": "La Hacienda Flowers",
        "barra": "Direct from Ecuador &middot; Premium Highland Blooms",
        "sello_1": "La Hacienda",
        "sello_2": "Flowers",
        "sello_3": "Ecuador &middot; Est. 2011",
        "pie_nombre": "La Hacienda Flowers, Inc.",
        "pie_lema": "Shop directly from Ecuador to your business door.",
        "web": "https://lahaciendaflowers.com/",
    },
}

CID_LOGO = "logo-marca"


def marca_de(cliente: str | None) -> dict:
    return MARCAS.get(" ".join((cliente or "").lower().split()), MARCA_BELLAFLOR)


def _logo_bytes(marca: dict) -> bytes | None:
    return (_DIR_MARCAS / marca["logo"]).read_bytes() if marca["logo"] else None


# --- Cuerpos ---------------------------------------------------------------

# Paleta de la plantilla
_ESPRESSO, _CAFE, _OLIVA, _TERRACOTA = "#36241b", "#4a382e", "#5f6b4e", "#c2593f"
_ARENA, _CREMA, _BORDE, _LINEA, _ETIQUETA = "#d6b89c", "#faf7f2", "#e6dfd5", "#efeae2", "#8c6d46"
_SERIF = "Georgia,'Times New Roman',serif"


def _cuerpos(d: dict, logo_src: str | None) -> tuple[str, str]:
    """(texto plano, html). `logo_src` es el src del <img> del logo
    (data:base64 o cid:), o None si la marca no tiene logo."""
    ic = d["id_comercializadora"]
    fecha = _fecha_txt(d["fecha"])
    couriers = " / ".join("FedEx" if c == "FEDEX" else c for c in d["couriers"])
    m = marca_de(d["cliente"])

    # --- texto plano -----------------------------------------------------
    t = [
        "Good day,",
        "",
        f"Please find below the shipment status for invoice {ic}.",
        "",
        f"  Customer:   {d['cliente']}",
        f"  Ship to:    {d['ship_to'] or '—'}",
        f"  Ship date:  {fecha}",
        f"  Courier:    {couriers}",
        "",
        "TRACKING",
    ]
    for tr in d["trackings"]:
        estado = tr["estado"] or "See tracking link"
        entrega = f" - scheduled delivery {tr['entrega_programada']}" if tr["entrega_programada"] else ""
        t.append(f"  {tr['courier']} {tr['tracking']}: {estado}{entrega}")
        t.append("    " + _URL_TRACKING.get(tr["courier"], "{}").format(tr["tracking"]))
    if not d["trackings"]:
        t.append("  Tracking numbers will be shared as soon as they are available.")
    t += ["", "STEMS"]
    for p in d["productos"]:
        t.append(f"  {p['finca']:<28} {p['producto']:<20} {p['tallos']:>7,}")
    t += [f"  {'Total':<49} {d['total_tallos']:>7,}"]
    t += ["", "Kindly let us know if you need any additional information.", "", "Best regards,",
          m["pie_nombre"]]
    texto = "\n".join(t)

    # --- html ------------------------------------------------------------
    th = (f"padding:10px 12px;text-align:left;font-size:11px;letter-spacing:0.08em;"
          f"text-transform:uppercase;color:{_ETIQUETA};border-bottom:1px solid #d8cfc2;font-weight:700;")

    def borde(i, n):
        return "" if i == n - 1 else f"border-bottom:1px solid {_LINEA};"

    n = len(d["productos"])
    filas_tallos = "".join(
        f'<tr><td style="padding:8px 12px;{borde(i, n + 1)}color:{_CAFE};">{escape(p["finca"])}</td>'
        f'<td style="padding:8px 12px;{borde(i, n + 1)}color:{_ESPRESSO};font-weight:600;">{escape(p["producto"])}</td>'
        f'<td style="padding:8px 12px;{borde(i, n + 1)}text-align:right;font-variant-numeric:tabular-nums;'
        f'color:{_ESPRESSO};">{p["tallos"]:,}</td></tr>'
        for i, p in enumerate(d["productos"]))

    def fila_tracking(i, nt, tr):
        b = borde(i, nt)
        url = escape(_URL_TRACKING.get(tr["courier"], "#").format(tr["tracking"]))
        courier = "FedEx" if tr["courier"] == "FEDEX" else escape(tr["courier"])
        if tr["estado"]:
            relleno = _OLIVA if tr["estado"].strip().lower() == "delivered" else _ESPRESSO
            estado = (f'<span style="display:inline-block;padding:3px 10px;border-radius:999px;'
                      f'background-color:{relleno};color:#ffffff;font-size:11px;font-weight:600;">'
                      f'{escape(tr["estado"])}</span>')
        else:
            estado = (f'<a href="{url}" style="display:inline-block;padding:3px 10px;border:1px solid {_TERRACOTA};'
                      f'border-radius:999px;color:{_TERRACOTA};font-size:11px;text-decoration:none;'
                      f'font-weight:600;">See tracking link</a>')
        entrega = escape(tr["entrega_programada"]) if tr["entrega_programada"] else "&mdash;"
        color_entrega = _ESPRESSO if tr["entrega_programada"] else _ETIQUETA
        return (f'<tr><td style="padding:9px 12px;{b}color:{_ESPRESSO};">{courier}</td>'
                f'<td style="padding:9px 12px;{b}font-family:Consolas,monospace;">'
                f'<a href="{url}" style="color:{_TERRACOTA};text-decoration:none;font-weight:600;'
                f'border-bottom:1px solid {_TERRACOTA};">{escape(tr["tracking"])}</a></td>'
                f'<td style="padding:9px 12px;{b}">{estado}</td>'
                f'<td style="padding:9px 12px;{b}color:{color_entrega};">{entrega}</td></tr>')

    nt = len(d["trackings"])
    filas_tracking = "".join(fila_tracking(i, nt, tr) for i, tr in enumerate(d["trackings"])) or (
        f'<tr><td colspan="4" style="padding:10px 12px;color:{_ETIQUETA};">'
        'Tracking numbers will be shared as soon as they are available.</td></tr>')

    def dato(etiqueta, valor, peso=600):
        return (f'<tr><td style="padding:5px 16px 5px 0;color:{_ETIQUETA};text-transform:uppercase;'
                f'letter-spacing:0.08em;font-size:11px;font-weight:600;width:110px;">{etiqueta}</td>'
                f'<td style="padding:5px 0;font-weight:{peso};color:{_ESPRESSO};">{escape(valor or "—")}</td></tr>')

    def seccion(sobre, titulo, margen):
        return (f'<div style="font-size:10px;letter-spacing:0.16em;text-transform:uppercase;color:{_ETIQUETA};'
                f'font-weight:700;margin:{margen};">{sobre}</div>'
                f'<h3 style="font-family:{_SERIF};font-size:20px;font-weight:400;margin:0 0 12px;'
                f'color:{_ESPRESSO};">{titulo}</h3>')

    bloque_logo = (
        f'<div style="background-color:#ffffff;padding:18px 24px;text-align:center;border-top:1px solid {_BORDE};'
        f'border-left:1px solid {_BORDE};border-right:1px solid {_BORDE};">'
        f'<img src="{logo_src}" alt="{escape(m["logo_alt"])}" style="display:inline-block;max-width:240px;'
        f'height:auto;border:0;"></div>'
    ) if logo_src else ""

    boton_web = (
        f'<td style="vertical-align:middle;text-align:right;white-space:nowrap;">'
        f'<a href="{escape(m["web"])}" style="display:inline-block;padding:6px 14px;background-color:{_TERRACOTA};'
        f'color:#ffffff;text-decoration:none;border-radius:999px;font-size:11px;font-weight:600;'
        f'letter-spacing:0.04em;">Visit Website</a></td>'
    ) if m["web"] else ""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escape(_asunto(d))}</title>
</head>
<body style="margin:0;padding:0;background-color:#f7f3ec;font-family:'Helvetica Neue',Helvetica,Arial,sans-serif;color:{_ESPRESSO};-webkit-font-smoothing:antialiased;">
  <div style="max-width:680px;margin:0 auto;padding:28px 16px;">

    {bloque_logo}

    <div style="background-color:{_OLIVA};color:#ffffff;text-align:center;padding:9px 16px;font-size:11px;letter-spacing:0.14em;text-transform:uppercase;font-weight:600;">
      {m["barra"]}
    </div>

    <div style="background-color:{_ESPRESSO};color:#ffffff;padding:28px 28px 24px;border-bottom:3px solid {_TERRACOTA};">
      <table role="presentation" style="width:100%;border-collapse:collapse;">
        <tr>
          <td style="vertical-align:middle;text-align:left;">
            <div style="font-size:11px;letter-spacing:0.16em;text-transform:uppercase;color:{_ARENA};margin-bottom:6px;font-weight:600;">Shipment Status</div>
            <div style="font-family:{_SERIF};font-size:28px;font-weight:400;line-height:1.2;color:#ffffff;margin:0;">Invoice {ic}</div>
          </td>
          <td style="vertical-align:middle;text-align:right;width:168px;">
            <div style="display:inline-block;border:1px solid {_ARENA};padding:3px;text-align:center;">
              <div style="border:1px solid {_TERRACOTA};padding:8px 12px;background-color:#2c1d15;">
                <div style="font-family:{_SERIF};font-size:12px;letter-spacing:0.12em;text-transform:uppercase;color:#ffffff;line-height:1.25;font-weight:700;">{m["sello_1"]}</div>
                <div style="font-size:9px;letter-spacing:0.22em;text-transform:uppercase;color:{_TERRACOTA};margin-top:2px;font-weight:700;">{m["sello_2"]}</div>
                <div style="border-top:1px solid #6b5344;margin:5px auto 4px;width:44px;"></div>
                <div style="font-size:8px;letter-spacing:0.14em;text-transform:uppercase;color:{_ARENA};">{m["sello_3"]}</div>
              </div>
            </div>
          </td>
        </tr>
      </table>
    </div>

    <div style="background-color:#ffffff;padding:28px;border-left:1px solid {_BORDE};border-right:1px solid {_BORDE};border-bottom:1px solid {_BORDE};">

      <p style="margin:0 0 12px;font-size:14px;line-height:1.6;color:{_ESPRESSO};">Good day,</p>
      <p style="margin:0 0 22px;font-size:14px;line-height:1.6;color:{_CAFE};">
        Please find below the shipment status for invoice <strong style="color:{_ESPRESSO};">{ic}</strong>.
      </p>

      <div style="background-color:{_CREMA};border:1px solid {_BORDE};padding:16px 20px;margin-bottom:26px;">
        <table role="presentation" style="width:100%;border-collapse:collapse;font-size:13px;">
          {dato("Customer", d["cliente"], 700)}
          {dato("Ship to", d["ship_to"])}
          {dato("Ship date", fecha)}
          {dato("Courier", couriers)}
        </table>
      </div>

      {seccion("Logistics &amp; Delivery", "Tracking", "0 0 4px")}
      <table style="border-collapse:collapse;width:100%;font-size:13px;border:1px solid {_BORDE};">
        <tr style="background-color:{_CREMA};">
          <th style="{th}">Courier</th><th style="{th}">Tracking number</th>
          <th style="{th}">Status</th><th style="{th}">Scheduled delivery</th>
        </tr>
        {filas_tracking}
      </table>

      {seccion("Order Breakdown", "Stems", "28px 0 4px")}
      <table style="border-collapse:collapse;width:100%;font-size:13px;border:1px solid {_BORDE};">
        <tr style="background-color:{_CREMA};">
          <th style="{th}">Farm</th><th style="{th}">Product</th><th style="{th}text-align:right;">Stems</th>
        </tr>
        {filas_tallos}
        <tr style="background-color:{_CREMA};">
          <td colspan="2" style="padding:10px 12px;font-weight:700;color:{_ESPRESSO};text-transform:uppercase;letter-spacing:0.06em;font-size:12px;">Total</td>
          <td style="padding:10px 12px;text-align:right;font-variant-numeric:tabular-nums;font-weight:700;color:{_TERRACOTA};font-size:14px;">{d["total_tallos"]:,}</td>
        </tr>
      </table>

      <p style="margin:26px 0 8px;font-size:14px;line-height:1.6;color:{_CAFE};">Kindly let us know if you need any additional information.</p>
      <p style="margin:0;font-family:{_SERIF};font-size:15px;color:{_ESPRESSO};">Best regards,</p>
    </div>

    <div style="background-color:{_ESPRESSO};color:{_ARENA};padding:18px 28px;font-size:11px;line-height:1.6;">
      <table role="presentation" style="width:100%;border-collapse:collapse;">
        <tr>
          <td style="vertical-align:middle;text-align:left;">
            <strong style="font-family:{_SERIF};font-size:13px;color:#ffffff;font-weight:400;">{escape(m["pie_nombre"])}</strong><br>
            <span style="color:#b89f88;">{escape(m["pie_lema"])}</span>
          </td>
          {boton_web}
        </tr>
      </table>
    </div>

  </div>
</body>
</html>"""
    return texto, html


def vista_previa(ic: int) -> dict | None:
    """Vista previa y .html descargable: el logo va como data:base64 para
    que el archivo funcione solo, sin depender de nada externo."""
    d = datos(ic)
    if d is None:
        return None
    marca = marca_de(d["cliente"])
    logo = _logo_bytes(marca)
    src = f"data:image/png;base64,{base64.b64encode(logo).decode()}" if logo else None
    texto, html = _cuerpos(d, src)
    return {
        **d,
        "asunto": _asunto(d),
        "texto": texto,
        "html": html,
        "nombre_archivo": f"shipment_status_invoice_{ic}_"
                          + re.sub(r"[^a-z0-9]+", "_", (d["cliente"] or "").lower()).strip("_") + ".html",
        "cuenta": marca["cuenta"] or "BELLAFLOR",
        "configurado": mailer.configurado(marca["cuenta"]),
        "remitente": mailer.usuario(marca["cuenta"]) or None,
        "remitente_nombre": mailer.nombre_remitente(marca["cuenta"]),
    }


def enviar(ic: int, destinatarios: list[str] | None = None) -> dict:
    """Manda el correo y lo registra. El registro se escribe DESPUES del
    envio: si el correo falla, no queda marcado como enviado."""
    d = datos(ic)
    if d is None:
        raise LookupError(f"La factura comercial {ic} no existe en dartis_ventas.")

    destinos = mailer.normalizar(destinatarios) if destinatarios else d["destinatarios"]
    if not destinos:
        raise ValueError(
            f"El cliente {d['cliente']} no tiene correo registrado. "
            "Escriba el destinatario o agreguelo en la pestana Clientes.")

    # En el correo el logo viaja como imagen en linea (cid:), no data:base64.
    # Cada marca sale desde su propia cuenta (La Hacienda != Bellaflor).
    marca = marca_de(d["cliente"])
    logo = _logo_bytes(marca)
    texto, html = _cuerpos(d, f"cid:{CID_LOGO}" if logo else None)
    asunto = _asunto(d)
    enviados = mailer.enviar(destinos, asunto, texto, html,
                             imagenes={CID_LOGO: logo} if logo else None,
                             cuenta=marca["cuenta"])

    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO courier_correos_cliente (id_comercializadora, destinatarios, asunto)
            VALUES (:ic, :dest, :asunto)
        """), {"ic": ic, "dest": enviados, "asunto": asunto})

    return {"id_comercializadora": ic, "asunto": asunto,
            "destinatarios": enviados, "enviado_at": datetime.now()}


def enviados_por_factura() -> dict[int, dict]:
    """Ultimo envio por factura comercial, para marcar la tabla."""
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT DISTINCT ON (id_comercializadora) id_comercializadora, enviado_at, destinatarios
            FROM courier_correos_cliente ORDER BY id_comercializadora, enviado_at DESC
        """)).mappings().all()
    return {r["id_comercializadora"]: {"enviado_at": r["enviado_at"].isoformat(),
                                        "destinatarios": r["destinatarios"]} for r in rows}
