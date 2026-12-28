"""Asistente de IA para la redacción: borradores a partir de datos oficiales, nunca de memoria.

Cuatro garantías, cada una aplicada en código y no confiada al modelo:

1. Solo datos estructurados. El modelo recibe un "dossier" armado aquí con el registro de la fuente
   oficial (o el resumen del día) y nada más. El dossier se guarda con el borrador.
2. Verificación de cifras. Todo número del texto generado tiene que existir en el dossier. Si no,
   se reintenta una vez indicando qué cifras sobran; si vuelve a fallar, el borrador queda
   "bloqueado" y su texto no se entrega. Los números del 0 al 99 escritos en letras ("dos avisos") se pasan
   a dígitos y se verifican como cualquier cifra; los demás ("mil", "cientos", "una docena") cuentan como
   falla, porque esquivarían la verificación. El número de elementos de una lista de los datos cuenta
   como dato ("2 avisos" si la lista trae 2), y una frase con número que está tal cual en los datos
   (un nombre como "Dos de Mayo") no se toca.
   Límite conocido: la verificación garantiza que cada cifra EXISTE en los datos, no que se use con el
   sentido correcto. Un "2" pasa si hay un 2 en cualquier parte (incluso en una fecha). Por eso la
   revisión humana es obligatoria y no un adorno.
3. Cita de la fuente. La institución, el documento, la hora del dato y el enlace se agregan desde
   el dossier, no los escribe el modelo.
4. Aprobación humana. Nada sale sin que una persona lo apruebe: el texto final solo se entrega por
   la API cuando el borrador está "aprobado". Cada generación, edición, aprobación y descarte queda
   en ia_auditoria, que es solo de inserción.

Mientras no haya cuentas de usuario, quien actúa se identifica con su nombre en cada acción.
"""
import collections
import datetime
import hashlib
import json
import os
import re
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from . import db, detail, snapshot, vias
from .sources import SOURCES

MODELO = os.environ.get("MESA_IA_MODEL", "claude-sonnet-5")   # textos cortos con datos dados: Sonnet alcanza
ESFUERZO = os.environ.get("MESA_IA_EFFORT", "medium")   # textos cortos: medium basta; subir si la calidad no alcanza
LIMA = ZoneInfo("America/Lima")
TEXTO_MAX = 6000            # caracteres de texto libre de la fuente que se pasan al modelo
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Modelos con reintento automático en otro modelo si declinan (fallbacks="default"); a los demás no se les envía.
CON_FALLBACK = ("claude-opus-5", "claude-fable-5")


class IAError(RuntimeError):
    """Error presentable al usuario (se traduce a 4xx/5xx en la API)."""

    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# ── Tipos de pieza ────────────────────────────────────────────────────────────
# (nombre, alcances admitidos, instrucciones, límites de caracteres por etiqueta: solo aviso)
TIPOS = {
    "guion": ("Guion radial", {"registro"},
              "Escribe un guion para leer al aire en radio, de entre 130 y 200 palabras. Tono informativo y "
              "sereno, frases cortas, sin adjetivos alarmistas. Nombra a la institución que informa. "
              "Devuelve una sola pieza con etiqueta \"Guion\".", {}),
    "titulares": ("Titulares y zócalo", {"registro"},
                  "Devuelve tres piezas: \"Titular\" (máximo 90 caracteres), \"Zócalo\" (texto de pantalla de "
                  "televisión, máximo 60 caracteres) y \"Bajada\" (una o dos oraciones que amplían el titular).",
                  {"Titular": 90, "Zócalo": 60}),
    "redes": ("Publicaciones para redes", {"registro"},
              "Devuelve tres piezas: \"X\" (máximo 260 caracteres), \"Facebook\" (dos o tres oraciones) e "
              "\"Instagram\" (dos o tres oraciones, como máximo tres etiquetas con #). No incluyas enlaces: "
              "se agregan después.", {"X": 260}),
    "preguntas": ("Preguntas para entrevista", {"registro"},
                  "Propón 5 preguntas concretas para una autoridad (alcaldía, gobierno regional, COER o la "
                  "institución que informa), basadas en los datos. Cada pregunta es una pieza con etiqueta "
                  "\"Pregunta\". Deben poder responderse con hechos y no presuponer lo que los datos no dicen.", {}),
    "resumen": ("Resumen del día", {"resumen"},
                "Escribe el resumen del día para la redacción con los puntos de DATOS, que vienen ordenados por importancia. "
                "Devuelve cinco piezas: \"Titular\" (máximo 90 caracteres, el hecho más importante del día), \"Lo más importante\" "
                "(cinco viñetas de una oración cada una, de mayor a menor importancia, cada una con su cifra y la institución que "
                "informa), \"Para radio\" (guion para leer en 60 a 80 segundos, frases cortas, tono sereno), \"Para redes\" "
                "(un texto de máximo 260 caracteres para X) y \"Qué vigilar\" (dos o tres oraciones con lo que puede cambiar en "
                "las próximas horas según los datos). No pongas en el titular un punto de importancia baja. Si un punto trae "
                "una nota sobre los límites del dato, respétala.", {"Titular": 90, "Para redes": 260}),
    "briefing": ("Briefing de turno", {"briefing"},
                 "Escribe el resumen para el inicio de turno de una redacción. Devuelve cuatro piezas: "
                 "\"Lo principal\" (3 a 5 oraciones con lo más relevante), \"Qué está escalando\" (avisos de "
                 "nivel alto, eventos con muchas personas afectadas o que siguen reportando), \"Vías\" (estado "
                 "de las carreteras según PROVIAS y el COES-MTC (cada una dice su fuente) en vias_provias: primero las de tránsito interrumpido, luego "
                 "las por confirmar y después las restringidas, cada una con ruta, tramo o sector, el tipo de "
                 "problema y desde cuándo; cuántas hay en total por condición; si no hay ninguna registrada, "
                 "dilo en una frase) y \"Qué vigilar\" (lo que puede cambiar en las próximas horas según los "
                 "datos). Si una sección no tiene datos que la sustenten, dilo en una frase en lugar de rellenar.", {}),
}

SISTEMA = """Redactas borradores para la mesa de prensa de un medio de radio y televisión en Perú, a partir de datos oficiales de instituciones del Estado.

Reglas que no admiten excepción:
- Usa solo la información del bloque DATOS. No agregues hechos, antecedentes ni contexto que no estén ahí, aunque los conozcas.
- Cada cifra que escribas debe aparecer tal cual en DATOS: sin redondear, sin aproximar ("más de", "casi", "cerca de") y sin hacer cálculos (sumas, restas, porcentajes, promedios).
- Escribe todas las cantidades, fechas y horas con dígitos, nunca en letras: "2 avisos", no "dos avisos".
- Contar los elementos de una lista de DATOS cuenta como dato: si la lista trae 2 avisos, puedes escribir "2 avisos". Otros conteos sí son cálculos: si DATOS no trae cuántos de ellos están en un lugar o cumplen algo, nómbralos sin decir cuántos.
- Los nombres propios que llevan un número (Dos de Mayo, Tres Unidos) se escriben como aparecen en DATOS.
- Si los datos no alcanzan para algo que pide la tarea, dilo en el campo "advertencia" en lugar de suponer.
- No escribas enlaces ni la línea de fuente: se agregan automáticamente después.
- Español de Perú, registro periodístico de servicio público: claro, preciso, sin dramatizar y sin opiniones."""


class Pieza(BaseModel):
    etiqueta: str
    texto: str


class Redaccion(BaseModel):
    piezas: list[Pieza]
    advertencia: str        # vacío si los datos alcanzaron


# ── Dossier: lo único que ve el modelo ──────────────────────────────────────
def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, LIMA).strftime("%Y-%m-%d %H:%M") if ts else None


def _hora_fuente(d):
    """Hora que da la propia fuente (publicación), no la hora en que la plataforma vio el registro:
    un reporte de INDECI que se actualiza conserva el registro original pero cambia de fecha."""
    f = d.get("fields") or {}
    if f.get("pub"):
        try:
            from email.utils import parsedate_to_datetime
            return parsedate_to_datetime(f["pub"]).astimezone(LIMA).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            pass
    for k in ("fecha_hora", "fecha_emision", "fecha"):
        if f.get(k):
            return str(f[k]) + (f" {f['hora']}" if k == "fecha" and f.get("hora") else "")
    return _iso(d.get("first_seen"))


def dossier_registro(source, kind, key):
    d = detail.build(source, kind, key)
    if d is None:
        raise IAError("El registro ya no está en la base.", 404)
    org = SOURCES.get(source, {}).get("org", source)
    if source == "corresponsales":
        # un reporte ciudadano solo se redacta después de que la mesa lo verificó (llamada a quien reporta, fuentes oficiales)
        if (db.get_item(source, kind, key) or {}).get("estado") != "verificado":
            raise IAError("Este reporte aún no está verificado. Verifíquelo primero (llame a quien lo envió y contraste con las fuentes oficiales).", 409)
        org = "Reporte de corresponsal, verificado por la mesa de noticias"
    fields = {k: v for k, v in (d.get("fields") or {}).items()
              if not k.startswith("_") and k not in ("link", "guid", "url", "geometry", "ts", "pub") and not isinstance(v, (dict, list))}
    dossier = {
        "alcance": "registro", "institucion": org, "titulo": d.get("title"), "subtitulo": d.get("subtitle"),
        "nivel": d.get("level"), "datos": {k: v for k, v in (d.get("facts") or [])}, "campos": fields,
        "texto": (d.get("text") or "")[:TEXTO_MAX] or None,
        "texto_reporte": (d.get("pdf_text") or "")[:TEXTO_MAX] or None,
        "registrado_en_plataforma": _iso(d.get("first_seen")),
    }
    links = d.get("links") or []
    cita = [{"institucion": org, "documento": d.get("title"), "hora_dato": _hora_fuente(d),
             "url": links[0]["url"] if links else None}]
    return dossier, cita, d.get("title")


def dossier_briefing(lugar=None):
    """Briefing nacional, o de un departamento (2 dígitos) / provincia (4) con solo los datos de ese lugar."""
    if lugar:
        return _dossier_briefing_lugar(lugar)
    D = snapshot.build()
    now = datetime.datetime.now(LIMA)
    hoy = now.date().isoformat()
    lv = D["levelsByDay"].get(hoy, {})
    por_nivel = {str(n): sum(1 for c in lv.values() if c["m"] == n) for n in (4, 3, 2)}
    avisos = [{"numero": a["nro"], "titulo": a["titulo"], "nivel": a["nivel"], "estado": a["estado"],
               "inicio": a.get("inicio"), "fin": a.get("fin")} for a in D["avisos"]][:10]
    rep = [i for i in D["indeci"] if i.get("clase") == "reporte"]
    indeci = [{"evento": i.get("evento"), "distrito": i.get("distrito"), "provincia": i.get("provincia"),
               "departamento": i.get("dpto"), "tipo": i.get("tipo"), "numero": i.get("num"),
               "fecha": i.get("fecha"), "hora": i.get("hora")} for i in rep[:12]]
    dn = D.get("danos") or {}
    lab = dn.get("labels") or {}
    per = lambda e: (e["totales"].get("personas_damnificadas") or 0) + (e["totales"].get("personas_afectadas") or 0)  # noqa: E731
    danos = [{"evento": e.get("evento"), "distrito": e.get("distrito"), "departamento": e.get("dpto"),
              "ocurrencia": e.get("ocurrencia"), "sigue_reportando_desde_antes": not e.get("nuevo"),
              "cifras": {lab.get(k, k): v for k, v in e["totales"].items() if v}}
             for e in sorted(dn.get("eventos") or [], key=per, reverse=True)[:6]]
    ayer = (now - datetime.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    sismos = [{"fecha": s[0], "hora": s[1], "magnitud": s[2], "profundidad_km": s[3], "referencia": s[6]}
              for s in D["sismos"] if f"{s[0]} {s[1]}" >= ayer and s[2] >= 4.0][:10]
    alertas_activas = sum(1 for a in D["alertas"] if a.get("estado") != "Extinguido")
    enfen = (D.get("enfen") or {}).get("ultimo_comunicado") or {}
    dossier = {
        "alcance": "briefing", "fecha": hoy, "hora_corte": now.strftime("%H:%M"),
        "avisos_senamhi": {"provincias_por_nivel_hoy": por_nivel, "vigentes": avisos},
        "indeci_ultimas_horas": {"ventana_horas": D.get("indeciWindowH"), "reportes": len(rep), "recientes": indeci},
        "danos": {"ventana_dias": dn.get("dias"), "eventos_con_cifras": dn.get("n_eventos"),
                  "eventos_nuevos": dn.get("n_nuevos"), "mayor_impacto": danos},
        "sismos_24h_magnitud_4_o_mas": sismos,
        "incendios": {"alertas_no_extinguidas": alertas_activas, "focos_calor_24h": len(D["focos"])},
        "enfen": {k: enfen.get(k) for k in ("titulo", "estado", "fecha") if enfen.get(k)},
        "vias_provias": _vias(),
        "puertos_aeropuertos_trenes_con_cierre": _transporte(),
        "bomberos_24h": _bomberos(),
        "mar_dhn": _mar(),
        "obras_prevencion_ana": _obras_ana(),
    }
    salud = {h["id"]: h for h in snapshot.health()}   # build() no incluye la salud; la API la agrega aparte
    cita = [{"institucion": SOURCES[s]["org"], "documento": SOURCES[s]["name"], "hora_dato": _iso(salud.get(s, {}).get("last_ok")),
             "url": None} for s in ("senamhi_avisos", "indeci", "igp", "serfor", "enfen", "provias", "mtc_vias", "bomberos", "dhn_avisos", "ana_obras") if s in SOURCES]
    return dossier, cita, f"Briefing {now.strftime('%d/%m %H:%M')}"


def _dossier_briefing_lugar(code):
    # Mismo recorte por lugar que la ficha PDF (mesa/ficha.py): avisos que tocan sus provincias, reportes INDECI y
    # daños de ese lugar, sismos dentro o a menos de NEAR_KM, incendios, zonas críticas, hidrología y pronóstico.
    from . import ficha
    sc = ficha.scope_of(code)
    if not sc:
        raise IAError(f"Lugar desconocido: «{code}». Use 2 dígitos (departamento) o 4 (provincia).")
    F = ficha.build(code)
    now = datetime.datetime.now(LIMA)
    hoy = now.date().isoformat()
    nv = next((n for n in F["niveles"] if n["dia"] == hoy), None)
    nombre = sc["nombre"].title() if sc["tipo"] == "departamental" else f"{sc['nombre'].title()} ({sc['departamento'].title()})"
    avisos = [{"numero": a["nro"], "titulo": a["titulo"], "nivel": a["nivel"], "estado": a["estado"],
               "inicio": a.get("inicio"), "fin": a.get("fin")} for a in F["avisos"]][:10]
    indeci = [{"evento": i.get("evento"), "distrito": i.get("distrito"), "provincia": i.get("provincia"), "tipo": i.get("tipo"),
               "numero": i.get("num"), "recibido": _iso(i.get("ts"))} for i in F["indeci"]][:12]
    dn, lab = F["danos"], F["danos"].get("labels") or {}
    danos = [{"evento": e.get("evento"), "distrito": e.get("distrito"), "departamento": e.get("dpto"),
              "ocurrencia": e.get("ocurrencia"), "sigue_reportando_desde_antes": not e.get("nuevo"),
              "cifras": {lab.get(k, k): v for k, v in e["totales"].items() if v}} for e in dn["eventos"][:6]]
    hace7 = (now - datetime.timedelta(days=7)).date().isoformat()
    sismos = [{"fecha": s["fecha"], "hora": s["hora"], "magnitud": s["mag"], "profundidad_km": s["prof"], "referencia": s["ref"],
               "epicentro": "dentro del lugar" if s["dentro"] else f"a {s['dist_km']} km del límite"}
              for s in F["sismos"] if s["fecha"] >= hace7][:10]
    activas = [a for a in F["alertas"] if a.get("estado") != "Extinguido"]
    pron = {}
    for p in F["pronostico"]:
        pron.setdefault(p["ciudad"], []).append({"dia": p["dia"], "max": p["tmax"], "min": p["tmin"], "descripcion": p["descripcion"]})
    uv = F.get("uv") or F.get("uv_max")
    dossier = {
        "alcance": "briefing", "fecha": hoy, "hora_corte": now.strftime("%H:%M"),
        "lugar": {"nombre": nombre, "tipo": sc["tipo"], "ubigeo": code, "provincias": F["n_provincias"]},
        "importante": f"Todos los datos son solo de {nombre}, salvo ENFEN, que es nacional. No hables del resto del país.",
        "avisos_senamhi": {"provincias_por_nivel_hoy": nv["conteo"] if nv else {}, "vigentes": avisos},
        "hidrologia_estaciones_en_aviso": [{"estacion": h.get("nom_estacion"), "aviso": h.get("titulo"), "nivel": h.get("color_text"),
                                            "distrito": h.get("nom_distrito")} for h in F["hidro"]][:8],
        "pronostico_por_ciudad": pron,
        "indice_uv_mas_alto": {"zona": uv["z"], "valor": uv["v"][0], "hora_pico": uv["h"][0], "dia": uv["dias"][0]} if uv else None,
        "indeci_ultimos_dias": {"ventana_dias": F.get("indeci_dias"), "reportes": len(F["indeci"]), "recientes": indeci},
        "danos": {"ventana_dias": dn.get("dias"), "eventos_con_cifras": dn.get("n_eventos"), "eventos_nuevos": dn.get("n_nuevos"),
                  "mayor_impacto": danos},
        "sismos_7_dias": sismos,
        "incendios": {"alertas_no_extinguidas": len(activas), "focos_calor_24h": F["focos"],
                      "alertas": [{"distrito": a.get("dist"), "provincia": a.get("prov"), "estado": a.get("estado"), "fecha": a.get("fecha")}
                                  for a in activas][:8]},
        "zonas_criticas_ingemmet": {"en_alerta": len(F["zonas"]),
                                    "ejemplos": [{"distrito": z.get("distrito"), "paraje": z.get("paraje"), "peligro": z.get("peligros_g"),
                                                  "nivel": z.get("nivel")} for z in F["zonas"]][:6]},
        "vias_provias": _vias(lambda v: v.get("prov") in sc["provs"] or (not v.get("prov") and sc["tipo"] == "departamental" and v.get("reg") == code),
                              eventos=False, restringidas=True, limite=12),
        "puertos_aeropuertos_trenes_con_cierre": _transporte(lambda t: t.get("prov") in sc["provs"] or (not t.get("prov") and sc["tipo"] == "departamental" and t.get("reg") == code)),
        "bomberos_24h": _bomberos(lambda p: p.get("prov") in sc["provs"] or (not p.get("prov") and sc["tipo"] == "departamental" and p.get("reg") == code)),
        "mar_dhn": _mar(set(sc["provs"])),
        "obras_prevencion_ana": _obras_ana(set(sc["provs"])),
        "recursos_declarados_indeci": _recursos(F.get("recursos")),
        "historial_sinpad": _historial(F.get("historial")),
        "enfen_nacional": {k: F["enfen"].get(k) for k in ("numero", "estado", "fecha") if F["enfen"].get(k)},
    }
    salud = {h["id"]: h for h in snapshot.health()}
    fuentes = ("senamhi_avisos", "senamhi_hidro", "senamhi_pronostico", "senamhi_uv", "indeci", "igp", "serfor", "ingemmet", "enfen", "provias", "mtc_vias", "bomberos", "dhn_avisos", "ana_obras",
               "indeci_recursos", "sinpad_historial")
    cita = [{"institucion": SOURCES[s]["org"], "documento": SOURCES[s]["name"], "hora_dato": _iso(salud.get(s, {}).get("last_ok")),
             "url": None} for s in fuentes if s in SOURCES]
    return dossier, cita, f"Briefing {nombre} {now.strftime('%d/%m %H:%M')}"


# ── Verificación de cifras ───────────────────────────────────────────────────
_URL = re.compile(r"https?://\S+")
_NUM = re.compile(r"\d{1,3}(?:[   .,]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?")
_LETRAS = re.compile(r"\b(cero|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce|trece|catorce|quince|"
                     r"dieci\w+|veinte|veinti\w+|treinta|cuarenta|cincuenta|sesenta|setenta|ochenta|noventa|cien|"
                     r"ciento|cientos|doscient\w+|trescient\w+|cuatrocient\w+|quinient\w+|seiscient\w+|setecient\w+|"
                     r"ochocient\w+|novecient\w+|mil|miles|millon|millones|docenas?|decenas?|centenar(?:es)?|millar(?:es)?)\b")
# Del 0 al 99 en letras → dígitos (sin tildes, como quedan tras _sin_tildes). "uno"/"una" no: casi siempre son artículos.
_UNIDADES = {"cero": 0, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
             "once": 11, "doce": 12, "trece": 13, "catorce": 14, "quince": 15, "dieciseis": 16, "diecisiete": 17,
             "dieciocho": 18, "diecinueve": 19, "veinte": 20, "veintiun": 21, "veintiuno": 21, "veintiuna": 21, "veintidos": 22,
             "veintitres": 23, "veinticuatro": 24, "veinticinco": 25, "veintiseis": 26, "veintisiete": 27, "veintiocho": 28,
             "veintinueve": 29}
_DECENAS = {"treinta": 30, "cuarenta": 40, "cincuenta": 50, "sesenta": 60, "setenta": 70, "ochenta": 80, "noventa": 90}
_Y_UNO = {"un": 1, "uno": 1, "una": 1, **{k: v for k, v in _UNIDADES.items() if 2 <= v <= 9}}
_PALABRA = re.compile(r"\w+", re.UNICODE)


def _frases_con_numero(dossier):
    """Pares de palabras con un número en letras que aparecen tal cual en los datos ("dos de", "tres unidos"):
    una frase así en el texto viene de los datos (casi siempre un nombre propio) y no se convierte."""
    pares = set()

    def ver(s):
        t = _PALABRA.findall(_sin_tildes(s))
        for i, w in enumerate(t):
            if w in _UNIDADES or w in _DECENAS or _LETRAS.fullmatch(w):
                if i + 1 < len(t):
                    pares.add((w, t[i + 1]))
                if i:
                    pares.add((t[i - 1], w))

    def rec(o):
        if isinstance(o, str):
            ver(o)
        elif isinstance(o, dict):
            for k, v in o.items():
                rec(k), rec(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                rec(v)
    rec(dossier)
    return pares


def a_digitos(texto, frases=frozenset()):
    """Pasa a dígitos los números del 0 al 99 escritos en letras ("dos avisos" → "2 avisos", "treinta y cinco" → "35"),
    salvo los que forman una frase presente en los datos. Devuelve el texto nuevo."""
    toks = list(_PALABRA.finditer(texto))
    plano = [_sin_tildes(m.group()) for m in toks]
    out, pos, i = [], 0, 0
    while i < len(toks):
        w, n = plano[i], None
        prev, nxt = (plano[i - 1] if i else None), (plano[i + 1] if i + 1 < len(toks) else None)
        protegido = (prev, w) in frases or (w, nxt) in frases
        if not protegido and w in _DECENAS:
            n, fin = _DECENAS[w], i
            if i + 2 < len(toks) and plano[i + 1] == "y" and plano[i + 2] in _Y_UNO and texto[toks[i].end():toks[i + 2].start()].strip() == "y":
                n, fin = n + _Y_UNO[plano[i + 2]], i + 2
        elif not protegido and w in _UNIDADES:
            n, fin = _UNIDADES[w], i
        if n is None:
            i += 1
            continue
        out.append(texto[pos:toks[i].start()] + str(n))
        pos, i = toks[fin].end(), fin + 1
    return "".join(out) + texto[pos:]


def _canon(txt):
    """Todas las lecturas posibles de un número escrito: '1.843' puede ser 1843 o 1,843."""
    out = set()
    s = txt.replace(" ", " ").replace(" ", " ")

    def add(x):
        try:
            out.add(Decimal(x).normalize())
        except InvalidOperation:
            pass
    if re.fullmatch(r"\d{1,3}(?:[ .,]\d{3})+(?:[.,]\d+)?", s):
        m = re.fullmatch(r"(\d{1,3}(?:[ .,]\d{3})+)(?:[.,](\d+))?", s)
        entero = re.sub(r"[ .,]", "", m.group(1))
        add(entero + ("." + m.group(2) if m.group(2) else ""))
    if re.fullmatch(r"\d+[.,]\d+", s):
        add(s.replace(",", "."))
    if re.fullmatch(r"\d+", s):
        add(s)
    if not out:
        add(re.sub(r"[ .,]", "", s))
    return out


def numeros_de(obj, acc=None):
    """Todas las cifras presentes en el dossier (valores y textos), sin contar las de los enlaces."""
    acc = set() if acc is None else acc
    if isinstance(obj, bool) or obj is None:
        return acc
    if isinstance(obj, (int, float)):
        acc.add(Decimal(str(obj)).normalize())
    elif isinstance(obj, str):
        for t in _NUM.findall(_URL.sub(" ", obj)):
            acc |= _canon(t)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            numeros_de(k, acc)
            numeros_de(v, acc)
    elif isinstance(obj, (list, tuple)):
        if obj:
            acc.add(Decimal(len(obj)))      # cuántos elementos trae la lista: "2 avisos" si hay 2
        for v in obj:
            numeros_de(v, acc)
    return acc


def _sin_tildes(s):
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


def _en_frase(plano, m, frases):
    antes, despues = _PALABRA.findall(plano[:m.start()])[-1:], _PALABRA.findall(plano[m.end():])[:1]
    return (antes and (antes[0], m.group(1)) in frases) or (despues and (m.group(1), despues[0]) in frases)


def a_digitos_piezas(piezas, dossier):
    """El texto que se entrega, con los números del 0 al 99 en dígitos (salvo las frases que vienen de los datos)."""
    frases = _frases_con_numero(dossier)
    return [{**p, "texto": a_digitos(p["texto"], frases)} for p in piezas]


def verificar(piezas, dossier, limites=None):
    """Compara cada cifra del texto con las del dossier. Devuelve el informe completo."""
    permitidos, frases = numeros_de(dossier), _frases_con_numero(dossier)
    cifras, sobran, letras, largos = [], [], [], []
    for p in piezas:
        texto = a_digitos(_URL.sub(" ", p["texto"]), frases)
        for t in _NUM.findall(texto):
            ok = bool(_canon(t) & permitidos)
            cifras.append({"cifra": t, "pieza": p["etiqueta"], "en_datos": ok})
            if not ok:
                sobran.append(t)
        # "19 por ciento" (normal en un guion de radio) es un porcentaje, no un número escrito en letras
        plano = re.sub(r"\bpor\s+ciento\b", "%", _sin_tildes(texto), flags=re.I)
        letras += [m.group(1) for m in _LETRAS.finditer(plano)
                   if not _en_frase(plano, m, frases)]
        mx = (limites or {}).get(p["etiqueta"])
        if mx and len(p["texto"]) > mx:
            largos.append({"pieza": p["etiqueta"], "caracteres": len(p["texto"]), "maximo": mx})
    return {"ok": not sobran and not letras, "cifras": cifras, "no_encontradas": sorted(set(sobran)),
            "en_letras": sorted(set(letras)), "excede_largo": largos}


# ── Modelo ───────────────────────────────────────────────────────────────────
_cliente = None


def habilitado():
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def _llamar(tipo, dossier, correccion=None):
    import anthropic
    global _cliente
    if _cliente is None:
        _cliente = anthropic.Anthropic(timeout=180.0, max_retries=2)
    nombre, _, instr, _ = TIPOS[tipo]
    tarea = f"TAREA: {nombre}.\n{instr}"
    if correccion:
        tarea += ("\n\nUn borrador anterior no pasó la verificación automática de cifras. " + correccion +
                  " Reescribe el texto completo con esa corrección.")
    fallback = {"betas": [FALLBACK_BETA], "fallbacks": "default"} if MODELO.startswith(CON_FALLBACK) else {}
    try:
        r = _cliente.beta.messages.parse(
            model=MODELO, max_tokens=16000, system=SISTEMA,
            output_config={"effort": ESFUERZO}, output_format=Redaccion, **fallback,
            messages=[{"role": "user", "content": f"{tarea}\n\nDATOS:\n{json.dumps(dossier, ensure_ascii=False, indent=1)}"}],
        )
    except anthropic.AuthenticationError:
        raise IAError("La clave de la API de Claude no es válida.", 503) from None
    except anthropic.RateLimitError:
        raise IAError("La API de Claude está limitando las solicitudes. Intente en un minuto.", 429) from None
    except anthropic.BadRequestError as e:
        raise IAError(f"Solicitud rechazada por la API: {e.message}", 502) from None
    except anthropic.APIStatusError as e:
        raise IAError(f"Error de la API de Claude ({e.status_code}). Intente de nuevo.", 502) from None
    except anthropic.APIConnectionError:
        raise IAError("No hay conexión con la API de Claude.", 503) from None
    if r.stop_reason == "refusal":
        raise IAError("El modelo declinó redactar este contenido.", 422)
    if r.stop_reason == "max_tokens" or r.parsed_output is None:
        raise IAError("El modelo no devolvió una redacción completa. Intente de nuevo.", 502)
    uso = {"modelo": r.model, "entrada": r.usage.input_tokens, "salida": r.usage.output_tokens}
    return r.parsed_output, uso


def _recursos(R):
    """Recursos declarados ante el FEN (geoservicios del INDECI), en corto para el modelo."""
    if not R or R.get("error"):
        return {"aplica": False}
    if not (R["n_maquinas"] or R["n_maquinas_region"] or R["puntos"]):
        return {"aplica": False, "nota": "Los geoservicios del INDECI no registran recursos declarados en este lugar."}
    return {"fuente": "INDECI, geoservicios (recursos declarados por cada entidad ante el FEN)", "advertencia": R["nota"],
            "fechas_de_las_capas": R.get("fechas"),
            "maquinaria_en_el_lugar": {"unidades": R["n_maquinas"],
                                       "por_entidad": [{"entidad": m["entidad"], "nivel": m["nivel"], "lugar": m.get("dist") or m.get("prov_nombre"),
                                                        "unidades": m["cantidad"], "tipos": m["detalle"][:6]} for m in R["maquinaria"][:8]]},
            "maquinaria_del_departamento": {"unidades": R["n_maquinas_region"], "nota": "declarada para todo el departamento, sin reparto por provincia",
                                            "por_entidad": [{"entidad": m["entidad"], "unidades": m["cantidad"]} for m in R["maquinaria_region"]]},
            "albergues_zonas_seguras_y_otros": {R["tipos"][k]: v for k, v in R["puntos"].items()}}


def _historial(H):
    """Historial SINPAD del lugar por año (copia periódica del INDECI), en corto para el modelo."""
    if not H or H.get("error") or not H.get("n"):
        return {"aplica": False}
    clave = ("personas_damnificadas", "personas_afectadas", "personas_fallecidas", "viviendas_destruidas", "viviendas_afectadas")
    return {"fuente": "INDECI, SINPAD (copia en sus geoservicios)", "fecha_de_corte": H["fecha_corte"], "desde": H["desde"],
            "advertencia": "No incluye emergencias posteriores a la fecha de corte; lo reciente está en indeci_ultimos_dias.",
            "emergencias": H["n"], "por_anio": {y: {k: c[k] for k in ("n", *clave) if c.get(k)} for y, c in H["por_anio"].items()},
            "anio_con_mas_damnificados_y_afectados": H["peor_anio"],
            "peores_emergencias": [{"fecha": p["fecha"], "fenomeno": p["fenomeno"], "ubigeo": p["ubigeo"], "codigo_sinpad": p["sinpad"],
                                    **{k: p["cifras"][k] for k in clave if p["cifras"].get(k)}} for p in H["peores"][:5]]}


def _obras_ana(provs=None, limite=8):
    """Obras de prevención de la ANA (limpieza de cauces y barreras contra huaicos): conteo por estado y las que más
    importan para la nota: vencidas, luego las de peligro muy alto en ejecución."""
    os_ = [o for o in db.get_items("ana_obras", "obra") if provs is None or o.get("prov") in provs]
    if not os_:
        return {"aplica": False, "nota": "La ANA no tiene obras de prevención priorizadas en este lugar."}
    orden = {"Vencida": 0, "En Ejecución": 1, "Por Ejecutar": 2, "Concluida": 3}
    top = sorted(os_, key=lambda o: (orden.get(o.get("estado"), 9), o.get("nivel_peligro") != "MUY ALTO", -(o.get("poblacion") or 0)))
    return {"fuente": "ANA, puntos críticos priorizados 2026 y barreras dinámicas", "total": len(os_),
            "por_estado": dict(collections.Counter(o.get("estado") for o in os_)),
            "presupuesto_soles": round(sum(o.get("costo") or 0 for o in os_)),
            "principales": [{"tipo": "barrera contra huaicos" if o["tipo"] == "barrera" else "limpieza y descolmatación de cauce", "rio_o_quebrada": o.get("rio"),
                             "sector": o.get("sector"), "distrito": o.get("dist"), "estado": o.get("estado"),
                             "avance_fisico_pct": o.get("avance_km_pct"), "fin_programado": o.get("fin"), "ultimo_avance": o.get("fec_avance"),
                             "peligro": o.get("nivel_peligro"), "responsable": o.get("responsable")} for o in top[:limite]]}


def _mar(provs=None):
    """Avisos de oleaje y viento de la DHN vigentes (de las provincias dadas, si las hay) y, aparte y rotulada como
    referencial, la altura de ola del modelo Open-Meteo en los puntos de esa costa."""
    from .sources.dhn import COSTA, ZONA_NOMBRE
    palabras = {"oleaje": {2: "ligero", 3: "moderado", 4: "fuerte"}, "viento": {2: "brisa fresca", 3: "brisa fuerte", 4: "viento fuerte"}}
    hoy = datetime.datetime.now(LIMA).date().isoformat()
    avisos = []
    for a in db.get_items("dhn_avisos", "aviso_dhn", current_only=False):
        if not (a.get("inicio") and a.get("fin") and a["inicio"] <= (datetime.date.fromisoformat(hoy) + datetime.timedelta(days=2)).isoformat() and a["fin"] >= hoy):
            continue
        dias = {d: {p: n for p, n in pp.items() if provs is None or p in provs} for d, pp in (a.get("provs_por_dia") or {}).items()}
        if provs is not None and not any(dias.values()):
            continue
        r = {"tipo": a["tipo"], "numero": a["numero"], "vigencia": a.get("validez")}
        if a["tipo"] == "oleaje":
            r["por_tramo"] = {ZONA_NOMBRE[z]: {"intensidad_por_dia": {d: palabras["oleaje"][n] for d, n in sorted(v["por_dia"].items())}, "texto": v["texto"]}
                              for z, v in (a.get("zonas") or {}).items() if v.get("por_dia") and (provs is None or provs & set(COSTA[z]))}
        else:
            r |= {"intensidad": palabras["viento"].get(a.get("nivel")), "nudos": a.get("nudos"),
                  "texto": re.split(r"Se recomienda", a.get("texto") or "")[0].strip()}
        avisos.append(r)
    puntos = [p for p in db.get_items("olas_openmeteo", "punto") if provs is None or p.get("prov") in provs]
    modelo = [{"lugar": p["nombre"], **{k: (v or {}).get("ola_max_m") for k, v in zip(("ola_max_m_0_24h", "ola_max_m_24_48h", "ola_max_m_48_72h"), p.get("ventanas") or [])}}
              for p in puntos]
    if provs is not None and not avisos and not puntos:
        return {"aplica": False, "nota": "El lugar no tiene costa."}
    return {"avisos_especiales_dhn": avisos or "Sin avisos especiales de oleaje ni de viento vigentes.",
            "altura_de_ola_modelo_referencial": {"fuente": "Open-Meteo Marine (modelo global, no es dato oficial de la DHN)", "puntos": modelo}}


def _bomberos(filtro=lambda p: True, limite=10):
    """Partes del CGBVP de las últimas 24 h para el dossier. Las médicas van solo como número, sin direcciones."""
    ps = [p for p in db.get_items("bomberos", "parte") if filtro(p)]
    med = [m for m in db.get_items("bomberos", "medica") if filtro(m)]
    if not ps and not med:
        return {"total": 0, "cobertura": "La página del CGBVP cubre Lima, Callao y parte de la costa sur; no es nacional."}
    orden = {"Incendio": 0, "Materiales Peligrosos (Incidente)": 1, "Rescate": 2, "Accidente Vehicular": 3}
    recientes = sorted(ps, key=lambda p: f"{p.get('fecha')} {p.get('hora')}", reverse=True)
    top = sorted(recientes, key=lambda p: (p.get("estado") != "Atendiendo", orden.get(p.get("categoria"), 9)))   # estable: dentro, lo más reciente
    return {"ventana_horas": 24, "cobertura": "Lima, Callao y parte de la costa sur; no es nacional.",
            "total_sin_medicas": len(ps), "en_atencion": sum(1 for p in ps if p.get("estado") == "Atendiendo"),
            "por_tipo": dict(collections.Counter(p.get("categoria") for p in ps)), "emergencias_medicas": len(med),
            "principales": [{"tipo": p.get("categoria"), "detalle": p.get("detalle"), "distrito": p.get("distrito"), "direccion": p.get("direccion"),
                             "estado": p.get("estado"), "fecha": p.get("fecha"), "hora": p.get("hora"),
                             "unidades": p.get("unidades_total") or len(p.get("unidades") or []),
                             "se_sumaron_unidades": bool(p.get("escalo")) or None, "duracion_minutos": p.get("duracion_min")}
                            for p in top][:limite],
            "ultimos_7_dias": _bomberos_semana(filtro)}


def _bomberos_semana(filtro):
    """Totales de 7 días por tipo, para comparar con las últimas 24 h. Solo desde que esta Mesa registra."""
    from .sources import bomberos as fb
    h = fb.historial(7)
    i = {c: n for n, c in enumerate(h["campos"])}
    ps = [r for r in h["partes"] if filtro({"prov": r[i["prov"]], "reg": r[i["reg"]]})]
    med = [m for m in h["medicas"] if filtro({"reg": m[1], "prov": m[2]})]
    return {"registrado_desde": h["registro_desde"], "total_sin_medicas": len(ps), "emergencias_medicas": len(med),
            "por_tipo": dict(collections.Counter(r[i["categoria"]] for r in ps)),
            "escalaron": sum(1 for r in ps if r[i["escalo"]])}


def _transporte(filtro=lambda t: True):
    """Puertos, aeropuertos y trenes con cierre, según el último reporte del COES-MTC (sale dos veces al día)."""
    return [{"tipo": t["modo"], "nombre": t["nombre"], "estado": t["estado"], "motivo": t["motivo"], "detalle": t["detalle"] or None, "lugar": t["lugar"], "desde": t["fecha"],
             "ultimo_avance": t["texto"].strip().split("\n")[-1][:400], "reporte_del": f"{t['informe']['fecha']} ({t['informe']['turno']})"} for t in vias.transporte() if filtro(t)]


def _vias(filtro=lambda v: True, eventos=True, restringidas=False, limite=8):
    """Emergencias viales de PROVIAS y del MTC para el dossier: conteo por condición de tránsito y las que más importan."""
    vs = [v for v in vias.todas() if filtro(v)]
    orden = {"03": 0, "04": 1, "02": 2, "01": 3}
    top = sorted(vs, key=lambda v: (orden.get(v.get("transito_cod"), 9), -(int(v["fecha"].replace("-", "")) if v.get("fecha") else 0)))
    eventos = [e.get("nombre") for e in db.get_items("provias", "evento") if e.get("emergencias", 1)] if eventos else None   # sin ubicación: solo en el nacional
    return {"total": len(vs),
            "por_condicion": {t: sum(1 for v in vs if v.get("transito") == t) for t in ("Tránsito interrumpido", "Tránsito restringido")},
            "reportes_por_confirmar": sum(1 for v in vs if v.get("por_confirmar") or v.get("transito_cod") == "04"),
            **({"eventos_activos": eventos} if eventos is not None else {}),
            # En el nacional, solo interrumpidas y por confirmar (las restringidas son más de cien); en un lugar, también estas.
            "principales": [{"fuente": "COES-MTC" if v.get("fuente") == "mtc" else "PROVIAS", "transito": v.get("transito"), "por_confirmar": bool(v.get("por_confirmar")), "tipo": v.get("tipo"), "ruta": v.get("ruta"), "tramo": v.get("tramo"),
                             "sector": v.get("sector"), "km": v.get("km_ini"), "desde": v.get("fecha"), "dias": v.get("dias"),
                             "puente": v.get("puente") or None}
                            for v in top if v.get("transito_cod") in (("03", "04", "02") if restringidas else ("03", "04"))][:limite]}


# ── Flujo de borradores ──────────────────────────────────────────────────────
def _audit(c, bid, accion, actor, origen, detalle=None):
    c.execute("INSERT INTO ia_auditoria(ts,borrador_id,accion,actor,origen,detalle) VALUES(?,?,?,?,?,?)",
              (time.time(), bid, accion, actor, origen, json.dumps(detalle or {}, ensure_ascii=False)))


def _actor(actor):
    a = (actor or "").strip()
    if not a or len(a) > 80:
        raise IAError("Indique su nombre (máximo 80 caracteres): toda acción queda registrada.")
    return a


def generar(tipo, alcance, ref, actor, origen=None, lugar=None):
    actor = _actor(actor)
    if tipo not in TIPOS or alcance not in TIPOS[tipo][1]:
        raise IAError(f"Tipo «{tipo}» no válido para «{alcance}».")
    if not habilitado():
        raise IAError("El asistente de IA no está configurado: falta la clave de la API de Claude.", 503)
    from . import licencia
    if licencia.bloqueada():
        raise IAError("La licencia de la Mesa venció o falta: el asistente está desactivado.", 403)
    if alcance == "registro":
        dossier, cita, titulo = dossier_registro(ref["source"], ref["kind"], ref["key"])
    elif alcance == "resumen":
        from . import resumen
        try:
            dossier = resumen.dossier(lugar)
        except ValueError as e:
            raise IAError(str(e), 400) from None
        salud = {h["id"]: h for h in snapshot.health()}
        fuentes = ("senamhi_avisos", "indeci", "serfor", "igp", "provias", "mtc_vias", "dhn_avisos", "bomberos", "ana_obras", "enfen")
        cita = [{"institucion": SOURCES[s]["org"], "documento": SOURCES[s]["name"], "hora_dato": _iso(salud.get(s, {}).get("last_ok")),
                 "url": None} for s in fuentes if s in SOURCES]
        titulo = f"Resumen del día · {dossier['lugar']} · {datetime.datetime.now(LIMA).strftime('%d/%m %H:%M')}"
        ref = {"lugar": lugar} if lugar else None
    else:
        dossier, cita, titulo = dossier_briefing(lugar)
        ref = {"lugar": lugar} if lugar else None
    sha = hashlib.sha256(json.dumps(dossier, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    limites = TIPOS[tipo][3]
    try:
        red, uso = _llamar(tipo, dossier)
        piezas = a_digitos_piezas([p.model_dump() for p in red.piezas], dossier)
        ver = verificar(piezas, dossier, limites)
        intentos = [{"verificacion_ok": ver["ok"], **uso}]
        if not ver["ok"]:
            problemas = []
            if ver["no_encontradas"]:
                problemas.append("Estas cifras no están en DATOS ni son el número de elementos de una de sus listas: "
                                 + ", ".join(ver["no_encontradas"]) + ". Si salen de contar o calcular, nombra los elementos "
                                 "sin decir cuántos son; si no, usa la cifra exacta de DATOS.")
            if ver["en_letras"]:
                problemas.append("Estas palabras expresan cantidades en letras: " + ", ".join(ver["en_letras"]) + ". Escribe la "
                                 "cifra exacta de DATOS con dígitos, o quita la cantidad si DATOS no la trae.")
            red, uso = _llamar(tipo, dossier, " ".join(problemas))
            piezas = a_digitos_piezas([p.model_dump() for p in red.piezas], dossier)
            ver = verificar(piezas, dossier, limites)
            intentos.append({"verificacion_ok": ver["ok"], **uso})
    except IAError as e:
        with db.tx() as c:
            _audit(c, None, "error", actor, origen, {"tipo": tipo, "alcance": alcance, "ref": ref, "error": str(e)})
        raise
    estado = "borrador" if ver["ok"] else "bloqueado"
    ver["advertencia_modelo"] = red.advertencia or None
    now = time.time()
    with db.tx() as c:
        bid = c.execute(
            "INSERT INTO ia_borradores(creado,actualizado,tipo,alcance,ref,titulo,estado,modelo,dossier,dossier_sha,"
            "contenido,cita,verificacion,uso,autor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, now, tipo, alcance, json.dumps(ref, ensure_ascii=False) if ref else None, titulo, estado, MODELO,
             json.dumps(dossier, ensure_ascii=False), sha, json.dumps(piezas, ensure_ascii=False),
             json.dumps(cita, ensure_ascii=False), json.dumps(ver, ensure_ascii=False),
             json.dumps(intentos, ensure_ascii=False), actor)).lastrowid
        _audit(c, bid, "generado" if estado == "borrador" else "bloqueado", actor, origen,
               {"tipo": tipo, "dossier_sha": sha, "intentos": intentos,
                "no_encontradas": ver["no_encontradas"], "en_letras": ver["en_letras"]})
    return obtener(bid)


def _fila(bid):
    r = db.conn().execute("SELECT * FROM ia_borradores WHERE id=?", (bid,)).fetchone()
    if r is None:
        raise IAError("Borrador inexistente.", 404)
    return r


def obtener(bid, con_dossier=False):
    r = dict(_fila(bid))
    for k in ("ref", "contenido", "cita", "verificacion", "uso", "dossier"):
        r[k] = json.loads(r[k]) if r.get(k) else None
    if not con_dossier:
        r.pop("dossier")
    if r["estado"] == "bloqueado":
        r["contenido"] = None     # un texto que no pasó la verificación no se entrega
    r["tipo_nombre"] = TIPOS.get(r["tipo"], (r["tipo"],))[0]
    r["auditoria"] = [{**dict(a), "detalle": json.loads(a["detalle"] or "{}")} for a in db.conn().execute(
        "SELECT ts,accion,actor,origen,detalle FROM ia_auditoria WHERE borrador_id=? ORDER BY id", (bid,))]
    return r


def listar(estado=None, limit=50):
    q, args = "SELECT id,creado,actualizado,tipo,alcance,titulo,estado,autor,aprobado_por FROM ia_borradores", []
    if estado:
        q, args = q + " WHERE estado=?", [estado]
    rows = [dict(r) for r in db.conn().execute(q + " ORDER BY id DESC LIMIT ?", (*args, int(limit)))]
    for r in rows:
        r["tipo_nombre"] = TIPOS.get(r["tipo"], (r["tipo"],))[0]
    return rows


def editar(bid, piezas, actor, origen=None):
    actor = _actor(actor)
    r = _fila(bid)
    if r["estado"] != "borrador":
        raise IAError(f"Solo se editan borradores; este está «{r['estado']}».", 409)
    nuevas = [{"etiqueta": str(p["etiqueta"])[:40], "texto": str(p["texto"])} for p in piezas]
    ver = verificar(nuevas, json.loads(r["dossier"]), TIPOS[r["tipo"]][3])
    ver["advertencia_modelo"] = json.loads(r["verificacion"]).get("advertencia_modelo")
    with db.tx() as c:
        c.execute("UPDATE ia_borradores SET contenido=?, verificacion=?, actualizado=? WHERE id=?",
                  (json.dumps(nuevas, ensure_ascii=False), json.dumps(ver, ensure_ascii=False), time.time(), bid))
        _audit(c, bid, "editado", actor, origen, {"antes": json.loads(r["contenido"]), "despues": nuevas,
                                                  "no_encontradas": ver["no_encontradas"], "en_letras": ver["en_letras"]})
    return obtener(bid)


def aprobar(bid, actor, confirmar_cifras=False, origen=None):
    actor = _actor(actor)
    r = _fila(bid)
    if r["estado"] != "borrador":
        raise IAError(f"Solo se aprueban borradores; este está «{r['estado']}».", 409)
    ver = json.loads(r["verificacion"])
    if not ver["ok"] and not confirmar_cifras:
        # Tras una edición humana puede haber cifras nuevas: se aprueba solo si alguien lo asume por escrito.
        raise IAError("El texto editado tiene cifras que no están en los datos de origen: "
                      + ", ".join(ver["no_encontradas"] + ver["en_letras"])
                      + ". Confirme explícitamente para aprobarlo bajo su responsabilidad.", 409)
    now = time.time()
    with db.tx() as c:
        c.execute("UPDATE ia_borradores SET estado='aprobado', aprobado_por=?, aprobado_en=?, actualizado=? WHERE id=?",
                  (actor, now, now, bid))
        _audit(c, bid, "aprobado", actor, origen, {"cifras_no_verificadas": ver["no_encontradas"] + ver["en_letras"],
                                                   "confirmado_por_editor": bool(confirmar_cifras and not ver["ok"])})
    return obtener(bid)


def descartar(bid, actor, motivo=None, origen=None):
    actor = _actor(actor)
    r = _fila(bid)
    if r["estado"] not in ("borrador", "bloqueado"):
        raise IAError(f"No se puede descartar un borrador «{r['estado']}».", 409)
    with db.tx() as c:
        c.execute("UPDATE ia_borradores SET estado='descartado', actualizado=? WHERE id=?", (time.time(), bid))
        _audit(c, bid, "descartado", actor, origen, {"motivo": (motivo or "").strip()[:500] or None})
    return obtener(bid)


def texto_final(bid, actor, origen=None):
    """El texto listo para usar. Solo existe para borradores aprobados; cada entrega se registra."""
    actor = _actor(actor)
    r = obtener(bid)
    if r["estado"] != "aprobado":
        raise IAError("Solo se entrega el texto de borradores aprobados.", 403)
    partes = [f"{p['etiqueta']}\n{p['texto']}" for p in r["contenido"]]
    fuentes = "; ".join(" · ".join(x for x in (c["institucion"], c["documento"], c.get("hora_dato"), c.get("url")) if x)
                        for c in r["cita"])
    texto = "\n\n".join(partes) + f"\n\nFuente: {fuentes}\nBorrador asistido por IA, revisado y aprobado por {r['aprobado_por']}."
    with db.tx() as c:
        _audit(c, bid, "entregado", actor, origen, {})
    return texto
