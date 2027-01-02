#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Builds of LLVM 20.1.8 for Linux x86_64 other than the one apt.llvm.org installs in
# /usr/lib/llvm-20, side by side, for the campaigns b7b of compilation.py. All of them run, and
# compilerlib links with each, on the Ubuntu 24.04 that has that one:
#   almalinux   the packages of AlmaLinux 9.7: ThinLTO
#   fedora      the packages of Fedora 43: a profile (PGO) and ThinLTO
#   llvm.org    the archive of the LLVM project: a profile, ThinLTO and BOLT. Its libraries hold
#               LLVM bitcode instead of machine code, and need its libc++
#   apt-static  apt.llvm.org's own static libraries, where its packages choose the shared ones
#   coretrace   our own, what llvm_pgo.sh packages, in $CORETRACE_LLVM: a profile and ThinLTO. It is
#               apt.llvm.org's with its two shared libraries and its clang replaced; the headers,
#               CMake's packages and every other program are the same files
#   before      the same from $CORETRACE_LLVM_BEFORE, to compare two of ours
#
#   llvm_builds.sh unpack <directory> <name>...   gives <directory>/<name>/{bin,include,lib...}
#   llvm_builds.sh prefix <prefix>                where its files are, if it is installed
#   llvm_builds.sh describe <name> <prefix>       says how a build was made, from its files alone
#
# What is downloaded is checked against the digests below.
set -euo pipefail

TOOLS="${LLVM_TOOLS:-/usr/lib/llvm-20/bin}"

ALMALINUX=https://vault.almalinux.org/9.7/AppStream/x86_64/os/Packages
ALMALINUX_PACKAGES=(
  "clang-20.1.8-3.el9.x86_64.rpm 5ab815f68133862e4f5d7e5003bc4982ae6e5f246a604ce9cdc5ba1b1a80a73f"
  "clang-libs-20.1.8-3.el9.x86_64.rpm f77ad75f5b9b02cbf170269f3014c033ef42bc5221f7043f32db1ada92227c05"
  "clang-devel-20.1.8-3.el9.x86_64.rpm abe64041a7a004758af5b6b3ce4b235f85f2f9218ff88f3a866494d896821f71"
  "llvm-libs-20.1.8-3.el9.x86_64.rpm b6a6a425c928efc3fc1112c2e1f83d1de207b1cfa6eabe6778cac915cd88b491"
  "llvm-devel-20.1.8-3.el9.x86_64.rpm 2ea936ef03a480a5d9968274516714a62ec4d7053676d7cb7dc762513b70d017"
)
FEDORA=https://dl.fedoraproject.org/pub/fedora/linux/releases/43/Everything/x86_64/os/Packages
FEDORA_PACKAGES=(
  "c/clang20-20.1.8-2.fc43.x86_64.rpm 6a0bc9e434a28ad189efd2273993ba786cc378271e67492ad22825525cc1f652"
  "c/clang20-libs-20.1.8-2.fc43.x86_64.rpm 58de4f5eb83fe09440d16f5c61b17840eff071674c7aed1440245ba4807b3396"
  "c/clang20-devel-20.1.8-2.fc43.x86_64.rpm 8dd4f648bfb70d2e319550d69c31622e74df0f6d77b892d4d9a24ff1c9414928"
  "l/llvm20-libs-20.1.8-2.fc43.x86_64.rpm 1751ae3f9dcbbfe2238ba934111085a9f05f11b94ae11ca1ee37b91638439f43"
  "l/llvm20-devel-20.1.8-2.fc43.x86_64.rpm 1df555702ab2a9493b5b733488dd561cc3b3ae23ba1292f800eed0547b766e60"
)
LLVM_ORG=https://github.com/llvm/llvm-project/releases/download/llvmorg-20.1.8
LLVM_ORG_ARCHIVE="LLVM-20.1.8-Linux-X64.tar.xz 1ead36b3dfcb774b57be530df42bec70ab2d239fbce9889447c7a29a4ddc1ae6"

fetch() { # <url> <digest> <file>
  curl -fsSL --retry 5 --retry-all-errors -o "$3" "$1"
  echo "$2  $3" | sha256sum -c --quiet -
}

# CMake's packages name every tool and library of a build, and refuse to load when one is
# missing. Some are in packages left out here: an empty file stands for each; nothing reads it.
stand_in_for_missing_files() { # <prefix>
  local config prefix path
  for config in "$1"/lib*/cmake/{llvm,clang}/*-{release,relwithdebinfo}.cmake; do
    [[ -e "$config" ]] || continue
    # The prefix as CMake finds it, from the file itself: those of AlmaLinux are links.
    prefix=$(readlink -f "$(dirname "$(readlink -f "$config")")/../../..")
    grep -oE '\$\{_IMPORT_PREFIX\}/[^ ";]+' "$config" | sort -u | while read -r path; do
      path="$prefix/${path#*/}"
      [[ -e "$path" ]] || { mkdir -p "$(dirname "$path")" && touch "$path"; }
    done
  done
}

unpack_packages() { # <directory> <name> <base url> <package and digest>...
  local root="$1/$2-root" name="$2" base="$3" package digest
  mkdir -p "$root"
  shift 3
  for package in "$@"; do
    read -r package digest <<< "$package"
    fetch "$base/$package" "$digest" "$root/package.rpm"
    bsdtar -xf "$root/package.rpm" -C "$root"
    rm "$root/package.rpm"
  done
  local prefix="$root/usr/lib64/llvm20" libraries
  ln -sfn "$prefix" "$root/../$name"
  # Where the shared libraries are: AlmaLinux has links to them under the prefix.
  libraries=$(dirname "$(readlink -f "$prefix/lib64/libLLVM.so.20.1")")
  # The same library under the name these distributions give it.
  ln -sf /usr/lib/x86_64-linux-gnu/libedit.so.2 "$libraries/libedit.so.0"
  # Their directories are not those of this system: the libraries are found from the program.
  patchelf --force-rpath --set-rpath "$libraries" "$(readlink -f "$prefix/bin/clang-20")"
  stand_in_for_missing_files "$prefix"
}

unpack() { # <directory> <name>
  local prefix="$1/$2" archive digest package file link from
  case "$2" in
    almalinux) unpack_packages "$1" "$2" "$ALMALINUX" "${ALMALINUX_PACKAGES[@]}" ;;
    fedora) unpack_packages "$1" "$2" "$FEDORA" "${FEDORA_PACKAGES[@]}" ;;
    llvm.org)
      read -r archive digest <<< "$LLVM_ORG_ARCHIVE"
      mkdir -p "$prefix"
      fetch "$LLVM_ORG/$archive" "$digest" "$prefix.tar.xz"
      # Of its 11 GiB, what compiling and linking need.
      xz -dc -T0 "$prefix.tar.xz" | tar -x -C "$prefix" --strip-components=1 --wildcards \
        '*/bin/clang' '*/bin/clang++' '*/bin/clang-20' '*/bin/lld' '*/bin/ld.lld' \
        '*/bin/llvm-ar' '*/bin/llvm-ranlib' \
        '*/lib/libLLVM*.a' '*/lib/libclang*.a' '*/lib/libPolly*.a' \
        '*/lib/cmake/llvm' '*/lib/cmake/clang' \
        '*/lib/clang' '*/lib/x86_64-unknown-linux-gnu' '*/include/llvm' '*/include/llvm-c' \
        '*/include/clang' '*/include/clang-c' '*/include/c++' \
        '*/include/x86_64-unknown-linux-gnu'
      rm "$prefix.tar.xz"
      stand_in_for_missing_files "$prefix"
      ;;
    apt-static)
      # Links to the files of the packages, but for CMake's, which choose the shared libraries:
      # copies that choose the static ones, those of Clang with the ones of LLVM they need.
      cp -rs /usr/lib/llvm-20/. "$prefix"
      rm -rf "$prefix/lib/cmake"
      cp -rL /usr/lib/llvm-20/lib/cmake "$prefix/lib/"
      sed -i -E 's/^(set\((LLVM_LINK_LLVM|CLANG_LINK_CLANG)_DYLIB) .*$/\1 OFF)/' \
        "$prefix/lib/cmake/llvm/LLVMConfig.cmake" "$prefix/lib/cmake/clang/ClangConfig.cmake"
      package='LLVMPasses;LLVMLTO;LLVMCoverage;LLVMExtensions;LLVMFrontendDriver'
      package+=';LLVMFrontendHLSL;LLVMFrontendOffloading;LLVMFrontendOpenMP;LLVMOption'
      package+=';LLVMWindowsDriver'
      sed -i -E "/INTERFACE_LINK_LIBRARIES/s/([\";])LLVM\"/\1$package\"/" \
        "$prefix/lib/cmake/clang/ClangTargets.cmake"
      ;;
    coretrace | before)
      from="${CORETRACE_LLVM:?}"
      [[ "$2" == coretrace ]] || from="${CORETRACE_LLVM_BEFORE:?}"
      if [[ -d "$from/lib/cmake" ]]; then
        # Installed from its packages, which hold all of the above.
        ln -s "$(readlink -f "$from")" "$prefix"
        return 0
      fi
      cp -rs /usr/lib/llvm-20/. "$prefix"
      # CMake finds the libraries from the place of its packages: copies, not links.
      rm -rf "$prefix/lib/cmake"
      cp -rL /usr/lib/llvm-20/lib/cmake "$prefix/lib/"
      for file in lib/libLLVM.so.20.1 lib/libclang-cpp.so.20.1 bin/clang; do
        # Its other names lead to it, no longer to the file of the packages.
        find "$prefix/$(dirname "$file")" -maxdepth 1 -type l | while read -r link; do
          [[ "$(readlink -f "$link")" == "$(readlink -f "/usr/lib/llvm-20/$file")" ]] || continue
          ln -sfn "$(basename "$file")" "$link"
        done
        rm "$prefix/$file"
      done
      cp "$from"/lib/*.so.20.1 "$prefix/lib/"
      cp "$from/bin/clang-20" "$prefix/bin/clang"
      chmod +x "$prefix/bin/clang"
      ;;
    *) echo "llvm_builds: unknown build $2" >&2; return 2 ;;
  esac
}

# The names of the functions of a binary: its symbols, or the compressed table of those that
# Fedora and AlmaLinux leave in theirs.
functions_of() { # <file>
  local table
  table=$(mktemp)
  if "$TOOLS/llvm-readelf" -SW "$1" | grep -q ' \.gnu_debugdata '; then
    "$TOOLS/llvm-objcopy" --dump-section ".gnu_debugdata=$table.xz" "$1" /dev/null
    xz -dc "$table.xz" > "$table"
    "$TOOLS/llvm-nm" "$table"
  else
    "$TOOLS/llvm-nm" "$1" 2> /dev/null || true
  fi
  rm -f "$table" "$table.xz"
}

# The tables that the loader reads whole when a program starts, packed (RELR) or not, and the
# newest glibc that a file asks for, with the mark of those that can read the packed one.
loading_of() { # <file>
  "$TOOLS/llvm-readelf" -dVW "$1" | awk '
    $2 ~ /^\((RELASZ|PLTRELSZ|RELRSZ|RELACOUNT)\)$/ { of[$2] = $3 }
    match($0, /Name: GLIBC_[A-Z0-9_.]+/) {
      name = substr($0, RSTART + 12, RLENGTH - 12)
      if (name !~ /^[0-9]/) mark = " and GLIBC_" name
      else if (split(name, part, ".") && part[2] + 0 > newest) newest = part[2] + 0
    }
    END {
      printf "relocations: %d bytes, %d of them for relative ones; %d bytes of packed ones; ",
        of["(RELASZ)"] + of["(PLTRELSZ)"], of["(RELACOUNT)"] * 24, of["(RELRSZ)"]
      print "asks for GLIBC_2." newest mark
    }'
}

describe() { # <name> <prefix>
  local prefix file needed profile member work functions promoted
  prefix=$(readlink -f "$2")
  echo "== $1: $("$prefix/bin/clang" --version | head -1)"
  profile=$(find "$prefix/" -name 'llvm-pgo.profdata' -print -quit)
  if [[ -n "$profile" ]]; then
    echo "ships the profile it was built with: $("$TOOLS/llvm-profdata" show "$profile" |
      grep -E '^(Total functions|Total count)' | tr '\n' ' ')"
  fi
  for file in bin/clang lib64/libclang-cpp.so.20.1 lib64/libLLVM.so.20.1 \
    lib/libclang-cpp.so.20.1 lib/libLLVM.so.20.1; do
    # Neither missing nor an empty stand-in.
    [[ -s "$prefix/$file" ]] || continue
    file=$(readlink -f "$prefix/$file")
    needed=$("$TOOLS/llvm-readelf" -d "$file" | sed -nE 's/.*NEEDED.*\[(.*)\]/\1/p' | tr '\n' ' ')
    functions=$(functions_of "$file")
    promoted="$(grep -c '\.llvm\.[0-9]' <<< "$functions" || true) functions promoted by ThinLTO"
    [[ -n "$functions" ]] || promoted="no table of its functions, ThinLTO cannot be told"
    echo "$(basename "$file"): $(stat -c %s "$file") bytes, $promoted," \
      "$("$TOOLS/llvm-readelf" -SW "$file" | grep -q '\.note\.bolt_info' &&
        echo 'rewritten by BOLT' || echo 'no mark of BOLT'); needs $needed"
    echo "  $(loading_of "$file")"
  done
  if [[ -s "$prefix/lib/libclangLex.a" ]]; then
    work=$(mktemp -d)
    (cd "$work" && "$TOOLS/llvm-ar" x "$prefix/lib/libclangLex.a" Lexer.cpp.o)
    member="$work/Lexer.cpp.o"
    echo "static libraries: $(file -b "$member" | cut -d, -f1)"
    if "$TOOLS/llvm-dis" "$member" -o "$work/Lexer.ll" 2> /dev/null; then
      echo "  Lexer.cpp: $(grep -cE '^define .*!prof' "$work/Lexer.ll") of" \
        "$(grep -c '^define' "$work/Lexer.ll") functions have an entry count from a profile" \
        "($(grep -oE '"InstrProf"|"SampleProfile"' "$work/Lexer.ll" | head -1))," \
        "$(grep -c '_ZNSt3__1' "$work/Lexer.ll") lines use libc++"
    else
      echo "  Lexer.cpp: $("$TOOLS/llvm-readelf" -SW "$member" |
        grep -cE ' \.text\.(hot|unlikely)\.' || true) sections placed by a profile"
    fi
    rm -r "$work"
  fi
}

# A project names the place where packages are installed, not a link to it.
prefix() { # <prefix>
  local real
  real=$(readlink -f "$1")
  [[ "$real" == /usr/lib/coretrace-* ]] || real=$1
  echo "$real"
}

command="${1:?usage: llvm_builds.sh unpack <directory> <name>... | prefix <prefix> | describe <name> <prefix>}"
shift
case "$command" in
  unpack)
    directory=$(readlink -f "$1")
    shift
    for name in "$@"; do unpack "$directory" "$name"; done
    ;;
  prefix | describe) "$command" "$@" ;;
  *) echo "llvm_builds: unknown command $command" >&2; exit 2 ;;
esac
