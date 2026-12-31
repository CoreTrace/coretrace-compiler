# Changelog

Notable changes per release of CoreTrace Compiler. Versions follow
[Semantic Versioning](https://semver.org), derived from the
[Conventional Commits](https://www.conventionalcommits.org) this repository enforces
(see [CONTRIBUTING.md](CONTRIBUTING.md)): a `feat` moves the minor, a `fix` or `perf`
the patch. While the version is below 1.0.0, the command line, the compilerlib API and
the runtime ABI between instrumented objects and the runtime may change in a minor
release; such changes are listed under **Behaviour changes**.

From v0.8.0 on, each release also has detailed notes on the
[releases page](https://github.com/CoreTrace/coretrace-compiler/releases), citing every
pull request.

## Unreleased

### Tests and CI

- `scripts/bench/compile_time.py` compares two revisions of compilerlib outside instrumentation:
  the time, the CPU time and the peak memory it takes to compile Lua, SQLite and half of Catch2,
  the bitcode and the diagnostics. It measures the base twice in each repetition, so that its
  report tells a change from the noise of the machine. The Benchmarks workflow runs it on demand,
  with its suite `compile-time`; a pull request that changes the benchmarks runs its tests and
  its quick mode (#276).

## v0.14.0 (2026-12-16)

compilerlib follows Clang's driver in every mode. A compilation to memory, to a module or with
`--instrument` fails after an error of the driver, as clang does, and `-###` and `-fdriver-only`
run no job. With `-working-directory`, a compilation that runs no job leaves the process where it
is. At -O0, the allocation pass no longer takes a time quadratic in the allocations stored into
one local variable.

The `cc` options and the runtime ABI are those of 0.13.0, and the runtime is unchanged: objects
instrumented by 0.13.0 link with the 0.14.0 runtime, and the other way round. The compilerlib API
keeps its signatures. Two behaviours of `compile` and `compileToModule` change (see Behaviour
changes), which makes this a minor release.

### Behaviour changes

- **A driver error fails a compilation in every mode.** A compilation to memory, to a module
  (`compileToModule`) or with `--instrument` now fails when Clang's driver reports an error, and
  gives no output: no IR, no module, no object. It printed the error and gave its output, where
  clang and a plain compilation to a file fail. This includes an option of GCC's that Clang
  rejects, such as `-fno-var-tracking-assignments`. A driver warning, such as an unused argument,
  lets the compilation go on (#268, #264).
- **`-###` and `-fdriver-only` run no job in every mode.** Where compilerlib runs the jobs
  itself, with `--instrument`, with `--ct-optnone`, to memory or to a module (`compileToModule`),
  it ran them: it wrote the object, gave the IR or the module, and linked, with `-###` in the
  process's working directory rather than in the one of `-working-directory`. As with clang,
  `-###` now prints the jobs and `-fdriver-only` logs them, and neither runs any: the output in
  memory is empty, and `compileToModule` fails, with no module. With `-fdriver-only`, the driver
  still writes a file that `-MJ` asks for (#272, #270).

### Fixes

- **A compilation that runs no job leaves the process where it is**, with `-working-directory`.
  A compilation refused before its jobs ran moved the process to the directory when one of its
  jobs would have run as a program of its own, as a link does: a compilation to memory or to a
  module (`compileToModule`) of a source without `-c` or `-S`, and one with an error of Clang's
  driver. So did a compilation with `-fdriver-only`, whose jobs Clang's driver only logs. A
  compilation that links or assembles still moves the process, as clang does (#271, #267).

### Performance

- **Allocations stored into one variable.** At -O0, the allocation pass took time quadratic in
  the allocations stored into one local variable that the function never reads, or reads only
  before them: for each of them, it walked all the uses of the variable again to find out
  whether the variable is read. It now keeps the answer for each variable while it collects the
  allocation sites and releases the unused results. On macOS arm64 with LLVM 20, instrumenting
  32,000 such allocations at -O0 takes 50 ms instead of 4.1 s, and 32,000 calls of a function
  that returns its allocation 29 ms instead of 8.7 s; the instrumented IR is the same
  (#274, #256).

### Tests and CI

- Tests of the allocation pass check the releases of allocations stored into one variable: those
  stored into a variable never read are each released at once, blocks returned by a function
  included; those stored into a variable read before them are released before the return; and
  each variable decides for the allocations stored into it (#274, #256).
- `scripts/bench/instrument_time.py` also measures how the time of instrumentation grows with
  the allocations of a function stored into one variable that it never reads (#274, #256).
- Unit tests of `compile` and `compileToModule` check that a compilation in memory, to bitcode in
  memory, with `--instrument` or to a module fails after an error of Clang's driver, and that a
  compilation to IR text in memory goes on after a driver warning (#268, #264); that a
  compilation refused, printed or only logged leaves the process in its directory (#271, #267);
  and that with `-###` or `-fdriver-only`, an instrumented compilation writes no object, a link
  with `--ct-optnone` no program, a compilation to memory gives no output and one to a module
  fails, while `-###` prints the jobs of an instrumented compilation (#272, #270).

### Known issues

- With `-working-directory` and CodeView debug information, the name of the object recorded in
  the debug information is a path in the process's working directory (#266).
- With `--ct-autofree`, a block that `posix_memalign` allocates is never released when it is
  written through its pointer (#258), and is released at the return rather than after the call
  when it is never read (#259).
- With `--ct-autofree` at -O0, a block that a function writes through `*p` is not released before
  the function returns, where one written through `p[0]` is (#273).
- On Windows, code of a DLL that runs after the terminator of its copy of the runtime, and goes
  through that copy, leaves memory allocated once `FreeLibrary` has unloaded the DLL (#227).

## v0.13.0 (2026-11-17)

compilerlib compiles from several threads at once: each compilation has a working directory of
its own, which `-working-directory` sets without moving the process, and `compileToModule`
gives the `llvm::Module` of a compilation in a context of the host, instead of text or bitcode
to read back. With the vtable diagnostics, the runtime no longer hangs in a child of `fork()`
or while a library loads. On Windows, a DLL that links the runtime names its symbols, reports
its leaks at process exit and frees its runtime state when it is dynamically unloaded.
Instrumentation is faster at -O0: the bounds pass, and the releases of the allocation pass before
a return, no longer take a time quadratic in the length of a function.

The `cc` options and the runtime ABI are those of 0.12.0. The compilerlib API gains
`compilerlib/compile_module.hpp`, and `compile` keeps its signature; the declarations of
`compilerlib/frontend/no_instrument_action.hpp` and `optnone_action.hpp` moved to headers that
these include. One behaviour of `compile` changes: with `-working-directory`, the process stays
where it is unless a job runs as a program (see Behaviour changes). Objects instrumented by
0.12.0 link with the 0.13.0 runtime, and the other way round.

### Features

- **Compilations from several threads.** `compilerlib::compile` may run from several threads at
  once: each compilation reads and writes files through a file system of its own, whose working
  directory `-working-directory <dir>` moves while the process's stays. A host compiles each
  command of a compilation database in its directory that way, instead of moving the process
  under a lock. A compilation with a job that runs as a program, such as a link, and one that
  passes `-mllvm`, `-mdebug-pass`, `-mlimit-float-precision` or `-ftime-report` must not run
  while another one does (#262, #261).
- **Compiling to a module.** `compilerlib::compileToModule`, from
  `compilerlib/compile_module.hpp`, gives the module that `compilerlib::compile` writes as text
  or bitcode, created in an `llvm::LLVMContext` of the host, instead of writing it for the host
  to read it back. Its arguments are those of an LLVM IR compilation; the output file is not
  written, and the other files the arguments ask for, such as a dependency file, are. The
  context keeps its own setting of value names, except with LLVM 16, where a context that
  discards them keeps them after a compilation that names values. It keeps its diagnostic
  handler too, which the compilation does not call, whether the compilation succeeded, failed,
  or crashed and was recovered. With `-working-directory`, it compiles from several threads
  at once as `compile` does, each with a context of its own (#265, #263).

### Behaviour changes

- **`-working-directory` leaves the process where it is** when every job of the compilation runs
  in the process: a compilation to a file or to memory, instrumented or not. The process was
  left in `<dir>`. A compilation that links or assembles still moves the process to `<dir>`, as
  clang does (#262, #261).

### Fixes

- **A child of `fork()` and the vtable diagnostics, on Linux.** With `--ct-vtable-diag`, a
  child of `fork()` could hang. The runtime looked the modules up through `dl_iterate_phdr`,
  whose lock glibc does not reset in the child (2.39 checked): a child forked while another
  thread of its parent held it waited forever, in its first virtual call, or in its own
  `dlopen` when a thread of the runtime held it. The child could also wait for a cache of the
  runtime that another thread of the parent was initializing. The runtime now looks the
  modules up through `_dl_find_object`, which takes no lock (glibc 2.35 and later), and
  initializes its caches when the program starts (#222, #206).
- **A child of `fork()` on macOS, when Objective-C objects are tracked.** The child hung inside
  `fork()`: libSystem's own fork handlers release objects in the child before the runtime's
  handler gives its locks back, and the runtime's hook of `-[NSObject dealloc]` waited for the
  allocation table's lock. While the forking thread holds the runtime's locks, the hook now
  forgets the object's record under the lock it holds, without its trace line (#221, #207).
- **Symbols of a DLL loaded in place of another, on Windows.** The `symbol` and `demangled`
  lines of a virtual call box could name a function of a DLL unloaded since, once another DLL
  was loaded at its address, even at the same path with the same time stamp: DbgHelp kept the
  modules it had listed. The runtime now follows the loader's notifications, and before it
  names a call target, has its session drop the modules unloaded since and list the modules
  loaded; when that fails, the box names nothing (#220, #208).
- **DbgHelp shared with the program, on Windows.** The runtime initialized DbgHelp on the
  program's own session, `GetCurrentProcess()`, and each copy of the runtime, in the executable
  and in each DLL that links it, called DbgHelp under a lock of its own. Each copy now has a
  session of its own, which the copy in a DLL closes when `FreeLibrary` unloads the DLL, unless
  DbgHelp is still busy then, and leaves to the system when the process terminates, as
  Microsoft's `DllMain` guidance asks; all of them take one lock per process, a semaphore that a
  program using DbgHelp can take too. A box waits 500 ms at most for it, and a name it could not
  decode meanwhile is decoded at the next box (README, "DbgHelp on Windows") (#228, #208, #226).
- **A virtual call named while a library loads, on Linux.** With `--ct-vtable-diag`, the runtime
  named the target of a virtual call with `dladdr`, which waits for the lock that `dlopen` holds
  while it runs the constructors of the library it loads (glibc 2.39 checked). A constructor
  that waited for a thread making such a call, as a thread pool's start does, never returned.
  The runtime now reads the symbol from the tables of the module that `_dl_find_object` finds
  (glibc 2.35 and later), and does not call `dladdr` for an address that no module holds (#229, #223).
- **Fork handlers registered before the runtime's.** A handler that `pthread_atfork` registered
  before the runtime's, by a global object of the program or a library initialized first, runs
  while the forking thread holds every lock of the runtime: in the parent around `fork()`, and in
  the child before the runtime gives its locks back. When it called into the runtime, with a
  traced virtual call or an instrumented allocation, it waited forever for a lock its own thread
  held. The runtime now takes and releases none of its locks on that thread meanwhile (#230, #224).
- **The leak report of a DLL that links the runtime, on Windows.** Such a DLL has a copy of the
  runtime and of its allocation table of its own. That copy reported its leaks only when its TLS
  callback received a non-null `lpvReserved` at process exit, which the four Windows jobs never
  saw: the DLL's leaks went unreported. With the static C runtime, which `cc` links by default,
  the copy now reports them when the process exits, after the DLL's `atexit` handlers, the
  destructors of its global objects and its destructor functions, whether the program returns
  from `main`, calls `ExitProcess`, or the DLL calls `exit()`; it still reports nothing when
  `FreeLibrary` unloads the DLL (#234, #232).
- **Crash backtraces after a DLL was unloaded, on Windows.** With `CT_BACKTRACE`, the crash
  handler named the frames through the runtime's DbgHelp session without bringing its modules up
  to date: a frame in a DLL loaded at the address of a DLL unloaded since could be named after
  the unloaded DLL's functions. The handler now brings the session's modules up to date when it is
  installed, and prints bare the frames of the modules that the loader has unloaded since they
  were last brought up to date. When it cannot tell, after more unloads than the runtime keeps
  track of, it names only the frames of the executable and of the module that holds the runtime's
  copy; it names none once the runtime has stopped following the loader, when that module
  detaches (README, "DbgHelp on Windows") (#235, #225).
- **Memory kept after a DLL unloaded, on Windows.** The copy of the runtime in a DLL that links it
  keeps the names it decodes for the vtable boxes in a cache that is never destroyed, so that code
  that runs at exit still prints boxes. When `FreeLibrary` unloaded the DLL, that cache stayed
  allocated, and each load of the DLL built another one: 488 bytes per load and unload in the
  measurement of #227, whose DLL decoded two names. The copy now frees the cache when `FreeLibrary`
  unloads the DLL, after the DLL's destructors, whose boxes still name types (#240, #227).
- **The crash handler of an unloaded DLL, on Windows.** With `CT_BACKTRACE`, the copy of the
  runtime in a DLL that links it installed its crash handler over the filter installed before it,
  and nothing put that filter back. Once `FreeLibrary` had unloaded the DLL, an exception that
  nothing handled ended the process without a backtrace: neither the executable's handler nor a
  filter that the program had installed before the DLL ran. Only the executable's copy installs the
  crash handler now: it reports the crashes in an instrumented DLL's code too, and a DLL's copy
  leaves the process's filter alone. An instrumented DLL that a program without the runtime loads
  reports no crash any more (README, "Crash handler on Windows") (#241, #236).
- **Memory kept by a DLL that allocates, after it unloaded, on Windows.** The copy of the runtime in
  a DLL that links it never destroyed its allocation table, nor freed what its block index grew
  into, its quarantine's queue or the blocks that its quarantine held. A DLL that allocated and
  freed through its copy left them allocated at each load and unload: about 42 KB per cycle for 64
  blocks of 64 bytes freed, and 957 KB for 5000 blocks of 16 bytes, in a probe of #227. The copy now
  frees them when `FreeLibrary` unloads the DLL, after the DLL's exit-time code, and keeps them when
  the process exits, for the leak report (#242, #227).
- **Unmapping a recorded page, on Windows.** The runtime's `munmap` dropped the record of a
  mapping that it had recorded with its allocation table's lock held, outside the runtime's own
  work. When the release of that record came back to the runtime's entry points, as through the
  copies of the library's inline functions that an instrumented module compiles (#197), it waited
  for that lock, which its own thread held, and the unmap never returned: a test DLL whose
  operators new and delete go through the runtime hung in each of the four Windows jobs. `munmap`
  now drops the record as the runtime's own work (#245, #243).
- **`LICENSE` and `NOTICE` in the install prefix.** `cmake --install` installed neither, which
  Apache-2.0 asks redistributions to carry. Both now go to `share/doc/coretrace-compiler/`, in
  the `licenses` component (#249, #250).
- **Functions that return a `long double`, with the trace module.** The trace pass extended every
  floating-point return value to the `double` it prints. A `long double` is wider on x86-64
  (x86_fp80) and on AArch64 Linux (fp128), so the instrumented module was invalid: with the
  default modules, a function that returns one failed to compile with "CoreTrace bug: DestTy too
  small for FPExt". The value is now truncated (#251).
- **Bounds checks of a pointer assigned in a condition, at -O0.** The bounds pass replaced a
  pointer loaded from a variable written once by the value stored there, even where that value is
  not defined: `while (s && (p = find()) != 0) p->x = 1;` failed with "Instruction does not
  dominate all uses". The stored value is now used only where it dominates the access (#251).
- **`--ct-optnone` and the functions of a namespace or an `extern "C"` block.** The frontend
  hands a namespace or a linkage block to its consumers whole, and `--ct-optnone` only annotated
  the functions it received directly: the functions inside kept being optimized. They now get
  `optnone` too, so fewer functions are optimized at -O1 and above (#251).
- **`CT_DEBUG_AUTOFREE` read from several threads.** The allocation pass read the variable into
  two plain statics on its first use, on which two threads instrumenting modules at once raced.
  It is now read once, into a constant (#251).
- **A relative `-working-directory`** names a directory relative to the process's working
  directory. The compilation failed: the `-cc1` job resolved it again from the directory the
  driver had moved to (#262, #261).
- **Objects linked alone with `-working-directory`** are read in that directory, to choose
  between the C and C++ drivers. They were looked up in the process's working directory, and
  the link failed with `failed to inspect object` (#262, #261).

### Performance

- **Instrumentation passes.** At -O0, the bounds pass read every use of a pointer variable again
  at each access through it, which made it quadratic in the length of a function: it now finds
  the single store of each variable once per function. The allocation pass went through every
  allocation site of the module for each function, and through every instruction of the module
  for the calls to `operator new` and `delete`: it now reads the sites of the function, and the
  users of those operators. On macOS arm64 with LLVM 20, instrumenting 16,000 writes through one
  pointer at -O0 takes 25 ms instead of 694 ms when a call returned the pointer, and 21 ms
  instead of 732 ms when it is a parameter (`scripts/bench/instrument_time.py`). On four cores
  with LLVM 18, the allocation pass ran about 3 times faster on 2,000 functions (#251).
- **compilerlib compiled once for both libraries.** `compilerlib_static` and `compilerlib_shared`
  each compiled compilerlib's sources. They now take the objects of one object library,
  `compilerlib_objects`, which are position-independent in both. A project that fetches this one
  with FetchContent, as the analyzers do, builds both libraries by default: it compiles 14
  objects instead of 28 (#251).
- **Clang's frontend headers.** `args.cpp`, `toolchain.cpp` and the consumers of `--ct-optnone`
  and `no_instrument_function` no longer include Clang's frontend headers, which they do not use
  (#251).
- **The toolchain and runtime paths.** They are defined on `toolchain.cpp` alone, the only source
  that reads them, instead of on every source of compilerlib and `cc`: changing them recompiles
  `toolchain.cpp` alone, and a compiler cache can reuse the other objects across build
  directories (#251).
- **Precompiled headers with Clang.** With Clang and CMake 3.19 or later, the LLVM and Clang
  headers of compilerlib's sources are precompiled, which nearly halves the CPU time compiling
  them. They are left out with GCC, AppleClang, clang-cl and a compiler launcher such as ccache;
  `-DCORETRACE_COMPILER_PCH=OFF` turns them off (#251).
- **Auto-free releases in the block of a return.** At -O0, the allocation pass took time
  quadratic in the allocations that share a block with their function's return: before releasing
  each of them there, it asked the dominator tree whether the allocation dominates the return, and
  LLVM walked the block again to answer after each release inserted in it. A return ends its
  block, so the pass now releases such an allocation without asking. On macOS arm64 with LLVM 20,
  instrumenting 16,000 of them at -O0 takes 55 ms instead of 13.9 s
  (`scripts/bench/instrument_time.py`); the instrumented IR is the same (#254, #252).

### Internal

- **Fewer lookups of the loader while a module detaches, on Windows.** When the module that
  holds a copy of the runtime detached, at `FreeLibrary` or at process termination, the copy
  called `GetModuleHandleW(nullptr)` to tell the executable from a DLL, and
  `GetModuleHandleW(L"ntdll.dll")` then `GetProcAddress` to find `LdrUnregisterDllNotification`.
  Each copy now reads both when the module attaches, and keeps them; it still calls
  `LdrUnregisterDllNotification` at detach, to stop its watch of the loader. The change is
  preventive: a report for Microsoft's WIL library describes a `GetModuleHandleW` call that hung
  at process termination, but no hang of the runtime has been reproduced. A virtual call box that
  a destructor prints at detach still calls DbgHelp. With `--ct-vtable-diag`, it also calls
  `GetModuleHandleExA`, `GetModuleFileNameA` and `GetModuleHandleA`, and looks
  `GetCurrentThreadStackLimits` up the first time an address lies in no module. A test checks
  that neither the executable's copy nor a DLL's makes the removed lookups at detach (#247, #231).

### Tests and CI

- The jobs of the Build and clang-format workflows that ran on `ubuntu-latest` run on Ubuntu
  24.04, and the format check installs and runs clang-format 18. `ubuntu-latest` had moved to
  Ubuntu 26.04, where clang-format 19 ran and apt.llvm.org has no LLVM 20. `scripts/format.sh`
  and `scripts/format-check.sh` run the binary that `CLANG_FORMAT` names and print its version
  (#238, #237).
- A job of the Build workflow builds compilerlib and its unit tests with ThreadSanitizer, and
  runs the tests of `-working-directory`, eight threads compiling at once included. LLVM and
  Clang come from packages built without ThreadSanitizer, so a race inside their code goes
  unseen (#262, #261).
- When `sbrk()` fails in the sbrk test of the full allocation table, the test reports `errno`,
  the program break and the mapping above it, `RLIMIT_DATA`, and the memory of the process and
  of the system (#239, #233).
- Unit tests check that `compileToModule` gives the module that `compile` writes as text, at -O0
  and -O2, instrumented or not, and the module of a bitcode compilation, whose dependency file is
  written and output file is not; that it fails on a compilation to an object and on a broken
  source; that the context keeps its setting of value names; and that it keeps its diagnostic
  handler, reports to it and takes another compilation after one that Clang's backend ends
  early, on an optimization record it cannot set up or a module it cannot link in, and after a
  crash that the host recovers; and that eight threads, each with a context and a working
  directory of its own, each get the module of their own sources (#265, #263).
- The Docker tests build and test the image in a job per architecture, each on a runner of its
  own architecture: arm64 on `ubuntu-24.04-arm` instead of under QEMU on an amd64 runner. Under
  QEMU's user-mode emulation, `sbrk()` failed now and then in the sbrk test of the full
  allocation table: the page above the program break was taken by a mapping that the process
  does not list (#246, #233).
- On macOS, the test of in-memory bitcode that checks that no temporary file is created detects
  the SDK before it points `TMPDIR` at the directory it checks. Under ctest, the detection ran
  `xcrun` with that `TMPDIR`, and the test failed when `xcrun` left its cache, `xcrun_db`, there
  (#255, #253).
- Unit tests compile a function that returns a `long double` with the trace module, a pointer
  assigned in the right operand of `&&` at -O0 with the default modules, and functions in a
  namespace and an `extern "C"` block with `--ct-optnone`. A test of the bounds pass checks that
  a variable stops being resolved to its stored pointer once a check uses it (#251).
- Tests of the bounds pass check that a call result stored in a variable is the base of the
  accesses after the call, and not of those before it in the same block, but is the base of every
  access of a block that no path reaches (#251).
- `scripts/bench/instrument_time.py`, which the Benchmarks workflow runs, measures how the time
  of instrumentation grows with the writes of a function through one pointer, which a call
  returned or a parameter holds (#251).
- Tests of the allocation pass check where allocations are released before their function
  returns: those of the return's block before it, in their order; one made before a branch before
  the returns of both sides, and one made in the block of a return before that return only; one
  in a block that no path reaches before the return of that block (#254).
- `scripts/bench/instrument_time.py` also measures how the time of instrumentation grows with the
  allocations of a function released before its return (#254, #252).
- A test of the allocation pass checks that an allocation made in the body of a do-while loop is
  released before its function returns, and that the release frees the block of the last
  iteration (#260, #257).

### Documentation

- The README describes compiling to a module with `compileToModule` (#265, #263).
- `NOTICE` dates the copyright from 2025, when the code began, credits the CoreTrace
  contributors alongside Hugo Payet and links the repository. It keeps only these
  attribution notices, without the license header meant for source files (#248).
- The README and `compilerlib/compiler.h` describe compiling from several threads, with
  `-working-directory`, and its limits (#262, #261).

### Known issues

- In memory, to a module and with `--instrument`, a compilation goes on after an error of
  Clang's driver, such as an unknown argument or a working directory that does not exist: it
  prints the error and gives its output, where clang and a plain compilation to a file fail
  (#264).
- With `-working-directory` and CodeView debug information, the name of the object recorded in
  the debug information is a path in the process's working directory (#266).
- With `-working-directory`, a compilation to memory or to a module that is refused because its
  arguments give more than one job leaves the process in that directory (#267).
- With `--ct-autofree`, a block that `posix_memalign` allocates is never released when it is
  written through its pointer (#258), and is released at the return rather than after the call
  when it is never read (#259).
- At -O0, the allocation pass takes a time quadratic in the allocations stored into one local
  variable (#256).
- On Windows, code of a DLL that runs after the terminator of its copy of the runtime, and goes
  through that copy, leaves memory allocated once `FreeLibrary` has unloaded the DLL (#227).

## v0.12.0 (2026-10-22)

Release traces name the kind and the allocation site of each block, and the Windows runtime
traces allocation events as the POSIX runtime does. compilerlib runs each `-cc1` job on a
thread with the 8 MiB stack Clang expects, so that a host can compile from a thread with a
small stack. Instrumented compilations print Clang's diagnostics, honour `-Rpass`,
`-ftime-trace` and warning options, and reject `-flto`. The leak report runs after the
exit-time code of shared libraries and DLLs, the runtime writes each trace line and box in one
system call, and allocations no longer slow down once the allocation table has been full.

The public interfaces do not change: the compilerlib headers, the C entry point, the `cc`
options and the runtime ABI are those of 0.11.1. Objects instrumented by 0.11.1 link with the
0.12.0 runtime, and the other way round; the traces then depend on the runtime only, so the
0.11.1 runtime names neither the kind nor the site of a release.

### Features

- **Kind and site of a release.** The trace of a release names the kind and the allocation
  site of its block on every system, as the Windows runtime did:
  `tracing-free ptr=... size=16 kind=malloc alloc_site=...` (#195, #188).

### Behaviour changes

- **Allocation traces on Windows.** The Windows runtime traces allocation events in the words
  of the POSIX runtime: the `tracing-malloc` boxes and the other allocation boxes,
  `tracing-free`, `tracing-delete` and `tracing-delete-array`, `(double free)`, one
  `tracing-realloc` box per resize instead of an allocation and a release, and the auto-free
  lines, instead of `ct: alloc`, `ct: free` and `ct: free skipped ... (already freed)`. Its
  boxes have ASCII corners, as its other boxes do (#195, #188).
- **Instrumented LTO is rejected.** `--instrument` with `-flto` or `-flto=<mode>` fails with
  an error instead of writing bitcode without its summary, whose link-time optimization would
  run again on the instrumented code, untested. `-fno-lto` after them is accepted, and plain
  compilations keep LTO (#170, #163).
- **Diagnostics of instrumented compilations** are printed as clang prints them, with source
  excerpts and option names, instead of one line each (#172).
- **An empty `NO_COLOR`** no longer turns off the colors of the trace; a non-empty value still
  does, as no-color.org specifies (coretrace-log v1.1.1, #215).
- **A host's time-trace profiler no longer records the compilation.** Each `-cc1` job runs on a
  thread of its own (#218, #204), so the profiler a host runs on its own thread, started with
  `llvm::timeTraceProfilerInitialize`, does not record it. With `-ftime-trace`, the job writes
  its own trace file, where it was recorded by that profiler and wrote no file before.

### Fixes

- **`-ftime-trace`** writes its file, as with clang, for plain and instrumented compilations;
  an instrumented trace also covers the instrumentation (#171, #166).
- **Diagnostics of the optimization and code generation of instrumented code** go through
  Clang's diagnostics, as for plain code: `-Rpass`, `-Rpass-missed` and `-Rpass-analysis` print
  their remarks, unrequested remarks are not printed, each diagnostic is located in the source,
  and `-Werror`, `-w` and `-Wno-*` apply. This fixes the regression of v0.11.1 for the
  optimization, whose diagnostics went through Clang before it; those of code generation never
  did (#172, #167).
- **Windows with LLVM 23.** CoreTrace Compiler builds against the official LLVM 23 archive,
  which links with zlib and zstd and does not ship them. Installed for the static C runtime,
  for example by vcpkg with the `x64-windows-static` triplet, they are found through
  `CMAKE_PREFIX_PATH` (#173, #149).
- **Leak report after the exit-time code of shared libraries.** Blocks that a shared library
  releases at exit, from a global object's destructor or a destructor function, are no longer
  reported as leaks, on Linux (#174) and macOS (#176) (#158).
- **Leak report after the exit-time code of objects linked first, on macOS.** Blocks that an
  object compiled without `--instrument` and linked before the instrumented ones releases at
  exit are no longer reported as leaks, whichever tool links the program (#174, #176, #161).
- **Unused new-expression in a function with a cleanup.** At -O2, an instrumented compilation of
  such code failed with "instrumentation produced invalid LLVM IR": the release of the unused
  result came before the invoke that produces it (#179, #178).
- **`--ct-autofree` under ThreadSanitizer.** With `-fsanitize=thread`, ThreadSanitizer's access
  checks made blocks look escaping, so the autofree released nothing and those blocks were
  reported as leaks (#183, #182).
- **Runtime re-entering itself on Windows.** The program's instrumented copies of inline functions
  of the standard library could be linked into the runtime, whose own allocations, a trace being
  formatted for instance, then re-entered it until the stack overflowed. The runtime no longer
  tracks the allocations it makes for itself (#198, #197).
- **Leak report on Windows.** It runs after the exit-time code of the DLLs the program links
  with, whose releases it reported as leaks, and when the program calls `ExitProcess`, where it
  did not run. If a thread terminated at exit held the allocation table, the report says it is
  skipped instead of waiting (#200, #187).
- **`-gcolumn-info` without `-g`.** An instrumented compilation given only options that change
  debug information, such as `-gcolumn-info` or `-gsplit-dwarf`, or given `-ggdb0`, had no debug
  information: every site was `<unknown>`. These options no longer stop the compiler from adding
  `-gline-tables-only` (#190, #189).
- **Unreachable allocations on Windows.** An allocation whose result the program never uses
  is reported as unreachable, `tracing-malloc-unreachable` or `tracing-new-unreachable` for
  instance, with its box, as on Linux and macOS; it was logged as any other. With
  `--ct-autofree`, it is still released right after the call (#192, #188).
- **Log output on a non-blocking stderr.** Lines were lost when the program had set stderr
  non-blocking and its reader fell behind: a write refused with `EAGAIN` dropped the rest of
  the line. The runtime now waits until stderr takes more; the crash handler of
  `CT_BACKTRACE=1` does not, so that the process still ends (#205, #185).
- **Boxes of concurrent threads.** The lines of a box could interleave with the lines of
  other threads; each box is now written at once (#205, #185).
- **A child of `fork()` and the trace.** A child could hang on its first log line when another
  thread of the parent was deciding whether stderr takes colors at the time of the fork, and
  its lines carried the pid of its parent. The runtime builds against coretrace-log v1.1.1,
  which fixes both, and whose `fork()` handlers it no longer crosses with its own: it never
  holds a lock of one while it takes a lock of the other (#215, #213).
- **Threads created during an auto-free scan, on macOS.** The periodic scan of
  `CT_AUTOFREE_SCAN_START` could release a block that a thread created while the scan was
  starting still held; the thread then used it, and its release was reported as a double
  free. Both scans, the periodic one and the one that checks a block before `--ct-autofree`
  releases it, now release nothing when a thread exists that they did not list, or a thread
  started after they listed them: the periodic scan releases those blocks at a later pass, and
  a block the check keeps stays allocated, as one found reachable does (#216, #209).
- **Allocations once the allocation table has been full.** After the table had been filled to
  its maximum size and emptied, every allocation, and every release of a block it did not hold,
  scanned the whole table: about 0.7 ms each instead of about 0.1 µs, for the rest of the
  process. The records of the blocks the quarantine holds filled it the same way. The table now
  keeps an eighth of its slots empty, and still tracks up to 1,048,576 live blocks:
  - it grows once seven eighths of its slots are taken, up to 2^21 slots instead of 2^20;
  - it drops the tombstones of removed records by rebuilding itself at its size;
  - at its largest, it makes room by taking the oldest block out of the quarantine;
  - it hashes addresses with fmix64: the former hash left the blocks of an allocator in long
    runs of taken slots.

  At its largest, the table takes 80 MiB instead of 40 MiB, and a rebuild holds two tables for
  a moment: 120 MiB when the table grows to 2^21 slots, 160 MiB when it is rebuilt at that size
  (#217, #214).
- **A block freed twice while in the quarantine, once the allocation table was full.** A freed
  record gave way to a new block while its block stayed in the quarantine. A second release of
  that block by the program was then not reported but passed to the allocator, and the
  quarantine released the block again later, which made the allocator abort on macOS. Every
  block in the quarantine now keeps its freed record; one taken out to make room is released at
  once (#217, #214).
- **Compilations from a thread with a small stack.** `compilerlib::compile` ran Clang on the
  calling thread, whose stack can be far smaller than the 8 MiB Clang expects: 512 KiB for a
  secondary thread on macOS. Deep template instantiation overflowed it and killed the host,
  with `SIGBUS` on macOS. Each `-cc1` job now runs on a thread of its own with that stack, in
  every output mode, instrumented or not, and Clang moves deeper recursion to a fresh stack
  when it runs low (#218, #204).

### Performance

- **Virtual calls with the vtable module.** The runtime finds the block that contains an
  address through an index of the blocks by address, instead of a pass over every record of
  the allocation table, which ran at every virtual call; the bounds checks of shadow-aggressive
  mode use it too. On `bench/virtual_calls.cpp` on macOS, a virtual call costs about 28 µs
  instead of 58 µs; the rest is the trace output. The index adds 1.75 MiB of static storage
  on Linux and macOS, and 28 to 56 bytes per recorded block beyond its initial capacity
  (#203, #185).
- **Trace output.** Each log line, and each allocation, vtable and virtual call box, is
  written in one system call instead of one per piece of each line, with the same bytes; the
  names of types and call targets in the vtable boxes are demangled once, in a cache of at
  most 4096 names, about 800 KiB when full. On macOS, `bench/virtual_calls.cpp` with the
  vtable module runs in 9.4 s instead of 87 s with its trace sent to `/dev/null`, and
  `bench/alloc_churn.c` with the default options in 6.3 s instead of 22.8 s (#205, #185).
- **Vtable diagnostics.** With `--ct-vtable-diag`, the canonical paths of the modules of a
  vtable and of a call target are computed only when comparing the modules needs them, rather
  than at every virtual call; the trace is the same. On macOS, `bench/virtual_calls.cpp` with
  the vtable diagnostics runs in 8.0 s instead of 24.4 s (#211, #185).
- **Allocations with the quarantine.** The records of the blocks the quarantine holds filled
  the allocation table before it grew, so that allocations probed longer and longer runs of
  slots. On macOS, `bench/alloc_churn.c` built with `--ct-modules=alloc --ct-no-alloc-trace`
  runs in 0.08 to 0.34 s instead of 0.67 to 1.27 s with the default quarantine; without the
  quarantine, it runs in 0.03 s before and after (#217, #214).

### Tests and CI

- The LLVM versions workflow builds and tests Windows with LLVM 23.1.2, with zlib and zstd
  from vcpkg (#173, #149).
- The runtime fixture suites at `-O2` run even when those at `-O0` fail (#174). The leak report
  fixtures no longer have known failures (#174, #176).
- A Linux job reports the line coverage of compilerlib, `cc` and the runtime, from the unit
  tests, the smoke tests and the runtime fixture suites, in its summary and as an artifact.
  `-DENABLE_COVERAGE=ON` builds with Clang's source-based coverage, on Linux (#177, #103).
- A Linux job builds the runtime with ThreadSanitizer (`-DENABLE_TSAN_RUNTIME=ON`) and runs its
  unit tests and the autofree and runtime fixture suites under `-fsanitize=thread`. Three
  fixtures whose scenario ThreadSanitizer changes are skipped there (#181, #103).
- The Benchmarks workflow measures the run-time overhead of instrumentation on the programs in
  `bench/`, for several sets of modules, with `scripts/bench/overhead.py` (#184, #103).
- The Windows jobs run the runtime and autofree fixture suites under Git Bash, at `-O0` and
  `-O2`, with column information in the sites. They skip the fixtures that need POSIX
  (pthreads, `fork`, `dlfcn.h`, `unistd.h`, `mmap`, `posix_memalign`, `aligned_alloc`) (#186,
  #103). The fixtures of #188 run there since #195, and the leak report fixture of #187 passes
  since #200. The runtime runner gives the fixtures `-gcolumn-info` alone, which checks #190 on
  every run, and `ct_autofree_local.c` runs on Windows too (#191).
- Windows counterparts of two POSIX fixtures: eight threads created with `CreateThread`
  allocate, resize and release blocks, and a virtual call whose target comes from
  `kernel32.dll` is reported as a module mismatch by the vtable diagnostics (#194, #103).
- A smoke test checks the words of the allocation traces on every system, and the double free
  fixtures run on Windows (#195).
- `RUN_TIMEOUT_SECONDS` sets the time limit of each fixture run, 60 seconds by default. The
  coverage job (#180) and the fixture runs of the Docker image (#202) allow 300 seconds, as
  `ct_threads_stress.c` ran past 60 under coverage counters and under QEMU.
- The fork test of the demangle cache keeps its lock holder alive until `fork()` returns. Under
  ThreadSanitizer, it failed about one run in ten, when the child inherited a thread that had
  ended without being joined (#212).
- Unit tests compile from threads with a 512 KiB stack, each in the subprocess of a death test:
  in memory, to a file and instrumented, several at once, with their diagnostics and failures,
  and a crash that the host recovers (#218).

### Documentation

- The README states that `--instrument` rejects `-flto` (#170), that `-ftime-trace` writes its
  file, and how instrumented compilations print their diagnostics, which
  `CompileResult::diagnostics` holds (#172, #175).
- It says what the LLVM 23 Windows archive needs (#173), which options request debug
  information (#190), and which exit-time code the leak report runs after on each system
  (#174, #176, #200).
- It describes the coverage report, the ThreadSanitizer job, the overhead benchmarks and the
  fixtures that run on Windows (#177, #181, #184, #186).
- It notes that each `-cc1` job runs on a thread of its own, and what that means for a host's
  time-trace profiler and for `-ftime-trace` (#218).

### Known issues

- On Linux x86_64, a child of `fork()` can hang while other threads of its parent make virtual
  calls with the vtable diagnostics (`--ct-modules=alloc,vtable --ct-vtable-diag`) (#206).
- On macOS, a child of `fork()` hangs when Objective-C objects are tracked (#207).
- On Windows, the box of a virtual call can name its target with a function of a DLL that has
  been unloaded, once another DLL is loaded at the same address (#208).

## v0.11.1 (2026-10-07)

Instrumented code is compiled through one pipeline on every LLVM version, and written by
Clang's backend with every code generation option of the compilation. Fixes a crash with
`-fsave-optimization-record` and a crash at exit on Windows.

The public interfaces do not change: the compilerlib headers, the C entry point, the `cc`
options and the runtime ABI are those of 0.11.0. Objects instrumented by 0.11.0 link with the
0.11.1 runtime, and the other way round.

### Behaviour changes

- **One instrumented pipeline on every LLVM version.** compilerlib runs Clang's frontend
  without optimization, removes the builtin mark from the tracked `operator new` and `delete`
  calls, then runs Clang's optimization pipeline once. LLVM 16 and 17 no longer compile
  instrumented code with `-fno-builtin`: `setjmp` keeps `returns_twice`, and explicit
  `memcpy`, `memset` and `memmove` calls are bounds-checked there too (#168, #153).
- **Relocation model of instrumented objects.** It is the compilation's own, as for plain
  objects, instead of position-independent code on every target. On Linux, `cc` still adds
  `-fPIE` to instrumented compilations unless `-fPIC` or `-fPIE` is given (#164).

### Fixes

- **Code generation options of instrumented code.** Instrumented objects, IR and bitcode are
  written by Clang's backend, with every code generation option of the compilation, instead of
  a target machine of compilerlib's own. `-ffunction-sections`, `-fdata-sections`, the
  address-significance table, `-gsplit-dwarf` (`.dwo`) and `-fstack-usage` (`.su`) now apply to
  them as to plain objects; a failed compilation leaves none of these files. The module is not
  optimized again (#164, #131).
- **Optimization records.** An instrumented object built with `-fsave-optimization-record` no
  longer crashes the compiler, its record holds the code generation remarks as a plain
  compilation's does, and a failed compilation leaves no record (#168, #165).
- **Windows.** A `.CRT$XT` terminator that releases a tracked block no longer crashes the
  program, and its block is no longer reported as a leak. The runtime's allocation table and
  its lock are never destroyed, and the leak report is a `.CRT$XTY` terminator, after the
  program's own (#160, #159).

### Tests and CI

- Fixtures check that the leak report comes after the exit-time code of objects compiled
  without `--instrument` and of shared libraries. They reproduce two known defects, on
  macOS for the first (#161) and on Linux and macOS for the second (#158). The runtime
  suite expects exactly these failures: any other failure of the fixtures fails it (#157).
- Unit tests check the sections, address-significance table, split DWARF and stack usage
  files of instrumented objects on ELF and COFF, that instrumented code is optimized once,
  that explicit memory functions are bounds-checked and `setjmp` keeps `returns_twice` on every
  LLVM version, and the content and cleanup of optimization records (#164, #168).

### Documentation

- The README's "Leak report" section lists which exit-time code the report is checked to
  come after, per system, and the confirmed limitations (#157, #160, #162).
- The README's "LLVM versions" section describes the instrumented pipeline (#164, #168).

### Known issues

- `--instrument` with `-flto` or `-flto=thin` writes bitcode without its summary, and the
  link-time behaviour of instrumented code is not tested (#163).
- `-ftime-trace` writes no file, with or without `--instrument` (#166).
- `-Rpass` remarks are not printed for instrumented compilations; `-fsave-optimization-record`
  is not affected (#167).
- A regression of #168: the diagnostics of the optimization of instrumented code no longer go
  through Clang's diagnostics. Some are printed in LLVM's format, without a source excerpt;
  remarks Clang filters out are printed; and warning options do not apply to them: with
  `-Werror`, an optimization failure does not fail the compilation, and `-w` does not silence
  it (#167).
- The leak report runs before the exit-time code of shared libraries (#158), and on macOS
  before that of objects compiled without `--instrument` and linked first (#161).
- Building against the LLVM 23 Windows archive is not covered (#149).

## v0.11.0 (2026-10-04)

Builds with LLVM 21 to 23, tests every system and LLVM version combination in its own CI
job, and keeps `returns_twice` on `setjmp` in instrumented code. The runtime's leak report
runs after the program's own exit-time code, and the conservative auto-free scan, `fork()`
and `setjmp`/`longjmp` no longer hang, crash or exhaust the runtime.

### Features

- **LLVM 21 to 23.** compilerlib and `cc` build with LLVM 16 to 23 (#145).

### Behaviour changes

- **Runtime ABI.** Two entry points are added, `__ct_schedule_leak_report` and
  `__ct_stack_depth` (#132, #137). Objects instrumented by this version need its
  runtime; objects instrumented by 0.10.0 still link with it.
- **Leak report timing.** The report now runs after the destructors of global objects,
  the `atexit` handlers and the destructor functions of instrumented modules (#132, #130).
  Blocks they release are no longer reported as leaks. Every module the alloc pass
  instruments gets a constructor of priority 1 for that. Exit-time code of other modules
  may still run after it (#152).
- **Opting out of instrumentation.** A function declared
  `__attribute__((no_instrument_function))` or
  `__attribute__((disable_sanitizer_instrumentation))` is no longer instrumented
  (#138, #122).
- **Builtins in instrumented code.** From LLVM 18, only the allocation functions the
  instrumentation rewrites lose their builtin status, instead of every C library function:
  clang optimizes calls such as `memcpy` and `memset` again, and explicit `memcpy`, `memset`
  and `memmove` calls become memory intrinsics, which the bounds module checks (#154, #136).
  LLVM 16 and 17 keep `-fno-builtin`; the README's "LLVM versions" section lists what that
  costs (#153).
- **Conservative auto-free scan** (`CT_AUTOFREE_SCAN`, macOS). With its default
  settings, a pass now completes and releases the blocks no root reaches, directly or
  through other tracked blocks; before, no pass completed and nothing was released
  (#129, #121, #127).

### Fixes

- **Auto-free at return** no longer releases a block that leaves its function through
  a second local variable, and no longer produces invalid IR for an allocation in a
  loop or a branch, which failed compilations with the default modules (#128, #125,
  #126).
- **Auto-free scan.** It no longer allocates, logs or calls dyld while other threads
  are suspended, which could hang a multithreaded program (#123, #118). It no longer
  reads the stack of a thread that exited (#129), nor crashes reading the stack of a
  thread that is exiting, which the kernel unmaps while the thread can still be
  suspended (#150, #148).
- **Constructor order on macOS.** Instrumented objects ran the constructors and
  destructors of a file in reverse priority order (#132, part of #131).
- **Windows.** A global object that allocates in its constructor no longer crashes the
  program at start-up (#132).
- **`fork()`.** The child of a multithreaded instrumented program no longer hangs on a
  lock another thread held (#134, #133).
- **`setjmp`/`longjmp`.** Frames left by `longjmp` no longer fill the registry of stack
  objects until stack checks stop (#137, #135).
- **Objective-C with Clang 23.** Allocations sent through selector stubs
  (`objc_msgSend$new`, `objc_msgSend$allocWithZone:`), which Clang 23 emits for Apple
  targets, are tracked (#147).
- **Contention.** Threads waiting for the runtime's allocation or shadow lock yield the
  processor after a few attempts instead of spinning: with more threads than processors,
  a multithreaded program ran up to four times slower (#151).
- **`setjmp` in instrumented code.** From LLVM 18, the call keeps `returns_twice`, which
  keeps the optimizer from transformations such as tail calls around it (#154, #136).

### Tests and CI

- A multithreaded stress fixture, and a timeout in the runtime suites (#123).
- IR-level tests of the vtable pass (#139).
- UndefinedBehaviorSanitizer joins AddressSanitizer in CI (`ENABLE_DEBUG_UBSAN`)
  (#140).
- The passes are fuzzed with `llvm-stress` on Linux and macOS (#141).
- The fixture of a scan pass during a blocked log write no longer races with its own
  stderr restoration, and the runtime suites print the end of a failing run's log (#150).
- The LLVM versions workflow builds everything with each of LLVM 16 to 23, one job per
  version, and runs every suite and the fuzzer with it (#145).
- One job per system and LLVM version: Linux with 16 to 23 (GCC builds the project with
  LLVM 20), macOS with 19, 20 and 23, Windows with 19, 20 and 22. Each job first checks
  that the LLVM it installed is the version in its name; the relocated install test runs
  in every job (#147, #146).
- The fuzzer reports a module that `cc` cannot compile without `--instrument` either, a
  bug in LLVM's own code generation, as skipped instead of failed, and no longer stops at
  the first failing module (#147).

### Documentation

- Code of conduct, authors, changelog and security policy files (#143, #144); private
  vulnerability reporting is enabled on the repository.
- The README's "LLVM versions" section lists what differs between LLVM versions, the
  limitations of LLVM 16 and 17 among them (#155).

## v0.10.0 (2026-09-29)

Compiles in process in every output mode, quarantines released blocks, and fixes the
false positives a new differential test suite found.

### Features

- **No clang executable needed.** File output without instrumentation runs the
  frontend in process, through `clang::ExecuteCompilerInvocation`, in every output
  mode and with several sources in one call; `-E`, `-fsyntax-only`, `--analyze` and
  precompiled headers keep working (#115, #104). Without a clang, Clang's resource
  directory is enough: `CT_CLANG_RESOURCE_DIR`, `-resource-dir`, or the directory
  recorded at build time (#117, #116). Only assembling `.s` sources still runs clang.
- **Quarantine of released blocks.** `free`, `delete`, `realloc` and auto-free keep
  released blocks away from the allocator, so an access through a dangling pointer
  keeps being reported as `heap-use-after-free`. `CT_QUARANTINE_MB` sets the limit,
  256 MB by default (#111, #105).
- **Allocations and releases across the library boundary.** Releases are rewritten in
  every function, system headers included, so a block that user code allocates and
  `std::unique_ptr` or a container releases is no longer reported as a leak.
  Allocations are tracked where user code makes them (#110, #106).

### Behaviour changes

- An instrumented program keeps up to 256 MB of released memory by default; set
  `CT_QUARANTINE_MB` lower, or to 0 to release at once (#111).
- `realloc` of a tracked block always allocates a new block and copies the contents;
  `realloc` of a released block returns `NULL` with a warning (#111).
- `munmap` and a shrinking `sbrk` no longer keep a freed record (#111).
- Releasing a block the runtime did not track is traced at the info level, marked
  `(unknown)`, instead of a warning (#110).
- An allocation that libc++ or libstdc++ makes in code inlined into user functions is
  no longer tracked (#110).
- compilerlib links `clangFrontendTool` (#115).
- A failed compilation reports the compiler's diagnostic with the source excerpt
  instead of a bare `compilation failed` (#115).
- **Runtime ABI:** unchanged since 0.9.0.

### Fixes

- compilerlib builds with LLVM 19 again (#114, #112).
- On macOS, a failed sysroot detection is retried by the next compilation (#100, #98).
- The bounds pass resolves a pointer loaded from a stack slot only when the store wrote
  exactly what the load reads. This fixes invalid IR when the vectorizer copied a
  `std::shared_ptr` with one vector store at `-O2` on arm64, and wrong bases for
  fields at an offset (#109, #107).
- No false use-after-free on memory allocated outside instrumented code at the address
  of a freed block (#111, #105).
- Inserting a block no longer erases the record of a quarantined block (#114, #113).

### Tests and CI

- A differential suite builds programs without memory errors both plain and
  instrumented and requires the same output (#108).
- The runtime suites run again at `-O2` (`CT_TEST_OPT`) (#108).
- An LLVM 16 to 19 matrix and an AddressSanitizer job (#114).
- Unit tests of the bounds and alloc passes on hand-written IR (#109, #110), of the
  quarantine (#111, #114), and of compilation without a clang executable (#115,
  #117).
- The LLVM apt install refreshes its index on every attempt (#102, #101).

### Known issues

- The conservative auto-free scan (`CT_AUTOFREE_SCAN`, macOS) can hang a
  multithreaded program (#118), fixed in the next release.

## v0.9.0 (2026-09-26)

Bounds checks on stack objects, Objective-C object tracking, LLVM 16 to 20, and
source locations in leak and double-free reports.

### Features

- **Stack objects in bounds checks.** A local object is registered while its frame
  runs when a check uses it as a base or its address escapes; an access outside it is
  reported as `stack-buffer-overflow`, in its own function, in a callee, or through
  `container_of` (#86, #79, #93, #90).
- **Objective-C and Objective-C++.** On Apple targets, objects allocated with `alloc`,
  `allocWithZone:` and `new` are tracked until `-[NSObject dealloc]`, so a leaked
  object is reported; the auto-free scan never releases them (#84, #33). Smoke tests
  and documentation (#82, #83).
- **LLVM 16 to 20.** compilerlib and `cc` build with LLVM 16 to 20; CMake rejects older
  versions (#89, #87).
- **Optional runtime.** `-DCORETRACE_COMPILER_BUILD_RUNTIME=OFF` builds compilerlib and
  `cc` without the runtime; `CT_RUNTIME_LIB_DIR` then supplies it (#88, #85).
- **Sites in memory reports.** Leak and double-free lines give the allocation site as
  `alloc_site=`, and a double free the site of the second release as `site=` (#94,
  #92).
- **In-memory bitcode.** `OutputMode::ToMemoryBitcode` returns the bytes of
  `-emit-llvm -c` in `CompileResult::llvmBitcode`, without writing a file (#95).

### Behaviour changes

- **Runtime ABI:** `__ct_free` and the `__ct_delete*` entry points take the site of
  their call. Objects instrumented by 0.8.0 must be recompiled (#94).
- Sites name a file by the path the compiler was given instead of its base name; on
  Windows, the leak line uses `alloc_site=` instead of `site=` (#94).
- A failed instrumented compilation removes its output file, as clang does (#97,
  #96).
- `compile()` verifies every instrumented module and fails with the verifier's
  message, flagged as a CoreTrace bug, instead of generating code from invalid IR
  (#93).

### Fixes

- A code-generation error no longer ends the process that compiles, `cc` or a host
  calling `compile()`; the compilation fails and reports it (#93, #91).
- A write error on the output fails the compilation instead of ending the process
  (#97, #96).
- The trace prints Objective-C methods and other asm-labelled functions without LLVM's
  `\01` marker (#81).
- The vtable pass no longer crashes on opaque pointers with LLVM 16 (#89).

### Tests and CI

- In-process unit tests through `compilerlib::compile` (`test/unit/compile_test.cpp`):
  instrumented IR validity, code-generation and write errors, output removal, sites,
  in-memory bitcode (#93, #94, #95, #97).
- Fixtures for stack bounds and report sites; Objective-C smoke cases (#82, #84, #86,
  #94).
- CI builds without the runtime (#88) and with LLVM 16 on Ubuntu 22.04 (#89).

## v0.8.0 (2026-09-24)

The first release with Windows support; a relocatable install; correctness fixes in the
runtime and the passes.

### Features

- **Windows (x64).** Native build with clang-cl (`scripts/build-windows.ps1`) and a
  Windows port of the runtime (#36). `new`/`delete` are tracked under the Microsoft
  C++ ABI (#74); CI runs instrumented programs on Windows (#73).
- **Relocatable install.** `cmake --install` produces a self-contained prefix, and
  `cc` finds its runtime relative to its own location; `CT_RUNTIME_LIB_DIR` overrides
  the lookup. `cc --version` prints the compiler and LLVM versions (#52).
- **Instrumented LLVM IR and bitcode output**, with object, IR and bitcode emission in
  one module (#28, #23).
- **In-tree frontend.** `--ct-optnone` marks user functions `optnone` and `noinline`
  before code generation, and the wrapper's diagnostics are cleaner (#30, #29).
- Richer runtime logs (#32, #31).

### Behaviour changes

- A non-instrumented build exits with a non-zero status when a compile or link step
  fails (#55).
- On Windows, vtable diagnostics need `--ct-vtable-diag`, as elsewhere (#72), and the
  trace prints a C function's name once (#75).
- `scripts/build-windows.ps1 -BuildTests` controls whether unit tests are built (#73).

### Fixes

- `--help` is clearer and matches the options, and running the produced binary alone
  behaves predictably (#26, #21).
- The leak report runs at teardown without touching logger state that may be
  destroyed; logging is enabled whichever module starts first (#48).
- The auto-free scan releases its flag on every exit path, and the runtime locks the
  allocation table before reading it (#56).
- Polymorphic `delete` is tracked: allocator calls in `linkonce`/`weak` bodies such as
  deleting destructors are rewritten (#60).
- Windows: the leak report and the exception filter use lock-free writers, and DbgHelp
  calls are serialised (#77).
- With shadow memory, an access whose base is a known allocation is checked against
  its bounds first (#78), and a pointer rebuilt through integer arithmetic
  (`container_of` with `uintptr_t`) is traced back to its allocation (#78).
- Auto-free follows scalar spills and out-parameters such as `posix_memalign` (#49).
- LLVM target initialisation is thread-safe (#39).
- `compile_c` validates its arguments and never writes past the caller's buffer; `-g0`
  keeps the line tables sites need; a trailing `-o=` is handled (#53).

### Tests and CI

- Smoke coverage for the instrumentation flags (#38).
- GoogleTest unit tests of the driver helpers, the alloc pass and the runtime
  allocation table, run by `ctest` (#64, #65, #66); `compile_c` checks from C (#59).
- Runtime fixture suites in CI on Linux and macOS (#51) and on Windows (#73, #75, #77).
- Retried LLVM installation, a vendored apt.llvm.org key, and an sbrk fixture stable
  under QEMU (#58, #62, #63).

### Internal

- The compiler/runtime ABI is declared once, in `include/coretrace/runtime_abi.h`
  (#67).
- One rewrite helper in the alloc pass, one release path and one auto-free path in the
  runtime; the auto-free scan and the configuration in their own units (#68, #69, #70,
  #71, #72).
- Apache-2.0 SPDX headers across the tree (#35, #34); the superseded smoke-test script
  is removed (#76).

## v0.7.0 (2026-02-26)

- **Conservative auto-free scan** (`CT_AUTOFREE_SCAN`, macOS): a background pass scans
  stacks, registers and globals for pointers to tracked blocks and releases the ones
  no root reaches, tuned by the `CT_AUTOFREE_SCAN_*` variables (#25, #24).
- Better identification of allocators and deallocators for auto-free (#25).
- Runtime features can be read and toggled at run time with `ct_is_enabled`,
  `ct_set_enabled` and `ct_get_features`; the configuration is held in atomic state
  (#25).
- `cc --help`, and a module for argument parsing.
- clang-format configuration, `format` targets and a format check in CI (#19, #18);
  the targets are skipped when the project is built through FetchContent (#20).
- Commit messages are checked against Conventional Commits in CI and by a `commit-msg`
  pre-commit hook.
- A test stage in the Dockerfile; multi-arch Docker tests run on pushes to `main`.

## v0.6.2 (2026-01-29)

- Instrumented Linux targets are compiled and linked as position-independent
  executables.
- Toolchain resolution: clang and its resource directory are detected instead of
  relying on hard-coded C++ include paths, and `-o=`/`-x=` arguments are normalised
  (#15, #14).
- Tests use the external coretrace-testkit, installed with pip (#17, #16); multi-arch
  Docker builds for Linux in CI.

## v0.6.1 (2026-01-18)

- Allocation-detail logs take a level and follow the surrounding log level (#12, #11).
- Runtime helpers returning a value are `nodiscard`; the logger handles the result of
  `write()`.
- The vtable flags and diagnostic fixtures are documented.

## v0.6.0 (2026-01-15)

- **vtable and virtual call instrumentation** (`--ct-vtable-diag`, `--ct-vcall-trace`),
  with runtime diagnostics of suspicious virtual dispatch and module resolution on
  Linux and macOS (#10, #9).
- Allocation and shadow tables grow dynamically; allocation wrappers in the runtime.
- `realloc` logs give the old and new sizes and pointers.
- Driver diagnostics are kept with `--instrument`.

## v0.5.0 (2026-01-14)

- Instrumentation of `calloc`, `realloc`, `new` and `delete`.
- Site strings are deduplicated.
- Stress tests of allocations and shadow memory.

## v0.4.1 (2026-01-05)

- The instrumentation pipeline in the compiler: `--instrument` and the `--ct-*` flags
  select the trace, alloc, bounds and shadow modules (`--ct-modules=`).
- Diagnostics are reset between cc1 actions.

## v0.4.0 (2026-01-05)

- The instrumentation runtime and its libraries, with the trace, alloc and bounds
  passes.
- Clang's resource directory is detected generically.
- CI on Linux builds with LLVM/Clang 20.

## v0.3.1 (2025-11-29)

- The driver is switched for better compatibility, and the API example is updated.

## v0.3.0 (2025-11-19)

- Integration through CMake FetchContent, with the `extern-project` sample.
- Builds with several LLVM/Clang versions, including LLVM 16.
- GitHub Actions workflow building on Linux, Windows and macOS (#3), with a test of
  the generated output.

## v0.2.0 (2025-04-18)

- The project is exported as shared and static libraries, with a standard
  `src`/`include` layout.
- A build helper script and test samples.

## v0.1.0 (2025-04-17)

- A compiler based on Clang, with CMake configuration for LLVM and Clang.
