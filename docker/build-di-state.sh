#!/bin/sh
# Build the LLVM state analyzer with the selected LLVM installation.
set -eu
config=${LLVM_CONFIG:-llvm-config-22}
compile=$("$config" --cxxflags)
link=$("$config" --ldflags --system-libs --libs)
# llvm-config prints a list of compiler and linker arguments.
# shellcheck disable=SC2086
exec "${CXX:-g++}" $compile -O2 "$(dirname "$0")/di-state.cpp" -o "${1:-di-state}" $link
