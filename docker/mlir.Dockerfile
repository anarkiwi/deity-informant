# MLIR and LLVM tools (apt.llvm.org): mlir-opt, mlir-translate, irbridge-read and di-state.
# The build context irbridge is llvm_irbridge's native directory.
# The install layer is isolated so source edits do not rebuild it.
ARG LLVM_VERSION=22

FROM ubuntu:26.04 AS mlir
ARG LLVM_VERSION
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && curl -fsSL https://apt.llvm.org/llvm-snapshot.gpg.key | gpg --dearmor -o /usr/share/keyrings/llvm.gpg \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/keyrings/llvm.gpg] https://apt.llvm.org/${VERSION_CODENAME}/ llvm-toolchain-${VERSION_CODENAME}-${LLVM_VERSION} main" > /etc/apt/sources.list.d/llvm.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends mlir-${LLVM_VERSION}-tools llvm-${LLVM_VERSION} \
    && ln -s /usr/lib/llvm-${LLVM_VERSION}/bin/mlir-opt /usr/local/bin/mlir-opt \
    && ln -s /usr/lib/llvm-${LLVM_VERSION}/bin/mlir-translate /usr/local/bin/mlir-translate \
    && rm -rf /var/lib/apt/lists/*

FROM mlir AS analyzer
RUN apt-get update && apt-get install -y --no-install-recommends \
        g++ libmlir-${LLVM_VERSION}-dev llvm-${LLVM_VERSION}-dev
COPY --from=irbridge . /native/
RUN LLVM_CONFIG=llvm-config-${LLVM_VERSION} sh /native/build-reader.sh /irbridge-read
COPY build-di-state.sh di-state.cpp /src/
RUN LLVM_CONFIG=llvm-config-${LLVM_VERSION} sh /src/build-di-state.sh /di-state

FROM mlir AS run
COPY --from=analyzer /di-state /irbridge-read /usr/local/bin/
WORKDIR /work
