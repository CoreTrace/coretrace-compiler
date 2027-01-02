#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Packages of the LLVM that scripts/bench/llvm_recipe.sh builds with a profile, by the tools of
# Debian. README.md says what they are, how they are named, and how to make those of another
# version. Nothing here is published. As root, in a container of the image that benchmarks.yml
# names for it:
#
#   build.sh prepare                                     what makes packages, as of that day
#   build.sh packages <installed> <revision> <directory> the packages, from what `llvm_recipe.sh
#                                                        put` installed
#   build.sh repository <directory>                      an index, for apt to take them from there
#   build.sh use <directory>                             installs them from there, with sudo
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
RECIPE=$HERE/../../scripts/bench/llvm_recipe.sh
# What llvm-<major>-dev and libclang-<major>-dev bring: coretrace-llvm-<major>-dev links to it.
LINKED=(llvm-@-dev libclang-@-dev llvm-@ llvm-@-tools llvm-@-runtime llvm-@-linker-tools
  libclang1-@)
# What ours take files from: CMake's packages for Clang, and the headers that Clang finds by itself.
COPIED=(clang-@ libclang-common-@-dev libclang-rt-@-dev)

# The libraries that ours need: dpkg-shlibdeps finds there which packages to ask for.
prepare() {
  "$RECIPE" snapshot debhelper gnupg libedit2 libffi8 libxml2 libzstd1 zlib1g
}

# The version of the sources, and what the names and versions of the packages are made of.
identify() {
  THEIRS=$("$RECIPE" version)
  EPOCH=$(grep -oE '^[0-9]+:' <<< "$THEIRS" || true)
  LLVM=${THEIRS#"$EPOCH"}
  LLVM=${LLVM%%[~+-]*}
  MAJOR=${LLVM%%.*}
  NEXT=${LLVM%.*}.$((${LLVM##*.} + 1))
  NAME=coretrace-llvm-$MAJOR
  PREFIX=usr/lib/$NAME
  # shellcheck disable=SC1091
  SYSTEM=$(. /etc/os-release && echo "$ID$VERSION_ID-$(dpkg --print-architecture)")
}

# What is packaged is what was measured and checked.
known() { # <installed>
  if [[ ! -e "$1/facts/package.txt" ]]; then
    echo "build: a trial: these are apt.llvm.org's own files, not a build"
    return 0
  fi
  diff <(grep -v profdata "$HERE/$LLVM-$SYSTEM.sha256") \
    <(grep -E '^[0-9a-f]{64}  ' "$1/facts/package.txt")
  echo "build: the files that were measured"
}

# The names of the packages, from those of the build, as the recipe gives them in its targets
# override_dh_install and override_dh_auto_install.
rename() { # <debian>
  local name lib="$1/built/$PREFIX/lib" bin="$1/built/$PREFIX/bin" dev="$1/dev/$PREFIX/lib"
  mkdir -p "$dev"
  name=$(objdump -p "$lib/libLLVM.so.1" | awk '$1 == "SONAME" { print $2 }')
  # The links are names that only a linker, or CMake, asks for: below, in the other package.
  find "$lib" -maxdepth 1 -type l -delete
  mv "$lib/libLLVM.so.1" "$lib/$name"
  ln -s "$name" "$dev/libLLVM.so"
  ln -s "$name" "$dev/libLLVM.so.1"
  ln -s "$name" "$dev/libLLVM-$MAJOR.so"
  ln -s "${name/LLVM/clang-cpp}" "$dev/libclang-cpp.so"
  test -f "$lib/${name/LLVM/clang-cpp}"
  mv "$bin/clang-$MAJOR" "$bin/clang"
  ln -s clang "$bin/clang-$MAJOR"
}

# What clang looks for beside itself: the sanitizers with their list of exceptions, lld, and the
# plugin of gold for LTO. Each is in a package of the maintainers that may be installed or not;
# clang tells a link to nothing from a file.
link_to_optional() { # <debian>
  local file theirs=/usr/lib/llvm-$MAJOR ours="$1/clang/$PREFIX"
  mkdir -p "$ours/bin" "$ours/lib/clang/$MAJOR"
  for file in "lib/clang/$MAJOR/lib" "lib/clang/$MAJOR/share" lib/LLVMgold.so \
    bin/lld bin/ld.lld bin/ld64.lld bin/lld-link bin/wasm-ld; do
    ln -s "$theirs/$file" "$ours/$file"
  done
}

# Those of the maintainers: they also have some of compiler-rt and of Flang, which are not built
# here. Each of those that the build made too must be the same.
take_their_headers() { # <debian> <scratch>
  local headers="lib/clang/$MAJOR/include" differences
  local ours="$1/built/$PREFIX/$headers" theirs="$2/theirs/usr/lib/llvm-$MAJOR/$headers"
  test -f "$ours/stddef.h"
  differences=$(diff -rq "$ours" "$theirs" || true)
  echo "$differences"
  if grep '^Files ' <<< "$differences"; then
    echo "build: these headers of clang are not those of apt.llvm.org's packages" >&2
    return 1
  fi
  rm -r "${ours:?}"
  cp -rL "$theirs" "$ours"
}

link_to_theirs() { # <debian> <scratch>
  local theirs="$2/theirs/usr/lib/llvm-$MAJOR" ours="$1/dev/$PREFIX" entry
  mkdir -p "$ours/bin"
  (cd "$theirs" && find bin lib -mindepth 1 -maxdepth 1 | sort) | while read -r entry; do
    [[ -e "$1/built/$PREFIX/$entry" || -L "$ours/$entry" || -L "$1/clang/$PREFIX/$entry" ||
      "$entry" == lib/cmake ]] && continue
    ln -s "/usr/lib/llvm-$MAJOR/$entry" "$ours/$entry"
  done
  ln -s "/usr/lib/llvm-$MAJOR/include" "$ours/include"
  # CMake finds the libraries from the place of these files: copies, not links.
  mkdir -p "$ours/lib/cmake"
  cp -rL "$theirs/lib/cmake/llvm" "$theirs/lib/cmake/clang" "$ours/lib/cmake/"
}

provenance() { # <installed>
  echo "LLVM and Clang $LLVM, compiled with a profile."
  echo
  echo "Sources and recipe: $THEIRS of https://apt.llvm.org, unchanged:"
  "$RECIPE" digests | sed 's/^/  /'
  echo
  echo "Options that are not the recipe's:"
  if [[ -e "$1/facts/options.diff" ]]; then
    sed -nE 's/^> ([^:]+):[A-Z]+=/  \1=/p' "$1/facts/options.diff"
  else
    echo "  none: a trial"
  fi
  echo
  echo "Digests (SHA-256) of the profile, and of what the recipe built before it was installed:"
  sed 's/^/  /' "$HERE/$LLVM-$SYSTEM.sha256"
  echo
  echo "Functions left out of the profile, as a regular expression:"
  "$RECIPE" inlined | sed 's/^/  /'
}

# The date of the maintainers' package, not ours: the same files then give the same packages.
date_of_theirs() { # <scratch>
  zcat "$1/theirs/usr/share/doc/llvm-$MAJOR-dev/changelog.Debian.gz" > "$1/changelog"
  dpkg-parsechangelog -l "$1/changelog" -S Date
}

packages() { # <installed> <revision> <directory>
  local source debian scratch devlibs version package
  identify
  known "$1"
  mkdir -p "$3"
  source=$(readlink -f "$3")/source
  debian=$source/debian
  scratch=$(mktemp -d)
  mkdir -p "$debian/source" "$debian/built"
  cp -r "$1/usr" "$debian/built/"
  rename "$debian"
  link_to_optional "$debian"
  (cd "$scratch" && "$RECIPE" download "${LINKED[@]//@/$MAJOR}" "${COPIED[@]//@/$MAJOR}" &&
    for package in *.deb; do dpkg-deb -x "$package" theirs; done)
  take_their_headers "$debian" "$scratch"
  link_to_theirs "$debian" "$scratch"
  version=$LLVM+coretrace$2~${SYSTEM%-*}
  printf '%s (%s) UNRELEASED; urgency=medium\n\n  * From llvm-toolchain-%s %s.\n\n -- %s  %s\n' \
    "$NAME" "$version" "$MAJOR" "$THEIRS" \
    "$(sed -n 's/^Maintainer: //p' "$HERE/control.in")" "$(date_of_theirs "$scratch")" \
    > "$debian/changelog"
  # The headers and libraries of GCC that the maintainers' clang asks for on this system.
  devlibs=$(dpkg-deb -f "$(echo "$scratch/clang-$MAJOR"_*.deb)" Depends |
    grep -oE 'lib(stdc\+\+|gcc|objc)-[0-9]+-dev' | sort -u | paste -sd, | sed 's/,/, /g')
  sed -e "s/@MAJOR@/$MAJOR/g" -e "s/@LLVM@/$LLVM/g" -e "s/@NEXT@/$NEXT/g" -e "s/@EPOCH@/$EPOCH/g" \
    -e "s/@SOURCES@/llvm-toolchain-$MAJOR (= $THEIRS)/" -e "s/@DEVLIBS@/${devlibs:?}/" \
    "$HERE/control.in" > "$debian/control"
  cp "$HERE/rules" "$debian/rules"
  echo '3.0 (native)' > "$debian/source/format"
  cat "$1/copyright" - > "$debian/copyright" <<'END'

Files: debian/control debian/rules
Copyright: 2027 Hugo Payet and the CoreTrace contributors
License: Apache-2.0
 On Debian systems the full text of the Apache Software License 2.0 can be
 found in the `/usr/share/common-licenses/Apache-2.0' file.
END
  provenance "$1" > "$debian/provenance.txt"
  (cd "$source" && dpkg-buildpackage -b -us -uc)
  rm -r "${source:?}" "${scratch:?}"
  (cd "$3" && sha256sum ./*"$version"*.deb)
}

repository() { # <directory>
  (cd "$1" && dpkg-scanpackages --multiversion . > Packages && sha256sum ./*.deb > SHA256SUMS)
}

# On a machine that is thrown away: they are not signed.
use() { # <directory>
  (cd "$1" && sha256sum --quiet -c SHA256SUMS)
  echo "deb [trusted=yes] file:$(readlink -f "$1") ./" |
    sudo tee /etc/apt/sources.list.d/coretrace-trial.list
  sudo apt-get -o APT::Sandbox::User=root update > /dev/null
  sudo apt-get install -y --no-install-recommends \
    "$(sed -n 's/^Package: \(coretrace-llvm-[0-9]*-dev\)$/\1/p' "$1/Packages" | head -1)" > /dev/null
  dpkg-query -W 'coretrace-*'
}

command="${1:?usage: build.sh prepare | packages <installed> <revision> <directory> | repository|use <directory>}"
shift
case "$command" in
  prepare | packages | repository | use) "$command" "$@" ;;
  *) echo "build: unknown command $command" >&2; exit 2 ;;
esac
