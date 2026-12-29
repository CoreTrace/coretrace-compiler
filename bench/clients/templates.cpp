// SPDX-License-Identifier: Apache-2.0
//
// A plugin of Clang for lost_symbols.py. For each function template, and each member of a class
// template, that the headers of LLVM and Clang declare: its name, and whether this source defines
// it. A program compiles what it uses of a template that its headers define; what they only
// declare, it has to find in the libraries.
#include <clang/AST/ASTConsumer.h>
#include <clang/AST/RecursiveASTVisitor.h>
#include <clang/Frontend/CompilerInstance.h>
#include <clang/Frontend/FrontendPluginRegistry.h>
#include <llvm/Support/raw_ostream.h>

namespace
{
    class Printer : public clang::ASTConsumer, public clang::RecursiveASTVisitor<Printer>
    {
      public:
        void HandleTranslationUnit(clang::ASTContext& context) override
        {
            TraverseDecl(context.getTranslationUnitDecl());
        }

        bool VisitFunctionDecl(clang::FunctionDecl* function)
        {
            const clang::SourceManager& sources = function->getASTContext().getSourceManager();
            const llvm::StringRef file =
                sources.getFilename(sources.getSpellingLoc(function->getLocation()));
            // Those of the language's library are the compiler's, not LLVM's.
            if (!function->isTemplated() || !file.contains("/llvm"))
                return true;
            const bool defined = function->isDefined() || function->isDeleted() ||
                                 function->isDefaulted() || function->isPureVirtual();
            // That of the template, where it is one. In a namespace, they have none.
            const clang::Decl* described = function->getDescribedFunctionTemplate();
            const clang::AccessSpecifier access = (described ? described : function)->getAccess();
            llvm::outs() << (defined ? "defined " : "declared ")
                         << (access == clang::AS_none ? "public" : clang::getAccessSpelling(access))
                         << ' ' << function->getQualifiedNameAsString() << '\n';
            return true;
        }
    };

    class Action : public clang::PluginASTAction
    {
        std::unique_ptr<clang::ASTConsumer> CreateASTConsumer(clang::CompilerInstance&,
                                                              llvm::StringRef) override
        {
            return std::make_unique<Printer>();
        }

        bool ParseArgs(const clang::CompilerInstance&, const std::vector<std::string>&) override
        {
            return true;
        }

        ActionType getActionType() override
        {
            return AddAfterMainAction;
        }
    };
} // namespace

static clang::FrontendPluginRegistry::Add<Action> added("templates", "tell which are defined");
