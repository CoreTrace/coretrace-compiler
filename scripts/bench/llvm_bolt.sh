#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# What BOLT adds to the shared libraries of LLVM 20.1.8 that llvm_recipe.sh builds with a profile.
# BOLT rewrites machine code that is already linked, in the order that programs run it: first the
# functions that run, then, in each, the blocks that do. An experiment; nothing here is installed
# or published. In order, as root, in a container of the image of Ubuntu 24.04 that benchmarks.yml
# names for it:
#
#   llvm_bolt.sh prepare                      what llvm_pgo.sh installs, and BOLT 20.1.8
#   llvm_bolt.sh stand_in <build>             for a trial, apt.llvm.org's libraries linked again
#   llvm_bolt.sh count <work> <build>         the libraries of <build>, to count what they run
#   llvm_bolt.sh train <work> [<every>]       with them, clang compiles what llvm_pgo.sh trains with
#   llvm_bolt.sh order <work> <build> <directory>   the libraries in that order, stripped
#   llvm_bolt.sh try <work> <build> <directory>     clang with each: both compile the same sources
#
# <build> has lib/ and bin/clang-20. Its libraries are linked with --emit-relocs: BOLT moves
# functions only where it is told of every address that the code holds.
#
# LLVM's own build does this to its shared libraries from LLVM 21 on, CLANG_BOLT in
# clang/tools/driver/CMakeLists.txt; that of LLVM 20 does it to clang alone. The options are the
# same, but for two: -update-debug-sections, as there is no debug information, and -use-gnu-stack,
# which takes the place of the header that asks for a stack no code can run from.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LLVM=/usr/lib/llvm-20
PACKAGE='1:20.1.8~++20250804090239+87f0227cb601-1~exp1~20250804210352.139'
LIBRARIES=(libLLVM.so.20.1 libclang-cpp.so.20.1)

measured() { "$HERE/llvm_pgo.sh" measured "$@"; }

prepare() {
  "$HERE/llvm_pgo.sh" prepare
  bash "$HERE/../ci/install-llvm-apt.sh" 20 "bolt-20=$PACKAGE" "libbolt-20-dev=$PACKAGE"
}

# The static libraries of the packages hold the objects that their shared ones are linked from.
stand_in() { # <build>
  local objects options
  bash "$HERE/../ci/install-llvm-apt.sh" 20 "libpolly-20-dev=$PACKAGE"
  mkdir -p "$1/lib" "$1/bin"
  echo 'LLVM_20.1 { global: *; };' > "$1/versions.txt"
  options=(-fuse-ld=gold -shared "-Wl,--emit-relocs,--strip-debug,--version-script=$1/versions.txt")
  # Not those whose symbols the shared library lacks: they are of programs, or of no target.
  mapfile -t objects < <(find "$LLVM/lib" -name 'libLLVM*.a' -o -name 'libPolly*.a' |
    grep -vE 'libLLVM(Testing|BOLT|CFIVerify|Debuginfod|Diff|Exegesis|OptDriver|TableGen)' | sort)
  # shellcheck disable=SC2046
  "$LLVM/bin/clang++" "${options[@]}" -Wl,-z,defs,-soname,libLLVM.so.20.1 -Wl,--whole-archive \
    "${objects[@]}" -Wl,--no-whole-archive $("$LLVM/bin/llvm-config" --link-static --system-libs) \
    -lffi -ledit -o "$1/lib/libLLVM.so.20.1"
  # Not those of the other programs, clang-tidy's and clangd's.
  mapfile -t objects < <(find "$LLVM/lib" -name 'libclang[A-Z]*.a' | grep -vE "$(printf '%s' \
    'libclang(Tidy|Daemon|Doc|Query|Move|Handle|IncludeCleaner|IncludeFixer|ReorderFields' \
    '|ApplyReplacements|ChangeNamespace)')" | sort)
  "$LLVM/bin/clang++" "${options[@]}" -Wl,-soname,libclang-cpp.so.20.1 -Wl,--whole-archive \
    "${objects[@]}" -Wl,--no-whole-archive -L"$1/lib" -l:libLLVM.so.20.1 \
    -o "$1/lib/libclang-cpp.so.20.1"
  cp -L "$LLVM/bin/clang" "$1/bin/clang-20"
  "$1/bin/clang-20" --version
}

count() { # <work> <build>
  local library
  mkdir -p "$1/counting/lib" "$1/counting/bin" "$1/counts"
  # Its libraries are those beside it.
  cp "$2/bin/clang-20" "$1/counting/bin/"
  for library in "${LIBRARIES[@]}"; do
    measured "$1" "count-$library" "$LLVM/bin/llvm-bolt" "$2/lib/$library" -instrument \
      "--instrumentation-file=$1/counts/$library" --instrumentation-file-append-pid \
      -o "$1/counting/lib/$library"
  done
  "$1/counting/bin/clang-20" --version
}

compile_with() { # <work> <name> <build> <every>
  # The headers of Clang are those of the packages, the same: they have the sanitizers' as well.
  measured "$1" "$2" python3 -I -B "$HERE/pgo_train.py" train --clang "$3/bin/clang-20" \
    --resource-dir "$LLVM/lib/clang/20" --sources "$1/training-sources" \
    --llvm-build "$1/instrumented" --out "$1/$2" --every "$4"
}

train() { # <work> [<every>]
  local library
  python3 -I -B "$HERE/pgo_train.py" fetch --sources "$1/training-sources"
  ln -sfn "$1/llvm-project" "$1/training-sources/llvm"
  # The headers that the build generates, which LLVM's own sources read.
  "$HERE/llvm_pgo.sh" configure "$1" instrumented > "$1/facts/configure-headers.txt"
  measured "$1" generate-headers \
    ninja -C "$1/instrumented" clang-tablegen-targets intrinsics_gen
  compile_with "$1" training "$1/counting" "${2:-1}"
  for library in "${LIBRARIES[@]}"; do
    echo "$library: $(find "$1/counts" -name "$library.*" | wc -l) processes," \
      "$(du -cm "$1/counts/$library".* | tail -1 | cut -f1) MiB of counts" |
      tee -a "$1/facts/costs.txt"
    measured "$1" "merge-$library" "$LLVM/bin/merge-fdata" "$1/counts/$library".* \
      -o "$1/$library.fdata"
  done
}

# What a program sees of a library before any of its code runs.
seen_by_programs() { # <library>
  # BOLT gives an absolute address to _end, the linker's mark, which each program has of its own.
  nm -D "$1" | awk '{ print ($NF ~ /^_end@/ ? "-" : $(NF - 1)), $NF }' | sort
  readelf -dW "$1" | grep -oE '\((NEEDED|SONAME|RPATH|RUNPATH|FLAGS|FLAGS_1)\).*'
  readelf -VW "$1" | grep -oE 'Name: .*' | sort
  # Its stack must not become one that code can run from, nor its code one that can be written.
  readelf -lW "$1" | awk '$1 == "GNU_STACK" { print $1, $7, $8 } $1 == "LOAD" && /RWE/'
}

segments_of() { readelf -lW "$1" | grep LOAD; } # <library>

order() { # <work> <build> <directory>
  local library
  mkdir -p "$1/ordered" "$3/lib" "$3/bin" "$3/facts"
  for library in "${LIBRARIES[@]}"; do
    measured "$1" "order-$library" "$LLVM/bin/llvm-bolt" "$2/lib/$library" \
      -data "$1/$library.fdata" -reorder-blocks=ext-tsp -reorder-functions=cdsort \
      -split-functions -split-all-cold -split-eh -dyno-stats -o "$1/ordered/$library"
    # As dh_strip does, but by LLVM's strip: GNU's lays out the segments of a file again.
    "$LLVM/bin/llvm-strip" --strip-unneeded --remove-section=.comment \
      -o "$3/lib/$library" "$1/ordered/$library"
    grep -E 'BOLT-(INFO|WARNING|ERROR)' "$1/facts/order-$library.log" | tail -40
    diff <(seen_by_programs "$2/lib/$library") <(seen_by_programs "$3/lib/$library")
    diff <(segments_of "$1/ordered/$library") <(segments_of "$3/lib/$library")
  done
  cp "$2/bin/clang-20" "$3/bin/"
  {
    "$3/bin/clang-20" --version
    (cd "$3" && sha256sum bin/* lib/* && stat -c '%s bytes %n' bin/* lib/*)
  } | tee "$1/facts/package.txt"
  cp -r "$1/facts/." "$3/facts/"
}

try() { # <work> <build> <directory>
  compile_with "$1" try-before "$2" 5
  compile_with "$1" try-after "$3" 5
  compile_with "$1" try-before-again "$2" 5
  cp "$1/facts/"{costs.txt,try-*.log} "$3/facts/"
}

command="${1:?usage: llvm_bolt.sh prepare | stand_in <build> | count|train|order|try <work> ...}"
shift
case "$command" in
  prepare | stand_in | count | train | order | try) "$command" "$@" ;;
  *) echo "llvm_bolt: unknown command $command" >&2; exit 2 ;;
esac
