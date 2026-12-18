# SPDX-License-Identifier: Apache-2.0
#
# The program that times compilerlib's compilations outside instrumentation, driven by
# scripts/bench/compilation.py. A project of its own, built against the coretrace-compiler
# sources in CORETRACE_COMPILER_DIR, so that the same program measures several versions.
cmake_minimum_required(VERSION 3.16)
project(compile_bench LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

set(CORETRACE_COMPILER_DIR "${CMAKE_CURRENT_LIST_DIR}/../.." CACHE PATH
    "The coretrace-compiler sources to measure")
# Compilations outside instrumentation need neither the runtime nor the tests.
set(CORETRACE_COMPILER_BUILD_RUNTIME OFF CACHE BOOL "" FORCE)
set(CORETRACE_BUILD_UNIT_TESTS OFF CACHE BOOL "" FORCE)

find_package(LLVM REQUIRED CONFIG)
find_package(Clang REQUIRED CONFIG)
# The direct calls to Clang (`fixed`) use the API of LLVM 20.
if(NOT LLVM_VERSION_MAJOR EQUAL 20)
  message(FATAL_ERROR "compile_bench needs LLVM 20; ${LLVM_DIR} is LLVM ${LLVM_PACKAGE_VERSION}")
endif()
find_package(Threads REQUIRED)

add_subdirectory("${CORETRACE_COMPILER_DIR}" coretrace-compiler EXCLUDE_FROM_ALL)

add_executable(compile_bench compile_bench.cpp)
target_include_directories(compile_bench SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${CLANG_INCLUDE_DIRS})
separate_arguments(compile_bench_llvm_definitions NATIVE_COMMAND "${LLVM_DEFINITIONS}")
target_compile_definitions(compile_bench PRIVATE ${compile_bench_llvm_definitions})
target_link_libraries(compile_bench PRIVATE cc::compilerlib_static Threads::Threads)
coretrace_disable_rtti(compile_bench)
