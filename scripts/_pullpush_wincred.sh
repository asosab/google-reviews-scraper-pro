#!/bin/bash
# pull --rebase --autostash + push usando Git Credential Manager de Windows
# uso: _pullpush_wincred.sh <dir-del-repo>
cd "$1" || exit 1
export GIT_TERMINAL_PROMPT=0
GCM='/mnt/c/Program Files/Git/mingw64/bin/git-credential-manager.exe'
HELPER="credential.helper=!\"$GCM\""
git -c "$HELPER" pull --rebase --autostash && git -c "$HELPER" push
