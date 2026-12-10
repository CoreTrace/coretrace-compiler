// SPDX-License-Identifier: Apache-2.0
#include "compilerlib/compile_module.hpp"
#include "compilerlib/compiler.h"

#include <llvm/AsmParser/Parser.h>
#include <llvm/Config/llvm-config.h>
#include <llvm/IR/Attributes.h>
#include <llvm/IR/DiagnosticHandler.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Object/ObjectFile.h>
#include <llvm/Support/CrashRecoveryContext.h>
#include <llvm/Support/Error.h>
#include <llvm/Support/JSON.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/TimeProfiler.h>
#include <llvm/Support/raw_ostream.h>

#include <gtest/gtest.h>

#include <algorithm>
#include <cerrno>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <thread>
#include <tuple>
#include <vector>

#ifndef _WIN32
#include <sys/resource.h>
#endif

namespace
{
    namespace fs = std::filesystem;

    // Compiles in this process, as hosts of the compiler library do, with sources and
    // outputs in a directory of the test's own.
    class CompileTest : public ::testing::Test
    {
      protected:
        void SetUp() override
        {
            const ::testing::TestInfo* test =
                ::testing::UnitTest::GetInstance()->current_test_info();
            std::string name = std::string("ct_") + test->test_suite_name() + "." + test->name();
            std::replace(name.begin(), name.end(), '/', '_');
            dir_ = fs::path(::testing::TempDir()) / name;
            fs::remove_all(dir_);
            fs::create_directories(dir_);
        }

        void TearDown() override
        {
            std::error_code ignored;
            fs::remove_all(dir_, ignored);
        }

        std::string path(const char* name) const
        {
            return (dir_ / name).string();
        }

        std::string writeSource(const char* name, const char* text) const
        {
            fs::create_directories(fs::path(path(name)).parent_path());
            std::ofstream(path(name)) << text;
            return path(name);
        }

      private:
        fs::path dir_;
    };

    std::string readFile(const std::string& path)
    {
        std::ifstream in(path, std::ios::binary);
        return std::string(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
    }

    // A local array whose address escapes, so the bounds module registers it.
    constexpr const char* kEscapingArray = R"(void use(int* values);

int main(void)
{
    int values[4] = {0};
    use(values);
    return values[0];
}
)";

    // Module sets that run trace before bounds, the default one ("") included: trace's
    // entry call then comes before the allocas that bounds registers.
    class TraceWithBoundsTest : public CompileTest,
                                public ::testing::WithParamInterface<std::string>
    {
    };

    TEST_P(TraceWithBoundsTest, InstrumentedModuleIsValid)
    {
        std::vector<std::string> args = {"-S", "-emit-llvm",
                                         writeSource("escape.c", kEscapingArray)};
        if (!GetParam().empty())
            args.push_back("--ct-modules=" + GetParam());
        compilerlib::CompileResult result =
            compilerlib::compile(args, compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;

        llvm::LLVMContext context;
        llvm::SMDiagnostic parseError;
        std::unique_ptr<llvm::Module> module =
            llvm::parseAssemblyString(result.llvmIR, parseError, context);
        ASSERT_NE(module, nullptr) << parseError.getMessage().str();
        std::string problems;
        llvm::raw_string_ostream stream(problems);
        EXPECT_FALSE(llvm::verifyModule(*module, &stream)) << stream.str();
    }

    INSTANTIATE_TEST_SUITE_P(ModuleSets, TraceWithBoundsTest,
                             ::testing::Values("", "trace,bounds", "trace,alloc,bounds", "all"),
                             [](const ::testing::TestParamInfo<std::string>& info)
                             {
                                 std::string name = info.param.empty() ? "default" : info.param;
                                 std::replace(name.begin(), name.end(), ',', '_');
                                 return name;
                             });

    // With the default modules, code generation rejected this fixture's invalid IR on
    // macOS arm64.
    TEST_F(CompileTest, DefaultModulesCompileVtableFixture)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {"-c", CT_TEST_SOURCE_DIR "/ct_vtable_diag_fake.cpp", "-o", path("fake.o")},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        EXPECT_TRUE(result.success) << result.diagnostics;
    }

    // LLVM ends the process on a code-generation error that no diagnostic handler takes:
    // compile() must return the failure instead, with the frontend's diagnostics.
    TEST_F(CompileTest, CodeGenerationErrorFailsCompile)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-c", CT_TEST_SOURCE_DIR "/examples/fixtures/codegen_error.c",
                                  "-o", path("codegen_error.o")},
                                 compilerlib::OutputMode::ToFile, /*instrument=*/true);
        EXPECT_FALSE(result.success);
        EXPECT_NE(result.diagnostics.find("ct_not_an_instruction"), std::string::npos)
            << result.diagnostics;
        EXPECT_NE(result.diagnostics.find("frontend warning before a code-generation error"),
                  std::string::npos)
            << result.diagnostics;
    }

    // A heap allocation and a registered stack object, in a source under two directories.
    constexpr const char* kSites = R"(void* malloc(__SIZE_TYPE__ size);
void use(int* values);

int main(void)
{
    int values[4] = {0};
    use(values);
    return malloc(4) != 0;
}
)";

    // Sites keep the path the compiler was given, so that files with the same name in
    // different directories stay apart.
    TEST_F(CompileTest, SitesKeepTheSourcePath)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-g", "-S", "-emit-llvm", "--ct-modules=alloc,bounds",
                                  writeSource("sub/dir/sites.c", kSites)},
                                 compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        // The allocation's call, whose column CodeView, the debug format of Windows targets,
        // does not record, and the stack object's declaration.
        EXPECT_NE(result.llvmIR.find("sub/dir/sites.c:8"), std::string::npos) << result.llvmIR;
        EXPECT_NE(result.llvmIR.find("sub/dir/sites.c:6\\00"), std::string::npos) << result.llvmIR;
    }

    // -gcolumn-info only changes the debug information another option asks for: the line
    // tables an instrumented compilation adds by default stay, and the allocation's site
    // has its column, CodeView included (#189).
    TEST_F(CompileTest, ColumnInfoAloneKeepsSites)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-gcolumn-info", "-S", "-emit-llvm", "--ct-modules=alloc",
                                  writeSource("column/sites.c", kSites)},
                                 compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(result.llvmIR.find("column/sites.c:8:12\\00"), std::string::npos)
            << result.llvmIR;
    }

    // Functions that opt out of instrumentation, either way, and the ones beside them.
    constexpr const char* kNoInstrumentC =
        R"(__attribute__((no_instrument_function)) int quiet(int* values, int index)
{
    return values[index];
}

__attribute__((disable_sanitizer_instrumentation)) int quiet_too(int* values, int index)
{
    return values[index];
}

int loud(int* values, int index)
{
    return values[index];
}
)";

    constexpr const char* kNoInstrumentCxx = R"(struct Holder
{
    __attribute__((no_instrument_function)) int quiet(int* values, int index);
};

int Holder::quiet(int* values, int index)
{
    return values[index];
}

namespace
{
    __attribute__((no_instrument_function)) int quiet_internal(int* values, int index)
    {
        return values[index];
    }
} // namespace

int loud(int* values, int index)
{
    Holder holder;
    return holder.quiet(values, index) + quiet_internal(values, index) + values[index];
}
)";

    // For each function of `ir` defined with a name containing `part`: whether it calls into
    // the runtime.
    std::vector<bool> callsRuntime(const std::string& ir, const std::string& part)
    {
        llvm::LLVMContext context;
        llvm::SMDiagnostic error;
        std::unique_ptr<llvm::Module> module = llvm::parseAssemblyString(ir, error, context);
        std::vector<bool> result;
        if (!module)
        {
            ADD_FAILURE() << error.getMessage().str();
            return result;
        }
        for (const llvm::Function& func : *module)
        {
            if (func.isDeclaration() || func.getName().find(part) == llvm::StringRef::npos)
            {
                continue;
            }
            bool calls = false;
            for (const llvm::BasicBlock& block : func)
            {
                for (const llvm::Instruction& inst : block)
                {
                    const auto* call = llvm::dyn_cast<llvm::CallBase>(&inst);
                    const llvm::Function* callee = call ? call->getCalledFunction() : nullptr;
                    calls |= callee && callee->getName().starts_with("__ct_");
                }
            }
            result.push_back(calls);
        }
        return result;
    }

    TEST_F(CompileTest, NoInstrumentFunctionIsLeftAlone)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-S", "-emit-llvm", "--ct-modules=trace,alloc,bounds",
                                  writeSource("quiet.c", kNoInstrumentC)},
                                 compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(callsRuntime(result.llvmIR, "quiet"), (std::vector<bool>{false, false}))
            << result.llvmIR;
        EXPECT_EQ(callsRuntime(result.llvmIR, "loud"), std::vector<bool>{true}) << result.llvmIR;
    }

    // A member function defined out of its class, whose definition inherits the attribute of
    // its declaration, and a function of internal linkage. Inline functions and templates
    // are never instrumented.
    TEST_F(CompileTest, NoInstrumentFunctionIsLeftAloneInCxx)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-S", "-emit-llvm", "--ct-modules=trace,alloc,bounds",
                                  writeSource("quiet.cpp", kNoInstrumentCxx)},
                                 compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(callsRuntime(result.llvmIR, "quiet"), (std::vector<bool>{false, false}))
            << result.llvmIR;
        EXPECT_EQ(callsRuntime(result.llvmIR, "loud"), std::vector<bool>{true}) << result.llvmIR;
    }

    // The functions that the definition of `name` in `ir` calls, by name, including those
    // called with another function type than they are declared with.
    std::vector<std::string> callees(const std::string& ir, const std::string& name)
    {
        llvm::LLVMContext context;
        llvm::SMDiagnostic error;
        std::unique_ptr<llvm::Module> module = llvm::parseAssemblyString(ir, error, context);
        std::vector<std::string> names;
        if (!module)
        {
            ADD_FAILURE() << error.getMessage().str();
            return names;
        }
        const llvm::Function* func = module->getFunction(name);
        if (!func || func->isDeclaration())
        {
            ADD_FAILURE() << "no definition of " << name;
            return names;
        }
        {
            for (const llvm::BasicBlock& block : *func)
            {
                for (const llvm::Instruction& inst : block)
                {
                    const auto* call = llvm::dyn_cast<llvm::CallBase>(&inst);
                    const auto* callee = call ? llvm::dyn_cast<llvm::Function>(
                                                    call->getCalledOperand()->stripPointerCasts())
                                              : nullptr;
                    if (callee)
                    {
                        names.push_back(callee->getName().str());
                    }
                }
            }
        }
        return names;
    }

    // Whether `names` holds the runtime entry point `entry`, or its variant for a result the
    // program never uses.
    bool hasRuntimeEntry(const std::vector<std::string>& names, const std::string& entry)
    {
        return std::any_of(names.begin(), names.end(), [&](const std::string& name)
                           { return name == entry || name == entry + "_unreachable"; });
    }

    // setjmp returns twice, and LLVM keeps transformations such as tail calls away from its
    // callers only when the call carries returns_twice. A blanket -fno-builtin dropped it
    // from instrumented code (#136, and #153 for LLVM 16 and 17).
    constexpr const char* kSetjmp = R"(#include <setjmp.h>

static jmp_buf recover;
int use(int value);

int jump(int value)
{
    if (setjmp(recover))
    {
        return use(value);
    }
    return use(value + 1);
}
)";

    TEST_F(CompileTest, SetjmpReturnsTwiceInInstrumentedCode)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-O2", "-S", "-emit-llvm", writeSource("jump.c", kSetjmp)},
                                 compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;

        llvm::LLVMContext context;
        llvm::SMDiagnostic error;
        std::unique_ptr<llvm::Module> module =
            llvm::parseAssemblyString(result.llvmIR, error, context);
        ASSERT_NE(module, nullptr) << error.getMessage().str();
        int setjmpCalls = 0;
        for (const llvm::Function& func : *module)
        {
            for (const llvm::BasicBlock& block : func)
            {
                for (const llvm::Instruction& inst : block)
                {
                    const auto* call = llvm::dyn_cast<llvm::CallInst>(&inst);
                    const llvm::Function* callee = call ? call->getCalledFunction() : nullptr;
                    if (!callee || callee->getName().find("setjmp") == llvm::StringRef::npos)
                    {
                        continue;
                    }
                    ++setjmpCalls;
                    EXPECT_TRUE(call->hasFnAttr(llvm::Attribute::ReturnsTwice)) << result.llvmIR;
                    EXPECT_FALSE(call->isTailCall()) << result.llvmIR;
                }
            }
        }
        EXPECT_EQ(setjmpCalls, 1) << result.llvmIR;
    }

    // At -O2, clang may remove an allocation released in the same function, unless the
    // allocation function is not a builtin for it, or, for operator new, the call is not
    // marked as one it may omit. Each pair here would be removed: the pass must still see
    // and track every allocation.
    constexpr const char* kElidableCAllocations = R"(typedef __SIZE_TYPE__ size_t;
void* malloc(size_t size);
void* calloc(size_t count, size_t size);
void* realloc(void* block, size_t size);
void* aligned_alloc(size_t alignment, size_t size);
int posix_memalign(void** block, size_t alignment, size_t size);
void free(void* block);

int viaMalloc(void)
{
    char* block = malloc(4);
    block[0] = 1;
    int value = block[0];
    free(block);
    return value;
}

int viaCalloc(void)
{
    char* block = calloc(4, 1);
    int value = block[1];
    free(block);
    return value;
}

int viaRealloc(void)
{
    char* block = realloc(0, 4);
    block[0] = 2;
    int value = block[0];
    free(block);
    return value;
}

int viaAlignedAlloc(void)
{
    char* block = aligned_alloc(16, 16);
    block[0] = 3;
    int value = block[0];
    free(block);
    return value;
}

int viaPosixMemalign(void)
{
    void* block = 0;
    if (posix_memalign(&block, 16, 16) != 0)
    {
        return 0;
    }
    ((char*)block)[0] = 4;
    int value = ((char*)block)[0];
    free(block);
    return value;
}
)";

    TEST_F(CompileTest, ElidableCAllocationsStayTrackedAtO2)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-O2", "-S", "-emit-llvm", "--ct-modules=alloc",
                                  writeSource("elidable.c", kElidableCAllocations)},
                                 compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(hasRuntimeEntry(callees(result.llvmIR, "viaMalloc"), "__ct_malloc"))
            << result.llvmIR;
        EXPECT_TRUE(hasRuntimeEntry(callees(result.llvmIR, "viaCalloc"), "__ct_calloc"))
            << result.llvmIR;
        EXPECT_TRUE(hasRuntimeEntry(callees(result.llvmIR, "viaRealloc"), "__ct_realloc"))
            << result.llvmIR;
        EXPECT_TRUE(
            hasRuntimeEntry(callees(result.llvmIR, "viaAlignedAlloc"), "__ct_aligned_alloc"))
            << result.llvmIR;
        EXPECT_TRUE(
            hasRuntimeEntry(callees(result.llvmIR, "viaPosixMemalign"), "__ct_posix_memalign"))
            << result.llvmIR;
    }

    // The functions are extern "C", to have one name on the Itanium and Microsoft C++ ABIs.
    constexpr const char* kElidableCxxAllocations = R"(namespace std
{
    struct nothrow_t
    {
    };
    extern const nothrow_t nothrow;
} // namespace std

void* operator new(__SIZE_TYPE__ size, const std::nothrow_t&) noexcept;
void* operator new[](__SIZE_TYPE__ size, const std::nothrow_t&) noexcept;

extern "C" int viaNew()
{
    int* block = new int(1);
    int value = *block;
    delete block;
    return value;
}

extern "C" int viaNewArray()
{
    int* block = new int[4]();
    int value = block[1];
    delete[] block;
    return value;
}

extern "C" int viaNothrowNew()
{
    int* block = new (std::nothrow) int(2);
    int value = block ? *block : 0;
    delete block;
    return value;
}

extern "C" int viaNothrowNewArray()
{
    int* block = new (std::nothrow) int[4]();
    int value = block ? block[1] : 0;
    delete[] block;
    return value;
}

// Aligned operator new is not tracked: the runtime allocates through the unaligned one.
// It is called explicitly: whether a new-expression uses it depends on the target.
namespace std
{
    enum class align_val_t : __SIZE_TYPE__
    {
    };
} // namespace std

void* operator new(__SIZE_TYPE__ size, std::align_val_t alignment);
void operator delete(void* block, std::align_val_t alignment) noexcept;

extern "C" int viaAlignedNew()
{
    char* block = static_cast<char*>(::operator new(64, std::align_val_t(64)));
    block[0] = 5;
    int value = block[0];
    ::operator delete(block, std::align_val_t(64));
    return value;
}
)";

    TEST_F(CompileTest, ElidableCxxAllocationsStayTrackedAtO2)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-O2", "-S", "-emit-llvm", "--ct-modules=alloc",
                                  writeSource("elidable.cpp", kElidableCxxAllocations)},
                                 compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(hasRuntimeEntry(callees(result.llvmIR, "viaNew"), "__ct_new")) << result.llvmIR;
        EXPECT_TRUE(hasRuntimeEntry(callees(result.llvmIR, "viaNewArray"), "__ct_new_array"))
            << result.llvmIR;
        EXPECT_TRUE(hasRuntimeEntry(callees(result.llvmIR, "viaNothrowNew"), "__ct_new_nothrow"))
            << result.llvmIR;
        EXPECT_TRUE(
            hasRuntimeEntry(callees(result.llvmIR, "viaNothrowNewArray"), "__ct_new_array_nothrow"))
            << result.llvmIR;
        const std::vector<std::string> alignedCallees = callees(result.llvmIR, "viaAlignedNew");
        EXPECT_FALSE(alignedCallees.empty()) << result.llvmIR;
        for (const std::string& callee : alignedCallees)
        {
            EXPECT_FALSE(llvm::StringRef(callee).starts_with("__ct_new")) << result.llvmIR;
        }
    }

    // A unit compiled the way an analyser compiles it: unoptimised, with debug information.
    constexpr const char* kBitcodeUnit = R"(int shared;

static int twice(int value)
{
    return value * 2;
}

int main(void)
{
    shared = twice(21);
    return shared;
}
)";

    // In-memory bitcode is the file the same arguments write, byte for byte, and the file is
    // not written.
    void expectBitcodeMatchesFile(const std::vector<std::string>& args,
                                  const std::string& outputPath, bool instrument)
    {
        compilerlib::CompileResult file =
            compilerlib::compile(args, compilerlib::OutputMode::ToFile, instrument);
        ASSERT_TRUE(file.success) << file.diagnostics;
        const std::string written = readFile(outputPath);
        ASSERT_FALSE(written.empty());
        fs::remove(outputPath);

        compilerlib::CompileResult memory =
            compilerlib::compile(args, compilerlib::OutputMode::ToMemoryBitcode, instrument);
        ASSERT_TRUE(memory.success) << memory.diagnostics;
        EXPECT_EQ(memory.llvmBitcode, written);
        EXPECT_TRUE(memory.llvmIR.empty());
        EXPECT_FALSE(fs::exists(outputPath));
    }

    TEST_F(CompileTest, InMemoryBitcodeIsTheFileOutput)
    {
        expectBitcodeMatchesFile({"-O0", "-g", "-emit-llvm", "-c",
                                  writeSource("unit.c", kBitcodeUnit), "-o", path("unit.bc")},
                                 path("unit.bc"), /*instrument=*/false);
    }

    TEST_F(CompileTest, InstrumentedInMemoryBitcodeIsTheFileOutput)
    {
        expectBitcodeMatchesFile({"-O0", "-g", "-emit-llvm", "-c",
                                  writeSource("unit.c", kBitcodeUnit), "-o", path("unit.bc")},
                                 path("unit.bc"), /*instrument=*/true);
    }

#ifndef _WIN32
    // No temporary file stands in for the output: the temporary directory stays empty. On
    // macOS, the first compilation of a process detects the SDK with xcrun, which has left its
    // cache, xcrun_db, in TMPDIR (#253). That compilation runs before TMPDIR points at the
    // watched directory, which then sees only the compilation under test.
    TEST_F(CompileTest, InMemoryBitcodeCreatesNoTemporaryFile)
    {
        const std::string source = writeSource("unit.c", kBitcodeUnit);
        const std::vector<std::string> args = {"-O0",  "-g", "-emit-llvm",   "-c",
                                               source, "-o", path("unit.bc")};
        const compilerlib::CompileResult first =
            compilerlib::compile(args, compilerlib::OutputMode::ToMemoryBitcode);
        ASSERT_TRUE(first.success) << first.diagnostics;

        const fs::path temporary = path("tmp");
        fs::create_directories(temporary);
        const char* previous = std::getenv("TMPDIR");
        const std::string saved = previous != nullptr ? previous : "";
        setenv("TMPDIR", temporary.c_str(), 1);

        compilerlib::CompileResult memory =
            compilerlib::compile(args, compilerlib::OutputMode::ToMemoryBitcode);

        if (previous != nullptr)
            setenv("TMPDIR", saved.c_str(), 1);
        else
            unsetenv("TMPDIR");
        ASSERT_TRUE(memory.success) << memory.diagnostics;
        EXPECT_TRUE(fs::is_empty(temporary));
    }
#endif

    // An output the caller asks for besides the bitcode is still written.
    TEST_F(CompileTest, InMemoryBitcodeKeepsTheRequestedDependencyFile)
    {
        compilerlib::CompileResult memory =
            compilerlib::compile({"-O0", "-emit-llvm", "-c", writeSource("unit.c", kBitcodeUnit),
                                  "-MD", "-MF", path("unit.d")},
                                 compilerlib::OutputMode::ToMemoryBitcode);
        ASSERT_TRUE(memory.success) << memory.diagnostics;
        EXPECT_FALSE(memory.llvmBitcode.empty());
        EXPECT_NE(readFile(path("unit.d")).find("unit.c"), std::string::npos);
    }

    // Only a bitcode compilation has bitcode to hold.
    TEST_F(CompileTest, InMemoryBitcodeNeedsABitcodeCompilation)
    {
        compilerlib::CompileResult memory =
            compilerlib::compile({"-S", "-emit-llvm", writeSource("unit.c", kBitcodeUnit)},
                                 compilerlib::OutputMode::ToMemoryBitcode);
        EXPECT_FALSE(memory.success);
        EXPECT_TRUE(memory.llvmBitcode.empty());
        EXPECT_NE(memory.diagnostics.find("-emit-llvm -c"), std::string::npos)
            << memory.diagnostics;
    }

    TEST_F(CompileTest, InMemoryBitcodeReportsCompileErrors)
    {
        compilerlib::CompileResult memory = compilerlib::compile(
            {"-emit-llvm", "-c", writeSource("broken.c", "int main(void) { return missing; }\n")},
            compilerlib::OutputMode::ToMemoryBitcode);
        EXPECT_FALSE(memory.success);
        EXPECT_TRUE(memory.llvmBitcode.empty());
        EXPECT_NE(memory.diagnostics.find("missing"), std::string::npos) << memory.diagnostics;
    }

    std::string printed(const llvm::Module& module)
    {
        std::string text;
        llvm::raw_string_ostream stream(text);
        module.print(stream, nullptr);
        stream.flush();
        return text;
    }

    // The text of `module` as the IR parser gives it back: a module read from text does not
    // keep the order of each value's uses, which orders the predecessors listed for a block.
    std::string normalizedText(const llvm::Module& module)
    {
        llvm::LLVMContext context;
        llvm::SMDiagnostic error;
        std::unique_ptr<llvm::Module> parsed =
            llvm::parseAssemblyString(printed(module), error, context);
        if (!parsed)
            return "unreadable module: " + error.getMessage().str();
        parsed->setModuleIdentifier(module.getModuleIdentifier());
        return printed(*parsed);
    }

    // An allocation, a loop and accesses for the instrumentation to rewrite.
    constexpr const char* kModuleUnit = R"(#include <stdlib.h>

int sum(int count)
{
    int* values = malloc(sizeof(int) * count);
    int total = 0;
    for (int i = 0; i < count; ++i)
    {
        values[i] = i;
        total += values[i];
    }
    free(values);
    return total;
}
)";

    // compileToModule gives the module that compile() writes as text, without the text.
    class ModuleOutputTest : public CompileTest,
                             public ::testing::WithParamInterface<std::tuple<bool, const char*>>
    {
    };

    TEST_P(ModuleOutputTest, IsTheTextualOutput)
    {
        const auto [instrument, optimization] = GetParam();
        const std::vector<std::string> args{optimization, "-g", "-S", "-emit-llvm",
                                            writeSource("unit.c", kModuleUnit)};
        compilerlib::CompileResult text =
            compilerlib::compile(args, compilerlib::OutputMode::ToMemory, instrument);
        ASSERT_TRUE(text.success) << text.diagnostics;

        llvm::LLVMContext context;
        compilerlib::ModuleResult result = compilerlib::compileToModule(args, context, instrument);
        ASSERT_TRUE(result.success) << result.diagnostics;
        ASSERT_NE(result.module, nullptr);
        EXPECT_EQ(&result.module->getContext(), &context);
        EXPECT_EQ(result.diagnostics, text.diagnostics);

        llvm::LLVMContext textContext;
        llvm::SMDiagnostic error;
        std::unique_ptr<llvm::Module> parsed =
            llvm::parseAssemblyString(text.llvmIR, error, textContext);
        ASSERT_NE(parsed, nullptr) << error.getMessage().str();
        parsed->setModuleIdentifier(result.module->getModuleIdentifier());
        EXPECT_EQ(normalizedText(*result.module), normalizedText(*parsed));
    }

    INSTANTIATE_TEST_SUITE_P(Modes, ModuleOutputTest,
                             ::testing::Combine(::testing::Bool(), ::testing::Values("-O0", "-O2")),
                             [](const ::testing::TestParamInfo<std::tuple<bool, const char*>>& info)
                             {
                                 return std::string(std::get<0>(info.param) ? "Instrumented"
                                                                            : "Plain") +
                                        (std::string(std::get<1>(info.param)) == "-O0" ? "O0"
                                                                                       : "O2");
                             });

    // A bitcode compilation gives its module too. Its output file is not written; the
    // dependency file it asks for is.
    TEST_F(CompileTest, ModuleOfABitcodeCompilation)
    {
        llvm::LLVMContext context;
        compilerlib::ModuleResult result =
            compilerlib::compileToModule({"-emit-llvm", "-c", writeSource("unit.c", kBitcodeUnit),
                                          "-o", path("unit.bc"), "-MD", "-MF", path("unit.d")},
                                         context);
        ASSERT_TRUE(result.success) << result.diagnostics;
        ASSERT_NE(result.module, nullptr);
        EXPECT_NE(result.module->getFunction("main"), nullptr);
        EXPECT_FALSE(fs::exists(path("unit.bc")));
        EXPECT_NE(readFile(path("unit.d")).find("unit.c"), std::string::npos);
    }

    TEST_F(CompileTest, ModuleNeedsAnIRCompilation)
    {
        llvm::LLVMContext context;
        compilerlib::ModuleResult result = compilerlib::compileToModule(
            {"-c", writeSource("unit.c", kBitcodeUnit), "-o", path("unit.o")}, context);
        EXPECT_FALSE(result.success);
        EXPECT_EQ(result.module, nullptr);
        EXPECT_NE(result.diagnostics.find("-emit-llvm"), std::string::npos) << result.diagnostics;
        EXPECT_FALSE(fs::exists(path("unit.o")));
    }

    TEST_F(CompileTest, ModuleReportsCompileErrors)
    {
        llvm::LLVMContext context;
        compilerlib::ModuleResult result = compilerlib::compileToModule(
            {"-S", "-emit-llvm", writeSource("broken.c", "int main(void) { return missing; }\n")},
            context);
        EXPECT_FALSE(result.success);
        EXPECT_EQ(result.module, nullptr);
        EXPECT_NE(result.diagnostics.find("missing"), std::string::npos) << result.diagnostics;
    }

    // Code generation names the values as -f[no-]discard-value-names asks, and the context
    // keeps its own setting, which applies to the modules read into it later.
    TEST_F(CompileTest, ModuleLeavesTheValueNamesSettingOfTheContext)
    {
        const std::string source = writeSource("unit.c", kBitcodeUnit);
        for (bool discard : {false, true})
        {
            llvm::LLVMContext context;
            context.setDiscardValueNames(discard);
            for (bool names : {false, true})
            {
                compilerlib::ModuleResult result = compilerlib::compileToModule(
                    {names ? "-fno-discard-value-names" : "-fdiscard-value-names", "-S",
                     "-emit-llvm", source},
                    context);
                ASSERT_TRUE(result.success) << result.diagnostics;
                EXPECT_EQ(printed(*result.module).find("%call ") != std::string::npos, names);
#if LLVM_VERSION_MAJOR < 17
                // LLVM 16 could not destroy the module's named values once the context
                // discards names again: the context keeps them.
                EXPECT_EQ(context.shouldDiscardValueNames(), discard && !names);
#else
                EXPECT_EQ(context.shouldDiscardValueNames(), discard);
#endif
            }
        }
    }

    // A diagnostic handler of the host, which counts what the context reports to it.
    class CountingDiagnosticHandler final : public llvm::DiagnosticHandler
    {
      public:
        explicit CountingDiagnosticHandler(int& reported) : reported_(reported) {}

        bool handleDiagnostics(const llvm::DiagnosticInfo&) override
        {
            ++reported_;
            return true;
        }

      private:
        int& reported_;
    };

    // The diagnostic handler of the context is the host's. Clang's backend replaces it for
    // the time it runs, with one that refers to the compilation, and returns without putting
    // the host's back when it cannot set up the optimization record: compileToModule does.
    class ModuleDiagnosticHandlerTest : public CompileTest
    {
      protected:
        void SetUp() override
        {
            CompileTest::SetUp();
            auto handler = std::make_unique<CountingDiagnosticHandler>(reported_);
            host_ = handler.get();
            context_.setDiagnosticHandler(std::move(handler));
        }

        // The context has the host's handler, and reports to it.
        void expectTheHostHandler()
        {
            ASSERT_EQ(context_.getDiagHandlerPtr(), host_);
            const int before = reported_;
            context_.emitError("reported to the host");
            EXPECT_EQ(reported_, before + 1);
        }

        // A compilation that `failing` arguments make fail in Clang's backend leaves the
        // host's handler, and the context then takes another compilation.
        void expectTheHostHandlerAfter(const std::vector<std::string>& failing,
                                       const char* diagnostic, bool instrument = false)
        {
            const std::string source = writeSource("unit.c", kBitcodeUnit);
            std::vector<std::string> args{"-O2", "-S", "-emit-llvm", source};
            args.insert(args.end(), failing.begin(), failing.end());
            compilerlib::ModuleResult failed =
                compilerlib::compileToModule(args, context_, instrument);
            EXPECT_FALSE(failed.success);
            EXPECT_EQ(failed.module, nullptr);
            EXPECT_NE(failed.diagnostics.find(diagnostic), std::string::npos) << failed.diagnostics;
            EXPECT_EQ(reported_, 0) << "the compilation reported to the host's handler";
            ASSERT_NO_FATAL_FAILURE(expectTheHostHandler());

            compilerlib::ModuleResult result = compilerlib::compileToModule(
                {"-O2", "-S", "-emit-llvm", source}, context_, instrument);
            EXPECT_TRUE(result.success) << result.diagnostics;
            EXPECT_NE(result.module, nullptr);
            expectTheHostHandler();
        }

        // A record file in a directory that does not exist.
        std::vector<std::string> recordThatCannotBeOpened() const
        {
            return {"-fsave-optimization-record",
                    "-foptimization-record-file=" + path("missing/unit.opt.yaml")};
        }

        int reported_ = 0;
        llvm::LLVMContext context_;
        const llvm::DiagnosticHandler* host_ = nullptr;
    };

    TEST_F(ModuleDiagnosticHandlerTest, IsTheHostsAfterACompilation)
    {
        compilerlib::ModuleResult result = compilerlib::compileToModule(
            {"-O2", "-S", "-emit-llvm", writeSource("unit.c", kBitcodeUnit)}, context_);
        ASSERT_TRUE(result.success) << result.diagnostics;
        expectTheHostHandler();
    }

    TEST_F(ModuleDiagnosticHandlerTest, IsTheHostsAfterARecordFileThatCannotBeOpened)
    {
        expectTheHostHandlerAfter(recordThatCannotBeOpened(), "unit.opt.yaml");
    }

    TEST_F(ModuleDiagnosticHandlerTest, IsTheHostsAfterAnUnknownRecordFormat)
    {
        expectTheHostHandlerAfter({"-fsave-optimization-record=unknown"}, "unknown");
    }

    // Instrumented, compilerlib sets up the record itself, after Clang's frontend.
    TEST_F(ModuleDiagnosticHandlerTest, IsTheHostsAfterAnInstrumentedCompilationThatFails)
    {
        expectTheHostHandlerAfter(recordThatCannotBeOpened(), "unit.opt.yaml",
                                  /*instrument=*/true);
    }

    // The other way Clang's backend returns early: a module it has to link in does not
    // link, here one that defines the unit's symbols again.
    TEST_F(ModuleDiagnosticHandlerTest, IsTheHostsAfterAModuleThatCannotBeLinkedIn)
    {
        const std::string again = path("again.bc");
        compilerlib::CompileResult bitcode = compilerlib::compile(
            {"-c", "-emit-llvm", writeSource("again.c", kBitcodeUnit), "-o", again},
            compilerlib::OutputMode::ToFile);
        ASSERT_TRUE(bitcode.success) << bitcode.diagnostics;
        expectTheHostHandlerAfter({"-Xclang", "-mlink-bitcode-file", "-Xclang", again},
                                  "multiply defined");
    }

    // Compiles a source that crashes Clang, once the host enabled crash recovery, in a context
    // of the host, which keeps value names and has a diagnostic handler. Exits with 0 when the
    // compilation failed and left the context as the host set it.
    [[noreturn]] void crashInAModuleCompilationAndExit(const std::string& source)
    {
        llvm::CrashRecoveryContext::Enable();
        int reported = 0;
        llvm::LLVMContext context;
        auto handler = std::make_unique<CountingDiagnosticHandler>(reported);
        const llvm::DiagnosticHandler* host = handler.get();
        context.setDiagnosticHandler(std::move(handler));
        const compilerlib::ModuleResult result = compilerlib::compileToModule(
            {"-fdiscard-value-names", "-S", "-emit-llvm", source}, context);
        if (result.success)
            std::_Exit(1);
        if (context.shouldDiscardValueNames())
            std::_Exit(2);
        if (context.getDiagHandlerPtr() != host)
            std::_Exit(3);
        context.emitError("reported to the host");
        std::_Exit(reported == 1 ? 0 : 4);
    }

    // A crash that the host recovers leaves the job where it stood, and nothing the job
    // would have run on its way out runs: the context is restored all the same.
    TEST_F(CompileTest, ModuleLeavesTheContextOfTheHostAfterARecoveredCrash)
    {
        const std::string source = writeSource("crash.c", "#pragma clang __debug crash\n");
        EXPECT_EXIT(crashInAModuleCompilationAndExit(source), ::testing::ExitedWithCode(0), "");
    }

    // Like clang, a failed compilation leaves no output behind: neither a partial object
    // nor an earlier one that would look up to date.
    class FailedCompilationTest : public CompileTest,
                                  public ::testing::WithParamInterface<const char*>
    {
    };

    TEST_P(FailedCompilationTest, LeavesNoOutput)
    {
        const std::string output = path("out.o");
        std::ofstream(output) << "previous";
        compilerlib::CompileResult result = compilerlib::compile(
            {"-c", std::string(CT_TEST_SOURCE_DIR "/examples/fixtures/") + GetParam(), "-o",
             output},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        EXPECT_FALSE(result.success);
        EXPECT_FALSE(fs::exists(output)) << result.diagnostics;
    }

    // A code-generation error, and a frontend error.
    INSTANTIATE_TEST_SUITE_P(Errors, FailedCompilationTest,
                             ::testing::Values("codegen_error.c", "broken.c"),
                             [](const ::testing::TestParamInfo<const char*>& info)
                             {
                                 std::string name = info.param;
                                 return name.substr(0, name.find('.'));
                             });

#ifndef _WIN32
    // A write error, here the file size limit, fails compile(): left in the output stream,
    // it ended the process when the stream was destroyed.
    TEST_F(CompileTest, OutputWriteErrorFailsCompile)
    {
        struct rlimit saved;
        ASSERT_EQ(getrlimit(RLIMIT_FSIZE, &saved), 0);
        struct rlimit limited = saved;
        limited.rlim_cur = 512;
        // Without a handler, exceeding the limit raises SIGXFSZ instead of failing the write.
        auto previousHandler = std::signal(SIGXFSZ, SIG_IGN);
        ASSERT_EQ(setrlimit(RLIMIT_FSIZE, &limited), 0);
        compilerlib::CompileResult result = compilerlib::compile(
            {"-c", CT_TEST_SOURCE_DIR "/examples/fixtures/hello.c", "-o", path("hello.o")},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        setrlimit(RLIMIT_FSIZE, &saved);
        std::signal(SIGXFSZ, previousHandler);

        EXPECT_FALSE(result.success);
        EXPECT_NE(result.diagnostics.find(std::strerror(EFBIG)), std::string::npos)
            << result.diagnostics;
        EXPECT_FALSE(fs::exists(path("hello.o")));
    }
#endif

#ifdef __APPLE__
    // Compiles once while the sysroot detection cannot work, then once it can: the second
    // compilation must find the system headers. Exits with 0 when it does.
    [[noreturn]] void compileAfterAFailedSysrootDetection(const std::string& headerFree,
                                                          const std::string& withHeader)
    {
        const char* previous = std::getenv("TMPDIR");
        const std::string saved = previous != nullptr ? previous : "";
        // The detection runs xcrun through temporary files, which cannot be created here; the
        // source needs no system header, so this compilation succeeds without a sysroot.
        setenv("TMPDIR", "/dev/null", 1);
        const compilerlib::CompileResult first = compilerlib::compile(
            {"-S", "-emit-llvm", headerFree}, compilerlib::OutputMode::ToMemory);
        if (previous != nullptr)
            setenv("TMPDIR", saved.c_str(), 1);
        else
            unsetenv("TMPDIR");

        const compilerlib::CompileResult second = compilerlib::compile(
            {"-S", "-emit-llvm", withHeader}, compilerlib::OutputMode::ToMemory);
        std::exit(first.success && second.success ? 0 : 1);
    }

    // A failed sysroot detection is not kept for the process: once its cause is gone, the next
    // compilation detects the sysroot again and finds the system headers (#98). Runs in a fresh
    // process, since an earlier test of this binary has already detected the sysroot, and a
    // detection that succeeded is rightly kept, which would leave no failure to recover from.
    TEST_F(CompileTest, FailedSysrootDetectionIsRetried)
    {
        GTEST_FLAG_SET(death_test_style, "threadsafe");
        const std::string headerFree = writeSource("plain.c", "int main(void) { return 0; }\n");
        const std::string withHeader = writeSource(
            "hello.c", "#include <stdio.h>\nint main(void) { return puts(\"hi\") < 0; }\n");
        EXPECT_EXIT(compileAfterAFailedSysrootDetection(headerFree, withHeader),
                    ::testing::ExitedWithCode(0), "");
    }
#endif

    // Sets an environment variable for its lifetime, then restores the previous value.
    class ScopedEnv
    {
      public:
        ScopedEnv(const char* name, const std::string& value) : name_(name)
        {
            if (const char* previous = std::getenv(name))
                previous_ = previous;
            set(value.c_str());
        }

        ~ScopedEnv()
        {
            if (previous_)
                set(previous_->c_str());
            else
                unset();
        }

        ScopedEnv(const ScopedEnv&) = delete;
        ScopedEnv& operator=(const ScopedEnv&) = delete;

      private:
        void set(const char* value) const
        {
#ifdef _WIN32
            (void)_putenv_s(name_, value);
#else
            (void)setenv(name_, value, 1);
#endif
        }

        void unset() const
        {
#ifdef _WIN32
            (void)_putenv_s(name_, "");
#else
            (void)unsetenv(name_);
#endif
        }

        const char* name_;
        std::optional<std::string> previous_;
    };

    // As in a relocated install that ships Clang's headers and no clang (#104): CT_CLANG
    // names a file that exists but cannot run. File output without instrumentation must
    // still compile, in this process, like every other mode.
    class NoClangExecutableTest : public CompileTest
    {
      protected:
        void SetUp() override
        {
            CompileTest::SetUp();
            clang_.emplace("CT_CLANG", writeSource("bin/clang", "not an executable\n"));
        }

        void TearDown() override
        {
            clang_.reset();
            CompileTest::TearDown();
        }

      private:
        std::optional<ScopedEnv> clang_;
    };

    constexpr const char* kUnit = "int twice(int value) { return value * 2; }\n";

    struct FileOutputCase
    {
        const char* name;
        std::vector<std::string> args;
        const char* output;
    };

    class FileOutputTest : public NoClangExecutableTest,
                           public ::testing::WithParamInterface<FileOutputCase>
    {
    };

    TEST_P(FileOutputTest, IsWrittenWithoutAClangExecutable)
    {
        std::vector<std::string> args = GetParam().args;
        args.push_back(writeSource("unit.c", kUnit));
        args.push_back("-o");
        args.push_back(path(GetParam().output));

        compilerlib::CompileResult result = compilerlib::compile(args);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_FALSE(readFile(path(GetParam().output)).empty());
    }

    INSTANTIATE_TEST_SUITE_P(
        Outputs, FileOutputTest,
        ::testing::Values(FileOutputCase{"bitcode", {"-c", "-emit-llvm"}, "unit.bc"},
                          FileOutputCase{"ir", {"-S", "-emit-llvm"}, "unit.ll"},
                          FileOutputCase{"assembly", {"-S"}, "unit.s"},
                          FileOutputCase{"object", {"-c"}, "unit.o"},
                          FileOutputCase{"preprocessed", {"-E"}, "unit.i"}),
        [](const ::testing::TestParamInfo<FileOutputCase>& info) { return info.param.name; });

    TEST_F(NoClangExecutableTest, SyntaxOnlySucceeds)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-fsyntax-only", writeSource("unit.c", kUnit)});
        EXPECT_TRUE(result.success) << result.diagnostics;
    }

    // The compiler's own diagnostic reaches the caller, not a bare "compilation failed".
    TEST_F(NoClangExecutableTest, InvalidSourceReportsTheCompilerDiagnostic)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {"-c", writeSource("broken.c", "int main(void) { return undeclared; }\n"), "-o",
             path("broken.o")});
        ASSERT_FALSE(result.success);
        EXPECT_NE(result.diagnostics.find("broken.c:1:"), std::string::npos) << result.diagnostics;
        EXPECT_NE(result.diagnostics.find("use of undeclared identifier 'undeclared'"),
                  std::string::npos)
            << result.diagnostics;
        EXPECT_FALSE(fs::exists(path("broken.o")));
    }

    // Several sources in one call, compiled and linked: the driver links with the system
    // linker, not with clang.
    TEST_F(NoClangExecutableTest, SeveralSourcesAreCompiledAndLinked)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {writeSource("main.c", "int twice(int value);\nint main(void) { return twice(0); }\n"),
             writeSource("unit.c", kUnit), "-o", path("app")});
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(path("app")) || fs::exists(path("app.exe")));
    }

    // Actions beyond code generation keep working: the static analyzer and precompiled
    // headers.
    TEST_F(NoClangExecutableTest, AnalyzerReportsItsFinding)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {"--analyze", writeSource("null.c", "int main(void) { int* p = 0; return *p; }\n"),
             "-o", path("null.plist")});
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(result.diagnostics.find("Dereference of null pointer"), std::string::npos)
            << result.diagnostics;
        EXPECT_TRUE(fs::exists(path("null.plist")));
    }

    TEST_F(NoClangExecutableTest, PrecompiledHeaderIsWrittenAndUsable)
    {
        compilerlib::CompileResult header = compilerlib::compile(
            {"-x", "c-header", writeSource("unit.h", "int twice(int value);\n"), "-o",
             path("unit.h.pch")});
        ASSERT_TRUE(header.success) << header.diagnostics;

        compilerlib::CompileResult user =
            compilerlib::compile({"-include-pch", path("unit.h.pch"), "-fsyntax-only",
                                  writeSource("user.c", "int four(void) { return twice(2); }\n")});
        EXPECT_TRUE(user.success) << user.diagnostics;
    }

    // -fno-integrated-cc1 asks, as with clang, for the frontend in a clang process: here,
    // CT_CLANG cannot run, so the compilation fails for that reason.
    TEST_F(NoClangExecutableTest, NoIntegratedCc1RunsTheClangExecutable)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {"-fno-integrated-cc1", "-c", writeSource("unit.c", kUnit), "-o", path("unit.o")});
        EXPECT_FALSE(result.success);
        EXPECT_NE(result.diagnostics.find("unable to execute"), std::string::npos)
            << result.diagnostics;
    }

    // -### prints the jobs and runs none of them.
    TEST_F(NoClangExecutableTest, HashHashHashRunsNothing)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {"-###", "-c", writeSource("unit.c", kUnit), "-o", path("unit.o")});
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_FALSE(fs::exists(path("unit.o")));
    }

    // Instrumented objects are emitted by Clang's backend with the invocation's code
    // generation options, as plain ones are (#131). The sources have no headers, so that an
    // explicit --target checks ELF and COFF objects from any host.
    constexpr const char* kSectionUnit = R"(int counter;
int ratio = 3;

int first(int value)
{
    return value + counter;
}

int second(int value)
{
    return value * ratio;
}
)";

    constexpr const char* kElfTarget = "--target=x86_64-unknown-linux-gnu";
    constexpr const char* kCoffTarget = "--target=x86_64-pc-windows-msvc";

    using ObjectBinary = llvm::object::OwningBinary<llvm::object::ObjectFile>;

    // The object file at `path`, or an empty binary after a test failure.
    ObjectBinary openObject(const std::string& path)
    {
        llvm::Expected<ObjectBinary> binary = llvm::object::ObjectFile::createObjectFile(path);
        if (!binary)
        {
            ADD_FAILURE() << path << ": " << llvm::toString(binary.takeError());
            return {};
        }
        return std::move(*binary);
    }

    // The section of each symbol of `names` the object defines, by section index.
    std::map<std::string, uint64_t> sectionsOf(const llvm::object::ObjectFile& object,
                                               const std::vector<std::string>& names)
    {
        std::map<std::string, uint64_t> sections;
        for (const llvm::object::SymbolRef& symbol : object.symbols())
        {
            llvm::Expected<llvm::StringRef> name = symbol.getName();
            llvm::Expected<llvm::object::section_iterator> section = symbol.getSection();
            if (!name || !section)
            {
                llvm::consumeError(name.takeError());
                llvm::consumeError(section.takeError());
                continue;
            }
            if (*section != object.section_end() &&
                std::find(names.begin(), names.end(), name->str()) != names.end())
            {
                sections[name->str()] = (*section)->getIndex();
            }
        }
        return sections;
    }

    bool hasSection(const llvm::object::ObjectFile& object, llvm::StringRef wanted)
    {
        for (const llvm::object::SectionRef& section : object.sections())
        {
            llvm::Expected<llvm::StringRef> name = section.getName();
            if (name && *name == wanted)
                return true;
            if (!name)
                llvm::consumeError(name.takeError());
        }
        return false;
    }

    class EmissionOptionsTest : public CompileTest,
                                public ::testing::WithParamInterface<const char*>
    {
      protected:
        // The object of kSectionUnit for the test's target, plain or instrumented.
        ObjectBinary compileUnit(const char* name, bool instrument, std::vector<std::string> extra)
        {
            std::vector<std::string> args{
                GetParam(), "-O2", "-c", writeSource("unit.c", kSectionUnit), "-o", path(name)};
            args.insert(args.end(), extra.begin(), extra.end());
            if (instrument)
                args.push_back("--ct-modules=alloc");
            compilerlib::CompileResult result =
                compilerlib::compile(args, compilerlib::OutputMode::ToFile, instrument);
            EXPECT_TRUE(result.success) << result.diagnostics;
            return result.success ? openObject(path(name)) : ObjectBinary();
        }
    };

    // Each function and each global of the source in a section of its own. The sections
    // themselves are not compared with the plain object's: an instrumented object has more,
    // such as the runtime configuration's.
    TEST_P(EmissionOptionsTest, FunctionAndDataSectionsAreKept)
    {
        const std::vector<std::string> names{"first", "second", "counter", "ratio"};
        for (const bool instrument : {false, true})
        {
            ObjectBinary object = compileUnit(instrument ? "instrumented.o" : "plain.o", instrument,
                                              {"-ffunction-sections", "-fdata-sections"});
            ASSERT_NE(object.getBinary(), nullptr);
            const std::map<std::string, uint64_t> sections = sectionsOf(*object.getBinary(), names);
            ASSERT_EQ(sections.size(), names.size()) << (instrument ? "instrumented" : "plain");
            std::map<uint64_t, std::string> owners;
            for (const auto& [name, index] : sections)
            {
                const auto [owner, added] = owners.emplace(index, name);
                EXPECT_TRUE(added) << (instrument ? "instrumented" : "plain") << " object: " << name
                                   << " shares its section with " << owner->second;
            }
        }
    }

    // The address-significance table that lets the linker fold identical code.
    TEST_P(EmissionOptionsTest, AddressSignificanceTableIsKept)
    {
        ObjectBinary plain = compileUnit("plain.o", false, {});
        ObjectBinary instrumented = compileUnit("instrumented.o", true, {});
        ASSERT_NE(plain.getBinary(), nullptr);
        ASSERT_NE(instrumented.getBinary(), nullptr);
        ASSERT_TRUE(hasSection(*plain.getBinary(), ".llvm_addrsig")) << "the test's premise";
        EXPECT_TRUE(hasSection(*instrumented.getBinary(), ".llvm_addrsig"));
    }

    INSTANTIATE_TEST_SUITE_P(ObjectFormats, EmissionOptionsTest,
                             ::testing::Values(kElfTarget, kCoffTarget),
                             [](const ::testing::TestParamInfo<const char*>& info)
                             { return info.param == kElfTarget ? "Elf" : "Coff"; });

    // The files code generation writes next to the object: split debug information
    // (-gsplit-dwarf) and stack usage (-fstack-usage).
    TEST_F(CompileTest, InstrumentedObjectWritesSecondaryOutputs)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {kElfTarget, "-O2", "-g", "-gsplit-dwarf", "-fstack-usage", "-c",
             writeSource("unit.c", kSectionUnit), "-o", path("unit.o"), "--ct-modules=alloc"},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(path("unit.o")));
        EXPECT_TRUE(fs::exists(path("unit.dwo")));
        EXPECT_TRUE(fs::exists(path("unit.su")));
    }

    TEST_F(CompileTest, FailedInstrumentedObjectLeavesNoSecondaryOutput)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {kElfTarget, "-g", "-gsplit-dwarf", "-fstack-usage", "-c",
             CT_TEST_SOURCE_DIR "/examples/fixtures/codegen_error.c", "-o", path("broken.o")},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        ASSERT_FALSE(result.success);
        EXPECT_FALSE(fs::exists(path("broken.o")));
        EXPECT_FALSE(fs::exists(path("broken.dwo")));
        EXPECT_FALSE(fs::exists(path("broken.su")));
    }

    // How many times each optimization pass of `passes` runs, from -fdebug-pass-manager.
    std::map<std::string, int> countPasses(const std::string& log,
                                           const std::vector<std::string>& passes)
    {
        std::map<std::string, int> counts;
        for (const std::string& pass : passes)
        {
            const std::string needle = "Running pass: " + pass + " ";
            for (size_t at = log.find(needle); at != std::string::npos;
                 at = log.find(needle, at + 1))
            {
                ++counts[pass];
            }
        }
        return counts;
    }

    // Instrumented code is optimized once, as plain code is: no step of the instrumented
    // compilation runs the optimization pipeline again. The instrumentation passes are not
    // pass-manager passes and print nothing here.
    TEST_F(CompileTest, InstrumentedCompilationOptimizesOnce)
    {
        const std::string source = writeSource("unit.c", kSectionUnit);
        const std::vector<std::string> passes{"SROAPass", "InstCombinePass", "GVNPass",
                                              "SimplifyCFGPass"};
        std::map<std::string, int> counts[2];
        for (const bool instrument : {false, true})
        {
            ::testing::internal::CaptureStderr();
            compilerlib::CompileResult result = compilerlib::compile(
                {kElfTarget, "-O2", "-Xclang", "-fdebug-pass-manager", "-c", source, "-o",
                 path(instrument ? "instrumented.o" : "plain.o"), "--ct-modules=alloc"},
                compilerlib::OutputMode::ToFile, instrument);
            const std::string log = ::testing::internal::GetCapturedStderr();
            ASSERT_TRUE(result.success) << result.diagnostics;
            counts[instrument] = countPasses(log + result.diagnostics, passes);
        }
        for (const std::string& pass : passes)
        {
            EXPECT_GT(counts[false][pass], 0) << pass << ": the test's premise";
            EXPECT_EQ(counts[true][pass], counts[false][pass]) << pass;
        }
    }

    // The instrumented IR and the instrumented object come from the same module, with the
    // same options: compiling the IR without optimization gives the object's code. This
    // checks option parity, not the absence of a second optimization.
    TEST_F(CompileTest, InstrumentedObjectIsTheCodeOfTheInstrumentedIR)
    {
        const std::string source = writeSource("unit.c", kSectionUnit);
        const std::vector<std::string> common{kElfTarget, "-O2", "-fPIE", "-ffunction-sections"};

        std::vector<std::string> irArgs = common;
        irArgs.insert(irArgs.end(), {"-S", "-emit-llvm", source, "--ct-modules=alloc"});
        compilerlib::CompileResult ir =
            compilerlib::compile(irArgs, compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(ir.success) << ir.diagnostics;
        std::ofstream(path("instrumented.ll")) << ir.llvmIR;

        std::vector<std::string> fromIrArgs = common;
        fromIrArgs.insert(fromIrArgs.end(), {"-Xclang", "-disable-llvm-passes", "-c",
                                             path("instrumented.ll"), "-o", path("from_ir.o")});
        compilerlib::CompileResult fromIr =
            compilerlib::compile(fromIrArgs, compilerlib::OutputMode::ToFile);
        ASSERT_TRUE(fromIr.success) << fromIr.diagnostics;

        std::vector<std::string> objectArgs = common;
        objectArgs.insert(objectArgs.end(),
                          {"-c", source, "-o", path("instrumented.o"), "--ct-modules=alloc"});
        compilerlib::CompileResult object =
            compilerlib::compile(objectArgs, compilerlib::OutputMode::ToFile, /*instrument=*/true);
        ASSERT_TRUE(object.success) << object.diagnostics;

        auto codeSections = [](const llvm::object::ObjectFile& file)
        {
            std::map<std::string, std::string> code;
            for (const llvm::object::SectionRef& section : file.sections())
            {
                llvm::Expected<llvm::StringRef> name = section.getName();
                llvm::Expected<llvm::StringRef> contents = section.getContents();
                if (name && contents && section.isText())
                    code[name->str()] = contents->str();
                if (!name)
                    llvm::consumeError(name.takeError());
                if (!contents)
                    llvm::consumeError(contents.takeError());
            }
            return code;
        };
        ObjectBinary fromIrObject = openObject(path("from_ir.o"));
        ObjectBinary instrumentedObject = openObject(path("instrumented.o"));
        ASSERT_NE(fromIrObject.getBinary(), nullptr);
        ASSERT_NE(instrumentedObject.getBinary(), nullptr);
        EXPECT_EQ(codeSections(*instrumentedObject.getBinary()),
                  codeSections(*fromIrObject.getBinary()));
    }

    // Explicit calls to the memory functions become memory intrinsics, which the bounds
    // module checks, once clang may treat these functions as builtins (#153).
    constexpr const char* kMemoryFunctions = R"(typedef __SIZE_TYPE__ size_t;
void* memcpy(void* destination, const void* source, size_t size);
void* memset(void* destination, int value, size_t size);
void* memmove(void* destination, const void* source, size_t size);

void copyBytes(char* destination, const char* source, size_t size)
{
    memcpy(destination, source, size);
}

void fillBytes(char* destination, size_t size)
{
    memset(destination, 0, size);
}

void moveBytes(char* destination, const char* source, size_t size)
{
    memmove(destination, source, size);
}
)";

    TEST_F(CompileTest, MemoryFunctionsAreBoundsChecked)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({"-O2", "-S", "-emit-llvm", "--ct-modules=bounds",
                                  writeSource("memory.c", kMemoryFunctions)},
                                 compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        for (const char* function : {"copyBytes", "fillBytes", "moveBytes"})
        {
            const std::vector<std::string> called = callees(result.llvmIR, function);
            EXPECT_NE(std::find(called.begin(), called.end(), "__ct_check_bounds"), called.end())
                << function << " is not bounds-checked\n"
                << result.llvmIR;
        }
    }

    // The remarks an optimization record holds, as (kind, pass, name, function), ignoring
    // their arguments, locations and order.
    std::multiset<std::string> recordedRemarks(const std::string& path)
    {
        std::multiset<std::string> remarks;
        std::ifstream in(path);
        std::string line;
        std::string kind;
        std::string pass;
        std::string name;
        auto value = [](const std::string& field)
        {
            const size_t colon = field.find(':');
            const size_t start = field.find_first_not_of(' ', colon + 1);
            return start == std::string::npos ? std::string() : field.substr(start);
        };
        while (std::getline(in, line))
        {
            if (line.rfind("--- ", 0) == 0)
                kind = line.substr(4);
            else if (line.rfind("Pass:", 0) == 0)
                pass = value(line);
            else if (line.rfind("Name:", 0) == 0)
                name = value(line);
            else if (line.rfind("Function:", 0) == 0)
                remarks.insert(kind + " " + pass + " " + name + " " + value(line));
        }
        return remarks;
    }

    // -fsave-optimization-record records the remarks of optimization and of code
    // generation, for instrumented code as for plain code. The instrumentation passes record
    // none, and define no function.
    TEST_F(CompileTest, InstrumentedOptimizationRecordMatchesPlain)
    {
        const std::string source = writeSource("unit.c", kSectionUnit);
        std::multiset<std::string> remarks[2];
        for (const bool instrument : {false, true})
        {
            const std::string object = path(instrument ? "instrumented.o" : "plain.o");
            compilerlib::CompileResult result =
                compilerlib::compile({kElfTarget, "-O2", "-fsave-optimization-record", "-c", source,
                                      "-o", object, "--ct-modules=alloc"},
                                     compilerlib::OutputMode::ToFile, instrument);
            ASSERT_TRUE(result.success) << result.diagnostics;
            remarks[instrument] =
                recordedRemarks(path(instrument ? "instrumented.opt.yaml" : "plain.opt.yaml"));
        }
        EXPECT_FALSE(remarks[false].empty()) << "the test's premise";
        EXPECT_EQ(remarks[true], remarks[false]);
    }

    TEST_F(CompileTest, FailedInstrumentedCompilationLeavesNoOptimizationRecord)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {kElfTarget, "-O2", "-fsave-optimization-record", "-c",
             CT_TEST_SOURCE_DIR "/examples/fixtures/codegen_error.c", "-o", path("broken.o")},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        ASSERT_FALSE(result.success);
        EXPECT_FALSE(fs::exists(path("broken.opt.yaml")));
    }

    // Instrumented LTO is not supported (#163): the bitcode would be written without its
    // summary, and the link-time pipeline would optimize the instrumented code again. The
    // compilation fails at once, and writes nothing.
    class InstrumentedLtoTest : public CompileTest,
                                public ::testing::WithParamInterface<const char*>
    {
    };

    TEST_P(InstrumentedLtoTest, IsRejected)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({kElfTarget, GetParam(), "-c", writeSource("unit.c", kSectionUnit),
                                  "-o", path("unit.o"), "--ct-modules=alloc"},
                                 compilerlib::OutputMode::ToFile, /*instrument=*/true);
        EXPECT_FALSE(result.success);
        EXPECT_NE(result.diagnostics.find("--instrument does not support -flto"), std::string::npos)
            << result.diagnostics;
        EXPECT_FALSE(fs::exists(path("unit.o")));
    }

    INSTANTIATE_TEST_SUITE_P(LtoModes, InstrumentedLtoTest,
                             ::testing::Values("-flto", "-flto=thin", "-flto=full"),
                             [](const ::testing::TestParamInfo<const char*>& info)
                             {
                                 const std::string mode = info.param;
                                 return mode == "-flto" ? std::string("Default")
                                                        : mode.substr(std::strlen("-flto="));
                             });

    // -fno-lto after -flto turns LTO off, as for clang.
    TEST_F(CompileTest, InstrumentedCompilationAcceptsLtoTurnedOff)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {kElfTarget, "-flto", "-fno-lto", "-c", writeSource("unit.c", kSectionUnit), "-o",
             path("unit.o"), "--ct-modules=alloc"},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(path("unit.o")));
    }

    // Plain compilations keep LTO.
    TEST_F(CompileTest, PlainLtoIsUnchanged)
    {
        compilerlib::CompileResult result =
            compilerlib::compile({kElfTarget, "-flto=thin", "-c",
                                  writeSource("unit.c", kSectionUnit), "-o", path("unit.o")},
                                 compilerlib::OutputMode::ToFile);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(path("unit.o")));
    }
    // The names of the events of a -ftime-trace file; empty if the file is missing or is
    // not a trace.
    std::set<std::string> traceEvents(const std::string& path)
    {
        std::set<std::string> names;
        llvm::Expected<llvm::json::Value> trace = llvm::json::parse(readFile(path));
        if (!trace)
        {
            llvm::consumeError(trace.takeError());
            return names;
        }
        const llvm::json::Object* object = trace->getAsObject();
        const llvm::json::Array* events = object ? object->getArray("traceEvents") : nullptr;
        if (!events)
            return names;
        for (const llvm::json::Value& event : *events)
        {
            if (const llvm::json::Object* fields = event.getAsObject())
            {
                if (auto name = fields->getString("name"))
                    names.insert(name->str());
            }
        }
        return names;
    }

    // -ftime-trace writes the trace clang writes, on every path a compilation to a file
    // takes (#166), and the profiler stops with the compilation.
    struct TimeTraceMode
    {
        const char* name;
        bool instrument;
        const char* option;
    };

    void PrintTo(const TimeTraceMode& mode, std::ostream* os)
    {
        *os << mode.name;
    }

    class TimeTraceTest : public CompileTest, public ::testing::WithParamInterface<TimeTraceMode>
    {
      protected:
        compilerlib::CompileResult compileWithTrace(const std::string& traceOption)
        {
            // Granularity 0 records every event, however short the compilation.
            std::vector<std::string> args = {kElfTarget, "-O2", traceOption,
                                             "-ftime-trace-granularity=0"};
            args.insert(args.end(),
                        {"-c", writeSource("unit.c", kSectionUnit), "-o", path("unit.o")});
            if (GetParam().option)
                args.push_back(GetParam().option);
            return compilerlib::compile(args, compilerlib::OutputMode::ToFile,
                                        GetParam().instrument);
        }
    };

    TEST_P(TimeTraceTest, WritesTheTraceNextToTheOutput)
    {
        compilerlib::CompileResult result = compileWithTrace("-ftime-trace");
        ASSERT_TRUE(result.success) << result.diagnostics;
        const std::set<std::string> events = traceEvents(path("unit.json"));
        for (const char* step : {"Frontend", "Optimizer", "CodeGenPasses"})
            EXPECT_EQ(events.count(step), 1u) << step;
        EXPECT_FALSE(llvm::timeTraceProfilerEnabled());
    }

    TEST_P(TimeTraceTest, WritesTheTraceWhereAsked)
    {
        compilerlib::CompileResult result = compileWithTrace("-ftime-trace=" + path("custom.json"));
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(traceEvents(path("custom.json")).count("Frontend"), 1u);
        EXPECT_FALSE(fs::exists(path("unit.json")));
    }

    // As with clang, a trace that cannot be written is reported, and the compilation still
    // succeeds.
    TEST_P(TimeTraceTest, ReportsAnUnwritableTrace)
    {
        compilerlib::CompileResult result =
            compileWithTrace("-ftime-trace=" + path("missing/trace.json"));
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(result.diagnostics.find("unable to open output file"), std::string::npos)
            << result.diagnostics;
        EXPECT_TRUE(fs::exists(path("unit.o")));
        EXPECT_FALSE(llvm::timeTraceProfilerEnabled());
    }

    INSTANTIATE_TEST_SUITE_P(Paths, TimeTraceTest,
                             ::testing::Values(TimeTraceMode{"Plain", false, nullptr},
                                               TimeTraceMode{"PlainOptNone", false, "--ct-optnone"},
                                               TimeTraceMode{"Instrumented", true,
                                                             "--ct-modules=alloc"}),
                             [](const ::testing::TestParamInfo<TimeTraceMode>& info)
                             { return std::string(info.param.name); });

    // An instrumented trace covers the instrumentation, between the optimization and the
    // code generation.
    TEST_F(CompileTest, InstrumentedTraceCoversTheInstrumentation)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {kElfTarget, "-O2", "-ftime-trace", "-ftime-trace-granularity=0", "-c",
             writeSource("unit.c", kSectionUnit), "-o", path("unit.o"), "--ct-modules=alloc"},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(traceEvents(path("unit.json")).count("CoreTraceInstrumentation"), 1u);
    }

    // Each -cc1 job runs on a thread of its own (#204): the profiler a host runs on its own
    // thread does not record the compilation, and -ftime-trace writes the job's trace as it
    // does without that profiler.
    TEST_F(CompileTest, HostProfilerDoesNotRecordTheCompilation)
    {
        llvm::timeTraceProfilerInitialize(/*TimeTraceGranularity=*/0, "host");
        compilerlib::CompileResult result =
            compilerlib::compile({kElfTarget, "-O2", "-ftime-trace", "-ftime-trace-granularity=0",
                                  "-c", writeSource("unit.c", kSectionUnit), "-o", path("unit.o")},
                                 compilerlib::OutputMode::ToFile, /*instrument=*/false);
        std::error_code ec;
        {
            llvm::raw_fd_ostream out(path("host.json"), ec);
            if (!ec)
                llvm::timeTraceProfilerWrite(out);
        }
        llvm::timeTraceProfilerCleanup();
        ASSERT_FALSE(ec) << ec.message();
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(traceEvents(path("host.json")).count("Frontend"), 0u);
        EXPECT_EQ(traceEvents(path("unit.json")).count("Frontend"), 1u);
    }
    // A unit whose compilation at -O2 reports a remark of each -Rpass family, from the
    // optimization (inline, loop-vectorize) and from the code generation (prologepilog), an
    // optimization failure (the loop cannot be vectorized as requested), and a frame larger
    // than -Wframe-larger-than=64, which code generation locates at the function.
    constexpr const char* kBackendDiagnosticsUnit = R"(static int square(int x)
{
    return x * x;
}

int compute(int x)
{
    return square(x) + 1;
}

__attribute__((noinline)) int opaque(int x)
{
    return x * 3;
}

int caller(int x)
{
    return opaque(x) + 2;
}

int scan(int* a, int n)
{
    int last = 0;
#pragma clang loop vectorize(enable)
    for (int i = 0; i < n; i++)
    {
        last = a[i] * 3 + last;
        a[i] = last;
    }
    return last;
}

int frame(int i)
{
    volatile char buffer[256];
    buffer[i] = 1;
    return buffer[0];
}
)";

    // The diagnostics located in `source`, as "line:column: level: message". A plain
    // compilation also prints source excerpts and the option of each diagnostic, which
    // instrumented compilations do not print.
    std::multiset<std::string> diagnosticsIn(const std::string& diagnostics,
                                             const std::string& source)
    {
        std::multiset<std::string> located;
        std::istringstream lines(diagnostics);
        std::string line;
        const std::string prefix = source + ":";
        while (std::getline(lines, line))
        {
            if (line.rfind(prefix, 0) != 0)
                continue;
            line.erase(0, prefix.size());
            const size_t option = line.rfind(" [-");
            if (option != std::string::npos && !line.empty() && line.back() == ']')
                line.erase(option);
            located.insert(line);
        }
        return located;
    }

    size_t countLevel(const std::multiset<std::string>& diagnostics, const char* level)
    {
        return static_cast<size_t>(
            std::count_if(diagnostics.begin(), diagnostics.end(), [&](const std::string& diagnostic)
                          { return diagnostic.find(level) != std::string::npos; }));
    }

    // Diagnostics of the optimization and of the code generation of instrumented code go
    // through Clang's diagnostics, as for plain code (#167): with the same filtering, the
    // same locations and the same severity, which warning options change.
    class BackendDiagnosticsTest : public CompileTest
    {
      protected:
        compilerlib::CompileResult compileUnit(bool instrument,
                                               const std::vector<std::string>& options)
        {
            source_ = writeSource("unit.c", kBackendDiagnosticsUnit);
            // Instrumented compilations add -gline-tables-only when no -g is given: plain
            // ones get it too, so that both locate diagnostics with the same debug locations.
            std::vector<std::string> args = {kElfTarget, "-O2", "-gline-tables-only"};
            args.insert(args.end(), options.begin(), options.end());
            args.insert(args.end(),
                        {"-c", source_, "-o", path(instrument ? "instrumented.o" : "plain.o")});
            if (instrument)
                args.push_back("--ct-modules=alloc");
            // Every diagnostic belongs in the result: LLVM's default handler would print to
            // the process's stderr instead, unfiltered.
            ::testing::internal::CaptureStderr();
            compilerlib::CompileResult result =
                compilerlib::compile(args, compilerlib::OutputMode::ToFile, instrument);
            std::string printed = ::testing::internal::GetCapturedStderr();
#if LLVM_VERSION_MAJOR < 17
            // For a frame larger than -Wframe-larger-than, LLVM 16 itself prints the share of
            // spills in it, outside any diagnostic and for plain code too; LLVM 17 prints it
            // in debug builds only.
            const size_t spills = printed.find(" spills, ");
            if (spills != std::string::npos)
            {
                const size_t previous = printed.rfind('\n', spills);
                const size_t start = previous == std::string::npos ? 0 : previous + 1;
                const size_t end = printed.find('\n', spills);
                printed.erase(start,
                              end == std::string::npos ? std::string::npos : end + 1 - start);
            }
#endif
            EXPECT_EQ(printed, "");
            return result;
        }

        // The diagnostics of the plain and of the instrumented compilation, both expected
        // to succeed.
        std::pair<std::multiset<std::string>, std::multiset<std::string>>
        plainAndInstrumented(const std::vector<std::string>& options)
        {
            compilerlib::CompileResult plain = compileUnit(false, options);
            EXPECT_TRUE(plain.success) << plain.diagnostics;
            compilerlib::CompileResult instrumented = compileUnit(true, options);
            EXPECT_TRUE(instrumented.success) << instrumented.diagnostics;
            return {diagnosticsIn(plain.diagnostics, source_),
                    diagnosticsIn(instrumented.diagnostics, source_)};
        }

        std::string source_;
    };

    class RemarkFamilyTest : public BackendDiagnosticsTest,
                             public ::testing::WithParamInterface<const char*>
    {
    };

    TEST_P(RemarkFamilyTest, InstrumentedRemarksMatchPlain)
    {
        auto [plain, instrumented] = plainAndInstrumented({GetParam()});
        EXPECT_GT(countLevel(plain, ": remark: "), 0u) << "the test's premise";
        EXPECT_EQ(instrumented, plain);
    }

    INSTANTIATE_TEST_SUITE_P(Families, RemarkFamilyTest,
                             ::testing::Values("-Rpass=inline", "-Rpass-missed=inline",
                                               "-Rpass-analysis=loop-vectorize",
                                               // LLVM 23 renamed the pass prolog-epilog.
                                               "-Rpass-analysis=prolog-?epilog"),
                             [](const ::testing::TestParamInfo<const char*>& info)
                             {
                                 switch (info.index)
                                 {
                                 case 0:
                                     return std::string("Passed");
                                 case 1:
                                     return std::string("Missed");
                                 case 2:
                                     return std::string("Analysis");
                                 default:
                                     return std::string("CodeGenerationAnalysis");
                                 }
                             });

    // -Rpass=<regex> selects remarks by pass name, and remarks are off without it.
    TEST_F(BackendDiagnosticsTest, InstrumentedRemarksAreFiltered)
    {
        auto [plain, instrumented] = plainAndInstrumented({"-Rpass=inl.ne"});
        EXPECT_EQ(instrumented, plain);
        EXPECT_EQ(countLevel(instrumented, ": remark: "), 1u);

        compilerlib::CompileResult unrequested = compileUnit(true, {});
        EXPECT_TRUE(unrequested.success) << unrequested.diagnostics;
        EXPECT_EQ(unrequested.diagnostics.find("remark"), std::string::npos)
            << unrequested.diagnostics;
    }

    TEST_F(BackendDiagnosticsTest, InstrumentedOptimizationFailureMatchesPlain)
    {
        auto [plain, instrumented] = plainAndInstrumented({});
        EXPECT_EQ(countLevel(plain, ": warning: loop not vectorized"), 1u) << "the test's premise";
        EXPECT_EQ(instrumented, plain);
    }

    // Code generation locates the frame size warning at the function's declaration, which
    // the instrumented path must still know after the frontend.
    TEST_F(BackendDiagnosticsTest, InstrumentedFunctionLocationsMatchPlain)
    {
        auto [plain, instrumented] = plainAndInstrumented({"-Wframe-larger-than=64"});
        EXPECT_EQ(countLevel(plain, ": warning: stack frame size"), 1u) << "the test's premise";
        EXPECT_EQ(instrumented, plain);
    }

    TEST_F(BackendDiagnosticsTest, WerrorMakesAnInstrumentedOptimizationFailureAnError)
    {
        compilerlib::CompileResult result = compileUnit(true, {"-Werror"});
        EXPECT_FALSE(result.success);
        EXPECT_EQ(
            countLevel(diagnosticsIn(result.diagnostics, source_), ": error: loop not vectorized"),
            1u)
            << result.diagnostics;
        EXPECT_FALSE(fs::exists(path("instrumented.o")));
    }

    class SilencedOptimizationFailureTest : public BackendDiagnosticsTest,
                                            public ::testing::WithParamInterface<const char*>
    {
    };

    TEST_P(SilencedOptimizationFailureTest, IsNotPrinted)
    {
        compilerlib::CompileResult result = compileUnit(true, {GetParam()});
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(result.diagnostics.find("loop not vectorized"), std::string::npos)
            << result.diagnostics;
    }

    std::string silencingOptionName(const ::testing::TestParamInfo<const char*>& info)
    {
        return info.index == 0 ? "NoWarnings" : "NoPassFailed";
    }

    INSTANTIATE_TEST_SUITE_P(Options, SilencedOptimizationFailureTest,
                             ::testing::Values("-w", "-Wno-pass-failed"), silencingOptionName);

    // The handler leaves the optimization record whole: it holds the remarks of
    // optimization and code generation, whichever -Rpass selects.
    TEST_F(BackendDiagnosticsTest, InstrumentedRecordWithRemarksMatchesPlain)
    {
        std::multiset<std::string> records[2];
        for (const bool instrument : {false, true})
        {
            compilerlib::CompileResult result =
                compileUnit(instrument, {"-Rpass=inline", "-fsave-optimization-record"});
            ASSERT_TRUE(result.success) << result.diagnostics;
            records[instrument] =
                recordedRemarks(path(instrument ? "instrumented.opt.yaml" : "plain.opt.yaml"));
        }
        EXPECT_FALSE(records[false].empty()) << "the test's premise";
        EXPECT_EQ(records[true], records[false]);
    }

    // A code generation error is reported where Clang reports it, and fails the compilation.
    TEST_F(BackendDiagnosticsTest, InstrumentedCodeGenerationErrorMatchesPlain)
    {
        const std::string source = CT_TEST_SOURCE_DIR "/examples/fixtures/codegen_error.c";
        std::multiset<std::string> errors[2];
        for (const bool instrument : {false, true})
        {
            ::testing::internal::CaptureStderr();
            compilerlib::CompileResult result = compilerlib::compile(
                {kElfTarget, "-c", source, "-o", path(instrument ? "instrumented.o" : "plain.o")},
                compilerlib::OutputMode::ToFile, instrument);
            EXPECT_EQ(::testing::internal::GetCapturedStderr(), "");
            EXPECT_FALSE(result.success);
            errors[instrument] = diagnosticsIn(result.diagnostics, source);
        }
        EXPECT_EQ(countLevel(errors[false], ": error: "), 1u) << "the test's premise";
        EXPECT_EQ(errors[true], errors[false]);
    }
    // At -O2, an unused new-expression in a function with a cleanup, here a local object's
    // destructor, is an invoke: the release of its unused result used to precede it.
    TEST_F(CompileTest, UnusedNewInAFunctionWithACleanupCompiles)
    {
        const char* source = R"(extern "C" int puts(const char*);

struct Guard
{
    ~Guard() { puts("guard"); }
};

int main()
{
    Guard guard;
    new int(4);
    return 0;
}
)";
        for (const char* autofree : {"--ct-no-autofree", "--ct-autofree"})
        {
            compilerlib::CompileResult result =
                compilerlib::compile({kElfTarget, "-O2", "-c", writeSource("unit.cpp", source),
                                      "-o", path("unit.o"), "--ct-modules=alloc", autofree},
                                     compilerlib::OutputMode::ToFile, /*instrument=*/true);
            EXPECT_TRUE(result.success) << autofree << "\n" << result.diagnostics;
        }
    }

    // The trace prints a double: a wider return value, such as long double on x86-64, is
    // truncated. Extending it gave invalid IR, and the compilation failed.
    TEST_F(CompileTest, TracedLongDoubleReturnIsTruncated)
    {
        compilerlib::CompileResult result = compilerlib::compile(
            {kElfTarget, "-S", "-emit-llvm", "--ct-modules=trace",
             writeSource("unit.c", "long double half(long double x) { return x / 2; }\n")},
            compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(result.llvmIR.find("fptrunc x86_fp80"), std::string::npos) << result.llvmIR;
    }

    // At -O0, `entry` lives in a slot written once, in the right operand of &&, which does not
    // dominate the loop body. The body's check uses the pointer loaded from the slot: the value
    // stored there is not defined on every path to it, and using it gave invalid IR.
    TEST_F(CompileTest, BoundsCheckOfAPointerAssignedInAConditionIsValid)
    {
        const char* source = R"(struct entry
{
    int status;
    struct entry* next;
};

struct entry* find(void);

int drain(int status)
{
    struct entry* entry;
    while (status && (entry = find()) != 0)
    {
        entry->status = status;
        status = 0;
    }
    return status;
}
)";
        compilerlib::CompileResult result = compilerlib::compile(
            {kElfTarget, "-O0", "-S", "-emit-llvm", writeSource("unit.c", source)},
            compilerlib::OutputMode::ToMemory, /*instrument=*/true);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(result.llvmIR.find("__ct_check_bounds"), std::string::npos) << result.llvmIR;
    }

    // --ct-optnone reaches the functions declared in namespaces and in extern "C" blocks,
    // which the frontend hands over whole.
    TEST_F(CompileTest, OptNoneReachesNamespacesAndLinkageBlocks)
    {
        const char* source = R"(namespace outer
{
    namespace inner
    {
        int twice(int x) { return x * 2; }
    }
}

extern "C"
{
    int thrice(int x) { return x * 3; }
}

int once(int x) { return x; }
)";
        compilerlib::CompileResult result =
            compilerlib::compile({kElfTarget, "-O2", "-S", "-emit-llvm", "--ct-optnone",
                                  writeSource("unit.cpp", source)},
                                 compilerlib::OutputMode::ToMemory);
        ASSERT_TRUE(result.success) << result.diagnostics;

        llvm::LLVMContext context;
        llvm::SMDiagnostic error;
        std::unique_ptr<llvm::Module> module =
            llvm::parseAssemblyString(result.llvmIR, error, context);
        ASSERT_NE(module, nullptr) << error.getMessage().str();
        for (const char* name : {"_ZN5outer5inner5twiceEi", "thrice", "_Z4oncei"})
        {
            const llvm::Function* function = module->getFunction(name);
            ASSERT_NE(function, nullptr) << name;
            EXPECT_TRUE(function->hasFnAttribute(llvm::Attribute::OptimizeNone)) << name;
        }
    }

    // An error of the driver's, reported while it builds the compilation: no job runs, as
    // with clang, whatever runs the jobs. Here, a working directory that does not exist, and a
    // profile that does not either.
    class DriverErrorTest : public CompileTest
    {
      protected:
        std::vector<std::string> inAMissingDirectory(std::vector<std::string> args) const
        {
            args.insert(args.begin(), {"-working-directory", path("missing")});
            args.push_back(writeSource("unit.c", "int value(void) { return 42; }\n"));
            return args;
        }

        static void expectTheDriversError(const std::string& diagnostics)
        {
            EXPECT_NE(diagnostics.find("unable to set working directory"), std::string::npos)
                << diagnostics;
        }
    };

    TEST_F(DriverErrorTest, FailsACompilationToMemory)
    {
        const compilerlib::CompileResult result = compilerlib::compile(
            inAMissingDirectory({"-S", "-emit-llvm"}), compilerlib::OutputMode::ToMemory);
        EXPECT_FALSE(result.success);
        EXPECT_EQ(result.llvmIR, "");
        expectTheDriversError(result.diagnostics);
    }

    TEST_F(DriverErrorTest, FailsACompilationToBitcodeInMemory)
    {
        const compilerlib::CompileResult result = compilerlib::compile(
            inAMissingDirectory({"-c", "-emit-llvm"}), compilerlib::OutputMode::ToMemoryBitcode);
        EXPECT_FALSE(result.success);
        EXPECT_EQ(result.llvmIR, "");
        expectTheDriversError(result.diagnostics);
    }

    TEST_F(DriverErrorTest, FailsAnInstrumentedCompilation)
    {
        const std::string object = path("unit.o");
        const compilerlib::CompileResult result =
            compilerlib::compile(inAMissingDirectory({"-c", "-o", object}),
                                 compilerlib::OutputMode::ToFile, /*instrument=*/true);
        EXPECT_FALSE(result.success);
        EXPECT_FALSE(fs::exists(object));
        expectTheDriversError(result.diagnostics);
    }

    TEST_F(DriverErrorTest, FailsACompilationToAModule)
    {
        llvm::LLVMContext context;
        const compilerlib::ModuleResult result =
            compilerlib::compileToModule(inAMissingDirectory({"-S", "-emit-llvm"}), context);
        EXPECT_FALSE(result.success);
        EXPECT_TRUE(result.module == nullptr);
        expectTheDriversError(result.diagnostics);
    }

    TEST_F(DriverErrorTest, FailsACompilationWhoseProfileIsMissing)
    {
        const compilerlib::CompileResult result = compilerlib::compile(
            {"-O1", "-fprofile-sample-use=" + path("missing.afdo"), "-S", "-emit-llvm",
             writeSource("unit.c", "int value(void) { return 42; }\n")},
            compilerlib::OutputMode::ToMemory);
        EXPECT_FALSE(result.success);
        EXPECT_NE(result.diagnostics.find("no such file or directory"), std::string::npos)
            << result.diagnostics;
    }

    // A warning of the driver's is no error: the compilation gives its output, and the
    // warning with it.
    TEST_F(DriverErrorTest, LeavesACompilationWithADriverWarningAlone)
    {
        const compilerlib::CompileResult result =
            compilerlib::compile({"-L" + path("libraries"), "-S", "-emit-llvm",
                                  writeSource("unit.c", "int value(void) { return 42; }\n")},
                                 compilerlib::OutputMode::ToMemory);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(result.llvmIR.find("ret i32 42"), std::string::npos);
        EXPECT_NE(result.diagnostics.find("argument unused during compilation"), std::string::npos)
            << result.diagnostics;
    }

    // -working-directory, as clang reads it: the sources, the include directories and the
    // files a compilation writes are relative to it.
    class WorkingDirectoryTest : public CompileTest
    {
      protected:
        // A project whose source includes its header through a relative include directory.
        std::string writeProject(const std::string& name, int value) const
        {
            writeSource((name + "/inc/value.h").c_str(),
                        ("#define VALUE " + std::to_string(value) + "\n").c_str());
            writeSource((name + "/unit.c").c_str(),
                        "#include \"value.h\"\nint value(void) { return VALUE; }\n");
            return path(name.c_str());
        }
    };

    // The linker runs as a program of its own, which starts in the process's working
    // directory: as clang does, a link with -working-directory moves the process to that
    // directory, and leaves it there. The test moves it back.
    TEST_F(WorkingDirectoryTest, LinkingRunsInTheDirectory)
    {
        const fs::path project = writeProject("project", 0);
        writeSource("project/main.c", "int value(void);\nint main(void) { return value(); }\n");
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "-Iinc", "unit.c", "main.c", "-o", "program"},
            compilerlib::OutputMode::ToFile);
        const fs::path linkDirectory = fs::current_path();
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(project / "program") || fs::exists(project / "program.exe"));
        EXPECT_EQ(fs::canonical(linkDirectory), fs::canonical(project));
    }

    // The assembler runs as a program of its own too. An empty source, which every target
    // assembles, gives its object in the directory.
    TEST_F(WorkingDirectoryTest, AssemblingRunsInTheDirectory)
    {
        writeSource("project/empty.s", "");
        const fs::path project = path("project");
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "-c", "empty.s", "-o", "empty.o"},
            compilerlib::OutputMode::ToFile);
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(project / "empty.o"));
    }

    class WorkingDirectoryOutputTest : public WorkingDirectoryTest,
                                       public ::testing::WithParamInterface<bool>
    {
    };

    // The directory resolves the source and the include directory, and receives the output
    // and the dependency file, instrumented or not.
    TEST_P(WorkingDirectoryOutputTest, ResolvesTheSourcesAndTheFilesWritten)
    {
        const fs::path project = writeProject("project", 42);
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result =
            compilerlib::compile({"-working-directory", project.string(), "-Iinc", "-c", "unit.c",
                                  "-MD", "-MF", "ct_wd_unit.d", "-o", "ct_wd_unit.o"},
                                 compilerlib::OutputMode::ToFile, /*instrument=*/GetParam());
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(project / "ct_wd_unit.o"));
        EXPECT_NE(readFile((project / "ct_wd_unit.d").string()).find("value.h"), std::string::npos);
        EXPECT_FALSE(fs::exists(processDirectory / "ct_wd_unit.o"));
        EXPECT_FALSE(fs::exists(processDirectory / "ct_wd_unit.d"));
    }

    // A compilation whose jobs all run in this process leaves the process's working
    // directory where it is, instrumented or not.
    TEST_P(WorkingDirectoryOutputTest, ProcessStaysInItsDirectory)
    {
        const fs::path project = writeProject("project", 42);
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "-Iinc", "-c", "unit.c", "-o", "unit.o"},
            compilerlib::OutputMode::ToFile, /*instrument=*/GetParam());
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(directoryAfter, processDirectory);
        EXPECT_TRUE(fs::exists(project / "unit.o"));
    }

    // The driver tells whether -ftime-trace=<path> names a file or a directory, to name the
    // trace after the output in a directory: a directory of the compilation's.
    TEST_P(WorkingDirectoryOutputTest, TimeTraceIsWrittenInADirectoryOfTheDirectory)
    {
        const fs::path project = writeProject("project", 42);
        fs::create_directories(project / "traces");
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result =
            compilerlib::compile({"-working-directory", project.string(), "-Iinc", "-c", "unit.c",
                                  "-o", "unit.o", "-ftime-trace=traces"},
                                 compilerlib::OutputMode::ToFile, /*instrument=*/GetParam());
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(readFile((project / "traces" / "unit.json").string()).find("traceEvents"),
                  std::string::npos)
            << result.diagnostics;
    }

    // The job opens the log of -diagnostic-log-file when it creates its diagnostics, by the
    // name it is given.
    TEST_P(WorkingDirectoryOutputTest, DiagnosticLogIsWrittenInTheDirectory)
    {
        const fs::path project = writeProject("project", 42);
        writeSource("project/warned.c", "#warning logged for the project\n");
        const fs::path processDirectory = fs::current_path();
        const fs::path strayLog = processDirectory / "ct_wd_diagnostics.log";
        std::error_code ignored;
        fs::remove(strayLog, ignored);
        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "-c", "warned.c", "-o", "warned.o", "-Xclang",
             "-diagnostic-log-file", "-Xclang", "ct_wd_diagnostics.log"},
            compilerlib::OutputMode::ToFile, /*instrument=*/GetParam());
        fs::current_path(processDirectory);
        const bool stray = fs::exists(strayLog);
        fs::remove(strayLog, ignored);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(
            readFile((project / "ct_wd_diagnostics.log").string()).find("logged for the project"),
            std::string::npos);
        EXPECT_FALSE(stray);
    }

    // After an error of the driver's, no job runs (#264), not even the assembler, which runs as a
    // program of its own, as a link does, and needs no runtime when instrumented: the process
    // stays where it is, whether the driver or compilerlib runs the jobs (#267).
    TEST_P(WorkingDirectoryOutputTest, CompilationWithADriverErrorLeavesTheProcessInItsDirectory)
    {
        writeSource("project/empty.s", "");
        const fs::path project = path("project");
        const fs::path processDirectory = fs::current_path();
        const compilerlib::CompileResult result =
            compilerlib::compile({"-working-directory", project.string(), "-c", "empty.s", "-o",
                                  "empty.o", "-fno-such-flag"},
                                 compilerlib::OutputMode::ToFile, /*instrument=*/GetParam());
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        EXPECT_FALSE(result.success);
        EXPECT_NE(result.diagnostics.find("unknown argument"), std::string::npos)
            << result.diagnostics;
        EXPECT_FALSE(fs::exists(project / "empty.o"));
        EXPECT_EQ(directoryAfter, processDirectory);
    }

    INSTANTIATE_TEST_SUITE_P(Instrumentation, WorkingDirectoryOutputTest, ::testing::Bool(),
                             [](const ::testing::TestParamInfo<bool>& info)
                             { return info.param ? "Instrumented" : "Plain"; });

    // Output in memory takes a single -cc1 job: a source compiled without -c or -S, which a link
    // would follow, is refused before any job runs, and leaves the process where it is, though
    // the link would have moved it (#267).
    class WorkingDirectoryRefusalTest
        : public WorkingDirectoryTest,
          public ::testing::WithParamInterface<compilerlib::OutputMode>
    {
    };

    TEST_P(WorkingDirectoryRefusalTest, RefusedCompilationLeavesTheProcessInItsDirectory)
    {
        const fs::path project = writeProject("project", 42);
        const fs::path processDirectory = fs::current_path();
        const compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "-Iinc", "unit.c"}, GetParam());
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        EXPECT_FALSE(result.success);
        EXPECT_NE(
            result.diagnostics.find("in-memory output only supports a single compilation job"),
            std::string::npos)
            << result.diagnostics;
        EXPECT_EQ(directoryAfter, processDirectory);
    }

    INSTANTIATE_TEST_SUITE_P(InMemory, WorkingDirectoryRefusalTest,
                             ::testing::Values(compilerlib::OutputMode::ToMemory,
                                               compilerlib::OutputMode::ToMemoryBitcode),
                             [](const ::testing::TestParamInfo<compilerlib::OutputMode>& info) {
                                 return info.param == compilerlib::OutputMode::ToMemory ? "IR"
                                                                                        : "Bitcode";
                             });

    // compileToModule takes a single -cc1 job too.
    TEST_F(WorkingDirectoryTest, RefusedCompilationToAModuleLeavesTheProcessInItsDirectory)
    {
        const fs::path project = writeProject("project", 42);
        const fs::path processDirectory = fs::current_path();
        llvm::LLVMContext context;
        const compilerlib::ModuleResult result = compilerlib::compileToModule(
            {"-working-directory", project.string(), "-Iinc", "unit.c"}, context);
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        EXPECT_FALSE(result.success);
        EXPECT_TRUE(result.module == nullptr);
        EXPECT_NE(
            result.diagnostics.find("in-memory output only supports a single compilation job"),
            std::string::npos)
            << result.diagnostics;
        EXPECT_EQ(directoryAfter, processDirectory);
    }

    // With -fdriver-only, clang's driver only logs the jobs, as it only prints them with -###:
    // no job runs, and the process stays where it is (#267).
    TEST_F(WorkingDirectoryTest, DriverOnlyCompilationLeavesTheProcessInItsDirectory)
    {
        const fs::path project = writeProject("project", 42);
        writeSource("project/main.c", "int value(void);\nint main(void) { return value(); }\n");
        const fs::path processDirectory = fs::current_path();
        const compilerlib::CompileResult result =
            compilerlib::compile({"-working-directory", project.string(), "-Iinc", "unit.c",
                                  "main.c", "-o", "program", "-fdriver-only"},
                                 compilerlib::OutputMode::ToFile);
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_FALSE(fs::exists(project / "program") || fs::exists(project / "program.exe"));
        EXPECT_EQ(directoryAfter, processDirectory);
    }

    // Where clang's driver runs the jobs, -### only prints them: the process stays where it is.
    TEST_F(WorkingDirectoryTest, PrintedCompilationLeavesTheProcessInItsDirectory)
    {
        const fs::path project = writeProject("project", 42);
        writeSource("project/main.c", "int value(void);\nint main(void) { return value(); }\n");
        const fs::path processDirectory = fs::current_path();
        const compilerlib::CompileResult result =
            compilerlib::compile({"-working-directory", project.string(), "-Iinc", "unit.c",
                                  "main.c", "-o", "program", "-###"},
                                 compilerlib::OutputMode::ToFile);
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_FALSE(fs::exists(project / "program") || fs::exists(project / "program.exe"));
        EXPECT_EQ(directoryAfter, processDirectory);
    }

    // -### prints the jobs and -fdriver-only logs them, and neither runs any, also where
    // compilerlib runs the jobs itself: instrumented, with --ct-optnone, to memory or to a
    // module (#270).
    class ListedJobsTest : public WorkingDirectoryTest,
                           public ::testing::WithParamInterface<const char*>
    {
    };

    TEST_P(ListedJobsTest, InstrumentedCompilationWritesNoObject)
    {
        const std::string object = path("unit.o");
        const compilerlib::CompileResult result = compilerlib::compile(
            {GetParam(), "-c", writeSource("unit.c", "int value(void) { return 42; }\n"), "-o",
             object},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_FALSE(fs::exists(object));
    }

    // The link would run in the process's working directory, which does not move then, and
    // write the program there: the compilation starts from a directory of the test's own.
    TEST_P(ListedJobsTest, OptnoneLinkWritesNoProgram)
    {
        const fs::path project = writeProject("project", 42);
        writeSource("project/main.c", "int value(void);\nint main(void) { return value(); }\n");
        const fs::path launch = path("launch");
        fs::create_directories(launch);
        const fs::path processDirectory = fs::current_path();
        fs::current_path(launch);
        const compilerlib::CompileResult result =
            compilerlib::compile({"-working-directory", project.string(), "-Iinc", "unit.c",
                                  "main.c", "-o", "program", GetParam(), "--ct-optnone"},
                                 compilerlib::OutputMode::ToFile);
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_FALSE(fs::exists(project / "program") || fs::exists(project / "program.exe"));
        EXPECT_FALSE(fs::exists(launch / "program") || fs::exists(launch / "program.exe"));
        EXPECT_EQ(fs::canonical(directoryAfter), fs::canonical(launch));
    }

    TEST_P(ListedJobsTest, CompilationToMemoryGivesNoIR)
    {
        const compilerlib::CompileResult result =
            compilerlib::compile({GetParam(), "-S", "-emit-llvm",
                                  writeSource("unit.c", "int value(void) { return 42; }\n")},
                                 compilerlib::OutputMode::ToMemory);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(result.llvmIR, "");
    }

    TEST_P(ListedJobsTest, CompilationToBitcodeInMemoryGivesNoBitcode)
    {
        const compilerlib::CompileResult result =
            compilerlib::compile({GetParam(), "-c", "-emit-llvm",
                                  writeSource("unit.c", "int value(void) { return 42; }\n")},
                                 compilerlib::OutputMode::ToMemoryBitcode);
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_EQ(result.llvmBitcode, "");
    }

    // A module needs a job that runs: the call fails, and says why.
    TEST_P(ListedJobsTest, CompilationToAModuleFails)
    {
        llvm::LLVMContext context;
        const compilerlib::ModuleResult result = compilerlib::compileToModule(
            {GetParam(), "-S", "-emit-llvm",
             writeSource("unit.c", "int value(void) { return 42; }\n")},
            context);
        EXPECT_FALSE(result.success);
        EXPECT_TRUE(result.module == nullptr);
        EXPECT_NE(result.diagnostics.find("a module needs a job that runs"), std::string::npos)
            << result.diagnostics;
    }

    INSTANTIATE_TEST_SUITE_P(Options, ListedJobsTest, ::testing::Values("-###", "-fdriver-only"),
                             [](const ::testing::TestParamInfo<const char*>& info) {
                                 return std::string(info.param) == "-###" ? "HashHashHash"
                                                                          : "DriverOnly";
                             });

    // Where compilerlib runs the jobs, -### prints them as clang's driver does.
    TEST_F(CompileTest, HashHashHashPrintsTheJobsOfAnInstrumentedCompilation)
    {
        ::testing::internal::CaptureStderr();
        const compilerlib::CompileResult result = compilerlib::compile(
            {"-###", "-c", writeSource("unit.c", "int value(void) { return 42; }\n"), "-o",
             path("unit.o")},
            compilerlib::OutputMode::ToFile, /*instrument=*/true);
        const std::string printed = ::testing::internal::GetCapturedStderr();
        EXPECT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(printed.find("\"-cc1\""), std::string::npos) << printed;
    }

    // A relative directory is relative to the process's working directory, for the driver
    // and for the jobs it gives the option to.
    TEST_F(WorkingDirectoryTest, RelativeDirectoryIsRelativeToTheProcess)
    {
        const fs::path processDirectory = fs::current_path();
        const fs::path relative = fs::relative(writeProject("project", 42), processDirectory);
        if (relative.empty())
            GTEST_SKIP() << "no relative path from the working directory to the test's";
        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory=" + relative.string(), "-Iinc", "-S", "-emit-llvm", "unit.c"},
            compilerlib::OutputMode::ToMemory);
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(result.llvmIR.find("ret i32 42"), std::string::npos) << result.llvmIR;
    }

    // Objects alone are read before the link, to choose between the C and C++ drivers: they
    // are read in the directory too.
    TEST_F(WorkingDirectoryTest, ObjectsAreLinkedFromTheDirectory)
    {
        const fs::path project = writeProject("project", 0);
        writeSource("project/main.c", "int value(void);\nint main(void) { return value(); }\n");
        const fs::path processDirectory = fs::current_path();
        for (const char* name : {"unit", "main"})
        {
            const std::string source = std::string(name) + ".c";
            const std::string object = std::string(name) + ".o";
            compilerlib::CompileResult compiled = compilerlib::compile(
                {"-working-directory", project.string(), "-Iinc", "-c", source, "-o", object},
                compilerlib::OutputMode::ToFile);
            fs::current_path(processDirectory);
            ASSERT_TRUE(compiled.success) << compiled.diagnostics;
        }

        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "unit.o", "main.o", "-o", "program"},
            compilerlib::OutputMode::ToFile);
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(project / "program") || fs::exists(project / "program.exe"));
    }

    // A -cc1 job reads some files through its file system rather than through its file
    // manager, such as a sanitizer's ignore list, which the driver also reads first: both
    // read it in the directory.
    TEST_F(WorkingDirectoryTest, IgnoreListIsReadInTheDirectory)
    {
        const fs::path project = writeProject("project", 42);
        writeSource("project/ignore.txt", "fun:value\n");
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "-Iinc", "-fsanitize=undefined",
             "-fsanitize-ignorelist=ignore.txt", "-c", "unit.c", "-o", "unit.o"},
            compilerlib::OutputMode::ToFile);
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(project / "unit.o"));
    }

    // The driver itself writes the fragment of a compilation database that -MJ asks for: in
    // the directory, as clang does.
    TEST_F(WorkingDirectoryTest, CompilationDatabaseFragmentIsWrittenInTheDirectory)
    {
        const fs::path project = writeProject("project", 42);
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result =
            compilerlib::compile({"-working-directory", project.string(), "-Iinc", "-c", "unit.c",
                                  "-o", "unit.o", "-MJ", "unit.json"},
                                 compilerlib::OutputMode::ToFile);
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_NE(readFile((project / "unit.json").string()).find("\"unit.c\""), std::string::npos);
        EXPECT_FALSE(fs::exists(processDirectory / "unit.json"));
    }

    // The -cc1 job writes the statistics file of -save-stats=cwd: in the directory too.
    TEST_F(WorkingDirectoryTest, StatisticsAreWrittenInTheDirectory)
    {
        const fs::path project = writeProject("project", 42);
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result =
            compilerlib::compile({"-working-directory", project.string(), "-Iinc", "-c", "unit.c",
                                  "-o", "unit.o", "-save-stats=cwd"},
                                 compilerlib::OutputMode::ToFile);
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(project / "unit.stats"));
        EXPECT_FALSE(fs::exists(processDirectory / "unit.stats"));
    }

    // The driver checks that the profile of -fprofile-sample-use= exists before the job reads
    // it, through the process's file system: the profile of the directory.
    TEST_F(WorkingDirectoryTest, SampleProfileIsReadInTheDirectory)
    {
        const fs::path project = writeProject("project", 42);
        writeSource("project/ct_wd_samples.txt", "value:100:10\n 1: 10\n");
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "-Iinc", "-O1",
             "-fprofile-sample-use=ct_wd_samples.txt", "-c", "unit.c", "-o", "unit.o"},
            compilerlib::OutputMode::ToFile);
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(project / "unit.o"));
    }

    // The driver reads the time of the file of -fbuild-session-file= the same way.
    TEST_F(WorkingDirectoryTest, BuildSessionFileIsReadInTheDirectory)
    {
        const fs::path project = writeProject("project", 42);
        writeSource("project/ct_wd_session.stamp", "");
        const fs::path processDirectory = fs::current_path();
        compilerlib::CompileResult result = compilerlib::compile(
            {"-working-directory", project.string(), "-Iinc", "-fmodules",
             "-fmodules-cache-path=cache", "-fbuild-session-file=ct_wd_session.stamp", "-c",
             "unit.c", "-o", "unit.o"},
            compilerlib::OutputMode::ToFile);
        fs::current_path(processDirectory);
        ASSERT_TRUE(result.success) << result.diagnostics;
        EXPECT_TRUE(fs::exists(project / "unit.o"));
    }

    // The driver removes the files of a job that fails, by the names it keeps for them apart
    // from the job's arguments: the output in the directory, and no file of that name in
    // the process's working directory.
    class WorkingDirectoryFailureTest : public WorkingDirectoryTest
    {
      protected:
        // Compiles a source that does not compile, with `output` after it, in a project that
        // has objects from before, from a directory that has files of the same names.
        compilerlib::CompileResult compileBrokenUnit(const std::vector<std::string>& output)
        {
            writeSource("host/project/unit.c", "#error does not compile\n");
            for (const char* object : kObjects)
            {
                writeSource((std::string("host/project/") + object).c_str(), "of the project");
                writeSource((std::string("host/") + object).c_str(), "of the host");
            }
            std::vector<std::string> args{"-working-directory", path("host/project"), "-c",
                                          "unit.c"};
            args.insert(args.end(), output.begin(), output.end());
            const fs::path processDirectory = fs::current_path();
            fs::current_path(path("host"));
            compilerlib::CompileResult result =
                compilerlib::compile(args, compilerlib::OutputMode::ToFile);
            fs::current_path(processDirectory);
            return result;
        }

        void expectTheFilesOfTheHost(void) const
        {
            for (const char* object : kObjects)
                EXPECT_EQ(readFile(path((std::string("host/") + object).c_str())), "of the host")
                    << object;
        }

        bool projectHas(const char* object) const
        {
            return fs::exists(path((std::string("host/project/") + object).c_str()));
        }

        // The default name of the object, which the target decides.
        static constexpr const char* kObjects[] = {"unit.o", "unit.obj"};
    };

    TEST_F(WorkingDirectoryFailureTest, RemovesTheOutputOfTheDirectoryOnly)
    {
        const compilerlib::CompileResult result = compileBrokenUnit({"-o", "unit.o"});
        EXPECT_FALSE(result.success);
        EXPECT_FALSE(projectHas("unit.o"));
        expectTheFilesOfTheHost();
    }

    TEST_F(WorkingDirectoryFailureTest, RemovesTheDefaultOutputOfTheDirectoryOnly)
    {
        const compilerlib::CompileResult result = compileBrokenUnit({});
        EXPECT_FALSE(result.success);
        EXPECT_FALSE(projectHas("unit.o") && projectHas("unit.obj"));
        expectTheFilesOfTheHost();
    }

    // Compilations from several threads at once, each in a project of its own whose header
    // has the same name: each reads its own, and the process's working directory stays
    // where it is.
    class ConcurrentCompilationTest : public WorkingDirectoryTest,
                                      public ::testing::WithParamInterface<bool>
    {
    };

    TEST_P(ConcurrentCompilationTest, EachReadsItsOwnWorkingDirectory)
    {
        constexpr int kThreads = 8;
        constexpr int kRounds = 3;
        std::vector<std::string> projects;
        for (int i = 0; i < kThreads; ++i)
            projects.push_back(writeProject("project" + std::to_string(i), 100 + i));
        const fs::path processDirectory = fs::current_path();

        std::vector<std::string> failures(kThreads);
        std::vector<std::thread> threads;
        for (int i = 0; i < kThreads; ++i)
        {
            threads.emplace_back(
                [&, i]
                {
                    const std::string expected = "ret i32 " + std::to_string(100 + i);
                    for (int round = 0; round < kRounds && failures[i].empty(); ++round)
                    {
                        compilerlib::CompileResult result = compilerlib::compile(
                            {"-working-directory", projects[i], "-Iinc", "-S", "-emit-llvm",
                             "unit.c"},
                            compilerlib::OutputMode::ToMemory, /*instrument=*/GetParam());
                        if (!result.success)
                            failures[i] = result.diagnostics;
                        else if (result.llvmIR.find(expected) == std::string::npos)
                            failures[i] = "no \"" + expected + "\" in\n" + result.llvmIR;
                    }
                });
        }
        for (std::thread& thread : threads)
            thread.join();
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        for (int i = 0; i < kThreads; ++i)
            EXPECT_EQ(failures[i], "") << "thread " << i;
        EXPECT_EQ(directoryAfter, processDirectory);
    }

    // compileToModule too, each thread with a context of its own: each module comes from
    // its own project, and the process's working directory stays where it is.
    TEST_P(ConcurrentCompilationTest, EachModuleComesFromItsOwnWorkingDirectory)
    {
        constexpr int kThreads = 8;
        constexpr int kRounds = 3;
        std::vector<std::string> projects;
        for (int i = 0; i < kThreads; ++i)
            projects.push_back(writeProject("project" + std::to_string(i), 100 + i));
        const fs::path processDirectory = fs::current_path();

        std::vector<std::string> failures(kThreads);
        std::vector<std::thread> threads;
        for (int i = 0; i < kThreads; ++i)
        {
            threads.emplace_back(
                [&, i]
                {
                    const std::string expected = "ret i32 " + std::to_string(100 + i);
                    llvm::LLVMContext context;
                    for (int round = 0; round < kRounds && failures[i].empty(); ++round)
                    {
                        compilerlib::ModuleResult result =
                            compilerlib::compileToModule({"-working-directory", projects[i],
                                                          "-Iinc", "-S", "-emit-llvm", "unit.c"},
                                                         context, /*instrument=*/GetParam());
                        if (!result.success)
                            failures[i] = result.diagnostics;
                        else if (printed(*result.module).find(expected) == std::string::npos)
                            failures[i] = "no \"" + expected + "\" in\n" + printed(*result.module);
                    }
                });
        }
        for (std::thread& thread : threads)
            thread.join();
        const fs::path directoryAfter = fs::current_path();
        fs::current_path(processDirectory);
        for (int i = 0; i < kThreads; ++i)
            EXPECT_EQ(failures[i], "") << "thread " << i;
        EXPECT_EQ(directoryAfter, processDirectory);
    }

    INSTANTIATE_TEST_SUITE_P(Instrumentation, ConcurrentCompilationTest, ::testing::Bool(),
                             [](const ::testing::TestParamInfo<bool>& info)
                             { return info.param ? "Instrumented" : "Plain"; });
} // namespace
