#!/bin/sh
# Open the debox notebook for a tenant, with this folder as the debox home.
# Run it from your work folder (not from inside the debox source tree):
#   /path/to/debox/run.sh TENANT
# TENANT may be left out when exactly one tenant exists (or DEBOX_TENANT is set).
# Temp files go to the tenant's temp/ folder.
set -e
DEBOX_SRC=$(cd "$(dirname "$0")" && pwd)
DEBOX_HOME=$(pwd)
export DEBOX_HOME
# debox resolves the tenant (and prints the fix when it cannot)
DEBOX_TENANT=$(uv run --project "$DEBOX_SRC" debox _tenant ${1:+"$1"})
TMPDIR="$DEBOX_HOME/tenants/$DEBOX_TENANT/temp"
TMP="$TMPDIR"
TEMP="$TMPDIR"
export DEBOX_TENANT TMPDIR TMP TEMP
mkdir -p "$TMPDIR"
exec uv run --project "$DEBOX_SRC" --extra main --extra notebook debox notebook start --wait
