// SPDX-License-Identifier: Apache-2.0
// Runs the allocation pass on hand-written IR and checks which calls it rewrites: an
// allocation is tracked when the call itself is user code, and a release is rewritten
// wherever it is, so that a tracked block released by a system header is seen. Then
// which allocations it releases before the function returns (auto-free): only those
// that cannot be used after the return, and only with valid IR.
#include "compilerlib/instrumentation/alloc.hpp"

#include <llvm/AsmParser/Parser.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/InstIterator.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/raw_ostream.h>

#include <gtest/gtest.h>

#include <algorithm>
#include <memory>
#include <string>
#include <utility>
#include <vector>

namespace
{
    // user.cpp holds the user functions; allocate.h, under a system include directory,
    // the library's. The call in @inlined is a library call inlined into user code.
    constexpr const char* kModule = R"(
declare ptr @_Znwm(i64)
declare void @_ZdlPv(ptr)

define ptr @user() !dbg !10 {
  %block = call ptr @_Znwm(i64 4), !dbg !11
  ret ptr %block
}

define ptr @inlined() !dbg !12 {
  %block = call ptr @_Znwm(i64 4), !dbg !14
  ret ptr %block
}

define linkonce_odr ptr @library_allocate() !dbg !16 {
  %block = call ptr @_Znwm(i64 4), !dbg !17
  ret ptr %block
}

define linkonce_odr void @library_release(ptr %block) !dbg !18 {
  call void @_ZdlPv(ptr %block), !dbg !19
  ret void
}

!llvm.dbg.cu = !{!0}
!llvm.module.flags = !{!2}

!0 = distinct !DICompileUnit(language: DW_LANG_C_plus_plus_14, file: !1, emissionKind: LineTablesOnly)
!1 = !DIFile(filename: "user.cpp", directory: "/work")
!2 = !{i32 2, !"Debug Info Version", i32 3}
!3 = !DIFile(filename: "__memory/allocate.h", directory: "/usr/include/c++/v1")
!4 = !DISubroutineType(types: !{})
!10 = distinct !DISubprogram(name: "user", scope: !1, file: !1, line: 1, type: !4, spFlags: DISPFlagDefinition, unit: !0)
!11 = !DILocation(line: 2, column: 3, scope: !10)
!12 = distinct !DISubprogram(name: "inlined", scope: !1, file: !1, line: 5, type: !4, spFlags: DISPFlagDefinition, unit: !0)
!13 = distinct !DISubprogram(name: "allocate", scope: !3, file: !3, line: 30, type: !4, spFlags: DISPFlagDefinition, unit: !0)
!14 = !DILocation(line: 37, column: 10, scope: !13, inlinedAt: !15)
!15 = !DILocation(line: 6, column: 3, scope: !12)
!16 = distinct !DISubprogram(name: "library_allocate", scope: !3, file: !3, line: 40, type: !4, spFlags: DISPFlagDefinition, unit: !0)
!17 = !DILocation(line: 41, column: 3, scope: !16)
!18 = distinct !DISubprogram(name: "library_release", scope: !3, file: !3, line: 50, type: !4, spFlags: DISPFlagDefinition, unit: !0)
!19 = !DILocation(line: 51, column: 3, scope: !18)
)";

    class InstrumentedModuleTest : public ::testing::Test
    {
      protected:
        // Parses `ir` and runs the allocation pass on it, which must leave valid IR.
        void instrument(const char* ir)
        {
            llvm::SMDiagnostic parseError;
            module_ = llvm::parseAssemblyString(ir, parseError, context_);
            ASSERT_NE(module_, nullptr) << parseError.getMessage().str();
            compilerlib::wrapAllocCalls(*module_);

            std::string problems;
            llvm::raw_string_ostream stream(problems);
            ASSERT_FALSE(llvm::verifyModule(*module_, &stream)) << stream.str();
        }

        // Names of the functions @function calls, in order, including those called with
        // another function type than they are declared with, as clang calls Objective-C
        // selector stubs.
        std::vector<std::string> callees(const char* function) const
        {
            std::vector<std::string> names;
            for (llvm::Instruction& inst : llvm::instructions(*module_->getFunction(function)))
            {
                if (auto* call = llvm::dyn_cast<llvm::CallBase>(&inst))
                {
                    if (auto* callee = llvm::dyn_cast<llvm::Function>(
                            call->getCalledOperand()->stripPointerCasts()))
                        names.push_back(callee->getName().str());
                }
            }
            return names;
        }

        llvm::LLVMContext context_;
        std::unique_ptr<llvm::Module> module_;
    };

    class AllocPassTest : public InstrumentedModuleTest
    {
      protected:
        void SetUp() override
        {
            instrument(kModule);
        }
    };

    TEST_F(AllocPassTest, UserAllocationIsTracked)
    {
        EXPECT_EQ(callees("user"), std::vector<std::string>{"__ct_new"});
    }

    TEST_F(AllocPassTest, LibraryAllocationInlinedIntoUserCodeStaysUntracked)
    {
        EXPECT_EQ(callees("inlined"), std::vector<std::string>{"_Znwm"});
    }

    TEST_F(AllocPassTest, LibraryAllocationStaysUntracked)
    {
        EXPECT_EQ(callees("library_allocate"), std::vector<std::string>{"_Znwm"});
    }

    TEST_F(AllocPassTest, LibraryReleaseGoesThroughTheRuntime)
    {
        EXPECT_EQ(callees("library_release"), std::vector<std::string>{"__ct_delete"});
    }

    // Before the module's static initializers, which may register exit-time code that
    // releases blocks: programs may give their own constructors priority 101 and above.
    TEST_F(AllocPassTest, ModuleSchedulesTheLeakReportBeforeItsConstructors)
    {
        const llvm::GlobalVariable* ctors = module_->getGlobalVariable("llvm.global_ctors");
        ASSERT_NE(ctors, nullptr);
        const auto* entries = llvm::dyn_cast<llvm::ConstantArray>(ctors->getInitializer());
        ASSERT_NE(entries, nullptr);
        int scheduled = 0;
        for (const llvm::Use& use : entries->operands())
        {
            const auto* entry = llvm::cast<llvm::ConstantStruct>(use.get());
            const auto* function = llvm::dyn_cast<llvm::Function>(entry->getOperand(1));
            if (function && function->getName() == "__ct_schedule_leak_report")
            {
                ++scheduled;
                EXPECT_LT(llvm::cast<llvm::ConstantInt>(entry->getOperand(0))->getZExtValue(),
                          101u);
            }
        }
        EXPECT_EQ(scheduled, 1);
    }

    using AutoFreeTest = InstrumentedModuleTest;

    TEST_F(AutoFreeTest, AllocationUsedOnlyInItsFunctionIsReleasedBeforeTheReturn)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @local() {
  %block = call ptr @malloc(i64 8)
  store i8 1, ptr %block
  ret void
}
)");
        EXPECT_EQ(callees("local"), (std::vector<std::string>{"__ct_malloc", "__ct_autofree"}));
    }

    // An unused allocation by an invoke, as in a function with cleanups: the release goes
    // where the call returns normally, the only place its result is available.
    TEST_F(AutoFreeTest, UnusedInvokedAllocationIsReleasedOnTheNormalPath)
    {
        instrument(R"(
declare ptr @malloc(i64)
declare i32 @__gxx_personality_v0(...)

define void @unused_invoked() personality ptr @__gxx_personality_v0 {
entry:
  %block = invoke ptr @malloc(i64 8)
          to label %done unwind label %failed

done:
  ret void

failed:
  %pad = landingpad { ptr, i32 } cleanup
  resume { ptr, i32 } %pad
}
)");
        EXPECT_EQ(callees("unused_invoked"),
                  (std::vector<std::string>{"__ct_malloc_unreachable", "__ct_autofree"}));
        for (llvm::Instruction& inst : llvm::instructions(*module_->getFunction("unused_invoked")))
        {
            if (auto* call = llvm::dyn_cast<llvm::CallInst>(&inst))
                EXPECT_EQ(call->getParent()->getName(), "done");
        }
    }

    // The same, when the normal destination has another predecessor and a PHI: the release
    // goes into a block of its own on the invoke's edge, which the PHI then comes from.
    TEST_F(AutoFreeTest, UnusedInvokedAllocationIsReleasedOnASplitEdge)
    {
        instrument(R"(
declare ptr @malloc(i64)
declare i32 @__gxx_personality_v0(...)

define i32 @unused_invoked_shared(i1 %allocate) personality ptr @__gxx_personality_v0 {
entry:
  br i1 %allocate, label %call, label %join

call:
  %block = invoke ptr @malloc(i64 8)
          to label %join unwind label %failed

join:
  %result = phi i32 [ 1, %call ], [ 0, %entry ]
  ret i32 %result

failed:
  %pad = landingpad { ptr, i32 } cleanup
  resume { ptr, i32 } %pad
}
)");
        llvm::Function& function = *module_->getFunction("unused_invoked_shared");
        EXPECT_EQ(callees("unused_invoked_shared"),
                  (std::vector<std::string>{"__ct_malloc_unreachable", "__ct_autofree"}));
        llvm::BasicBlock* release = nullptr;
        for (llvm::Instruction& inst : llvm::instructions(function))
        {
            if (auto* call = llvm::dyn_cast<llvm::CallInst>(&inst))
                release = call->getParent();
        }
        ASSERT_NE(release, nullptr);
        llvm::BasicBlock* call = nullptr;
        llvm::BasicBlock* join = nullptr;
        for (llvm::BasicBlock& block : function)
        {
            if (block.getName() == "call")
                call = &block;
            else if (block.getName() == "join")
                join = &block;
        }
        ASSERT_NE(call, nullptr);
        ASSERT_NE(join, nullptr);
        EXPECT_EQ(release->getSinglePredecessor(), call);
        EXPECT_EQ(release->getSingleSuccessor(), join);
        auto* phi = llvm::cast<llvm::PHINode>(&join->front());
        EXPECT_GE(phi->getBasicBlockIndex(release), 0);
        EXPECT_LT(phi->getBasicBlockIndex(call), 0);
    }

    bool callsAutoFree(const std::vector<std::string>& callees)
    {
        return std::find(callees.begin(), callees.end(), "__ct_autofree") != callees.end();
    }

    // Under -fsanitize=thread, LLVM's ThreadSanitizer pass checks each memory access with a
    // `void __tsan_<access><size>(ptr)` call, before the passes run. The check keeps no
    // copy of the address: the slot and the block it is given do not escape through it.
    TEST_F(AutoFreeTest, ThreadSanitizerChecksOnASlotDoNotKeepTheBlock)
    {
        instrument(R"(
declare ptr @malloc(i64)
declare void @__tsan_write8(ptr)
declare void @__tsan_read8(ptr)
declare void @__tsan_write1(ptr)

define void @checked_slot() {
  %slot = alloca ptr
  %block = call ptr @malloc(i64 8)
  call void @__tsan_write8(ptr %slot)
  store ptr %block, ptr %slot
  call void @__tsan_read8(ptr %slot)
  %copy = load ptr, ptr %slot
  call void @__tsan_write1(ptr %copy)
  ret void
}
)");
        EXPECT_TRUE(callsAutoFree(callees("checked_slot")));
    }

    TEST_F(AutoFreeTest, ThreadSanitizerChecksOnABlockDoNotKeepIt)
    {
        instrument(R"(
declare ptr @malloc(i64)
declare void @__tsan_unaligned_write4(ptr)
declare void @__tsan_read_write2(ptr)

define void @checked_block() {
  %block = call ptr @malloc(i64 8)
  %field = getelementptr i8, ptr %block, i64 1
  call void @__tsan_unaligned_write4(ptr %field)
  store i32 1, ptr %field, align 1
  call void @__tsan_read_write2(ptr %block)
  store i16 2, ptr %block
  ret void
}
)");
        EXPECT_TRUE(callsAutoFree(callees("checked_block")));
    }

    // A call that may keep the pointer still makes it escape: a function of the program, a
    // ThreadSanitizer entry point that is not an access check, and an access check's name
    // with another signature.
    TEST_F(AutoFreeTest, ProgramFunctionKeepsTheBlock)
    {
        instrument(R"(
declare ptr @malloc(i64)
declare void @remember(ptr)

define void @remembered() {
  %block = call ptr @malloc(i64 8)
  call void @remember(ptr %block)
  ret void
}
)");
        EXPECT_FALSE(callsAutoFree(callees("remembered")));
    }

    TEST_F(AutoFreeTest, ThreadSanitizerRangeCheckKeepsTheBlock)
    {
        instrument(R"(
declare ptr @malloc(i64)
declare void @__tsan_read_range(ptr, i64)

define void @range_checked() {
  %block = call ptr @malloc(i64 8)
  call void @__tsan_read_range(ptr %block, i64 8)
  ret void
}
)");
        EXPECT_FALSE(callsAutoFree(callees("range_checked")));
    }

    TEST_F(AutoFreeTest, AccessCheckNameWithAnotherSignatureKeepsTheBlock)
    {
        instrument(R"(
declare ptr @malloc(i64)
declare ptr @__tsan_read8(ptr)

define void @renamed() {
  %block = call ptr @malloc(i64 8)
  %kept = call ptr @__tsan_read8(ptr %block)
  ret void
}
)");
        EXPECT_FALSE(callsAutoFree(callees("renamed")));
    }

    TEST_F(AutoFreeTest, AllocationCopiedBetweenLocalSlotsIsReleasedBeforeTheReturn)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @local_copy() {
  %first = alloca ptr
  %second = alloca ptr
  %block = call ptr @malloc(i64 8)
  store ptr %block, ptr %first
  %copy = load ptr, ptr %first
  store ptr %copy, ptr %second
  ret void
}
)");
        EXPECT_EQ(callees("local_copy"),
                  (std::vector<std::string>{"__ct_malloc", "__ct_autofree"}));
    }

    // Clang at -O0: `struct node* head = node; return head;`.
    TEST_F(AutoFreeTest, AllocationReturnedThroughASecondLocalSlotIsKept)
    {
        instrument(R"(
declare ptr @malloc(i64)

define ptr @make() {
  %node = alloca ptr
  %head = alloca ptr
  %block = call ptr @malloc(i64 16)
  store ptr %block, ptr %node
  %copy = load ptr, ptr %node
  store ptr %copy, ptr %head
  %result = load ptr, ptr %head
  ret ptr %result
}
)");
        EXPECT_EQ(callees("make"), std::vector<std::string>{"__ct_malloc"});
    }

    // Clang at -O0: a list built in a loop, `node->next = head; head = node;`.
    TEST_F(AutoFreeTest, ListBuiltInALoopIsKept)
    {
        instrument(R"(
declare ptr @malloc(i64)

define ptr @build(i32 %length) {
entry:
  %head = alloca ptr
  %node = alloca ptr
  %i = alloca i32
  store ptr null, ptr %head
  store i32 0, ptr %i
  br label %cond

cond:
  %n = load i32, ptr %i
  %more = icmp slt i32 %n, %length
  br i1 %more, label %body, label %done

body:
  %block = call ptr @malloc(i64 8)
  store ptr %block, ptr %node
  %previous = load ptr, ptr %head
  %current = load ptr, ptr %node
  %next_field = getelementptr inbounds { ptr }, ptr %current, i32 0, i32 0
  store ptr %previous, ptr %next_field
  %copy = load ptr, ptr %node
  store ptr %copy, ptr %head
  %incremented = add i32 %n, 1
  store i32 %incremented, ptr %i
  br label %cond

done:
  %result = load ptr, ptr %head
  ret ptr %result
}
)");
        EXPECT_EQ(callees("build"), std::vector<std::string>{"__ct_malloc"});
    }

    TEST_F(AutoFreeTest, LocalSlotsCopiedIntoEachOtherAreClassified)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @swap() {
  %first = alloca ptr
  %second = alloca ptr
  %block = call ptr @malloc(i64 8)
  store ptr %block, ptr %first
  %to_second = load ptr, ptr %first
  store ptr %to_second, ptr %second
  %to_first = load ptr, ptr %second
  store ptr %to_first, ptr %first
  ret void
}
)");
        ASSERT_FALSE(callees("swap").empty());
        EXPECT_EQ(callees("swap").front(), "__ct_malloc");
    }

    // Clang at -O2: an allocation in a branch, which does not reach the return on every
    // path. Releasing it there would use a value that does not dominate the return.
    TEST_F(AutoFreeTest, AllocationInABranchIsNotReleasedAtTheReturn)
    {
        instrument(R"(
declare ptr @malloc(i64)

define i32 @conditional(i32 %n) {
entry:
  %positive = icmp sgt i32 %n, 0
  br i1 %positive, label %allocate, label %done

allocate:
  %block = call ptr @malloc(i64 8)
  %byte = trunc i32 %n to i8
  store i8 %byte, ptr %block
  br label %done

done:
  %result = phi i32 [ %n, %allocate ], [ 0, %entry ]
  ret i32 %result
}
)");
        EXPECT_EQ(callees("conditional"), std::vector<std::string>{"__ct_malloc"});
    }

    // The calls of `function`, in order.
    std::vector<llvm::CallBase*> callsIn(llvm::Function& function)
    {
        std::vector<llvm::CallBase*> calls;
        for (llvm::Instruction& inst : llvm::instructions(function))
        {
            if (auto* call = llvm::dyn_cast<llvm::CallBase>(&inst))
                calls.push_back(call);
        }
        return calls;
    }

    // A return ends its block: every allocation of that block comes before it, and is
    // released there, in the order of the allocations.
    TEST_F(AutoFreeTest, AllocationsInTheBlockOfTheReturnAreReleasedInTheirOrder)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @several() {
  %first = call ptr @malloc(i64 8)
  store i8 1, ptr %first
  %second = call ptr @malloc(i64 8)
  store i8 2, ptr %second
  ret void
}
)");
        EXPECT_EQ(callees("several"), (std::vector<std::string>{"__ct_malloc", "__ct_malloc",
                                                                "__ct_autofree", "__ct_autofree"}));
        const std::vector<llvm::CallBase*> calls = callsIn(*module_->getFunction("several"));
        ASSERT_EQ(calls.size(), 4u);
        EXPECT_EQ(calls[2]->getArgOperand(0), calls[0]);
        EXPECT_EQ(calls[3]->getArgOperand(0), calls[1]);
    }

    // An allocation made before a branch reaches the returns of both sides; one made in the
    // block of a return reaches that return only.
    TEST_F(AutoFreeTest, AllocationIsReleasedBeforeEachReturnItReachesOnEveryPath)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @two_returns(i1 %early) {
entry:
  %first = call ptr @malloc(i64 8)
  store i8 1, ptr %first
  br i1 %early, label %leave, label %more

leave:
  ret void

more:
  %second = call ptr @malloc(i64 8)
  store i8 2, ptr %second
  ret void
}
)");
        EXPECT_EQ(callees("two_returns"),
                  (std::vector<std::string>{"__ct_malloc", "__ct_autofree", "__ct_malloc",
                                            "__ct_autofree", "__ct_autofree"}));
        const std::vector<llvm::CallBase*> calls = callsIn(*module_->getFunction("two_returns"));
        ASSERT_EQ(calls.size(), 5u);
        EXPECT_EQ(calls[1]->getParent()->getName(), "leave");
        EXPECT_EQ(calls[1]->getArgOperand(0), calls[0]);
        EXPECT_EQ(calls[3]->getArgOperand(0), calls[0]);
        EXPECT_EQ(calls[4]->getArgOperand(0), calls[2]);
    }

    // As DominatorTree::dominates answers, an allocation in a block that no path reaches is
    // released before the return of that block, and before no other.
    TEST_F(AutoFreeTest, AllocationInABlockNoPathReachesIsReleasedBeforeItsReturn)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @dead_code() {
entry:
  ret void

dead:
  %block = call ptr @malloc(i64 8)
  store i8 1, ptr %block
  ret void
}
)");
        EXPECT_EQ(callees("dead_code"), (std::vector<std::string>{"__ct_malloc", "__ct_autofree"}));
        const std::vector<llvm::CallBase*> calls = callsIn(*module_->getFunction("dead_code"));
        ASSERT_EQ(calls.size(), 2u);
        EXPECT_EQ(calls[1]->getParent()->getName(), "dead");
        EXPECT_EQ(calls[1]->getArgOperand(0), calls[0]);
    }

    // The body of a do-while loop is on every path to the return, as #126 asks of a release:
    // an allocation made there is released before the return. The release frees the block of
    // the last iteration; those of the earlier iterations are left to the leak report (#257).
    TEST_F(AutoFreeTest, AllocationInADoWhileLoopIsReleasedBeforeTheReturn)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @repeat(i32 %count) {
entry:
  br label %body

body:
  %left = phi i32 [ %count, %entry ], [ %next, %body ]
  %block = call ptr @malloc(i64 8)
  store i8 1, ptr %block
  %next = sub i32 %left, 1
  %more = icmp sgt i32 %next, 0
  br i1 %more, label %body, label %done

done:
  ret void
}
)");
        EXPECT_EQ(callees("repeat"), (std::vector<std::string>{"__ct_malloc", "__ct_autofree"}));
        const std::vector<llvm::CallBase*> calls = callsIn(*module_->getFunction("repeat"));
        ASSERT_EQ(calls.size(), 2u);
        EXPECT_EQ(calls[1]->getParent()->getName(), "done");
        EXPECT_EQ(calls[1]->getArgOperand(0), calls[0]);
    }

    // Clang at -O0: `p = malloc(8);` twice, with `p` never read. Each allocation is released at
    // once, the second as the first (#256).
    TEST_F(AutoFreeTest, AllocationsStoredIntoAVariableNeverReadAreEachReleasedAtOnce)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @overwritten() {
  %slot = alloca ptr
  store ptr null, ptr %slot
  %first = call ptr @malloc(i64 8)
  store ptr %first, ptr %slot
  %second = call ptr @malloc(i64 8)
  store ptr %second, ptr %slot
  ret void
}
)");
        EXPECT_EQ(callees("overwritten"),
                  (std::vector<std::string>{"__ct_malloc_unreachable", "__ct_autofree",
                                            "__ct_malloc_unreachable", "__ct_autofree"}));
        const std::vector<llvm::CallBase*> calls = callsIn(*module_->getFunction("overwritten"));
        ASSERT_EQ(calls.size(), 4u);
        EXPECT_EQ(calls[1]->getArgOperand(0), calls[0]);
        EXPECT_EQ(calls[3]->getArgOperand(0), calls[2]);
    }

    // The same, with `p` read once before the allocations, as `char *q = p;`: the variable is
    // read, so neither allocation is released at once. Both are released before the return.
    TEST_F(AutoFreeTest, AllocationsStoredIntoAVariableReadBeforeThemAreReleasedAtTheReturn)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @read_then_overwritten() {
  %slot = alloca ptr
  %copy = alloca ptr
  store ptr null, ptr %slot
  %old = load ptr, ptr %slot
  store ptr %old, ptr %copy
  %first = call ptr @malloc(i64 8)
  store ptr %first, ptr %slot
  %second = call ptr @malloc(i64 8)
  store ptr %second, ptr %slot
  ret void
}
)");
        EXPECT_EQ(callees("read_then_overwritten"),
                  (std::vector<std::string>{"__ct_malloc", "__ct_malloc", "__ct_autofree",
                                            "__ct_autofree"}));
        const std::vector<llvm::CallBase*> calls =
            callsIn(*module_->getFunction("read_then_overwritten"));
        ASSERT_EQ(calls.size(), 4u);
        EXPECT_EQ(calls[2]->getArgOperand(0), calls[0]);
        EXPECT_EQ(calls[3]->getArgOperand(0), calls[1]);
    }

    // Clang at -O0: `p = malloc(8); q = malloc(8);` twice, then `q[0] = 1;`, with `p` never
    // read. The allocations stored into `p` are released at once, those stored into `q` before
    // the return.
    TEST_F(AutoFreeTest, EachVariableDecidesTheReleaseOfTheAllocationsStoredIntoIt)
    {
        instrument(R"(
declare ptr @malloc(i64)

define void @two_variables() {
  %p = alloca ptr
  %q = alloca ptr
  %first = call ptr @malloc(i64 8)
  store ptr %first, ptr %p
  %second = call ptr @malloc(i64 8)
  store ptr %second, ptr %q
  %third = call ptr @malloc(i64 8)
  store ptr %third, ptr %p
  %fourth = call ptr @malloc(i64 8)
  store ptr %fourth, ptr %q
  %last = load ptr, ptr %q
  %byte = getelementptr inbounds i8, ptr %last, i64 0
  store i8 1, ptr %byte
  ret void
}
)");
        EXPECT_EQ(
            callees("two_variables"),
            (std::vector<std::string>{"__ct_malloc_unreachable", "__ct_autofree", "__ct_malloc",
                                      "__ct_malloc_unreachable", "__ct_autofree", "__ct_malloc",
                                      "__ct_autofree", "__ct_autofree"}));
        const std::vector<llvm::CallBase*> calls = callsIn(*module_->getFunction("two_variables"));
        ASSERT_EQ(calls.size(), 8u);
        EXPECT_EQ(calls[1]->getArgOperand(0), calls[0]);
        EXPECT_EQ(calls[4]->getArgOperand(0), calls[3]);
        EXPECT_EQ(calls[6]->getArgOperand(0), calls[2]);
        EXPECT_EQ(calls[7]->getArgOperand(0), calls[5]);
    }

    // A function that returns the block it allocates gives it to its caller: the caller that
    // stores two of them into a variable never read releases each at once, after its call.
    TEST_F(AutoFreeTest, ReturnedBlocksStoredIntoAVariableNeverReadAreEachReleasedAtOnce)
    {
        instrument(R"(
declare ptr @malloc(i64)

define ptr @make() {
  %block = call ptr @malloc(i64 8)
  ret ptr %block
}

define void @discard() {
  %slot = alloca ptr
  %first = call ptr @make()
  store ptr %first, ptr %slot
  %second = call ptr @make()
  store ptr %second, ptr %slot
  ret void
}
)");
        EXPECT_EQ(callees("make"), std::vector<std::string>{"__ct_malloc"});
        EXPECT_EQ(callees("discard"),
                  (std::vector<std::string>{"make", "__ct_autofree", "make", "__ct_autofree"}));
        const std::vector<llvm::CallBase*> calls = callsIn(*module_->getFunction("discard"));
        ASSERT_EQ(calls.size(), 4u);
        EXPECT_EQ(calls[1]->getArgOperand(0), calls[0]);
        EXPECT_EQ(calls[3]->getArgOperand(0), calls[2]);
    }

    // Clang marks a new-expression's operator new and delete calls builtin; before
    // optimization, the calls the pass tracks lose that mark. Aligned operator new is not
    // tracked, and keeps it.
    TEST(KeepTrackedAllocationCalls, UnmarksTrackedOperatorCallsOnly)
    {
        llvm::LLVMContext context;
        llvm::SMDiagnostic parseError;
        std::unique_ptr<llvm::Module> module = llvm::parseAssemblyString(R"(
declare nonnull ptr @_Znwm(i64) nobuiltin
declare void @_ZdlPvm(ptr, i64) nobuiltin
declare nonnull ptr @_ZnwmSt11align_val_t(i64, i64) nobuiltin
declare ptr @malloc(i64)

define void @allocate() {
  %object = call ptr @_Znwm(i64 4) #0
  call void @_ZdlPvm(ptr %object, i64 4) #0
  %wide = call ptr @_ZnwmSt11align_val_t(i64 64, i64 64) #0
  %block = call ptr @malloc(i64 4)
  ret void
}

attributes #0 = { builtin }
)",
                                                                         parseError, context);
        ASSERT_NE(module, nullptr) << parseError.getMessage().str();
        compilerlib::keepTrackedAllocationCalls(*module);

        std::vector<std::pair<std::string, bool>> builtinCalls;
        for (llvm::Instruction& inst : llvm::instructions(*module->getFunction("allocate")))
        {
            if (auto* call = llvm::dyn_cast<llvm::CallBase>(&inst))
            {
                builtinCalls.emplace_back(
                    call->getCalledFunction()->getName().str(),
                    call->getAttributes().hasFnAttr(llvm::Attribute::Builtin));
            }
        }
        EXPECT_EQ(builtinCalls, (std::vector<std::pair<std::string, bool>>{
                                    {"_Znwm", false},
                                    {"_ZdlPvm", false},
                                    {"_ZnwmSt11align_val_t", true},
                                    {"malloc", false},
                                }));
    }

    using ObjcAllocationTest = InstrumentedModuleTest;

    // From Clang 23, Apple targets send messages through selector stubs,
    // objc_msgSend$<selector>: the receiver comes first and no selector argument is
    // passed. An allocation sent through a stub is tracked, another message is not.
    TEST_F(ObjcAllocationTest, AllocationSentThroughASelectorStubIsTracked)
    {
        instrument(R"(
target triple = "arm64-apple-macosx15.0.0"

declare ptr @"objc_msgSend$new"(ptr, ptr, ...)
declare ptr @"objc_msgSend$class"(ptr, ptr, ...)
declare ptr @"objc_msgSend$allocWithZone:"(ptr, ptr, ...)

define void @make(ptr %class, ptr %zone) {
  %byNew = call ptr @"objc_msgSend$new"(ptr %class, ptr undef)
  %metaclass = call ptr @"objc_msgSend$class"(ptr %byNew, ptr undef)
  %byZone = call ptr @"objc_msgSend$allocWithZone:"(ptr %metaclass, ptr undef, ptr %zone)
  ret void
}
)");
        EXPECT_EQ(callees("make"), (std::vector<std::string>{
                                       "objc_msgSend$new", "__ct_objc_track", "objc_msgSend$class",
                                       "objc_msgSend$allocWithZone:", "__ct_objc_track"}));
    }
} // namespace
