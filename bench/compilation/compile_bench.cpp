// SPDX-License-Identifier: Apache-2.0
//
// Times compilerlib's compilations outside instrumentation, and what a host does to get a module
// it can work on out of them. Driven by scripts/bench/compilation.py; each command writes one
// JSON object to --out. Memory figures are read on Linux only.
//
//   compile_bench load  --compdb FILE --mode MODE --tmp DIR --out FILE [--treatment T] [--jobs N]
//                       [--consumer] [--consumer-passes N] [--debug FLAG] [--discard-value-names]
//                       [--keep-ast] [--keep-heap] [--time-trace-dir DIR] [--pch PLAN]
//                       [--clang PATH] [--keep-bitcode]
//   compile_bench headers --pch PLAN --tmp DIR --out FILE [--jobs N]
//   compile_bench fixed --source FILE --kind KIND --iterations N --tmp DIR --out FILE
//   compile_bench check --compdb FILE --tmp DIR --out FILE
//
// load compiles every source of a compile database (directory, file and the arguments the
// analyzer keeps: no compiler, output, dependency file or source), as coretrace-stack-analyzer
// does: -emit-llvm, -g unless the arguments choose the debug information, and
// -fno-discard-value-names. Each source gets a context of its own. MODE:
//   file       compile() writes the bitcode to a file, read back and parsed (the analyzer's path)
//   bitcode    compile() gives the bitcode in memory, parsed
//   module     compileToModule() gives the module
//   roundtrip  compileToModule(), then the module is written as bitcode, to a file, read back and
//              parsed: the steps of `file`, each timed on its own
//   process    the clang of --clang runs the -cc1 job of the same compilation, one process per
//              source, and writes the bitcode to a file, read back and parsed: the job is built by
//              the Clang this program is linked with, so that every clang gets the same one
// T, after `module` only: none, dead-constants (Constant::removeDeadConstantUsers on every global
// value), clone (CloneModule, then the compiled module is dropped).
// --consumer then works on every module, on one thread, as a stand-in for an analysis: dominator
// tree, loops, scalar evolution and memory SSA of each function, the users of each value; as
// many times as --consumer-passes N says, 1 by default. The modules are then dropped before
// their contexts, and the memory read after each.
// --keep-ast has Clang keep the AST while the backend runs, as compileToModule does; its driver
// asks for the contrary. --keep-heap has glibc keep what a compilation frees for the next one,
// instead of giving it back to the system: three of its settings at once, in one experiment that
// tells whether this memory matters, not which setting does.
// --pch has compilerlib make the precompiled headers of PLAN (scripts/bench/pch.py), then give
// each source its own; the threads make them first, and the load time counts them. --keep-bitcode
// leaves the bitcode of `file` and `process` in --tmp, as <index of the source>.bc.
//
// headers makes the precompiled headers of PLAN alone, as --pch does, and leaves them in --tmp as
// header-<index>.pch, for another program that takes them with -include-pch.
//
// fixed times one kind of step, --iterations times in one process, on one small source:
//   driver           Clang's driver builds the compilation, in this process; nothing runs
//   cc1              the -cc1 job of that compilation, in this process, bitcode to memory
//   compile-file     compilerlib::compile, ToFile
//   compile-bitcode  compilerlib::compile, ToMemoryBitcode
//   compile-module   compilerlib::compileToModule, in a new context
//   spawn-true       a process that does nothing
//   spawn-cc1        clang -cc1 with the job's arguments, as a process
//   spawn-driver     clang with the arguments, as a process
//
// check compiles each source in the three modes and compares what they give: the bitcode of
// ToFile and of ToMemoryBitcode, byte for byte; the module of compileToModule written as bitcode
// with its use-list order, against the latter; the text of that module and of the parsed bitcode,
// use-list order included, which shows attributes, linkage and metadata; the verifier; counts.

#include "compilerlib/compile_module.hpp"
#include "compilerlib/compiler.h"
#include "compilerlib/toolchain.hpp"

#include <clang/Basic/Diagnostic.h>
#include <clang/Basic/DiagnosticIDs.h>
#include <clang/Basic/DiagnosticOptions.h>
#include <clang/CodeGen/CodeGenAction.h>
#include <clang/Driver/Compilation.h>
#include <clang/Driver/Driver.h>
#include <clang/Driver/Job.h>
#include <clang/Frontend/CompilerInstance.h>
#include <clang/Frontend/CompilerInvocation.h>
#include <llvm/ADT/StringExtras.h>
#include <llvm/Analysis/LoopInfo.h>
#include <llvm/Analysis/MemorySSA.h>
#include <llvm/Analysis/ScalarEvolution.h>
#include <llvm/Analysis/ScalarEvolutionExpressions.h>
#include <llvm/Bitcode/BitcodeReader.h>
#include <llvm/Bitcode/BitcodeWriter.h>
#include <llvm/Config/llvm-config.h>
#include <llvm/IR/DebugInfo.h>
#include <llvm/IR/Dominators.h>
#include <llvm/IR/IntrinsicInst.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/JSON.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/SHA256.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/VirtualFileSystem.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Transforms/Utils/Cloning.h>

#include <atomic>
#include <chrono>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <fcntl.h>
#include <fstream>
#include <functional>
#include <map>
#include <memory>
#include <set>
#include <spawn.h>
#include <string>
#include <sys/resource.h>
#include <sys/wait.h>
#include <thread>
#include <vector>

#if defined(__GLIBC__)
#include <malloc.h>
#endif

extern char** environ;

namespace
{
    using Clock = std::chrono::steady_clock;

    double secondsBetween(Clock::time_point start, Clock::time_point end)
    {
        return std::chrono::duration<double>(end - start).count();
    }

    [[noreturn]] void fail(const llvm::Twine& message)
    {
        llvm::errs() << "compile_bench: " << message << "\n";
        std::exit(2);
    }

    // --name value pairs, and the flags among them that take no value.
    class Options
    {
      public:
        Options(int argc, char** argv, const std::set<std::string>& flags)
        {
            for (int i = 2; i < argc; ++i)
            {
                std::string name = argv[i];
                if (name.rfind("--", 0) != 0)
                    fail("unexpected argument " + name);
                name.erase(0, 2);
                if (flags.count(name))
                    flags_.insert(name);
                else if (i + 1 < argc)
                    values_[name] = argv[++i];
                else
                    fail("--" + name + " needs a value");
            }
        }

        std::string get(const std::string& name, const std::string& fallback = {}) const
        {
            auto it = values_.find(name);
            return it == values_.end() ? fallback : it->second;
        }

        std::string require(const std::string& name) const
        {
            auto it = values_.find(name);
            if (it == values_.end())
                fail("--" + name + " is required");
            return it->second;
        }

        bool has(const std::string& name) const
        {
            return flags_.count(name) != 0;
        }

      private:
        std::map<std::string, std::string> values_;
        std::set<std::string> flags_;
    };

    void writeJson(const std::string& path, llvm::json::Object root)
    {
        root["llvm"] = LLVM_VERSION_STRING;
        std::error_code error;
        llvm::raw_fd_ostream out(path, error);
        if (error)
            fail("cannot write " + path + ": " + error.message());
        out << llvm::json::Value(std::move(root)) << "\n";
    }

    std::string sha256(llvm::StringRef bytes)
    {
        return llvm::toHex(llvm::SHA256::hash(llvm::arrayRefFromStringRef(bytes)),
                           /*LowerCase=*/true);
    }

    // Memory of the process: from /proc and from glibc's allocator, which tells the bytes its
    // arenas hold from the system from those it has free in them.
    llvm::json::Object memorySnapshot()
    {
        llvm::json::Object snapshot;
#if defined(__linux__)
        std::ifstream status("/proc/self/status");
        std::string line;
        while (std::getline(status, line))
        {
            for (const char* key : {"VmRSS", "RssAnon", "VmHWM"})
            {
                const std::string prefix = std::string(key) + ":";
                if (line.rfind(prefix, 0) == 0)
                    snapshot[std::string(key) + "_kib"] = std::stoll(line.substr(prefix.size()));
            }
        }
#endif
#if defined(__GLIBC__)
        char* buffer = nullptr;
        size_t size = 0;
        if (FILE* stream = open_memstream(&buffer, &size))
        {
            malloc_info(0, stream);
            std::fclose(stream);
            const std::string xml(buffer, size);
            std::free(buffer);
            // The totals of every arena follow the last of them.
            const size_t totals = xml.rfind("</heap>");
            auto sizeAfter = [&](const std::string& tag) -> long long
            {
                const size_t at = xml.find(tag, totals == std::string::npos ? 0 : totals);
                const size_t value = at == std::string::npos ? at : xml.find("size=\"", at);
                return value == std::string::npos ? -1 : std::stoll(xml.substr(value + 6));
            };
            snapshot["arena_system_bytes"] = sizeAfter("<system type=\"current\"");
            snapshot["arena_free_fast_bytes"] = sizeAfter("<total type=\"fast\"");
            snapshot["arena_free_rest_bytes"] = sizeAfter("<total type=\"rest\"");
            snapshot["mmap_bytes"] = sizeAfter("<total type=\"mmap\"");
            long long arenas = 0;
            for (size_t at = xml.find("<heap nr="); at != std::string::npos;
                 at = xml.find("<heap nr=", at + 1))
                ++arenas;
            snapshot["arenas"] = arenas;
        }
#endif
        return snapshot;
    }

    struct CpuTimes
    {
        double user = 0;
        double system = 0;
        // Page faults served without reading a disk, as for memory just allocated.
        int64_t minorFaults = 0;
    };

    // Of this process, and of those it ran and waited for.
    CpuTimes processCpu()
    {
        CpuTimes times;
        auto seconds = [](const timeval& value) { return value.tv_sec + value.tv_usec / 1e6; };
        for (const int who : {RUSAGE_SELF, RUSAGE_CHILDREN})
        {
            rusage usage{};
            getrusage(who, &usage);
            times.user += seconds(usage.ru_utime);
            times.system += seconds(usage.ru_stime);
            times.minorFaults += usage.ru_minflt;
        }
        return times;
    }

    // By default glibc gives the free end of an arena back to the system, and maps a large
    // block on its own: the next compilation then asks for its pages again.
    void keepFreedMemory()
    {
#if defined(__GLIBC__)
        // The largest threshold glibc picks itself, one that no arena reaches, and the size of
        // an arena's segment on a 64-bit system. Together: once one of them is set, glibc no
        // longer adapts the others.
        if (mallopt(M_MMAP_THRESHOLD, 32 << 20) && mallopt(M_TRIM_THRESHOLD, INT_MAX) &&
            mallopt(M_TOP_PAD, 64 << 20))
            return;
#endif
        fail("--keep-heap needs glibc's mallopt");
    }

    // ---- Compile database and arguments -----------------------------------------------------

    struct Unit
    {
        std::string directory;
        std::string file;
        std::vector<std::string> arguments;
    };

    llvm::json::Value readJson(const std::string& path)
    {
        auto buffer = llvm::MemoryBuffer::getFile(path);
        if (!buffer)
            fail("cannot read " + path);
        llvm::Expected<llvm::json::Value> parsed = llvm::json::parse((*buffer)->getBuffer());
        if (!parsed)
            fail("cannot parse " + path + ": " + llvm::toString(parsed.takeError()));
        return std::move(*parsed);
    }

    std::vector<Unit> unitsOf(const llvm::json::Array& entries)
    {
        std::vector<Unit> units;
        for (const llvm::json::Value& value : entries)
        {
            const llvm::json::Object& entry = *value.getAsObject();
            Unit unit{entry.getString("directory")->str(), entry.getString("file")->str(), {}};
            for (const llvm::json::Value& argument : *entry.getArray("arguments"))
                unit.arguments.push_back(argument.getAsString()->str());
            units.push_back(std::move(unit));
        }
        return units;
    }

    std::vector<Unit> readCompdb(const std::string& path)
    {
        return unitsOf(*readJson(path).getAsArray());
    }

    // The headers to precompile, and the index of the one each source gets.
    struct PchPlan
    {
        std::vector<Unit> headers;
        std::map<std::string, size_t> headerOf;
    };

    PchPlan readPlan(const std::string& path)
    {
        const llvm::json::Value root = readJson(path);
        PchPlan plan{unitsOf(*root.getAsObject()->getArray("headers")), {}};
        for (const auto& [source, header] : *root.getAsObject()->getObject("sources"))
            plan.headerOf[source.str()] = static_cast<size_t>(*header.getAsInteger());
        return plan;
    }

    struct ArgumentChoices
    {
        // Replaces the debug options of the command when not empty.
        std::string debug;
        bool keepValueNames = true;
        std::string timeTrace;
        bool keepAst = false;
        // The precompiled header a source reads first, when not empty.
        std::string pch;
        // The unit is a header to precompile: the options of the sources that read it, which
        // Clang compares with theirs, but not those that choose their output.
        bool header = false;
    };

    // The arguments coretrace-stack-analyzer gives compilerlib for a bitcode compilation
    // (buildCompileArgs, then buildBitcodeCompileArgs), in its working directory.
    std::vector<std::string> compileArguments(const Unit& unit, const ArgumentChoices& choices,
                                              const std::string& output)
    {
        std::vector<std::string> args{"-working-directory", unit.directory};
        bool hasDebug = false;
        bool hasCompileOnly = false;
        for (const std::string& argument : unit.arguments)
        {
            const bool debug = argument.rfind("-g", 0) == 0;
            if ((debug && !choices.debug.empty()) || (choices.header && argument == "-c"))
                continue;
            hasDebug |= debug;
            hasCompileOnly |= argument == "-c";
            args.push_back(argument);
        }
        if (!choices.header)
            args.push_back("-emit-llvm");
        if (!choices.debug.empty())
            args.push_back(choices.debug);
        else if (!hasDebug)
            args.push_back("-g");
        if (choices.keepValueNames)
            args.push_back("-fno-discard-value-names");
        if (!choices.timeTrace.empty())
            args.push_back("-ftime-trace=" + choices.timeTrace);
        if (choices.keepAst)
            args.insert(args.end(), {"-Xclang", "-no-clear-ast-before-backend"});
        if (!choices.pch.empty())
            args.insert(args.end(), {"-include-pch", choices.pch});
        args.push_back(unit.file);
        if (!hasCompileOnly && !choices.header)
            args.push_back("-c");
        args.push_back("-o");
        args.push_back(output);
        return args;
    }

    // ---- Bitcode and modules ------------------------------------------------------------------

    std::string writeBitcode(const llvm::Module& module)
    {
        std::string bytes;
        llvm::raw_string_ostream stream(bytes);
        llvm::WriteBitcodeToFile(module, stream, /*ShouldPreserveUseListOrder=*/true);
        stream.flush();
        return bytes;
    }

    std::unique_ptr<llvm::Module> parseBitcode(llvm::StringRef bytes, llvm::LLVMContext& context,
                                               std::string& error)
    {
        auto module = llvm::parseBitcodeFile(llvm::MemoryBufferRef(bytes, "bitcode"), context);
        if (!module)
        {
            error = llvm::toString(module.takeError());
            return nullptr;
        }
        return std::move(*module);
    }

    bool readFile(const std::string& path, std::string& bytes)
    {
        // Volatile: read, not mapped, so that reading costs here rather than while parsing.
        auto buffer = llvm::MemoryBuffer::getFile(path, /*IsText=*/false,
                                                  /*RequiresNullTerminator=*/false,
                                                  /*IsVolatile=*/true);
        if (!buffer)
            return false;
        bytes = (*buffer)->getBuffer().str();
        return true;
    }

    bool writeFile(const std::string& path, llvm::StringRef bytes)
    {
        std::error_code error;
        {
            llvm::raw_fd_ostream out(path, error);
            if (error)
                return false;
            out << bytes;
        }
        return !error;
    }

    // The uses of global values that only dead constants hold, removed.
    uint64_t removeDeadConstantUses(llvm::Module& module)
    {
        uint64_t before = 0;
        uint64_t after = 0;
        for (llvm::GlobalValue& value : module.global_values())
            before += value.getNumUses();
        for (llvm::GlobalValue& value : module.global_values())
            value.removeDeadConstantUsers();
        for (llvm::GlobalValue& value : module.global_values())
            after += value.getNumUses();
        return before - after;
    }

    llvm::json::Object structureOf(const llvm::Module& module)
    {
        uint64_t defined = 0, blocks = 0, instructions = 0, debugCalls = 0, debugRecords = 0;
        uint64_t globalUses = 0;
        for (const llvm::Function& function : module)
        {
            defined += !function.isDeclaration();
            for (const llvm::BasicBlock& block : function)
            {
                ++blocks;
                for (const llvm::Instruction& instruction : block)
                {
                    ++instructions;
                    debugCalls += llvm::isa<llvm::DbgInfoIntrinsic>(instruction);
                    debugRecords += llvm::range_size(instruction.getDbgRecordRange());
                }
            }
        }
        for (const llvm::GlobalValue& value : module.global_values())
            globalUses += value.getNumUses();
        llvm::DebugInfoFinder finder;
        finder.processModule(module);
        return llvm::json::Object{
            {"functions", static_cast<int64_t>(module.size())},
            {"defined_functions", static_cast<int64_t>(defined)},
            {"globals", static_cast<int64_t>(module.global_size())},
            {"blocks", static_cast<int64_t>(blocks)},
            {"instructions", static_cast<int64_t>(instructions)},
            {"debug_intrinsic_calls", static_cast<int64_t>(debugCalls)},
            {"debug_records", static_cast<int64_t>(debugRecords)},
            {"new_debug_info_format", module.IsNewDbgInfoFormat},
            {"global_value_uses", static_cast<int64_t>(globalUses)},
            {"named_metadata", static_cast<int64_t>(module.named_metadata_size())},
            {"debug_compile_units", static_cast<int64_t>(finder.compile_unit_count())},
            {"debug_subprograms", static_cast<int64_t>(finder.subprogram_count())},
            {"debug_types", static_cast<int64_t>(finder.type_count())},
            {"debug_scopes", static_cast<int64_t>(finder.scope_count())},
            {"debug_global_variables", static_cast<int64_t>(finder.global_variable_count())},
        };
    }

    std::string moduleText(const llvm::Module& module)
    {
        std::string text;
        llvm::raw_string_ostream stream(text);
        module.print(stream, /*AAW=*/nullptr, /*ShouldPreserveUseListOrder=*/true);
        stream.flush();
        return text;
    }

    // ---- The consumer's stand-in ------------------------------------------------------------

    struct ConsumerCounts
    {
        uint64_t functions = 0, instructions = 0, uses = 0, globalUsers = 0, scevs = 0;
        uint64_t memoryAccesses = 0, located = 0, loopBlocks = 0, reachableBlocks = 0;

        llvm::json::Object toJson() const
        {
            return llvm::json::Object{
                {"functions", static_cast<int64_t>(functions)},
                {"instructions", static_cast<int64_t>(instructions)},
                {"uses", static_cast<int64_t>(uses)},
                {"global_users", static_cast<int64_t>(globalUsers)},
                {"scevs", static_cast<int64_t>(scevs)},
                {"memory_accesses", static_cast<int64_t>(memoryAccesses)},
                {"located", static_cast<int64_t>(located)},
                {"loop_blocks", static_cast<int64_t>(loopBlocks)},
                {"reachable_blocks", static_cast<int64_t>(reachableBlocks)},
            };
        }
    };

    void consume(llvm::Module& module, ConsumerCounts& counts)
    {
        llvm::LoopAnalysisManager loopManager;
        llvm::FunctionAnalysisManager functionManager;
        llvm::CGSCCAnalysisManager sccManager;
        llvm::ModuleAnalysisManager moduleManager;
        llvm::PassBuilder builder;
        builder.registerModuleAnalyses(moduleManager);
        builder.registerCGSCCAnalyses(sccManager);
        builder.registerFunctionAnalyses(functionManager);
        builder.registerLoopAnalyses(loopManager);
        builder.crossRegisterProxies(loopManager, functionManager, sccManager, moduleManager);

        for (llvm::GlobalValue& value : module.global_values())
            for (const llvm::User* user : value.users())
                counts.globalUsers += user != nullptr;
        for (llvm::Function& function : module)
        {
            if (function.isDeclaration())
                continue;
            ++counts.functions;
            auto& tree = functionManager.getResult<llvm::DominatorTreeAnalysis>(function);
            auto& loops = functionManager.getResult<llvm::LoopAnalysis>(function);
            auto& evolution = functionManager.getResult<llvm::ScalarEvolutionAnalysis>(function);
            auto& memory = functionManager.getResult<llvm::MemorySSAAnalysis>(function).getMSSA();
            for (llvm::BasicBlock& block : function)
            {
                counts.loopBlocks += loops.getLoopFor(&block) != nullptr;
                counts.reachableBlocks += tree.isReachableFromEntry(&block);
                for (llvm::Instruction& instruction : block)
                {
                    ++counts.instructions;
                    for (const llvm::User* user : instruction.users())
                        counts.uses += user != nullptr;
                    counts.located += static_cast<bool>(instruction.getDebugLoc());
                    counts.memoryAccesses += memory.getMemoryAccess(&instruction) != nullptr;
                    if (evolution.isSCEVable(instruction.getType()))
                        counts.scevs +=
                            !llvm::isa<llvm::SCEVUnknown>(evolution.getSCEV(&instruction));
                }
            }
            functionManager.clear(function, function.getName());
        }
    }

    // ---- Clang's driver and processes -------------------------------------------------------

    void initializeTargets()
    {
        llvm::InitializeAllTargetInfos();
        llvm::InitializeAllTargets();
        llvm::InitializeAllTargetMCs();
        llvm::InitializeAllAsmParsers();
        llvm::InitializeAllAsmPrinters();
    }

    std::vector<const char*> pointersTo(const std::vector<std::string>& strings)
    {
        std::vector<const char*> pointers;
        for (const std::string& value : strings)
            pointers.push_back(value.c_str());
        return pointers;
    }

    struct QuietDiagnostics
    {
        clang::IgnoringDiagConsumer consumer;
        clang::DiagnosticsEngine engine{llvm::makeIntrusiveRefCnt<clang::DiagnosticIDs>(),
                                        llvm::makeIntrusiveRefCnt<clang::DiagnosticOptions>(),
                                        &consumer, /*ShouldOwnClient=*/false};
    };

    // Clang's driver, as compilerlib creates it, building the compilation of driverArgs; with
    // cc1Args, the arguments of its -cc1 job are copied there.
    bool buildCompilation(const std::vector<std::string>& driverArgs,
                          std::vector<std::string>* cc1Args)
    {
        QuietDiagnostics diagnostics;
        clang::driver::Driver driver(driverArgs.front(), LLVM_DEFAULT_TARGET_TRIPLE,
                                     diagnostics.engine, "cc", llvm::vfs::getRealFileSystem());
        driver.setCheckInputsExist(false);
        const std::vector<const char*> argv = pointersTo(driverArgs);
        std::unique_ptr<clang::driver::Compilation> compilation(driver.BuildCompilation(argv));
        if (!compilation || diagnostics.engine.hasErrorOccurred())
            return false;
        if (!cc1Args)
            return true;
        for (const clang::driver::Command& job : compilation->getJobs())
        {
            const llvm::opt::ArgStringList& arguments = job.getArguments();
            if (!arguments.empty() && llvm::StringRef(arguments.front()) == "-cc1")
            {
                cc1Args->assign(arguments.begin(), arguments.end());
                return true;
            }
        }
        return false;
    }

    // The command line compilerlib gives Clang's driver for these arguments.
    std::vector<std::string> driverCommand(const std::vector<std::string>& args)
    {
        compilerlib::DriverConfig config;
        std::string error;
        if (!compilerlib::resolveDriverConfig(args, config, error))
            fail("resolveDriverConfig: " + error);
        std::vector<std::string> command{config.clang_path};
        if (config.force_cxx_driver)
            command.push_back("--driver-mode=g++");
        if (config.add_resource_dir)
            command.insert(command.end(), {"-resource-dir", config.resource_dir});
        if (config.add_sysroot)
            command.insert(command.end(), {"-isysroot", config.sysroot});
        command.insert(command.end(), args.begin(), args.end());
        return command;
    }

    // Quiet: what the process writes is dropped, instead of joining what this one writes.
    bool spawnAndWait(const std::vector<std::string>& argv, bool quiet)
    {
        posix_spawn_file_actions_t actions;
        posix_spawn_file_actions_init(&actions);
        if (quiet)
        {
            posix_spawn_file_actions_addopen(&actions, 1, "/dev/null", O_WRONLY, 0);
            posix_spawn_file_actions_addopen(&actions, 2, "/dev/null", O_WRONLY, 0);
        }
        std::vector<char*> pointers;
        for (const std::string& value : argv)
            pointers.push_back(const_cast<char*>(value.c_str()));
        pointers.push_back(nullptr);
        pid_t pid = 0;
        const int spawned =
            posix_spawnp(&pid, pointers.front(), &actions, nullptr, pointers.data(), environ);
        posix_spawn_file_actions_destroy(&actions);
        if (spawned != 0)
            return false;
        int status = 0;
        if (waitpid(pid, &status, 0) != pid)
            return false;
        return WIFEXITED(status) && WEXITSTATUS(status) == 0;
    }

    // The compilation of args by another clang: the -cc1 job that this program's Clang builds.
    compilerlib::CompileResult runClang(const std::string& clang,
                                        const std::vector<std::string>& args)
    {
        compilerlib::CompileResult result{};
        std::vector<std::string> job;
        if (!buildCompilation(driverCommand(args), &job))
        {
            result.diagnostics = "the driver gives no -cc1 job";
            return result;
        }
        job.insert(job.begin(), clang);
        result.success = spawnAndWait(job, /*quiet=*/false);
        if (!result.success)
            result.diagnostics = clang + " failed, see what it wrote";
        return result;
    }

    // ---- load ---------------------------------------------------------------------------------

    struct Loaded
    {
        std::unique_ptr<llvm::LLVMContext> context;
        std::unique_ptr<llvm::Module> module;
    };

    // A precompiled header made for the sources, when one of them reads it.
    struct HeaderResult
    {
        bool used = false;
        bool ok = false;
        std::string output;
        std::string diagnostics;
        double compile = 0;
        uint64_t bytes = 0;
    };

    struct UnitResult
    {
        bool ok = false;
        std::string error;
        std::string diagnostics;
        double start = 0, end = 0;
        double compile = 0, serialize = 0, write = 0, read = 0, parse = 0, cleanup = 0;
        double treatment = 0;
        uint64_t bytes = 0;
        std::string digest;
        int64_t deadConstantUses = -1;

        llvm::json::Object toJson(const Unit& unit) const
        {
            llvm::json::Object object{
                {"file", unit.file},      {"ok", ok},
                {"start", start},         {"end", end},
                {"compile", compile},     {"serialize", serialize},
                {"write", write},         {"read", read},
                {"parse", parse},         {"cleanup", cleanup},
                {"treatment", treatment}, {"bytes", static_cast<int64_t>(bytes)},
            };
            if (!digest.empty())
                object["sha256"] = digest;
            if (deadConstantUses >= 0)
                object["dead_constant_uses"] = deadConstantUses;
            if (!error.empty())
                object["error"] = error.substr(0, 600);
            if (!diagnostics.empty())
                object["diagnostics"] = diagnostics;
            return object;
        }
    };

    template <typename Work> void forEachIndex(size_t count, unsigned jobs, Work&& work)
    {
        if (jobs <= 1)
        {
            for (size_t i = 0; i < count; ++i)
                work(i);
            return;
        }
        std::atomic<size_t> next{0};
        std::vector<std::thread> workers;
        for (unsigned j = 0; j < jobs; ++j)
            workers.emplace_back(
                [&]
                {
                    for (size_t i = next++; i < count; i = next++)
                        work(i);
                });
        for (std::thread& worker : workers)
            worker.join();
    }

    // The precompiled headers that are used, in tmp.
    void makeHeaders(const PchPlan& plan, const Options& options, const std::string& tmp,
                     unsigned jobs, std::vector<HeaderResult>& headers)
    {
        forEachIndex(
            headers.size(), jobs,
            [&](size_t i)
            {
                HeaderResult& header = headers[i];
                if (!header.used)
                    return;
                ArgumentChoices choices{options.get("debug"), !options.has("discard-value-names")};
                choices.header = true;
                header.output = tmp + "/header-" + std::to_string(i) + ".pch";
                const auto start = Clock::now();
                const compilerlib::CompileResult compiled =
                    compilerlib::compile(compileArguments(plan.headers[i], choices, header.output));
                header.compile = secondsBetween(start, Clock::now());
                header.ok = compiled.success;
                header.diagnostics = compiled.diagnostics;
                if (header.ok)
                    llvm::sys::fs::file_size(header.output, header.bytes);
            });
    }

    llvm::json::Array headersJson(const PchPlan& plan, const std::vector<HeaderResult>& headers)
    {
        llvm::json::Array made;
        for (size_t i = 0; i < headers.size(); ++i)
            if (const HeaderResult& header = headers[i]; header.used)
                made.push_back(llvm::json::Object{{"file", plan.headers[i].file},
                                                  {"ok", header.ok},
                                                  {"compile", header.compile},
                                                  {"bytes", static_cast<int64_t>(header.bytes)},
                                                  {"diagnostics", header.diagnostics}});
        return made;
    }

    int headersCommand(const Options& options)
    {
        const PchPlan plan = readPlan(options.require("pch"));
        std::vector<HeaderResult> headers(plan.headers.size());
        for (const auto& [source, index] : plan.headerOf)
            headers.at(index).used = true;
        makeHeaders(plan, options, options.require("tmp"), std::stoul(options.get("jobs", "1")),
                    headers);
        bool failed = false;
        for (const HeaderResult& header : headers)
            failed |= header.used && !header.ok;
        writeJson(options.require("out"),
                  llvm::json::Object{{"headers", headersJson(plan, headers)}});
        return failed;
    }

    int loadCommand(const Options& options)
    {
        const std::vector<Unit> units = readCompdb(options.require("compdb"));
        const std::string mode = options.require("mode");
        const std::string treatment = options.get("treatment", "none");
        const std::string tmp = options.require("tmp");
        const std::string traces = options.get("time-trace-dir");
        const unsigned jobs = std::stoul(options.get("jobs", "1"));
        const std::set<std::string> modes{"file", "bitcode", "module", "roundtrip", "process"};
        if (!modes.count(mode))
            fail("unknown mode " + mode);
        if (treatment != "none" && treatment != "dead-constants" && treatment != "clone")
            fail("unknown treatment " + treatment);
        if (treatment != "none" && mode != "module")
            fail("a treatment applies to the module mode only");
        if (options.has("keep-heap"))
            keepFreedMemory();
        if (mode == "process")
            initializeTargets();

        PchPlan plan;
        if (const std::string path = options.get("pch"); !path.empty())
            plan = readPlan(path);
        std::vector<HeaderResult> headers(plan.headers.size());
        for (const Unit& unit : units)
            if (auto header = plan.headerOf.find(unit.file); header != plan.headerOf.end())
                headers.at(header->second).used = true;

        std::vector<Loaded> loaded(units.size());
        std::vector<UnitResult> results(units.size());
        const auto loadStart = Clock::now();
        const CpuTimes cpuStart = processCpu();

        makeHeaders(plan, options, tmp, jobs, headers);
        const double headersWall = secondsBetween(loadStart, Clock::now());

        forEachIndex(
            units.size(), jobs,
            [&](size_t i)
            {
                UnitResult& result = results[i];
                Loaded& target = loaded[i];
                ArgumentChoices choices{options.get("debug"), !options.has("discard-value-names"),
                                        traces.empty() ? std::string()
                                                       : traces + "/" + std::to_string(i) + ".json",
                                        options.has("keep-ast")};
                if (auto header = plan.headerOf.find(units[i].file); header != plan.headerOf.end())
                    choices.pch = headers[header->second].output;
                const std::string output = tmp + "/" + std::to_string(i) + ".bc";
                const std::vector<std::string> args = compileArguments(units[i], choices, output);
                target.context = std::make_unique<llvm::LLVMContext>();
                auto step = Clock::now();
                result.start = secondsBetween(loadStart, step);
                auto lap = [&](double& field)
                {
                    const auto now = Clock::now();
                    field = secondsBetween(step, now);
                    step = now;
                };

                std::string bytes;
                if (mode == "file" || mode == "bitcode" || mode == "process")
                {
                    compilerlib::CompileResult compiled =
                        mode == "process"
                            ? runClang(options.require("clang"), args)
                            : compilerlib::compile(
                                  args, mode == "file" ? compilerlib::OutputMode::ToFile
                                                       : compilerlib::OutputMode::ToMemoryBitcode);
                    lap(result.compile);
                    if (!compiled.success)
                    {
                        result.error = compiled.diagnostics;
                        return;
                    }
                    result.diagnostics = std::move(compiled.diagnostics);
                    if (mode != "bitcode")
                    {
                        if (!readFile(output, bytes))
                        {
                            result.error = "cannot read " + output;
                            return;
                        }
                        lap(result.read);
                        if (!options.has("keep-bitcode"))
                            llvm::sys::fs::remove(output);
                        lap(result.cleanup);
                    }
                    else
                    {
                        bytes = std::move(compiled.llvmBitcode);
                        step = Clock::now();
                    }
                }
                else
                {
                    compilerlib::ModuleResult compiled =
                        compilerlib::compileToModule(args, *target.context);
                    lap(result.compile);
                    if (!compiled.success || !compiled.module)
                    {
                        result.error = compiled.diagnostics;
                        return;
                    }
                    target.module = std::move(compiled.module);
                    if (mode == "roundtrip")
                    {
                        bytes = writeBitcode(*target.module);
                        lap(result.serialize);
                        if (!writeFile(output, bytes))
                        {
                            result.error = "cannot write " + output;
                            return;
                        }
                        lap(result.write);
                        // The compiled module goes, as ToFile drops its own: cleanup, with the
                        // removal of the file.
                        target.module.reset();
                        target.context = std::make_unique<llvm::LLVMContext>();
                        lap(result.cleanup);
                        std::string readBack;
                        if (!readFile(output, readBack))
                        {
                            result.error = "cannot read " + output;
                            return;
                        }
                        lap(result.read);
                        llvm::sys::fs::remove(output);
                        double removal = 0;
                        lap(removal);
                        result.cleanup += removal;
                        bytes = std::move(readBack);
                    }
                    else if (treatment == "dead-constants")
                    {
                        result.deadConstantUses =
                            static_cast<int64_t>(removeDeadConstantUses(*target.module));
                        lap(result.treatment);
                    }
                    else if (treatment == "clone")
                    {
                        target.module = llvm::CloneModule(*target.module);
                        lap(result.treatment);
                    }
                }

                if (!bytes.empty())
                {
                    result.bytes = bytes.size();
                    std::string error;
                    target.module = parseBitcode(bytes, *target.context, error);
                    lap(result.parse);
                    if (!target.module)
                    {
                        result.error = error;
                        return;
                    }
                    result.digest = sha256(bytes);
                    step = Clock::now();
                }
                result.end = secondsBetween(loadStart, step);
                result.ok = true;
            });

        const double loadWall = secondsBetween(loadStart, Clock::now());
        const CpuTimes cpuEnd = processCpu();
        llvm::json::Object root{
            {"command", "load"},
            {"mode", mode},
            {"treatment", treatment},
            {"jobs", static_cast<int64_t>(jobs)},
            {"debug", options.get("debug")},
            {"keep_value_names", !options.has("discard-value-names")},
            {"time_trace", !traces.empty()},
            {"load_wall", loadWall},
            {"load_cpu_user", cpuEnd.user - cpuStart.user},
            {"load_cpu_system", cpuEnd.system - cpuStart.system},
            {"load_minor_faults", cpuEnd.minorFaults - cpuStart.minorFaults},
        };
        if (!headers.empty())
        {
            root["headers_wall"] = headersWall;
            root["headers"] = headersJson(plan, headers);
        }
        if (mode == "process")
        {
            rusage children{};
            getrusage(RUSAGE_CHILDREN, &children);
            root["largest_process_kib"] = static_cast<int64_t>(children.ru_maxrss);
        }
        root["memory_loaded"] = memorySnapshot();
#if defined(__GLIBC__)
        // As coretrace-stack-analyzer does once loading ends.
        const auto trimStart = Clock::now();
        malloc_trim(0);
        root["trim_wall"] = secondsBetween(trimStart, Clock::now());
        root["memory_trimmed"] = memorySnapshot();
#endif
        if (options.has("consumer"))
        {
            // Each pass starts again with analyses of its own, as the rules of an analyzer do.
            const int passes = std::stoi(options.get("consumer-passes", "1"));
            ConsumerCounts counts;
            const auto consumerStart = Clock::now();
            const CpuTimes consumerCpu = processCpu();
            for (int pass = 0; pass < passes; ++pass)
                for (Loaded& unit : loaded)
                    if (unit.module)
                        consume(*unit.module, counts);
            root["consumer_passes"] = passes;
            root["consumer_wall"] = secondsBetween(consumerStart, Clock::now());
            const CpuTimes consumerEnd = processCpu();
            root["consumer_cpu_user"] = consumerEnd.user - consumerCpu.user;
            root["consumer_cpu_system"] = consumerEnd.system - consumerCpu.system;
            root["consumer_minor_faults"] = consumerEnd.minorFaults - consumerCpu.minorFaults;
            root["consumer_counts"] = counts.toJson();
            root["memory_consumed"] = memorySnapshot();
        }

        llvm::json::Array unitArray;
        int64_t failures = 0;
        for (size_t i = 0; i < units.size(); ++i)
        {
            failures += !results[i].ok;
            unitArray.push_back(results[i].toJson(units[i]));
        }
        root["failures"] = failures;
        root["units"] = std::move(unitArray);
        // The modules go first: what remains is what their contexts hold, such as the constants
        // and metadata a compilation left there.
        auto releaseStart = Clock::now();
        for (Loaded& unit : loaded)
            unit.module.reset();
        root["module_release_wall"] = secondsBetween(releaseStart, Clock::now());
        root["memory_contexts_only"] = memorySnapshot();
        releaseStart = Clock::now();
        loaded.clear();
        root["context_release_wall"] = secondsBetween(releaseStart, Clock::now());
        root["memory_released"] = memorySnapshot();
        writeJson(options.require("out"), std::move(root));
        return 0;
    }

    // ---- fixed --------------------------------------------------------------------------------

    // The -cc1 job in this process, with the bitcode written to memory, as compilerlib's
    // ToMemoryBitcode runs it, without compilerlib around it.
    bool runCc1(const std::vector<std::string>& cc1Args, std::string& bitcode)
    {
        QuietDiagnostics diagnostics;
        auto invocation = std::make_shared<clang::CompilerInvocation>();
        if (!clang::CompilerInvocation::CreateFromArgs(*invocation, pointersTo(cc1Args),
                                                       diagnostics.engine))
            return false;
        clang::CompilerInstance instance;
        instance.setInvocation(std::move(invocation));
        clang::IgnoringDiagConsumer consumer;
        instance.createDiagnostics(*llvm::vfs::getRealFileSystem(), &consumer,
                                   /*ShouldOwnClient=*/false);
        instance.getFrontendOpts().DisableFree = false;
        instance.getCodeGenOpts().DisableFree = false;
        llvm::SmallString<0> buffer;
        instance.setOutputStream(std::make_unique<llvm::raw_svector_ostream>(buffer));
        clang::EmitBCAction action;
        const bool ok =
            instance.ExecuteAction(action) && !instance.getDiagnostics().hasErrorOccurred();
        bitcode.assign(buffer.begin(), buffer.end());
        return ok;
    }

    int fixedCommand(const Options& options)
    {
        const std::string kind = options.require("kind");
        const int iterations = std::stoi(options.require("iterations"));
        const std::vector<std::string> args{"-c",
                                            "-emit-llvm",
                                            "-g",
                                            "-fno-discard-value-names",
                                            options.require("source"),
                                            "-o",
                                            options.require("tmp") + "/fixed.bc"};

        // compilerlib initializes the same targets on its first compilation; here they are
        // ready before the first step of every kind.
        const auto initStart = Clock::now();
        initializeTargets();
        const double initSeconds = secondsBetween(initStart, Clock::now());

        const std::vector<std::string> driverArgs = driverCommand(args);
        std::vector<std::string> cc1Args;
        if (!buildCompilation(driverArgs, &cc1Args))
            fail("the driver gives no -cc1 job for " + options.require("source"));
        std::vector<std::string> spawnCc1{driverArgs.front()};
        spawnCc1.insert(spawnCc1.end(), cc1Args.begin(), cc1Args.end());

        std::function<bool()> step;
        if (kind == "driver")
            step = [&] { return buildCompilation(driverArgs, nullptr); };
        else if (kind == "cc1")
            step = [&]
            {
                std::string bitcode;
                return runCc1(cc1Args, bitcode) && !bitcode.empty();
            };
        else if (kind == "compile-file")
            step = [&]
            { return compilerlib::compile(args, compilerlib::OutputMode::ToFile).success; };
        else if (kind == "compile-bitcode")
            step = [&]
            {
                const auto result =
                    compilerlib::compile(args, compilerlib::OutputMode::ToMemoryBitcode);
                return result.success && !result.llvmBitcode.empty();
            };
        else if (kind == "compile-module")
            step = [&]
            {
                llvm::LLVMContext context;
                const auto result = compilerlib::compileToModule(args, context);
                return result.success && result.module != nullptr;
            };
        else if (kind == "spawn-true")
            step = [] { return spawnAndWait({"true"}, /*quiet=*/true); };
        else if (kind == "spawn-cc1")
            step = [&] { return spawnAndWait(spawnCc1, /*quiet=*/true); };
        else if (kind == "spawn-driver")
            step = [&] { return spawnAndWait(driverArgs, /*quiet=*/true); };
        else
            fail("unknown kind " + kind);

        llvm::json::Array seconds;
        for (int i = 0; i < iterations; ++i)
        {
            const auto start = Clock::now();
            if (!step())
                fail(kind + " failed at iteration " + std::to_string(i));
            seconds.push_back(secondsBetween(start, Clock::now()));
        }
        writeJson(options.require("out"),
                  llvm::json::Object{{"command", "fixed"},
                                     {"kind", kind},
                                     {"source", options.require("source")},
                                     {"init_seconds", initSeconds},
                                     {"cc1_arguments", static_cast<int64_t>(cc1Args.size())},
                                     {"seconds", std::move(seconds)}});
        return 0;
    }

    // ---- check --------------------------------------------------------------------------------

    // The first line where two texts differ, with both lines cut short, and how many lines
    // differ, compared line by line.
    llvm::json::Object differences(llvm::StringRef left, llvm::StringRef right)
    {
        llvm::json::Object first;
        int64_t line = 1;
        int64_t differing = 0;
        while (!left.empty() || !right.empty())
        {
            auto [leftLine, leftRest] = left.split('\n');
            auto [rightLine, rightRest] = right.split('\n');
            if (leftLine != rightLine && differing++ == 0)
                first = llvm::json::Object{{"line", line},
                                           {"module", leftLine.take_front(200).str()},
                                           {"parsed", rightLine.take_front(200).str()}};
            left = leftRest;
            right = rightRest;
            ++line;
        }
        first["differing_lines"] = differing;
        return first;
    }

    int checkCommand(const Options& options)
    {
        const std::vector<Unit> units = readCompdb(options.require("compdb"));
        const std::string tmp = options.require("tmp");
        llvm::json::Array checked;
        int64_t mismatches = 0;
        for (size_t i = 0; i < units.size(); ++i)
        {
            const std::string output = tmp + "/check-" + std::to_string(i) + ".bc";
            const std::vector<std::string> args = compileArguments(units[i], {}, output);
            llvm::json::Object entry{{"file", units[i].file}};

            const auto toFile = compilerlib::compile(args, compilerlib::OutputMode::ToFile);
            std::string fileBytes;
            const bool fileOk = toFile.success && readFile(output, fileBytes);
            llvm::sys::fs::remove(output);
            const auto toMemory =
                compilerlib::compile(args, compilerlib::OutputMode::ToMemoryBitcode);
            llvm::LLVMContext moduleContext;
            compilerlib::ModuleResult compiled = compilerlib::compileToModule(args, moduleContext);
            if (!fileOk || !toMemory.success || !compiled.success || !compiled.module)
            {
                entry["ok"] = false;
                entry["error"] = (toFile.diagnostics + toMemory.diagnostics + compiled.diagnostics)
                                     .substr(0, 600);
                ++mismatches;
                checked.push_back(std::move(entry));
                continue;
            }
            llvm::Module& module = *compiled.module;
            const std::string& memoryBytes = toMemory.llvmBitcode;
            llvm::LLVMContext parsedContext;
            std::string error;
            std::unique_ptr<llvm::Module> parsed = parseBitcode(memoryBytes, parsedContext, error);
            if (!parsed)
                fail("cannot parse the bitcode of " + units[i].file + ": " + error);
            // The identifier comes from the buffer, not from the bitcode.
            parsed->setModuleIdentifier(module.getModuleIdentifier());

            const bool fileEqualsMemory = fileBytes == memoryBytes;
            const bool moduleEqualsMemory = writeBitcode(module) == memoryBytes;
            const std::string moduleIr = moduleText(module);
            const std::string parsedIr = moduleText(*parsed);
            const bool textEqual = moduleIr == parsedIr;
            const bool moduleBroken = llvm::verifyModule(module, nullptr);
            const bool parsedBroken = llvm::verifyModule(*parsed, nullptr);
            entry["ok"] = true;
            entry["sha256"] = sha256(memoryBytes);
            entry["bytes"] = static_cast<int64_t>(memoryBytes.size());
            entry["file_equals_memory"] = fileEqualsMemory;
            entry["module_bitcode_equals_memory"] = moduleEqualsMemory;
            entry["ir_text_equal"] = textEqual;
            if (!textEqual)
                entry["first_difference"] = differences(moduleIr, parsedIr);
            entry["module_broken"] = moduleBroken;
            entry["parsed_broken"] = parsedBroken;
            entry["module_structure"] = structureOf(module);
            entry["parsed_structure"] = structureOf(*parsed);
            entry["module_dead_constant_uses"] =
                static_cast<int64_t>(removeDeadConstantUses(module));
            entry["parsed_dead_constant_uses"] =
                static_cast<int64_t>(removeDeadConstantUses(*parsed));
            mismatches += !(fileEqualsMemory && moduleEqualsMemory && textEqual) || moduleBroken ||
                          parsedBroken;
            checked.push_back(std::move(entry));
        }
        writeJson(options.require("out"), llvm::json::Object{{"command", "check"},
                                                             {"mismatches", mismatches},
                                                             {"units", std::move(checked)}});
        return 0;
    }
} // namespace

int main(int argc, char** argv)
{
    const std::string command = argc > 1 ? argv[1] : "";
    if (command == "load")
        return loadCommand(
            Options(argc, argv,
                    {"consumer", "discard-value-names", "keep-ast", "keep-heap", "keep-bitcode"}));
    if (command == "headers")
        return headersCommand(Options(argc, argv, {}));
    if (command == "fixed")
        return fixedCommand(Options(argc, argv, {}));
    if (command == "check")
        return checkCommand(Options(argc, argv, {}));
    fail("usage: compile_bench load|headers|fixed|check --option value...");
}
