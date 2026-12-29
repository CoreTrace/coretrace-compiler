// SPDX-License-Identifier: Apache-2.0
//
// The same as pass_plugin.cpp for Clang: a plugin whose matchers, the objects whose tables of
// virtual functions our libraries no longer export, are read by the library, next to those that
// the library makes from a text.
#include <clang/AST/ASTConsumer.h>
#include <clang/ASTMatchers/ASTMatchFinder.h>
#include <clang/ASTMatchers/Dynamic/Parser.h>
#include <clang/Frontend/CompilerInstance.h>
#include <clang/Frontend/FrontendPluginRegistry.h>
#include <llvm/Support/raw_ostream.h>

using namespace clang;
using namespace clang::ast_matchers;

namespace
{
    class Teller : public MatchFinder::MatchCallback
    {
      public:
        explicit Teller(const char* name) : name(name) {}

        void run(const MatchFinder::MatchResult& result) override
        {
            if (const auto* found = result.Nodes.getNodeAs<NamedDecl>("x"))
                llvm::outs() << name << ": " << found->getQualifiedNameAsString() << '\n';
            else if (const auto* statement = result.Nodes.getNodeAs<Stmt>("x"))
                llvm::outs() << name << ": " << statement->getStmtClassName() << " at "
                             << result.SourceManager->getSpellingLineNumber(
                                    statement->getBeginLoc())
                             << '\n';
            else
                llvm::outs() << name << ": nothing of a known type\n";
        }

      private:
        const char* name;
    };

    class Consumer : public ASTConsumer
    {
      public:
        void HandleTranslationUnit(ASTContext& context) override
        {
            Teller declarations("declaration"), statements("statement"), parsed("from a text");
            MatchFinder finder;
            finder.addMatcher(functionDecl(isExpansionInMainFile(), isInline()).bind("x"),
                              &declarations);
            finder.addMatcher(functionDecl(isExpansionInMainFile(),
                                           hasParameter(0, hasType(isInteger())),
                                           returns(asString("int")))
                                  .bind("x"),
                              &declarations);
            finder.addMatcher(varDecl(isExpansionInMainFile(), hasGlobalStorage(),
                                      hasInitializer(ignoringImpCasts(integerLiteral(equals(3)))))
                                  .bind("x"),
                              &declarations);
            finder.addMatcher(callExpr(callee(functionDecl(matchesName("^::[a-z]+$"))),
                                       hasAncestor(functionDecl(unless(isInline()))))
                                  .bind("x"),
                              &statements);
            finder.addMatcher(forStmt(hasBody(forEachDescendant(expr().bind("x")))), &statements);
            for (const char* text :
                 {"functionDecl(isExpansionInMainFile(), hasBody(compoundStmt())).bind(\"x\")",
                  "binaryOperator(hasOperatorName(\"*\"), hasLHS(ignoringImpCasts(declRefExpr()))"
                  ").bind(\"x\")",
                  "functionDecl(nothing())"})
            {
                dynamic::Diagnostics errors;
                llvm::StringRef code(text);
                if (const auto matcher =
                        dynamic::Parser::parseMatcherExpression(code, nullptr, nullptr, &errors))
                    finder.addDynamicMatcher(*matcher, &parsed);
                else
                    llvm::outs() << errors.toStringFull() << '\n';
            }
            finder.matchAST(context);
        }
    };

    class Action : public PluginASTAction
    {
        std::unique_ptr<ASTConsumer> CreateASTConsumer(CompilerInstance&, llvm::StringRef) override
        {
            return std::make_unique<Consumer>();
        }

        bool ParseArgs(const CompilerInstance&, const std::vector<std::string>&) override
        {
            return true;
        }

        ActionType getActionType() override
        {
            return AddAfterMainAction;
        }
    };
} // namespace

static FrontendPluginRegistry::Add<Action> added("clients", "match a source");
