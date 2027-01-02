#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# LLVM 20.1.8 for Linux x86_64 by the recipe of apt.llvm.org itself, debian/rules in its source
# package: it is run, not imitated, and no file of it nor of LLVM is changed. Two builds, to tell
# what a profile (PGO) alone changes:
#   unchanged   the recipe as it is. It must give what apt.llvm.org publishes: whatever the next
#               build changes is then due to the profile, not to the place where it was built
#   profile     the same, with two more options: the profile that llvm_pgo.sh trained, less eight
#               functions that programs may need, and the name of the vendor, so that one build is
#               not taken for the other
# An experiment; nothing here is installed or published. In order, as root, in a container of the
# image of Ubuntu 24.04 that benchmarks.yml names for it:
#
#   llvm_recipe.sh prepare                      what the recipe asks for, as of the day of its build
#   llvm_recipe.sh sources <work>               its source package
#   llvm_recipe.sh first <work>                 its configuration, and the clang that it builds
#                                               first, with GCC: this one compiles the second
#   llvm_recipe.sh pack|unpack <work> <file>    all of this, for the two builds on other machines
#   llvm_recipe.sh rehearse <work>              in its place, for a trial: the clang of the packages
#   llvm_recipe.sh configure <work> unchanged|profile [<profile>]
#   llvm_recipe.sh foretell <work>              one object in 30, for the time of all of them
#   llvm_recipe.sh build <work>                 of the second one, clang and the shared libraries
#   llvm_recipe.sh package <work> <directory>   what was built, stripped, and what it cost
#   llvm_recipe.sh against <work> <directory>   the package against the files of apt.llvm.org's
#
# Then, on what is built:
#   llvm_recipe.sh put <work> <directory>       the files of packaging/llvm/build.sh, installed there
#                                               by cmake as the recipe does, under PREFIX
#   llvm_recipe.sh relink <work> <directory>    the same objects, linked for llvm_bolt.sh
#   llvm_recipe.sh testers <work> <directory>   c-index-test and its libclang, of the same build
#
# And, for the packages of packaging/llvm: snapshot <package>..., download <package>..., version,
# digests, inlined and sections <file>, below.
#
# Only these files are built, of all that the recipe makes, and what they need: the whole of it
# takes ten hours.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PACKAGE='1:20.1.8~++20250804090239+87f0227cb601-1~exp1~20250804210352.139'
# The archive of Ubuntu when apt.llvm.org built that package.
SNAPSHOT=https://snapshot.ubuntu.com/ubuntu/20250804T210000Z
# Where apt.llvm.org builds: the length of that path is in the libraries that are built.
SOURCE=/build/source
FIRST=$SOURCE/build-llvm
# Where the recipe builds the second clang, the one that is packaged.
SECOND=$FIRST/tools/clang/stage2-bins
LIBRARIES=(lib/libLLVM.so.20.1 lib/libclang-cpp.so.20.1)
# The names that they are linked under: the first of LIBRARIES is a link to this one.
LINKED=(lib/libLLVM.so.1 lib/libclang-cpp.so.20.1)
# The place of our packages: not one where the loader, CMake or a shell looks by itself.
PREFIX=/usr/lib/coretrace-llvm-20
# The functions of templates that no program can compile for itself, and that a profile has inlined
# in the one place that calls each: these, then those that call them.
INLINED='(21SymbolTableListTraitsINS_11InstructionE.*15setSymTabObjectIPNS_8FunctionE'
INLINED+='|24RedeclarableTemplateDecl21addSpecializationImplI'
INLINED+='|10BasicBlock9setParentE'
INLINED+='|(20FunctionTemplateDecl17a|17ClassTemplateDecl17A|15VarTemplateDecl17A)'
INLINED+='ddSpecializationE)'

measured() { "$HERE/llvm_pgo.sh" measured "$@"; }

repository_of_apt_llvm_org() { # deb|deb-src
  gpg --dearmor --yes -o /etc/apt/keyrings/apt.llvm.org.gpg "$HERE/../ci/apt.llvm.org.asc"
  echo "$1 [signed-by=/etc/apt/keyrings/apt.llvm.org.gpg] https://apt.llvm.org/noble/" \
    "llvm-toolchain-noble-20 main" > "/etc/apt/sources.list.d/apt.llvm.org-$1.list"
  apt-get update
}

# Not there while the recipe is at work: apt.llvm.org's machines had none of its packages.
packages_of_apt_llvm_org() { # install|download <package>...
  local command="$1" packages
  shift
  [[ -e /etc/apt/sources.list.d/apt.llvm.org-deb.list ]] || repository_of_apt_llvm_org deb
  packages=("${@/%/=$PACKAGE}")
  DEBIAN_FRONTEND=noninteractive apt-get "$command" -y --no-install-recommends "${packages[@]}"
}

# The archive of Ubuntu as of that day, and packages from it.
snapshot() { # <package>...
  sed -i -E "s|^URIs: .*|URIs: $SNAPSHOT/|" /etc/apt/sources.list.d/ubuntu.sources
  export DEBIAN_FRONTEND=noninteractive
  apt-get -o Acquire::https::Verify-Peer=false update
  apt-get -o Acquire::https::Verify-Peer=false install -y --no-install-recommends ca-certificates
  apt-get install -y --no-install-recommends build-essential dpkg-dev "$@"
}

prepare() {
  # Before what the recipe asks for: "lld | binutils-gold" is then met, as it was there.
  snapshot gnupg time
  repository_of_apt_llvm_org deb-src
  apt-get build-dep -y --no-install-recommends "llvm-toolchain-20=$PACKAGE"
}

version() { echo "$PACKAGE"; }

inlined() { echo "$INLINED"; }

# Of the files of its source package, as the signed index of apt.llvm.org gives them.
digests() {
  repository_of_apt_llvm_org deb-src > /dev/null
  apt-get source --print-uris "llvm-toolchain-20=$PACKAGE" |
    sed -nE "s/^'[^']+' ([^ ]+) [0-9]+ SHA256:([0-9a-f]{64})$/\\2  \\1/p"
}

download() { packages_of_apt_llvm_org download "$@" > /dev/null; } # <package>...

sources() { # <work>
  mkdir -p "$(dirname "$SOURCE")" "$1/facts"
  # apt checks the digests that the signed index gives, and applies the patches.
  (cd "$(dirname "$SOURCE")" && apt-get source "llvm-toolchain-20=$PACKAGE" \
    > "$1/facts/source.log" 2>&1 && mv llvm-toolchain-20-*/ "$SOURCE")
  dpkg-query -W -f '${Package} ${Version}\n' | sort > "$1/facts/packages.txt"
}

recipe_configures() { # <work>
  # What debhelper does before that target. Its config.guess calls the machine x86_64-pc-linux-gnu,
  # the default target of the packages; LLVM's own calls it x86_64-unknown-linux-gnu.
  (cd "$SOURCE" && dh build --no-act > "$1/facts/steps.txt" && dh_update_autotools_config)
  # As the job of apt.llvm.org that builds it: without its tests.
  (cd "$SOURCE" && DEB_BUILD_OPTIONS=nocheck measured "$1" configure-first \
    debian/rules stamps/configure)
}

configure_as_the_recipe() { # <work>
  mkdir -p "$SECOND" "$FIRST/tools/clang/stage2-stamps"
  # The last command of its target is the configuration itself.
  ninja -C "$FIRST" -t commands stage2-configure | grep -E 'stage2-bins"? && ' | tail -1 \
    > "$1/facts/configure-second.sh"
  measured "$1" configure-second bash "$1/facts/configure-second.sh"
  cp "$SECOND/CMakeCache.txt" "$1/facts/cache-recipe.txt"
}

first() { # <work>
  recipe_configures "$1"
  # The recipe also builds here a Fortran compiler and, with it, the runtimes. Nothing that is
  # packaged comes from them, and the former takes more memory than the machine has: 6 GB for one
  # file. What `unchanged` gives, against the packages, tells that they are not missed.
  measured "$1" build-first ninja -j "$(nproc)" -C "$FIRST" clang
  configure_as_the_recipe "$1"
}

# What the second one takes from the first, in a file, for another machine: all but its objects and
# its static libraries. They must be at the same place there.
pack() { # <work> <file>
  tar -cf "$2" --no-wildcards-match-slash --exclude='*.o' --exclude='build-llvm/lib/*.a' \
    -C / "${SOURCE#/}" -C "$1" facts
}

unpack() { # <work> <file>
  mkdir -p "$1"
  tar -C / -xf "$2" "${SOURCE#/}"
  tar -C "$1" -xf "$2" facts
}

rehearse() { # <work>
  local program
  recipe_configures "$1"
  packages_of_apt_llvm_org install clang-20 llvm-20 > /dev/null
  mkdir -p "$FIRST/bin"
  for program in /usr/lib/llvm-20/bin/*; do
    ln -sf "$program" "$FIRST/bin/"
  done
  # LLVM asks for -no-canonical-prefixes: its headers are looked for beside that name of clang.
  # The recipe has made a directory there, for those of the clang that is not built.
  rm -rf "$FIRST/lib/clang/20"
  mkdir -p "$FIRST/lib/clang"
  ln -s "$(readlink -f /usr/lib/llvm-20/lib/clang/20)" "$FIRST/lib/clang/20"
  "$FIRST/bin/clang" -no-canonical-prefixes -fsyntax-only -include stddef.h -x c /dev/null
  configure_as_the_recipe "$1"
}

options_of() { grep -E '^[^#/][^=]*=' "$1" | grep -v ':INTERNAL=' | sort; } # <cache>

# With no count of their own, the calls to these functions are weighed as they are without a profile.
without_the_inlined() { # <work> <profile>
  local tools="$1/profdata" file
  mkdir -p "$tools"
  # Unpacked, not installed: the recipe is still at work.
  (cd "$tools" && packages_of_apt_llvm_org download llvm-20 libllvm20 > /dev/null &&
    for file in *.deb; do dpkg-deb -x "$file" .; done)
  LD_LIBRARY_PATH="$tools/usr/lib/x86_64-linux-gnu" "$tools/usr/lib/llvm-20/bin/llvm-profdata" \
    merge --no-function="$INLINED" "$2" -o "$1/llvm.profdata" 2>&1 | tee "$1/facts/profile.txt"
  grep -q '^8 of ' "$1/facts/profile.txt"
}

configure() { # <work> unchanged|profile [<profile>]
  local facts="$1/facts" expected=()
  case "$2" in
    unchanged) ;;
    profile)
      without_the_inlined "$1" "${3:?no profile}"
      expected=("CLANG_VENDOR=CoreTrace" "LLVM_PROFDATA_FILE=$1/llvm.profdata"
        "PACKAGE_VENDOR=CoreTrace")
      measured "$1" configure-second-again cmake "${expected[@]/#/-D}" "$SECOND"
      ;;
    *) echo "llvm_recipe: unknown build $2" >&2; return 2 ;;
  esac
  cp "$SECOND/CMakeCache.txt" "$facts/cache-second.txt"
  # Nothing else differs from the recipe, and it links with what apt.llvm.org linked with.
  diff <(options_of "$facts/cache-recipe.txt") <(options_of "$facts/cache-second.txt") \
    > "$facts/options.diff" || true
  cat "$facts/options.diff"
  diff <(sed -nE 's/^> ([^:]+):[A-Z]+=/\1=/p' "$facts/options.diff") \
    <([[ "${#expected[@]}" == 0 ]] || printf '%s\n' "${expected[@]}")
  grep -q '^LLVM_USE_LINKER:[A-Z]*=gold$' "$facts/cache-second.txt"
  grep -q '^LLVM_DEFAULT_TARGET_TRIPLE:[A-Z]*=x86_64-pc-linux-gnu$' "$facts/cache-second.txt"
}

foretell() { # <work>
  local file
  ln -sfn "$SECOND" "$1/second"
  "$HERE/llvm_pgo.sh" foretell "$1" second
  # What relink counts on.
  for file in "${LINKED[@]}"; do
    ninja -C "$1/second" -t commands -s "$file" | tail -1 | grep -oE -- "-fuse-ld=gold|-o $file "
  done
}

build() { # <work>
  # The recipe builds it with the libraries of the first one at hand.
  LD_LIBRARY_PATH="$FIRST/lib" measured "$1" build-second \
    ninja -d keeprsp -C "$SECOND" LLVM clang-cpp clang
  cp "$SECOND/.ninja_log" "$1/facts/ninja-second.txt"
  echo "second: $(du -sm "$SECOND" | cut -f1) MiB of build tree" |
    tee -a "$1/facts/costs.txt"
}

stripped() { # <file> <copy>
  # As dh_strip does.
  strip --strip-unneeded --remove-section=.comment --remove-section=.note -o "$2" "$1"
}

package() { # <work> <directory>
  local file
  mkdir -p "$2/lib" "$2/bin"
  for file in "${LIBRARIES[@]}" bin/clang-20; do
    stripped "$(readlink -f "$SECOND/$file")" "$2/$file"
  done
  {
    echo "functions whose profile is of other code:" \
      "$(grep -c 'hash mismatch\|profile-instr-out-of-date' "$1/facts/build-second.log" || true)"
    "$2/bin/clang-20" --version
    (cd "$2" && sha256sum bin/* lib/* && stat -c '%s bytes %n' bin/* lib/*)
  } | tee "$1/facts/package.txt"
  cp -r "$1/facts" "$2/"
}

# One line for each section that a program loads: its name, size and digest. Not the identifier of
# the build, which differs by nature.
sections_of() { # <file>
  local name section
  section=$(mktemp)
  objdump -hw "$1" | awk '/CONTENTS, ALLOC/ && $2 != ".note.gnu.build-id" { print $2 }' |
    while read -r name; do
      objcopy -O binary --only-section="$name" "$1" "$section"
      echo "$name $(stat -c %s "$section") $(sha256sum < "$section" | cut -c1-16)"
    done
  rm "$section"
}

sections() { sections_of "$1"; } # <file>

symbols_of() { nm -D "$1" | awk '{ print $(NF - 1), $NF }' | sort; } # <library>

against() { # <work> <directory>
  local theirs="$1/apt" file name
  mkdir -p "$theirs/lib" "$theirs/bin"
  (cd "$theirs" && packages_of_apt_llvm_org download libllvm20 libclang-cpp20 clang-20 &&
    for file in *.deb; do dpkg-deb -x "$file" root; done)
  for file in "${LIBRARIES[@]}" bin/clang-20; do
    name=$(basename "$file")
    [[ "$file" == bin/* ]] && name=clang
    cp "$(find "$theirs/root" -name "$name" -type f -print -quit)" "$theirs/$file"
    echo "== $file"
    diff <(sections_of "$theirs/$file") <(sections_of "$2/$file") && echo "the same sections"
    nm -D --defined-only "$theirs/$file" | cut -d' ' -f3 | sort > "$theirs/before.txt"
    nm -D --defined-only "$2/$file" | cut -d' ' -f3 | sort > "$theirs/after.txt"
    echo "symbols: $(wc -l < "$theirs/before.txt") in the packages," \
      "$(comm -23 "$theirs"/{before,after}.txt | wc -l) of them are gone," \
      "$(comm -13 "$theirs"/{before,after}.txt | wc -l) are new"
  done | tee "$1/facts/against-apt.txt"
  cp "$1/facts/against-apt.txt" "$2/facts/"
}

# The recipe installs everything that it built: these are the same rules, for what is built here.
# They leave out of the libraries the search path that only the tree of the build needs.
put() { # <work> <directory>
  local component headers="$2$PREFIX/lib/clang/20/include" theirs="$1/headers" file
  LD_LIBRARY_PATH="$FIRST/lib" ninja -C "$SECOND" clang-resource-headers | tail -1
  for component in LLVM clang-cpp clang clang-resource-headers; do
    DESTDIR="$2" cmake --install "$SECOND" --prefix "$PREFIX" --component "$component"
  done
  # The libraries that programs run with (sanitizers, profiles) are not built here; their headers
  # are sources, which the recipe copies as they are.
  (cd "$SOURCE/compiler-rt/include" &&
    find . \( -name '*.h' -o -name '*.inc' \) -exec cp --parents -t "$headers" {} +)
  # The headers that apt.llvm.org's clang finds by itself, in two of its packages.
  mkdir -p "$theirs"
  (cd "$theirs" && packages_of_apt_llvm_org download libclang-common-20-dev libclang-rt-20-dev \
    > /dev/null && for file in *.deb; do dpkg-deb -x "$file" root; done)
  # Nothing is lost if they differ: packaging/llvm/build.sh refuses that.
  diff -r "$theirs/root/usr/lib/llvm-20/lib/clang/20/include" "$headers" \
    > "$1/facts/headers.diff" || cat "$1/facts/headers.diff"
  echo "headers of clang: $(find "$headers" -type f | wc -l) files"
  # What says under which terms all of this is given.
  cp "$SOURCE/debian/copyright" "$2/copyright"
  cp -r "$1/facts" "$2/"
  (cd "$2$PREFIX" && find . -path ./lib/clang/20/include -prune -o -printf '%y %m %p %l\n' | sort)
}

# The libraries of the package once more, with every address that their code holds (--emit-relocs)
# and without debug information, whose own addresses would take gigabytes. gold cannot do that and
# leave out the functions that nothing calls (--gc-sections): these come along, and BOLT puts them
# away from those that run.
relink() { # <work> <directory>
  local file index command output
  mkdir -p "$2/lib" "$2/bin" "$2/facts"
  for index in 0 1; do
    file=${LINKED[index]}
    output="$2/${LIBRARIES[index]}"
    command=$(ninja -C "$SECOND" -t commands -s "$file" | tail -1)
    command=${command// -Wl,--gc-sections / }
    echo "${command// -o "$file" / -Wl,--emit-relocs,--strip-debug -o "$output" }" \
      > "$1/facts/link.sh"
    grep -qF -- "--emit-relocs,--strip-debug -o $output " "$1/facts/link.sh"
    (cd "$SECOND" && LD_LIBRARY_PATH="$FIRST/lib" \
      measured "$1" "link-again-$(basename "$file")" bash "$1/facts/link.sh")
    readelf -SW "$output" | grep -F .rela.text
    size "$1/package/${LIBRARIES[index]}" "$output"
    diff <(symbols_of "$1/package/${LIBRARIES[index]}") <(symbols_of "$output") &&
      echo "$file: the same symbols as in the package" || true
  done | tee "$1/facts/relink.txt"
  stripped "$(readlink -f "$SECOND/bin/clang-20")" "$2/bin/clang-20"
  cp "$1/facts/"{costs,relink}.txt "$2/facts/"
}

testers() { # <work> <directory>
  local file
  LD_LIBRARY_PATH="$FIRST/lib" measured "$1" build-testers \
    ninja -C "$SECOND" libclang c-index-test
  mkdir -p "$2/bin" "$2/lib" "$2/symbols"
  stripped "$SECOND/bin/c-index-test" "$2/bin/c-index-test"
  file=$(readelf -d "$SECOND/bin/c-index-test" | grep -oE 'libclang-20\.so[.0-9]*')
  stripped "$(readlink -f "$SECOND/lib/$file")" "$2/lib/$file"
  # What lost_symbols.py reads of modules of bitcode: there are none, every object is machine code.
  touch "$2"/symbols/{libLLVM,libclang-cpp}.txt
}

command="${1:?usage: llvm_recipe.sh prepare | <command> <work> ...}"
shift
case "$command" in
  snapshot | version | digests | inlined | download | sections | prepare | sources | first | \
    pack | unpack | rehearse | configure | foretell | build | package | against | put | relink | \
    testers) "$command" "$@" ;;
  *) echo "llvm_recipe: unknown command $command" >&2; exit 2 ;;
esac
