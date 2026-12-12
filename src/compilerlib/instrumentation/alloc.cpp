// SPDX-License-Identifier: Apache-2.0
#include "compilerlib/instrumentation/alloc.hpp"
#include "alloc_internal.hpp"
#include "capture_compat.hpp"
#include "compilerlib/instrumentation/common.hpp"
#include "compilerlib/attributes.hpp"
#include "runtime_abi.hpp"

#include <llvm/Analysis/ValueTracking.h>
#include <llvm/Config/llvm-config.h>
#include <llvm/ADT/DenseMap.h>
#include <llvm/ADT/SmallPtrSet.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/Dominators.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/InstrTypes.h>
#include <llvm/IR/ValueHandle.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/IntrinsicInst.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Type.h>
#include <llvm/Support/Casting.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/TargetParser/Triple.h>
#include <llvm/Transforms/Utils/BasicBlockUtils.h>
#include <llvm/Transforms/Utils/ModuleUtils.h>

#include <cstdlib>
#include <functional>
#include <optional>
#include <utility>

namespace compilerlib
{
    namespace
    {

        // A conditional branch, which LLVM 23 gives its own instruction class.
        CT_NODISCARD bool isConditionalBranch(const llvm::User* user)
        {
#if LLVM_VERSION_MAJOR >= 23
            return llvm::isa<llvm::CondBrInst>(user);
#else
            const auto* branch = llvm::dyn_cast<llvm::BranchInst>(user);
            return branch && branch->isConditional();
#endif
        }

        CT_NODISCARD llvm::Function* getCalledFunction(llvm::CallBase& call)
        {
            if (auto* fn = call.getCalledFunction())
            {
                return fn;
            }
            auto* callee = call.getCalledOperand();
            if (!callee)
            {
                return nullptr;
            }
            callee = callee->stripPointerCasts();
            return llvm::dyn_cast<llvm::Function>(callee);
        }

        CT_NODISCARD bool isMallocLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 1)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isPointerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isIntegerTy();
        }

        CT_NODISCARD bool isNewLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() < 1)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isPointerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isIntegerTy();
        }

        CT_NODISCARD bool isCallocLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 2)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isPointerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isIntegerTy() && fnTy->getParamType(1)->isIntegerTy();
        }

        CT_NODISCARD bool isReallocLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 2)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isPointerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isPointerTy() && fnTy->getParamType(1)->isIntegerTy();
        }

        CT_NODISCARD bool isFreeLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 1)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isVoidTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isPointerTy();
        }

        CT_NODISCARD bool isDeleteLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() < 1)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isVoidTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isPointerTy();
        }

        CT_NODISCARD bool isAlignedAllocLike(const llvm::Function& fn);
        CT_NODISCARD ReturnAllocKind classifyAllocatorCallee(llvm::Function* callee)
        {
            if (!callee)
            {
                return ReturnAllocKind::None;
            }
            llvm::StringRef name = callee->getName();
            const std::optional<CAllocFunction> function = cAllocFunctionNamed(name);
            if ((function == CAllocFunction::Malloc || function == CAllocFunction::Calloc ||
                 function == CAllocFunction::AlignedAlloc) &&
                (isMallocLike(*callee) || isCallocLike(*callee) || isAlignedAllocLike(*callee)))
            {
                return ReturnAllocKind::MallocLike;
            }
            if (isMmapLikeName(name))
            {
                return ReturnAllocKind::MmapLike;
            }
            if (isSbrkLikeName(name))
            {
                return ReturnAllocKind::SbrkLike;
            }
            bool isArray = false;
            OperatorNewKind newKind = OperatorNewKind::Normal;
            if (isOperatorNewName(name, isArray, newKind) && isNewLike(*callee))
            {
                return isArray ? ReturnAllocKind::NewArrayLike : ReturnAllocKind::NewLike;
            }
            return ReturnAllocKind::None;
        }

        CT_NODISCARD llvm::Value* stripPointerCastsAndBitcasts(llvm::Value* value)
        {
            if (!value)
                return nullptr;
            return value->stripPointerCasts();
        }

        CT_NODISCARD ReturnAllocKind classifyReturnAllocKind(const llvm::Function& func)
        {
            ReturnAllocKind kind = ReturnAllocKind::None;
            unsigned retCount = 0;
            for (const llvm::BasicBlock& bb : func)
            {
                const auto* ret = llvm::dyn_cast<llvm::ReturnInst>(bb.getTerminator());
                if (!ret)
                    continue;
                ++retCount;
                llvm::Value* retVal = ret->getReturnValue();
                if (!retVal)
                    return ReturnAllocKind::None;
                retVal = stripPointerCastsAndBitcasts(retVal);
                auto* call = llvm::dyn_cast_or_null<llvm::CallBase>(retVal);
                if (!call)
                    return ReturnAllocKind::None;
                ReturnAllocKind retKind = classifyAllocatorCallee(call->getCalledFunction());
                if (retKind == ReturnAllocKind::None)
                    return ReturnAllocKind::None;
                if (kind == ReturnAllocKind::None)
                    kind = retKind;
                else if (kind != retKind)
                    return ReturnAllocKind::None;
            }
            if (retCount == 0)
                return ReturnAllocKind::None;
            return kind;
        }

        CT_NODISCARD bool isPosixMemalignLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 3)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isIntegerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isPointerTy() && fnTy->getParamType(1)->isIntegerTy() &&
                   fnTy->getParamType(2)->isIntegerTy();
        }

        CT_NODISCARD bool isAlignedAllocLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 2)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isPointerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isIntegerTy() && fnTy->getParamType(1)->isIntegerTy();
        }

        CT_NODISCARD bool isMmapLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 6)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isPointerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isPointerTy();
        }

        CT_NODISCARD bool isMunmapLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 2)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isIntegerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isPointerTy();
        }

        // A call that only releases memory: free, munmap or a global operator delete.
        // realloc is not one: the runtime tracks the block it returns, so it is rewritten
        // only where allocations are.
        CT_NODISCARD bool isReleaseCall(const llvm::Function& callee, llvm::StringRef name)
        {
            if (cAllocFunctionNamed(name) == CAllocFunction::Free)
                return isFreeLike(callee);
            if (isMunmapLikeName(name))
                return isMunmapLike(callee);
            bool isArray = false;
            OperatorDeleteKind kind = OperatorDeleteKind::Normal;
            return isOperatorDeleteName(name, isArray, kind) && isDeleteLike(callee);
        }

        CT_NODISCARD bool isLoadFromAlloca(llvm::Value* value, llvm::AllocaInst* alloca)
        {
            auto* load = llvm::dyn_cast<llvm::LoadInst>(value);
            if (!load)
            {
                return false;
            }
            llvm::Value* src = load->getPointerOperand()->stripPointerCasts();
            return src == alloca;
        }

        struct EscapeAnalysisContext
        {
            const llvm::DataLayout& layout;
            llvm::DenseMap<const llvm::Value*, EscapeState> valueCache;
            llvm::DenseMap<const llvm::AllocaInst*, EscapeState> allocaCache;
            llvm::SmallPtrSet<const llvm::Value*, 16> inProgress;
            explicit EscapeAnalysisContext(const llvm::DataLayout& dl)
                : layout(dl), valueCache(), allocaCache(), inProgress()
            {
            }
        };

        CT_NODISCARD EscapeState classifyScalarEscape(llvm::Value* value,
                                                      EscapeAnalysisContext& ctx);
        CT_NODISCARD EscapeState classifyPointerEscape(llvm::Value* value,
                                                       EscapeAnalysisContext& ctx);
        CT_NODISCARD EscapeState classifyAllocaEscape(llvm::AllocaInst* alloca,
                                                      EscapeAnalysisContext& ctx);
        CT_NODISCARD EscapeState classifyScalarAllocaEscape(llvm::AllocaInst* alloca,
                                                            EscapeAnalysisContext& ctx);
        CT_NODISCARD EscapeState promoteState(EscapeState current, EscapeState next,
                                              const char* reason, llvm::Value* value,
                                              llvm::Value* user = nullptr);
        CT_NODISCARD bool isAllocaDead(llvm::AllocaInst* alloca);
        // The answers of isAllocaDead, for code that adds no use to a variable while it asks.
        using DeadAllocas = llvm::DenseMap<const llvm::AllocaInst*, bool>;

        // The escape analysis runs before the allocator calls are rewritten, so the
        // alloca that receives posix_memalign's result is still passed to the raw
        // callee. That call is the allocation itself, not a capture of the slot.
        // A ThreadSanitizer access check, `void __tsan_<access><size>(ptr)`, which LLVM's
        // ThreadSanitizer pass (16 to 23) inserts before each memory access it instruments,
        // before these passes run. It checks the address and keeps no copy of it, although
        // LLVM declares no capture attribute on it: the pointer does not escape through it.
        // Other ThreadSanitizer entry points, such as range checks or atomics, are calls like
        // any other.
        CT_NODISCARD bool isTsanAccessCheck(const llvm::CallBase& call)
        {
            const llvm::Function* callee = call.getCalledFunction();
            if (!callee || !callee->isDeclaration())
                return false;
            const llvm::FunctionType* type = callee->getFunctionType();
            if (type->isVarArg() || type->getNumParams() != 1 ||
                !type->getReturnType()->isVoidTy() || !type->getParamType(0)->isPointerTy())
                return false;
            llvm::StringRef name = callee->getName();
            if (!name.consume_front("__tsan_"))
                return false;
            // Longest first, so that read_write is not taken for read.
            for (llvm::StringRef access :
                 {"unaligned_volatile_read", "unaligned_volatile_write", "unaligned_read_write",
                  "unaligned_read", "unaligned_write", "volatile_read", "volatile_write",
                  "read_write", "read", "write"})
            {
                llvm::StringRef size = name;
                if (size.consume_front(access))
                    return size == "1" || size == "2" || size == "4" || size == "8" || size == "16";
            }
            return false;
        }

        CT_NODISCARD bool isOutParamAllocatorCall(const llvm::CallBase& call,
                                                  const llvm::Value* slot)
        {
            const llvm::Function* callee = call.getCalledFunction();
            if (!callee || call.arg_size() == 0)
            {
                return false;
            }
            llvm::StringRef name = callee->getName();
            const bool isMemalign = (cAllocFunctionNamed(name) == CAllocFunction::PosixMemalign &&
                                     isPosixMemalignLike(*callee)) ||
                                    name == CT_RUNTIME_SYMBOL(__ct_posix_memalign);
            if (!isMemalign)
            {
                return false;
            }
            return call.getArgOperand(0)->stripPointerCasts() == slot->stripPointerCasts();
        }

        CT_NODISCARD EscapeState classifyAllocaEscape(llvm::AllocaInst* alloca,
                                                      EscapeAnalysisContext& ctx)
        {
            if (auto it = ctx.allocaCache.find(alloca); it != ctx.allocaCache.end())
            {
                return it->second;
            }
            if (!ctx.inProgress.insert(alloca).second)
            {
                return EscapeState::EscapedCall;
            }

            EscapeState state = EscapeState::ReachableLocal;
            llvm::SmallVector<llvm::Value*, 8> worklist;
            llvm::SmallPtrSet<llvm::Value*, 8> visited;
            worklist.push_back(alloca);
            visited.insert(alloca);

            auto finish = [&](EscapeState finalState)
            {
                ctx.allocaCache[alloca] = finalState;
                ctx.inProgress.erase(alloca);
                return finalState;
            };

            while (!worklist.empty())
            {
                llvm::Value* current = worklist.pop_back_val();
                for (llvm::Use& use : current->uses())
                {
                    auto* user = use.getUser();
                    if (llvm::isa<llvm::DbgInfoIntrinsic>(user) ||
                        llvm::isa<llvm::LifetimeIntrinsic>(user))
                    {
                        continue;
                    }
                    if (auto* cast = llvm::dyn_cast<llvm::BitCastInst>(user))
                    {
                        if (visited.insert(cast).second)
                        {
                            worklist.push_back(cast);
                        }
                        continue;
                    }
                    if (auto* gep = llvm::dyn_cast<llvm::GetElementPtrInst>(user))
                    {
                        if (visited.insert(gep).second)
                        {
                            worklist.push_back(gep);
                        }
                        continue;
                    }
                    if (auto* store = llvm::dyn_cast<llvm::StoreInst>(user))
                    {
                        if (store->getPointerOperand() == current)
                        {
                            continue;
                        }
                        state = promoteState(state, EscapeState::EscapedStore, "escape: store",
                                             alloca, store);
                        return finish(state);
                    }
                    if (auto* load = llvm::dyn_cast<llvm::LoadInst>(user))
                    {
                        for (llvm::Use& loadUse : load->uses())
                        {
                            auto* loadUser = loadUse.getUser();
                            if (llvm::isa<llvm::ReturnInst>(loadUser))
                            {
                                state = promoteState(state, EscapeState::EscapedReturn,
                                                     "escape: return", alloca, loadUser);
                                return finish(state);
                            }
                            if (auto* call = llvm::dyn_cast<llvm::CallBase>(loadUser))
                            {
                                if (isTsanAccessCheck(*call))
                                    continue;
                                llvm::Function* callee = call->getCalledFunction();
                                if (callee && isFreeLikeName(callee->getName()))
                                {
                                    state = promoteState(state, EscapeState::EscapedCall,
                                                         "escape: free-like", alloca, loadUser);
                                    return finish(state);
                                }
                                if (call->getFunctionType()->isVarArg())
                                {
                                    state = promoteState(state, EscapeState::EscapedCall,
                                                         "escape: call", alloca, loadUser);
                                    return finish(state);
                                }
                                if (capture_compat::useCapture(loadUse) !=
                                    capture_compat::UseCapture::None)
                                {
                                    state = promoteState(state, EscapeState::EscapedCall,
                                                         "escape: call", alloca, loadUser);
                                    return finish(state);
                                }
                                continue;
                            }
                            if (auto* store2 = llvm::dyn_cast<llvm::StoreInst>(loadUser))
                            {
                                llvm::Value* dest =
                                    store2->getPointerOperand()->stripPointerCasts();
                                auto* destSlot = llvm::dyn_cast<llvm::AllocaInst>(dest);
                                if (!destSlot)
                                {
                                    state = promoteState(state, EscapeState::EscapedStore,
                                                         "escape: store", alloca, loadUser);
                                    return finish(state);
                                }
                                // Copied into another local slot: the pointer leaves the
                                // function wherever that slot's value does.
                                EscapeState copied = classifyAllocaEscape(destSlot, ctx);
                                if (copied != EscapeState::ReachableLocal)
                                {
                                    state = promoteState(state, copied, "escape: copied slot",
                                                         alloca, loadUser);
                                    return finish(state);
                                }
                                continue;
                            }
                            EscapeState inner = classifyPointerEscape(loadUser, ctx);
                            if (inner != EscapeState::ReachableLocal)
                            {
                                state = promoteState(state, inner, "escape: through load", alloca,
                                                     loadUser);
                                return finish(state);
                            }
                        }
                        continue;
                    }
                    if (auto* call = llvm::dyn_cast<llvm::CallBase>(user);
                        call &&
                        (isOutParamAllocatorCall(*call, current) || isTsanAccessCheck(*call)))
                    {
                        continue;
                    }
                    if (llvm::isa<llvm::CallBase>(user) || llvm::isa<llvm::ReturnInst>(user))
                    {
                        state = promoteState(state, EscapeState::EscapedCall, "escape: call",
                                             alloca, user);
                        return finish(state);
                    }
                    state = promoteState(state, EscapeState::EscapedStore, "escape: unknown",
                                         alloca, user);
                    return finish(state);
                }
            }

            return finish(state);
        }

        CT_NODISCARD bool debugAutofreeEnabled(void);
        void logAutofreeDebug(const char* reason, llvm::Value* value, llvm::Value* user);

        void logAutofreeState(const char* action, EscapeState state, llvm::Value* value,
                              llvm::Value* user = nullptr)
        {
            if (!debugAutofreeEnabled())
            {
                return;
            }
            llvm::errs() << "ct-autofree: " << action << " state=" << escapeStateName(state);
            if (auto* inst = llvm::dyn_cast_or_null<llvm::Instruction>(value))
            {
                llvm::errs() << " in " << inst->getFunction()->getName() << " value=" << *inst;
            }
            if (auto* uinst = llvm::dyn_cast_or_null<llvm::Instruction>(user))
            {
                llvm::errs() << " user=" << *uinst;
            }
            llvm::errs() << "\n";
        }

        CT_NODISCARD EscapeState promoteState(EscapeState current, EscapeState next,
                                              const char* reason, llvm::Value* value,
                                              llvm::Value* user)
        {
            if (escapeRank(next) > escapeRank(current))
            {
                logAutofreeState(reason, next, value, user);
                return next;
            }
            return current;
        }

        CT_NODISCARD EscapeState classifyScalarEscape(llvm::Value* value,
                                                      EscapeAnalysisContext& ctx)
        {
            if (auto it = ctx.valueCache.find(value); it != ctx.valueCache.end())
            {
                return it->second;
            }
            if (!ctx.inProgress.insert(value).second)
            {
                return EscapeState::EscapedCall;
            }

            EscapeState state = EscapeState::ReachableLocal;
            llvm::SmallVector<llvm::Value*, 8> worklist;
            llvm::SmallPtrSet<llvm::Value*, 8> visited;
            worklist.push_back(value);
            visited.insert(value);

            while (!worklist.empty())
            {
                llvm::Value* current = worklist.pop_back_val();
                for (llvm::Use& use : current->uses())
                {
                    auto* user = use.getUser();
                    if (llvm::isa<llvm::DbgInfoIntrinsic>(user))
                    {
                        continue;
                    }
                    if (auto* cast = llvm::dyn_cast<llvm::CastInst>(user))
                    {
                        if (cast->getType()->isPointerTy())
                        {
                            EscapeState ptrState = classifyPointerEscape(cast, ctx);
                            if (ptrState != EscapeState::ReachableLocal)
                            {
                                state =
                                    promoteState(state, ptrState, "escape: inttoptr", value, user);
                                ctx.valueCache[value] = state;
                                ctx.inProgress.erase(value);
                                return state;
                            }
                            continue;
                        }
                        if (visited.insert(cast).second)
                            worklist.push_back(cast);
                        continue;
                    }
                    if (auto* phi = llvm::dyn_cast<llvm::PHINode>(user))
                    {
                        if (visited.insert(phi).second)
                            worklist.push_back(phi);
                        continue;
                    }
                    if (auto* sel = llvm::dyn_cast<llvm::SelectInst>(user))
                    {
                        if (visited.insert(sel).second)
                            worklist.push_back(sel);
                        continue;
                    }
                    if (auto* bin = llvm::dyn_cast<llvm::BinaryOperator>(user))
                    {
                        if (visited.insert(bin).second)
                            worklist.push_back(bin);
                        continue;
                    }
                    if (auto* cmp = llvm::dyn_cast<llvm::ICmpInst>(user))
                    {
                        (void)cmp;
                        continue;
                    }
                    if (isConditionalBranch(user))
                    {
                        continue;
                    }
                    if (llvm::isa<llvm::SwitchInst>(user))
                    {
                        continue;
                    }
                    if (auto* store = llvm::dyn_cast<llvm::StoreInst>(user))
                    {
                        if (store->getValueOperand() == current)
                        {
                            llvm::Value* dest = store->getPointerOperand()->stripPointerCasts();
                            if (auto* alloca = llvm::dyn_cast<llvm::AllocaInst>(dest))
                            {
                                if (isAllocaDead(alloca))
                                {
                                    continue;
                                }
                                EscapeState slotState = classifyScalarAllocaEscape(alloca, ctx);
                                if (slotState == EscapeState::ReachableLocal)
                                {
                                    continue;
                                }
                                state = promoteState(state, slotState,
                                                     "escape: through scalar alloca", value, user);
                                ctx.valueCache[value] = state;
                                ctx.inProgress.erase(value);
                                return state;
                            }
                            if (auto* obj = llvm::getUnderlyingObject(dest))
                            {
                                if (llvm::isa<llvm::GlobalValue>(obj))
                                {
                                    state = promoteState(state, EscapeState::ReachableGlobal,
                                                         "escape: store global", value, user);
                                    ctx.valueCache[value] = state;
                                    ctx.inProgress.erase(value);
                                    return state;
                                }
                            }
                        }
                        state = promoteState(state, EscapeState::EscapedStore, "escape: store",
                                             value, user);
                        ctx.valueCache[value] = state;
                        ctx.inProgress.erase(value);
                        return state;
                    }
                    if (llvm::isa<llvm::CallBase>(user))
                    {
                        state = promoteState(state, EscapeState::EscapedCall, "escape: call", value,
                                             user);
                        ctx.valueCache[value] = state;
                        ctx.inProgress.erase(value);
                        return state;
                    }
                    if (llvm::isa<llvm::ReturnInst>(user))
                    {
                        state = promoteState(state, EscapeState::EscapedReturn, "escape: return",
                                             value, user);
                        ctx.valueCache[value] = state;
                        ctx.inProgress.erase(value);
                        return state;
                    }
                    state = promoteState(state, EscapeState::EscapedStore, "escape: unknown", value,
                                         user);
                    ctx.valueCache[value] = state;
                    ctx.inProgress.erase(value);
                    return state;
                }
            }

            ctx.valueCache[value] = state;
            ctx.inProgress.erase(value);
            return state;
        }

        // A local slot holding an integer derived from a pointer (typically a ptrtoint
        // spilled at -O0). The slot itself must not escape, and every value loaded from
        // it is followed with the scalar rules.
        CT_NODISCARD EscapeState classifyScalarAllocaEscape(llvm::AllocaInst* alloca,
                                                            EscapeAnalysisContext& ctx)
        {
            if (auto it = ctx.allocaCache.find(alloca); it != ctx.allocaCache.end())
            {
                return it->second;
            }
            if (!ctx.inProgress.insert(alloca).second)
            {
                return EscapeState::EscapedCall;
            }

            EscapeState state = EscapeState::ReachableLocal;
            auto finish = [&](EscapeState finalState)
            {
                ctx.allocaCache[alloca] = finalState;
                ctx.inProgress.erase(alloca);
                return finalState;
            };

            for (llvm::Use& use : alloca->uses())
            {
                auto* user = use.getUser();
                if (llvm::isa<llvm::DbgInfoIntrinsic>(user) ||
                    llvm::isa<llvm::LifetimeIntrinsic>(user))
                {
                    continue;
                }
                if (auto* store = llvm::dyn_cast<llvm::StoreInst>(user))
                {
                    if (store->getPointerOperand() == alloca)
                    {
                        continue;
                    }
                    return finish(promoteState(state, EscapeState::EscapedStore,
                                               "escape: scalar slot address stored", alloca, user));
                }
                if (auto* load = llvm::dyn_cast<llvm::LoadInst>(user))
                {
                    EscapeState inner = classifyScalarEscape(load, ctx);
                    if (inner != EscapeState::ReachableLocal)
                    {
                        return finish(
                            promoteState(state, inner, "escape: scalar slot load", alloca, user));
                    }
                    continue;
                }
                if (auto* call = llvm::dyn_cast<llvm::CallBase>(user);
                    call && isTsanAccessCheck(*call))
                    continue;
                if (llvm::isa<llvm::CallBase>(user) || llvm::isa<llvm::ReturnInst>(user))
                {
                    return finish(promoteState(state, EscapeState::EscapedCall,
                                               "escape: scalar slot call", alloca, user));
                }
                return finish(promoteState(state, EscapeState::EscapedStore,
                                           "escape: scalar slot unknown", alloca, user));
            }

            return finish(state);
        }

        CT_NODISCARD EscapeState classifyPointerEscape(llvm::Value* value,
                                                       EscapeAnalysisContext& ctx)
        {
            if (auto it = ctx.valueCache.find(value); it != ctx.valueCache.end())
            {
                return it->second;
            }
            if (!value->getType()->isPointerTy())
            {
                return classifyScalarEscape(value, ctx);
            }
            if (!ctx.inProgress.insert(value).second)
            {
                return EscapeState::EscapedCall;
            }

            EscapeState state = EscapeState::ReachableLocal;
            llvm::SmallVector<llvm::Value*, 8> worklist;
            llvm::SmallPtrSet<llvm::Value*, 8> visited;
            worklist.push_back(value);
            visited.insert(value);

            while (!worklist.empty())
            {
                llvm::Value* current = worklist.pop_back_val();
                for (llvm::Use& use : current->uses())
                {
                    auto* user = use.getUser();
                    if (llvm::isa<llvm::DbgInfoIntrinsic>(user))
                        continue;
                    if (auto* cast = llvm::dyn_cast<llvm::BitCastInst>(user))
                    {
                        if (visited.insert(cast).second)
                            worklist.push_back(cast);
                        continue;
                    }
                    if (auto* gep = llvm::dyn_cast<llvm::GetElementPtrInst>(user))
                    {
                        if (visited.insert(gep).second)
                            worklist.push_back(gep);
                        continue;
                    }
                    if (auto* phi = llvm::dyn_cast<llvm::PHINode>(user))
                    {
                        if (visited.insert(phi).second)
                            worklist.push_back(phi);
                        continue;
                    }
                    if (auto* sel = llvm::dyn_cast<llvm::SelectInst>(user))
                    {
                        if (visited.insert(sel).second)
                            worklist.push_back(sel);
                        continue;
                    }
                    if (auto* i2p = llvm::dyn_cast<llvm::IntToPtrInst>(user))
                    {
                        if (visited.insert(i2p).second)
                            worklist.push_back(i2p);
                        continue;
                    }
                    if (auto* cast = llvm::dyn_cast<llvm::AddrSpaceCastInst>(user))
                    {
                        if (visited.insert(cast).second)
                            worklist.push_back(cast);
                        continue;
                    }
                    if (auto* ce = llvm::dyn_cast<llvm::ConstantExpr>(user))
                    {
                        if (ce->getOpcode() == llvm::Instruction::PtrToInt)
                        {
                            EscapeState scalarState = classifyScalarEscape(ce, ctx);
                            if (scalarState != EscapeState::ReachableLocal)
                            {
                                logAutofreeDebug("escape: ptrtoint", value, user);
                                state = promoteState(state, scalarState, "escape: ptrtoint", value,
                                                     user);
                                ctx.valueCache[value] = state;
                                ctx.inProgress.erase(value);
                                return state;
                            }
                            continue;
                        }
                        if (ce->isCast() || ce->getOpcode() == llvm::Instruction::GetElementPtr)
                        {
                            if (visited.insert(ce).second)
                                worklist.push_back(ce);
                            continue;
                        }
                    }
                    if (auto* p2i = llvm::dyn_cast<llvm::PtrToIntInst>(user))
                    {
                        EscapeState scalarState = classifyScalarEscape(p2i, ctx);
                        if (scalarState != EscapeState::ReachableLocal)
                        {
                            logAutofreeDebug("escape: ptrtoint", value, user);
                            state =
                                promoteState(state, scalarState, "escape: ptrtoint", value, user);
                            ctx.valueCache[value] = state;
                            ctx.inProgress.erase(value);
                            return state;
                        }
                        continue;
                    }
                    if (llvm::isa<llvm::ICmpInst>(user))
                    {
                        continue;
                    }
                    if (isConditionalBranch(user))
                    {
                        // Using the value only as a branch condition is non-escaping.
                        continue;
                    }
                    if (llvm::isa<llvm::SwitchInst>(user))
                    {
                        continue;
                    }
                    if (auto* ret = llvm::dyn_cast<llvm::ReturnInst>(user))
                    {
                        logAutofreeDebug("escape: return", value, user);
                        state = promoteState(state, EscapeState::EscapedReturn, "escape: return",
                                             value, user);
                        ctx.valueCache[value] = state;
                        ctx.inProgress.erase(value);
                        return state;
                    }
                    if (auto* store = llvm::dyn_cast<llvm::StoreInst>(user))
                    {
                        if (store->getValueOperand() == current)
                        {
                            llvm::Value* dest = store->getPointerOperand()->stripPointerCasts();
                            if (auto* alloca = llvm::dyn_cast<llvm::AllocaInst>(dest))
                            {
                                EscapeState allocaState = classifyAllocaEscape(alloca, ctx);
                                if (allocaState != EscapeState::ReachableLocal)
                                {
                                    logAutofreeDebug("escape: store to escaping alloca", value,
                                                     store);
                                    state = promoteState(state, allocaState, "escape: alloca",
                                                         value, store);
                                    ctx.valueCache[value] = state;
                                    ctx.inProgress.erase(value);
                                    return state;
                                }
                                continue;
                            }
                            logAutofreeDebug("escape: store to non-alloca", value, store);
                            if (auto* obj = llvm::getUnderlyingObject(dest))
                            {
                                if (llvm::isa<llvm::GlobalValue>(obj))
                                {
                                    state = promoteState(state, EscapeState::ReachableGlobal,
                                                         "escape: store global", value, store);
                                    ctx.valueCache[value] = state;
                                    ctx.inProgress.erase(value);
                                    return state;
                                }
                            }
                            state = promoteState(state, EscapeState::EscapedStore, "escape: store",
                                                 value, store);
                            ctx.valueCache[value] = state;
                            ctx.inProgress.erase(value);
                            return state;
                        }
                        continue;
                    }
                    if (auto* call = llvm::dyn_cast<llvm::CallBase>(user))
                    {
                        if (isTsanAccessCheck(*call))
                            continue;
                        llvm::Function* callee = call->getCalledFunction();
                        if (callee && isFreeLikeName(callee->getName()))
                        {
                            state = promoteState(state, EscapeState::EscapedCall,
                                                 "escape: free-like", value, call);
                            ctx.valueCache[value] = state;
                            ctx.inProgress.erase(value);
                            return state;
                        }

                        if (call->getFunctionType()->isVarArg())
                        {
                            logAutofreeDebug("escape: varargs call", value, call);
                            state = promoteState(state, EscapeState::EscapedCall, "escape: call",
                                                 value, call);
                            ctx.valueCache[value] = state;
                            ctx.inProgress.erase(value);
                            return state;
                        }

                        const capture_compat::UseCapture capture = capture_compat::useCapture(use);
                        if (capture == capture_compat::UseCapture::None)
                        {
                            continue;
                        }
                        if (capture == capture_compat::UseCapture::Passthrough)
                        {
                            if (call->getType()->isPointerTy() && visited.insert(call).second)
                            {
                                worklist.push_back(call);
                            }
                            continue;
                        }
                        logAutofreeDebug("escape: call", value, call);
                        state = promoteState(state, EscapeState::EscapedCall, "escape: call", value,
                                             call);
                        ctx.valueCache[value] = state;
                        ctx.inProgress.erase(value);
                        return state;
                    }
                    logAutofreeDebug("escape: unknown", value, user);
                    state = promoteState(state, EscapeState::EscapedCall, "escape: unknown", value,
                                         user);
                    ctx.valueCache[value] = state;
                    ctx.inProgress.erase(value);
                    return state;
                }
            }
            ctx.valueCache[value] = state;
            ctx.inProgress.erase(value);
            return state;
        }

        CT_NODISCARD bool isSbrkLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 1)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isPointerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isIntegerTy();
        }

        CT_NODISCARD bool isBrkLike(const llvm::Function& fn)
        {
            if (!fn.isDeclaration())
            {
                return false;
            }
            const auto* fnTy = fn.getFunctionType();
            if (!fnTy || fnTy->isVarArg() || fnTy->getNumParams() != 1)
            {
                return false;
            }
            if (!fnTy->getReturnType()->isPointerTy())
            {
                return false;
            }
            return fnTy->getParamType(0)->isPointerTy();
        }

        CT_NODISCARD llvm::Constant* createSiteString(llvm::Module& module, llvm::StringRef site)
        {
            llvm::IRBuilder<> builder(module.getContext());
            auto* global = builder.CreateGlobalString(site, ".ct.site", 0, &module);
            auto* zero = llvm::ConstantInt::get(llvm::Type::getInt32Ty(module.getContext()), 0);
            llvm::Constant* indices[] = {zero, zero};
            return llvm::ConstantExpr::getInBoundsGetElementPtr(global->getValueType(), global,
                                                                indices);
        }

        CT_NODISCARD llvm::Value*
        getSiteString(llvm::Module& module, const llvm::Instruction& inst,
                      llvm::DenseMap<const llvm::DILocation*, llvm::Constant*>& cache,
                      llvm::Constant*& unknown)
        {
            llvm::DebugLoc loc = inst.getDebugLoc();
            if (!loc)
            {
                if (!unknown)
                {
                    unknown = createSiteString(module, "<unknown>");
                }
                return unknown;
            }

            const llvm::DILocation* di = loc.get();
            if (auto it = cache.find(di); it != cache.end())
            {
                return it->second;
            }

            std::string site = formatSiteString(inst);
            llvm::Constant* value = createSiteString(module, site);
            cache[di] = value;
            return value;
        }

        CT_NODISCARD llvm::CallBase* replaceCall(llvm::CallBase* call, llvm::FunctionCallee target,
                                                 llvm::ArrayRef<llvm::Value*> args)
        {
            if (auto* invoke = llvm::dyn_cast<llvm::InvokeInst>(call))
            {
                llvm::IRBuilder<> builder(invoke);
                auto* newInvoke = builder.CreateInvoke(target, invoke->getNormalDest(),
                                                       invoke->getUnwindDest(), args);
                newInvoke->setCallingConv(invoke->getCallingConv());
                newInvoke->setDebugLoc(invoke->getDebugLoc());
                invoke->replaceAllUsesWith(newInvoke);
                invoke->eraseFromParent();
                return newInvoke;
            }

            auto* callInst = llvm::cast<llvm::CallInst>(call);
            llvm::IRBuilder<> builder(callInst);
            auto* newCall = builder.CreateCall(target, args);
            newCall->setCallingConv(callInst->getCallingConv());
            newCall->setTailCallKind(callInst->getTailCallKind());
            newCall->setDebugLoc(callInst->getDebugLoc());
            callInst->replaceAllUsesWith(newCall);
            callInst->eraseFromParent();
            return newCall;
        }

        CT_NODISCARD bool debugAutofreeEnabled(void)
        {
            // Initialized once, even when several threads instrument modules at once.
            static const bool enabled = std::getenv("CT_DEBUG_AUTOFREE") != nullptr;
            return enabled;
        }

        void logAutofreeDebug(const char* reason, llvm::Value* value, llvm::Value* user = nullptr)
        {
            if (!debugAutofreeEnabled())
            {
                return;
            }
            llvm::errs() << "ct-autofree: " << reason;
            if (auto* inst = llvm::dyn_cast_or_null<llvm::Instruction>(value))
            {
                llvm::errs() << " in " << inst->getFunction()->getName() << " value=" << *inst;
            }
            if (auto* uinst = llvm::dyn_cast_or_null<llvm::Instruction>(user))
            {
                llvm::errs() << " user=" << *uinst;
            }
            llvm::errs() << "\n";
        }

        void logAutofreeDecision(const char* reason, llvm::Value* value, ReturnAllocKind kind)
        {
            if (!debugAutofreeEnabled())
            {
                return;
            }
            llvm::errs() << "ct-autofree: " << reason << " kind=" << static_cast<int>(kind);
            if (auto* inst = llvm::dyn_cast_or_null<llvm::Instruction>(value))
            {
                llvm::errs() << " in " << inst->getFunction()->getName() << " value=" << *inst;
            }
            llvm::errs() << "\n";
        }

        CT_NODISCARD bool isOnlyUsedByDebug(const llvm::Instruction* inst)
        {
            if (!inst)
                return false;
            for (const llvm::Use& u : inst->uses())
            {
                if (!llvm::isa<llvm::DbgInfoIntrinsic>(u.getUser()))
                {
                    return false;
                }
            }
            return true;
        }

        CT_NODISCARD bool isAllocaDead(llvm::AllocaInst* alloca)
        {
            llvm::SmallVector<llvm::Value*, 8> worklist;
            llvm::SmallPtrSet<llvm::Value*, 8> visited;

            worklist.push_back(alloca);
            visited.insert(alloca);

            while (!worklist.empty())
            {
                llvm::Value* current = worklist.pop_back_val();
                for (llvm::Use& use : current->uses())
                {
                    auto* user = use.getUser();
                    if (llvm::isa<llvm::DbgInfoIntrinsic>(user) ||
                        llvm::isa<llvm::LifetimeIntrinsic>(user))
                    {
                        continue;
                    }
                    if (auto* cast = llvm::dyn_cast<llvm::BitCastInst>(user))
                    {
                        if (visited.insert(cast).second)
                        {
                            worklist.push_back(cast);
                        }
                        continue;
                    }
                    if (auto* cast = llvm::dyn_cast<llvm::AddrSpaceCastInst>(user))
                    {
                        if (visited.insert(cast).second)
                        {
                            worklist.push_back(cast);
                        }
                        continue;
                    }
                    if (auto* gep = llvm::dyn_cast<llvm::GetElementPtrInst>(user))
                    {
                        if (visited.insert(gep).second)
                        {
                            worklist.push_back(gep);
                        }
                        continue;
                    }
                    if (auto* ce = llvm::dyn_cast<llvm::ConstantExpr>(user))
                    {
                        if (ce->isCast() || ce->getOpcode() == llvm::Instruction::GetElementPtr)
                        {
                            if (visited.insert(ce).second)
                            {
                                worklist.push_back(ce);
                            }
                            continue;
                        }
                    }
                    if (auto* store = llvm::dyn_cast<llvm::StoreInst>(user))
                    {
                        // OK only if the alloca (or its derived address) is the destination.
                        if (store->getPointerOperand() == current)
                        {
                            continue;
                        }
                        logAutofreeDebug("escape: store non-local", alloca, store);
                        return false;
                    }
                    if (auto* load = llvm::dyn_cast<llvm::LoadInst>(user))
                    {
                        // Clang -O0/-g may introduce debug-only loads feeding dbg.value; those do
                        // not make the alloca "live" for escape purposes.
                        if (isOnlyUsedByDebug(load))
                        {
                            continue;
                        }
                        logAutofreeDebug("escape: load", alloca, user);
                        return false;
                    }
                    if (llvm::isa<llvm::CallBase>(user) || llvm::isa<llvm::InvokeInst>(user) ||
                        llvm::isa<llvm::ReturnInst>(user))
                    {
                        logAutofreeDebug("escape: call/return", alloca, user);
                        return false;
                    }
                    return false;
                }
            }

            return true;
        }

        // isAllocaDead walks the uses of the variable. Asked for each of N allocations stored
        // into one variable, it walked the N stores N times (#256). While no use is added, the
        // answer holds: it is kept in `known`.
        CT_NODISCARD bool isAllocaDead(llvm::AllocaInst* alloca, DeadAllocas& known)
        {
            auto [entry, unknown] = known.try_emplace(alloca, false);
            if (unknown)
                entry->second = isAllocaDead(alloca);
            return entry->second;
        }

        CT_NODISCARD bool isEffectivelyUnused(llvm::Value* value, const llvm::DataLayout& layout,
                                              DeadAllocas& deadAllocas)
        {
            (void)layout;

            llvm::SmallVector<llvm::Value*, 8> worklist;
            llvm::SmallPtrSet<llvm::Value*, 8> visited;

            worklist.push_back(value);
            visited.insert(value);

            while (!worklist.empty())
            {
                llvm::Value* current = worklist.pop_back_val();
                for (llvm::Use& use : current->uses())
                {
                    auto* user = use.getUser();
                    if (llvm::isa<llvm::DbgInfoIntrinsic>(user))
                    {
                        continue;
                    }
                    if (auto* cast = llvm::dyn_cast<llvm::BitCastInst>(user))
                    {
                        if (visited.insert(cast).second)
                        {
                            worklist.push_back(cast);
                        }
                        continue;
                    }
                    if (auto* cast = llvm::dyn_cast<llvm::AddrSpaceCastInst>(user))
                    {
                        if (visited.insert(cast).second)
                        {
                            worklist.push_back(cast);
                        }
                        continue;
                    }
                    if (auto* ce = llvm::dyn_cast<llvm::ConstantExpr>(user))
                    {
                        if (ce->isCast())
                        {
                            if (visited.insert(ce).second)
                            {
                                worklist.push_back(ce);
                            }
                            continue;
                        }
                    }
                    if (auto* store = llvm::dyn_cast<llvm::StoreInst>(user))
                    {
                        if (store->getValueOperand() == current)
                        {
                            llvm::Value* dest = store->getPointerOperand()->stripPointerCasts();
                            if (auto* alloca = llvm::dyn_cast<llvm::AllocaInst>(dest))
                            {
                                if (isAllocaDead(alloca, deadAllocas))
                                {
                                    continue;
                                }
                            }
                            logAutofreeDebug("escape: stored to non-dead alloca", value, store);
                        }
                        return false;
                    }
                    if (auto* call = llvm::dyn_cast<llvm::CallBase>(user))
                    {
                        // Ignore auto-free calls injected by this pass so unreachable classification
                        // remains based on user-visible uses.
                        if (llvm::Function* callee = call->getCalledFunction())
                        {
                            if (callee->getName().starts_with("__ct_autofree"))
                            {
                                continue;
                            }
                        }
                        return false;
                    }
                    return false;
                }
            }

            return true;
        }

        // Forwards the first `count` arguments of the original call, coerced to the
        // parameter types of the callee in argument order: pointers are bitcast,
        // integers extended or truncated (sign-extended when `signExtendIntegers`, as
        // sbrk's increment requires). Extra original arguments, such as the nothrow
        // tag of operator new or the size of a sized delete, are dropped.
        llvm::SmallVector<llvm::Value*, 8> coerceArguments(llvm::IRBuilder<>& builder,
                                                           llvm::CallBase& call,
                                                           llvm::FunctionType& calleeType,
                                                           unsigned count, bool signExtendIntegers)
        {
            llvm::SmallVector<llvm::Value*, 8> args;
            for (unsigned i = 0; i < count; ++i)
            {
                llvm::Value* arg = call.getArgOperand(i);
                llvm::Type* want = calleeType.getParamType(i);
                if (arg->getType() != want)
                {
                    if (want->isPointerTy())
                    {
                        arg = builder.CreateBitCast(arg, want);
                    }
                    else if (signExtendIntegers)
                    {
                        arg = builder.CreateSExtOrTrunc(arg, want);
                    }
                    else
                    {
                        arg = builder.CreateZExtOrTrunc(arg, want);
                    }
                }
                args.push_back(arg);
            }
            return args;
        }

        // Releases `value` right after `after` with `release`, for allocations whose
        // result the program never uses.
        // First instruction to run once `call` has returned normally. An invoke's normal
        // edge is split when its destination has other predecessors, so the result is
        // available there.
        CT_NODISCARD llvm::Instruction* insertionPointAfter(llvm::CallBase& call)
        {
            if (auto* invoke = llvm::dyn_cast<llvm::InvokeInst>(&call))
            {
                llvm::BasicBlock* normal = invoke->getNormalDest();
                if (!normal->getSinglePredecessor())
                    normal = llvm::SplitEdge(invoke->getParent(), normal);
                return &*normal->getFirstInsertionPt();
            }
            return call.getNextNode();
        }

        // Releases the unused result of `call` once it has returned normally: an invoke's
        // result exists only on its normal edge.
        void insertImmediateAutoFree(llvm::CallBase& call, llvm::FunctionCallee release,
                                     llvm::Type* voidPtrTy)
        {
            llvm::IRBuilder<> afterBuilder(insertionPointAfter(call));
            llvm::Value* ptr = &call;
            if (ptr->getType() != voidPtrTy)
            {
                ptr = afterBuilder.CreateBitCast(ptr, voidPtrTy);
            }
            afterBuilder.CreateCall(release, {ptr});
            logAutofreeState("autofree-immediate", EscapeState::Unreachable, ptr, nullptr);
        }

        // Selector an objc_msgSend call sends when it is a compile-time selector reference,
        // a load of @OBJC_SELECTOR_REFERENCES_ initialised with the method name; empty
        // otherwise.
        CT_NODISCARD llvm::StringRef objcSelectorName(const llvm::CallBase& call)
        {
            if (call.arg_size() < 2)
                return {};
            auto* load = llvm::dyn_cast<llvm::LoadInst>(call.getArgOperand(1));
            auto* selectorRef = load ? llvm::dyn_cast<llvm::GlobalVariable>(
                                           load->getPointerOperand()->stripPointerCasts())
                                     : nullptr;
            if (!selectorRef || !selectorRef->hasInitializer())
                return {};
            auto* methodName = llvm::dyn_cast<llvm::GlobalVariable>(
                selectorRef->getInitializer()->stripPointerCasts());
            if (!methodName || !methodName->hasInitializer())
                return {};
            auto* bytes =
                llvm::dyn_cast<llvm::ConstantDataSequential>(methodName->getInitializer());
            return bytes && bytes->isCString() ? bytes->getAsCString() : llvm::StringRef();
        }

        // An Objective-C object allocation whose receiver, the class, is the first argument.
        // The message is sent through objc_msgSend with a selector reference, or through a
        // selector stub, objc_msgSend$<selector>, which Apple targets use from Clang 23.
        CT_NODISCARD bool isObjcAllocation(const llvm::CallBase& call, llvm::StringRef callee)
        {
            if (call.arg_size() == 0 || !call.getType()->isPointerTy())
                return false;
            if (isObjcAllocFunctionName(callee))
                return true;
            if (callee == "objc_msgSend")
                return isObjcAllocSelector(objcSelectorName(call));
            return callee.consume_front("objc_msgSend$") && isObjcAllocSelector(callee);
        }

        // How one family of allocator calls is rewritten.
        struct CallRewrite
        {
            llvm::FunctionCallee target;
            // Used instead of `target` when the result is unused; empty keeps `target`.
            llvm::FunctionCallee unreachableTarget;
            // Runtime release for an unused result; empty means the family has none.
            // Resolved lazily so the module's declaration order does not depend on
            // which families are present.
            std::function<llvm::FunctionCallee()> release;
            bool signExtendIntegers = false;
        };

        struct RewriteContext
        {
            llvm::Module& module;
            llvm::DenseMap<const llvm::DILocation*, llvm::Constant*>& siteCache;
            llvm::Constant*& unknownSite;
            const llvm::SmallPtrSetImpl<const llvm::Value*>& instantAutoFreeValues;
            llvm::Type* voidPtrTy;
        };

        template <typename Calls>
        void rewriteCalls(const Calls& calls, RewriteContext& ctx, CallRewrite rewrite)
        {
            for (const auto& handle : calls)
            {
                auto* call =
                    llvm::dyn_cast_or_null<llvm::CallBase>(static_cast<llvm::Value*>(handle));
                if (!call)
                {
                    continue;
                }
                const bool unused = rewrite.release && ctx.instantAutoFreeValues.contains(call);
                llvm::FunctionCallee target = unused && rewrite.unreachableTarget.getCallee()
                                                  ? rewrite.unreachableTarget
                                                  : rewrite.target;
                // Each target takes the site of the call as its last parameter.
                llvm::FunctionType& targetType = *target.getFunctionType();
                const unsigned forwarded = targetType.getNumParams() - 1u;
                llvm::IRBuilder<> builder(call);
                llvm::SmallVector<llvm::Value*, 8> args = coerceArguments(
                    builder, *call, targetType, forwarded, rewrite.signExtendIntegers);
                args.push_back(getSiteString(ctx.module, *call, ctx.siteCache, ctx.unknownSite));
                llvm::CallBase* newCall = replaceCall(call, target, args);
                if (unused && newCall)
                {
                    insertImmediateAutoFree(*newCall, rewrite.release(), ctx.voidPtrTy);
                }
            }
        }

    } // namespace

    // Lower than the priorities a program may give its own constructors (101 and above).
    constexpr int kScheduleLeakReportPriority = 1;

    void keepTrackedAllocationCalls(llvm::Module& module)
    {
        // The calls to operator new and delete are among the users of those functions, or of
        // a constant expression of them, which getCalledFunction looks through: reading the
        // users avoids reading every instruction of the module.
        for (llvm::Function& callee : module)
        {
            bool isArray = false;
            OperatorNewKind newKind = OperatorNewKind::Normal;
            OperatorDeleteKind deleteKind = OperatorDeleteKind::Normal;
            if (!isOperatorNewName(callee.getName(), isArray, newKind) &&
                !isOperatorDeleteName(callee.getName(), isArray, deleteKind))
            {
                continue;
            }
            llvm::SmallVector<llvm::User*, 16> users(callee.users());
            for (size_t i = 0; i < users.size(); ++i)
            {
                if (auto* expression = llvm::dyn_cast<llvm::ConstantExpr>(users[i]))
                {
                    users.append(expression->user_begin(), expression->user_end());
                    continue;
                }
                auto* call = llvm::dyn_cast<llvm::CallBase>(users[i]);
                if (call && getCalledFunction(*call) == &callee &&
                    call->getAttributes().hasFnAttr(llvm::Attribute::Builtin))
                {
                    call->removeFnAttr(llvm::Attribute::Builtin);
                }
            }
        }
    }

    void wrapAllocCalls(llvm::Module& module)
    {
        llvm::LLVMContext& context = module.getContext();
        const llvm::DataLayout& layout = module.getDataLayout();
        EscapeAnalysisContext escapeCtx(layout);
        llvm::Type* voidPtrTy = llvm::PointerType::get(context, 0);
        llvm::Type* sizeTy = layout.getIntPtrType(context);
        llvm::FunctionCallee ctMalloc = CT_RUNTIME_CALLEE(module, __ct_malloc);
        llvm::FunctionCallee ctMallocUnreachable =
            CT_RUNTIME_CALLEE(module, __ct_malloc_unreachable);
        llvm::FunctionCallee ctCalloc = CT_RUNTIME_CALLEE(module, __ct_calloc);
        llvm::FunctionCallee ctCallocUnreachable =
            CT_RUNTIME_CALLEE(module, __ct_calloc_unreachable);
        llvm::FunctionCallee ctRealloc = CT_RUNTIME_CALLEE(module, __ct_realloc);
        llvm::FunctionCallee ctNew = CT_RUNTIME_CALLEE(module, __ct_new);
        llvm::FunctionCallee ctNewUnreachable = CT_RUNTIME_CALLEE(module, __ct_new_unreachable);
        llvm::FunctionCallee ctNewArray = CT_RUNTIME_CALLEE(module, __ct_new_array);
        llvm::FunctionCallee ctNewArrayUnreachable =
            CT_RUNTIME_CALLEE(module, __ct_new_array_unreachable);
        llvm::FunctionCallee ctNewNothrow = CT_RUNTIME_CALLEE(module, __ct_new_nothrow);
        llvm::FunctionCallee ctNewNothrowUnreachable =
            CT_RUNTIME_CALLEE(module, __ct_new_nothrow_unreachable);
        llvm::FunctionCallee ctNewArrayNothrow = CT_RUNTIME_CALLEE(module, __ct_new_array_nothrow);
        llvm::FunctionCallee ctNewArrayNothrowUnreachable =
            CT_RUNTIME_CALLEE(module, __ct_new_array_nothrow_unreachable);
        llvm::FunctionCallee ctFree = CT_RUNTIME_CALLEE(module, __ct_free);
        llvm::FunctionCallee ctDelete = CT_RUNTIME_CALLEE(module, __ct_delete);
        llvm::FunctionCallee ctDeleteArray = CT_RUNTIME_CALLEE(module, __ct_delete_array);
        llvm::FunctionCallee ctDeleteNothrow = CT_RUNTIME_CALLEE(module, __ct_delete_nothrow);
        llvm::FunctionCallee ctDeleteArrayNothrow =
            CT_RUNTIME_CALLEE(module, __ct_delete_array_nothrow);
        llvm::FunctionCallee ctDeleteDestroying = CT_RUNTIME_CALLEE(module, __ct_delete_destroying);
        llvm::FunctionCallee ctDeleteArrayDestroying =
            CT_RUNTIME_CALLEE(module, __ct_delete_array_destroying);
        llvm::FunctionCallee ctAutoFree = CT_RUNTIME_CALLEE(module, __ct_autofree);
        llvm::FunctionCallee ctAutoFreeDelete = CT_RUNTIME_CALLEE(module, __ct_autofree_delete);
        llvm::FunctionCallee ctAutoFreeDeleteArray =
            CT_RUNTIME_CALLEE(module, __ct_autofree_delete_array);
        llvm::FunctionCallee ctPosixMemalign = CT_RUNTIME_CALLEE(module, __ct_posix_memalign);
        llvm::FunctionCallee ctAlignedAlloc = CT_RUNTIME_CALLEE(module, __ct_aligned_alloc);
        llvm::FunctionCallee ctMmap = CT_RUNTIME_CALLEE(module, __ct_mmap);
        llvm::FunctionCallee ctMunmap = CT_RUNTIME_CALLEE(module, __ct_munmap);
        llvm::FunctionCallee ctSbrk = CT_RUNTIME_CALLEE(module, __ct_sbrk);
        llvm::FunctionCallee ctBrk = CT_RUNTIME_CALLEE(module, __ct_brk);
        llvm::FunctionCallee ctAutoFreeMunmap = CT_RUNTIME_CALLEE(module, __ct_autofree_munmap);

        llvm::DenseMap<const llvm::DILocation*, llvm::Constant*> siteCache;
        llvm::Constant* unknownSite = nullptr;
        llvm::SmallVector<llvm::CallBase*, 16> mallocCalls;
        llvm::SmallVector<llvm::CallBase*, 16> callocCalls;
        llvm::SmallVector<llvm::CallBase*, 16> reallocCalls;
        llvm::SmallVector<llvm::CallBase*, 16> posixMemalignCalls;
        llvm::SmallVector<llvm::WeakTrackingVH, 16> alignedAllocCalls;
        llvm::SmallVector<llvm::WeakTrackingVH, 16> mmapCalls;
        llvm::SmallVector<llvm::CallBase*, 16> munmapCalls;
        llvm::SmallVector<llvm::WeakTrackingVH, 16> sbrkCalls;
        llvm::SmallVector<llvm::CallBase*, 16> brkCalls;
        llvm::SmallVector<llvm::CallBase*, 16> freeCalls;
        llvm::SmallVector<llvm::CallBase*, 16> newCalls;
        llvm::SmallVector<llvm::CallBase*, 16> newArrayCalls;
        llvm::SmallVector<llvm::CallBase*, 16> newNothrowCalls;
        llvm::SmallVector<llvm::CallBase*, 16> newArrayNothrowCalls;
        llvm::SmallVector<llvm::CallBase*, 16> deleteCalls;
        llvm::SmallVector<llvm::CallBase*, 16> deleteArrayCalls;
        llvm::SmallVector<llvm::CallBase*, 16> deleteNothrowCalls;
        llvm::SmallVector<llvm::CallBase*, 16> deleteArrayNothrowCalls;
        llvm::SmallVector<llvm::CallBase*, 16> deleteDestroyingCalls;
        llvm::SmallVector<llvm::CallBase*, 16> deleteArrayDestroyingCalls;
        // Objective-C objects are tracked with the Apple runtime only; GNUstep emits the
        // same allocation calls, but the instrumentation runtime cannot track them there.
        const bool trackObjcObjects = llvm::Triple(module.getTargetTriple()).isOSDarwin();
        llvm::SmallVector<llvm::CallBase*, 16> objcAllocCalls;
        struct AllocSite
        {
            llvm::Value* value = nullptr;
            llvm::AllocaInst* outAlloca = nullptr;
            ReturnAllocKind kind = ReturnAllocKind::None;
        };
        llvm::SmallVector<AllocSite, 32> allocSites;
        // The sites of each function, allocSites[first, second): the collection appends them
        // function by function.
        llvm::DenseMap<const llvm::Function*, std::pair<size_t, size_t>> sitesOfFunction;
        llvm::SmallVector<llvm::CallBase*, 16> unusedResultCalls;
        llvm::DenseMap<const llvm::Function*, ReturnAllocKind> returnsOwned;
        llvm::SmallPtrSet<const llvm::Value*, 32> instantAutoFreeValues;
        // Whether a variable is dead, asked for each call result stored into it. The collection of
        // the sites and the release of the unused results below add no use to a variable, so an
        // answer holds until they end (#256). After them, the releases at a return load the
        // variable of a posix_memalign block, and the rewrite of its call asks again.
        DeadAllocas deadAllocas;

        for (llvm::Function& func : module)
        {
            if (!isUserDefinedFunction(func))
            {
                continue;
            }
            ReturnAllocKind kind = classifyReturnAllocKind(func);
            if (kind != ReturnAllocKind::None)
            {
                returnsOwned.try_emplace(&func, kind);
            }
        }

        for (llvm::Function& func : module)
        {
            if (!shouldRewriteAllocations(func))
            {
                continue;
            }
            const size_t firstSite = allocSites.size();
            for (llvm::BasicBlock& bb : func)
            {
                for (llvm::Instruction& inst : bb)
                {
                    auto* call = llvm::dyn_cast<llvm::CallBase>(&inst);
                    if (!call)
                    {
                        continue;
                    }

                    llvm::Function* callee = getCalledFunction(*call);
                    if (!callee)
                    {
                        continue;
                    }

                    llvm::StringRef name = callee->getName();
                    // Releases are rewritten in every function, allocations only in user
                    // code: see shouldRewriteAllocations.
                    if (!isUserCall(*call) && !isReleaseCall(*callee, name))
                    {
                        continue;
                    }
                    if (trackObjcObjects && isObjcAllocation(*call, name))
                    {
                        objcAllocCalls.push_back(call);
                        continue;
                    }
                    if (const std::optional<CAllocFunction> function = cAllocFunctionNamed(name))
                    {
                        switch (*function)
                        {
                        case CAllocFunction::Malloc:
                            if (isMallocLike(*callee))
                            {
                                mallocCalls.push_back(call);
                                allocSites.push_back({call, nullptr, ReturnAllocKind::MallocLike});
                                if (isEffectivelyUnused(call, layout, deadAllocas))
                                    instantAutoFreeValues.insert(call);
                            }
                            break;
                        case CAllocFunction::Calloc:
                            if (isCallocLike(*callee))
                            {
                                callocCalls.push_back(call);
                                allocSites.push_back({call, nullptr, ReturnAllocKind::MallocLike});
                                if (isEffectivelyUnused(call, layout, deadAllocas))
                                    instantAutoFreeValues.insert(call);
                            }
                            break;
                        case CAllocFunction::PosixMemalign:
                            if (isPosixMemalignLike(*callee))
                            {
                                posixMemalignCalls.push_back(call);
                                if (auto* outAlloca = llvm::dyn_cast<llvm::AllocaInst>(
                                        call->getArgOperand(0)->stripPointerCasts()))
                                {
                                    allocSites.push_back(
                                        {nullptr, outAlloca, ReturnAllocKind::MallocLike});
                                }
                            }
                            break;
                        case CAllocFunction::Realloc:
                            if (isReallocLike(*callee))
                            {
                                reallocCalls.push_back(call);
                                allocSites.push_back({call, nullptr, ReturnAllocKind::MallocLike});
                            }
                            break;
                        case CAllocFunction::AlignedAlloc:
                            if (isAlignedAllocLike(*callee))
                            {
                                alignedAllocCalls.push_back(call);
                                allocSites.push_back({call, nullptr, ReturnAllocKind::MallocLike});
                                if (isEffectivelyUnused(call, layout, deadAllocas))
                                    instantAutoFreeValues.insert(call);
                            }
                            break;
                        case CAllocFunction::Free:
                            if (isFreeLike(*callee))
                            {
                                freeCalls.push_back(call);
                            }
                            break;
                        }
                        continue;
                    }
                    if (isMmapLikeName(name))
                    {
                        if (isMmapLike(*callee))
                        {
                            mmapCalls.push_back(call);
                            allocSites.push_back({call, nullptr, ReturnAllocKind::MmapLike});
                            if (isEffectivelyUnused(call, layout, deadAllocas))
                                instantAutoFreeValues.insert(call);
                        }
                        continue;
                    }
                    if (isMunmapLikeName(name))
                    {
                        if (isMunmapLike(*callee))
                        {
                            munmapCalls.push_back(call);
                        }
                        continue;
                    }
                    if (isSbrkLikeName(name))
                    {
                        if (isSbrkLike(*callee))
                        {
                            sbrkCalls.push_back(call);
                            allocSites.push_back({call, nullptr, ReturnAllocKind::SbrkLike});
                            if (isEffectivelyUnused(call, layout, deadAllocas))
                                instantAutoFreeValues.insert(call);
                        }
                        continue;
                    }
                    if (isBrkLikeName(name))
                    {
                        if (isBrkLike(*callee))
                        {
                            brkCalls.push_back(call);
                        }
                        continue;
                    }

                    bool isArray = false;
                    OperatorNewKind newKind = OperatorNewKind::Normal;
                    if (isOperatorNewName(name, isArray, newKind) && isNewLike(*callee))
                    {
                        if (newKind == OperatorNewKind::Nothrow)
                        {
                            if (isArray)
                                newArrayNothrowCalls.push_back(call);
                            else
                                newNothrowCalls.push_back(call);
                        }
                        else
                        {
                            if (isArray)
                                newArrayCalls.push_back(call);
                            else
                                newCalls.push_back(call);
                        }
                        allocSites.push_back(
                            {call, nullptr,
                             isArray ? ReturnAllocKind::NewArrayLike : ReturnAllocKind::NewLike});
                        if (isEffectivelyUnused(call, layout, deadAllocas))
                            instantAutoFreeValues.insert(call);
                        continue;
                    }
                    OperatorDeleteKind delKind = OperatorDeleteKind::Normal;
                    if (isOperatorDeleteName(name, isArray, delKind) && isDeleteLike(*callee))
                    {
                        if (delKind == OperatorDeleteKind::Destroying)
                        {
                            if (isArray)
                                deleteArrayDestroyingCalls.push_back(call);
                            else
                                deleteDestroyingCalls.push_back(call);
                        }
                        else if (delKind == OperatorDeleteKind::Nothrow)
                        {
                            if (isArray)
                                deleteArrayNothrowCalls.push_back(call);
                            else
                                deleteNothrowCalls.push_back(call);
                        }
                        else
                        {
                            if (isArray)
                                deleteArrayCalls.push_back(call);
                            else
                                deleteCalls.push_back(call);
                        }
                    }

                    if (isEffectivelyUnused(call, layout, deadAllocas))
                    {
                        if (auto it = returnsOwned.find(callee); it != returnsOwned.end())
                        {
                            (void)it;
                            unusedResultCalls.push_back(call);
                        }
                    }
                }
            }
            if (allocSites.size() != firstSite)
                sitesOfFunction[&func] = {firstSite, allocSites.size()};
        }

        for (llvm::CallBase* call : unusedResultCalls)
        {
            if (!isEffectivelyUnused(call, layout, deadAllocas))
                continue;
            llvm::Function* callee = getCalledFunction(*call);
            ReturnAllocKind kind = ReturnAllocKind::None;
            if (auto it = returnsOwned.find(callee); it != returnsOwned.end())
            {
                kind = it->second;
            }
            if (kind == ReturnAllocKind::None)
                continue;
            auto* callInst = llvm::dyn_cast<llvm::CallInst>(call);
            if (!callInst)
                continue;
            llvm::Instruction* insertPt = callInst->getNextNode();
            if (!insertPt)
            {
                insertPt = callInst->getParent()->getTerminator();
            }
            llvm::IRBuilder<> builder(insertPt);
            llvm::Value* ptr = callInst;
            if (ptr->getType() != voidPtrTy)
            {
                ptr = builder.CreateBitCast(ptr, voidPtrTy);
            }
            if (kind == ReturnAllocKind::NewArrayLike)
            {
                builder.CreateCall(ctAutoFreeDeleteArray, {ptr});
            }
            else if (kind == ReturnAllocKind::NewLike)
            {
                builder.CreateCall(ctAutoFreeDelete, {ptr});
            }
            else if (kind == ReturnAllocKind::MmapLike)
            {
                builder.CreateCall(ctAutoFreeMunmap, {ptr});
            }
            else if (kind == ReturnAllocKind::SbrkLike)
            {
                llvm::FunctionCallee ctAutoFreeSbrk = CT_RUNTIME_CALLEE(module, __ct_autofree_sbrk);
                builder.CreateCall(ctAutoFreeSbrk, {ptr});
            }
            else
            {
                builder.CreateCall(ctAutoFree, {ptr});
            }
            logAutofreeState("autofree-immediate", EscapeState::Unreachable, ptr, nullptr);
        }

        for (llvm::Function& func : module)
        {
            if (!isUserDefinedFunction(func))
            {
                continue;
            }
            auto range = sitesOfFunction.find(&func);
            if (range == sitesOfFunction.end())
                continue;
            llvm::SmallVector<AllocSite, 16> localSites;
            for (const auto& site :
                 llvm::ArrayRef<AllocSite>(allocSites)
                     .slice(range->second.first, range->second.second - range->second.first))
            {
                if (site.value)
                {
                    if (instantAutoFreeValues.contains(site.value))
                    {
                        continue;
                    }
                    if (auto* inst = llvm::dyn_cast<llvm::Instruction>(site.value))
                    {
                        if (inst->getFunction() == &func)
                        {
                            localSites.push_back(site);
                        }
                    }
                }
                else if (site.outAlloca && site.outAlloca->getFunction() == &func)
                {
                    if (instantAutoFreeValues.contains(site.outAlloca))
                    {
                        continue;
                    }
                    localSites.push_back(site);
                }
            }
            if (localSites.empty())
                continue;

            llvm::SmallVector<llvm::ReturnInst*, 4> returns;
            for (llvm::BasicBlock& bb : func)
            {
                if (auto* ret = llvm::dyn_cast<llvm::ReturnInst>(bb.getTerminator()))
                {
                    returns.push_back(ret);
                }
            }
            if (returns.empty())
                continue;

            // Only a site that stays local asks for the tree: built then, once.
            std::optional<llvm::DominatorTree> dominators;
            auto dominatorTree = [&]() -> const llvm::DominatorTree&
            {
                if (!dominators)
                    dominators.emplace(func);
                return *dominators;
            };
            for (const auto& site : localSites)
            {
                EscapeState state = EscapeState::ReachableLocal;
                if (site.value)
                {
                    logAutofreeDecision("candidate", site.value, site.kind);
                    state = classifyPointerEscape(site.value, escapeCtx);
                }
                else if (site.outAlloca)
                {
                    logAutofreeDecision("candidate-alloca", site.outAlloca, site.kind);
                    state = classifyAllocaEscape(site.outAlloca, escapeCtx);
                }
                if (state != EscapeState::ReachableLocal)
                {
                    if (site.value)
                    {
                        logAutofreeDecision("escape", site.value, site.kind);
                        logAutofreeState("state", state, site.value, nullptr);
                    }
                    else if (site.outAlloca)
                    {
                        logAutofreeDecision("escape-alloca", site.outAlloca, site.kind);
                        logAutofreeState("state", state, site.outAlloca, nullptr);
                    }
                    continue;
                }

                for (llvm::ReturnInst* ret : returns)
                {
                    // The release uses the allocation, which must then be on every path to
                    // the return. One made in a branch, or in a loop the function can leave
                    // without entering, is left to the leak report. One made in a loop block
                    // on every path, such as the body of a do-while loop, is released: the
                    // release frees the block of the last iteration and leaves those of the
                    // earlier iterations to the leak report.
                    // A return ends its block, so an allocation of that block comes before
                    // it, unreachable blocks included: the tree is not asked, as it would
                    // compare the two by their order, which LLVM finds again by walking the
                    // block after each release inserted there.
                    if (site.value)
                    {
                        auto* allocation = llvm::cast<llvm::Instruction>(site.value);
                        if (allocation->getParent() != ret->getParent() &&
                            !dominatorTree().dominates(allocation, ret))
                        {
                            continue;
                        }
                    }
                    llvm::IRBuilder<> builder(ret);
                    llvm::Value* ptr = nullptr;
                    if (site.value)
                    {
                        ptr = site.value;
                    }
                    else if (site.outAlloca)
                    {
                        ptr = builder.CreateLoad(voidPtrTy, site.outAlloca);
                    }
                    if (!ptr)
                        continue;
                    if (ptr->getType() != voidPtrTy)
                    {
                        ptr = builder.CreateBitCast(ptr, voidPtrTy);
                    }
                    if (site.kind == ReturnAllocKind::NewArrayLike)
                    {
                        builder.CreateCall(ctAutoFreeDeleteArray, {ptr});
                    }
                    else if (site.kind == ReturnAllocKind::NewLike)
                    {
                        builder.CreateCall(ctAutoFreeDelete, {ptr});
                    }
                    else if (site.kind == ReturnAllocKind::MmapLike)
                    {
                        builder.CreateCall(ctAutoFreeMunmap, {ptr});
                    }
                    else if (site.kind == ReturnAllocKind::SbrkLike)
                    {
                        llvm::FunctionCallee ctAutoFreeSbrk =
                            CT_RUNTIME_CALLEE(module, __ct_autofree_sbrk);
                        builder.CreateCall(ctAutoFreeSbrk, {ptr});
                    }
                    else
                    {
                        builder.CreateCall(ctAutoFree, {ptr});
                    }
                    logAutofreeDecision("inserted", ptr, site.kind);
                    logAutofreeState("autofree-return", EscapeState::ReachableLocal, ptr, nullptr);
                }
            }
        }

        RewriteContext ctx{module, siteCache, unknownSite, instantAutoFreeValues, voidPtrTy};
        auto release = [](llvm::FunctionCallee callee) { return [callee]() { return callee; }; };

        rewriteCalls(mallocCalls, ctx, {ctMalloc, ctMallocUnreachable, release(ctAutoFree)});
        rewriteCalls(callocCalls, ctx, {ctCalloc, ctCallocUnreachable, release(ctAutoFree)});

        for (llvm::CallBase* call : posixMemalignCalls)
        {
            llvm::IRBuilder<> builder(call);
            llvm::SmallVector<llvm::Value*, 8> args =
                coerceArguments(builder, *call, *ctPosixMemalign.getFunctionType(), 3, false);
            llvm::Value* outArg = args[0];
            args.push_back(getSiteString(module, *call, siteCache, unknownSite));
            llvm::CallBase* newCall = replaceCall(call, ctPosixMemalign, args);

            // The result lives in the out-parameter: a dead out-alloca means the
            // program never reads it, so the allocation is released at once.
            if (auto* outAlloca = llvm::dyn_cast<llvm::AllocaInst>(outArg->stripPointerCasts()))
            {
                if (isAllocaDead(outAlloca))
                {
                    instantAutoFreeValues.insert(outAlloca);
                    llvm::Instruction* insertPt = newCall ? newCall->getNextNode() : nullptr;
                    if (!insertPt)
                    {
                        insertPt = newCall ? newCall->getParent()->getTerminator() : nullptr;
                    }
                    if (!insertPt)
                    {
                        continue;
                    }
                    llvm::IRBuilder<> afterBuilder(insertPt);
                    llvm::Value* loaded = afterBuilder.CreateLoad(voidPtrTy, outAlloca);
                    afterBuilder.CreateCall(ctAutoFree, {loaded});
                    logAutofreeState("autofree-immediate", EscapeState::Unreachable, loaded,
                                     nullptr);
                }
            }
        }

        rewriteCalls(reallocCalls, ctx, {ctRealloc});
        rewriteCalls(alignedAllocCalls, ctx, {ctAlignedAlloc, {}, release(ctAutoFree)});
        rewriteCalls(mmapCalls, ctx, {ctMmap, {}, release(ctAutoFreeMunmap)});
        rewriteCalls(munmapCalls, ctx, {ctMunmap});
        rewriteCalls(sbrkCalls, ctx,
                     {ctSbrk,
                      {},
                      [&module]() { return CT_RUNTIME_CALLEE(module, __ct_autofree_sbrk); },
                      /*signExtendIntegers=*/true});
        rewriteCalls(brkCalls, ctx, {ctBrk});

        rewriteCalls(newCalls, ctx, {ctNew, ctNewUnreachable, release(ctAutoFreeDelete)});
        rewriteCalls(newArrayCalls, ctx,
                     {ctNewArray, ctNewArrayUnreachable, release(ctAutoFreeDeleteArray)});
        rewriteCalls(newNothrowCalls, ctx,
                     {ctNewNothrow, ctNewNothrowUnreachable, release(ctAutoFreeDelete)});
        rewriteCalls(
            newArrayNothrowCalls, ctx,
            {ctNewArrayNothrow, ctNewArrayNothrowUnreachable, release(ctAutoFreeDeleteArray)});

        rewriteCalls(freeCalls, ctx, {ctFree});
        rewriteCalls(deleteCalls, ctx, {ctDelete});
        rewriteCalls(deleteArrayCalls, ctx, {ctDeleteArray});
        rewriteCalls(deleteNothrowCalls, ctx, {ctDeleteNothrow});
        rewriteCalls(deleteArrayNothrowCalls, ctx, {ctDeleteArrayNothrow});
        rewriteCalls(deleteDestroyingCalls, ctx, {ctDeleteDestroying});
        rewriteCalls(deleteArrayDestroyingCalls, ctx, {ctDeleteArrayDestroying});

        // An Objective-C object is recorded once allocated. Its memory and reference count
        // stay with the Objective-C runtime, which tells the instrumentation runtime when
        // it deallocates the object; nothing here releases it.
        if (!objcAllocCalls.empty())
        {
            llvm::FunctionCallee ctObjcTrack = CT_RUNTIME_CALLEE(module, __ct_objc_track);
            for (llvm::CallBase* call : objcAllocCalls)
            {
                llvm::IRBuilder<> builder(insertionPointAfter(*call));
                builder.SetCurrentDebugLocation(call->getDebugLoc());
                builder.CreateCall(ctObjcTrack,
                                   {call, call->getArgOperand(0),
                                    getSiteString(module, *call, siteCache, unknownSite)});
            }
        }

        // Before any static initializer of the module, which may register exit-time code
        // that releases blocks: the leak report must run after that code.
        llvm::FunctionCallee scheduleLeakReport =
            CT_RUNTIME_CALLEE(module, __ct_schedule_leak_report);
        llvm::appendToGlobalCtors(module,
                                  llvm::cast<llvm::Function>(scheduleLeakReport.getCallee()),
                                  kScheduleLeakReportPriority);
    }

} // namespace compilerlib
