// SPDX-License-Identifier: Apache-2.0
//
// Times compilerlib's compilations outside instrumentation, and what a host does to get a module
// it can work on out of them. Driven by scripts/bench/compilation.py; each command writes one
// JSON object to --out. Memory figures are read on Linux only.
//
//   compile_bench load  --compdb FILE --mode MODE --tmp DIR --out FILE [--treatment T] [--jobs N]
//                       [--consumer] [--debug FLAG] [--discard-value-names] [--time-trace-dir DIR]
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
// T, after `module` only: none, dead-constants (Constant::removeDeadConstantUsers on every global
// value), clone (CloneModule, then the compiled module is dropped).
// --consumer then works on every module, on one thread, as a stand-in for an analysis: dominator
// tree, loops, scalar evolution and memory SSA of each function, the users of each value.

#include "compilerlib/compile_module.hpp"
#include "compilerlib/compiler.h"

#include <llvm/ADT/StringExtras.h>
#include <llvm/Analysis/LoopInfo.h>
#include <llvm/Analysis/MemorySSA.h>
#include <llvm/Analysis/ScalarEvolution.h>
#include <llvm/Analysis/ScalarEvolutionExpressions.h>
#include <llvm/Bitcode/BitcodeReader.h>
#include <llvm/Bitcode/BitcodeWriter.h>
#include <llvm/Config/llvm-config.h>
#include <llvm/IR/Dominators.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/JSON.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/SHA256.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Transforms/Utils/Cloning.h>

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <map>
#include <memory>
#include <set>
#include <string>
#include <sys/resource.h>
#include <thread>
#include <vector>

#if defined(__GLIBC__)
#include <malloc.h>
#endif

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
    };

    CpuTimes processCpu()
    {
        rusage usage{};
        getrusage(RUSAGE_SELF, &usage);
        auto seconds = [](const timeval& value) { return value.tv_sec + value.tv_usec / 1e6; };
        return {seconds(usage.ru_utime), seconds(usage.ru_stime)};
    }

    // ---- Compile database and arguments -----------------------------------------------------

    struct Unit
    {
        std::string directory;
        std::string file;
        std::vector<std::string> arguments;
    };

    std::vector<Unit> readCompdb(const std::string& path)
    {
        auto buffer = llvm::MemoryBuffer::getFile(path);
        if (!buffer)
            fail("cannot read " + path);
        llvm::Expected<llvm::json::Value> parsed = llvm::json::parse((*buffer)->getBuffer());
        if (!parsed)
            fail("cannot parse " + path + ": " + llvm::toString(parsed.takeError()));
        std::vector<Unit> units;
        for (const llvm::json::Value& value : *parsed->getAsArray())
        {
            const llvm::json::Object& entry = *value.getAsObject();
            Unit unit{entry.getString("directory")->str(), entry.getString("file")->str(), {}};
            for (const llvm::json::Value& argument : *entry.getArray("arguments"))
                unit.arguments.push_back(argument.getAsString()->str());
            units.push_back(std::move(unit));
        }
        return units;
    }

    struct ArgumentChoices
    {
        // Replaces the debug options of the command when not empty.
        std::string debug;
        bool keepValueNames = true;
        std::string timeTrace;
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
            if (debug && !choices.debug.empty())
                continue;
            hasDebug |= debug;
            hasCompileOnly |= argument == "-c";
            args.push_back(argument);
        }
        args.push_back("-emit-llvm");
        if (!choices.debug.empty())
            args.push_back(choices.debug);
        else if (!hasDebug)
            args.push_back("-g");
        if (choices.keepValueNames)
            args.push_back("-fno-discard-value-names");
        if (!choices.timeTrace.empty())
            args.push_back("-ftime-trace=" + choices.timeTrace);
        args.push_back(unit.file);
        if (!hasCompileOnly)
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

    // ---- load ---------------------------------------------------------------------------------

    struct Loaded
    {
        std::unique_ptr<llvm::LLVMContext> context;
        std::unique_ptr<llvm::Module> module;
    };

    struct UnitResult
    {
        bool ok = false;
        std::string error;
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

    int loadCommand(const Options& options)
    {
        const std::vector<Unit> units = readCompdb(options.require("compdb"));
        const std::string mode = options.require("mode");
        const std::string treatment = options.get("treatment", "none");
        const std::string tmp = options.require("tmp");
        const std::string traces = options.get("time-trace-dir");
        const unsigned jobs = std::stoul(options.get("jobs", "1"));
        const std::set<std::string> modes{"file", "bitcode", "module", "roundtrip"};
        if (!modes.count(mode))
            fail("unknown mode " + mode);
        if (treatment != "none" && treatment != "dead-constants" && treatment != "clone")
            fail("unknown treatment " + treatment);
        if (treatment != "none" && mode != "module")
            fail("a treatment applies to the module mode only");

        std::vector<Loaded> loaded(units.size());
        std::vector<UnitResult> results(units.size());
        const auto loadStart = Clock::now();
        const CpuTimes cpuStart = processCpu();

        forEachIndex(
            units.size(), jobs,
            [&](size_t i)
            {
                UnitResult& result = results[i];
                Loaded& target = loaded[i];
                ArgumentChoices choices{
                    options.get("debug"), !options.has("discard-value-names"),
                    traces.empty() ? std::string() : traces + "/" + std::to_string(i) + ".json"};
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
                if (mode == "file" || mode == "bitcode")
                {
                    compilerlib::CompileResult compiled = compilerlib::compile(
                        args, mode == "file" ? compilerlib::OutputMode::ToFile
                                             : compilerlib::OutputMode::ToMemoryBitcode);
                    lap(result.compile);
                    if (!compiled.success)
                    {
                        result.error = compiled.diagnostics;
                        return;
                    }
                    if (mode == "file")
                    {
                        if (!readFile(output, bytes))
                        {
                            result.error = "cannot read " + output;
                            return;
                        }
                        lap(result.read);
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
        };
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
            ConsumerCounts counts;
            const auto consumerStart = Clock::now();
            const CpuTimes consumerCpu = processCpu();
            for (Loaded& unit : loaded)
                if (unit.module)
                    consume(*unit.module, counts);
            root["consumer_wall"] = secondsBetween(consumerStart, Clock::now());
            root["consumer_cpu_user"] = processCpu().user - consumerCpu.user;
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
        const auto releaseStart = Clock::now();
        loaded.clear();
        root["release_wall"] = secondsBetween(releaseStart, Clock::now());
        root["memory_released"] = memorySnapshot();
        writeJson(options.require("out"), std::move(root));
        return 0;
    }

} // namespace

int main(int argc, char** argv)
{
    const std::string command = argc > 1 ? argv[1] : "";
    if (command == "load")
        return loadCommand(Options(argc, argv, {"consumer", "discard-value-names"}));
    fail("usage: compile_bench load --option value...");
}
