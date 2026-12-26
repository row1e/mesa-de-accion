/* Medición con PostHog: qué partes del tablero se usan. Solo carga si el servidor tiene MESA_POSTHOG_KEY y solo en las
   páginas del tablero (api.MEDIDAS): nunca en /reportar, así que nada de quien reporta sale de aquí.

   Se envía únicamente lo que está en EVENTOS y PROPIEDADES. Sin captura automática de clics o textos, sin grabación de
   sesiones y sin el usuario con que se entró. La biblioteca (vendor/posthog.no-external.js, posthog-js 1.467.13, licencia
   Apache 2.0) es la versión que no puede cargar código de otros servidores. */
(() => {
  const M = window.MEDICION;
  if (!M) return;
  const EVENTOS = new Set(["$pageview", "$pageleave", "lugar_elegido", "capa_cambiada", "registro_abierto", "ficha_descargada",
    "fuente_actualizada", "ia_borrador"]);
  const PROPIEDADES = new Set(["token", "distinct_id", "$device_id", "$session_id", "$window_id", "$insert_id", "$time", "$lib", "$lib_version",
    "$process_person_profile", "$is_identified", "$geoip_disable", "$pageview_id", "$prev_pageview_id", "$prev_pageview_pathname",
    "$prev_pageview_duration", "$current_url", "$host", "$pathname", "$browser", "$browser_version", "$os", "$device_type",
    "$screen_width", "$screen_height", "$viewport_width", "$viewport_height",
    "departamento", "capa", "activa", "fuente", "tipo", "alcance"]);
  const limpiar = ev => {
    if (!ev || !EVENTOS.has(ev.event)) return null;
    const p = {};
    for (const [k, v] of Object.entries(ev.properties || {})) if (PROPIEDADES.has(k)) p[k] = v;
    p.$current_url = location.origin + location.pathname;      // sin parámetros ni #
    p.$geoip_disable = true;
    delete ev.$set; delete ev.$set_once;
    return {...ev, properties: p};
  };

  // Cola mínima que la biblioteca recoge al cargar
  const ph = window.posthog = window.posthog || [];
  if (!ph.__SV) {
    ph._i = [];
    ph.init = (clave, opciones, nombre) => ph._i.push([clave, opciones, nombre]);
    ph.__SV = 1;
  }
  const pendientes = [];
  let listo = null;
  window.medir = (evento, datos) => { try { listo ? listo.capture(evento, datos) : pendientes.push([evento, datos]); } catch { /* medir nunca rompe el tablero */ } };
  ph.init(M.clave, {
    api_host: M.servidor,
    before_send: limpiar,
    person_profiles: "never",
    persistence: "localStorage",
    autocapture: false, rageclick: false, capture_dead_clicks: false, capture_heatmaps: false,
    capture_performance: false, capture_exceptions: false,
    capture_pageview: true, capture_pageleave: true,
    save_referrer: false, save_campaign_params: false,
    disable_session_recording: true, disable_surveys: true, disable_product_tours: true, disable_conversations: true,
    disable_web_experiments: true, disable_external_dependency_loading: true, advanced_disable_flags: true,
    loaded: p => { listo = p; for (const [e, d] of pendientes.splice(0)) p.capture(e, d); },
  });
})();
