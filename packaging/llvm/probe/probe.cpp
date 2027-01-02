// SPDX-License-Identifier: Apache-2.0
//
// Uses both libraries, for check.sh: compiles a function to optimized IR with Clang and prints it.
// The libraries that it runs on go to the standard error, for the output to be the same on any.
#include <clang/CodeGen/CodeGenAction.h>
#include <clang/Tooling/Tooling.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/raw_ostream.h>

#include <cstdlib>
#include <fstream>
#include <memory>
#include <set>
#include <string>

namespace {

// Where the loader found the libraries of this process.
void printLibraries() {
  std::ifstream maps("/proc/self/maps");
  std::set<std::string> libraries;
  for (std::string line; std::getline(maps, line);) {
    const std::size_t path = line.find('/');
    if (path != std::string::npos &&
        (line.find("/libLLVM", path) != std::string::npos ||
         line.find("/libclang-cpp", path) != std::string::npos))
      libraries.insert(line.substr(path));
  }
  for (const std::string &library : libraries)
    llvm::errs() << library << '\n';
}

// Keeps the module of the source that it compiles.
class Compile : public clang::EmitLLVMOnlyAction {
public:
  Compile(llvm::LLVMContext &context, std::unique_ptr<llvm::Module> &module)
      : clang::EmitLLVMOnlyAction(&context), module_(module) {}

  void EndSourceFileAction() override {
    clang::EmitLLVMOnlyAction::EndSourceFileAction();
    module_ = takeModule();
  }

private:
  std::unique_ptr<llvm::Module> &module_;
};

}  // namespace

int main() {
  // Those of another clang, once the one that this program was built with is removed.
  const char *headers = std::getenv("PROBE_RESOURCE_DIR");
  llvm::InitializeNativeTarget();
  llvm::LLVMContext context;
  std::unique_ptr<llvm::Module> module;
  const bool compiled = clang::tooling::runToolOnCodeWithArgs(
      std::make_unique<Compile>(context, module),
      "#include <stddef.h>\n"
      "template <typename T> T sum(const T *values, size_t count) {\n"
      "  T total{};\n"
      "  for (size_t i = 0; i < count; ++i) total += values[i] * values[i];\n"
      "  return total;\n"
      "}\n"
      "int squares(const int *values, size_t count) { return sum(values, count); }\n",
      {"-O2", "-std=c++17",
       "-resource-dir=" + std::string(headers ? headers : PROBE_RESOURCE_DIR)}, "probe-input.cpp");
  if (!compiled || !module)
    return 1;
  // The version that Clang gives of itself has the name of its vendor.
  if (llvm::NamedMDNode *ident = module->getNamedMetadata("llvm.ident"))
    module->eraseNamedMetadata(ident);
  module->print(llvm::outs(), nullptr);
  printLibraries();
}
