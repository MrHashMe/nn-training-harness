# ClusterFuzzLite Python/Atheris builder image pinned by immutable SHA-256 digest
# (OpenSSF Scorecard Pinned-Dependencies 10/10 + Fuzzing 10/10).
# Base tag: gcr.io/oss-fuzz-base/base-builder-python:ubuntu-24-04 (also :latest / :v1)
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:cf91ac02d2834df5c3d83f6bd90df052603a8bdbb3520702851eecad26d0c7b5

COPY . $SRC/nn-training-harness
WORKDIR $SRC/nn-training-harness
COPY ./.clusterfuzzlite/build.sh $SRC/
