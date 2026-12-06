#!/bin/sh
# The packages an extension repository's admission admits, one directory per
# line relative to ROOT: the repository itself when its root holds a
# pyproject.toml, and each packages/<name>/ that holds one.
#   tools/pipeline/extension-packages.sh ROOT
# The one declaration of that list: the admission's matrix reads it through
# the extension-packages action, and the host's check of an extension pull
# request checks every package it names (check-extensions.sh), so the proof
# an admission stands on covers everything it admits (docs/Plugins.md, Cordon
# admission).
set -eu

[ "$#" -eq 1 ] || { echo "usage: $0 ROOT" >&2; exit 2; }
cd -- "$1"
LC_ALL=C
export LC_ALL
if [ -f pyproject.toml ]; then echo .; fi
for project in packages/*/pyproject.toml; do
  if [ -f "$project" ]; then dirname -- "$project"; fi
done
