#!/bin/bash -eu
# ClusterFuzzLite pure-Python Atheris build script for nn-training-harness.
# Zero network/pip downloads required: nnharness and nn_guard are 100% Python stdlib,
# bundled directly into standalone PyInstaller executables via OSS-Fuzz's
# `compile_python_fuzzer` helper.

PROJECT_DIR="$SRC/nn-training-harness"

compile_python_fuzzer "$PROJECT_DIR/.clusterfuzzlite/fuzz_nn_guard.py" \
  --paths "$PROJECT_DIR/src" \
  --paths "$PROJECT_DIR/.claude/hooks" \
  --hidden-import nn_guard \
  --hidden-import nnharness \
  --hidden-import nnharness._common \
  --hidden-import nnharness.evolve_blocks \
  --hidden-import nnharness.guard_rules

compile_python_fuzzer "$PROJECT_DIR/.clusterfuzzlite/fuzz_parsers.py" \
  --paths "$PROJECT_DIR/src" \
  --add-data "$PROJECT_DIR/src/nnharness/data:nnharness/data" \
  --hidden-import nnharness \
  --hidden-import nnharness.ckpt_guard \
  --hidden-import nnharness.query \
  --hidden-import nnharness.mcp_server \
  --hidden-import nnharness.score
