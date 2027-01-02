# Packages of an LLVM compiled with a profile

LLVM and Clang as apt.llvm.org builds them, with one more option: a profile of what compilations run
(PGO). These packages install it beside the standard LLVM, for the programs that ask for it.

**They are trial packages.** They are an artifact of a workflow, unsigned, and published nowhere. Only
Ubuntu 24.04 on amd64 is built and tested.

## What is in them

| Package | Content | Needs |
| --- | --- | --- |
| `coretrace-llvm-20-libs` (48 MB, 215 MiB installed) | `libLLVM`, `libclang-cpp`, and the headers that Clang finds by itself. **All that a program built with compilerlib needs to run** | libraries of Ubuntu only |
| `coretrace-clang-20` (47 kB) | `clang` and `clang++` | `-libs`, and the compiler libraries that apt.llvm.org's `clang-20` asks for |
| `coretrace-llvm-20-dev` (102 kB) | CMake's packages, and links to the headers, static libraries and tools of the standard LLVM. **Only to build programs** | both, and `llvm-20-dev` and `libclang-20-dev` of apt.llvm.org, of the same version of LLVM |

- The three are of one revision: each asks for the exact version of the others.
- Everything is in `/usr/lib/coretrace-llvm-20`. The loader, the shell and CMake do not look there by
  themselves: **the standard LLVM stays the default one**, and nothing of it is replaced.
- Nothing runs when they are installed: no script, no `ldconfig`, no alternative, no variable.
- Our `clang` finds what the standard one finds beside itself, if it is installed: the sanitizers of
  `libclang-rt-20-dev`, `lld-20`, and the LTO plugin of `llvm-20-linker-tools`. These are not rebuilt.
  The tools for other devices (CUDA, HIP) are not covered.

The headers that Clang finds by itself are the maintainers' files, copied: each one that the build made
was compared with theirs. `-dev` copies nothing but CMake's packages: the headers of LLVM and Clang are
those that this LLVM was built with. This is why it asks for the maintainers' packages, and refuses
those of Ubuntu, which are of 20.1.2.

## Choosing it

| To | Do |
| --- | --- |
| build a project with it | `cmake -DLLVM_DIR=/usr/lib/coretrace-llvm-20/lib/cmake/llvm -DClang_DIR=/usr/lib/coretrace-llvm-20/lib/cmake/clang` |
| run one command on it | `LD_LIBRARY_PATH=/usr/lib/coretrace-llvm-20/lib command` |
| compile with it | `/usr/lib/coretrace-llvm-20/bin/clang` |
| go back | leave out the options, or remove the packages: a program that was built with it then finds the standard libraries by itself |

compilerlib takes its `clang` and its headers from `LLVM_DIR`: nothing else has to be told. Once the
packages are removed, it falls back on `clang-20` of the `PATH`, or on `CT_CLANG_RESOURCE_DIR`.

The path of the libraries is in the programs that CMake builds (`RUNPATH`). `cmake --install` takes it
out unless the project keeps it: see `CMAKE_INSTALL_RPATH_USE_LINK_PATH`.

## Names and versions

`coretrace-llvm-<major>-libs`, `coretrace-clang-<major>`, `coretrace-llvm-<major>-dev`, in
`/usr/lib/coretrace-llvm-<major>`. The major version is in the name, as in those of the maintainers:
two of them can be installed together. The prefix `coretrace-` keeps them apart from the maintainers'
packages, which they never replace.

```text
20.1.8 +coretrace 0.1 ~ubuntu24.04
  |         |     |        |
  |         |     |        the system it was built on: one version, several systems
  |         |     the revision: 0.x is a trial; 1, 2... once published
  |         marks the build as ours
  the version of LLVM
```

- **The revision grows** when anything changes for one version of LLVM: the recipe of the maintainers,
  the profile, its exclusions, these packages. It starts again at 1 with a new version of LLVM.
- The order is the one that an update needs: a trial, then revision 1, then 2, then the next LLVM; and
  Ubuntu 22.04 before 24.04, for a system that is upgraded.
- A version never comes back with other files. Where it is published, a tag of the same name tells its
  sources.
- The exact version of the maintainers' source package is in the field `Built-Using`, and in
  `provenance.txt` with its digests, the options that were added, the digest of the profile, and
  those of the files that were measured.

## The functions left out of the profile

A profile makes the compiler inline more. Some functions of templates are then inlined in the one
place that calls each, and disappear from the library, although **a program can ask for them and
cannot compile them by itself**: their definition is in no header. Four were lost with LLVM 20.1.8.

Eight functions are therefore left without a profile, these four and those that call them (`INLINED`
in [`llvm_recipe.sh`](../../scripts/bench/llvm_recipe.sh)). They are compiled as the maintainers
compile them. None of the 258 functions that a program can need is missing any more.

| Lost without this | Left out with it, because it calls it |
| --- | --- |
| `SymbolTableListTraits<Instruction, …>::setSymTabObject<Function *>` | `BasicBlock::setParent` |
| `RedeclarableTemplateDecl::addSpecializationImpl<FunctionTemplateDecl>` | `FunctionTemplateDecl::addSpecialization` |
| the same for `ClassTemplateDecl` | `ClassTemplateDecl::AddSpecialization` |
| the same for `VarTemplateDecl` | `VarTemplateDecl::AddSpecialization` |

**This list is only true of one version of LLVM and one profile.** It has to be found again with each:

1. Build with the profile and the present list. `llvm_recipe.sh` stops if the list no longer names
   exactly eight functions of the profile: one was renamed, or is gone.
2. Run the campaign `b9-abi`. `lost_symbols.py` lists every symbol that is gone and that a program can
   need, from the headers. **It must find none.**
3. If it finds one, add it and the functions that call it, and build again.
4. For a new major version, also build once without the list: what is not lost then no longer has to
   be in it.

## Packages of another version

What has to be done when the maintainers publish a new version. *Machine* is time on a GitHub runner,
as measured for 20.1.8; most of it needs no one.

| | Step | Point release (20.1.8 to 20.1.9) | New major version (20 to 22) | Machine |
| --- | --- | --- | --- | --- |
| 1 | Name the version: `PACKAGE` and `SNAPSHOT` in `llvm_recipe.sh`, the image of that date in `benchmarks.yml` | yes | yes, and the major version where the scripts name it | |
| 2 | Read what changed in the recipe of the maintainers: `debian/rules`, the names of the files | a few lines | to be studied: the options and the library names change | |
| 3 | **Control**: their recipe as it is must give their files (`llvm-recipe` without a profile) | yes | yes | 1 h 05 for the first clang, which serves again, then 1 h 45 |
| 4 | The profile | the same one: functions that changed are compiled without it, and counted | a new one (`llvm`, `llvm-profile`): the training sources may need an update | 1 h |
| 5 | The functions left out of it, as above | check | find again | one more build for a major version |
| 6 | **Build twice**, one of them from nothing, and compare: the same files | yes | yes | 1 h 20, and 2 h 25 to 3 h from nothing |
| 7 | Write their digests in `<version>-<system>.sha256` | yes | yes | |
| 8 | Packages, and their checks (`llvm-packages`) | yes | yes | 3 min, then 10 min side by side |
| 9 | Compatibility and speed on the installed packages (`b9-check`, `b9-abi`, `b9-upstream`, `b9-homogeneous`, `b9`, `b9-docker`, `b9-consumers`) | yes | yes | 2 h 40, side by side |

`build.sh` refuses files whose digests are not the ones of step 7, and headers that are not those of the
maintainers. The steps follow one another by hand today: each is a run of the workflow that names the
one before. Nothing watches apt.llvm.org for a new version.

**When to do it.** A consumer moves to a version: then, and only then. `coretrace-llvm-<major>-dev` asks
for the maintainers' packages of the same version of LLVM. For a branch that is over, such as 20, they
no longer change. For one that is still maintained, apt.llvm.org replaces them as soon as a new point
release is out, and `-dev` cannot be installed any more until it is built again; `-libs` and `clang` are
not concerned.

## Other systems and architectures

Not done. What would change, and what would not:

| | Shared by all | Of each system and architecture |
| --- | --- | --- |
| Recipe, packages, checks | the scripts, `control.in`, `rules`, `check.sh`, `consumers.sh` | |
| Names | the three packages, the prefix, the convention | the end of the version: `~ubuntu22.04`, `~debian13` |
| Sources | LLVM, the maintainers' patches | their package for that system, the image and the date |
| Profile | one for each version of LLVM, for all systems of one architecture | another architecture needs its own: its back end is another one |
| Results | | `<version>-<system>.sha256`, a file for each, and a build for each |

The system is read where the packages are made, not written in the scripts. A second system would turn
the four values of step 1 into a file of its own, `<system>.env`, which the recipe reads and the
workflow lists: the scripts would not be copied. That file does not exist yet, since there is only one.
