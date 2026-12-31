#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# LLVM 20.1.8 for Linux x86_64 as apt.llvm.org builds it for Ubuntu 24.04, but with a profile (PGO)
# and ThinLTO: the two shared libraries that compilerlib links with, and clang. An experiment, for
# the campaigns b9; nothing here is installed or published. In order, as root, in a container of
# the image of Ubuntu 24.04 that benchmarks.yml names:
#
#   llvm_pgo.sh prepare                      the packages it builds with, all of pinned versions
#   llvm_pgo.sh sources <work>               the sources of LLVM, with apt.llvm.org's patches
#   llvm_pgo.sh configure <work> instrumented
#   llvm_pgo.sh build <work> instrumented    a clang that counts what it runs
#   llvm_pgo.sh train <work>                 <work>/training/llvm.profdata, by pgo_train.py
#   llvm_pgo.sh configure <work> optimized [<profile>]
#   llvm_pgo.sh foretell <work> <build>      builds one object in 30, for the time of all of them
#   llvm_pgo.sh build <work> optimized
#   llvm_pgo.sh package <work> <directory>   what was built, stripped, and what it cost
#
# Then, to check what was packaged, and never part of it:
#   llvm_pgo.sh symbols <work> <directory>   what each module says of the symbols it defines
#   llvm_pgo.sh testers <work> <directory>   c-index-test and its libclang, of the same build
#
# Each step leaves in <work>/facts its log, its time, its largest process, and the least memory
# and disk that it left.
#
# The recipe of apt.llvm.org is debian/rules in its source package. What is kept: the sources and
# the patches; the packages of Ubuntu 24.04 and the compiler, a clang 20.1.8 (there, the one that
# the build makes first); the options of the compiler, those of dpkg-buildflags included (-O2,
# frame pointers, stack protector, _FORTIFY_SOURCE=3, control-flow protection); the options of
# CMake, for all that ends in these files: targets, defaults of the driver, RTTI, dump functions,
# Polly, optional dependencies, names of the libraries. What differs:
#   the profile and ThinLTO, which are the point
#   the linker: lld, where apt.llvm.org has GNU gold; ThinLTO needs one of LLVM's
#   the relative relocations are packed (DT_RELR), as Fedora's: a loader reads the whole table when
#     a program starts, and 14 of its 15 MiB are these. It takes glibc 2.36, and both libraries
#     already ask for 2.38
#   no debug information (-g0 for -g1): apt.llvm.org moves it to packages of its own
#   the name of the vendor in clang's version, so that one build is not taken for the other
#   only LLVM, Clang and Polly are configured: no other project is part of these files
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
VERSION=20.1.8
PACKAGE='1:20.1.8~++20250804090239+87f0227cb601-1~exp1~20250804210352.139'
# The archive of the LLVM project. apt.llvm.org's has the same files, but for a few that no build
# reads: .gitignore, the web pages, and the line endings of a test.
SOURCES="https://github.com/llvm/llvm-project/releases/download/llvmorg-$VERSION/llvm-project-$VERSION.src.tar.xz"
SOURCES_DIGEST=6898f963c8e938981e6c4a302e83ec5beb4630147c7311183cf61069af16333d
RECIPE="https://apt.llvm.org/noble/pool/main/l/llvm-toolchain-20/llvm-toolchain-20_${PACKAGE#1:}.debian.tar.xz"
RECIPE_DIGEST=0b5904203c63eaec61d874a3735d88177241c30e5e834bff673fd40d7aaf914c
SNAPSHOT=https://snapshot.ubuntu.com/ubuntu/20261228T000000Z
LLVM=/usr/lib/llvm-20

prepare() {
  # The archive of Ubuntu as it was at that date. Its packages are signed: the first ones can do
  # without the certificates that they bring.
  sed -i -E "s|^URIs: .*|URIs: $SNAPSHOT/|" /etc/apt/sources.list.d/ubuntu.sources
  export DEBIAN_FRONTEND=noninteractive
  apt-get -o Acquire::https::Verify-Peer=false update
  apt-get -o Acquire::https::Verify-Peer=false install -y --no-install-recommends ca-certificates
  apt-get install -y --no-install-recommends build-essential dpkg-dev autotools-dev lsb-release \
    cmake ninja-build python3 curl patch xz-utils zstd time jq \
    libedit-dev libffi-dev libxml2-dev zlib1g-dev libzstd-dev libcurl4-openssl-dev libpfm4-dev \
    libncurses-dev
  bash "$HERE/../ci/install-llvm-apt.sh" 20 "clang-20=$PACKAGE" "llvm-20=$PACKAGE" \
    "llvm-20-dev=$PACKAGE" "lld-20=$PACKAGE" "libclang-20-dev=$PACKAGE" \
    "libclang-rt-20-dev=$PACKAGE"
}

fetch() { # <url> <digest> <file>
  curl -fsSL --retry 5 --retry-all-errors -o "$3" "${1//+/%2B}"
  echo "$2  $3" | sha256sum -c --quiet -
}

sources() { # <work>
  local patch
  mkdir -p "$1/llvm-project" "$1/recipe" "$1/facts"
  fetch "$SOURCES" "$SOURCES_DIGEST" "$1/sources.tar.xz"
  fetch "$RECIPE" "$RECIPE_DIGEST" "$1/recipe.tar.xz"
  tar -xf "$1/sources.tar.xz" -C "$1/llvm-project" --strip-components=1
  tar -xf "$1/recipe.tar.xz" -C "$1/recipe"
  rm "$1/sources.tar.xz" "$1/recipe.tar.xz"
  grep -vE '^\s*(#|$)' "$1/recipe/debian/patches/series" | while read -r patch _; do
    # Its files are only in apt.llvm.org's archive: tests of the packages.
    [[ "$patch" == lldb/test-disable-lldb-i386.diff ]] && continue
    patch -d "$1/llvm-project" -p1 --batch --forward --quiet \
      -i "$1/recipe/debian/patches/$patch"
  done
  dpkg-query -W -f '${Package} ${Version}\n' | sort > "$1/facts/packages.txt"
}

configure() { # <work> instrumented|optimized [<profile>]
  local work="$1" kind="$2" compiler linker options
  # As debian/rules asks dpkg for them, and changes them.
  export DEB_BUILD_MAINT_OPTIONS='reproducible=-fixfilepath,-fixdebugpath optimize=-lto'
  export DEB_CFLAGS_MAINT_STRIP='-g -O2' DEB_CXXFLAGS_MAINT_STRIP='-g -O2'
  compiler="-Wno-unused-command-line-argument $(dpkg-buildflags --get CPPFLAGS)"
  linker="$(dpkg-buildflags --get LDFLAGS | sed 's/-Wl,-Bsymbolic-functions//') -Wl,--build-id"
  linker+=" -Wl,-z,pack-relative-relocs"
  options=(
    -DCMAKE_BUILD_TYPE=RelWithDebInfo
    "-DCMAKE_C_FLAGS=$(dpkg-buildflags --get CFLAGS) $compiler"
    "-DCMAKE_CXX_FLAGS=$(dpkg-buildflags --get CXXFLAGS) $compiler"
    '-DCMAKE_C_FLAGS_RELWITHDEBINFO=-O2 -DNDEBUG -g0'
    '-DCMAKE_CXX_FLAGS_RELWITHDEBINFO=-O2 -DNDEBUG -g0'
    "-DCMAKE_SHARED_LINKER_FLAGS=$linker" "-DCMAKE_MODULE_LINKER_FLAGS=$linker"
    "-DCMAKE_EXE_LINKER_FLAGS=$linker"
    -DCMAKE_INSTALL_PREFIX="$LLVM" -DLLVM_VERSION_SUFFIX= -DENABLE_LINKER_BUILD_ID=ON
    -DLLVM_ENABLE_PIC=ON -DLLVM_ENABLE_RTTI=ON -DLLVM_ENABLE_DUMP=ON -DLLVM_ENABLE_FFI=ON
    -DLLVM_ENABLE_LIBPFM=ON -DLLVM_USE_PERF=ON -DLLVM_ENABLE_Z3_SOLVER=OFF
    -DLLVM_ENABLE_CURL=FORCE_ON -DLLVM_ENABLE_LIBXML2=FORCE_ON -DLLVM_ENABLE_ZLIB=FORCE_ON
    -DLLVM_ENABLE_ZSTD=FORCE_ON
    -DLLVM_USE_RELATIVE_PATHS_IN_FILES=ON -DLLVM_LINK_LLVM_DYLIB=ON -DCLANG_LINK_CLANG_DYLIB=ON
    -DLLVM_POLLY_LINK_INTO_TOOLS=ON -DLIBCLANG_LIBRARY_VERSION=1
    -DCLANG_FORCE_MATCHING_LIBCLANG_SOVERSION=ON
    -DCLANG_DEFAULT_PIE_ON_LINUX=ON -DCLANG_DEFAULT_LINKER=ld -DCLANG_DEFAULT_RTLIB=libgcc
    -DCLANG_SYSTEMZ_DEFAULT_ARCH=z13
    # From here on, what differs.
    -DCMAKE_C_COMPILER="$LLVM/bin/clang" -DCMAKE_CXX_COMPILER="$LLVM/bin/clang++"
    -DCMAKE_AR="$LLVM/bin/llvm-ar" -DCMAKE_RANLIB="$LLVM/bin/llvm-ranlib"
    -DLLVM_USE_LINKER=lld -DLLVM_PARALLEL_LINK_JOBS=1
    -DPACKAGE_VENDOR=CoreTrace '-DCLANG_REPOSITORY_STRING=87f0227cb601, PGO and ThinLTO'
    -DLLVM_INCLUDE_TESTS=OFF -DLLVM_INCLUDE_BENCHMARKS=OFF -DLLVM_INCLUDE_EXAMPLES=OFF
  )
  case "$kind" in
    # The counters are those of the code: only the registration of the targets tells how many
    # there are.
    instrumented)
      options+=(-DLLVM_ENABLE_PROJECTS=clang -DLLVM_TARGETS_TO_BUILD=X86
        -DLLVM_BUILD_INSTRUMENTED=IR -DLLVM_VP_COUNTERS_PER_SITE=8)
      ;;
    optimized)
      options+=('-DLLVM_ENABLE_PROJECTS=clang;polly' -DLLVM_TARGETS_TO_BUILD=all
        '-DLLVM_EXPERIMENTAL_TARGETS_TO_BUILD=M68k;Xtensa' -DLLVM_ENABLE_LTO=Thin)
      if [[ -n "${3:-}" ]]; then
        test -s "$3"
        options+=(-DLLVM_PROFDATA_FILE="$(readlink -f "$3")")
      fi
      ;;
    *) echo "llvm_pgo: unknown build $kind" >&2; return 2 ;;
  esac
  # As debhelper does before it configures: this one names the vendor of the default target "pc",
  # where the one of LLVM says "unknown".
  cp /usr/share/misc/config.guess "$work/llvm-project/llvm/cmake/"
  rm -rf "${work:?}/$kind"
  measured "$work" "configure-$kind" \
    cmake -S "$work/llvm-project/llvm" -B "$work/$kind" -G Ninja "${options[@]}"
  cp "$work/$kind/CMakeCache.txt" "$work/facts/cache-$kind.txt"
}

# Runs a command, its output in a log, and says what it used.
measured() { # <work> <name> <command>...
  local facts="$1/facts" name="$2" sampler status=0 said=0
  shift 2
  # Now and then in the log of the job as well: a machine that dies takes the files with it.
  while sleep 5; do
    echo "$(awk '/^MemAvailable/ {print int($2 / 1024)}' /proc/meminfo)" \
      "$(df -m --output=avail "$facts" | tail -1)" | tee "$facts/$name.last"
    if ((SECONDS / 120 > said)); then
      said=$((SECONDS / 120))
      echo "$name, $((SECONDS / 60)) min: $(tr -s ' ' < "$facts/$name.last") MiB of memory and of" \
        "disk left; $(tail -1 "$facts/$name.log" | cut -c1-90)" >&2
    fi
  done > "$facts/$name.samples" &
  sampler=$!
  /usr/bin/time -v -o "$facts/$name.time" "$@" > "$facts/$name.log" 2>&1 || status=$?
  kill "$sampler"
  wait "$sampler" 2> /dev/null || true
  if [[ "$status" != 0 ]]; then
    tail -60 "$facts/$name.log"
    return "$status"
  fi
  echo "$name: $(awk -F': ' '
    /Elapsed/ { split($0, part, "m:ss): "); wall = part[2] }
    /User time/ { cpu += $2 }
    /System time/ { cpu += $2 }
    /Maximum resident/ { largest = $2 / 1048576 }
    END { printf "%s, %.0f s of CPU, largest process %.1f GiB", wall, cpu, largest }
  ' "$facts/$name.time"), at least $(awk '
    NR == 1 || $1 < memory { memory = $1 }
    NR == 1 || $2 < disk { disk = $2 }
    END { printf "%.1f GiB of memory and %.1f GiB of disk left", memory / 1024, disk / 1024 }
  ' "$facts/$name.samples")" | tee -a "$facts/costs.txt"
}

targets_of() { # <build>
  echo clang
  [[ "$1" == instrumented ]] || printf '%s\n' LLVM clang-cpp install-llvm-headers \
    install-clang-headers install-clang-resource-headers
}

foretell() { # <work> <build>
  local work="$1" kind="$2" objects sample
  mapfile -t sample < <(targets_of "$kind")
  objects=$(ninja -C "$work/$kind" -n "${sample[@]}" |
    sed -nE 's/^\[[0-9]+\/[0-9]+\] Building C(XX)? object (.*)$/\2/p')
  mapfile -t sample < <(awk 'NR % 30 == 1' <<< "$objects")
  LLVM_PROFILE_FILE=/dev/null measured "$work" "foretell-$kind" \
    ninja -C "$work/$kind" "${sample[@]}"
  # The generated headers that these objects need are nearly all of them: they count as they are.
  awk -v all="$(wc -l <<< "$objects")" -v some="${#sample[@]}" -v cpus="$(nproc)" \
    -v kind="$kind" '
      $4 ~ /\.(c|cpp)\.o$/ && FNR > 1 { of[$4] = $2 - $1 }
      FNR > 1 && $4 !~ /\.(c|cpp)\.o$/ && !($5 in seen) { seen[$5]; rest += $2 - $1 }
      END {
        while ((getline object < "/dev/stdin") > 0) time += of[object]
        printf "%s: %d objects, %.1f s each on average over %d; all of them, at %d at once: " \
          "%.0f min, and %.0f min for what is generated first\n", kind, all,
          time / some / 1000, some, cpus, time / some * all / cpus / 60000, rest / cpus / 60000
      }' "$work/$kind/.ninja_log" <<< "$(printf '%s\n' "${sample[@]}")" |
    tee -a "$work/facts/costs.txt"
}

build() { # <work> <build>
  local work="$1" kind="$2" targets
  mapfile -t targets < <(targets_of "$kind")
  # The tools of an instrumented build count as well, while it runs them: not for the profile.
  LLVM_PROFILE_FILE=/dev/null DESTDIR="$work/installed" \
    measured "$work" "build-$kind" ninja -C "$work/$kind" "${targets[@]}"
  cp "$work/$kind/.ninja_log" "$work/facts/ninja-$kind.txt"
  echo "$kind: $(du -sm "$work/$kind" | cut -f1) MiB of build tree" |
    tee -a "$work/facts/costs.txt"
}

train() { # <work>
  local work="$1"
  python3 -I -B "$HERE/pgo_train.py" fetch --sources "$work/training-sources"
  ln -sfn "$work/llvm-project" "$work/training-sources/llvm"
  # The headers of Clang are those of the packages, the same: they have the sanitizers' as well.
  measured "$work" train python3 -I -B "$HERE/pgo_train.py" train \
    --clang "$work/instrumented/bin/clang" --profdata "$LLVM/bin/llvm-profdata" \
    --resource-dir "$LLVM/lib/clang/20" \
    --sources "$work/training-sources" --llvm-build "$work/instrumented" --out "$work/training"
  "$LLVM/bin/llvm-profdata" show --topn=20 "$work/training/llvm.profdata" \
    > "$work/facts/profile.txt"
  cp "$work/training/training.json" "$work/facts/"
}

package() { # <work> <directory>
  local work="$1" out="$2" file
  mkdir -p "$out/lib" "$out/bin"
  for file in lib/libLLVM.so.20.1 lib/libclang-cpp.so.20.1 bin/clang-20; do
    # As dh_strip does.
    "$LLVM/bin/llvm-strip" --strip-unneeded --remove-section=.comment -o "$out/$file" \
      "$(readlink -f "$work/optimized/$file")"
  done
  {
    # What a profile that no longer fits its code would show.
    echo "functions whose profile is of other code:" \
      "$(grep -c 'hash mismatch\|profile-instr-out-of-date' "$work/facts/build-optimized.log" || true)"
    "$out/bin/clang-20" --version
    (cd "$out" && sha256sum bin/* lib/* && stat -c '%s bytes %n' bin/* lib/*)
    echo "compressed: $(tar -C "$out" -c bin lib | zstd -19 -T0 -q | wc -c) bytes"
  } | tee "$work/facts/package.txt"
  # The headers it was built with, against those of apt.llvm.org's packages, which its users keep.
  {
    diff -rq "$work/installed$LLVM/include/llvm" /usr/include/llvm-20/llvm
    diff -rq "$work/installed$LLVM/include/llvm-c" /usr/include/llvm-c-20/llvm-c
    diff -rq "$work/installed$LLVM/include/clang" "$LLVM/include/clang"
    diff -rq "$work/installed$LLVM/include/clang-c" "$LLVM/include/clang-c"
    diff -rq "$work/installed$LLVM/lib/clang/20/include" "$LLVM/lib/clang/20/include"
  } > "$work/facts/headers.diff" || true
  echo "headers that differ from those of apt.llvm.org: $(wc -l < "$work/facts/headers.diff")"
  head -20 "$work/facts/headers.diff"
  cp -r "$work/facts" "$out/"
}

# One line for each symbol and what its modules say of it, with their number, in <library>.txt. With
# an O, the linker may leave it out of the table of symbols: every program that uses it has it too.
symbols() { # <work> <directory>
  local library trees file
  mkdir -p "$2"
  for library in libLLVM libclang-cpp; do
    trees=("$1/optimized/lib" "$1/optimized/tools/polly/lib")
    [[ "$library" == libLLVM ]] || trees=("$1/optimized/tools/clang/lib")
    find "${trees[@]}" -name '*.o' | sort | while read -r file; do
      # The others are written in assembly.
      if [[ "$(head -c 2 "$file")" == BC ]]; then
        "$LLVM/bin/llvm-lto2" dump-symtab "$file"
      else
        echo "not of bitcode: $file" >&2
      fi
    done | awk '$1 ~ /^[DHP]-[-CWIOTX]+$/ { print $1, $2 }' | LC_ALL=C sort | uniq -c \
      > "$2/$library.txt"
    wc -l "$2/$library.txt"
  done
}

testers() { # <work> <directory>
  local file
  measured "$1" build-testers ninja -C "$1/optimized" libclang c-index-test
  mkdir -p "$2/bin" "$2/lib"
  cp "$1/optimized/bin/c-index-test" "$2/bin/"
  file=$("$LLVM/bin/llvm-readelf" -d "$2/bin/c-index-test" | grep -oE 'libclang-20\.so[.0-9]*')
  cp -L "$1/optimized/lib/$file" "$2/lib/"
  "$LLVM/bin/llvm-strip" --strip-unneeded "$2/bin/c-index-test" "$2/lib/$file"
}

# measured is there for llvm_recipe.sh.
command="${1:?usage: llvm_pgo.sh prepare | sources|configure|foretell|build|train|package|symbols|testers <work> ...}"
shift
case "$command" in
  prepare | sources | configure | foretell | build | train | package | symbols | testers | measured)
    "$command" "$@"
    ;;
  *) echo "llvm_pgo: unknown command $command" >&2; exit 2 ;;
esac
