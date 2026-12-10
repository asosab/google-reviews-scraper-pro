#!/bin/bash
# push usando Git Credential Manager de Windows como helper (una sola vez)
# uso: _push_wincred.sh [dir-del-repo] [args extra de git push]
if [ -n "$1" ] && [ -d "$1" ]; then cd "$1"; shift; else cd "$(dirname "$0")/.."; fi || exit 1
export GIT_TERMINAL_PROMPT=0
GCM='/mnt/c/Program Files/Git/mingw64/bin/git-credential-manager.exe'
git -c "credential.helper=!\"$GCM\"" push "$@"
