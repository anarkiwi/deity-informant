ARG PYTHON_VERSION=3.12
ARG WHEELS=build

FROM rust:1.101-slim-trixie AS rust

FROM python:${PYTHON_VERSION}-slim-trixie AS compiler
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

FROM scratch AS provided
COPY wheels/*.whl /wheels/

FROM compiler AS pydeps
WORKDIR /src
COPY pyproject.toml docker/provider-requirements.txt ./
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; \
print('\n'.join(sum(p['optional-dependencies'].values(), p['dependencies'])))" > /requirements.txt \
    && pip install --no-cache-dir --prefix=/opt/deps -r /requirements.txt -r provider-requirements.txt

FROM compiler AS corpus
COPY --from=pydeps /opt/deps/ /usr/local/
RUN apt-get update && apt-get install -y --no-install-recommends pasmo sdcc ca-certificates \
    && version="$(python -c "from importlib.metadata import version; print(version('deity-informant-z80'))")" \
    && python -c "import sys, urllib.request; urllib.request.urlretrieve(*sys.argv[1:])" \
        "https://github.com/anarkiwi/deity-informant-z80/archive/refs/tags/v$version.tar.gz" /z80.tar.gz \
    && mkdir /z80 && tar -xzf /z80.tar.gz -C /z80 --strip-components=1 \
    && python /z80/tools/corpus.py /corpus

FROM compiler AS toolchain
ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo PATH=/usr/local/cargo/bin:$PATH
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=rust /usr/local/cargo /usr/local/cargo
RUN pip install --no-cache-dir maturin

FROM toolchain AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY crates/di-lift/Cargo.toml crates/di-lift/
COPY crates/di-py/Cargo.toml crates/di-py/
RUN mkdir -p crates/di-lift/src crates/di-py/src \
    && touch crates/di-lift/src/lib.rs crates/di-py/src/lib.rs \
    && cargo fetch --locked
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY crates crates
COPY docker docker
COPY deity_informant deity_informant
RUN maturin build --release --locked -i python -o /wheels

FROM ${WHEELS} AS installer

# The wheel alone, with nothing but what it says it depends on.
FROM python:${PYTHON_VERSION}-slim-trixie AS bare
WORKDIR /src
COPY --from=installer /wheels /wheels
COPY pyproject.toml tools/bare_imports.py ./
RUN pip install --no-cache-dir /wheels/*.whl && pip check && python bare_imports.py > /bare.txt

FROM compiler AS mlir
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && curl -fsSL -o /etc/apt/keyrings/llvm.asc https://apt.llvm.org/llvm-snapshot.gpg.key \
    && . /etc/os-release \
    && echo "deb [signed-by=/etc/apt/keyrings/llvm.asc] https://apt.llvm.org/$VERSION_CODENAME/ llvm-toolchain-$VERSION_CODENAME-22 main" \
       > /etc/apt/sources.list.d/llvm.list \
    && apt-get update && apt-get install -y --no-install-recommends llvm-22 mlir-22-tools \
    && ln -s /usr/lib/llvm-22/bin/mlir-opt /usr/lib/llvm-22/bin/mlir-translate /usr/local/bin/ \
    && rm -rf /var/lib/apt/lists/*

FROM pydeps AS readersrc
RUN cp -r /opt/deps/lib/python*/site-packages/llvm_irbridge/native /native

FROM mlir AS analyzer
RUN apt-get update && apt-get install -y --no-install-recommends g++ libmlir-22-dev llvm-22-dev
COPY --from=readersrc /native /native
RUN sh /native/build-reader.sh /irbridge-read
COPY docker/build-di-state.sh docker/di-state.cpp /src/
RUN sh /src/build-di-state.sh /di-state

FROM mlir AS test
WORKDIR /src
COPY --from=pydeps /opt/deps/ /usr/local/
COPY --from=corpus /corpus /corpus
ENV Z80_CORPUS=/corpus
COPY --from=analyzer /di-state /irbridge-read /usr/local/bin/
ENV OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2
COPY --from=installer /wheels /wheels
COPY --from=bare /bare.txt /bare.txt
RUN pip install --no-cache-dir --no-deps /wheels/*.whl \
    && python -c "from deity_informant import NATIVE; from deity_informant.cgen import mlir; assert NATIVE and mlir.runner().prefix == () and mlir.DOCKERFILE.is_file()" \
    && deity-informant emit-sleigh
# Only tests, tools and docs are copied so imports resolve to the installed wheel.
COPY README.md pyproject.toml fixtures.toml ./
COPY docs docs
COPY tests tests
COPY tools tools
COPY docker/test-native.sh docker/provider-requirements.txt docker/
COPY crates/di-lift/tests/progs.rs crates/di-lift/tests/progs.rs
CMD ["pytest", "tests", "-n", "auto", "--dist=worksteal", "--fixture-required", "-q"]
