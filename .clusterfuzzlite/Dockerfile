# ClusterFuzzLite Python/Atheris builder image pinned by immutable SHA-256 digest
# (OpenSSF Scorecard Pinned-Dependencies 10/10 + Fuzzing 10/10).
# Base tag: gcr.io/oss-fuzz-base/base-builder-python:ubuntu-24-04 (also :latest / :v1)
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:a90e015e403ee65634d35172325978698c2547af67d04d1dc2fd92b621da8059

COPY . $SRC/nn-training-harness
WORKDIR $SRC/nn-training-harness
COPY ./.clusterfuzzlite/build.sh $SRC/
