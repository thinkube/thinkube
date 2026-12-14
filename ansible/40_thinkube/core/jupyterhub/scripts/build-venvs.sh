#!/bin/bash
# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0
#
# Build relocatable Python virtualenvs for JupyterHub
#
# This script runs inside a tk-jupyter-base container and creates venvs
# that inherit PyTorch from the base image via --system-site-packages.
#
# TWO venvs are built:
# - fine-tuning: Base ML packages + fine-tuning specific (bitsandbytes, peft,
#   trl) + Meep², the training library Forge runs
# - agent-dev: Base ML packages + agent frameworks (langchain, langgraph, etc.)
#
# ---------------------------------------------------------------------------
# PyTorch and vLLM come from the base image. Never from a venv.
#
# tk-jupyter-base is built on vllm-base: PyTorch with CUDA 13.0, the CUDA
# libraries and nvcc from PyPI, and Thinkube's own vLLM wheel, whose kernels
# run on the GPUs this platform runs on, GB10 / Grace Blackwell (sm_121)
# included. The venvs use --system-site-packages so they inherit that build.
#
# A torch installed into a venv SHADOWS the base image build for every
# process using that venv, and breaks any extension compiled against the base
# image's torch ABI, vLLM's among them.
#
# Therefore:
#   - no package list here may name torch, and
#   - any package that depends on torch must not be allowed to resolve it.
#
# To verify a built venv honours this, the venv's torch must resolve OUTSIDE
# the venv:
#   $VENV/bin/python -c "import torch,os; print(torch.__version__, os.path.dirname(torch.__file__))"
# A path under $VENV/lib/.../site-packages/torch means the venv shadows the
# base image and the build is wrong.
# ---------------------------------------------------------------------------

set -euo pipefail

# Version for the venvs release
VERSION="${VENVS_VERSION:?VENVS_VERSION is not set; set it to the thinkube-venvs release tag (jupyter_venvs_version in vars/venvs.yaml)}"

# DevPI index URL for thinkube packages (tk-llm, etc.)
DEVPI_INDEX_URL="${DEVPI_INDEX_URL:-}"
EXTRA_INDEX_ARGS=""
if [ -n "$DEVPI_INDEX_URL" ]; then
  EXTRA_INDEX_ARGS="--extra-index-url $DEVPI_INDEX_URL"
  echo "Using DevPI index: $DEVPI_INDEX_URL"
fi

# Detect architecture
ARCH=$(uname -m)
if [ "$ARCH" = "aarch64" ]; then
  ARCH_DIR="arm64"
else
  ARCH_DIR="amd64"
fi

echo "=============================================="
echo "Building Jupyter venvs for $ARCH_DIR"
echo "Version: $VERSION"
echo "=============================================="

BUILD_DIR="/tmp/venvs-build"
OUTPUT_DIR="${OUTPUT_DIR:-/output}"
mkdir -p "$BUILD_DIR" "$OUTPUT_DIR"

# The package lists are in venv-packages.txt, beside this script: the one
# list a rebuild from thinkube-control reads too. Sections [base],
# [fine-tuning], [meepsquared] and [agent-dev]; one package per line; #
# starts a comment.
PACKAGES_FILE="$(dirname "$0")/venv-packages.txt"
if [ ! -f "$PACKAGES_FILE" ]; then
  echo "ERROR: $PACKAGES_FILE not found; the ConfigMap must carry venv-packages.txt beside build-venvs.sh" >&2
  exit 1
fi

read_section() {
  awk -v section="[$1]" '
    $0 == section { inside = 1; next }
    /^\[/        { inside = 0 }
    inside        { sub(/#.*/, ""); gsub(/^[ \t]+|[ \t]+$/, ""); if ($0 != "") print }
  ' "$PACKAGES_FILE"
}

mapfile -t BASE_PACKAGES < <(read_section base)
mapfile -t FINETUNING_PACKAGES < <(read_section fine-tuning)
mapfile -t MEEPSQUARED_PACKAGES < <(read_section meepsquared)
mapfile -t AGENT_PACKAGES < <(read_section agent-dev)
for list in BASE_PACKAGES FINETUNING_PACKAGES MEEPSQUARED_PACKAGES AGENT_PACKAGES; do
  declare -n packages="$list"
  if [ "${#packages[@]}" -eq 0 ]; then
    echo "ERROR: $list is empty; its section is missing from $PACKAGES_FILE" >&2
    exit 1
  fi
  unset -n packages
done

# Both venvs see the base image's vLLM, and the fine-tuning venv runs it
# (Meep²'s GRPO generates with it). So every pip install below is constrained
# by the version limits of vLLM's dependency tree, which vllm-base writes to
# /opt/thinkube/vllm-constraints.txt. pip does not resolve against packages it
# inherits through --system-site-packages: without the constraints a venv
# installs other versions of vLLM's dependencies, which shadow the image's and
# break vLLM in that venv. With them, a package list that cannot coexist with
# vLLM fails the build, and each venv is checked after its installs.
CONSTRAINTS_FILE=/opt/thinkube/vllm-constraints.txt
VLLM_REQUIREMENTS=/opt/thinkube/vllm_requirements.py
for f in "$CONSTRAINTS_FILE" "$VLLM_REQUIREMENTS"; do
  if [ ! -f "$f" ]; then
    echo "ERROR: $f is not in the image; vllm-base writes it, and tk-jupyter-base must be built on such a vllm-base" >&2
    exit 1
  fi
done
echo "pip constraints from the image's vLLM: $(wc -l < "$CONSTRAINTS_FILE") lines in $CONSTRAINTS_FILE"
export PIP_CONSTRAINT="$CONSTRAINTS_FILE"

# causal-conv1d is NOT listed - it ships a compiled CUDA extension and is
# installed separately below, from source. See that step for why.

# Function to create a venv with base packages
create_venv_with_base() {
  local name=$1
  local venv_path="$BUILD_DIR/$name"

  echo ""
  echo ">>> Creating venv: $name"
  echo "----------------------------------------------"

  # Create venv with system site packages (inherits PyTorch from base image)
  python3 -m venv --system-site-packages "$venv_path"

  # Upgrade pip
  "$venv_path/bin/pip" install --upgrade pip

  # Install base packages
  echo "Installing base ML packages..."
  "$venv_path/bin/pip" install $EXTRA_INDEX_ARGS "${BASE_PACKAGES[@]}"
}

# Fail the build if a venv shadows the base image's torch, or ships a compiled
# extension built against a different one. Both are silent at install time and
# surface much later as import errors or as kernels that compute wrongly, so
# they are checked here rather than trusted to the install flags above.
verify_torch_inheritance() {
  local name=$1
  local venv_path="$BUILD_DIR/$name"

  echo ""
  echo ">>> Verifying torch inheritance: $name"
  # No heredoc: this script is inlined into a ConfigMap with every line
  # indented, and an indented heredoc terminator does not close the document.
  # The checker is written to a file, then run.
  local check_py="$venv_path/.verify_torch.py"
  {
    echo "import os, sys, importlib"
    echo "venv_path = sys.argv[1]"
    echo "failures = []"
    echo "import torch"
    echo "torch_dir = os.path.dirname(torch.__file__)"
    echo "print(\"    torch \" + torch.__version__)"
    echo "print(\"      from \" + torch_dir)"
    echo "if torch_dir.startswith(os.path.realpath(venv_path)):"
    echo "    failures.append(\"torch is installed INSIDE the venv and shadows the base image build. A package in the lists above declared a torch dependency pip was allowed to resolve. Find it and install it with --no-deps.\")"
    echo "import vllm"
    echo "vllm_dir = os.path.dirname(vllm.__file__)"
    echo "print(\"    vllm \" + vllm.__version__ + \" from \" + vllm_dir)"
    echo "if vllm_dir.startswith(os.path.realpath(venv_path)):"
    echo "    failures.append(\"vllm is installed INSIDE the venv and shadows the base image build. A package in the lists above declared a vllm dependency pip was allowed to resolve.\")"
    echo "for mod, note in ((\"causal_conv1d_cuda\", \"causal-conv1d CUDA extension\"), (\"flash_attn_2_cuda\", \"flash-attn CUDA extension\")):"
    echo "    try:"
    echo "        importlib.import_module(mod)"
    echo "        print(\"    ok   \" + mod)"
    echo "    except ModuleNotFoundError:"
    echo "        print(\"    n/a  \" + mod + \" (not installed in this venv)\")"
    echo "    except ImportError as e:"
    echo "        failures.append(note + \" is installed but does not load against this torch, so it was built against a different one: \" + str(e))"
    echo "    except Exception as e:"
    echo "        print(\"    skip \" + mod + \" (\" + type(e).__name__ + \")\")"
    echo "try:"
    echo "    import peft, torchao"
    echo "    from peft.import_utils import is_torchao_available"
    echo "    if is_torchao_available():"
    echo "        print(\"    ok   peft accepts torchao \" + torchao.__version__)"
    echo "    else:"
    echo "        failures.append(\"peft rejects torchao \" + torchao.__version__ + \"; LoRA creation will warn. Adjust the torchao pin in FINETUNING_PACKAGES.\")"
    echo "except ImportError as e:"
    echo "    if \"torchao\" in str(e) or \"ScalingType\" in str(e):"
    echo "        failures.append(\"torchao is unusable with this torch: \" + str(e))"
    echo "if failures:"
    echo "    print(\"\")"
    echo "    print(\"  TORCH VERIFICATION FAILED\")"
    echo "    for f in failures:"
    echo "        print(\"    - \" + f)"
    echo "    sys.exit(1)"
    echo "print(\"    torch inheritance OK\")"
  } > "$check_py"
  "$venv_path/bin/python" "$check_py" "$venv_path"
  rm -f "$check_py"
}

# Function to make venv relocatable and package it
package_venv() {
  local name=$1
  local venv_path="$BUILD_DIR/$name"

  echo ""
  echo ">>> Packaging venv: $name"

  # Fix the pyvenv.cfg to use relative paths
  sed -i "s|^home = .*|home = /home/thinkube/venvs/$ARCH_DIR/$name|" "$venv_path/pyvenv.cfg"

  # Register as Jupyter kernel (kernel.json will be inside the venv)
  "$venv_path/bin/python" -m ipykernel install \
    --prefix="$venv_path" \
    --name="$name" \
    --display-name="$name ($ARCH_DIR)"

  # Create tarball with arch prefix
  echo "Creating tarball..."
  tar -czf "$OUTPUT_DIR/$ARCH_DIR-$name.tar.gz" -C "$BUILD_DIR" "$name"

  # Show size
  local size=$(du -h "$OUTPUT_DIR/$ARCH_DIR-$name.tar.gz" | cut -f1)
  echo "Created: $OUTPUT_DIR/$ARCH_DIR-$name.tar.gz ($size)"
}

# ============================================
# Build fine-tuning venv (base + fine-tuning)
# ============================================
create_venv_with_base "fine-tuning"

echo "Installing fine-tuning packages..."
"$BUILD_DIR/fine-tuning/bin/pip" install "${FINETUNING_PACKAGES[@]}"

echo "Installing Meep²..."
"$BUILD_DIR/fine-tuning/bin/pip" install "${MEEPSQUARED_PACKAGES[@]}"

# Transformer Engine: Meep²'s NVFP4 and FP8 training, on GPUs of compute
# capability 8.9 or later. Its PyTorch extension has no prebuilt wheel for
# the image's torch, so it is compiled here against it (--no-build-isolation),
# with the image's nvcc and the cuDNN and NCCL headers of their PyPI packages.
# Its prebuilt core library calls cuBLASLt functions newer than the cuBLAS
# torch pins, so the venv carries a newer cuBLAS, which shadows the image's
# for every process of this venv.
NVIDIA_PYPI="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/nvidia"
if [ "$ARCH" = "aarch64" ]; then
  TE_CUDA_ARCHS="100;121"
else
  TE_CUDA_ARCHS="89;90;100;120"
fi
echo "Building Transformer Engine for compute capabilities $TE_CUDA_ARCHS..."
CUDNN_PATH="$NVIDIA_PYPI/cudnn" \
CPATH="$NVIDIA_PYPI/cudnn/include:$NVIDIA_PYPI/nccl/include" \
LIBRARY_PATH="$NVIDIA_PYPI/cudnn/lib:$NVIDIA_PYPI/nccl/lib" \
NVTE_FRAMEWORK=pytorch \
NVTE_CUDA_ARCHS="$TE_CUDA_ARCHS" \
MAX_JOBS="${MAX_JOBS:-8}" \
"$BUILD_DIR/fine-tuning/bin/pip" install --no-build-isolation --no-cache-dir \
  "transformer_engine[pytorch]==2.21.0"
"$BUILD_DIR/fine-tuning/bin/pip" install --no-deps "nvidia-cublas==13.11.0.59"

# causal-conv1d: compiled CUDA extension, must be built against THIS torch
#
# It provides the fast causal convolution used by hybrid-attention models
# (Qwen3.5's GatedDeltaNet layers). Because it is a C++/CUDA extension, a
# binary built against a different torch does not fail at install time - it
# fails at import, with an undefined-symbol error, long after the build looks
# successful. Installing it plainly is not safe: every default leads to a
# foreign binary.
#
#   CAUSAL_CONV1D_FORCE_BUILD=TRUE  its setup.py otherwise downloads a
#                                   prebuilt CUDA wheel from GitHub releases,
#                                   built against whatever torch upstream used
#   --no-binary causal_conv1d       stops pip preferring a PyPI wheel
#   --no-cache-dir                  stops pip reusing a wheel it built or
#                                   downloaded under a previous torch
#   --no-build-isolation            builds against the torch installed here;
#                                   without it pip creates an isolated env,
#                                   pulls its OWN torch to build against, and
#                                   produces a binary for that torch instead
#   --no-deps                       it declares a bare torch dependency, which
#                                   would install a PyPI torch over the image's
#
# TORCH_CUDA_ARCH_LIST pins the target architectures so the build does not
# depend on which GPU happens to be visible in the builder. 12.0 covers
# GB10 / Grace Blackwell (sm_121) by forward compatibility.
echo "Building causal-conv1d from source against the image's torch..."
CAUSAL_CONV1D_FORCE_BUILD=TRUE \
TORCH_CUDA_ARCH_LIST="${TORCH_CUDA_ARCH_LIST:-8.0 8.6 8.9 9.0 12.0}" \
MAX_JOBS="${MAX_JOBS:-8}" \
"$BUILD_DIR/fine-tuning/bin/pip" install \
  --no-binary causal_conv1d --no-cache-dir --no-build-isolation --no-deps \
  causal-conv1d

verify_torch_inheritance "fine-tuning"

# vLLM's dependency tree must hold inside the venv, where the venv's own
# packages shadow the image's.
echo ">>> Verifying vLLM's dependency tree inside fine-tuning"
"$BUILD_DIR/fine-tuning/bin/python" "$VLLM_REQUIREMENTS" check "$CONSTRAINTS_FILE"
package_venv "fine-tuning"

# ============================================
# Build agent-dev venv (base + agent frameworks)
# ============================================
create_venv_with_base "agent-dev"

echo "Installing agent development packages..."
"$BUILD_DIR/agent-dev/bin/pip" install "${AGENT_PACKAGES[@]}"

# Install openlit without deps to avoid langchain downgrade
echo "Installing openlit..."
"$BUILD_DIR/agent-dev/bin/pip" install openlit --no-deps

verify_torch_inheritance "agent-dev"
echo ">>> Verifying vLLM's dependency tree inside agent-dev"
"$BUILD_DIR/agent-dev/bin/python" "$VLLM_REQUIREMENTS" check "$CONSTRAINTS_FILE"
package_venv "agent-dev"

# ============================================
# Summary
# ============================================
echo ""
echo "=============================================="
echo "Build complete!"
echo "=============================================="
echo ""
echo "Output directory: $OUTPUT_DIR"
ls -lh "$OUTPUT_DIR"
echo ""
echo "Venvs built:"
echo "  - fine-tuning: Base ML + fine-tuning packages + Meep²"
echo "  - agent-dev: Base ML + agent frameworks"
echo ""
echo "Users who only need PyTorch/transformers use the system Python directly."
