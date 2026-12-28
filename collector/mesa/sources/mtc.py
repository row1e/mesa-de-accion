"""Reporte de emergencias del COES-MTC: dos Excel al día (mañana y noche) en gob.pe, con las vías a cargo de concesionarios."""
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
    if previo and previo["url"] == url:
        return previo["total"], 0, f"{previo['total']} emergencias viales · sin cambios: reporte del {fecha} ({turno})"
    filas = leer_hoja(fetch("mtc_vias", url, name="reporte.xlsx"), "Transportes")
    ini = next((i for i, f in enumerate(filas) if {"AFECTACIÓN", "ESTADO"} <= set(f.values())), None)
    if ini is None:
        raise RuntimeError("la hoja «Transportes» cambió de formato: no aparece la fila de encabezados")
    # Los encabezados largos se acortan a la parte que los identifica ("EVENTO - OCURRENCIA / ACCIONES" → "EVENTO")
    corto = lambda t: next((k for k in ("DEPARTAMENTO", "EVENTO", "ADMINISTRACIÓN") if t.startswith(k)), t)
    cols = {c: corto(" ".join(t.split())) for c, t in filas[ini].items()}
    informe, recs, malas = {"fecha": fecha, "turno": turno}, {}, 0
    for f in filas[ini + 1:]:
        f = {cols[c]: v for c, v in f.items() if c in cols}
        if not f.get("VER MAPA") or not f.get("ESTADO"):
            continue
        if " ".join(f["ESTADO"].upper().split()) not in CONDICION:
            malas += 1
            continue
        recs[f["VER MAPA"]] = _registro(f, informe)
    if not recs:
        raise RuntimeError("el reporte no trae ninguna emergencia vial legible")
    total, new = db.upsert_items("mtc_vias", "emergencia", recs, snapshot=True)
    db.upsert_items("mtc_vias", "informe", {"ultimo": {**informe, "url": url, "total": total}}, snapshot=True)
    inter = sum(1 for r in recs.values() if r["transito_cod"] == "03")
    return total, new, (f"{total} emergencias viales ({new} nuevas), {inter} interrumpidas · reporte del {fecha} ({turno})"
                        + (f" · {malas} con un estado desconocido, omitidas" if malas else ""))
