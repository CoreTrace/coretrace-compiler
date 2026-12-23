#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Builds of LLVM 20.1.8 for Linux x86_64 other than the one apt.llvm.org installs in
# /usr/lib/llvm-20, side by side, for the campaigns b7b of compilation.py. All of them run, and
# compilerlib links with each, on the Ubuntu 24.04 that has that one:
#   almalinux   the packages of AlmaLinux 9.7: ThinLTO
#   fedora      the packages of Fedora 43: a profile (PGO) and ThinLTO
#
#   llvm_builds.sh unpack <directory> <name>...   gives <directory>/<name>/{bin,include,lib...}
#
# What is downloaded is checked against the digests below.
set -euo pipefail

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
fetch() { # <url> <digest> <file>
  curl -fsSL --retry 5 --retry-all-errors -o "$3" "$1"
  echo "$2  $3" | sha256sum -c --quiet -
}

# CMake's packages name every tool and library of a build, and refuse to load when one is
# missing. Some are in packages left out here: an empty file stands for each; nothing reads it.
stand_in_for_missing_files() { # <prefix>
  local config prefix path
  for config in "$1"/lib*/cmake/{llvm,clang}/*-relwithdebinfo.cmake; do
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
  case "$2" in
    almalinux) unpack_packages "$1" "$2" "$ALMALINUX" "${ALMALINUX_PACKAGES[@]}" ;;
    fedora) unpack_packages "$1" "$2" "$FEDORA" "${FEDORA_PACKAGES[@]}" ;;
    *) echo "llvm_builds: unknown build $2" >&2; return 2 ;;
  esac
}

command="${1:?usage: llvm_builds.sh unpack <directory> <name>...}"
shift
case "$command" in
  unpack)
    directory=$(readlink -f "$1")
    shift
    for name in "$@"; do unpack "$directory" "$name"; done
    ;;
  *) echo "llvm_builds: unknown command $command" >&2; exit 2 ;;
esac
