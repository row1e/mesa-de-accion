"""SENAMHI: avisos meteorológicos (+ nivel por provincia), UV por provincia, pronóstico por ciudad, avisos hidrológicos."""
import html
import json
import re

from .. import db, geo
from ..http import fetch, fetch_json, fetch_text

BASE = "https://www.senamhi.gob.pe"
WFS = "https://idesep.senamhi.gob.pe/geoserver/g_aviso/ows"
# Desde el 17-12-2026 las páginas de avisos y pronóstico de www redirigen al Observatorio (observatorio.senamhi.gob.pe,
# una app Angular). Sus datos salen de esta API JSON, que bloquea IPs de nubes como el resto de SENAMHI: va por el relé.
API = "https://servicios.senamhi.gob.pe/api"
NIVEL = {2: "AMARILLO", 3: "NARANJA", 4: "ROJO"}
DEP = {"01": "AMAZONAS", "02": "ANCASH", "03": "APURIMAC", "04": "AREQUIPA", "05": "AYACUCHO", "06": "CAJAMARCA", "07": "CALLAO",
       "08": "CUSCO", "09": "HUANCAVELICA", "10": "HUANUCO", "11": "ICA", "12": "JUNIN", "13": "LA LIBERTAD", "14": "LAMBAYEQUE",
       "15": "LIMA", "16": "LORETO", "17": "MADRE DE DIOS", "18": "MOQUEGUA", "19": "PASCO", "20": "PIURA", "21": "PUNO",
       "22": "SAN MARTIN", "23": "TACNA", "24": "TUMBES", "25": "UCAYALI"}
DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "setiembre", "octubre", "noviembre", "diciembre")


def _api(source, ruta, name):
    j = fetch_json(source, f"{API}/{ruta}", name=name)
    if not isinstance(j, dict) or not j.get("status") or j.get("data") is None:
        raise RuntimeError(f"la API del Observatorio respondió sin datos ({ruta}): {str(j.get('message') if isinstance(j, dict) else j)[:120]}")
    return j["data"]


def _iso(fecha):
    """'17/12/2026 16:53 horas' → '2026-12-17'."""
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", fecha or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else ""


def _avisos_api():
    """Lista de avisos vigentes y próximos del Observatorio, con los mismos campos que traía la tabla de www."""
    rows = {}
    for a in _api("senamhi_avisos", "risks/weather-warnings", "avisos_api.json"):
        estado = "vencido" if a.get("cancelled") else {"vigente": "vigente", "emitido": "emitido"}.get((a.get("status") or "").lower(), "vencido")
        rows[f"{a['year']}-{int(a['number'])}"] = {
            "nro": int(a["number"]), "anio": int(a["year"]), "estado": estado, "titulo": (a.get("title") or "").strip(),
            "emision": _iso(a.get("emissionDate")), "inicio": _iso(a.get("startDate")), "fin": _iso(a.get("endDate")),
            "duracion": f"{a['durationHours']} Hrs." if a.get("durationHours") not in ("", None) else "",
            "nivel": NIVEL.get((a.get("level") or {}).get("code"), (a.get("level") or {}).get("name", "")),
            "link": f"{BASE}/?p=aviso-meteorologico-{'vigente' if estado != 'vencido' else 'detalle'}&a={a['year']}&b={a['id']}&c=00&d=SENA",
            "api_id": a["id"]}
    return rows


def _aviso_lugares_api(api_id, nro, anio):
    """Departamentos y provincias de cada día (mapa) del aviso, desde su ficha en la API: {mapa: (dptos, provs)}."""
    d = _api("senamhi_avisos", f"risks/weather-warnings/{api_id}", f"aviso_{nro}_{anio}.json")
    return {m["mapNumber"]: ([x["name"] for x in m.get("departments") or []],
                             [p["name"] for x in m.get("departments") or [] for p in x.get("provinces") or []])
            for m in (d.get("weatherWarning") or {}).get("maps") or []}


def _strip(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _aviso_provincias(nro, mapa, anio):
    raw = fetch("senamhi_avisos", f"{BASE}/mapas/mapa-avisos-meteorologicos/index.php?av={nro}&nl=4&mp={mapa}&fc={anio}",
                name=f"mapa_{nro}_{mapa}_{anio}.html")
    page = raw.decode("utf-8", "replace")
    if "�" in page:  # la página del mapa viene en Latin-1
        page = raw.decode("latin-1")
    text = re.sub(r"(\|\s*)+", "| ", html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " | ", page))))

    def grab(label, nxt):
        m = re.search(label + r"(.*?)" + nxt, text)
        return [x.strip(" ,") for x in m.group(1).split("|") if x.strip(" ,")] if m else []

    return grab("DEPARTAMENTOS DE POSIBLE AFECTACIÓN:", "PROVINCIAS DE POSIBLE"), grab("PROVINCIAS DE POSIBLE AFECTACIÓN:", "DESCARGAR")


def _avisos_js(page):
    """Desde el 28-11-2026 la tabla llega vacía y la llena DataTables con `var AVMET_FILAS = [[...], ...]`. Cada fila:
    [estado ("v" vigente, "e" emitido, "" vencido), id del enlace, año, título, nro, emisión, inicio, fin, horas, nivel]."""
    m = re.search(r"var\s+AVMET_FILAS\s*=\s*(\[.*?\]);\s*\n", page, re.S)
    if not m:
        return {}
    etiquetas = {"2": "AMARILLO", "3": "NARANJA", "4": "ROJO"}   # lo mismo que traía la tabla; se toma de la página si está
    mn = re.search(r"var\s+AVMET_NIVELES\s*=\s*(\{.*?\});", page)
    if mn:
        etiquetas |= {k: v.get("etiqueta", "") for k, v in json.loads(mn.group(1)).items()}
    rows = {}
    for f in json.loads(m.group(1)):
        est, bid, anio, titulo, nro, emision, inicio, fin, horas, nivel = f[:10]
        pag = "aviso-meteorologico-vigente" if est else "aviso-meteorologico-detalle"
        rows[f"{anio}-{int(nro)}"] = {"nro": int(nro), "anio": int(anio), "estado": {"v": "vigente", "e": "emitido"}.get(est, "vencido"),
                                     "titulo": str(titulo).strip(), "emision": emision, "inicio": inicio, "fin": fin,
                                     "duracion": f"{horas} Hrs." if horas not in ("", None) else "",
                                     "nivel": etiquetas.get(str(nivel), str(nivel)),
                                     "link": f"{BASE}/?p={pag}&a={anio}&b={bid}&c=00&d=SENA"}
    return rows


def avisos():
    try:
        rows = _avisos_api()
    except Exception as e:   # noqa: BLE001 — la página antigua queda de respaldo por si el Observatorio cae
        rows, error_api = {}, e
    else:
        error_api = None
    page = "" if rows else fetch_text("senamhi_avisos", f"{BASE}/?p=aviso-meteorologico", name="avisos.html")
    rows = rows or _avisos_js(page)
    for row in re.findall(r"<tr>\s*<td.*?</tr>", page, re.S):
        tds = [_strip(t) for t in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        # Las filas recientes traen "360 (emitido)"; las antiguas solo el número.
        m = re.match(r"(\d+)\s*(?:\((\w+)\))?", tds[1]) if len(tds) >= 7 else None
        if not m or not re.match(r"\d{4}-", tds[2]):
            continue
        nro, estado, anio = int(m.group(1)), m.group(2) or "vencido", tds[2][:4]
        href = re.search(r'href="\.?/?([^"]+)"', row)
        rows[f"{anio}-{nro}"] = {"nro": nro, "anio": int(anio), "estado": estado, "titulo": tds[0], "emision": tds[2],
                                 "inicio": tds[3], "fin": tds[4], "duracion": tds[5], "nivel": tds[6],
                                 "link": f"{BASE}/{html.unescape(href.group(1))}" if href else None}
    if not rows:
        raise RuntimeError(f"no llegó ningún aviso ni de la API del Observatorio ({error_api}) ni de la página antigua")
    total, new = db.upsert_items("senamhi_avisos", "aviso", rows)

    dias_nuevos = 0
    for a in rows.values():
        if a["estado"] not in ("vigente", "emitido"):
            continue
        lugares = None
        for mapa in (1, 2, 3, 4, 5):
            key = f"{a['anio']}-{a['nro']}-{mapa}"
            if db.has_item("senamhi_avisos", "aviso_dia", key):
                continue
            gj = fetch_json("senamhi_avisos",
                            f"{WFS}?service=WFS&version=1.0.0&request=GetFeature&typeName=g_aviso:view_aviso"
                            f"&viewparams=qry:{a['nro']}_{mapa}_{a['anio']}&outputFormat=application/json",
                            name=f"aviso_{a['nro']}_{mapa}_{a['anio']}.geojson", timeout=180)
            if not gj.get("features"):
                break
            if lugares is None:
                try:
                    lugares = _aviso_lugares_api(a["api_id"], a["nro"], a["anio"]) if a.get("api_id") else {}
                except Exception:   # noqa: BLE001 — sin la ficha de la API se usa la página del mapa
                    lugares = {}
            deps, provs = lugares.get(mapa) or _aviso_provincias(a["nro"], mapa, a["anio"])
            db.upsert_items("senamhi_avisos", "aviso_dia", {key: {
                "nro": a["nro"], "anio": a["anio"], "mapa": mapa,
                "fecha": gj["features"][0]["properties"]["fech_ini"][:10],
                "niveles_poligonos": sorted({f["properties"]["nivel"] for f in gj["features"]}),
                "levels": geo.aviso_levels(gj), "dptos_texto": deps, "provs_texto": provs}})
            dias_nuevos += 1
    vig = sum(1 for a in rows.values() if a["estado"] in ("vigente", "emitido"))
    return total, new, f"{total} avisos, {vig} vigentes/emitidos, {dias_nuevos} aviso-días nuevos cruzados"


def uv():
    data = fetch_json("senamhi_uv", f"{BASE}/usr/dms/modelo/iuv/prono_ruv.json", name="prono_ruv.json")
    recs = {z["c_cod_zona"]: {"code": z["c_cod_zona"], "zona": z["v_nom_zona"].replace("_", " "),
                              "lat": float(z["n_lat_sig"]), "lon": float(z["n_lon_sig"]), "emitido": z["d_fec_pron"],
                              "dias": [p["d_fec_diapron"] for p in z["pronostico"]],
                              "v": [round(float(p["n_indice"]), 1) for p in z["pronostico"]],
                              "h": [p["d_hora_punta"] for p in z["pronostico"]]} for z in data}
    total, new = db.upsert_items("senamhi_uv", "uv_zona", recs, snapshot=True)
    return total, new, f"{total} zonas, emitido {data[0]['d_fec_pron'] if data else '—'}"


def _dia_largo(iso):
    import datetime
    d = datetime.date.fromisoformat(iso)
    return f"{DIAS[d.weekday()]}, {d.day} de {MESES[d.month - 1]}"


def _pronostico_api():
    """Pronóstico por zona del Observatorio: mismas claves "CIUDAD|DEPARTAMENTO" que la página antigua, más coordenadas."""
    recs = {}
    for z in _api("senamhi_pronostico", "citizens/summary/forecasts/national", "pronostico_api.json"):
        ds = [{"dia": _dia_largo(d["date"]), "fecha": d["date"], "tmax": int(float(d["maxTemperature"])), "tmin": int(float(d["minTemperature"])),
               "descripcion": (d.get("description") or "").strip()}
              for d in z.get("days") or [] if d.get("maxTemperature") not in (None, "") and d.get("minTemperature") not in (None, "")]
        dpto = DEP.get(z.get("departmentCode"))
        if ds and dpto:
            ciudad = z["zoneName"].strip()
            recs[f"{ciudad}|{dpto}"] = {"ciudad": ciudad, "departamento": dpto, "dias": ds, "lon": z.get("longitude"), "lat": z.get("latitude"),
                                       "ubigeo_prov": f"{z['departmentCode']}{z['provinceCode']}" if z.get("provinceCode") else None}
    return recs


def pronostico():
    try:
        recs = _pronostico_api()
    except Exception:   # noqa: BLE001 — respaldo: la página antigua
        recs = {}
    if recs:
        total, new = db.upsert_items("senamhi_pronostico", "ciudad", recs, snapshot=True)
        return total, new, f"{total} zonas (API del Observatorio)"
    page = fetch_text("senamhi_pronostico", f"{BASE}/?p=pronostico-meteorologico", name="pronostico.html")
    text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S))))
    dias = r"(?:lunes|martes|miércoles|jueves|viernes|sábado|domingo)"
    recs = {}
    # ciudades como "LIMA OESTE / CALLAO - LIMA" llevan "/" en el nombre
    heads = list(re.finditer(rf"([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ .'()/-]+?) - ([A-ZÁÉÍÓÚÑ ]+?) (?={dias},)", text))
    for i, m in enumerate(heads):
        # el bloque de una ciudad termina donde empieza la siguiente (antes se cortaba a 900 caracteres y se colaban sus días)
        seg = text[m.end(): heads[i + 1].start() if i + 1 < len(heads) else m.end() + 900]
        ds = [{"dia": d.group(1), "tmax": int(d.group(2)), "tmin": int(d.group(3)), "descripcion": d.group(4).strip()}
              for d in re.finditer(rf"({dias}, \d+ de \w+) (-?\d+)ºC (-?\d+)ºC (.*?)(?= {dias},|[A-ZÁÉÍÓÚÑ]{{3,}}[A-ZÁÉÍÓÚÑ .'()/-]* - |$)", seg)]
        if ds:
            ciudad, dpto = m.group(1).strip(), m.group(2).strip()
            recs[f"{ciudad}|{dpto}"] = {"ciudad": ciudad, "departamento": dpto, "dias": ds}
    if not recs:
        raise RuntimeError("no se reconoció ninguna ciudad: ¿cambió la maquetación?")
    total, new = db.upsert_items("senamhi_pronostico", "ciudad", recs, snapshot=True)
    return total, new, f"{total} ciudades"


def hidro():
    gj = fetch_json("senamhi_hidro", f"{BASE}/mapas/mapa-aviso-hidro/include/ajaxIdesepWFSAvisos.php", method="POST",
                    name="avisos_hidro.geojson")
    keep = ("nom_estacion", "fecha_hora", "nivel", "color_text", "titulo", "nom_departamento", "nom_provincia",
            "nom_distrito", "nom_cuenca", "peligro_nivel", "num_aviso")
    recs = {str(f["properties"]["id_aviso"]): {"lon": f["geometry"]["coordinates"][0], "lat": f["geometry"]["coordinates"][1],
                                               **{k: f["properties"].get(k) for k in keep}, "raw": f["properties"]}
            for f in gj.get("features", []) if f.get("geometry")}
    total, new = db.upsert_items("senamhi_hidro", "aviso_estacion", recs, snapshot=True)
    return total, new, f"{total} estaciones en aviso"
