"""Notas oficiales de todo el Estado en gob.pe: ministerios, gobiernos regionales, municipalidades y programas.

Una sola fuente para todo el país. Lee el buscador general de gob.pe ordenado por fecha (lo mismo que usa el sitio):
  · busquedas.json  → nombre completo de la institución y tipo de nota;
  · busquedas.rss   → el texto completo de la nota y la hora exacta de publicación.
Las dos listas se cruzan por el número de la nota. Se publican ~120 notas un sábado y ~340 un día de semana; con un
sondeo cada 10 minutos basta la primera página casi siempre, y se pagina hacia atrás hasta dar con notas ya guardadas.

Cada nota se marca:
  · `emergencia` → habla de un peligro (lluvias, huaicos, sismo, incendio…) o de la respuesta a uno, por palabras clave;
  · lugar        → región, provincia y distrito, primero por el nombre de la institución (Gobierno Regional Piura,
                   Municipalidad Distrital de Castilla) y luego por los nombres que aparecen en el texto, buscando
                   provincias y distritos solo dentro de las regiones nombradas (Castilla de Piura ≠ Castilla de Arequipa).
Se guardan todas las notas; la Mesa muestra por defecto solo las de emergencia.

Es un buscador no documentado: si cambia de forma, la fuente falla y lo marca el panel de estado de fuentes.
"""
import datetime
import email.utils
import functools
import html
import re
import time
from zoneinfo import ZoneInfo

from .. import db, geo
from ..http import fetch_json, fetch_text

SOURCE = "gobpe_estado"
KIND = "nota"
LIMA = ZoneInfo("America/Lima")
BUSCA = "https://www.gob.pe/busquedas"
PRIMERA_VEZ_DIAS = 3          # en el primer arranque se leen las notas de los últimos días
PAGINAS_MAX = 12              # tope por turno en marcha normal (25 notas por página)
PAGINAS_MAX_INICIO = 60
PAUSA = 0.4

# ── Clasificación ──────────────────────────────────────────────────────────────
# Peligros: cada tema con sus raíces (sobre texto normalizado: mayúsculas, sin tildes).
TEMAS = {
    "lluvias": r"LLUVI|PRECIPITACION|TORMENTA",
    "inundación": r"INUNDA|DESBORD|ANIEGO|ANEGA|CRECIDA|CAUDAL|ACTIVACION DE QUEBRADA",
    "huaico": r"HUAICO|HUAYCO|DESLIZAMIENTO|DERRUMBE|\bALUD|FLUJO DE DETRITOS|DESPRENDIMIENTO DE ROCAS",
    "sismo": r"SISMO|TERREMOTO|TSUNAMI|MOVIMIENTO SISMICO",
    "incendio": r"INCENDIO",
    "frío": r"HELADA|FRIAJE|NEVADA|GRANIZ",
    "oleaje": r"OLEAJE|MARETAZO|PUERTOS CERRADOS|CIERRE DE PUERTOS",
    "El Niño": r"FENOMENO EL NINO|NINO COSTERO|\bFEN\b|COMANDO FEN",
    "volcán": r"VOLCAN|CENIZA VOLCANICA|ERUPCION",
}
# Respuesta: por sí sola no basta (hay "afectados por la extorsión"), pero suma junto a un peligro.
RESPUESTA = r"DAMNIFICAD|AFECTAD|ALBERGUE|EVACUA|AYUDA HUMANITARIA|BIENES DE AYUDA|RESCAT|EMERGENCIA|DAÑOS|DANOS|" \
            r"PUESTO DE COMANDO|COEN|COER|DEFENSA CIVIL|ZONAS? VULNERABLES?|SACOS TERREROS|MOTOBOMBA|TRANSVASAD"
_TEMAS = {t: re.compile(p) for t, p in TEMAS.items()}
_RESP = re.compile(RESPUESTA)
# Frases que contienen las palabras clave sin hablar de un evento.
_RUIDO = re.compile(r"HOSPITAL(ES)? DE EMERGENCIAS?|SERVICIOS? DE EMERGENCIA|EMERGENCIA PEDIATRICA|"
                    r"AREA DE EMERGENCIA|LINEA DE EMERGENCIA|EMERGENCIA SANITARIA|EMERGENCIA OBSTETRICA")


def clasificar(titulo, cuerpo):
    """(emergencia, temas, simulacro). Peligro en el título → emergencia. Si no, hace falta un peligro en el texto y
    además una palabra de respuesta en el título o dos peligros distintos en el texto."""
    t = _RUIDO.sub(" ", geo.norm(titulo))
    c = _RUIDO.sub(" ", geo.norm(cuerpo))
    temas_t = [k for k, p in _TEMAS.items() if p.search(t)]
    temas_c = [k for k, p in _TEMAS.items() if p.search(c)]
    temas = list(dict.fromkeys(temas_t + temas_c))
    simulacro = bool(re.search(r"SIMULACRO|SIMULACION", t))
    emergencia = bool(temas_t) or (bool(temas_c) and (bool(_RESP.search(t)) or len(temas_c) >= 2))
    if simulacro:
        emergencia = False
    return emergencia, temas, simulacro


# ── Lugar ─────────────────────────────────────────────────────────────────────
# Nombres de distrito que también son palabras corrientes: solo cuentan precedidos de "distrito de".
DISTRITOS_AMBIGUOS = {"INDEPENDENCIA", "LA UNION", "UNION", "PROGRESO", "EL PROGRESO", "LAGUNAS", "PAMPAS",
                      "LA ESPERANZA", "ESPERANZA", "PUEBLO NUEVO", "PACIFICO", "VICTORIA", "LA VICTORIA",
                      "SANTA ROSA", "SAN JUAN", "CONSTITUCION", "PROVIDENCIA", "LIBERTAD", "LA LIBERTAD", "PACHACAMAC",
                      "CHALLHUAHUACHO", "VISTA ALEGRE", "FLORIDA", "LA PUNTA", "PUNTA NEGRA", "PUNTA HERMOSA",
                      "SAN PEDRO", "SAN PABLO", "SAN JOSE", "SANTA ANA", "SANTA MARIA", "SAN MIGUEL", "SAN LUIS",
                      "CARMEN", "EL CARMEN", "LA PAZ", "SAN MARCOS", "HUMAY", "SALAS", "MORALES", "QUIROZ", "BELLAVISTA",
                      "LAS PIEDRAS", "SAN ISIDRO", "ANCON", "CALLERIA", "COMAS", "MOLINO", "EL MOLINO"}


def _catalogo():
    """Distritos guardados por la fuente `midis` (todo el país)."""
    return db.get_items("midis", "distrito")


@functools.lru_cache(maxsize=1)
def _gaz():
    """Índices por región: provincias y distritos con su patrón de búsqueda."""
    provs, dists = {}, {}
    for r in _catalogo():
        reg, pv = r["region"], r["prov"]
        pn, dn = geo.norm(r["provincia"]), geo.norm(r["distrito"])
        provs.setdefault(reg, {})[pv] = pn
        dists.setdefault(reg, []).append((r["ubigeo"], pv, dn))
    pats = {}
    for reg, items in dists.items():
        lst = []
        for ub, pv, dn in items:
            if len(dn) < 4:
                continue
            pat = rf"DISTRITOS? DE {re.escape(dn)}\b" if dn in DISTRITOS_AMBIGUOS else rf"\b{re.escape(dn)}\b"
            lst.append((ub, pv, dn, re.compile(pat)))
        pats[reg] = lst
    ppats = {reg: [(pv, pn, re.compile(rf"\b{re.escape(pn)}\b")) for pv, pn in d.items() if len(pn) >= 4]
             for reg, d in provs.items()}
    return provs, pats, ppats


def _inst_tipo(slug, nombre):
    n = geo.norm(nombre)
    s = slug.lower()
    if s.startswith("muni") or n.startswith("MUNICIPALIDAD"):
        return "municipal"
    if s.startswith(("region", "gore")) or re.search(r"GOBIERNO REGIONAL|DIRECCION REGIONAL|GERENCIA (SUB ?)?REGIONAL", n):
        return "regional"
    return "nacional"


def _region_nombre(n):
    """Códigos de las regiones que el texto nombra, de la más mencionada a la menos (Callao incluido)."""
    regs = geo.regions_mentioned(n)
    if "CALLAO" in n and "07" not in regs:
        regs.append("07")
    veces = {r: len(re.findall(rf"\b{re.escape(geo.norm(geo.region_name(r)))}\b", n)) for r in regs}
    return sorted(regs, key=lambda r: (-veces[r], r))


def ubicar(inst_slug, inst_nombre, titulo, cuerpo):
    """{regiones, provincias, distritos, nivel, origen}. `origen` dice de dónde salió el lugar principal."""
    provs, dpats, ppats = _gaz()
    tipo = _inst_tipo(inst_slug, inst_nombre)
    n_inst = geo.norm(inst_nombre)
    texto = geo.norm(f"{titulo} {cuerpo}")
    regiones, provincias, distritos, origen = [], [], [], "texto"

    # 1. La institución local dice dónde está.
    if tipo != "nacional":
        regs_i = _region_nombre(n_inst)
        regs_t = _region_nombre(texto)
        m_pv = re.search(r"MUNICIPALIDAD (PROVINCIAL|METROPOLITANA) DE ([A-Z ]+?)(?: -|$)", n_inst)
        m_ds = re.search(r"MUNICIPALIDAD DISTRITAL DE ([A-Z ]+?)(?: -|$)", n_inst)
        if m_pv:
            nombre = m_pv.group(2).strip()
            cand = [(reg, pv) for reg, d in provs.items() for pv, pn in d.items() if pn == nombre]
            cand = [c for c in cand if c[0] in (regs_i or regs_t)] or cand
            if len(cand) == 1:
                regiones, provincias, origen = [cand[0][0]], [cand[0][1]], "institución"
        elif m_ds:
            nombre = m_ds.group(1).strip()
            cand = [(reg, ub, pv) for reg, lst in dpats.items() for ub, pv, dn, _ in lst if dn == nombre]
            cand = [c for c in cand if c[0] in (regs_i or regs_t)] or cand
            if len(cand) == 1:
                regiones, provincias, distritos, origen = [cand[0][0]], [cand[0][2]], [cand[0][1]], "institución"
        if not regiones and regs_i:
            regiones, origen = regs_i[:1], "institución"

    # 2. El texto: regiones nombradas, y dentro de ellas provincias y distritos.
    regs_txt = _region_nombre(texto)
    for r in regs_txt:
        if r not in regiones:
            regiones.append(r)
    hallados = []
    if len(regs_txt) <= 6:          # notas que enumeran media docena de regiones: no se baja a distrito
        for reg in regiones:
            rn = geo.norm(geo.region_name(reg))
            for pv, pn, pat in ppats.get(reg, []):
                if pn != rn and pat.search(texto) and pv not in provincias:
                    provincias.append(pv)
            for ub, pv, dn, pat in dpats.get(reg, []):
                if dn in (rn, provs[reg].get(pv)):
                    continue            # el distrito capital se confunde con la provincia o la región
                if pat.search(texto) and ub not in distritos:
                    hallados.append((ub, pv, dn))
        # "San Juan de Lurigancho" también contiene "Lurigancho": queda solo el nombre más largo
        for ub, pv, dn in hallados:
            if any(dn != otro and re.search(rf"\b{re.escape(dn)}\b", otro) for _, _, otro in hallados):
                continue
            if ub not in distritos:
                distritos.append(ub)
                if pv not in provincias:
                    provincias.append(pv)
    nivel = "distrito" if distritos else "provincia" if provincias else "región" if regiones else "nacional"
    if origen == "texto" and not regiones:
        origen = None
    return {"regiones": regiones, "provincias": provincias, "distritos": distritos[:20], "nivel": nivel, "origen": origen}


# ── Lectura ───────────────────────────────────────────────────────────────────
def _id(url):
    m = re.search(r"/noticias/(\d+)", url or "")
    return m.group(1) if m else None


def _limpiar(htm):
    t = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(htm or "")))
    return re.sub(r"\s+", " ", t).strip()


MESES = {m: i for i, m in enumerate(["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                                     "septiembre", "octubre", "noviembre", "diciembre"], 1)} | {"setiembre": 9}


def _fecha_json(s):
    """'28 de noviembre de 2026 -  9:40 p. m.' → ISO con zona de Lima."""
    m = re.search(r"(\d{1,2}) de (\w+) de (\d{4})\s*-\s*(\d{1,2}):(\d{2})\s*([ap])", s or "")
    if not m or m.group(2).lower() not in MESES:
        return None
    h = int(m.group(4)) % 12 + (12 if m.group(6) == "p" else 0)
    return datetime.datetime(int(m.group(3)), MESES[m.group(2).lower()], int(m.group(1)), h, int(m.group(5)),
                             tzinfo=LIMA).isoformat()


def _pagina(qs, sheet):
    q = f"contenido[]=noticias&sort_by=recent{qs}&sheet={sheet}"
    j = fetch_json(SOURCE, f"{BUSCA}.json?{q}", name=f"busqueda_p{sheet}.json", keep_raw=False, timeout=60)
    res = j["data"]["attributes"]["results"]
    rss = fetch_text(SOURCE, f"{BUSCA}.rss?{q}", name=f"busqueda_p{sheet}.xml", keep_raw=False, timeout=60)
    cuerpos = {}
    for it in re.findall(r"<item>(.*?)</item>", rss, re.S):
        g = lambda tag: (re.search(rf"<{tag}>(.*?)</{tag}>", it, re.S) or [None, ""])[1]
        i = _id(g("link"))
        if i:
            try:
                f = email.utils.parsedate_to_datetime(g("pubDate")).astimezone(LIMA).isoformat()
            except (TypeError, ValueError):
                f = None
            cuerpos[i] = {"cuerpo": _limpiar(g("description")), "fecha": f, "url": html.unescape(g("link")).strip(),
                          "imagen": html.unescape(g("image")).strip() or None}
    notas = []
    for x in res:
        href = re.search(r'href="([^"]+)"', x.get("url") or "")
        url = "https://www.gob.pe" + html.unescape(href.group(1)) if href else None
        i = _id(url)
        if not i:
            continue
        card = x.get("content_sub_title_card") or ""
        slug, _, nombre = card.partition(" - ")
        c = cuerpos.get(i, {})
        notas.append({"id": i, "titulo": _limpiar(x.get("name_with_parent")), "url": c.get("url") or url,
                      "fecha": c.get("fecha") or _fecha_json(x.get("publication")),
                      "inst_slug": slug.strip().lower(), "inst_nombre": (nombre or slug).strip(),
                      "tipo_nota": x.get("group_type"), "imagen": c.get("imagen"),
                      "cuerpo": c.get("cuerpo") or _limpiar(x.get("content"))})
    return notas, len(res)


def _registro(n):
    emergencia, temas, simulacro = clasificar(n["titulo"], n["cuerpo"])
    lugar = ubicar(n["inst_slug"], n["inst_nombre"], n["titulo"], n["cuerpo"])
    return {"id": n["id"], "titulo": n["titulo"], "url": n["url"], "fecha": n["fecha"],
            "inst_slug": n["inst_slug"], "inst_nombre": n["inst_nombre"],
            "inst_tipo": _inst_tipo(n["inst_slug"], n["inst_nombre"]), "tipo_nota": n["tipo_nota"],
            "imagen": n["imagen"], "resumen": n["cuerpo"][:400], "emergencia": emergencia, "temas": temas,
            "simulacro": simulacro, **lugar}


def estado():
    _gaz.cache_clear()              # el catálogo de distritos pudo cambiar
    if not _catalogo():
        raise RuntimeError("falta el catálogo de distritos (fuente midis): sin él no se ubican las notas")
    conocidas = {r[0] for r in db.conn().execute("SELECT key FROM items WHERE source=? AND kind=?", (SOURCE, KIND))}
    inicio = not conocidas
    qs = ""
    if inicio:
        desde = (datetime.datetime.now(LIMA).date() - datetime.timedelta(days=PRIMERA_VEZ_DIAS)).strftime("%d-%m-%Y")
        qs = f"&desde={desde}"
    tope = PAGINAS_MAX_INICIO if inicio else PAGINAS_MAX
    registros, paginas = {}, 0
    for sheet in range(1, tope + 1):
        notas, n = _pagina(qs, sheet)
        paginas = sheet
        nuevas = [x for x in notas if x["id"] not in conocidas and x["id"] not in registros]
        for x in nuevas:
            registros[x["id"]] = _registro(x)
        if n == 0 or (not inicio and not nuevas):
            break
        time.sleep(PAUSA)
    if paginas == 1 and not registros and not conocidas:
        raise RuntimeError("gob.pe devolvió una búsqueda vacía")
    total, nuevos = db.upsert_items(SOURCE, KIND, registros)
    emerg = sum(1 for r in registros.values() if r["emergencia"])
    return total, nuevos, (f"{nuevos} notas nuevas ({emerg} de emergencia) en {paginas} página(s) del buscador de gob.pe")


# ── Para el tablero ───────────────────────────────────────────────────────────
def lugar_texto(r):
    """'Castilla, Veintiséis de Octubre (Piura)' · 'Paita (Piura)' · 'Piura, Tumbes' · ''"""
    cat = {x["ubigeo"]: x for x in _catalogo()} if r.get("distritos") else {}
    provs = geo.provinces()
    regs = [geo.region_name(x) for x in r.get("regiones") or []]
    if r.get("distritos"):
        nombres = [cat[u]["distrito"] for u in r["distritos"] if u in cat]
        nombres = list(dict.fromkeys(nombres))
        txt = ", ".join(nombres[:4]) + (f" y {len(nombres) - 4} más" if len(nombres) > 4 else "")
        return f"{txt} ({regs[0]})" if regs else txt
    if r.get("provincias"):
        nombres = [provs[p]["nombre"].title() for p in r["provincias"] if p in provs]
        return f"{', '.join(nombres[:4])} ({regs[0]})" if regs else ", ".join(nombres[:4])
    return ", ".join(regs[:4]) + (f" y {len(regs) - 4} regiones más" if len(regs) > 4 else "")


def para_tablero(dias=7, tope=400):
    """Notas de emergencia de los últimos `dias`, de la más nueva a la más vieja, con los campos que usa el tablero."""
    desde = (datetime.datetime.now(LIMA) - datetime.timedelta(days=dias)).isoformat()
    filas = [r for r in db.get_items(SOURCE, KIND, current_only=False) if r.get("emergencia") and (r.get("fecha") or "") >= desde]
    filas.sort(key=lambda r: (r.get("fecha") or "", r["_first_seen"]), reverse=True)
    out = []
    for r in filas[:tope]:
        out.append({"_key": r["_key"], "_first_seen": r["_first_seen"], "titulo": r["titulo"], "url": r["url"], "fecha": r["fecha"],
                    "inst": r["inst_slug"], "inst_nombre": r["inst_nombre"], "inst_tipo": r["inst_tipo"], "imagen": r.get("imagen"),
                    "resumen": (r.get("resumen") or "")[:240], "temas": r.get("temas") or [], "regiones": r.get("regiones") or [],
                    "provincias": (r.get("provincias") or [])[:6], "nivel": r.get("nivel"), "lugar": lugar_texto(r)})
    return out
