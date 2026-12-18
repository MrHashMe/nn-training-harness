# ClusterFuzzLite Python/Atheris builder image pinned by immutable SHA-256 digest
# (OpenSSF Scorecard Pinned-Dependencies 10/10 + Fuzzing 10/10).
# Base tag: gcr.io/oss-fuzz-base/base-builder-python:ubuntu-24-04 (also :latest / :v1)
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:9916fa3d1ec93eec1b84decf5532027126e7c43db0d983d4d46bd84e323e4f79

COPY . $SRC/nn-training-harness
WORKDIR $SRC/nn-training-harness
COPY ./.clusterfuzzlite/build.sh $SRC/
