# ClusterFuzzLite Python/Atheris builder image pinned by immutable SHA-256 digest
# (OpenSSF Scorecard Pinned-Dependencies 10/10 + Fuzzing 10/10).
# Base tag: gcr.io/oss-fuzz-base/base-builder-python:ubuntu-24-04 (also :latest / :v1)
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:0a99205a0f4be030a6fe64ac4f698156cd34a61f763acb195f9f410dfe254cff

COPY . $SRC/nn-training-harness
WORKDIR $SRC/nn-training-harness
COPY ./.clusterfuzzlite/build.sh $SRC/
