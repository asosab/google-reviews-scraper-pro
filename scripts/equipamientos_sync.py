#!/usr/bin/env python3
"""equipamientos_sync.py — vuelca negocios de una investigación a la colección
`equipamientos` (Contabo) para servirlos en el mapa de statetty.com.

Por cada negocio de la investigación guarda:
  nombre, categoria (slug del equipamiento), categoriaGoogle (la que da Maps),
  score (media ponderada bayesiana de estrellas: WR=(v·R+m·C)/(v+m), m=25,
  C=media del lote), rating/reviews crudos, location GeoJSON, h3 res 8,
  direccion, telefono, website, urlGoogle, ciudad, investigacion_ID.

Dedup por (placeId, categoria): un mismo local puede estar en varias
categorías sin pisarse.

Uso:
  .venv/bin/python scripts/equipamientos_sync.py \
      --investigacion "Aparcamientos SCZ" --categoria aparcamiento \
      --ciudad "Santa Cruz de la Sierra"

El URI de destino por defecto se lee de CONTABO_URI en ../../nodeLab/.env
(se puede sobreescribir con --dst-mongo-uri).
"""
import argparse
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone

import h3
from bson import ObjectId
from pymongo import MongoClient, UpdateOne, GEOSPHERE

DEFAULT_SRC_URI = "mongodb://admin:admin@127.0.0.1:27017/?authSource=admin"
M_PRIOR = 25          # peso del prior en la media ponderada
C_FALLBACK = 3.8      # media por defecto si el lote no tiene ratings
H3_RES = 8            # misma resolución que gridCell (permite cruzar ruido/clima)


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


def _norm(s):
    """minúsculas + sin tildes, igual que _norm de equipamientoTaxonomia.js."""
    s = (s or "").lower()
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").strip()


def _cargar_catalogo(db):
    """Lee `equipamiento_categorias` (catálogo canónico, editable en caliente)
    y lo prepara para canonizar: aliases exactos/bucket + patrones por orden.
    Misma precedencia que equipamientoTaxonomia.js:
    alias exacto → patronNombre → patronGoogle → alias bucket → otro."""
    exacto, bucket, patrones = {}, {}, []
    for d in db["equipamiento_categorias"].find({"activo": {"$ne": False}}):
        for a in d.get("aliases") or []:
            if not a or not a.get("fuente"):
                continue
            key = (a["fuente"], a.get("categoria") or "")
            if a.get("subcategoria"):
                exacto[(*key, a["subcategoria"])] = d
            else:
                bucket.setdefault(key, d)
        for campo in ("patronNombre", "patronGoogle"):
            p = d.get(campo)
            if p:
                try:
                    patrones.append((campo, re.compile(p, re.I), d, d.get("orden", 100)))
                except re.error:
                    print(f"  [warn] patrón inválido {d.get('grupo')}/{d.get('sub')}")
    patrones.sort(key=lambda x: x[3])
    return exacto, bucket, patrones


def _canonizar(doc, reglas):
    """doc con fuente/categoria/subcategoria/categoriaGoogle/nombre
    → (grupo, sub, via)."""
    exacto, bucket, patrones = reglas
    f, c, s = doc.get("fuente") or "", doc.get("categoria") or "", doc.get("subcategoria") or ""
    if s and (f, c, s) in exacto:
        d = exacto[(f, c, s)]
        return d["grupo"], d["sub"], "alias"
    nombre = _norm(doc.get("nombre"))
    if nombre:
        for campo, re_p, d, _o in patrones:
            if campo == "patronNombre" and re_p.search(nombre):
                return d["grupo"], d["sub"], "patronNombre"
    catg = _norm(doc.get("categoriaGoogle"))
    if catg:
        for campo, re_p, d, _o in patrones:
            if campo == "patronGoogle" and re_p.search(catg):
                return d["grupo"], d["sub"], "patronGoogle"
    if (f, c) in bucket:
        d = bucket[(f, c)]
        return d["grupo"], d["sub"], "bucket"
    return "otro", "otro", "ninguna"


def _resolver_investigacion(col, ref):
    """Acepta ObjectId o nombre exacto."""
    try:
        return col.find_one({"_id": ObjectId(ref)})
    except Exception:
        pass
    return col.find_one({"nombre": ref}) or col.find_one({"nombre": {"$regex": f"^{ref}$", "$options": "i"}})


def main():
    ap = argparse.ArgumentParser(description="Sync negocios → equipamientos (Contabo)")
    ap.add_argument("--investigacion", required=True, help="ObjectId o nombre de la investigación")
    ap.add_argument("--categoria", required=True, help="slug del equipamiento: aparcamiento, escuela, farmacia…")
    ap.add_argument("--ciudad", default="Santa Cruz de la Sierra")
    ap.add_argument("--src-mongo-uri", default=DEFAULT_SRC_URI)
    ap.add_argument("--src-db", default="google_reviews")
    ap.add_argument("--src-collection", default="negocios")
    ap.add_argument("--dst-mongo-uri", default=None, help="default: CONTABO_URI de nodeLab/.env")
    ap.add_argument("--dst-db", default="test", help="BD destino (producción Contabo = 'test')")
    ap.add_argument("--dst-collection", default="equipamientos")
    ap.add_argument("--found-keyword", default=None,
                    help="keywords (coma): además de los negocios tageados a la investigación, "
                         "incluye los que tengan found_keyword en la lista (aunque los haya "
                         "descubierto otra investigación; investigacion_ID es $setOnInsert)")
    ap.add_argument("--bbox", default=None,
                    help="'s,w,n,e' para acotar el barrido (default: bbox del criterio de la "
                         "investigación; solo aplica con --found-keyword)")
    ap.add_argument("--cat-google-inc", default=None,
                    help="regex (i) sobre 'category + nombre' del negocio: solo entran los que "
                         "matchean (la categoría Google es el tipo real; el nombre rescata los "
                         "mal tageados, p.ej. cat 'Institución educativa' llamada 'Guardería X')")
    ap.add_argument("--cat-google-exc", default=None,
                    help="regex (i) sobre 'category + nombre': excluye los que matchean "
                         "(p.ej. 'canina|gatos|mascotas' para quitar guarderías de perros)")
    ap.add_argument("--cat-google-exc2", default=None,
                    help="regex (i) SOLO sobre category: para términos que excluyen como "
                         "tipo Google pero no como nombre propio (p.ej. 'Escuela de música' "
                         "sí, 'Colegio Música Andina' no)")
    ap.add_argument("--podar", action="store_true",
                    help="tras el upsert, borra de (categoria, ciudad, fuente google_maps) los "
                         "placeId no escritos esta vez — limpia clasificaciones viejas")
    ap.add_argument("--toda-bbox", action="store_true",
                    help="pool = TODOS los negocios del bbox (ignora investigacion_ID y "
                         "found_keyword): la clasificación la hacen solo los filtros "
                         "cat-google. Necesario porque found_keyword se reescribe con el "
                         "último keyword que encontró el lugar y los colegios quedan "
                         "tageados 'universidad'/'instituto'")
    ap.add_argument("--dry-run", action="store_true", help="solo muestra qué escribiría")
    args = ap.parse_args()

    src = MongoClient(args.src_mongo_uri)[args.src_db]
    inv = _resolver_investigacion(src["negocios_investigacion"], args.investigacion)
    if not inv:
        print(f"ERROR: no se encontró la investigación '{args.investigacion}'", file=sys.stderr)
        sys.exit(1)
    print(f"investigación: {inv.get('nombre')} ({inv['_id']})")

    q = {"lat": {"$ne": None}, "lng": {"$ne": None},
         "$or": [{"investigacion_ID": inv["_id"]}]}
    if args.found_keyword or args.toda_bbox:
        kws = [k.strip() for k in (args.found_keyword or "").split(",") if k.strip()]
        if kws:
            q["$or"].append({"found_keyword": {"$in": kws}})
        bb = args.bbox or (inv.get("criterio") or {}).get("bbox")
        if bb:
            s, w, n, e = ([float(x) for x in bb.split(",")] if isinstance(bb, str)
                          else [float(x) for x in bb])
            q["lat"].update({"$gte": s, "$lte": n})
            q["lng"].update({"$gte": w, "$lte": e})
            print(f"barrido acotado a bbox s={s} w={w} n={n} e={e}")
        if args.toda_bbox:
            del q["$or"]
            print("modo toda-bbox: pool = todos los negocios del bbox")
    cursor = src[args.src_collection].find(q)
    negocios = list(cursor)
    if not negocios:
        print("ERROR: la investigación no tiene negocios con coordenadas", file=sys.stderr)
        sys.exit(1)

    # prior C = media de ratings del lote (solo los que tienen rating)
    ratings = [float(n["rating"]) for n in negocios
               if n.get("rating") is not None and float(n.get("rating") or 0) > 0]
    C = sum(ratings) / len(ratings) if ratings else C_FALLBACK

    dst_uri = args.dst_mongo_uri or _contabo_uri_desde_env()
    if not dst_uri:
        print("ERROR: sin --dst-mongo-uri ni CONTABO_URI en nodeLab/.env", file=sys.stderr)
        sys.exit(1)
    dst_db = MongoClient(dst_uri)[args.dst_db]
    reglas = _cargar_catalogo(dst_db)

    cat = args.categoria.strip().lower()
    inc_re = re.compile(args.cat_google_inc, re.I) if args.cat_google_inc else None
    exc_re = re.compile(args.cat_google_exc, re.I) if args.cat_google_exc else None
    exc2_re = re.compile(args.cat_google_exc2, re.I) if args.cat_google_exc2 else None
    now = datetime.now(timezone.utc)
    ops, sin_pid, previews, pids_ok = [], 0, [], set()
    exc_skip = inc_skip = nulos = 0
    for n in negocios:
        pid = n.get("place_id")
        if not pid:
            sin_pid += 1
            continue
        catg = n.get("category") or ""
        hay = f"{catg} {n.get('name') or ''}"
        if exc_re and exc_re.search(hay):
            exc_skip += 1
            continue
        if exc2_re and catg and exc2_re.search(catg):
            exc_skip += 1
            continue
        if inc_re and not inc_re.search(hay):
            inc_skip += 1
            continue
        if not catg:
            nulos += 1
        try:
            lat, lng = float(n["lat"]), float(n["lng"])
        except (TypeError, ValueError):
            continue
        rating = n.get("rating")
        rating = float(rating) if rating is not None else None
        v = int(n.get("review_count") or 0)
        score = round((v * rating + M_PRIOR * C) / (v + M_PRIOR), 3) if rating else None
        doc = {
            "placeId": pid,
            "nombre": n.get("name"),
            "categoria": cat,
            "categoriaGoogle": n.get("category"),
            "score": score,
            "rating": rating,
            "reviews": v,
            "location": {"type": "Point", "coordinates": [lng, lat]},
            "h3": h3.latlng_to_cell(lat, lng, H3_RES),
            "direccion": n.get("address"),
            "telefono": n.get("phone"),
            "website": n.get("website"),
            "tieneWebsite": bool(n.get("has_website") or n.get("website")),
            "urlGoogle": n.get("url"),
            "ciudad": args.ciudad,
            "investigacion_ID": str(inv["_id"]),
            "fuente": "google_maps",
            "activo": True,
            "updatedAt": now,
        }
        g, s, via = _canonizar(doc, reglas)
        doc["categoriaCanon"], doc["subcategoriaCanon"] = g, s
        if via == "ninguna":
            print(f"  [canon sin mapeo] {doc['categoriaGoogle'] or '-'} | {doc['nombre']}"
                  f"  → registrar alias/patrón en equipamiento_categorias")
        previews.append(doc)
        pids_ok.add(pid)
        ops.append(UpdateOne(
            {"placeId": pid, "categoria": cat},
            {"$set": doc, "$setOnInsert": {"createdAt": now}},
            upsert=True,
        ))

    print(f"negocios leídos: {len(negocios)} | con place_id: {len(ops)} | sin place_id: {sin_pid}")
    if inc_re or exc_re:
        print(f"filtro categoriaGoogle: exc={exc_skip} descartados, inc={inc_skip} fuera "
              f"| category null admitidos por nombre: {nulos}")
    print(f"prior C={C:.3f} (de {len(ratings)} ratings) | m={M_PRIOR} | h3 res {H3_RES}")
    for d in previews[:5]:
        print(f"  · {d['nombre']} | {d['categoriaGoogle']} | rating={d['rating']} n={d['reviews']} score={d['score']} h3={d['h3']}")
    if args.dry_run:
        print("dry-run: no se escribió nada.")
        return

    dst = dst_db[args.dst_collection]
    dst.create_index([("placeId", 1), ("categoria", 1)], unique=True, sparse=True)
    dst.create_index([("categoria", 1)])
    dst.create_index([("h3", 1)])
    dst.create_index([("ciudad", 1)])
    dst.create_index([("location", GEOSPHERE)])
    r = dst.bulk_write(ops, ordered=False)
    print(f"equipamientos.{args.dst_db}: upserted={r.upserted_count} modified={r.modified_count} matched={r.matched_count}")
    if args.podar:
        r2 = dst.delete_many({
            "categoria": cat, "ciudad": args.ciudad, "fuente": "google_maps",
            "placeId": {"$nin": list(pids_ok)},
        })
        print(f"poda: {r2.deleted_count} docs '{cat}'/{args.ciudad} fuera del lote eliminados")
    total = dst.count_documents({"categoria": cat})
    print(f"total '{cat}' en colección: {total}")


if __name__ == "__main__":
    main()
