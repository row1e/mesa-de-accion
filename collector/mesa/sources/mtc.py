"""Reporte de emergencias del COES-MTC: dos Excel al día (mañana y noche) en gob.pe. Vías (también las concesionadas), puertos, aeropuertos y trenes."""
import datetime
import io
import re
import zipfile
from xml.etree import ElementTree

from .. import db, geo
from ..http import fetch, fetch_text

PAGINAS = ("https://www.gob.pe/institucion/mtc/informes-publicaciones/3449434-reportes-diarios-nocturno",
           "https://www.gob.pe/institucion/mtc/informes-publicaciones/2826745-reportes-diarios-diurnos")
ENLACE = re.compile(r'https://cdn\.www\.gob\.pe/uploads/document/file/[^"\s<>]*?coe[^"\s<>]*?(\d{1,2})-(\d{1,2})-(\d{2,4})-(ma[^"\s<>.]*|noche)[^"\s<>]*?\.xlsx[^"\s<>]*', re.I)
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
FORMATO = 2            # sube cuando se lee algo más del Excel: obliga a releer el último reporte aunque no haya uno nuevo
MAX_XML = 80_000_000   # tope por hoja descomprimida: el reporte real no llega a 1 MB
CONDICION = {"TRÁNSITO RESTRINGIDO": ("02", "Tránsito restringido"), "TRÁNSITO INTERRUMPIDO": ("03", "Tránsito interrumpido"),
             "TRÁNSITO NORMAL": ("01", "Tránsito normal")}
CONTACTO = re.compile(r"\S+@\S+|(?<![\d+.])(?:\+?51\s?)?9\d{2}[\s-]?\d{3}[\s-]?\d{3}(?!\d)")


def _xml(z, nombre):
    if z.getinfo(nombre).file_size > MAX_XML:
        raise RuntimeError(f"{nombre} es demasiado grande")
    return ElementTree.fromstring(z.read(nombre))


def leer_hoja(datos, hoja):
    """Filas de una hoja de un .xlsx: [{columna: texto}]. Alcanza con la biblioteca estándar."""
    with zipfile.ZipFile(io.BytesIO(datos)) as z:
        texto = lambda e: "".join(t.text or "" for r in ([e] + e.findall("m:r", NS)) for t in r.findall("m:t", NS))
        comunes = [texto(si) for si in _xml(z, "xl/sharedStrings.xml").findall("m:si", NS)] if "xl/sharedStrings.xml" in z.namelist() else []
        rid = next((s.get(REL) for s in _xml(z, "xl/workbook.xml").iter(f"{{{NS['m']}}}sheet") if s.get("name", "").strip().lower() == hoja.lower()), None)
        if not rid:
            raise RuntimeError(f"el Excel ya no tiene la hoja «{hoja}»")
        destino = next(r.get("Target") for r in _xml(z, "xl/_rels/workbook.xml.rels") if r.get("Id") == rid).lstrip("/")
        filas = []
        for row in _xml(z, destino if destino.startswith("xl/") else f"xl/{destino}").iter(f"{{{NS['m']}}}row"):
            f = {}
            for c in row.findall("m:c", NS):
                v, en_linea = c.find("m:v", NS), c.find("m:is", NS)
                val = texto(en_linea) if en_linea is not None else (v.text or "") if v is not None else ""
                if c.get("t") == "s" and val:
                    val = comunes[int(val)]
                if val.strip():
                    f[re.match(r"[A-Z]+", c.get("r"))[0]] = val.strip()
            filas.append(f)
        return filas


# Ubicación de puertos y aeropuertos (el Excel no la trae): (lat, lon, provincia). Puertos: Natural Earth y OpenStreetMap; aeropuertos: OurAirports.
LUGARES = {
    "puerto": {
        "ZORRITOS": (-3.669, -80.631, "2402"), "TALARA": (-4.573, -81.275, "2007"), "PAITA": (-5.082, -81.105, "2005"), "BAYOVAR": (-5.79, -81.05, "2008"),
        "PIMENTEL": (-6.836, -79.936, "1401"), "ETEN": (-6.928, -79.866, "1401"), "PACASMAYO": (-7.403, -79.568, "1307"), "MALABRIGO": (-7.702, -79.437, "1302"),
        "CHICAMA": (-7.702, -79.437, "1302"), "SALAVERRY": (-8.225, -78.98, "1301"), "CHIMBOTE": (-9.077, -78.608, "0218"), "CASMA": (-9.461, -78.383, "0208"),
        "SUPE": (-10.805, -77.743, "1502"), "HUACHO": (-11.109, -77.61, "1508"), "CHANCAY": (-11.592, -77.276, "1506"), "CALLAO": (-12.045, -77.142, "0701"),
        "ZONA CENTRO": (-12.045, -77.142, "0701"), "PISCO": (-13.733, -76.222, "1105"), "SAN NICOLAS": (-15.202, -75.271, "1103"), "SAN JUAN": (-15.362, -75.167, "1103"),
        "ATICO": (-16.208, -73.623, "0403"), "MATARANI": (-16.998, -72.104, "0407"), "MOLLENDO": (-17.031, -72.01, "0407"), "ILO": (-17.647, -71.344, "1803"),
        "YURIMAGUAS": (-5.895, -76.105, "1602"), "IQUITOS": (-3.74, -73.24, "1601"), "PUCALLPA": (-8.376, -74.524, "2501")},
    "aeropuerto": {
        "ATALAYA": (-10.729, -73.767), "PUCALLPA": (-8.378, -74.574), "CHIMBOTE": (-9.15, -78.524), "TINGO MARIA": (-9.29, -76.005), "CHICLAYO": (-6.789, -79.828),
        "AYACUCHO": (-13.155, -74.204), "ANDAHUAYLAS": (-13.706, -73.35), "HUARAZ": (-9.347, -77.598), "ANTA": (-9.347, -77.598), "JORGE CHAVEZ": (-12.022, -77.114),
        "LIMA": (-12.022, -77.114), "CALLAO": (-12.022, -77.114), "RIOJA": (-6.068, -77.16), "JAEN": (-5.592, -78.774), "JUANJUI": (-7.169, -76.729), "JAUJA": (-11.783, -75.473),
        "JULIACA": (-15.468, -70.157), "CAJAMARCA": (-7.139, -78.489), "ILO": (-17.695, -71.344), "TUMBES": (-3.552, -80.381), "YURIMAGUAS": (-5.894, -76.118),
        "HUANUCO": (-9.879, -76.205), "CHACHAPOYAS": (-6.202, -77.856), "IQUITOS": (-3.785, -73.309), "AREQUIPA": (-16.341, -71.569), "TRUJILLO": (-8.082, -79.109),
        "PISCO": (-13.745, -76.22), "TARAPOTO": (-6.509, -76.373), "TACNA": (-18.053, -70.276), "PUERTO MALDONADO": (-12.614, -69.229), "PIURA": (-5.206, -80.616),
        "TALARA": (-4.577, -81.254), "NAZCA": (-14.854, -74.962), "NASCA": (-14.854, -74.962), "CUSCO": (-13.536, -71.939)}}
MODOS = {"puerto": "Puertos", "aeropuerto": "Aviación", "tren": "Vías Férreas"}   # tipo de registro → hoja del Excel
SIN_CIERRES = re.compile(r"se encuentran? (abiert|operativ)|no se (reporta|registra|presenta)|sin (afectaci|emergencia|novedad)", re.I)


def _fecha(v):
    if re.fullmatch(r"\d+(\.\d+)?", v or ""):                   # número de serie de Excel
        return (datetime.date(1899, 12, 30) + datetime.timedelta(days=int(float(v)))).isoformat()
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", v or "")
    return f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}" if m else None


def _num(v):
    try:
        return round(float((v or "").replace(",", ".")), 5)
    except ValueError:
        return None


def _registro(f, informe):
    """f: {encabezado: valor}. Del responsable solo queda la entidad: la celda trae nombres y correos."""
    af = " ".join(f.get("AFECTACIÓN", "").split())
    ruta = re.search(r"\b([A-Z]{2})\s?-\s?0*(\d+)\s?([A-Z]{0,2})\b", af)
    tramo = re.search(r"Tramo\s*:\s*(.*?)\s*,?\s*(?=Sector\s*:|Km\s*\d|$)", af, re.I)
    sector = re.search(r"Sector\s*:\s*(.*?)\s*(?=\bKm\s*\d|$)", af, re.I)
    kms = [f"{int(a)}+{b}" for a, b in re.findall(r"(\d+)\s?\+\s?(\d{3})", af)]
    ocurrencia = CONTACTO.sub("[contacto omitido]", f.get("EVENTO", ""))
    primera = ocurrencia.split("\n")[0]
    lugar = [x.strip() for x in re.split(r"[\n/]", f.get("DEPARTAMENTO", "")) if x.strip()]
    lat, lon = _num(f.get("LATITUD")), _num(f.get("LONGITUD"))
    if lat is None or lon is None or not (-19 < lat < 1 and -82 < lon < -68):
        lat = lon = None
    reg = geo.region_code(lugar[0]) if lugar else None
    prov = geo.province_code(lugar[0], lugar[1]) if len(lugar) > 1 else None
    if lon is not None and not prov:
        p = geo.province_of_point(lon, lat)
        prov = p if p and (not reg or p[:2] == reg) else None
    cod, transito = CONDICION[" ".join(f["ESTADO"].upper().split())]
    entidad = f.get("ADMINISTRACIÓN", "").split("\n")[0].strip()
    return {"fuente": "mtc", "codigo": f["VER MAPA"], "lon": lon, "lat": lat, "transito_cod": cod, "transito": transito, "por_confirmar": False,
            "tipo": primera.split(" - ")[-1].strip() if " - " in primera else primera[:80], "ruta": f"{ruta[1]}-{ruta[2]}{ruta[3]}" if ruta else None,
            "tramo": tramo[1].strip(" ,") if tramo else af[:120], "sector": (sector[1].strip(" ,") if sector else "") or "—",
            "km_ini": kms[0] if kms else None, "km_fin": kms[-1] if kms else None, "kms": kms, "fecha": _fecha(f.get("FECHA DEL EVENTO")),
            "puente": "puente" in f"{primera} {sector[1] if sector else ''}".lower(), "prov": prov, "reg": reg or (prov[:2] if prov else None),
            "lugar": " · ".join(lugar), "entidad": "" if CONTACTO.search(entidad) else entidad[:60], "texto": ocurrencia, "informe": informe}


def _tabla(filas, hoja):
    """[{encabezado: valor}] de una hoja. Sin tabla, solo vale como "ninguno" si la hoja lo dice; si no, es un cambio de formato."""
    ini = next((i for i, f in enumerate(filas) if {"AFECTACIÓN", "ESTADO"} <= {v.upper() for v in f.values()}), None)
    if ini is None:
        if any(SIN_CIERRES.search(v) for f in filas for v in f.values()):
            return []
        raise RuntimeError(f"la hoja «{hoja}» cambió de formato: no aparece la fila de encabezados")
    # Los encabezados largos se acortan a la parte que los identifica ("EVENTO - OCURRENCIA / ACCIONES" → "EVENTO")
    corto = lambda t: next((k for k in ("DEPARTAMENTO", "EVENTO", "ADMINISTRACIÓN") if t.startswith(k)), t)
    cols = {c: corto(" ".join(t.upper().split())) for c, t in filas[ini].items()}
    return [{cols[c]: v for c, v in f.items() if c in cols} for f in filas[ini + 1:]]


def _transporte(modo, f, informe):
    """Un puerto, aeropuerto o tramo de tren con cierre total o parcial. None si está abierto; ValueError si el estado no se conoce."""
    est = " ".join(f["ESTADO"].upper().split())
    if re.search(r"PARCIAL|RESTRING", est):
        grado, estado = 2, "Tránsito restringido" if modo == "tren" else "Cierre parcial"
    elif re.search(r"CERRAD|INTERRUMP|SUSPEND", est):
        grado, estado = 4, "Tránsito interrumpido" if modo == "tren" else "Cerrado"
    elif re.search(r"ABIERT|NORMAL|OPERATIV", est):
        return None
    else:
        raise ValueError(est)
    lugar = [x.strip() for x in re.split(r"[\n/]", f.get("DEPARTAMENTO") or f.get("UBICACIÓN") or "") if x.strip()]
    af, texto = " ".join(f.get("AFECTACIÓN", "").split()), CONTACTO.sub("[contacto omitido]", f.get("EVENTO", ""))
    primera = texto.split("\n")[0].strip(" .")
    motivo = primera.split(" - ")[-1]
    if modo == "aeropuerto":
        m = re.search(r"Debido a (.+?)[,.\n]", texto)
        motivo = m[1][:1].upper() + m[1][1:] if m else primera
    reg = geo.region_code(lugar[0]) if lugar else None
    lat = lon = prov = None
    aprox = False
    if modo == "tren":
        tramo, sector = re.search(r"Tramo\s*:\s*(.*?)\s*,?\s*(?=Sector\s*:|Km\s*\d|$)", af, re.I), re.search(r"Sector\s*:\s*(.*)$", af, re.I)
        nombre, detalle = f"Tren {tramo[1]}" if tramo else af[:120], sector[1].strip() if sector else ""
        prov = geo.province_code(lugar[0], lugar[1]) if len(lugar) > 1 else None
        lat, lon = _num(f.get("LATITUD")), _num(f.get("LONGITUD"))
        # El Excel a veces repite las coordenadas de otra fila: si caen fuera de la región que él mismo nombra, va al centro de la provincia
        if lat is None or lon is None or (reg and geo.region_of_point(lon, lat) != reg):
            aprox = bool(prov)
            lon, lat = geo.provinces()[prov]["c"] if prov else (None, None)
    else:
        nombre = af if modo == "puerto" else next((x for x in lugar[1:] if "aer" in x.lower()), " ".join(lugar) or af)
        detalle = "" if modo == "puerto" else af
        # El nombre más largo gana ("PUERTO MALDONADO" antes que otro más corto)
        clave = next((k for k in sorted(LUGARES[modo], key=len, reverse=True) if re.search(rf"\b{k}\b", geo.norm(nombre))), None)
        if clave:
            lat, lon, *p = LUGARES[modo][clave]
            prov = p[0] if p else geo.province_of_point(lon, lat)
    return {"modo": modo, "codigo": f.get("CÓDIGO") or f.get("VER MAPA"), "nombre": nombre, "detalle": detalle, "estado": estado, "grado": grado, "motivo": motivo,
            "fecha": _fecha(f.get("FECHA DEL EVENTO") or f.get("FECHA")), "lugar": " · ".join(lugar if modo == "tren" else lugar[:1]), "lon": lon, "lat": lat,
            "aprox": aprox, "prov": prov, "reg": reg or (prov[:2] if prov else None), "segun": f.get("FUENTE", "").split("\n")[0].strip(" :")[:40],
            "texto": texto, "informe": informe}


def _guardar_transporte(excel, informe):
    """Las tres hojas, cada una por su cuenta: si una falla, conserva lo que había y no afecta a las demás ni a las vías."""
    partes, fallas = [], []
    for modo, hoja in MODOS.items():
        try:
            recs = {}
            for f in _tabla(leer_hoja(excel, hoja), hoja):
                if f.get("ESTADO") and (f.get("CÓDIGO") or f.get("VER MAPA")):
                    r = _transporte(modo, f, informe)
                    if r:
                        recs[r["codigo"]] = r
            db.upsert_items("mtc_vias", modo, recs, snapshot=True)
            partes.append(f"{len(recs)} {({'puerto': 'puertos', 'aeropuerto': 'aeropuertos', 'tren': 'tramos de tren'})[modo]}")
        except Exception as e:  # noqa: BLE001
            fallas.append(f"{hoja}: {type(e).__name__}: {e}")
    return ", ".join(partes) + (" con cierre total o parcial" if partes else ""), fallas


def vias():
    hallados, errores = [], []
    for i, pagina in enumerate(PAGINAS):
        try:
            for m in ENLACE.finditer(fetch_text("mtc_vias", pagina, name=f"pagina{i}.html", keep_raw=False)):
                a = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
                turno = "noche" if m[4].lower().startswith("noche") else "mañana"
                hallados.append(((datetime.date(a, int(m[2]), int(m[1])).isoformat(), turno == "noche"), turno, m[0].replace("&amp;", "&")))
        except Exception as e:  # noqa: BLE001 — con una de las dos páginas alcanza
            errores.append(f"{type(e).__name__}: {e}")
    if not hallados:
        raise RuntimeError("; ".join(errores) or "las páginas del MTC no traen ningún Excel del COE")
    (fecha, _), turno, url = max(hallados)
    previo = next(iter(db.get_items("mtc_vias", "informe")), None)
    if previo and (previo["fecha"], previo["turno"] == "noche") > (fecha, turno == "noche"):
        return previo["total"], 0, f"sin reporte más nuevo que el del {previo['fecha']} ({previo['turno']})"
    if previo and previo["url"] == url and previo.get("formato") == FORMATO:
        return previo["total"], 0, f"{previo['total']} emergencias viales · sin cambios: reporte del {fecha} ({turno})"
    excel = fetch("mtc_vias", url, name="reporte.xlsx")
    informe, recs, malas = {"fecha": fecha, "turno": turno}, {}, 0
    transporte, fallas = _guardar_transporte(excel, informe)
    for f in _tabla(leer_hoja(excel, "Transportes"), "Transportes"):
        if not f.get("VER MAPA") or not f.get("ESTADO"):
            continue
        if " ".join(f["ESTADO"].upper().split()) not in CONDICION:
            malas += 1
            continue
        recs[f["VER MAPA"]] = _registro(f, informe)
    if not recs:
        raise RuntimeError("el reporte no trae ninguna emergencia vial legible")
    total, new = db.upsert_items("mtc_vias", "emergencia", recs, snapshot=True)
    db.upsert_items("mtc_vias", "informe", {"ultimo": {**informe, "url": url, "total": total, "formato": 0 if fallas else FORMATO}}, snapshot=True)
    inter = sum(1 for r in recs.values() if r["transito_cod"] == "03")
    return total, new, (f"{total} emergencias viales ({new} nuevas), {inter} interrumpidas · {transporte} · reporte del {fecha} ({turno})"
                        + (f" · no se pudo leer {'; '.join(fallas)}" if fallas else "")
                        + (f" · {malas} con un estado desconocido, omitidas" if malas else ""))
