# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0
"""The version limits vLLM's dependency tree sets, as pip and uv constraints.

  vllm_requirements.py write PATH   write the constraints of the installed vLLM
  vllm_requirements.py check PATH   exit 1 if the running Python breaks one

The constraints are every requirement of vLLM and of each package it needs,
transitively, with the extras each one is asked for, plus the installed torch
and vLLM versions. torch's own requirements are left out: they are the CUDA
libraries torch was built with, and an environment may carry a newer one that
a library needs (Transformer Engine needs a newer cuBLAS).

An install on top of the image passes the file as --constraint (uv) or
PIP_CONSTRAINT (pip): a package that would replace one of vLLM's dependencies
with a version vLLM does not accept then fails to resolve, instead of breaking
vLLM silently. check verifies the result, since a package already present is
not re-resolved by an install that does not name it.
"""
import importlib.metadata as md
import sys

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

SKIP_REQUIREMENTS_OF = {"torch"}


def tree_requirements():
    """(requirement, required by) for each requirement in vLLM's tree."""
    found = []
    seen = set()
    stack = [("vllm", frozenset())]
    while stack:
        name, extras = stack.pop()
        key = (canonicalize_name(name), extras)
        if key in seen:
            continue
        seen.add(key)
        if key[0] in SKIP_REQUIREMENTS_OF:
            continue
        try:
            dist = md.distribution(name)
        except md.PackageNotFoundError:
            continue
        for text in dist.requires or []:
            req = Requirement(text)
            if req.marker is not None and not any(
                    req.marker.evaluate({"extra": extra}) for extra in (extras | {""})):
                continue
            found.append((req, dist.metadata["Name"]))
            stack.append((req.name, frozenset(req.extras)))
    return found


def write(path):
    lines = {f"torch=={md.version('torch')}", f"vllm=={md.version('vllm')}"}
    for req, _ in tree_requirements():
        if req.specifier:
            lines.add(f"{canonicalize_name(req.name)}{req.specifier}")
    with open(path, "w") as out:
        out.write("\n".join(sorted(lines)) + "\n")
    print(f"{len(lines)} constraints from vLLM {md.version('vllm')} written to {path}")


def check(path):
    failures = []
    for line in open(path):
        line = line.strip()
        if not line:
            continue
        req = Requirement(line)
        try:
            have = md.version(req.name)
        except md.PackageNotFoundError:
            failures.append(f"{req.name} is not installed; vLLM's tree needs {req}")
            continue
        if not req.specifier.contains(have, prereleases=True):
            failures.append(f"{req.name} {have} does not satisfy {req}")
    if failures:
        print("vLLM's dependency tree is broken here:")
        for failure in failures:
            print(f"  - {failure}")
        sys.exit(1)
    print(f"vLLM's dependency tree holds: {path}")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("write", "check"):
        sys.exit(__doc__)
    {"write": write, "check": check}[sys.argv[1]](sys.argv[2])
