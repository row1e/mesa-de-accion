# Colector Mesa de Acción (local)

Servicio único: un programador consulta cada fuente oficial a su ritmo, guarda todo en SQLite y sirve una API + el dashboard en vivo en `http://127.0.0.1:8787`.

## Arranque

Primera vez (crea el entorno Python 3.12):

```bash
cd collector
~/.local/bin/uv venv --python 3.12 .venv
~/.local/bin/uv pip install --python .venv/bin/python -r requirements.txt
```

Levantar el servicio (queda corriendo en esa terminal; Ctrl+C para detenerlo):

```bash
cd collector && .venv/bin/python run.py
```

Abrir el dashboard en el navegador: `http://127.0.0.1:8787`. Documentación interactiva de la API: `http://127.0.0.1:8787/docs`.

Ejecutar fuentes una vez, sin servidor (para depurar un lector):

```bash
cd collector && .venv/bin/python run.py run senamhi_avisos indeci
```

## Arranque automático (macOS)

Un LaunchAgent inicia el colector al iniciar sesión y lo reinicia si se cae (máx. una vez cada 30 s). Archivo: `~/Library/LaunchAgents/pe.mesadeaccion.collector.plist` (no está en git; contiene rutas locales y `MESA_BACKUP`). Registro: `~/Library/Logs/mesa-de-accion/collector.log`.

```bash
launchctl print gui/$(id -u)/pe.mesadeaccion.collector | grep -E "state|pid"
```

```bash
launchctl kickstart -k gui/$(id -u)/pe.mesadeaccion.collector
```

```bash
launchctl bootout gui/$(id -u)/pe.mesadeaccion.collector
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/pe.mesadeaccion.collector.plist
```

(estado · reiniciar tras cambiar código · detener · volver a cargar). Tras `bootout`, esperar unos segundos antes de `bootstrap` o launchd responde "error 5".

## Respaldo

El job `respaldo` (cada 24 h, visible en el tablero de fuentes) copia `data/` a la carpeta de `MESA_BACKUP`; sin esa variable el job queda en "Fallando" para que se note. Guarda: la base con la API de respaldo de SQLite (consistente aunque el colector esté escribiendo), comprimida, 14 diarias + 1 por mes; `media/` incremental; un `.tar.gz` de `raw/` por día cerrado (30 días). Instrucciones de restauración en `RESTAURAR.txt` dentro del destino. Los crudos de texto (HTML/JSON/CSV) se guardan comprimidos (`.gz`) desde el origen.

## Qué hace cada pieza

| Archivo | Rol |
|---|---|
| `mesa/config.py` | Intervalos por fuente, puerto, User-Agent, umbrales. Variables `MESA_PORT`, `MESA_HOST`, `MESA_DATA` |
| `mesa/sources/senamhi.py`, `others.py` | Un lector por fuente → registros normalizados |
| `mesa/runner.py` | Programador (APScheduler), ejecuciones manuales, estado por fuente |
| `mesa/http.py` | Peticiones con reintentos; guarda el crudo en `data/raw/<fuente>/<fecha>/` solo si cambió |
| `mesa/geo.py` | Límites INEI y cruce aviso × provincia |
| `mesa/snapshot.py` | Arma lo que consume el dashboard; calcula el estado de cada fuente |
| `mesa/api.py` | API HTTP y dashboard |
| `web/index.html`, `web/app.js` | Dashboard en vivo |
| `mesa/backup.py` | Respaldo diario de `data/` a `MESA_BACKUP` |
| `web/medicion.js` | Medición con PostHog, solo si hay `MESA_POSTHOG_KEY` (y `MESA_POSTHOG_HOST` si el proyecto está en la UE). Lista cerrada de eventos y propiedades; nunca carga en `/reportar` |
| `data/mesa.sqlite3` | Base (tablas `items`, `runs`, `fetches`, `source_health`) |

## Intervalos

| Fuente | Cada | Nota |
|---|---|---|
| `igp` | 5 min | Solo pide el catálogo anual cuando cambia el último sismo |
| `indeci` | 10 min | Lee el feed hasta encontrar un ítem ya visto |
| `senamhi_avisos` | 30 min | Polígonos y cruce solo para aviso-días nuevos |
| `com_pnp`, `com_mtc`, `com_mininter` (30 min), `com_provias` (1 h) | | Una fuente por institución (gob.pe `/institucion/{pnp|pvn|mtc|mininter}/noticias.json`); cada una trae solo sus 9 últimas, el historial queda en la base. `provias` es aparte: solo verifica si el servidor de emergencias viales responde |
| `indeci_fotos` | 10 min | Procesa hasta 15 PDF de reportes INDECI (últimas 72 h): fotos del anexo "VISTAS FOTOGRÁFICAS" con leyenda y fecha, mapa de ubicación (base Google Earth/Airbus: no apto para emisión), texto, código SINPAD y **cifras de daños** (`mesa/indeci_danos.py`: la tabla "3.1 Reporte de daños" leída por posición de palabras → campos estándar). Imágenes en `data/media/indeci/`, servidas en `/media/…` (~250 KB por reporte) |
| `serfor`, `provias`, `provias_fotos` | 30 min | `provias_fotos` revisa cada emergencia cada 12 h |
| `senamhi_hidro`, `dhn_avisos` | 1 h | |
| `firms` | 2 h | |
| `ingemmet` | 3 h | |
| `ana_obras`, `olas_openmeteo` | 6 h | |
| `clima_openmeteo` | 3 h | Lluvia, nubes y viento por provincia (malla de 0,5°, ~630 puntos en tandas de 120 cada 20 s por el límite del plan libre) |
| `bomberos` | 15 min | Lista de 24 h: no se pierde nada |
| `senamhi_pronostico` | 6 h | |
| `senamhi_uv` | 6 h | |
| `enfen`, `dhn_pronosticos` | 12 h | Baja el PDF solo si hay comunicado nuevo |
| `indeci_recursos` | 24 h | Geoservicios del INDECI (`geosinpad.indeci.gob.pe`, ArcGIS abierto): maquinaria declarada ante el FEN por Vivienda (por distrito), gobiernos regionales (por provincia) y MINDEF/MTC/Vivienda (por departamento); albergues, zonas seguras, helipuntos y agua (Piura, Lima/Callao). Es lo **declarado**, no lo disponible. ~30 s |
| `sinpad_historial` | 7 días | Copia del SINPAD en los mismos geoservicios (~200 mil emergencias con cifras EDAN), agregada por distrito y año. El INDECI la refresca cada pocos meses: la "fecha de corte" es la emergencia más reciente. Pagina por rangos de OBJECTID (el desplazamiento falla al azar). ~7 min |

| `declaratorias` | 6 h | Decretos supremos de la PCM con «Estado de Emergencia» en El Peruano (búsqueda por fechas y entidad PCM = 2066, Normas Legales y Edición Extraordinaria; método del monitor regulatorio de PeruAcuerda). Clasifica el motivo (desastre · criminalidad · otro, con el artículo 1 si la sumilla no lo dice). De los de desastre lee del PDF el plazo, el inicio, si es prórroga y de qué decreto, y el **Anexo** de distritos, resuelto con el catálogo del MIDIS. Tipos: `decreto` (uno por número) y `distrito` (cobertura vigente por ubigeo: decreto, desde, hasta, días restantes). La primera lectura va 200 días atrás; luego relee desde la última con 3 días de solape, una consulta cada 5 s. El catálogo del MIDIS recorta nombres tras una tilde («Morropo») y no trae distritos creados después de 2015: se compara con tolerancia dentro de la provincia y lo que no se resuelve queda en `sin_resolver` y en el mensaje |

## Estados de una fuente

- **Al día**: el último intento salió bien, dentro de 3× su intervalo.
- **Actualizando**: hay una ejecución en curso.
- **Atrasada**: el último éxito supera 3× el intervalo.
- **Fallando**: el último intento dio error. El mensaje explica cuál.
- **Sin acceso**: nunca se pudo leer. Hoy aplica a PROVIAS.

## API

| Método | Ruta | Devuelve |
|---|---|---|
| GET | `/api/health` | Estado de cada fuente |
| GET | `/api/snapshot` | Todo lo que usa el dashboard |
| POST | `/api/refresh/{fuente}` o `/api/refresh/all` | Fuerza una lectura (máx. 1/min por fuente; `202`) |
| GET | `/api/runs?source=&limit=` | Historial de ejecuciones |
| GET | `/api/items/{fuente}/{tipo}?current=true` | Registros normalizados (para integrar con otras aplicaciones) |
| GET | `/api/provincia/{ubigeo}` | Lo que dicen todas las fuentes sobre una provincia |
| GET | `/api/latest?source=&region=&limit=&before=&days=` | Últimos registros recibidos, de todas las fuentes o de una, con `received` (llegada al colector) y `event_time` (fecha de la fuente). Focos y FIRMS se agrupan por lectura si no se filtra por esa fuente; UV y pronóstico aparecen como "actualización" cuando su contenido cambia. `counts24h` excluye la carga inicial (primera hora de cada fuente) |
| GET | `/ficha/{código}` | Ficha imprimible (A4). Código de 2 dígitos = departamento (tabla de provincias, mapa por provincia, pronóstico de todas sus ciudades); 4 dígitos = provincia. Incluye todas las fuentes, fotos INDECI y hora de último éxito de cada fuente |
| GET | `/ficha/{código}.pdf` | La misma ficha en PDF (Chrome headless del sistema; ~4 s). Ruta de Chrome configurable con `MESA_CHROME` |
| GET | `/api/ficha/{código}` | Datos de la ficha en JSON |
| GET | `/api/sat?lat=&lon=&date=&km=&layer=auto\|viirs\|modis` | Vista satelital NASA GIBS (sin clave) centrada en un punto, con focos de calor del día. `auto` prueba VIIRS NOAA-20 → MODIS Terra → hasta 3 días antes, saltando imágenes vacías (GIBS devuelve negro si aún no hay pasada). Caché en `data/media/sat/` |
| GET | `/api/detail?source=&kind=&key=[&fresh=true]` | Ficha completa de un registro + enlaces a la fuente. El enriquecimiento se consulta a la fuente al primer clic y se cachea (tabla `details`; IGP 7 días, SERFOR alertas 10 min, resto 1–6 h) |

Tipos por fuente: `senamhi_avisos/aviso`, `senamhi_avisos/aviso_dia`, `senamhi_uv/uv_zona`, `senamhi_pronostico/ciudad`, `senamhi_hidro/aviso_estacion`, `indeci/item`, `igp/sismo`, `serfor/foco`, `serfor/alerta`, `ingemmet/zona_alerta`, `enfen/comunicado`, `firms/deteccion`, `com_pnp/noticia` (y `com_provias`, `com_mtc`, `com_mininter`), `sidpol/provincia` (serie mensual por modalidad), `sidpol/meta`.

## API de integración (otras plataformas)

Para que otra plataforma (p. ej. una vista para tomadores de decisión) lea lo que reúne la Mesa sin la contraseña del
tablero: rutas `/api/integracion/*` con un token de solo lectura por cliente (`Authorization: Bearer <token>`).
Solo fuentes oficiales públicas: los reportes de corresponsales (datos personales) y las emergencias médicas de los
bomberos quedan fuera siempre.

| Ruta | Devuelve |
|---|---|
| `GET /api/integracion/cambios?desde=&fuentes=&deps=&limite=` | Registros cuyo contenido o vigencia cambió después del cursor (`items.changed_at`, no `last_seen`). Sin `desde`, la carga completa. Paginar con `siguiente` hasta `hay_mas=false` y guardar el cursor. `fuentes` = `fuente` o `fuente/tipo`; `deps` = departamentos (lo nacional va siempre). `vigente=false` = dejó de publicarse |
| `GET /api/integracion/avisos/{año}/{nro}/{mapa}` | GeoJSON del aviso-día del SENAMHI desde el crudo guardado (el SENAMHI no responde a IPs de nubes) |
| `GET /api/integracion/detalle/{fuente}/{tipo}/{clave}` | La misma ficha enriquecida de `/api/detail` (fotos, cronología, PDF, satélite), con las imágenes en `/api/integracion/media/…` |
| `GET /api/integracion/media/{ruta}` | Imágenes que cita el detalle |
| `GET /api/integracion/danos?dias=&deps=` | Eventos INDECI con cifras de daños, uno por evento (su último reporte), con el `ubigeo` del distrito resuelto con el catálogo del MIDIS |
| `GET /api/integracion/salud` | Estado y última lectura buena de cada fuente |

Crear un token (se muestra una sola vez; el servidor guarda solo la huella SHA-256):

```bash
.venv/bin/python run.py token una-sola-vista
```

La línea `MESA_INTEGRACION_TOKENS=nombre:huella` va al entorno del servicio (varias separadas por comas). Revocar = quitarla y reiniciar.

En el servidor, Caddy debe dejar pasar estas rutas sin la contraseña del tablero (la app valida el token), igual que el relé:

```
@integracion path /api/integracion/*
handle @integracion {
	reverse_proxy 127.0.0.1:8787
}
```

## Cifras de daños INDECI

`snapshot.danos_resumen()` suma los daños de los últimos 7 días **sin duplicar eventos**: un evento (código SINPAD o evento+distrito+departamento) cuenta una sola vez con su reporte más reciente, porque cada reporte trae cifras acumuladas. Separa eventos **nuevos** (fecha de ocurrencia dentro de la ventana, tomada de "HECHOS") de **anteriores aún en seguimiento**. Si la tabla trae subtotales `DPTO.`/`PROV.` (eventos que abarcan varias regiones, p. ej. un sismo), cada región y provincia recibe su propio subtotal.

## Filtro por región

La barra negra bajo el encabezado filtra todo el dashboard por una de las 25 regiones (24 departamentos + Callao); el enlace queda como `http://127.0.0.1:8787/#r=20` (Piura) para compartirlo. `snapshot.py` asigna la región a cada registro: por ubigeo (SERFOR, INDECI, avisos por provincia), por polígono (sismos; mar adentro, por la referencia del IGP), por nombre de departamento (INGEMMET, hidrología, pronóstico) y, en los comunicados, por mención del nombre en el texto. Nacionales siempre: estado de fuentes, ENFEN e histórico de avisos.

## Límites actuales

- Sin autenticación: escucha solo en `127.0.0.1`. Antes de exponerlo en otra máquina, agregar acceso.
- Sin alertas por correo cuando una fuente falla (previsto; `source_health.consecutive_failures` ya lo registra).
- PROVIAS/MTC: el servidor no acepta conexión desde esta red.
- El respaldo local no protege contra la pérdida del equipo: para eso, apuntar `MESA_BACKUP` a un disco externo o a una carpeta sincronizada de trabajo.
