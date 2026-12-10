// SPDX-License-Identifier: Apache-2.0
#include "compilerlib/compiler.h"
#include "compilerlib/compile_module.hpp"
#include "compilerlib/attributes.hpp"
#include "compilerlib/toolchain.hpp"

#include "compilerlib/frontend/no_instrument_action.hpp"
#include "compilerlib/frontend/optnone_action.hpp"
#include "compilerlib/instrumentation/alloc.hpp"
#include "compilerlib/instrumentation/bounds.hpp"
#include "compilerlib/instrumentation/config.hpp"
#include "compilerlib/instrumentation/trace.hpp"
#include "compilerlib/instrumentation/vtable.hpp"
#include "args_internal.hpp"
#include "clang_compat.hpp"
#include "instrumentation/alloc_internal.hpp"
#include "emit/backend_diagnostics.hpp"
#include "emit/llvm_output.hpp"

#include <clang/Frontend/FrontendActions.h>
#include <clang/Basic/DiagnosticFrontend.h>
#include <clang/Basic/Stack.h>
#include <clang/Driver/Compilation.h>
#include <clang/Driver/Driver.h>
#include <mutex>
#include <clang/Frontend/CompilerInstance.h>
#include <clang/Frontend/CompilerInvocation.h>
#include <clang/Frontend/TextDiagnosticBuffer.h>
#include <clang/Frontend/TextDiagnosticPrinter.h>
#include <clang/FrontendTool/Utils.h>
#include <clang/Frontend/FrontendOptions.h>
#include <clang/CodeGen/CodeGenAction.h>
#include <clang/CodeGen/ModuleBuilder.h>

#include <llvm/ADT/SmallString.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/ADT/IntrusiveRefCntPtr.h>
#include <llvm/Config/llvm-config.h>
#include <llvm/IR/DiagnosticHandler.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/MC/TargetRegistry.h>
#include <llvm/Support/CrashRecoveryContext.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/FileUtilities.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/Program.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/TimeProfiler.h>
#include <llvm/Support/VirtualFileSystem.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Target/TargetMachine.h>
#include <llvm/TargetParser/Host.h>
#include <llvm/TargetParser/Triple.h>
#include <llvm-c/Target.h>

#include <algorithm>
#include <cstring>
#include <iostream>
#include <memory>
#include <type_traits>

#ifndef _WIN32
#include <signal.h>
#endif

namespace compilerlib
{

    namespace
    {
        constexpr llvm::StringRef kTargetTriple = LLVM_DEFAULT_TARGET_TRIPLE;

        // EmitLLVMOnlyAction, which also records where the frontend declared each function of
        // the module, as Clang's backend consumer does: BackendDiagnostics locates diagnostics
        // there after the action, once the declarations are gone.
        class LocatingCodegenAction : public clang::EmitLLVMOnlyAction
        {
          public:
            // The module is created in the given context, or in one of the action's own.
            using clang::EmitLLVMOnlyAction::EmitLLVMOnlyAction;

            emit::FunctionLocations takeFunctionLocations(void)
            {
                return std::move(functions_);
            }

          protected:
            void EndSourceFileAction(void) override
            {
                // The code generator exists once the action made its consumer.
                if (getCompilerInstance().hasASTConsumer())
                {
                    clang::CodeGenerator* generator = getCodeGenerator();
                    if (llvm::Module* module = generator->GetModule())
                    {
                        for (const llvm::Function& function : module->functions())
                        {
                            if (const clang::Decl* decl =
                                    generator->GetDeclForMangledName(function.getName()))
                                functions_[function.getName()] = decl->getLocation();
                        }
                    }
                }
                clang::EmitLLVMOnlyAction::EndSourceFileAction();
            }

          private:
            emit::FunctionLocations functions_;
        };

        // Code generation for the instrumentation passes: the functions the user declared
        // no_instrument_function reach them with an attribute they honour.
        using InstrumentedCodegenAction = frontend::NoInstrumentAction<LocatingCodegenAction>;

        struct DiagsSaver : clang::DiagnosticConsumer
        {
            std::string message;
            llvm::raw_string_ostream os{message};

            void HandleDiagnostic(clang::DiagnosticsEngine::Level diagLevel,
                                  const clang::Diagnostic& info) override
            {
                DiagnosticConsumer::HandleDiagnostic(diagLevel, info);
                const char* level;
                switch (diagLevel)
                {
                case clang::DiagnosticsEngine::Note:
                    level = "note";
                    break;
                case clang::DiagnosticsEngine::Warning:
                    level = "warning";
                    break;
                case clang::DiagnosticsEngine::Error:
                case clang::DiagnosticsEngine::Fatal:
                    level = "error";
                    break;
                default:
                    return;
                }

                llvm::SmallString<256> msg;
                info.FormatDiagnostic(msg);
                auto loc = info.getLocation();
                if (!info.hasSourceManager() || loc.isInvalid())
                {
                    os << level << ": " << msg << '\n';
                    return;
                }

                auto& sm = info.getSourceManager();
                auto fileLoc = sm.getFileLoc(loc);
                if (fileLoc.isInvalid())
                {
                    os << level << ": " << msg << '\n';
                    return;
                }

                os << sm.getFilename(fileLoc) << ':' << sm.getSpellingLineNumber(fileLoc) << ':'
                   << sm.getSpellingColumnNumber(fileLoc) << ": " << level << ": " << msg << '\n';
                if (loc.isMacroID())
                {
                    auto spellingLoc = sm.getSpellingLoc(loc);
                    if (spellingLoc.isValid())
                    {
                        os << sm.getFilename(spellingLoc) << ':'
                           << sm.getSpellingLineNumber(spellingLoc) << ':'
                           << sm.getSpellingColumnNumber(spellingLoc)
                           << ": note: expanded from macro\n";
                    }
                }
            }
        };

        CT_NODISCARD bool needsDlfcn(const RuntimeConfig& runtimeConfig)
        {
            return runtimeConfig.vtable_enabled || runtimeConfig.vcall_trace_enabled ||
                   runtimeConfig.vtable_diag_enabled;
        }

        void appendRuntimeLinkOptions(std::vector<const char*>& clangArgs,
                                      const llvm::Triple& targetTriple,
                                      const RuntimeConfig& runtimeConfig)
        {
            if (targetTriple.isOSDarwin())
            {
                clangArgs.push_back("-lc++");
                return;
            }
            if (targetTriple.isOSLinux())
            {
                clangArgs.push_back("-lstdc++");
                if (needsDlfcn(runtimeConfig))
                {
                    clangArgs.push_back("-ldl");
                }
                return;
            }
            if (targetTriple.isWindowsGNUEnvironment())
            {
                clangArgs.push_back("-lstdc++");
                clangArgs.push_back("-ldbghelp");
            }
        }

        template <typename T> std::unique_ptr<clang::driver::Compilation> takeCompilation(T&& comp)
        {
            if constexpr (std::is_pointer_v<std::remove_reference_t<T>>)
            {
                return std::unique_ptr<clang::driver::Compilation>(comp);
            }
            else
            {
                return std::move(comp);
            }
        }

        struct CompileContext
        {
            OutputMode mode;
            bool instrument;
            RuntimeConfig runtimeConfig;
            std::vector<std::string> input_args;
            std::vector<std::string> filtered_args;
            std::vector<const char*> clang_args;
            std::string clang_path;
            std::string clang_resource_dir;
            std::string clang_sysroot;
            RuntimeArchives runtime_archives;
            // The directory of -working-directory, absolute; empty without the option.
            std::string working_directory;
            // The file system of this compilation alone: its working directory is the
            // process's when the compilation starts, then -working-directory's once the
            // driver reads it, while the process's stays where it is. Compilations from
            // several threads thus each have a working directory of their own.
            llvm::IntrusiveRefCntPtr<llvm::vfs::FileSystem> fs;
            // compileToModule's context, where code generation creates the module, which the
            // compilation then leaves in `module`; null for compile(), whose actions create
            // contexts of their own.
            llvm::LLVMContext* module_context = nullptr;
            std::unique_ptr<llvm::Module> module;
            // Options of the driver's diagnostics engine, which must outlive it.
            clang_compat::DiagnosticOptionsStorage driver_diagnostic_options;
            DiagsSaver dc;
            std::string driver_diagnostics;

            CompileContext(const std::vector<std::string>& args, OutputMode mode, bool instrument)
                : mode(mode), instrument(instrument), input_args(args),
                  fs(llvm::vfs::createPhysicalFileSystem())
            {
            }
        };

        // -fno-builtin-<name> for each C allocation function the allocation pass rewrites.
        const std::vector<std::string>& noBuiltinAllocationOptions()
        {
            static const std::vector<std::string> options = []
            {
                std::vector<std::string> result;
                for (const CAllocFunctionName& entry : cAllocFunctionNames())
                {
                    result.push_back("-fno-builtin-" + entry.name.str());
                }
                return result;
            }();
            return options;
        }

        class ArgBuilder
        {
          public:
            explicit ArgBuilder(CompileContext& ctx) : ctx_(ctx) {}

            CT_NODISCARD bool build(std::string& error)
            {
                extractRuntimeConfig(ctx_.input_args, ctx_.filtered_args, ctx_.runtimeConfig);
                normalizeEqualsArgs(ctx_.filtered_args);
                // Absolute, so that it names one directory to the driver and to the jobs it
                // gives the option to.
                ctx_.working_directory =
                    normalizeWorkingDirectoryArgs(ctx_.filtered_args, *ctx_.fs);
                // The driver writes the files of -MJ and -gen-cdb-fragment-path relative to the
                // process's working directory, which stays where it is, and looks there at
                // the path of -ftime-trace=, at the profiles and at the build session file.
                if (!ctx_.working_directory.empty())
                {
                    resolveDriverOutputPaths(ctx_.filtered_args, ctx_.working_directory);
                    resolveDriverInputPaths(ctx_.filtered_args, ctx_.working_directory);
                }
                if (ctx_.runtimeConfig.bounds_without_alloc)
                {
                    ctx_.dc.os << "warning: ct: bounds instrumentation requires alloc tracking; "
                                  "use --ct-alloc or disable bounds\n";
                    ctx_.dc.os.flush();
                }
                warnOptnoneConflict();
                stripToMemoryArgs();
                DriverConfig driverCfg;
                if (!resolveDriverConfig(ctx_.filtered_args, driverCfg, error))
                {
                    return false;
                }
                ctx_.clang_path = driverCfg.clang_path;
                ctx_.clang_resource_dir = driverCfg.resource_dir;
                ctx_.clang_sysroot = driverCfg.sysroot;
                const llvm::Triple targetTriple = effectiveTargetTriple(ctx_.filtered_args);

                ctx_.clang_args.clear();
                ctx_.clang_args.push_back(ctx_.clang_path.c_str());
                if (driverCfg.force_cxx_driver)
                {
                    ctx_.clang_args.push_back("--driver-mode=g++");
                }
                if (driverCfg.add_resource_dir)
                {
                    ctx_.clang_args.push_back("-resource-dir");
                    ctx_.clang_args.push_back(ctx_.clang_resource_dir.c_str());
                }
                if (driverCfg.add_sysroot)
                {
                    ctx_.clang_args.push_back("-isysroot");
                    ctx_.clang_args.push_back(ctx_.clang_sysroot.c_str());
                }
                for (const auto& arg : ctx_.filtered_args)
                {
                    ctx_.clang_args.push_back(arg.c_str());
                }

                if (ctx_.instrument)
                {
                    if (!requestsDebugInfo(ctx_.filtered_args))
                    {
                        ctx_.clang_args.push_back("-gline-tables-only");
                    }
                    // Clang must not treat the allocation functions as builtins, or it could
                    // remove or merge their calls before the passes run. Only they lose that
                    // status; keepTrackedAllocationCalls keeps the calls to operator new and
                    // delete, before the optimization (runCodegenWithModule).
                    for (const std::string& option : noBuiltinAllocationOptions())
                    {
                        ctx_.clang_args.push_back(option.c_str());
                    }
                    // Ensure position-independent code for Linux targets
                    // to avoid relocation errors with PIE-enabled distributions
                    if (targetTriple.isOSLinux())
                    {
                        if (!hasArg(ctx_.filtered_args, "-fPIE") &&
                            !hasArg(ctx_.filtered_args, "-fPIC"))
                        {
                            ctx_.clang_args.push_back("-fPIE");
                        }
                    }
                }

                if (ctx_.instrument && ctx_.mode == OutputMode::ToFile && linkRequested())
                {
                    if (!resolveRuntimeArchives(ctx_.runtime_archives, error))
                    {
                        return false;
                    }
                    // Ensure position-independent executable linking on Linux
                    if (targetTriple.isOSLinux())
                    {
                        if (!hasArg(ctx_.filtered_args, "-pie"))
                        {
                            ctx_.clang_args.push_back("-pie");
                        }
                    }
                    ctx_.clang_args.push_back("-x");
                    ctx_.clang_args.push_back("none");
                    ctx_.clang_args.push_back(ctx_.runtime_archives.runtime.c_str());
                    ctx_.clang_args.push_back(ctx_.runtime_archives.logger.c_str());
                    appendRuntimeLinkOptions(ctx_.clang_args, targetTriple, ctx_.runtimeConfig);
                }

                return true;
            }

          private:
            static void removeArg(std::vector<std::string>& args, llvm::StringRef opt)
            {
                args.erase(std::remove_if(args.begin(), args.end(),
                                          [&](const std::string& arg) { return arg == opt; }),
                           args.end());
            }

            static void removeXclangArg(std::vector<std::string>& args, llvm::StringRef opt)
            {
                std::vector<std::string> out;
                out.reserve(args.size());
                for (size_t i = 0; i < args.size(); ++i)
                {
                    const auto& arg = args[i];
                    if (arg == "-Xclang" && i + 1 < args.size() && args[i + 1] == opt)
                    {
                        ++i;
                        continue;
                    }
                    if (arg == opt)
                    {
                        continue;
                    }
                    out.push_back(arg);
                }
                args.swap(out);
            }

            CT_NODISCARD bool linkRequested(void) const
            {
                return !(hasArg(ctx_.filtered_args, "-c") || hasArg(ctx_.filtered_args, "-S") ||
                         hasArg(ctx_.filtered_args, "-E") ||
                         hasArg(ctx_.filtered_args, "-emit-llvm"));
            }

            void stripToMemoryArgs(void)
            {
                if (ctx_.mode != OutputMode::ToMemory)
                {
                    return;
                }
                removeArg(ctx_.filtered_args, "-c");
            }

            void warnOptnoneConflict(void)
            {
                if (!ctx_.runtimeConfig.optnone_enabled)
                {
                    return;
                }
                if (!hasArg(ctx_.filtered_args, "-disable-O0-optnone"))
                {
                    return;
                }
                ctx_.dc.os << "warning: ct: -disable-O0-optnone ignored because --ct-optnone is "
                              "enabled\n";
                ctx_.dc.os.flush();
                removeXclangArg(ctx_.filtered_args, "-disable-O0-optnone");
            }

            CompileContext& ctx_;
        };

        // Target registration mutates LLVM's global registry; two threads compiling their
        // first module concurrently used to race the plain-bool guard here and corrupt the
        // registry (workers then spun or hung). call_once serialises it.
        void initTargetsOnce(void)
        {
            static std::once_flag initialized;
            std::call_once(initialized,
                           []
                           {
                               LLVMInitializeAllTargetInfos();
                               LLVMInitializeAllTargets();
                               LLVMInitializeAllTargetMCs();
                               LLVMInitializeAllAsmParsers();
                               LLVMInitializeAllAsmPrinters();
                           });
        }

        // -ftime-trace for one -cc1 job, as cc1_main runs it: the profiler of this thread
        // records the job, and finish(), or the destructor, writes the trace whether the job
        // succeeded or not. A profiler already running on this thread is kept. Jobs run on a
        // thread of their own (runOnClangStack), so a host's profiler does not record them.
        class Cc1TimeTrace
        {
          public:
            Cc1TimeTrace(clang::CompilerInstance& ci, llvm::StringRef program)
                : ci_(ci), file_(clang_compat::timeTraceFile(ci.getFrontendOpts()))
            {
                if (file_.empty() || llvm::timeTraceProfilerEnabled())
                {
                    file_.clear();
                    return;
                }
                clang_compat::startTimeTrace(ci.getFrontendOpts(), program);
            }

            Cc1TimeTrace(const Cc1TimeTrace&) = delete;
            Cc1TimeTrace& operator=(const Cc1TimeTrace&) = delete;

            ~Cc1TimeTrace()
            {
                finish();
            }

            // Writes the trace and stops the profiler. As with clang, a trace that cannot be
            // written is reported without failing the job.
            void finish(void)
            {
                if (file_.empty())
                    return;
                std::error_code ec;
                llvm::raw_fd_ostream out(file_, ec, llvm::sys::fs::OF_TextWithCRLF);
                if (ec)
                    ci_.getDiagnostics().Report(clang::diag::err_fe_unable_to_open_output)
                        << file_ << ec.message();
                else
                    llvm::timeTraceProfilerWrite(out);
                llvm::timeTraceProfilerCleanup();
                file_.clear();
            }

          private:
            clang::CompilerInstance& ci_;
            std::string file_;
        };

#ifndef _WIN32
        // LLVM installs its signal handlers once per process, and an alternate signal stack of
        // its own on the thread that installs them: a job's thread, when its job is the first to
        // write a file. That thread ends with the alternate stack it started with, since the
        // sanitizers release the one of an ending thread as theirs, and abort on LLVM's.
        class AlternateSignalStackScope
        {
          public:
            AlternateSignalStackScope()
            {
                (void)sigaltstack(nullptr, &saved_);
            }

            AlternateSignalStackScope(const AlternateSignalStackScope&) = delete;
            AlternateSignalStackScope& operator=(const AlternateSignalStackScope&) = delete;

            ~AlternateSignalStackScope()
            {
                stack_t current{};
                if (sigaltstack(nullptr, &current) != 0 || current.ss_sp == saved_.ss_sp)
                    return;
                // Darwin wants a size of at least MINSIGSTKSZ, even to disable the stack.
                if (saved_.ss_flags & SS_DISABLE)
                    saved_.ss_size = MINSIGSTKSZ;
                (void)sigaltstack(&saved_, nullptr);
            }

          private:
            stack_t saved_{};
        };
#endif

        // Runs a -cc1 job on a thread with the stack Clang expects, clang::DesiredStackSize
        // (#204): the host's thread may have far less, 512 KiB for a secondary thread on macOS,
        // which deep template instantiation overflows. Clang moves deeper recursion to a fresh
        // stack once this one runs low (clang::runWithSufficientStackSpace), measured from the
        // bottom noted here. Returns false only when the host enabled crash recovery and a
        // crash in the job was recovered.
        CT_NODISCARD bool runOnClangStack(llvm::function_ref<void()> job)
        {
            bool completed = false;
            llvm::CrashRecoveryContext thread;
            const bool ran = thread.RunSafelyOnThread(
                [&]
                {
                    clang::noteBottomOfStack();
#ifndef _WIN32
                    AlternateSignalStackScope signalStack;
#endif
                    // The job runs in a context of its own, the innermost, which recovers its
                    // crashes: RunSafely then returns, and the scope above still restores the
                    // alternate stack, which a crash recovered by RunSafelyOnThread skips.
                    llvm::CrashRecoveryContext context;
                    completed = context.RunSafely(job);
                },
                static_cast<unsigned>(clang::DesiredStackSize));
            return ran && completed;
        }

        // The compilation whose driver is executing its jobs on this thread, for runCc1:
        // Driver::CC1Main takes a plain function before LLVM 17, so it cannot carry it.
        thread_local CompileContext* executingContext = nullptr;

        // The driver's in-process -cc1 entry point, as clang's own cc1_main: the frontend
        // runs in this process with every action clang supports. Its diagnostics are the text
        // clang prints, source excerpts and "N warnings generated" included, written into the
        // compilation's result instead of stderr. argv holds the executable, "-cc1", then the
        // job's arguments.
        int runCc1OnThisThread(CompileContext& ctx, llvm::SmallVectorImpl<const char*>& argv)
        {
            initTargetsOnce();
            auto ci = std::make_unique<clang::CompilerInstance>();

            // Argument errors are buffered until the invocation's diagnostic options, such as
            // colors or the output format, are known.
            auto* parseBuffer = new clang::TextDiagnosticBuffer;
            clang_compat::DiagnosticOptionsStorage parseOptions;
            clang::DiagnosticsEngine parseDiags(new clang::DiagnosticIDs, parseOptions.get(),
                                                parseBuffer);
            const bool parsed = clang::CompilerInvocation::CreateFromArgs(
                ci->getInvocation(), llvm::ArrayRef<const char*>(argv).drop_front(2), parseDiags,
                argv[0]);

            std::string text;
            llvm::raw_string_ostream stream(text);
            auto* printer =
                new clang::TextDiagnosticPrinter(stream, clang_compat::diagnosticOptions(*ci));
#if LLVM_VERSION_MAJOR >= 22
            // As cc1_main: the invocation's file system, its overlays included, which the
            // frontend action otherwise creates itself from LLVM 22 on.
            ci->createVirtualFileSystem(ctx.fs, parseBuffer);
#endif
            clang_compat::createDiagnostics(*ci, ctx.fs, printer, /*shouldOwnClient=*/true);
            ci->setVerboseOutputStream(stream);
            parseBuffer->FlushDiagnostics(ci->getDiagnostics());

            // The driver passes -disable-free for a short-lived clang process; the host of
            // this library may compile again, so everything is released.
            ci->getFrontendOpts().DisableFree = false;
            ci->getCodeGenOpts().DisableFree = false;
            bool succeeded = false;
            if (parsed)
            {
#if LLVM_VERSION_MAJOR < 22
                // The compilation's file system, with the invocation's overlays, as LLVM 22
                // sets it above: the job reads some files through it rather than through its
                // file manager, such as a sanitizer's ignore list, and a relative path then
                // names a file of the compilation's working directory.
                ci->createFileManager(clang::createVFSFromCompilerInvocation(
                    ci->getInvocation(), ci->getDiagnostics(), ctx.fs));
#endif
                Cc1TimeTrace trace(*ci, argv[0]);
                succeeded = clang::ExecuteCompilerInvocation(ci.get());
            }

            stream.flush();
            ctx.dc.os << text;
            ctx.dc.os.flush();
            return succeeded ? 0 : 1;
        }

        int runCc1(llvm::SmallVectorImpl<const char*>& argv)
        {
            // Read on the driver's thread, which the job does not run on.
            CompileContext& ctx = *executingContext;
            int status = 1;
            if (!runOnClangStack([&] { status = runCc1OnThisThread(ctx, argv); }))
                return 1;
            return status;
        }

        // The driver removes the files of a job that fails by the names it keeps for them,
        // apart from the job's arguments, and through the process's file system: a relative
        // name would be a file of the process's working directory.
        void resolveCleanupPaths(clang::driver::Compilation& comp, llvm::StringRef directory)
        {
            const auto resolved = [&](const char* name)
            { return comp.getArgs().MakeArgString(resolveInDirectory(name, directory)); };
            // Copies: adding a file writes the map it is read from.
            const clang::driver::ArgStringMap results = comp.getResultFiles();
            for (const auto& [action, name] : results)
                comp.addResultFile(resolved(name), action);
            const clang::driver::ArgStringMap failureResults = comp.getFailureResultFiles();
            for (const auto& [action, name] : failureResults)
                comp.addFailureResultFile(resolved(name), action);
        }

        class DriverSession
        {
          public:
            DriverSession(CompileContext& ctx, clang::DiagnosticsEngine& diags)
                : ctx_(ctx), diags_(diags),
                  driver_(std::make_unique<clang::driver::Driver>(ctx_.clang_path, kTargetTriple,
                                                                  diags_, "cc", ctx_.fs))
            {
                driver_->setCheckInputsExist(false);
                driver_->CC1Main = runCc1;
            }

            CT_NODISCARD std::unique_ptr<clang::driver::Compilation>
            buildCompilation(std::string& error)
            {
                auto comp = driver_->BuildCompilation(ctx_.clang_args);
                auto ownedComp = takeCompilation(std::move(comp));
                if (ownedComp)
                {
                    // Every -cc1 job runs in this process, including when the compilation
                    // has several jobs, where clang itself falls back to subprocesses: a
                    // clang executable must not be needed to compile. -cc1as jobs, which
                    // assemble .s sources, have no library entry point and stay subprocesses,
                    // and -fno-integrated-cc1 keeps every job out of process, as with clang.
                    const bool integrated =
                        ownedComp->getArgs().hasFlag(clang_compat::options::OPT_fintegrated_cc1,
                                                     clang_compat::options::OPT_fno_integrated_cc1,
                                                     /*Default=*/true);
                    for (clang::driver::Command& job : ownedComp->getJobs())
                    {
                        job.InProcess = integrated && isCc1Command(job.getArguments());
                        // clang moves the whole process to -working-directory, so the files
                        // its jobs write land there; here the process stays, and the paths
                        // of the files a -cc1 job writes are resolved beforehand.
                        if (!ctx_.working_directory.empty() && isCc1Command(job.getArguments()))
                        {
                            const llvm::opt::DerivedArgList& owner = ownedComp->getArgs();
                            job.replaceArguments(
                                resolveCc1OutputPaths(job.getArguments(), ctx_.working_directory,
                                                      [&](llvm::StringRef argument)
                                                      { return owner.MakeArgString(argument); }));
                        }
                    }
                    if (!ctx_.working_directory.empty())
                        resolveCleanupPaths(*ownedComp, ctx_.working_directory);
                }
                else
                {
                    error = ctx_.dc.message.empty() ? "failed to build compilation"
                                                    : std::move(ctx_.dc.message);
                }
                return ownedComp;
            }

            clang::driver::Driver& driver()
            {
                return *driver_;
            }

          private:
            CompileContext& ctx_;
            clang::DiagnosticsEngine& diags_;
            std::unique_ptr<clang::driver::Driver> driver_;
        };

        struct JobPlan
        {
            llvm::SmallVector<const clang::driver::Command*, 4> cc1Jobs;
            llvm::SmallVector<const clang::driver::Command*, 4> otherJobs;
        };

        CT_NODISCARD JobPlan buildJobPlan(const clang::driver::Compilation& comp)
        {
            JobPlan plan;

            for (const auto& job : comp.getJobs())
            {
                const auto& jobArgs = job.getArguments();

                if (isCc1Command(jobArgs))
                    plan.cc1Jobs.push_back(&job);
                else
                    plan.otherJobs.push_back(&job);
            }
            return plan;
        }

        class Cc1Runner
        {
          public:
            Cc1Runner(CompileContext& ctx, clang::DiagnosticsEngine& driverDiags)
                : ctx_(ctx), driverDiags_(driverDiags)
            {
                initTargetsOnce();
            }

            CT_NODISCARD bool runInstrumented(const clang::driver::Command& job, std::string& error)
            {
                bool succeeded = false;
                if (!runOnClangStack([&] { succeeded = runInstrumentedOnThisThread(job, error); }))
                    error = "compilation crashed";
                return succeeded;
            }

            CompileResult runSingle(const clang::driver::Command& job,
                                    bool includeDriverDiags = true)
            {
                CompileResult result;
                if (!runOnClangStack([&]
                                     { result = runSingleOnThisThread(job, includeDriverDiags); }))
                    return {false, "compilation crashed", {}};
                return result;
            }

            // compileToModule's job: the module stays in ctx_.module.
            CompileResult runToModule(const clang::driver::Command& job)
            {
                CompileResult result;
                // On this frame, which the job leaves standing whatever happens to it, a
                // crash that the host recovers included.
                ModuleContextScope scope(*ctx_.module_context);
                if (!runOnClangStack([&] { result = runToModuleOnThisThread(job, scope); }))
                {
                    ctx_.module.reset();
                    return {false, "compilation crashed", {}};
                }
                return result;
            }

          private:
            // What a job changes in compileToModule's context, which the host keeps: whether
            // value names are discarded, which would apply to the modules the host reads into
            // it later, the diagnostic handler, and the optimization record of
            // -fsave-optimization-record, whose file is closed once the job ends.
            //
            // Clang's backend replaces the handler with one that refers to the compilation,
            // and returns without putting the previous one back when it cannot set up the
            // optimization record or link a module in. The host's is set aside for the job,
            // which runs with the handler a context of its own would have.
            class ModuleContextScope
            {
              public:
                explicit ModuleContextScope(llvm::LLVMContext& context)
                    : context_(context), discardValueNames_(context.shouldDiscardValueNames()),
                      diagnosticHandler_(context.getDiagnosticHandler())
                {
                    context_.setDiagnosticHandler(std::make_unique<llvm::DiagnosticHandler>());
                }

                ModuleContextScope(const ModuleContextScope&) = delete;
                ModuleContextScope& operator=(const ModuleContextScope&) = delete;

                // The job's frontend action sets up an optimization record on the context.
                void expectOptimizationRecord()
                {
                    optimizationRecord_ = true;
                }

                ~ModuleContextScope()
                {
#if LLVM_VERSION_MAJOR < 17
                    // LLVM 16 cannot destroy a value with a name in a context that discards
                    // names: Value::setName("") then leaves the name of a function's argument
                    // in the function's symbol table, which frees it a second time. A context
                    // that discards names keeps them, once a compilation gave its module some.
                    if (!discardValueNames_ || context_.shouldDiscardValueNames())
#endif
                        context_.setDiscardValueNames(discardValueNames_);
                    if (optimizationRecord_)
                        clang_compat::releaseFrontendOptimizationRecord(context_);
                    context_.setDiagnosticHandler(std::move(diagnosticHandler_));
                }

              private:
                llvm::LLVMContext& context_;
                bool discardValueNames_;
                std::unique_ptr<llvm::DiagnosticHandler> diagnosticHandler_;
                bool optimizationRecord_ = false;
            };

            CompileResult runToModuleOnThisThread(const clang::driver::Command& job,
                                                  ModuleContextScope& scope)
            {
                auto ci = makeCompilerInstance(job.getArguments());
                if (!ci)
                    return {false, "failed to create compiler instance", {}};
                switch (ci->getFrontendOpts().ProgramAction)
                {
                case clang::frontend::EmitLLVM:
                case clang::frontend::EmitBC:
                    break;
                default:
                    return {false,
                            mergeDiagnostics(ctx_.driver_diagnostics,
                                             "a module needs an LLVM IR compilation: pass -S "
                                             "-emit-llvm or -c -emit-llvm"),
                            {}};
                }
                Cc1TimeTrace trace(*ci, job.getExecutable());

                std::string error;
                auto keepModule = [&](std::unique_ptr<llvm::Module> module) -> bool
                {
                    if (ctx_.instrument && !instrument(*module, error))
                        return false;
                    ctx_.module = std::move(module);
                    return true;
                };
                if (!ci->getCodeGenOpts().OptRecordFile.empty())
                    scope.expectOptimizationRecord();
                const bool ok =
                    ctx_.runtimeConfig.optnone_enabled
                        ? runCodegenWithModule<frontend::OptNoneAction<InstrumentedCodegenAction>>(
                              *ci, keepModule, error)
                        : runCodegenWithModule<InstrumentedCodegenAction>(*ci, keepModule, error);
                if (!ok)
                {
                    ctx_.module.reset();
                    return {false, mergeDiagnostics(ctx_.driver_diagnostics, error), {}};
                }
                // Before the diagnostics are collected: writing the trace may report one.
                trace.finish();
                return {true, mergeDiagnostics(ctx_.driver_diagnostics, ctx_.dc.message), {}};
            }

            CT_NODISCARD bool runInstrumentedOnThisThread(const clang::driver::Command& job,
                                                          std::string& error)
            {
                const llvm::opt::ArgStringList& ccArgs = job.getArguments();
                auto ci = makeCompilerInstance(ccArgs);
                if (!ci)
                {
                    error = "failed to create compiler instance";
                    return false;
                }

                auto actionKind = ci->getFrontendOpts().ProgramAction;
                switch (actionKind)
                {
                case clang::frontend::EmitObj:
                case clang::frontend::EmitLLVM:
                case clang::frontend::EmitBC:
                    break;
                default:
                    error = "instrumentation only supports object or LLVM IR/bitcode output";
                    return false;
                }
                Cc1TimeTrace trace(*ci, job.getExecutable());

                auto handleModule = [&](std::unique_ptr<llvm::Module> module) -> bool
                {
                    if (!instrument(*module, error))
                        return false;

                    const char* outputPath = findArgValue(ccArgs, "-o");
                    if (!outputPath)
                    {
                        error = "unable to determine output file";
                        return false;
                    }
                    switch (actionKind)
                    {
                    case clang::frontend::EmitObj:
                        return emit::emitToFile(*module, *ci, emit::OutputKind::Object, outputPath,
                                                error);
                    case clang::frontend::EmitLLVM:
                        return emit::emitToFile(*module, *ci, emit::OutputKind::IR, outputPath,
                                                error);
                    case clang::frontend::EmitBC:
                        return emit::emitToFile(*module, *ci, emit::OutputKind::Bitcode, outputPath,
                                                error);
                    default:
                        error = "instrumentation only supports object or LLVM IR/bitcode output";
                        return false;
                    }
                };

                if (ctx_.runtimeConfig.optnone_enabled)
                {
                    return runCodegenWithModule<frontend::OptNoneAction<InstrumentedCodegenAction>>(
                        *ci, handleModule, error);
                }
                return runCodegenWithModule<InstrumentedCodegenAction>(*ci, handleModule, error);
            }

            CompileResult runSingleOnThisThread(const clang::driver::Command& job,
                                                bool includeDriverDiags)
            {
                CompileResult result;
                result.success = false;
                result.diagnostics = {};
                result.llvmIR = {};

                auto fail = [&](const char* fallback) -> CompileResult
                {
                    result.success = false;
                    std::string diag =
                        ctx_.dc.message.empty() ? fallback : std::move(ctx_.dc.message);
                    result.diagnostics = includeDriverDiags
                                             ? mergeDiagnostics(ctx_.driver_diagnostics, diag)
                                             : std::move(diag);
                    return result;
                };

                const llvm::opt::ArgStringList& ccArgs = job.getArguments();
                auto ci = makeCompilerInstance(ccArgs);
                if (!ci)
                {
                    result.diagnostics = "failed to create compiler instance";
                    return result;
                }

                if (ctx_.mode == OutputMode::ToMemoryBitcode &&
                    ci->getFrontendOpts().ProgramAction != clang::frontend::EmitBC)
                {
                    result.diagnostics =
                        "in-memory bitcode needs a bitcode compilation: pass -emit-llvm -c";
                    return result;
                }
                Cc1TimeTrace trace(*ci, job.getExecutable());

                switch (ci->getFrontendOpts().ProgramAction)
                {
                case clang::frontend::EmitObj:
                {
                    if (!runFrontendAction<clang::EmitObjAction>(*ci))
                        return fail("compilation failed");
                    break;
                }
                case clang::frontend::EmitAssembly:
                {
                    if (!runFrontendAction<clang::EmitAssemblyAction>(*ci))
                        return fail("compilation failed");
                    break;
                }
                case clang::frontend::EmitBC:
                {
                    if (ctx_.mode == OutputMode::ToMemoryBitcode)
                    {
                        std::string actionError;
                        if (emitBitcodeToMemory(*ci, result.llvmBitcode, actionError))
                            break;
                        if (actionError.empty())
                            return fail("compilation failed");
                        result.diagnostics =
                            includeDriverDiags
                                ? mergeDiagnostics(ctx_.driver_diagnostics, std::move(actionError))
                                : std::move(actionError);
                        return result;
                    }
                    if (!runFrontendAction<clang::EmitBCAction>(*ci))
                        return fail("compilation failed");
                    break;
                }
                case clang::frontend::EmitLLVM:
                {
                    if (ctx_.mode == OutputMode::ToFile)
                    {
                        if (!runFrontendAction<clang::EmitLLVMAction>(*ci))
                            return fail("compilation failed");
                    }
                    if (ctx_.mode == OutputMode::ToMemory)
                    {
                        std::string actionError;
                        auto handleModule = [&](std::unique_ptr<llvm::Module> module) -> bool
                        {
                            if (ctx_.instrument && !instrument(*module, actionError))
                                return false;
                            llvm::SmallString<0> llvmIR;
                            if (!emit::emitToBuffer(*module, *ci, emit::OutputKind::IR, llvmIR,
                                                    actionError))
                                return false;
                            result.llvmIR.assign(llvmIR.begin(), llvmIR.end());
                            return true;
                        };

                        bool ok = false;
                        if (ctx_.runtimeConfig.optnone_enabled)
                        {
                            ok = runCodegenWithModule<
                                frontend::OptNoneAction<InstrumentedCodegenAction>>(
                                *ci, handleModule, actionError);
                        }
                        else
                        {
                            ok = runCodegenWithModule<InstrumentedCodegenAction>(*ci, handleModule,
                                                                                 actionError);
                        }
                        if (!ok)
                        {
                            result.success = false;
                            if (includeDriverDiags)
                            {
                                result.diagnostics = mergeDiagnostics(ctx_.driver_diagnostics,
                                                                      std::move(actionError));
                            }
                            else
                            {
                                result.diagnostics = std::move(actionError);
                            }
                            return result;
                        }
                    }
                    break;
                }
                case clang::frontend::PrintPreprocessedInput:
                {
                    if (!runFrontendAction<clang::PrintPreprocessedAction>(*ci))
                        return fail("preprocessing failed");
                    break;
                }
                case clang::frontend::RunPreprocessorOnly:
                {
                    if (!runFrontendAction<clang::PreprocessOnlyAction>(*ci))
                        return fail("preprocessing failed");
                    break;
                }
                case clang::frontend::ParseSyntaxOnly:
                {
                    if (!runFrontendAction<clang::SyntaxOnlyAction>(*ci))
                        return fail("parsing failed");
                    break;
                }
                default:
                    result.success = false;
                    result.diagnostics = "Unhandled action";
                    return result;
                }

                // Before the diagnostics are collected: writing the trace may report one.
                trace.finish();
                result.success = true;
                if (includeDriverDiags)
                {
                    result.diagnostics = mergeDiagnostics(ctx_.driver_diagnostics, ctx_.dc.message);
                }
                else
                {
                    result.diagnostics = std::move(ctx_.dc.message);
                }
                return result;
            }

            void resetDiagnostics(void)
            {
                ctx_.dc.message.clear();
                ctx_.dc.os.flush();
            }

            // Runs the enabled instrumentation passes, then verifies the module: invalid IR
            // must fail the compilation rather than reach code generation or the output.
            CT_NODISCARD bool instrument(llvm::Module& module, std::string& error)
            {
                llvm::TimeTraceScope scope("CoreTraceInstrumentation");
                const RuntimeConfig& config = ctx_.runtimeConfig;
                if (config.trace_enabled)
                    instrumentModule(module);
                if (config.alloc_enabled)
                    wrapAllocCalls(module);
                if (config.bounds_enabled)
                    instrumentMemoryAccesses(module);
                if (config.vtable_enabled || config.vcall_trace_enabled)
                    instrumentVirtualCalls(module, config.vcall_trace_enabled,
                                           config.vtable_enabled);
                emitRuntimeConfigGlobals(module, config);

                std::string problems;
                llvm::raw_string_ostream stream(problems);
                if (llvm::verifyModule(module, &stream))
                {
                    error = "error: ct: instrumentation produced invalid LLVM IR, which is a "
                            "CoreTrace bug:\n" +
                            stream.str();
                    return false;
                }
                return true;
            }

            template <typename Action, typename Handler>
            CT_NODISCARD bool runCodegenWithModule(clang::CompilerInstance& ci, Handler&& handler,
                                                   std::string& error)
            {
                // Instrumented, the module goes through explicit steps, the same on every
                // LLVM version: Clang's frontend (`action`), keepTrackedAllocationCalls,
                // Clang's optimization pipeline, then `handler`, which instruments the
                // module and has Clang's backend write it without optimizing it again.
                // Plain, the action optimizes the module, as Clang does.
                clang::CodeGenOptions& options = ci.getCodeGenOpts();
                const clang::CodeGenOptions requested = options;
                // LocatingCodegenAction reads the declarations once the module is generated:
                // -clear-ast-before-backend would have freed them by then.
                options.ClearASTBeforeBackend = false;
                if (ctx_.instrument)
                {
                    options.DisableLLVMPasses = true;
                    // Written by compilerlib from the optimization to the output.
                    options.OptRecordFile.clear();
                }

                // compileToModule's context, or one of the action's own.
                Action action(ctx_.module_context);
                resetDiagnostics();
                if (!ci.ExecuteAction(action))
                {
                    error = std::move(ctx_.dc.message);
                    return false;
                }
                std::unique_ptr<llvm::Module> module = action.takeModule();
                if (!module)
                {
                    error = "failed to generate LLVM module";
                    return false;
                }

                // Steps 3 to 5 report through Clang's diagnostics, as the action does.
                emit::BackendDiagnostics diagnostics(module->getContext(), ci.getDiagnostics(),
                                                     ci.getSourceManager(), ci.getLangOpts(),
                                                     requested, action.takeFunctionLocations());
                emit::OptimizationRecord record;
                if (ctx_.instrument)
                {
                    if (!record.open(module->getContext(), requested, error))
                        return false;
                    keepTrackedAllocationCalls(*module);
                    if (!emit::optimizeModule(*module, ci, requested, error))
                    {
                        error = mergeDiagnostics(ctx_.dc.message, error);
                        resetDiagnostics();
                        return false;
                    }
                }
                if (handler(std::move(module)))
                {
                    record.keep();
                    return true;
                }
                // The frontend's diagnostics, its warnings included, precede the failure.
                error = mergeDiagnostics(ctx_.dc.message, error);
                resetDiagnostics();
                return false;
            }

            // The bitcode a bitcode compilation would write to its output file, held in memory
            // instead: the same action writes to a stream, so the bytes are the file's. With
            // instrumentation, the module is instrumented and written as runInstrumented writes
            // it. Nothing else is created in place of the output; other outputs the arguments
            // ask for, such as a dependency file, are written as usual.
            CT_NODISCARD bool emitBitcodeToMemory(clang::CompilerInstance& ci, std::string& bitcode,
                                                  std::string& error)
            {
                llvm::SmallString<0> buffer;
                if (ctx_.instrument)
                {
                    auto handleModule = [&](std::unique_ptr<llvm::Module> module) -> bool
                    {
                        return instrument(*module, error) &&
                               emit::emitToBuffer(*module, ci, emit::OutputKind::Bitcode, buffer,
                                                  error);
                    };
                    const bool ok = ctx_.runtimeConfig.optnone_enabled
                                        ? runCodegenWithModule<
                                              frontend::OptNoneAction<InstrumentedCodegenAction>>(
                                              ci, handleModule, error)
                                        : runCodegenWithModule<InstrumentedCodegenAction>(
                                              ci, handleModule, error);
                    if (!ok)
                        return false;
                }
                else
                {
                    ci.setOutputStream(std::make_unique<llvm::raw_svector_ostream>(buffer));
                    if (!runFrontendAction<clang::EmitBCAction>(ci))
                        return false;
                }
                bitcode.assign(buffer.begin(), buffer.end());
                return true;
            }

            template <typename Action>
            CT_NODISCARD bool runFrontendAction(clang::CompilerInstance& ci)
            {
                if (ctx_.runtimeConfig.optnone_enabled)
                {
                    frontend::OptNoneAction<Action> action;
                    resetDiagnostics();
                    return ci.ExecuteAction(action);
                }
                Action action;
                resetDiagnostics();
                return ci.ExecuteAction(action);
            }

            CT_NODISCARD std::unique_ptr<clang::CompilerInstance>
            makeCompilerInstance(const llvm::opt::ArgStringList& ccArgs)
            {
                auto invoc = std::make_shared<clang::CompilerInvocation>();
                clang::CompilerInvocation::CreateFromArgs(*invoc, ccArgs, driverDiags_);

                auto ci = clang_compat::makeCompilerInstance(std::move(invoc));
                // As runCc1: the text clang prints, with the invocation's diagnostic options,
                // source excerpts included, written into the compilation's diagnostics.
                auto* printer = new clang::TextDiagnosticPrinter(
                    ctx_.dc.os, clang_compat::diagnosticOptions(*ci));
                clang_compat::createDiagnostics(*ci, ctx_.fs, printer, /*shouldOwnClient=*/true);
                ci->setVerboseOutputStream(ctx_.dc.os);
                clang_compat::createFileAndSourceManagers(*ci, ctx_.fs);
                ci->getCodeGenOpts().DisableFree = false;
                ci->getFrontendOpts().DisableFree = false;

                return ci;
            }

            CompileContext& ctx_;
            clang::DiagnosticsEngine& driverDiags_;
        };

        class Linker
        {
          public:
            explicit Linker(bool verbose) : verbose_(verbose) {}

            CT_NODISCARD bool run(const llvm::SmallVector<const clang::driver::Command*, 4>& jobs,
                                  std::string& error) const
            {
                for (const auto* job : jobs)
                {
                    // The driver prints every job it executes under -v; jobs run from
                    // here bypass the driver, so print them the same way.
                    if (verbose_)
                    {
                        job->Print(llvm::errs(), "\n", /*Quote=*/true);
                    }
                    std::string errMsg;
                    bool execFailed = false;
                    int rc = job->Execute({}, &errMsg, &execFailed);

                    if (execFailed || rc != 0)
                    {
                        if (errMsg.empty())
                            errMsg = "link job failed";
                        error = std::move(errMsg);
                        return false;
                    }
                }
                return true;
            }

          private:
            bool verbose_;
        };

        CT_NODISCARD llvm::IntrusiveRefCntPtr<clang::DiagnosticsEngine>
        createDriverDiagnostics(CompileContext& ctx)
        {
            return clang_compat::createDiagnostics(*ctx.fs, ctx.driver_diagnostic_options, &ctx.dc,
                                                   /*shouldOwnClient=*/false);
        }

        // Jobs on this path run as subprocesses, so their stderr is redirected to one
        // temporary file per job and folded into CompileResult::diagnostics, matching
        // what the in-process cc1 path reports.
        class JobStderrCapture
        {
          public:
            explicit JobStderrCapture(clang::driver::Compilation& comp)
            {
                for (auto& job : comp.getJobs())
                {
                    llvm::SmallString<128> path;
                    if (llvm::sys::fs::createTemporaryFile("ct_job_stderr", "txt", path))
                    {
                        continue;
                    }
                    paths_.emplace_back(path.str().str());
                    job.setRedirectFiles({std::nullopt, std::nullopt, paths_.back()});
                }
            }

            ~JobStderrCapture()
            {
                for (const auto& path : paths_)
                {
                    llvm::sys::fs::remove(path);
                }
            }

            JobStderrCapture(const JobStderrCapture&) = delete;
            JobStderrCapture& operator=(const JobStderrCapture&) = delete;

            CT_NODISCARD std::string collect() const
            {
                std::string out;
                for (const auto& path : paths_)
                {
                    auto buffer = llvm::MemoryBuffer::getFile(path);
                    if (buffer)
                    {
                        out += (*buffer)->getBuffer();
                    }
                }
                return out;
            }

          private:
            std::vector<std::string> paths_;
        };

        CT_NODISCARD CompileResult runNonInstrumentedCompilation(CompileContext& ctx,
                                                                 DriverSession& driver,
                                                                 clang::driver::Compilation& comp)
        {
            JobStderrCapture capture(comp);
            llvm::SmallVector<std::pair<int, const clang::driver::Command*>, 4> failingCommands;
            CompileContext* const previousContext = executingContext;
            executingContext = &ctx;
            // ExecuteCompilation only returns non-zero for crashes and internal errors;
            // an ordinary failing job is reported through failingCommands, exactly as
            // clang's own driver checks it.
            int rc = driver.driver().ExecuteCompilation(comp, failingCommands);
            executingContext = previousContext;

            CompileResult result;
            result.success = (rc == 0) && failingCommands.empty();
            result.diagnostics = mergeDiagnostics(ctx.dc.message, capture.collect());
            ctx.dc.message.clear();
            result.llvmIR = {};
            if (!result.success && result.diagnostics.empty())
            {
                result.diagnostics = "compilation failed";
            }
            return result;
        }

        // Whether every job of `comp` runs in this process: the -cc1 jobs, unless the driver
        // executes them with -fno-integrated-cc1, and none of the others, which run clang's
        // tools, such as the linker or the assembler, as programs of their own.
        CT_NODISCARD bool allJobsRunInProcess(const clang::driver::Compilation& comp,
                                              bool driverExecutes)
        {
            for (const clang::driver::Command& job : comp.getJobs())
            {
                const bool inProcess =
                    driverExecutes ? job.InProcess : isCc1Command(job.getArguments());
                if (!inProcess)
                    return false;
            }
            return true;
        }

        CT_NODISCARD bool validateJobPlan(const JobPlan& plan, OutputMode mode, std::string& error)
        {
            if (mode == OutputMode::ToMemory || mode == OutputMode::ToMemoryBitcode)
            {
                if (plan.cc1Jobs.size() != 1 || !plan.otherJobs.empty())
                {
                    error = "in-memory output only supports a single compilation job";
                    return false;
                }
                return true;
            }
            if (plan.cc1Jobs.empty())
            {
                if (mode == OutputMode::ToFile && !plan.otherJobs.empty())
                    return true;
                error = "no cc1 job found";
                return false;
            }
            return true;
        }

        // Like clang, a failed compilation leaves no output behind: neither a partial file
        // nor an earlier one that would look up to date. Only a regular file is removed,
        // never stdout or a device such as /dev/null.
        void removeFailedOutput(const clang::driver::Command& job)
        {
            const char* output = findArgValue(job.getArguments(), "-o");
            if (output && llvm::sys::fs::is_regular_file(output))
                (void)llvm::sys::fs::remove(output);
        }

        CT_NODISCARD CompileResult runInstrumentedToFile(CompileContext& ctx, Cc1Runner& cc1,
                                                         const JobPlan& plan, std::string& error)
        {
            Linker linker(hasArg(ctx.filtered_args, "-v"));
            std::string cc1_diags;

            for (const auto* job : plan.cc1Jobs)
            {
                if (!cc1.runInstrumented(*job, error))
                {
                    removeFailedOutput(*job);
                    return {false,
                            mergeDiagnostics(ctx.driver_diagnostics,
                                             mergeDiagnostics(cc1_diags, error)),
                            {}};
                }
                appendDiagnostics(cc1_diags, ctx.dc.message);
                ctx.dc.message.clear();
                ctx.dc.os.flush();
            }

            if (!linker.run(plan.otherJobs, error))
                return {
                    false,
                    mergeDiagnostics(ctx.driver_diagnostics, mergeDiagnostics(cc1_diags, error)),
                    {}};

            return {true, mergeDiagnostics(ctx.driver_diagnostics, cc1_diags), {}};
        }

        CT_NODISCARD CompileResult runPlainToFile(CompileContext& ctx, Cc1Runner& cc1,
                                                  const JobPlan& plan, std::string& error)
        {
            Linker linker(hasArg(ctx.filtered_args, "-v"));
            std::string cc1_diags;

            for (const auto* job : plan.cc1Jobs)
            {
                CompileResult res = cc1.runSingle(*job, false);
                if (!res.success)
                    return {false,
                            mergeDiagnostics(ctx.driver_diagnostics,
                                             mergeDiagnostics(cc1_diags, res.diagnostics)),
                            {}};
                appendDiagnostics(cc1_diags, res.diagnostics);
            }

            if (!linker.run(plan.otherJobs, error))
                return {
                    false,
                    mergeDiagnostics(ctx.driver_diagnostics, mergeDiagnostics(cc1_diags, error)),
                    {}};

            return {true, mergeDiagnostics(ctx.driver_diagnostics, cc1_diags), {}};
        }

        // The compilation `ctx` describes, from its arguments to its result.
        CT_NODISCARD CompileResult runCompilation(CompileContext& ctx)
        {
            ArgBuilder argBuilder(ctx);
            std::string error;

            if (!argBuilder.build(error))
                return {false, std::move(error), {}};

            auto diags = createDriverDiagnostics(ctx);

            DriverSession driver(ctx, *diags);
            std::unique_ptr<clang::driver::Compilation> comp = driver.buildCompilation(error);
            if (!comp)
            {
                if (error.empty())
                    error = ctx.dc.message.empty() ? "failed to build compilation"
                                                   : std::move(ctx.dc.message);
                return {false, std::move(error), {}};
            }

            if (comp->getJobs().empty())
                return {false,
                        ctx.dc.message.empty() ? "no jobs to run" : std::move(ctx.dc.message),
                        {}};

            // Instrumented LTO is not supported (#163): the bitcode would be written without its
            // summary, and the link-time pipeline would optimize the instrumented code again,
            // which no test covers. The driver resolves -flto, -flto=<mode> and -fno-lto.
            if (ctx.instrument && clang_compat::usesLto(*comp))
                return {false,
                        "error: ct: --instrument does not support -flto: compile instrumented code "
                        "without link-time optimization",
                        {}};

            // Plain file output runs the jobs as clang's driver does; the other modes run the
            // -cc1 jobs here and the others, such as the link, as programs. -### prints the jobs
            // and -fdriver-only logs them, and neither runs any: clang's driver does that, in
            // Driver::ExecuteCompilation, whatever the mode (#270).
            const llvm::opt::DerivedArgList& compArgs = comp->getArgs();
            const bool runsNoJob = compArgs.hasArg(clang_compat::options::OPT__HASH_HASH_HASH) ||
                                   compArgs.hasArg(clang_compat::options::OPT_fdriver_only);
            const bool driverExecutes =
                runsNoJob || (!ctx.instrument && ctx.mode == OutputMode::ToFile &&
                              !ctx.runtimeConfig.optnone_enabled);

            // Where compilerlib runs the jobs, it checks them, and the driver's errors, before any
            // of them runs and before the process moves (#267): a refused compilation leaves the
            // process where it is.
            JobPlan plan;
            if (!driverExecutes)
            {
                plan = buildJobPlan(*comp);
                if (!validateJobPlan(plan, ctx.mode, error))
                    return {false, std::move(error), {}};

                // The driver reported an error as it built the compilation, such as a working
                // directory it could not move to. clang runs no job then, in
                // Driver::ExecuteCompilation, which compilerlib's runner stands in for (#264).
                if (diags->hasErrorOccurred())
                    return {false, std::move(ctx.dc.message), {}};
            }

            // A program, such as the linker or the assembler, starts in the working directory
            // of this process. With -working-directory, the process moves to that directory
            // before such jobs run, as clang does, and stays there: the compilation changes the
            // working directory of the whole process, so it must not run while another
            // compilation of the process does. It does not move with -### or -fdriver-only, nor
            // after an error of the driver's, as clang's driver then runs no job.
            if (!ctx.working_directory.empty() && !allJobsRunInProcess(*comp, driverExecutes) &&
                !diags->hasErrorOccurred() && !runsNoJob)
            {
                if (const std::error_code ec =
                        llvm::sys::fs::set_current_path(ctx.working_directory))
                    return {false,
                            "error: unable to set working directory: " + ctx.working_directory +
                                ": " + ec.message(),
                            {}};
            }

            if (driverExecutes)
                return runNonInstrumentedCompilation(ctx, driver, *comp);

            if (!ctx.dc.message.empty())
            {
                ctx.driver_diagnostics = std::move(ctx.dc.message);
                ctx.dc.message.clear();
                ctx.dc.os.flush();
            }

            Cc1Runner cc1(ctx, *diags);
            if (ctx.module_context)
                return cc1.runToModule(*plan.cc1Jobs.front());
            if (ctx.mode == OutputMode::ToMemory || ctx.mode == OutputMode::ToMemoryBitcode)
                return cc1.runSingle(*plan.cc1Jobs.front());

            if (plan.cc1Jobs.empty())
            {
                Linker linker(hasArg(ctx.filtered_args, "-v"));
                if (!linker.run(plan.otherJobs, error))
                    return {false, mergeDiagnostics(ctx.driver_diagnostics, error), {}};
                return {true, mergeDiagnostics(ctx.driver_diagnostics, {}), {}};
            }

            if (ctx.instrument)
                return runInstrumentedToFile(ctx, cc1, plan, error);
            return runPlainToFile(ctx, cc1, plan, error);
        }

    } // namespace

    CT_NODISCARD CompileResult compile(const std::vector<std::string>& input_args, OutputMode mode,
                                       bool instrument)
    {
        CompileContext ctx(input_args, mode, instrument);
        return runCompilation(ctx);
    }

    CT_NODISCARD ModuleResult compileToModule(const std::vector<std::string>& args,
                                              llvm::LLVMContext& context, bool instrument)
    {
        // The modes of in-memory output: a single -cc1 job, and -c kept, which a bitcode
        // compilation needs.
        CompileContext ctx(args, OutputMode::ToMemoryBitcode, instrument);
        ctx.module_context = &context;
        CompileResult result = runCompilation(ctx);
        ModuleResult moduleResult;
        moduleResult.success = result.success && ctx.module != nullptr;
        moduleResult.diagnostics = std::move(result.diagnostics);
        if (moduleResult.success)
            moduleResult.module = std::move(ctx.module);
        else if (result.success)
            // No job ran: -### printed the jobs, or -fdriver-only logged them (#270).
            moduleResult.diagnostics =
                mergeDiagnostics(moduleResult.diagnostics,
                                 "a module needs a job that runs: -### and -fdriver-only run none");
        return moduleResult;
    }

} // namespace compilerlib

namespace
{
    // Copies as much of text as fits into buffer (buffer_size > 0), always
    // NUL-terminating the result.
    void copyTruncated(char* buffer, int buffer_size, const std::string& text)
    {
        const size_t capacity = static_cast<size_t>(buffer_size) - 1;
        const size_t written = text.copy(buffer, capacity);
        buffer[written] = '\0';
    }
} // namespace

extern "C" int compile_c(int argc, const char** argv, char* output_buffer, int buffer_size)
{
    if (output_buffer == nullptr || buffer_size <= 0)
    {
        return 0;
    }
    if (argc < 0 || (argc > 0 && argv == nullptr))
    {
        copyTruncated(output_buffer, buffer_size, "compile_c: invalid argument vector");
        return 0;
    }

    std::vector<std::string> args;
    args.reserve(static_cast<size_t>(argc));
    compilerlib::OutputMode mode = compilerlib::OutputMode::ToFile;
    bool instrument = false;

    for (int i = 0; i < argc; ++i)
    {
        std::string arg = argv[i];
        if (arg == "--in-mem" || arg == "--in-memory")
        {
            mode = compilerlib::OutputMode::ToMemory;
        }
        else if (arg == "--instrument")
        {
            instrument = true;
        }
        else
        {
            args.emplace_back(std::move(arg));
        }
    }

    compilerlib::CompileResult result = compilerlib::compile(args, mode, instrument);

    copyTruncated(output_buffer, buffer_size, result.diagnostics);

    return result.success ? 1 : 0;
}
