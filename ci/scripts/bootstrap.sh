#!/usr/bin/env bash
# Prepare a Python environment for ai-test-agent on CI runners - GitHub-hosted, Azure-hosted or
# locked-down self-hosted Linux machines (no pip, private package index, no internet for browsers).
#
# Environment (all optional):
#   ATA_PYTHON              python executable (default python3)
#   ATA_PIP_INDEX_URL       private index, e.g. https://user:token@artifactory.example.com/api/pypi/pypi/simple
#   ATA_PIP_EXTRA_INDEX_URL additional index
#   ATA_WHEELHOUSE          folder with pre-downloaded wheels (fully offline install)
#   ATA_BROWSER_CHANNEL     chrome | msedge -> use the installed browser, skip 'playwright install'
#   ATA_BROWSER_EXECUTABLE  path to a browser binary -> skip 'playwright install'
#   ATA_INSTALL_BROWSERS    false to never download browsers
#   ATA_INSTALL_DEPS        false to skip OS packages (playwright install --with-deps needs sudo)
#   ATA_VENV                virtualenv location (default <agent>/.ata-venv)
set -euo pipefail

# Azure Pipelines passes an undefined variable mapped in 'env:' as the literal text '$(NAME)' - treat it as unset.
for var in ATA_PIP_INDEX_URL ATA_PIP_EXTRA_INDEX_URL ATA_WHEELHOUSE ATA_PYTHON ATA_VENV ATA_BROWSER_CHANNEL ATA_BROWSER_EXECUTABLE; do
  case "${!var:-}" in '$('*')') unset "$var" ;; esac
done

AGENT_DIR="${ATA_AGENT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
PY="${ATA_PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
echo "ai-test-agent bootstrap: agent=$AGENT_DIR python=$($PY --version 2>&1)"

INDEX_ARGS=()
if [ -n "${ATA_WHEELHOUSE:-}" ]; then
  INDEX_ARGS=(--no-index --find-links "$ATA_WHEELHOUSE")
else
  [ -n "${ATA_PIP_INDEX_URL:-}" ] && INDEX_ARGS+=(--index-url "$ATA_PIP_INDEX_URL")
  [ -n "${ATA_PIP_EXTRA_INDEX_URL:-}" ] && INDEX_ARGS+=(--extra-index-url "$ATA_PIP_EXTRA_INDEX_URL")
fi

# 1. pip (some self-hosted images ship python3 without pip or ensurepip)
if ! "$PY" -m pip --version >/dev/null 2>&1; then
  echo "pip is missing - bootstrapping it"
  if ! "$PY" -m ensurepip --upgrade >/dev/null 2>&1; then
    curl -fsSL https://bootstrap.pypa.io/get-pip.py -o /tmp/ata-get-pip.py
    "$PY" /tmp/ata-get-pip.py --user --break-system-packages ${INDEX_ARGS[@]+"${INDEX_ARGS[@]}"}
    export PATH="$HOME/.local/bin:$PATH"
  fi
fi

# 2. isolated virtualenv when possible, otherwise a --user install that respects PEP 668
VENV="${ATA_VENV:-$AGENT_DIR/.ata-venv}"
PIP_FLAGS=()
RUN_PY=""
if "$PY" -m venv "$VENV" >/dev/null 2>&1; then
  for candidate in "$VENV/bin/python" "$VENV/Scripts/python.exe"; do
    if [ -x "$candidate" ] && "$candidate" -m pip --version >/dev/null 2>&1; then RUN_PY="$candidate"; break; fi
  done
fi
if [ -z "$RUN_PY" ]; then
  echo "virtualenv unavailable - installing with --user"
  RUN_PY="$PY"
  PIP_FLAGS=(--user)
  if "$PY" -m pip install --help 2>/dev/null | grep -q -- '--break-system-packages'; then
    PIP_FLAGS+=(--break-system-packages)
  fi
fi
"$RUN_PY" -m pip install --disable-pip-version-check -q ${PIP_FLAGS[@]+"${PIP_FLAGS[@]}"} ${INDEX_ARGS[@]+"${INDEX_ARGS[@]}"} \
  -r "$AGENT_DIR/requirements.txt"

# 3. browser: prefer an installed one (no download), otherwise Playwright's Chromium build
if [ -n "${ATA_BROWSER_CHANNEL:-}" ] || [ -n "${ATA_BROWSER_EXECUTABLE:-}" ]; then
  echo "Using installed browser ${ATA_BROWSER_CHANNEL:-$ATA_BROWSER_EXECUTABLE} - skipping 'playwright install'"
elif [ "${ATA_INSTALL_BROWSERS:-auto}" != "false" ]; then
  if [ "${ATA_INSTALL_DEPS:-true}" = "false" ]; then
    "$RUN_PY" -m playwright install chromium
  else
    "$RUN_PY" -m playwright install --with-deps chromium
  fi
fi

# 4. expose the interpreter and import path to later CI steps
if [ -n "${GITHUB_ENV:-}" ]; then
  { echo "ATA_PY=$RUN_PY"; echo "PYTHONPATH=$AGENT_DIR${PYTHONPATH:+:$PYTHONPATH}"; } >> "$GITHUB_ENV"
fi
if [ -n "${TF_BUILD:-}" ]; then
  echo "##vso[task.setvariable variable=ATA_PY]$RUN_PY"
  echo "##vso[task.setvariable variable=PYTHONPATH]$AGENT_DIR${PYTHONPATH:+:$PYTHONPATH}"
fi
PYTHONPATH="$AGENT_DIR${PYTHONPATH:+:$PYTHONPATH}" "$RUN_PY" -m ai_test_agent --version
