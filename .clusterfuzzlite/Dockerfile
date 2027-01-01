# ClusterFuzzLite Python/Atheris builder image pinned by immutable SHA-256 digest
# (OpenSSF Scorecard Pinned-Dependencies 10/10 + Fuzzing 10/10).
# Base tag: gcr.io/oss-fuzz-base/base-builder-python:ubuntu-24-04 (also :latest / :v1)
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:305dcef4d002898941a92580ab0014cacecf6a6ea368abc9a9707cbf979e1c9d

COPY . $SRC/nn-training-harness
WORKDIR $SRC/nn-training-harness
COPY ./.clusterfuzzlite/build.sh $SRC/
