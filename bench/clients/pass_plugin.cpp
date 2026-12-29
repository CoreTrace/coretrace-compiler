// SPDX-License-Identifier: Apache-2.0
//
// A pass for LLVM's opt that uses what a program and the libraries must agree on, each with its
// own copy of LLVM's inline code: the identity of analyses, of types held in an Any and of
// errors, options of a type of its own, objects that one side makes and the other destroys.
// clients.sh compiles it with GCC and with Clang, not optimized (every inline function called) and
// optimized, and compares what it prints on the libraries of two builds.
#include <llvm/Analysis/AliasAnalysis.h>
#include <llvm/Analysis/LoopInfo.h>
#include <llvm/Analysis/MemorySSA.h>
#include <llvm/Analysis/PostDominators.h>
#include <llvm/Analysis/ScalarEvolution.h>
#include <llvm/Analysis/TargetTransformInfo.h>
#include <llvm/IR/Dominators.h>
#include <llvm/IR/InstIterator.h>
#include <llvm/IR/PassManager.h>
#include <llvm/IRReader/IRReader.h>
#include <llvm/ObjectYAML/ELFYAML.h>
#include <llvm/ObjectYAML/yaml2obj.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Passes/PassPlugin.h>
#include <llvm/Support/CommandLine.h>
#include <llvm/Support/Errc.h>
#include <llvm/Support/JSON.h>
#include <llvm/Support/Regex.h>
#include <llvm/Support/SHA256.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/YAMLTraits.h>
#include <llvm/TargetParser/Triple.h>
#include <llvm/Transforms/Scalar/GVN.h>
#include <llvm/Transforms/Utils/Cloning.h>
#include <map>
#include <typeinfo>

using namespace llvm;

namespace
{
    enum class Detail
    {
        Few,
        Many
    };

    cl::opt<Detail> detail("clients-detail", cl::desc("of a type of the plugin"),
                           cl::values(clEnumValN(Detail::Few, "few", ""),
                                      clEnumValN(Detail::Many, "many", "")),
                           cl::init(Detail::Few));
    cl::list<std::string> words("clients-words", cl::CommaSeparated);

    std::map<std::string, unsigned> seen;

    void count(StringRef, Any ir)
    {
        if (any_cast<const Module*>(&ir))
            ++seen["module"];
        else if (any_cast<const Function*>(&ir))
            ++seen["function"];
        else if (any_cast<const Loop*>(&ir))
            ++seen["loop"];
        else if (any_cast<const LazyCallGraph::SCC*>(&ir))
            ++seen["component"];
        else
            ++seen["unknown"];
    }

    struct Calls
    {
        unsigned number;
        bool invalidate(Function&, const PreservedAnalyses& kept,
                        FunctionAnalysisManager::Invalidator&);
    };

    struct CallsAnalysis : AnalysisInfoMixin<CallsAnalysis>
    {
        static AnalysisKey Key;
        using Result = Calls;

        Result run(Function& function, FunctionAnalysisManager&)
        {
            unsigned number = 0;
            for (const Instruction& instruction : instructions(function))
                number += isa<CallBase>(instruction);
            return {number};
        }
    };

    AnalysisKey CallsAnalysis::Key;

    bool Calls::invalidate(Function&, const PreservedAnalyses& kept,
                           FunctionAnalysisManager::Invalidator&)
    {
        return !kept.getChecker<CallsAnalysis>().preservedWhenStateless();
    }

    void tellErrors()
    {
        const auto tell = [](const char* what, Error error)
        {
            handleAllErrors(
                std::move(error), [&](const StringError& found)
                { outs() << what << ": text, " << found.getMessage(); }, [&](const ECError& found)
                { outs() << what << ": code, " << found.convertToErrorCode().message(); },
                [&](const ErrorInfoBase& found)
                { outs() << what << ": other, " << found.message(); });
            outs() << '\n';
        };
        tell("made here", createStringError(inconvertibleErrorCode(), "a text"));
        tell("made here from a code", errorCodeToError(errc::no_such_file_or_directory));
        tell("made by the library", json::parse("{ \"a\": }").takeError());
        tell("two of them", joinErrors(createStringError(inconvertibleErrorCode(), "one, "),
                                       errorCodeToError(errc::permission_denied)));
    }

    // What the library makes from the text, this destroys; what it holds is looked at from both sides.
    void tellObjects()
    {
        yaml::Input input(
            "--- !ELF\nFileHeader: { Class: ELFCLASS64, Data: ELFDATA2LSB, Type: ET_REL,"
            " Machine: EM_X86_64 }\nSections:\n"
            "  - { Name: .text, Type: SHT_PROGBITS, Size: 8, Content: c3 }\n"
            "  - { Name: .note.x, Type: SHT_NOTE, Notes: [ { Name: A, Type: 1 } ] }\n"
            "Symbols: [ { Name: f, Section: .text } ]\n...\n");
        ELFYAML::Object object;
        input >> object;
        std::string bytes;
        raw_string_ostream stream(bytes);
        const bool written = yaml::yaml2elf(
            object, stream, [](const Twine& message) { outs() << "yaml: " << message << '\n'; },
            1 << 20);
        outs() << "object: " << written << ", " << object.getSections().size() << " sections, "
               << toHex(SHA256::hash(arrayRefFromStringRef(bytes))) << '\n';
        raw_ostream& base = stream;
        outs() << "types: " << (typeid(base) == typeid(raw_string_ostream)) << ' '
               << (dynamic_cast<raw_string_ostream*>(&base) != nullptr) << ' '
               << (dynamic_cast<raw_fd_ostream*>(&outs()) != nullptr) << '\n';
        const auto expression = std::make_shared<Regex>("^c([a-z]+)$");
        SmallVector<StringRef, 2> groups;
        outs() << "expression: " << expression->match("clients", &groups) << ' ' << groups.back()
               << '\n';
    }

    struct ClientsPass : PassInfoMixin<ClientsPass>
    {
        PreservedAnalyses run(Module& module, ModuleAnalysisManager& modules)
        {
            auto& functions =
                modules.getResult<FunctionAnalysisManagerModuleProxy>(module).getManager();
            outs() << "options: " << (detail == Detail::Many ? "many" : "few");
            for (const std::string& word : words)
                outs() << ' ' << word;
            outs() << '\n';
            for (Function& function : module)
            {
                if (function.isDeclaration())
                    continue;
                auto& loops = functions.getResult<LoopAnalysis>(function);
                auto& evolution = functions.getResult<ScalarEvolutionAnalysis>(function);
                auto& aliases = functions.getResult<AAManager>(function);
                auto& tree = functions.getResult<DominatorTreeAnalysis>(function);
                auto& memory = functions.getResult<MemorySSAAnalysis>(function).getMSSA();
                unsigned dominated = 0, accesses = 0, apart = 0;
                for (BasicBlock& block : function)
                {
                    dominated += tree.dominates(&function.getEntryBlock(), &block);
                    if (const auto* list = memory.getBlockAccesses(&block))
                        accesses += list->size();
                }
                for (const Argument& one : function.args())
                    for (const Argument& other : function.args())
                        if (one.getType()->isPointerTy() && other.getType()->isPointerTy())
                            apart += aliases.isNoAlias(&one, &other);
                outs() << function.getName() << ": "
                       << functions.getResult<CallsAnalysis>(function).number << " calls, "
                       << dominated << " blocks, " << accesses << " accesses, " << apart
                       << " apart;";
                for (Loop* loop : loops.getLoopsInPreorder())
                    outs() << " loop of " << *evolution.getBackedgeTakenCount(loop);
                outs() << '\n';
            }
            tellErrors();
            tellObjects();

            // A pipeline made here, run by the library, on a copy: the managers are this one's.
            const std::unique_ptr<Module> copy = CloneModule(module);
            PassInstrumentationCallbacks callbacks;
            callbacks.registerBeforeNonSkippedPassCallback(count);
            PassBuilder builder(nullptr, PipelineTuningOptions(), std::nullopt, &callbacks);
            LoopAnalysisManager ownLoops;
            FunctionAnalysisManager ownFunctions;
            CGSCCAnalysisManager ownComponents;
            ModuleAnalysisManager ownModules;
            ownFunctions.registerPass([] { return CallsAnalysis(); });
            builder.registerModuleAnalyses(ownModules);
            builder.registerCGSCCAnalyses(ownComponents);
            builder.registerFunctionAnalyses(ownFunctions);
            builder.registerLoopAnalyses(ownLoops);
            builder.crossRegisterProxies(ownLoops, ownFunctions, ownComponents, ownModules);
            ModulePassManager pipeline =
                builder.buildPerModuleDefaultPipeline(OptimizationLevel::O2);
            pipeline.addPass(createModuleToFunctionPassAdaptor(GVNPass()));
            pipeline.run(*copy, ownModules);
            for (const auto& [unit, number] : seen)
                outs() << "passes on a " << unit << ": " << number << '\n';
            std::string text;
            raw_string_ostream stream(text);
            copy->print(stream, nullptr);
            outs() << "optimized: " << toHex(SHA256::hash(arrayRefFromStringRef(text))) << '\n';
            return PreservedAnalyses::all();
        }
    };
} // namespace

extern "C" LLVM_ATTRIBUTE_WEAK PassPluginLibraryInfo llvmGetPassPluginInfo()
{
    return {LLVM_PLUGIN_API_VERSION, "clients", "1", [](PassBuilder& builder)
            {
                builder.registerAnalysisRegistrationCallback(
                    [](FunctionAnalysisManager& functions)
                    { functions.registerPass([] { return CallsAnalysis(); }); });
                builder.registerPipelineParsingCallback(
                    [](StringRef name, ModulePassManager& passes,
                       ArrayRef<PassBuilder::PipelineElement>)
                    {
                        if (name != "clients")
                            return false;
                        passes.addPass(ClientsPass());
                        return true;
                    });
            }};
}
