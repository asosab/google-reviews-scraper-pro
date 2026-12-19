#!/bin/bash
# pull --rebase --autostash + push usando Git Credential Manager de Windows
# uso: _pullpush_wincred.sh <dir-del-repo>
# fix 2026-12-11: la ruta del GCM tiene espacios ("C:/Program Files") y git
# la ejecuta via shell como comando ! — se partia en "C:/Program". Solucion:
# shim sin espacios en la ruta que envuelve la llamada correctamente citada.
cd "$1" || exit 1
export GIT_TERMINAL_PROMPT=0
SHIM="$(dirname "$(readlink -f "$0")")/_gcm_wincred_shim.sh"
if [ ! -x "$SHIM" ]; then
  cat > "$SHIM" <<"EOS"
#!/bin/bash
exec "/mnt/c/Program Files/Git/mingw64/bin/git-credential-manager.exe" "$@"
EOS
  chmod +x "$SHIM"
fi
HELPER="credential.helper=!$SHIM"
git -c "$HELPER" pull --rebase --autostash && git -c "$HELPER" push
