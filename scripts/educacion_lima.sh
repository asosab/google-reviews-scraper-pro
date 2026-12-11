#!/bin/bash
# educacion_lima.sh — orquestador autónomo de la investigación "Educación Lima"
# (guarderías/nidos/cuidado infantil, colegios/escuelas, universidades/institutos)
# y su sync a la colección `equipamientos` de Contabo (menú 🏙️ de statetty.com).
#
# Uso (siempre dentro de WSL, cwd = googleReviews/):
#   ./scripts/educacion_lima.sh daemon   lanza el orquestador en segundo plano
#   ./scripts/educacion_lima.sh run      orquestador en primer plano
#   ./scripts/educacion_lima.sh status   estado: fase, avance F1, conteos, sync
#   ./scripts/educacion_lima.sh stop     detiene SOLO el orquestador
#
# Retomar tras reinicio de la laptop: abrir WSL y correr de nuevo
#   ./scripts/educacion_lima.sh daemon
# El script es idempotente — detecta la fase en que quedó
# (esperando | f1 | sync | completo) y continúa ahí; F1 reanuda por
# checkpoint cells.jsonl. Si el service murió con otra investigación a
# medias, la relanza primero (service.sh restart) y espera su turno:
# nunca corre dos scrapings a la vez (Google limita por IP).
#
# Para pausar TODO (orquestador + scraping): ./scripts/educacion_lima.sh stop
# y además ./service.sh stop

cd "$(dirname "$0")/.." || exit 1
APP="$PWD"
RUN="$APP/.run"
mkdir -p "$RUN"

NOMBRE="Educación Lima"
SLUG="educacion_lima"
RASTER="$APP/scripts/raster/$SLUG"
KEYWORDS="guardería,nido,cuna jardín,wawa wasi,centro infantil,colegio,escuela,institución educativa,universidad,instituto superior"
POLIGONO="-11.72,-77.14;-11.88,-77.04;-11.98,-76.77;-12.16,-76.72;-12.38,-76.82;-12.42,-76.95;-12.3,-77.02;-12.05,-77.14;-11.95,-77.17;-11.72,-77.14"
ZOOM=15
ZMAX=17
MONGO_LOCAL='mongodb://admin:admin@127.0.0.1:27017/?authSource=admin'

STATE_FILE="$RUN/educacion_lima.state"
HIST="$RUN/educacion_lima.hist"
PIDF="$RUN/educacion_lima.pid"
INTENTOS_F="$RUN/educacion_lima.intentos"

# categoria~keywords~inc(hay)~exc(hay)~exc2(solo catGoogle)
# El nombre domina: inc rescata por nombre lo que Google tageó genérico;
# exc(hay) expulsa ruido inequívoco (canina, hotel, paradero...) y redirige
# entre categorías; exc2 excluye academias SOLO por tipo Google — así un
# "Colegio de las Artes" sobrevive pero una "Escuela de música" no entra.
SYNCS=(
  "guarderia~guardería,nido,cuna jardín,wawa wasi,centro infantil,guarderia~guarder|nido|jardín|preescolar|head start|sala infantil|grupo de juego|niñero|hogar de niños|cuna|kinder|infantil|wawa|wasi|inicial|estimulación~canin|\bk9\b|gatos|perrera|mascotas|veterinari|adiestrador|criador|hospedaje|hotel|hostal|jardinero|psicólog|pediatr|médic|salud|hospital|clínica|tienda|bebés|audiológ|neurólog|dentista|fiestas|parque infantil|universit|facultad|instituto|colegio|escuela|liceo|secundaria|primaria|paradero|parada|estación|terminal|restaurante|cafetería~música|danza|\bartes?\b|deportiv|idiomas|vuelo|conducción"
  "escuela~colegio,escuela,institución educativa~colegio|escuela|institución educativa|centro educativo|centro escolar|educación|instituto de secundaria|k-12|liceo|primaria|secundaria|montessori|\biep\b|i\.e\.~universit|facultad|posgrado|conservatorio|preescolar|jardín|guarder|\bnido|canin|\bk9\b|niñero|head start|ocio infantil|hotel|hostal|hospedaje|restaurante|cafetería|tienda|iglesia|biblioteca|psicólog|médic|salud|hospital|clínica|farmacia|gimnasio|museo|banco|bebés|fiestas|parque infantil|instituto(?! de secundaria)|consejería|ministerio|gobierno|paradero|parada|estación|terminal|escuela de (idiomas|inglés|música|danza|baile|cocina|natación|vuelo|conducción|manejo|belleza|estética|taekwondo|bartender|hostelería|masajist|enfermería|arte)~idiomas|inglés|alemán|chino|lenguas|\bartes?\b|música|danza|baile|cocina|natación|taekwondo|deportiv|marciales|vuelo|hostelería|bartender|conducción|manejo|belleza|estética|masajista|enfermería|refuerzo|exámenes"
  "universidad~universidad,instituto superior,instituto,facultad~universit|facultad|posgrado|conservatorio|instituto|escuela de negocios|escuela de estudios superiores|escuela de arquitectura|escuela de ingenier|escuela de derecho|escuela de medicina|escuela de enfermería~instituto de secundaria|instituto para niños|instituto de lenguas|instituto de belleza|residencia|biblioteca|hotel|hostal|hospedaje|canin|\bk9\b|gatos|mascotas|restaurante|cafetería|iglesia|banco|gimnasio|museo|guarder|\bnido|jardín|preescolar|niñero|\binfantil|paradero|parada|estación|terminal|colegio|centro comercial~idiomas|lenguas|\bartes?\b|música|danza|belleza|estética|conducción|manejo"
)

log()      { local m; m="$(date -Iseconds) $*"; echo "$m" >> "$HIST"; [ -t 1 ] && echo "$m"; }
estado()   { cat "$STATE_FILE" 2>/dev/null || echo esperando; }
set_estado() { echo "$1" > "$STATE_FILE"; log "estado → $1"; }
service_vivo() { [ -f googleReviews.pid ] && kill -0 "$(cat googleReviews.pid)" 2>/dev/null; }

inv_id() {
  "$APP/.venv/bin/python" - "$NOMBRE" "$MONGO_LOCAL" <<'PY'
import sys
from pymongo import MongoClient
d = MongoClient(sys.argv[2])["google_reviews"]
doc = d["negocios_investigacion"].find_one({"nombre": sys.argv[1]})
print(doc["_id"] if doc else "")
PY
}

lanzar_investigacion() {
  local id; id=$(inv_id)
  if [ -n "$id" ]; then
    ./service.sh investigacion --id "$id" \
      --keywords "$KEYWORDS" --poligono "$POLIGONO" \
      --mongo-collection "$SLUG" --zoom "$ZOOM" --zoom-max "$ZMAX" --fases 16
  else
    ./service.sh investigacion --nombre "$NOMBRE" \
      --keywords "$KEYWORDS" --poligono "$POLIGONO" \
      --mongo-collection "$SLUG" --zoom "$ZOOM" --zoom-max "$ZMAX" --fases 16
  fi
}

# ¿el comando que dejó el service era una investigación con F1 incompleta?
f1_ajena_pendiente() {
  grep -q 'investigar.py' googleReviews.cmd 2>/dev/null || return 1
  grep -q "$SLUG" googleReviews.cmd && return 1        # la nuestra no es "ajena"
  local rd
  rd=$(sed -n 's/.*--mongo-collection \([^ ]*\).*/\1/p' googleReviews.cmd 2>/dev/null)
  [ -n "$rd" ] && [ ! -f "scripts/raster/$rd/report.json" ]
}

run() {
  log "orquestador iniciado (pid $$)"
  while true; do
    case "$(estado)" in
      esperando)
        if service_vivo; then sleep 60; continue; fi
        if f1_ajena_pendiente; then
          log "service libre pero quedó una F1 ajena incompleta: relanzando (restart)"
          ./service.sh restart >> "$HIST" 2>&1
          sleep 15; continue
        fi
        log "turno libre: lanzando investigación '$NOMBRE'"
        lanzar_investigacion >> "$HIST" 2>&1
        sleep 15
        if service_vivo; then set_estado f1; else
          log "no arrancó la investigación; reintento en 5 min"; sleep 300
        fi
        ;;
      f1)
        if service_vivo; then sleep 60; continue; fi
        if [ -f "$RASTER/report.json" ]; then set_estado sync; continue; fi
        local n=$(( $(cat "$INTENTOS_F" 2>/dev/null || echo 0) + 1 ))
        echo "$n" > "$INTENTOS_F"
        if [ "$n" -gt 20 ]; then set_estado error; continue; fi
        log "F1 incompleta y sin proceso: relanzando desde checkpoint (intento $n)"
        lanzar_investigacion >> "$HIST" 2>&1
        sleep 15
        ;;
      sync)
        local ok=1
        for spec in "${SYNCS[@]}"; do
          local cat kws inc exc exc2
          IFS='~' read -r cat kws inc exc exc2 <<< "$spec"
          [ -f "$RUN/edu_sync_$cat.done" ] && continue
          log "sync equipamientos → categoria=$cat"
          if "$APP/.venv/bin/python" scripts/equipamientos_sync.py \
              --investigacion "$NOMBRE" --categoria "$cat" \
              --toda-bbox --cat-google-inc "$inc" \
              --cat-google-exc "$exc" --cat-google-exc2 "$exc2" \
              --podar --ciudad Lima >> "$HIST" 2>&1; then
            touch "$RUN/edu_sync_$cat.done"
          else
            ok=0
          fi
        done
        if [ "$ok" = 1 ]; then set_estado completo; else
          log "sync con errores; reintento en 5 min"; sleep 300
        fi
        ;;
      completo)
        log "pipeline terminado."
        exit 0
        ;;
      error)
        log "estado error: demasiados relanzamientos de F1; revisar $HIST"
        exit 1
        ;;
      *)
        log "estado desconocido '$(estado)' → esperando"
        set_estado esperando
        ;;
    esac
  done
}

status() {
  echo "── Educación Lima ─────────────────────────────────────────"
  echo "estado pipeline : $(estado)"
  if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
    echo "orquestador     : vivo (pid $(cat "$PIDF"))"
  else
    echo "orquestador     : detenido"
  fi
  ./service.sh status | sed 's/^\(.\{140\}\).*/\1…/; s/^/service         : /'
  if [ -f "$RASTER/cells.jsonl" ]; then
    echo "celdas F1       : $(wc -l < "$RASTER/cells.jsonl") procesadas"
    tail -1 "$RASTER/cells.jsonl" | sed 's/^/última celda    : /'
  else
    echo "celdas F1       : (aún no arranca)"
  fi
  for spec in "${SYNCS[@]}"; do
    local cat="${spec%%~*}"
    [ -f "$RUN/edu_sync_$cat.done" ] && echo "sync $cat      : hecho"
  done
  mongosh "$MONGO_LOCAL" --quiet --eval '
    const d = db.getSiblingDB("google_reviews");
    const inv = d.negocios_investigacion.findOne({nombre: "'"$NOMBRE"'"});
    if (inv) print("investigación   :", inv._id,
      "| negocios:", inv.registros_negocios,
      "| búsquedas:", inv.busquedas_realizadas,
      "| cola:", inv.celdas_en_cola);
    else print("investigación   : (aún no creada)");
  ' 2>/dev/null
  local uri
  uri=$(grep 'CONTABO_URI=' "$APP/../nodeLab/.env" 2>/dev/null | grep -v '^[[:space:]]*#' \
        | tail -1 | sed 's/.*CONTABO_URI=//' | tr -d '"' | tr -d "'" | tr -d ' \r')
  if [ -n "$uri" ]; then
    mongosh "$uri" --quiet --eval '
      const d = db.getSiblingDB("test");
      ["guarderia","escuela","universidad"].forEach(c =>
        print("equipamientos " + c + ":", d.equipamientos.countDocuments({categoria: c})));
    ' 2>/dev/null
  fi
  echo "── últimos eventos ────────────────────────────────────────"
  tail -6 "$HIST" 2>/dev/null
}

case "${1:-status}" in
  daemon)
    if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
      echo "orquestador ya vivo (pid $(cat "$PIDF"))"; exit 0
    fi
    setsid nohup "$0" run >> "$HIST" 2>&1 &
    echo $! > "$PIDF"
    sleep 1
    echo "orquestador lanzado (pid $(cat "$PIDF")). Estado: $0 status"
    ;;
  run)    run ;;
  status) status ;;
  stop)
    if [ -f "$PIDF" ]; then
      kill -- -"$(cat "$PIDF")" 2>/dev/null || kill "$(cat "$PIDF")" 2>/dev/null
      rm -f "$PIDF"; echo "orquestador detenido (la F1 del service sigue; para ella: ./service.sh stop)"
    else echo "orquestador no está corriendo"; fi
    ;;
  *) sed -n '2,22p' "$0" ;;
esac
