#!/usr/bin/env python3
"""guiaurbana_sync.py — importa los equipamientos de la Guía Urbana del GAM
Santa Cruz (https://guiaurbana.gmsantacruz.gob.bo/guiaurbana/) a la colección
`equipamientos` (Contabo) para servirlos en el mapa de statetty.com.

La guía expone una API JSON plana `public/api/<grupo>/<valor>` descubierta en
`public/js/inicio.min.js`: cada registro trae nombre, nivel, distrito, uv, mz,
barrio, direccion, google_map, x (lng), y (lat), adm y (solo salud)
infraestru/adm_infrae/red_de_sal.

Mapeo a la colección:
  categoria    = grupo padre (salud, educacion, seguridad, integral, cultura,
                 deporte, esparcimiento, institucional, abastecimiento,
                 transporte). Excepción: transporte/87.1 (parqueos) →
                 `aparcamiento`, para sumarse a los que ya hay de Google.
  subcategoria = slug fino del endpoint (farmacia, plaza, colegio_privado…).
  fuenteId     = "gu:" + sha1(endpoint|nombre|x|y) — upsert idempotente.

No se importan:
  - saludMunicipal/<red>: el endpoint está muerto (404) en su propia web.
  - rutaMicrobuses/nombreMicrobuses: líneas estáticas probablemente viejas;
    `sczmicros` ya se alimenta de cruzero.net (app viva, 157 líneas).
  - distrito/areaUrbana/distritoLimite: polígonos administrativos, no POIs.

Uso:
  .venv/bin/python scripts/guiaurbana_sync.py --dry-run
  .venv/bin/python scripts/guiaurbana_sync.py
  .venv/bin/python scripts/guiaurbana_sync.py --grupo salud --guardar-json /tmp/guia

El URI de destino por defecto se lee de CONTABO_URI en ../../nodeLab/.env
(se puede sobreescribir con --dst-mongo-uri).
"""
import argparse
import hashlib
import json
import os
import ssl
import sys
import time
from datetime import datetime, timezone
from urllib.request import urlopen, Request
from urllib.error import URLError
from urllib.parse import quote

import h3
from pymongo import MongoClient, UpdateOne, GEOSPHERE

try:
    from shapely.geometry import shape, mapping
    from shapely import make_valid
    from shapely.ops import unary_union
except ImportError:  # solo el modo --divisiones la necesita
    shape = None

BASE_API = "https://guiaurbana.gmsantacruz.gob.bo/guiaurbana/public/api"
H3_RES = 8          # misma resolución que gridCell (permite cruzar ruido/clima)
TIMEOUT = 60
REINTENTOS = 3
CIUDAD = "Santa Cruz de la Sierra"

# (grupo_padre → categoria, endpoint relativo, subcategoria)
ENDPOINTS = [
    # ── Salud (saludMunicipal/<red> está muerto: 404 en su web) ──────────────
    ("salud", "salud/20.1", "hospital_4to_nivel"),
    ("salud", "salud/DEPARTAMENTAL", "hospital_3er_nivel"),
    ("salud", "salud/21", "hospital_2do_nivel"),
    ("salud", "salud/22", "centro_salud_24h"),
    ("salud", "salud/23", "centro_salud_12h"),
    ("salud", "salud/25", "clinica_privada"),
    ("salud", "salud/25.1", "clinica_veterinaria"),
    ("salud", "salud/25.2", "centro_medico"),
    ("salud", "salud/25.3", "instituto_investigacion_salud"),
    ("salud", "salud/25.4", "centro_asistencia_salud"),
    ("salud", "salud/CAJA SEGURO DE SALUD", "seguro_salud"),
    ("salud", "salud/26", "farmacia"),
    ("salud", "salud/27", "laboratorio_clinico"),
    ("salud", "salud/28", "consultorio_dental"),
    ("salud", "salud/29", "medicina_ancestral"),
    # ── Educación ───────────────────────────────────────────────────────────
    ("educacion", "educacion/14", "universidad"),
    ("educacion", "educacion/15", "instituto_educacion"),
    ("educacion", "educacion/16", "colegio_privado"),
    ("educacion", "educacion/18", "modulo_educativo"),
    ("educacion", "educacion/19", "educacion_especial"),
    ("educacion", "educacion/20", "unidad_educativa"),
    # ── Seguridad ciudadana ─────────────────────────────────────────────────
    ("seguridad", "seguridad/30", "estacion_policial_integral"),
    ("seguridad", "seguridad/31", "centro_seguridad_ciudadana"),
    ("seguridad", "seguridad/34", "puesto_policial"),
    ("seguridad", "seguridad/33", "carcel"),
    # ── Integral social ─────────────────────────────────────────────────────
    ("integral", "infraestructuraIntegral/PU/35", "cementerio_municipal"),
    ("integral", "infraestructuraIntegral/PRIV/35", "cementerio_privado"),
    ("integral", "infraestructuraIntegral/PU/38", "salon_velatorio_municipal"),
    ("integral", "infraestructuraIntegral/P/38", "salon_velatorio_privado"),
    ("integral", "infraestructuraIntegral/39", "casa_acogida"),
    ("integral", "infraestructuraIntegral/40.3", "centro_drogodependientes"),
    ("integral", "infraestructuraIntegral/40", "centro_adulto_mayor"),
    ("integral", "infraestructuraIntegral/PU/43", "guarderia_municipal"),
    ("integral", "infraestructuraIntegral/P/43", "guarderia_privada"),
    # ── Cultura ─────────────────────────────────────────────────────────────
    ("cultura", "cultura/45", "biblioteca"),
    ("cultura", "cultura/46", "centro_cultural"),
    ("cultura", "cultura/47", "museo"),
    ("cultura", "cultura/48", "cine"),
    ("cultura", "cultura/49", "teatro"),
    ("cultura", "cultura/50.1", "medio_comunicacion"),
    # ── Deporte ─────────────────────────────────────────────────────────────
    ("deporte", "deportes/56", "coliseo_distrital"),
    ("deporte", "deportes/57", "pista_atletismo"),
    ("deporte", "deportes/58", "mini_estadio"),
    ("deporte", "deportes/59", "cancha_futbol"),
    ("deporte", "deportes/60", "cancha_polifuncional"),
    ("deporte", "deportes/61", "estadio"),
    ("deporte", "deportes/62", "villa_olimpica"),
    ("deporte", "deportes/63", "cambodromo"),
    ("deporte", "deportes/64", "club_privado"),
    ("deporte", "deportes/65", "cancha_pasto_sintetico"),
    # ── Esparcimiento (la guía los sirve en el grupo "deportes") ────────────
    ("esparcimiento", "deportes/51", "plaza"),
    ("esparcimiento", "deportes/52", "parque_urbano"),
    ("esparcimiento", "deportes/53", "zoologico"),
    ("esparcimiento", "deportes/55", "balneario_piscina"),
    # ── Institucional ───────────────────────────────────────────────────────
    ("institucional", "institucional/66", "subalcaldia"),
    ("institucional", "institucional/67", "edificio_admin_salud"),
    ("institucional", "institucional/68", "quinta_municipal"),
    ("institucional", "institucional/70.1", "institucion_gubernamental"),
    ("institucional", "institucional/70.2", "institucion_no_gubernamental"),
    # ── Abastecimiento ──────────────────────────────────────────────────────
    ("abastecimiento", "abastecimientoNivel/MERCADO_MAYORISTA", "mercado_mayorista"),
    ("abastecimiento", "abastecimientoNivel/MERCADOS_MINORISTAS", "mercado_minorista"),
    ("abastecimiento", "abastecimientoInfra/MUNICIPAL", "mercado_municipal"),
    ("abastecimiento", "abastecimiento/73", "centro_comercial"),
    ("abastecimiento", "abastecimiento/74", "mall"),
    ("abastecimiento", "abastecimiento/75", "supermercado"),
    ("abastecimiento", "abastecimiento/75.1", "micromercado"),
    ("abastecimiento", "abastecimiento/77", "feria_itinerante"),
    ("abastecimiento", "abastecimiento/78", "feria_mayorista"),
    ("abastecimiento", "abastecimiento/80", "tienda_barrio"),
    ("abastecimiento", "abastecimiento/80.1", "libreria_papeleria"),
    # ── Transporte (parqueos se funden con `aparcamiento` de Google) ─────────
    ("aparcamiento", "transporte/87.1", "parqueo_municipal"),
    ("transporte", "transporte/88", "tunel_vehicular"),
    ("transporte", "transporte/90", "oficina_linea_micro"),
    ("transporte", "transporte/90.1", "transportadora_terrestre"),
    ("transporte", "transporte/90.2", "parada_mototaxi"),
]

# ── División administrativa (--divisiones) ────────────────────────────────
# (capa, endpoint, key, nombre visible, orden). Se agrupan igual que en el
# menú Capas de statetty: distritos | limite | area_urbana | limites_conciliados
DIVISIONES = [
    ("distritos", "distrito/1",  "dm1",  "Distrito Urbano 1",              1),
    ("distritos", "distrito/2",  "dm2",  "Distrito Urbano 2",              2),
    ("distritos", "distrito/3",  "dm3",  "Distrito Urbano 3",              3),
    ("distritos", "distrito/4",  "dm4",  "Distrito Urbano 4",              4),
    ("distritos", "distrito/5",  "dm5",  "Distrito Urbano 5",              5),
    ("distritos", "distrito/6",  "dm6",  "Distrito Urbano 6",              6),
    ("distritos", "distrito/7",  "dm7",  "Distrito Urbano 7",              7),
    ("distritos", "distrito/8",  "dm8",  "Distrito Urbano 8",              8),
    ("distritos", "distrito/9",  "dm9",  "Distrito Urbano 9",              9),
    ("distritos", "distrito/10", "dm10", "Distrito Urbano 10",            10),
    ("distritos", "distrito/11", "dm11", "Distrito Urbano 11",            11),
    ("distritos", "distrito/12", "dm12", "Distrito Urbano 12",            12),
    ("distritos", "distrito/13", "dm13", "Distrito Urbano/Rural 13",      13),
    ("distritos", "distrito/16", "dmi",  "Distrito Industrial",           14),
    # en el menú de la guía dm14/dm15 van dentro de la sección Área Urbana
    # (son los cascos urbanos de Paurito y Montero Hoyos, no distritos de la ciudad)
    ("area_urbana", "distrito/17",   "area_urbana",    "Área Urbana",                                1),
    ("area_urbana", "distrito/14",   "dm14",           "Área Urbana Paurito (DM 14)",                2),
    ("area_urbana", "distrito/15",   "dm15",           "Área Urbana Montero Hoyos (DM 15)",          3),
    ("area_urbana", "areaUrbana/1",  "area_urbana_p1", "Ampliación Área Urbana Polígono 1 (Norte)",  4),
    ("area_urbana", "areaUrbana/2",  "area_urbana_p2", "Ampliación Área Urbana Polígono 2",          5),
    ("area_urbana", "areaUrbana/3",  "area_urbana_p3", "Ampliación Área Urbana Polígono 3",          6),
    ("limite", "distrito/18", "limite_jurisdiccional", "Límite Jurisdiccional (Ley 54/2015)", 1),
    ("limites_conciliados", "distritoLimite/c", "limite_cotoca",     "Límite conciliado SCZ–Cotoca",      1),
    ("limites_conciliados", "distritoLimite/g", "limite_laguardia",  "Límite SCZ–La Guardia (convenio)",  2),
]


def _contabo_uri_desde_env():
    """Lee CONTABO_URI de nodeLab/.env (última aparición no comentada)."""
    env_path = os.path.join(os.path.dirname(__file__), "..", "..", "nodeLab", ".env")
    env_path = os.path.abspath(env_path)
    uri = None
    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("CONTABO_URI="):
                    uri = line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return uri


# El sitio sirve HTTPS con cadena incompleta: WSL sin el intermediario no
# verifica el certificado (curl -k sí funciona). Se intenta primero con
# verificación normal y solo se cae a contexto no verificado para este host.
_SSL_CTX = None
_ssl_avisado = False


def _fetch_raw(endpoint, base):
    """GET JSON de un endpoint con reintentos. Devuelve el JSON crudo o None."""
    global _SSL_CTX, _ssl_avisado
    url = f"{base}/{quote(endpoint)}"
    ctxs = [None] + ([_SSL_CTX] if _SSL_CTX else [])
    for intento in range(1, REINTENTOS + 1):
        try:
            req = Request(url, headers={"User-Agent": "guiaurbana-sync/1.0"})
            with urlopen(req, timeout=TIMEOUT, context=ctxs[-1]) as r:
                return json.loads(r.read().decode("utf-8"))
        except URLError as e:
            es_cert = "CERTIFICATE_VERIFY_FAILED" in str(getattr(e, "reason", e))
            if es_cert and _SSL_CTX is None:
                _SSL_CTX = ssl.create_default_context()
                _SSL_CTX.check_hostname = False
                _SSL_CTX.verify_mode = ssl.CERT_NONE
                ctxs.append(_SSL_CTX)
                if not _ssl_avisado:
                    print("  aviso: cadena TLS incompleta en el sitio; se continúa sin verificación", file=sys.stderr)
                    _ssl_avisado = True
                continue
            if intento == REINTENTOS:
                print(f"  ERROR {endpoint}: {e}", file=sys.stderr)
                return None
            time.sleep(2 * intento)
        except Exception as e:
            if intento == REINTENTOS:
                print(f"  ERROR {endpoint}: {e}", file=sys.stderr)
                return None
            time.sleep(2 * intento)


def _fetch(endpoint, base):
    """GET JSON de un endpoint de POIs. Devuelve lista de registros o None."""
    data = _fetch_raw(endpoint, base)
    if data is None:
        return None
    return data if isinstance(data, list) else []


def _s(v):
    """String limpio o None si viene vacío/'0'/espacios."""
    if v is None:
        return None
    s = str(v).strip()
    return s if s and s != "0" else None


def _doc(rec, categoria, subcategoria, endpoint, now):
    try:
        lng, lat = float(rec["x"]), float(rec["y"])
    except (TypeError, ValueError, KeyError):
        return None
    fid = "gu:" + hashlib.sha1(
        f"{endpoint}|{rec.get('nombre')}|{rec.get('x')}|{rec.get('y')}".encode("utf-8")
    ).hexdigest()[:16]
    gm = _s(rec.get("google_map"))
    doc = {
        # placeId sintético: el índice único (placeId, categoria) es sparse
        # pero indexa cualquier doc que tenga alguno de los dos campos — sin
        # placeId propio todos colisionarían en {placeId:null}. El prefijo
        # "gu:" distingue el ID de la fuente de los place_id de Google.
        "placeId": fid,
        "nombre": _s(rec.get("nombre")),
        "categoria": categoria,
        "subcategoria": subcategoria,
        "categoriaGoogle": None,
        "score": None,
        "rating": None,
        "reviews": 0,
        "location": {"type": "Point", "coordinates": [lng, lat]},
        "h3": h3.latlng_to_cell(lat, lng, H3_RES),
        "direccion": _s(rec.get("direccion")),
        "telefono": None,
        "website": None,
        "tieneWebsite": False,
        "urlGoogle": gm if gm and gm.startswith("http") else None,
        "ciudad": CIUDAD,
        "investigacion_ID": None,
        "fuente": "guia_urbana",
        "fuenteId": fid,
        "activo": True,
        # crudos de la guía (útiles para filtrar/etiquetar)
        "guNivel": _s(rec.get("nivel")),
        "guSubSistema": _s(rec.get("sub_sistem")),
        "distrito": _s(rec.get("distrito")),
        "uv": _s(rec.get("uv")),
        "mz": _s(rec.get("mz")),
        "barrio": _s(rec.get("barrio")),
        "adm": _s(rec.get("adm")),
        "updatedAt": now,
    }
    for k in ("infraestru", "adm_infrae", "red_de_sal"):
        v = _s(rec.get(k))
        if v is not None:
            doc[k] = v
    return {"fid": fid, "doc": doc}


def _geometria_division(data):
    """Normaliza la respuesta de un endpoint de división administrativa.

    La guía sirve dos formas: un Feature suelto (distrito/N) o una lista con
    un FeatureCollection (areaUrbana/N, distritoLimite/X). Cuando la colección
    trae varias partes del mismo tipo (p.ej. 10 MultiLineString del límite
    conciliado con Cotoca) se fusionan en una sola geometría Multi*.

    Devuelve (geometry, props) o None.
    """
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        return None
    if data.get("type") == "Feature":
        feats = [data]
    elif data.get("type") == "FeatureCollection":
        feats = [f for f in data.get("features", []) if f.get("geometry")]
    else:
        return None
    if not feats:
        return None
    geoms = [f["geometry"] for f in feats]
    props = feats[0].get("properties") or {}
    tipos = {g["type"] for g in geoms}
    if len(geoms) == 1:
        return geoms[0], props
    if len(tipos) == 1:
        t = tipos.pop()
        if t in ("Polygon", "LineString"):
            t = "Multi" + t
            coords = [g["coordinates"] for g in geoms]
            return {"type": t, "coordinates": coords}, props
        if t in ("MultiPolygon", "MultiLineString", "MultiPoint"):
            coords = [c for g in geoms for c in g["coordinates"]]
            return {"type": t, "coordinates": coords}, props
    return {"type": "GeometryCollection", "geometries": geoms}, props


def _doc_division(capa, endpoint, key, nombre, orden, data, now):
    item = _geometria_division(data)
    if not item:
        return None
    geometry, props = item
    # la fuente trae geometrías con auto-intersecciones (dm16/dmi tenía un
    # salto espurio de ~3 km y un espolón ida-y-vuelta) que Mongo 2dsphere
    # rechaza con "Can't extract geo keys" — se repara con make_valid y se
    # descartan los fragmentos puntuales que pueda generar
    if shape is not None:
        g = shape(geometry)
        if not g.is_valid:
            g = make_valid(g)
        if g.geom_type == "GeometryCollection":
            partes = [p for p in g.geoms if "Polygon" in p.geom_type or "LineString" in p.geom_type]
            g = unary_union(partes) if len(partes) > 1 else (partes[0] if partes else g)
        geometry = mapping(g)
    tipo = "linea" if "LineString" in geometry["type"] else "polygon"
    return {
        "key": key,
        "capa": capa,
        "nombre": nombre,
        "orden": orden,
        "tipo": tipo,
        "geometry": geometry,
        "props": props,
        "endpoint": endpoint,
        "fuente": "guia_urbana",
        "activo": True,
        "updatedAt": now,
    }


def _sync_divisiones(args, dst_uri, now):
    """Modo --divisiones: capas administrativas (polígonos/líneas) → `divisiones`."""
    ops, previews, errores = [], [], []
    for capa, endpoint, key, nombre, orden in DIVISIONES:
        data = _fetch_raw(endpoint, args.base_api)
        if data is None:
            errores.append(endpoint)
            continue
        doc = _doc_division(capa, endpoint, key, nombre, orden, data, now)
        if not doc:
            print(f"  {capa}/{key}: sin geometría (endpoint vacío)")
            errores.append(endpoint)
            continue
        previews.append(doc)
        ops.append(UpdateOne(
            {"key": key},
            {"$set": doc, "$setOnInsert": {"createdAt": now}},
            upsert=True,
        ))
        print(f"  {capa}/{key}: {doc['geometry']['type']}")

    print(f"\ncapas: {len(ops)} | errores: {len(errores)}")
    for d in previews:
        print(f"  · {d['key']} | {d['nombre']} | {d['geometry']['type']}")
    if args.dry_run:
        print("dry-run: no se escribió nada.")
        return

    dst = MongoClient(dst_uri)[args.dst_db][args.dst_collection_div]
    dst.create_index([("key", 1)], unique=True)
    dst.create_index([("capa", 1)])
    dst.create_index([("geometry", GEOSPHERE)])
    r = dst.bulk_write(ops, ordered=False)
    print(f"divisiones.{args.dst_db}: upserted={r.upserted_count} modified={r.modified_count} matched={r.matched_count}")


def main():
    ap = argparse.ArgumentParser(description="Guía Urbana GAMSC → equipamientos (Contabo)")
    ap.add_argument("--base-api", default=BASE_API)
    ap.add_argument("--grupo", default=None, help="solo este grupo padre (ej. salud)")
    ap.add_argument("--dst-mongo-uri", default=None, help="default: CONTABO_URI de nodeLab/.env")
    ap.add_argument("--dst-db", default="test", help="BD destino (producción Contabo = 'test')")
    ap.add_argument("--dst-collection", default="equipamientos")
    ap.add_argument("--dst-collection-div", default="divisiones")
    ap.add_argument("--divisiones", action="store_true",
                    help="sincroniza capas de división administrativa (no POIs)")
    ap.add_argument("--guardar-json", default=None, help="directorio para volcar los JSON crudos")
    ap.add_argument("--dry-run", action="store_true", help="solo muestra qué escribiría")
    args = ap.parse_args()

    if args.guardar_json:
        os.makedirs(args.guardar_json, exist_ok=True)

    dst_uri = args.dst_mongo_uri or _contabo_uri_desde_env()
    if not dst_uri and not args.dry_run:
        print("ERROR: sin --dst-mongo-uri ni CONTABO_URI en nodeLab/.env", file=sys.stderr)
        sys.exit(1)

    now = datetime.now(timezone.utc)
    if args.divisiones:
        _sync_divisiones(args, dst_uri, now)
        return
    ops, previews, resumen, errores = [], [], {}, []
    for categoria, endpoint, subcategoria in ENDPOINTS:
        if args.grupo and categoria != args.grupo:
            continue
        data = _fetch(endpoint, args.base_api)
        if data is None:
            errores.append(endpoint)
            continue
        if args.guardar_json:
            with open(os.path.join(args.guardar_json, f"{categoria}__{subcategoria}.json"),
                      "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        n = 0
        for rec in data:
            item = _doc(rec, categoria, subcategoria, endpoint, now)
            if not item:
                continue
            n += 1
            previews.append(item["doc"])
            ops.append(UpdateOne(
                {"fuente": "guia_urbana", "fuenteId": item["fid"]},
                {"$set": item["doc"], "$setOnInsert": {"createdAt": now}},
                upsert=True,
            ))
        resumen[f"{categoria}/{subcategoria}"] = n
        print(f"  {categoria}/{subcategoria}: {n}")

    total = sum(resumen.values())
    print(f"\nendpoints: {len(resumen)} | registros: {total} | errores: {len(errores)}")
    for d in previews[:5]:
        print(f"  · {d['nombre']} | {d['categoria']}/{d['subcategoria']} | {d['direccion']} | h3={d['h3']}")
    if args.dry_run:
        print("dry-run: no se escribió nada.")
        return

    dst = MongoClient(dst_uri)[args.dst_db][args.dst_collection]
    dst.create_index([("fuenteId", 1)], unique=True, sparse=True)
    dst.create_index([("subcategoria", 1)])
    dst.create_index([("fuente", 1)])
    r = dst.bulk_write(ops, ordered=False)
    print(f"equipamientos.{args.dst_db}: upserted={r.upserted_count} modified={r.modified_count} matched={r.matched_count}")
    por_cat = dst.aggregate([
        {"$match": {"fuente": "guia_urbana"}},
        {"$group": {"_id": "$categoria", "n": {"$sum": 1}}},
        {"$sort": {"n": -1}},
    ])
    for d in por_cat:
        print(f"  {d['_id']}: {d['n']}")


if __name__ == "__main__":
    main()
