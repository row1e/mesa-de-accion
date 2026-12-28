"""Vías de PROVIAS y del COES-MTC en una sola lista, sin repetir la misma emergencia."""
import datetime
import re

from . import db

MARGEN_KM = .5


def _ruta(s):
    return re.sub(r"-0+(?=\d)", "-", re.sub(r"\s", "", s or "").upper())


def _kms(*textos):
    return [int(a) + int(b) / 1000 for t in textos for a, b in re.findall(r"(\d+)\s?\+\s?(\d{3})", str(t or ""))]


def misma(p, m):
    """¿La emergencia p (PROVIAS) y la m (MTC) son la misma? Misma ruta y kilómetros que se tocan."""
    a, b = _kms(p.get("km_ini"), p.get("km_fin")), _kms(*(m.get("kms") or []))
    return bool(a and b and _ruta(p.get("ruta")) == _ruta(m.get("ruta")) and min(b) - MARGEN_KM <= max(a) and max(b) + MARGEN_KM >= min(a))


def del_mtc(p):
    """Lo que dice el MTC de una emergencia de PROVIAS (la más reciente que coincida), o None."""
    return max((m for m in db.get_items("mtc_vias", "emergencia") if misma(p, m)), key=lambda m: m.get("fecha") or "", default=None)


def transporte():
    """Puertos, aeropuertos y tramos de tren con cierre total o parcial según el COES-MTC: primero los cerrados, luego lo más reciente."""
    ts = [t for modo in ("puerto", "aeropuerto", "tren") for t in db.get_items("mtc_vias", modo)]
    return sorted(sorted(ts, key=lambda t: t.get("fecha") or "", reverse=True), key=lambda t: -t["grado"])


def todas():
    """PROVIAS completo, más lo del MTC que PROVIAS no trae. Un cierre del MTC se omite solo si PROVIAS también lo da por cerrado."""
    pro = [{**v, "fuente": "provias"} for v in db.get_items("provias", "emergencia")]
    hoy, extra = datetime.date.today(), []
    for m in db.get_items("mtc_vias", "emergencia"):
        iguales = [p for p in pro if misma(p, m)]
        if m["transito_cod"] == "01" or (iguales and (m["transito_cod"] != "03" or any(p["transito_cod"] == "03" for p in iguales))):
            continue
        if m.get("fecha"):
            f = datetime.date.fromisoformat(m["fecha"])
            m["dias"] = max(0, (hoy - f).days)
            # "Nueva" según cuándo ocurrió, no según cuándo la Mesa empezó a leer este reporte
            m["_first_seen"] = min(m["_first_seen"], datetime.datetime.combine(f, datetime.time(23, 59)).timestamp())
        extra.append(m)
    return pro + extra
