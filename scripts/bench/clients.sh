#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Has programs that others made, or that another compiler makes, work on the libraries of
# apt.llvm.org and on those of a build that takes their place, and compares what they print:
#   passes, matchers   the plugins of bench/clients for opt and for Clang, compiled from
#                      apt.llvm.org's headers by GCC and by Clang, not optimized and optimized
#   render, compute    Mesa's llvmpipe and rusticl, which Ubuntu compiles with GCC from the headers
#                      of its own LLVM 20.1.2: shaders and OpenCL kernels, compiled and run
#   spirv              Ubuntu's llvm-spirv: a module to SPIR-V and back
#   lookup             all that Ubuntu builds for LLVM 20, its own LLVM's programs included: every
#                      symbol that they find in one is in the other. They are not run
#
#   clients.sh install                           the packages of the last three, as root
#   clients.sh compare <build> <directory>       <directory>/clients.txt, a line for each; fails
#                                                if one fails or prints something else
set -euo pipefail

SOURCES=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../bench/clients" && pwd)
LLVM=/usr/lib/llvm-20
# What depends on libllvm20 or libclang-cpp20 in Ubuntu 24.04.
UBUNTU=(libosmesa6 libxatracker2 libd3dadapter9-mesa mesa-libgallium mesa-vulkan-drivers
  mesa-opencl-icd libllvmspirvlib20.1 llvm-spirv-20 clang-20 clang-format-20 clang-tidy-20
  clang-tools-20 clangd-20 flang-20 libclang1-20 liblld-20 liblldb-20 libmlir-20 liboffload-20
  libomp5-20 lld-20 lldb-20 llvm-20 llvm-20-linker-tools llvm-20-runtime llvm-20-tools
  mlir-20-tools)

install_packages() {
  # rusticl reads the OpenCL functions of Ubuntu's libclc: apt.llvm.org's lacks those in SPIR-V.
  apt-get install -y --no-install-recommends g++ libosmesa6-dev mesa-opencl-icd \
    ocl-icd-opencl-dev opencl-headers llvm-spirv-20 libclc-20/noble-updates \
    libclc-20-dev/noble-updates
  # Their LLVM is the one of apt.llvm.org's packages, of the same name.
  dpkg-query -W -f '${Package} ${Version}\n' libosmesa6 mesa-opencl-icd mesa-libgallium \
    libclc-20 llvm-spirv-20 libllvm20 libclang-cpp20 g++
}

# Runs a client on each build. Its libraries are those asked for, as the loader tells.
client() { # <name> <command>...
  local name="$1" side libraries
  shift
  for side in apt build; do
    libraries=$LLVM/lib
    [[ "$side" == apt ]] || libraries=$BUILD/lib
    mkdir -p "$OUT/$side" "$SCRATCH/$name-$side"
    if ! (cd "$SCRATCH/$name-$side" && LD_LIBRARY_PATH=$libraries LD_DEBUG=files \
      LD_DEBUG_OUTPUT="$SCRATCH/$name-$side/loader" RUSTICL_ENABLE=llvmpipe \
      MESA_SHADER_CACHE_DISABLE=true "$@") > "$OUT/$side/$name.txt" 2>&1; then
      echo "$name: fails on the libraries of $side: $(tail -3 "$OUT/$side/$name.txt")"
      failed=1
      return 0
    fi
    if ! cat "$SCRATCH/$name-$side"/loader.* | grep -oE 'calling init: .*/libLLVM\.so\.20\.1' |
      grep -q " $libraries/"; then
      echo "$name: does not take the libraries of $side"
      failed=1
    fi
  done
  if cmp -s "$OUT/apt/$name.txt" "$OUT/build/$name.txt"; then
    echo "$name: the same, $(wc -l < "$OUT/build/$name.txt") lines"
  else
    echo "$name: something else"
    diff "$OUT/apt/$name.txt" "$OUT/build/$name.txt" | head -10
    failed=1
  fi
}

lookup() {
  local package file side missing=() programs=0
  mkdir "$SCRATCH/ubuntu"
  (cd "$SCRATCH/ubuntu" && apt-get download -q "${UBUNTU[@]/%//noble-updates}" > /dev/null &&
    for package in *.deb; do dpkg -x "$package" .; done)
  while read -r file; do
    # A script, or a program that takes neither library.
    "$LLVM/bin/llvm-readelf" -d "$file" 2> /dev/null |
      grep -qE 'NEEDED.*lib(LLVM|clang-cpp)\.so\.20\.1' || continue
    programs=$((programs + 1))
    for side in "$LLVM" "$BUILD"; do
      # Their other libraries may not be here: those are missing on both sides.
      LD_LIBRARY_PATH="$side/lib" ldd -r "$file" 2>&1 |
        { grep -oE '(undefined )?symbol:? [^ ,]+' || true; } | sort -u \
        > "$SCRATCH/missing-$(basename "$side")"
    done
    if ! cmp -s "$SCRATCH/missing-$(basename "$LLVM")" "$SCRATCH/missing-$(basename "$BUILD")"; then
      missing+=("$(basename "$file")")
    fi
  done < <(find "$SCRATCH/ubuntu" -type f \( -perm -u+x -o -name '*.so*' \))
  echo "lookup: ${#missing[@]} of $programs programs and libraries of Ubuntu miss a symbol" \
    "${missing[@]}"
  [[ "$programs" -gt 50 && "${#missing[@]}" == 0 ]] || failed=1
}

compare() { # <build> <directory>
  local compiler level options
  BUILD=$(readlink -f "$1")
  mkdir -p "$2"
  OUT=$(readlink -f "$2")
  SCRATCH=$(mktemp -d)
  trap 'rm -rf "$SCRATCH"' EXIT
  failed=0
  "$LLVM/bin/clang++" -O0 -Xclang -disable-O0-optnone -fno-discard-value-names -emit-llvm -c \
    "$SOURCES/sample.cpp" -o "$SCRATCH/sample.bc"
  "$LLVM/bin/clang" --target=spir64-unknown-unknown -x cl -cl-std=CL2.0 -O1 -emit-llvm -c -o \
    "$SCRATCH/kernel.bc" - <<< 'float f(float x) { return x * x + 1; }
kernel void work(global float* a, int n) { for (int i = 0; i < n; i++) a[i] = f(a[i]) * i; }'
  # shellcheck disable=SC2046
  for compiler in g++ "$LLVM/bin/clang++"; do
    for level in -O0 -O2; do
      options=($("$LLVM/bin/llvm-config" --cxxflags) "$level" -fPIC -shared -w)
      "$compiler" "${options[@]}" "$SOURCES/pass_plugin.cpp" -o "$SCRATCH/passes.so"
      "$compiler" "${options[@]}" "$SOURCES/clang_plugin.cpp" -o "$SCRATCH/matchers.so"
      client "passes-$(basename "$compiler")$level" "$LLVM/bin/opt" \
        -load-pass-plugin "$SCRATCH/passes.so" "-passes=function(mem2reg),clients" -clients-detail=many \
        -clients-words=one,two -disable-output "$SCRATCH/sample.bc"
      client "matchers-$(basename "$compiler")$level" "$LLVM/bin/clang++" -fsyntax-only \
        "-fplugin=$SCRATCH/matchers.so" "$SOURCES/sample.cpp"
    done
  done
  gcc -O1 "$SOURCES/render.c" -o "$SCRATCH/render" -lOSMesa
  gcc -O1 "$SOURCES/compute.c" -o "$SCRATCH/compute" -lOpenCL
  client render "$SCRATCH/render"
  client compute "$SCRATCH/compute"
  # shellcheck disable=SC2016
  client spirv sh -c 'llvm-spirv-20 "$1" -o kernel.spv && sha256sum kernel.spv &&
    llvm-spirv-20 -r kernel.spv -o back.bc && llvm-spirv-20 -to-text kernel.spv -o - &&
    /usr/lib/llvm-20/bin/llvm-dis back.bc -o -' sh "$SCRATCH/kernel.bc"
  lookup
  return "$failed"
}

case "${1:?usage: clients.sh install | compare <build> <directory>}" in
  install) install_packages ;;
  compare)
    mkdir -p "$3"
    compare "$2" "$3" | tee "$3/clients.txt"
    ;;
  *) echo "clients: unknown command $1" >&2; exit 2 ;;
esac
