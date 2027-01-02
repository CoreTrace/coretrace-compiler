#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Builds the projects of CoreTrace that use LLVM on the one in <prefix>, and runs their tests, as
# the CI of each does on Ubuntu 24.04: no test is changed, and the sources are those of a commit.
#
#   consumers.sh install                         what they need besides LLVM, with sudo
#   consumers.sh <project> <prefix> <results>    compiler, stack-analyzer, concurrency-analyzer,
#                                                runtime-analyzer or coretrace
#   consumers.sh deployed <prefix> <packages> <results>
#                                                after `compiler`: its program, in containers that
#                                                only have what it needs to run
#
# <results>/tests.txt has a line for each test, to compare one LLVM with another.
set -euo pipefail

CORETRACE=https://github.com/CoreTrace
COMPILER=998a84392e631e2a59e1d6e9536bcd65dee713fe
STACK=16bb977fc6445e1cbcbe2c4f54a0df240cb4f3a2
CONCURRENCY=0c2fb361c4e6a20afe86d551651f70b4fecd9c0d
RUNTIME=dd659815097c9c0569c4ba9d24a34435ef719465
ORCHESTRATOR=e4c621a94a9fefcad3eb17342d51057f07b72dcf
UBUNTU=ubuntu@sha256:2cdbdced2e493da98397988c0b9d4da21e8d4e4294a9bda51ee17d2df95e246a
WORK=${WORK:-/work}

install_packages() {
  sudo apt-get install -y --no-install-recommends build-essential cmake ninja-build lld \
    libz3-dev pkg-config python3 python3-venv curl cppcheck flawfinder patchelf jq
}

sources() { # <repository> <commit>
  git clone --quiet "$CORETRACE/$1.git" "$WORK/$1"
  git -C "$WORK/$1" checkout --quiet --detach "$2"
  cd "$WORK/$1"
}

configure() { # <cmake option>...
  cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DLLVM_DIR="$LLVM/lib/cmake/llvm" \
    -DClang_DIR="$LLVM/lib/cmake/clang" "$@" > "$OUT/configure.log"
  cmake --build build > "$OUT/build.log" || { tail -40 "$OUT/build.log"; return 1; }
}

# A program of the project runs on the libraries of this LLVM, both of them.
runs_on_it() { # <program>...
  local program real
  real=$(readlink -f "$LLVM/lib/libLLVM.so.20.1")
  for program in "$@"; do
    ldd "$program" | grep -oE '/[^ ]*/lib(LLVM|clang-cpp)\.[^ ]*' | xargs readlink -f | sort |
      tee -a "$OUT/libraries.txt"
    [[ "$(ldd "$program" | grep -oE '/[^ ]*/lib(LLVM|clang-cpp)\.[^ ]*' | xargs readlink -f |
      grep -c "^$(dirname "$real")/")" == 2 ]]
  done
}

run_ctest() {
  local failed=0
  ctest --test-dir build --output-on-failure --no-tests=error --output-junit "$OUT/ctest.xml" \
    "$@" > "$OUT/ctest.log" || failed=1
  tail -8 "$OUT/ctest.log"
  python3 - "$OUT/ctest.xml" >> "$OUT/tests.txt" <<'END'
import sys
import xml.etree.ElementTree as tree
for case in tree.parse(sys.argv[1]).getroot().iter("testcase"):
    print("ctest", case.get("name"), case.get("status"))
END
  return "$failed"
}

# A suite that is a program of its own: its output is kept, its exit code is its result.
suite() { # <name> <command>...
  local name="$1" code=0
  shift
  "$@" > "$OUT/$name.log" 2>&1 || code=$?
  echo "suite $name $code" | tee -a "$OUT/tests.txt"
  # How many tests it says that it ran.
  { grep -iE '(passed|failed|total|tests? )[^/]*$' "$OUT/$name.log" || true; } | tail -3 |
    sed "s/^/    /" | tee -a "$OUT/suites.txt"
  [[ "$code" == 0 ]] || { tail -40 "$OUT/$name.log"; FAILED=1; }
}

compiler() {
  local level test
  sources coretrace-compiler "$COMPILER"
  configure -DCMAKE_C_COMPILER="$LLVM/bin/clang" -DCMAKE_CXX_COMPILER="$LLVM/bin/clang++" \
    -DUSE_SHARED_LIB=OFF
  runs_on_it build/cc
  run_ctest || FAILED=1
  python3 -m venv "$WORK/venv"
  "$WORK/venv/bin/pip" install --quiet git+https://github.com/CoreTrace/coretrace-testkit.git
  for test in smoke extern_project help_smoke install_layout; do
    suite "$test" env "LLVM_DIR=$LLVM/lib/cmake/llvm" "Clang_DIR=$LLVM/lib/cmake/clang" \
      "$WORK/venv/bin/python" "test/examples/test_$test.py"
  done
  for level in -O0 -O2; do
    for test in autofree runtime differential; do
      suite "$test$level" env CT_TEST_OPT="$level" bash "test/run_${test}_tests.sh" \
        "$WORK/fixtures-$test$level"
    done
  done
  suite fuzz env LLVM_STRESS="$LLVM/bin/llvm-stress" bash test/run_pass_fuzz.sh "$WORK/fuzz"
}

stack-analyzer() {
  sources coretrace-stack-analyzer "$STACK"
  configure -DUSE_SHARED_LIB=OFF -DBUILD_TESTS=OFF -DBUILD_ANALYZER_UNIT_TESTS=ON \
    -DCMAKE_EXE_LINKER_FLAGS=-fuse-ld=lld -DCMAKE_SHARED_LINKER_FLAGS=-fuse-ld=lld \
    -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
  runs_on_it build/stack_usage_analyzer
  test -x build/stack_usage_analyzer_unit_tests && test -x build/ownership_engine_unit_tests
  suite run_test python3 -u run_test.py --jobs=4 --analyzer-timeout=120
  mkdir -p artifacts
  suite self_analysis python3 scripts/ci/run_code_analysis.py \
    --analyzer build/stack_usage_analyzer --compdb build/compile_commands.json \
    --exclude build/_deps/ --base-dir "$PWD" --sarif-out artifacts/self-analysis.sarif \
    --json-out artifacts/self-analysis.json --fail-on error \
    --analyzer-arg=--analysis-profile=fast \
    --analyzer-arg=--resource-model=models/resource-lifetime/generic.txt
  cp artifacts/self-analysis.json "$OUT/"
}

concurrency-analyzer() {
  sources coretrace-concurrency-analyzer "$CONCURRENCY"
  configure -DCLANG_EXECUTABLE="$LLVM/bin/clang" \
    -DCLANG_RESOURCE_DIR="$("$LLVM/bin/clang" -print-resource-dir)"
  run_ctest --parallel 4 || FAILED=1
}

runtime-analyzer() {
  sources coretrace-runtime-analyzer "$RUNTIME"
  configure
  run_ctest || FAILED=1
}

coretrace() {
  sources coretrace "$ORCHESTRATOR"
  configure -DUSE_THREAD_SANITIZER=OFF -DUSE_ADDRESS_SANITIZER=OFF -DENABLE_RUNTIME_ANALYZER=ON
  runs_on_it build/ctrace
  suite help ./build/ctrace -h
  run_ctest || FAILED=1
  # Its releases carry the libraries that it was built with.
  cmake --install build --prefix "$WORK/installed" > "$OUT/install.log"
  sha256sum "$(readlink -f "$LLVM/lib/libLLVM.so.20.1")" "$WORK"/installed/lib/libLLVM.so.20.1 |
    tee "$OUT/shipped.txt"
  [[ "$(cut -d' ' -f1 "$OUT/shipped.txt" | sort -u | wc -l)" == 1 ]]
}

# The program built on our LLVM, where it is installed: with our libraries alone, then once they
# are replaced by the standard LLVM, which it must find by itself.
deployed() { # <prefix> <packages>
  local way program="$WORK/coretrace-compiler/build"
  printf '%s\n' '#include <stddef.h>' '#include <stdio.h>' \
    'int main(void) { size_t n = 41; printf("%zu\n", n + 1); return 0; }' > "$WORK/deployed.c"
  for way in ours standard; do
    docker run --rm -v "$program:$program:ro" -v "$2:/packages:ro" -v "$WORK/deployed.c:/a.c:ro" \
      -v "$PWD/scripts/ci:/ci:ro" -v "$OUT:/out" -e WAY="$way" -e PROGRAM="$program/cc" \
      "$UBUNTU" bash -euc '
        apt-get update > /dev/null
        if [[ "$WAY" == ours ]]; then
          echo "deb [trusted=yes] file:/packages ./" > /etc/apt/sources.list.d/trial.list
          apt-get -o APT::Sandbox::User=root update > /dev/null
          apt-get install -y --no-install-recommends coretrace-llvm-20-libs libc6-dev > /dev/null
        else
          bash /ci/install-llvm-apt.sh 20 > /dev/null 2>&1
        fi
        dpkg-query -W "*llvm*" "*clang*" 2> /dev/null | grep -P "\t." || true
        ldd "$PROGRAM" | grep -E "LLVM|clang"
        "$PROGRAM" -O2 -g0 -fno-ident -c /a.c -o "/out/deployed-$WAY.o"' |
      tee "$OUT/deployed-$way.txt"
  done
  cmp "$OUT"/deployed-{ours,standard}.o
  echo "the same object, on our libraries alone and on the standard ones alone"
}

FAILED=0
case "${1:?usage: consumers.sh install | <project> <prefix> <results> | deployed <prefix> <packages> <results>}" in
  install) install_packages ;;
  compiler | stack-analyzer | concurrency-analyzer | runtime-analyzer | coretrace)
    LLVM=$2
    mkdir -p "$3"
    OUT=$(readlink -f "$3")
    "$1"
    sort -o "$OUT/tests.txt" "$OUT/tests.txt"
    echo "$1 on $LLVM: $(wc -l < "$OUT/tests.txt") tests and suites," \
      "$(grep -cvE ' (run|0)$' "$OUT/tests.txt" || true) of them failed or were not run"
    ;;
  deployed)
    mkdir -p "$4"
    OUT=$(readlink -f "$4")
    deployed "$2" "$(readlink -f "$3")"
    ;;
  *) echo "consumers: unknown command $1" >&2; exit 2 ;;
esac
exit "$FAILED"
