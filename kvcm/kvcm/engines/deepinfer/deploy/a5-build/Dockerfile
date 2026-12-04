# Reproducible Ascend A5 (950DT) + CANN 9.3 build image for DeepInfer + Mooncake DRAM.
#
# Base image options (override with --build-arg BASE_IMAGE=...):
#   1. Default (SWR CANN 9.3.0, same base as vllm-ascend:v0.34.0rc1-a5 Dockerfile.a5,
#      clean without vllm's GCC 11 / uninstalled triton / conflicting torch):
#        swr.cn-north-12.myhuaweicloud.com/atlas_inference/cann:9.3.0_20261128161700-950-ubuntu22.04-py3.12
#   2. Ascend official beta devel image (verify host driver/HIXL ABI before production):
#        quay.io/ascend/cann:9.3.0-beta.1-950-ubuntu22.04-py3.12-devel
#
# Build example (toolkit image, compile DeepInfer at container runtime on A5):
#   docker build -f Dockerfile -t lake/deepinfer-a5:cann9.3 .
#
# Build example (bake DeepInfer wheels during docker build, 28-core 950DT):
#   docker build -f Dockerfile \
#     --build-arg BUILD_DEEPINFER_IN_IMAGE=1 \
#     --build-arg A5_AI_CORES=28 \
#     -t lake/deepinfer-a5:cann9.3-28core .

ARG BASE_IMAGE=swr.cn-north-12.myhuaweicloud.com/atlas_inference/cann:9.3.0_20261128161700-950-ubuntu22.04-py3.12
FROM ${BASE_IMAGE}

LABEL org.opencontainers.image.title="lake-deepinfer-a5-build" \
      org.opencontainers.image.description="Ascend A5 (950DT) CANN 9.3 + GCC>=13 + clean Py3.12 venv + DeepInfer build kit"

ENV DEBIAN_FRONTEND=noninteractive

# Install GCC >= 13 (without mutating system libstdc++ headers), build tools,
# and Python 3.12 venv support. Ubuntu 22.04 ships GCC 11 by default, which
# fails DeepInfer's C++20 / std::format requirement.
ARG GCC_VERSION=13
ARG USE_UBUNTU_TOOLCHAIN_PPA=1
RUN set -eux; \
    apt-get update -y; \
    apt-get install -y --no-install-recommends \
      software-properties-common ca-certificates gnupg curl wget git patch \
      cmake ninja-build ccache pkg-config binutils \
      numactl libnuma-dev libibverbs-dev libhiredis-dev \
      python3.12-venv python3.12-dev; \
    if [ "${USE_UBUNTU_TOOLCHAIN_PPA}" = "1" ]; then \
      add-apt-repository -y ppa:ubuntu-toolchain-r/test; \
      apt-get update -y; \
    fi; \
    apt-get install -y --no-install-recommends \
      "gcc-${GCC_VERSION}" "g++-${GCC_VERSION}" "libstdc++-${GCC_VERSION}-dev"; \
    update-alternatives --install /usr/bin/gcc gcc "/usr/bin/gcc-${GCC_VERSION}" 100 \
      --slave /usr/bin/g++ g++ "/usr/bin/g++-${GCC_VERSION}"; \
    gcc --version; \
    rm -rf /var/cache/apt/* /var/lib/apt/lists/*

# Create an isolated Python 3.12 virtual environment so DeepInfer's pinned
# torch==2.13.0+cpu, torch-npu==2.13.0, and triton==3.7.1 never collide with
# system packages (e.g., if adapting from vllm-ascend:v0.34.0rc1-a5).
ARG DEEPINFER_VENV=/opt/deepinfer-venv
RUN python3.12 -m venv "${DEEPINFER_VENV}" && \
    "${DEEPINFER_VENV}/bin/python" -m pip install --no-cache-dir --upgrade pip setuptools wheel

# Install pinned Mooncake NPU wheel matching DESIGN.md §1.1 (optional toggle).
ARG INSTALL_MOONCAKE=1
ARG MOONCAKE_NPU_VERSION=0.3.14.post1
ARG ASCEND_PIP_EXTRA_INDEX_URL="https://repo.huaweicloud.com/ascend/repos/pypi https://repo.huaweicloud.com/ascend/repos/pypi/nightly"
RUN set -eux; \
    if [ "${INSTALL_MOONCAKE}" = "1" ]; then \
      PIP_EXTRA_INDEX_URL="${ASCEND_PIP_EXTRA_INDEX_URL}" \
      "${DEEPINFER_VENV}/bin/pip" install --no-cache-dir \
        "mooncake-transfer-engine-npu==${MOONCAKE_NPU_VERSION}"; \
    fi

# Copy the auditable A5 build kit (patches, bisheng shim/wrapper, preflight, builder).
WORKDIR /opt/lake-a5-build
COPY . /opt/lake-a5-build/
RUN chmod +x \
      /opt/lake-a5-build/apply_patches.sh \
      /opt/lake-a5-build/build_deepinfer_a5.sh \
      /opt/lake-a5-build/env_a5_jit.sh \
      /opt/lake-a5-build/preflight_check.sh \
      /opt/lake-a5-build/compat/bisheng-wrapper.sh

# Optionally compile DeepInfer inside the image (default 0: compile on A5 host
# or mounted workspace so credentials/driver/core-count match target node).
ARG BUILD_DEEPINFER_IN_IMAGE=0
ARG DEEPINFER_REF=68f0edbe7f273b2465303b014a5b763b0d3643df
ARG A5_AI_CORES=32
ARG MAX_JOBS=16
RUN set -eux; \
    if [ "${BUILD_DEEPINFER_IN_IMAGE}" = "1" ]; then \
      bash -lc ' \
        for env_sh in /usr/local/Ascend/cann/set_env.sh /usr/local/Ascend/ascend-toolkit/set_env.sh; do \
          [ -f "$env_sh" ] && source "$env_sh" && break; \
        done; \
        /opt/lake-a5-build/build_deepinfer_a5.sh \
          --repo /workspace/DeepInfer \
          --ref "'"${DEEPINFER_REF}"'" \
          --venv "'"${DEEPINFER_VENV}"'" \
          --skip-venv-create \
          --skip-preflight \
          --ai-cores "'"${A5_AI_CORES}"'" \
          --max-jobs "'"${MAX_JOBS}"'" \
          --skip-mooncake \
      '; \
    fi

ENV DEEPINFER_VENV=${DEEPINFER_VENV} \
    DEEPINFER_ACCELERATOR=ascend \
    ASCEND_NPU_ARCH=dav-3510 \
    A5_AI_CORES=${A5_AI_CORES} \
    TASK_QUEUE_ENABLE=0 \
    TILELANG_DEFAULT_TARGET=ascend \
    DG_BISHENG_GCC_TOOLCHAIN=/usr \
    DG_BISHENG_COMPAT_INCLUDE=/opt/lake-a5-build/compat/bisheng_stl_pair_shim.h \
    PATH="${DEEPINFER_VENV}/bin:${PATH}"

# Preserve libascend_hal.so lookup path (devlib) as in vllm-ascend Dockerfile.a5.
RUN echo 'export LD_LIBRARY_PATH=${LD_LIBRARY_PATH:+${LD_LIBRARY_PATH}:}/usr/local/lib' >> /root/.bashrc

WORKDIR /workspace
CMD ["/bin/bash"]
