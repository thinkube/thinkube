#!/bin/bash
# Installs the release of the platform's venvs on this node, in the node's
# venvs folder (/var/lib/jupyterhub-venvs, mounted at VENVS_BASE).
#
# Run by the init container of every notebook server, and by the JupyterHub
# deploy as a Job on every node, so that work which uses a venv without a
# notebook server (Forge's trainings) finds the release the platform deploys.
#
# Environment:
#   VENVS_VERSION  the release of thinkube/thinkube-venvs, such as v0.1.2
#   GPU_VENVS      the venvs that need a GPU, separated by spaces
#   NODE_HAS_GPU   yes or no: whether this node has a Thinkube GPU
#   VENVS_BASE     the folder the node's venvs folder is mounted at
set -e

for var in VENVS_VERSION NODE_HAS_GPU VENVS_BASE; do
  if [ -z "${!var}" ]; then
    echo "ERROR: $var is not set" >&2
    exit 1
  fi
done
if [ "$NODE_HAS_GPU" != "yes" ] && [ "$NODE_HAS_GPU" != "no" ]; then
  echo "ERROR: NODE_HAS_GPU is '$NODE_HAS_GPU'; it must be yes or no, from the node's nvidia.com/gpu capacity" >&2
  exit 1
fi

GITHUB_RELEASE_URL="https://github.com/thinkube/thinkube-venvs/releases/download/$VENVS_VERSION"

ARCH=$(uname -m)
if [ "$ARCH" = "aarch64" ]; then
  ARCH_DIR="arm64"
else
  ARCH_DIR="amd64"
fi
echo "Detected architecture: $ARCH_DIR"
echo "Venvs version: $VENVS_VERSION"

VENVS_ARCH_DIR="$VENVS_BASE/$ARCH_DIR"

# A venv that needs a GPU is kept only on a node with a Thinkube GPU: elsewhere
# it is not downloaded, and a copy left from before is removed with its kernel.
SYSTEM_VENVS=""
for venv in fine-tuning agent-dev; do
  if [ "$NODE_HAS_GPU" = "no" ] && [[ " $GPU_VENVS " == *" $venv "* ]]; then
    echo "No Thinkube GPU on this node: $venv is not set up here"
    rm -rf "$VENVS_ARCH_DIR/$venv" "$VENVS_BASE/share/jupyter/kernels/$venv"
  else
    SYSTEM_VENVS="$SYSTEM_VENVS $venv"
  fi
done

# A venv is downloaded when the installed version is another one, or when this
# node does not have it yet.
VERSION_FILE="$VENVS_ARCH_DIR/.version"
CURRENT_VERSION=""
[ -f "$VERSION_FILE" ] && CURRENT_VERSION="$(cat "$VERSION_FILE")"
MISSING_VENVS=""
for venv in $SYSTEM_VENVS; do
  if [ "$CURRENT_VERSION" != "$VENVS_VERSION" ] || [ ! -f "$VENVS_ARCH_DIR/$venv/bin/python" ]; then
    MISSING_VENVS="$MISSING_VENVS $venv"
  fi
done
if [ -z "$MISSING_VENVS" ]; then
  echo "Venvs $VENVS_VERSION already installed for $ARCH_DIR"
else
  echo "Downloading venvs $VENVS_VERSION for $ARCH_DIR:$MISSING_VENVS"
  mkdir -p "$VENVS_ARCH_DIR"
  for venv in $MISSING_VENVS; do
    TARBALL_URL="$GITHUB_RELEASE_URL/$ARCH_DIR-$venv.tar.gz"
    echo "  Downloading $venv..."
    rm -rf "${VENVS_ARCH_DIR:?}/$venv"
    # A failed download stops here; the version file is written only after
    # every venv is in place, so the next run tries again.
    if ! curl -fsSL "$TARBALL_URL" | tar -xzf - -C "$VENVS_ARCH_DIR/"; then
      echo "ERROR: could not download and extract $venv from $TARBALL_URL" >&2
      exit 1
    fi
    echo "    ✓ $venv downloaded and extracted"
  done
  echo "$VENVS_VERSION" > "$VERSION_FILE"
  echo "Venvs $VENVS_VERSION installed for $ARCH_DIR"
fi

ln -sfn "$VENVS_ARCH_DIR" "$VENVS_BASE/current"
echo "Created symlink: $VENVS_BASE/current -> $ARCH_DIR"
