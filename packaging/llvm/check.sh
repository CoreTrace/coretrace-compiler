#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Installs the packages of build.sh, uses them, updates them and removes them, and fails if they
# do anything that they should not. As root, in a container of Ubuntu that is thrown away:
#
#   check.sh clean <packages> <results>    where no LLVM is installed, from Ubuntu's archive alone
#   check.sh beside <packages> <results>   beside the packages of LLVM that apt.llvm.org gives,
#                                          which cmake, ninja and install-llvm-apt.sh installed
#
# <packages> is a directory with the index of `build.sh repository`, and two revisions of each.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: check.sh clean|beside <packages> <results>}
PACKAGES=$(readlink -f "$2")
mkdir -p "$3"
OUT=$(readlink -f "$3")
SCRATCH=$(mktemp -d)
NAME=$(sed -n 's/^Package: \(coretrace-llvm-[0-9]*\)-libs$/\1/p' "$PACKAGES/Packages" | head -1)
MAJOR=${NAME##*-}
PREFIX=/usr/lib/$NAME
LIBS=$NAME-libs
CLANG=coretrace-clang-$MAJOR
DEV=$NAME-dev
SOURCES=/etc/apt/sources.list.d/coretrace-trial.list
mapfile -t VERSIONS < <(sed -n "/^Package: $LIBS\$/,/^\$/s/^Version: //p" "$PACKAGES/Packages" | sort -V)
OLD=${VERSIONS[0]}
NEW=${VERSIONS[1]}
export DEBIAN_FRONTEND=noninteractive

step() { printf '\n== %s\n' "$*"; }
ok() { echo "ok: $*"; }
fail() {
  echo "FAILED: $*" >&2
  exit 1
}

install_packages() { apt-get install -y --no-install-recommends "$@" >> "$OUT/apt.log" 2>&1; }

# The image may be older than the archive: what an update brings is not to be told from ours.
update_system() {
  apt-get update > "$OUT/apt.log" 2>&1
  apt-get dist-upgrade -y >> "$OUT/apt.log" 2>&1
}

# Every file of the system and what it holds, but for what apt and dpkg note down, and our results.
state() { # <file>
  local skip=(-path /proc -o -path /sys -o -path /dev -o -path /tmp -o -path /run -o -path /root
    -o -path "$OUT" -o -path "$PACKAGES"
    -o -path /var/cache -o -path /var/log -o -path /var/lib/apt -o -path /var/lib/dpkg
    -o -path /etc/apt/sources.list.d)
  {
    find / -xdev \( "${skip[@]}" \) -prune -o -type d -printf '%p/ %m\n' \
      -o -type l -printf '%p -> %l\n'
    find / -xdev \( "${skip[@]}" \) -prune -o -type f -exec sha256sum {} +
  } | sort > "$1"
}

same_state() { # <before> <after> <when>
  diff "$1" "$2" > "$OUT/left.diff" || {
    head -20 "$OUT/left.diff"
    fail "$3: the system is not as it was"
  }
  ok "$3: the $(wc -l < "$1") files and directories of the system are as they were"
}

# Files of packages that are not those of the packages. Images leave most documentation out.
changed() { dpkg --verify "$@" | grep -v '^missing .*/usr/share/\(doc\|man\)/' || true; }

nothing_changed() { # <package>...
  [[ -z "$(changed "$@")" ]] || fail "changed: $(changed "$@")"
  ok "every file of $* is that of the package"
}

# Where the loader finds the libraries of a program that runs.
loaded_by() { # <command>...
  local trace="$SCRATCH/loader"
  rm -f "${trace:?}".*
  LD_DEBUG=files LD_DEBUG_OUTPUT="$trace" "$@" > /dev/null
  cat "$trace".* | sed -n 's/.*calling init: //p' | grep -E '/lib(LLVM|clang-cpp)' |
    xargs -r readlink -f | sort -u
}

loads_from() { # <directory> <command>...
  local directory="$1" libraries
  shift
  libraries=$(loaded_by "$@")
  [[ "$(wc -l <<< "$libraries")" == 2 && "$(grep -c "^$directory/" <<< "$libraries")" == 2 ]] ||
    fail "$1 loads $libraries"
  ok "$(basename "$1") loads $(paste -sd' ' <<< "$libraries")"
}

versions_are() { # <version>
  dpkg-query -W -f '${Package} ${Version}\n' 'coretrace-*' | tee -a "$OUT/versions.txt"
  [[ -z "$(dpkg-query -W -f '${db:Status-Abbrev} ${Version}\n' 'coretrace-*' |
    grep '^i' | grep -vF " $1")" ]] || fail "not all at version $1"
}

clang_works() { # <clang> <label> [<option>...]
  local way clang="$1" label="$2"
  shift 2
  cat > "$SCRATCH/a.c" <<'END'
#include <immintrin.h>
#include <stdio.h>
int main(void) {
  __m128i sum = _mm_add_epi32(_mm_set1_epi32(40), _mm_set1_epi32(2));
  printf("%d\n", _mm_cvtsi128_si32(sum));
  return 0;
}
END
  cat > "$SCRATCH/b.cpp" <<'END'
#include <algorithm>
#include <iostream>
#include <stdexcept>
#include <vector>
int main() {
  std::vector<int> values{3, 1, 2};
  std::sort(values.begin(), values.end());
  try {
    throw std::runtime_error("caught");
  } catch (const std::exception &error) {
    std::cout << error.what() << ' ' << values.front() << values.back() << '\n';
  }
}
END
  for way in -O0 "-O2 -g" "-O2 -fPIC -fstack-protector-strong"; do
    # shellcheck disable=SC2086
    "$clang" $way "$@" "$SCRATCH/a.c" -o "$SCRATCH/a"
    # shellcheck disable=SC2086
    "${clang/clang/clang++}" $way "$@" -std=c++20 "$SCRATCH/b.cpp" -o "$SCRATCH/b"
    [[ "$("$SCRATCH/a")" == 42 && "$("$SCRATCH/b")" == "caught 13" ]] || fail "$label: wrong output"
  done
  ok "$label compiles and links C and C++, and the programs run"
}

add_our_packages() {
  echo "deb [trusted=yes] file:$PACKAGES ./" > "$SOURCES"
  # apt reads them as a user of its own.
  apt-get -o APT::Sandbox::User=root update >> "$OUT/apt.log" 2>&1
}

only_where_expected() { # <package>...
  local package path
  for package in "$@"; do
    dpkg -L "$package" | while read -r path; do
      [[ -d "$path" && ! -L "$path" ]] && continue
      [[ "$path" == "$PREFIX"/* || "$path" == /usr/share/doc/"$package"/* ]] ||
        fail "$package has $path"
    done
    [[ -z "$(dpkg-query --control-list "$package" | grep -vxE 'md5sums')" ]] ||
      fail "$package runs something when it is installed"
    grep -q 'LLVM Exceptions' "/usr/share/doc/$package/copyright" ||
      fail "$package does not say its license"
  done
  ok "$* only have files in $PREFIX and their licenses, and run nothing when installed"
}

clean() {
  local added
  update_system
  [[ -z "$(dpkg-query -W -f '${Package} ' '*llvm*' '*clang*' 2> /dev/null)" ]] ||
    fail "an LLVM is installed"
  state "$SCRATCH/before.txt"
  add_our_packages

  step "the libraries alone"
  apt-get install -s --no-install-recommends "$LIBS=$OLD" | sed -n 's/^Inst //p' |
    tee "$OUT/added-by-libs.txt"
  added=$(grep -iE 'llvm|clang' "$OUT/added-by-libs.txt" | grep -v '^coretrace-' || true)
  [[ -z "$added" ]] || fail "they bring another LLVM: $added"
  install_packages "$LIBS=$OLD"
  ldd "$PREFIX"/lib/*.so.* | tee "$OUT/needs.txt"
  ! grep 'not found' "$OUT/needs.txt" || fail "a library is missing"
  [[ -z "$(ldconfig -p | grep -E 'LLVM|clang')" ]] || fail "the loader knows them"
  ok "they need nothing that is not there, and the loader does not know them"

  step "clang"
  install_packages "$CLANG=$OLD"
  "$PREFIX/bin/clang" --version
  ! command -v clang clang++ "clang-$MAJOR" || fail "clang is in the PATH"
  ok "no clang in the PATH"
  clang_works "$PREFIX/bin/clang" "our clang"
  loads_from "$PREFIX/lib" "$PREFIX/bin/clang" -c "$SCRATCH/b.cpp" -o "$SCRATCH/b.o"
  [[ "$("$PREFIX/bin/clang" -print-resource-dir)" == "$PREFIX/lib/clang/$MAJOR" ]] ||
    fail "its headers are elsewhere"
  only_where_expected "$LIBS" "$CLANG"

  step "the development package asks for the LLVM that it was made with"
  ! apt-get install -s "$DEV=$OLD" > "$OUT/dev-refused.txt" 2>&1 ||
    fail "it takes the LLVM of Ubuntu, of another version"
  grep -E "Depends: .*(llvm|clang)-$MAJOR-dev" "$OUT/dev-refused.txt"
  ok "it refuses Ubuntu's"

  step "reinstalled"
  nothing_changed "$LIBS" "$CLANG"
  truncate -s 100 "$PREFIX/lib/clang/$MAJOR/include/stddef.h"
  [[ -n "$(changed "$LIBS")" ]] || fail "a damaged file is not noticed"
  install_packages --reinstall "$LIBS=$OLD" "$CLANG=$OLD"
  nothing_changed "$LIBS" "$CLANG"

  step "updated, then back to the earlier version"
  install_packages --only-upgrade "$CLANG"
  versions_are "$NEW"
  clang_works "$PREFIX/bin/clang" "our clang, updated"
  nothing_changed "$LIBS" "$CLANG"
  apt-get install -s --allow-downgrades "$LIBS=$OLD" > "$OUT/apart.txt" 2>&1 || true
  grep -E "^(Remv|Inst) $CLANG |^ $CLANG : Depends: $LIBS " "$OUT/apart.txt" ||
    fail "apt leaves clang with the libraries of another revision"
  ok "apt does not part clang from the libraries of its revision"
  install_packages --allow-downgrades "$LIBS=$OLD" "$CLANG=$OLD"
  versions_are "$OLD"
  clang_works "$PREFIX/bin/clang" "our clang, back"

  step "removed"
  apt-get purge -y 'coretrace-*' >> "$OUT/apt.log" 2>&1
  apt-get autoremove --purge -y >> "$OUT/apt.log" 2>&1
  rm "${SOURCES:?}"
  [[ ! -e "$PREFIX" ]] || fail "$PREFIX is still there"
  state "$SCRATCH/after.txt"
  same_state "$SCRATCH/before.txt" "$SCRATCH/after.txt" "removed"
}

# What anyone gets without asking for our packages.
defaults() {
  local name
  for name in clang clang++ "clang-$MAJOR" "clang++-$MAJOR" llvm-config "llvm-config-$MAJOR"; do
    echo "$name: $(command -v "$name" || echo none)"
  done
  "clang-$MAJOR" --version
  "clang-$MAJOR" -print-resource-dir
  "llvm-config-$MAJOR" --prefix --libdir --includedir
  loaded_by "clang-$MAJOR" -fsyntax-only -x c /dev/null
  ldconfig -p | grep -E 'LLVM|clang' | sort
  env -i bash -lc env | sort
  rm -rf "${SCRATCH:?}/default"
  cmake -S "$HERE/probe" -B "$SCRATCH/default" -G Ninja -DCMAKE_CXX_COMPILER="clang++-$MAJOR" \
    -DCMAKE_C_COMPILER="clang-$MAJOR" | grep 'LLVM of'
}

probe() { # <name> <cmake option>...
  local name="$1"
  shift
  cmake -S "$HERE/probe" -B "$SCRATCH/$name" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_C_COMPILER="clang-$MAJOR" -DCMAKE_CXX_COMPILER="clang++-$MAJOR" "$@" \
    | grep 'LLVM of'
  cmake --build "$SCRATCH/$name" > "$OUT/build-$name.log"
}

# Runs a program of `probe`: its output must not depend on the libraries, which it names.
prints_the_same() { # <label> <directory of the libraries> <command>...
  local label="$1" directory="$2"
  shift 2
  "$@" > "$SCRATCH/$label.ll" 2> "$SCRATCH/$label.libraries"
  xargs readlink -f < "$SCRATCH/$label.libraries" | sort -u > "$OUT/$label.libraries"
  [[ "$(wc -l < "$OUT/$label.libraries")" == 2 &&
    "$(grep -c "^$directory/" "$OUT/$label.libraries")" == 2 ]] ||
    fail "$label runs on $(cat "$OUT/$label.libraries")"
  [[ -e "$SCRATCH/expected.ll" ]] || cp "$SCRATCH/$label.ll" "$SCRATCH/expected.ll"
  # The path of the headers is in the IR only if it is in the debug information: there is none.
  cmp "$SCRATCH/expected.ll" "$SCRATCH/$label.ll" || fail "$label prints something else"
  ok "$label: on the libraries of $directory, $(wc -l < "$SCRATCH/$label.ll") lines of IR," \
    "the same as the first"
}

beside() {
  local theirs system="/usr/lib/$(uname -m)-linux-gnu"
  update_system
  # Those that the packages of LLVM brought: all that could be touched.
  mapfile -t theirs < <(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' "*llvm*" "*clang*" |
    sed -n 's/^ii *//p')
  printf '%s\n' "${theirs[@]}" > "$OUT/standard.txt"
  defaults > "$OUT/defaults-before.txt"
  state "$SCRATCH/before.txt"
  probe standard
  prints_the_same standard "$system" "$SCRATCH/standard/probe"

  step "installed beside it"
  add_our_packages
  install_packages "$DEV=$OLD" "$LIBS=$OLD" "$CLANG=$OLD"
  versions_are "$OLD"
  defaults > "$OUT/defaults-after.txt"
  diff "$OUT/defaults-before.txt" "$OUT/defaults-after.txt" || fail "a default has changed"
  ok "LLVM's defaults are those of before:" \
    "$(grep 'LLVM of' "$OUT/defaults-after.txt" | sed 's/^-- //')"
  nothing_changed "${theirs[@]}"
  only_where_expected "$LIBS" "$CLANG" "$DEV"
  state "$SCRATCH/installed.txt"
  diff "$SCRATCH/before.txt" "$SCRATCH/installed.txt" | grep '^[<>]' |
    grep -vE "^> ([0-9a-f]{64}  )?($PREFIX|/usr/share/doc/coretrace-)" > "$OUT/elsewhere.txt" || true
  [[ ! -s "$OUT/elsewhere.txt" ]] || fail "elsewhere: $(head -5 "$OUT/elsewhere.txt")"
  ok "nothing else in the system is added, changed or removed"
  [[ -z "$(find "$PREFIX" -xtype l)" ]] || fail "links to nothing: $(find "$PREFIX" -xtype l | head)"
  ok "the $(find "$PREFIX" -type l | wc -l) links of $PREFIX lead to a file"

  step "chosen by a project, with CMake"
  probe ours -DLLVM_DIR="$PREFIX/lib/cmake/llvm" -DClang_DIR="$PREFIX/lib/cmake/clang"
  readelf -d "$SCRATCH/ours/probe" | grep -E 'RUNPATH|RPATH|NEEDED' | tee "$OUT/ours.dynamic"
  prints_the_same ours "$PREFIX/lib" "$SCRATCH/ours/probe"
  prints_the_same standard-again "$system" "$SCRATCH/standard/probe"

  step "chosen for one command, by a program that was built without them"
  prints_the_same standard-on-ours "$PREFIX/lib" \
    env LD_LIBRARY_PATH="$PREFIX/lib" "$SCRATCH/standard/probe"
  prints_the_same ours-on-standard "$system" \
    env LD_LIBRARY_PATH="$system" "$SCRATCH/ours/probe"

  step "clang"
  clang_works "$PREFIX/bin/clang" "our clang"
  clang_works "clang-$MAJOR" "the standard clang"
  loads_from "$PREFIX/lib" "$PREFIX/bin/clang" -c "$SCRATCH/b.cpp" -o "$SCRATCH/b.o"
  # shellcheck disable=SC2016
  printf 'int main(int n, char **v) { int a[2] = {0}; return a[n + 1]; }\n' > "$SCRATCH/c.c"
  "$PREFIX/bin/clang" -fsanitize=address,undefined -g "$SCRATCH/c.c" -o "$SCRATCH/c"
  ! "$SCRATCH/c" > "$OUT/sanitizer.txt" 2>&1 || fail "the sanitizer sees nothing"
  grep -m1 -E 'AddressSanitizer: stack-buffer-overflow|runtime error: index' "$OUT/sanitizer.txt"
  # Its list of exceptions, in the same package, changes what it instruments.
  "$PREFIX/bin/clang" -### -fsanitize=address "$SCRATCH/c.c" 2> "$OUT/sanitizer-command.txt"
  grep -q "$PREFIX/lib/clang/$MAJOR/share/asan_ignorelist.txt" "$OUT/sanitizer-command.txt" ||
    fail "its sanitizer has no list of exceptions"
  ok "its sanitizers are those of libclang-rt-$MAJOR-dev"
  clang_works "$PREFIX/bin/clang" "our clang, with lld" -fuse-ld=lld
  clang_works "$PREFIX/bin/clang" "our clang, with LTO by gold" -flto -fuse-ld=gold

  step "updated"
  install_packages --only-upgrade "$DEV" "$LIBS" "$CLANG"
  versions_are "$NEW"
  prints_the_same updated "$PREFIX/lib" "$SCRATCH/ours/probe"
  nothing_changed "${theirs[@]}"

  step "removed: back to the standard one"
  apt-get purge -y 'coretrace-*' >> "$OUT/apt.log" 2>&1
  [[ ! -e "$PREFIX" ]] || fail "$PREFIX is still there"
  # Its libraries are found by themselves; the headers of clang, where it is told.
  prints_the_same ours-once-removed "$system" env \
    PROBE_RESOURCE_DIR="/usr/lib/llvm-$MAJOR/lib/clang/$MAJOR" "$SCRATCH/ours/probe"
  prints_the_same standard-once-removed "$system" "$SCRATCH/standard/probe"
  defaults | diff "$OUT/defaults-before.txt" - || fail "a default has changed"
  state "$SCRATCH/after.txt"
  same_state "$SCRATCH/before.txt" "$SCRATCH/after.txt" "removed"

  step "the standard one removed instead"
  install_packages "$LIBS" "$CLANG"
  # What the compiler of both needs stays: our clang asks for it.
  apt-get purge -y "${theirs[@]}" >> "$OUT/apt.log" 2>&1
  apt-get autoremove --purge -y >> "$OUT/apt.log" 2>&1
  # Not `command -v`: the shell remembers where it was.
  [[ ! -e "/usr/bin/clang-$MAJOR" && ! -e "/usr/lib/llvm-$MAJOR" ]] ||
    fail "the standard LLVM is still there"
  clang_works "$PREFIX/bin/clang" "our clang, alone"
  loads_from "$PREFIX/lib" "$PREFIX/bin/clang" -c "$SCRATCH/b.cpp" -o "$SCRATCH/b.o"
  prints_the_same ours-alone "$PREFIX/lib" "$SCRATCH/ours/probe"
}

(cd "$PACKAGES" && sha256sum --quiet -c SHA256SUMS) && ok "the digests of the packages"
case "$MODE" in
  clean | beside) "$MODE" ;;
  *) echo "check: unknown command $MODE" >&2; exit 2 ;;
esac
printf '\nall checks passed\n'
