"""Uso de la plataforma: cuántas personas abren el tablero, con qué usuario, qué miran. Sin Google Analytics ni nada
que salga del servidor: lo anota el propio colector, en su base, y lo muestra la página /uso solo a los
administradores (MESA_ADMINS).

  · usuario   — el usuario con que entró al tablero. Lo pone Caddy en la cabecera X-Mesa-Usuario después de la
                clave (basicauth); en las rutas públicas Caddy la borra, así que nadie puede fingirla. Sin Caddy
                (la app instalada en una PC) queda vacía.
  · visitante — un código que distingue navegadores dentro de un mismo día: hash de IP + navegador + una sal
                secreta y la fecha. No se guarda la IP ni se puede volver a ella, y no sigue a nadie de un día al otro.
  · Quien reporta desde /reportar no se identifica de ninguna forma: solo se cuentan las visitas y los envíos.

Tablas: `uso` (un evento por fila: carga de página, ficha abierta, PDF, refresco, IA, revisión, reporte) y
`uso_min` (presencia: una fila por visitante y minuto con el tablero abierto, del sondeo de /api/health cada 15 s;
incluye pestañas en segundo plano). Se guardan 90 días.
"""
import datetime
import hashlib
import secrets
import threading
import time
from zoneinfo import ZoneInfo

from . import config, db

LIMA = ZoneInfo("America/Lima")
DIAS_GUARDA = 90
SCHEMA = """
CREATE TABLE IF NOT EXISTS uso(
  ts REAL NOT NULL, dia TEXT NOT NULL, hora INTEGER NOT NULL, usuario TEXT, visitante TEXT,
  tipo TEXT NOT NULL, detalle TEXT);
CREATE INDEX IF NOT EXISTS uso_dia ON uso(dia, tipo);
CREATE TABLE IF NOT EXISTS uso_min(
  dia TEXT NOT NULL, minuto INTEGER NOT NULL, usuario TEXT, visitante TEXT NOT NULL,
  PRIMARY KEY(dia, minuto, visitante));
"""
PAGINAS = {"/": "Tablero", "/index.html": "Tablero", "/mapa": "Mapa a pantalla completa", "/resumen": "Resumen del día",
           "/incendios": "Historial de incendios", "/danos": "Historial de daños"}
_init = threading.Lock()
_listo = False
_ultima_poda = 0.0


def _asegurar():
    global _listo
    if not _listo:
        with _init:
            if not _listo:
                db.conn().executescript(SCHEMA)
                _listo = True


def admins():
    return {u.strip() for u in (config.ADMINS or "").split(",") if u.strip()}


def usuario(request):
    return (request.headers.get("x-mesa-usuario") or "").strip() or None


def es_admin(request):
    u = usuario(request)
    return bool(u) and u in admins()


def _sal():
    p = config.DATA / "uso_sal"
    try:
        return p.read_text().strip()
    except FileNotFoundError:
        s = secrets.token_hex(16)
        p.write_text(s)
        try:
            p.chmod(0o600)
        except OSError:
            pass
        return s


def _visitante(request, dia):
    ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (request.client.host if request.client else "")
    ua = request.headers.get("user-agent") or ""
    return hashlib.sha256(f"{_sal()}|{dia}|{ip}|{ua}".encode()).hexdigest()[:12]


def _clasificar(metodo, ruta, status):
    """(tipo, detalle, anónimo) del pedido, o None si no se anota."""
    if status >= 400:
        return None
    if metodo == "GET":
        if ruta in PAGINAS:
            return "pagina", PAGINAS[ruta], False
        if ruta.startswith("/ficha/"):
            return ("ficha_pdf" if ruta.endswith(".pdf") else "ficha_lugar"), ruta.split("/")[-1].split(".")[0][:2], False
        if ruta == "/api/health":
            return "presencia", None, False
        if ruta == "/reportar":
            return "reportar_visita", None, True
        return None
    if metodo == "POST":
        if ruta == "/api/reportes":
            return "reporte_enviado", None, True
        if ruta.startswith("/api/refresh/"):
            return "refresco", ruta.rsplit("/", 1)[-1], False
        if ruta.startswith("/api/reportes/") and ruta.endswith("/estado"):
            return "revision", None, False
        if ruta == "/api/ia/borradores":
            return "ia", None, False
    return None


def anotar(request, status):
    """Lo llama el middleware de api.py después de responder. Nunca hace fallar el pedido."""
    global _ultima_poda
    try:
        ruta = request.url.path
        c = _clasificar(request.method, ruta, status)
        if c is None and not (request.method == "GET" and ruta == "/api/detail" and status < 400):
            return
        tipo, detalle, anonimo = c or ("detalle", request.query_params.get("source"), False)
        _asegurar()
        ahora = datetime.datetime.now(LIMA)
        dia = ahora.date().isoformat()
        u = None if anonimo else usuario(request)
        v = None if anonimo else _visitante(request, dia)
        con = db.conn()
        if tipo == "presencia":
            con.execute("INSERT OR IGNORE INTO uso_min(dia, minuto, usuario, visitante) VALUES (?,?,?,?)",
                        (dia, ahora.hour * 60 + ahora.minute, u, v))
        else:
            con.execute("INSERT INTO uso(ts, dia, hora, usuario, visitante, tipo, detalle) VALUES (?,?,?,?,?,?,?)",
                        (time.time(), dia, ahora.hour, u, v, tipo, detalle))
        if time.time() - _ultima_poda > 3600:
            _ultima_poda = time.time()
            corte = (ahora.date() - datetime.timedelta(days=DIAS_GUARDA)).isoformat()
            con.execute("DELETE FROM uso WHERE dia < ?", (corte,))
            con.execute("DELETE FROM uso_min WHERE dia < ?", (corte,))
    except Exception:  # noqa: BLE001 — anotar el uso nunca debe tumbar el tablero
        pass


def resumen(dias=30):
    """Totales por día, por usuario, por tipo de ficha y por hora, para la página /uso."""
    _asegurar()
    hoy = datetime.datetime.now(LIMA).date()
    desde = (hoy - datetime.timedelta(days=dias - 1)).isoformat()
    con = db.conn()
    ev = con.execute("SELECT dia, hora, usuario, visitante, tipo, detalle FROM uso WHERE dia >= ?", (desde,)).fetchall()
    mins = con.execute("SELECT dia, usuario, visitante, COUNT(*) n FROM uso_min WHERE dia >= ? GROUP BY dia, usuario, visitante",
                       (desde,)).fetchall()
    TIPOS = ("pagina", "detalle", "ficha_pdf", "ficha_lugar", "refresco", "ia", "revision", "reportar_visita", "reporte_enviado")
    por_dia = {}
    for i in range(dias):
        d = (hoy - datetime.timedelta(days=i)).isoformat()
        por_dia[d] = {"dia": d, "visitantes": set(), "minutos": 0, **{t: 0 for t in TIPOS}}
    por_usuario, fuentes, horas, paginas = {}, {}, [0] * 24, {}

    def pu(u):
        return por_usuario.setdefault(u or "(sin usuario)", {"usuario": u or "(sin usuario)", "dias": set(), "visitantes": set(),
                                                           "minutos": 0, "pagina": 0, "detalle": 0, "ficha_pdf": 0, "ultimo": None})
    for r in ev:
        d = por_dia.get(r["dia"])
        if d is None:
            continue
        d[r["tipo"]] = d.get(r["tipo"], 0) + 1
        if r["visitante"]:
            d["visitantes"].add(r["visitante"])
        if r["tipo"] in ("reportar_visita", "reporte_enviado"):
            continue
        x = pu(r["usuario"])
        x["dias"].add(r["dia"])
        if r["visitante"]:
            x["visitantes"].add((r["dia"], r["visitante"]))
        if r["tipo"] in x:
            x[r["tipo"]] += 1
        x["ultimo"] = max(x["ultimo"] or "", r["dia"])
        if r["tipo"] == "pagina":
            horas[r["hora"]] += 1
            paginas[r["detalle"]] = paginas.get(r["detalle"], 0) + 1
        if r["tipo"] == "detalle" and r["detalle"]:
            fuentes[r["detalle"]] = fuentes.get(r["detalle"], 0) + 1
    for r in mins:
        d = por_dia.get(r["dia"])
        if d is None:
            continue
        d["minutos"] += r["n"]
        d["visitantes"].add(r["visitante"])
        x = pu(r["usuario"])
        x["minutos"] += r["n"]
        x["dias"].add(r["dia"])
        x["visitantes"].add((r["dia"], r["visitante"]))
        x["ultimo"] = max(x["ultimo"] or "", r["dia"])
    desde_reg = con.execute("SELECT MIN(dia) FROM (SELECT MIN(dia) dia FROM uso UNION ALL SELECT MIN(dia) FROM uso_min)").fetchone()[0]
    return {
        "dias": dias, "desde": desde, "hasta": hoy.isoformat(), "registro_desde": desde_reg,
        "por_dia": [{**d, "visitantes": len(d["visitantes"])} for d in sorted(por_dia.values(), key=lambda d: d["dia"])],
        "por_usuario": sorted(({**x, "dias": len(x["dias"]), "visitantes": len(x["visitantes"])} for x in por_usuario.values()),
                              key=lambda x: -(x["minutos"] + x["pagina"])),
        "fichas_por_fuente": sorted(fuentes.items(), key=lambda kv: -kv[1]),
        "paginas": sorted(paginas.items(), key=lambda kv: -kv[1]),
        "horas": horas,
    }
