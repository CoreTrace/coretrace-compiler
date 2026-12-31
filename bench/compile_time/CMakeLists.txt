# SPDX-License-Identifier: Apache-2.0
#
# The measuring program of scripts/bench/compile_time.py. A project of its own, built against the
# coretrace-compiler sources in CORETRACE_COMPILER_DIR, so that one program measures any revision.
cmake_minimum_required(VERSION 3.16)
project(compile_all LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

set(CORETRACE_COMPILER_DIR "${CMAKE_CURRENT_LIST_DIR}/../.." CACHE PATH
    "The coretrace-compiler sources to measure")
# Compilations outside instrumentation need neither the runtime nor the tests.
set(CORETRACE_COMPILER_BUILD_RUNTIME OFF CACHE BOOL "" FORCE)
set(CORETRACE_BUILD_UNIT_TESTS OFF CACHE BOOL "" FORCE)

# Found here first, for the revision to use too: its own search keeps what the cache holds.
find_package(LLVM REQUIRED CONFIG)
find_package(Clang REQUIRED CONFIG)
find_package(Threads REQUIRED)
add_subdirectory("${CORETRACE_COMPILER_DIR}" coretrace-compiler EXCLUDE_FROM_ALL)

add_executable(compile_all compile_all.cpp)
target_link_libraries(compile_all PRIVATE cc::compilerlib_static Threads::Threads)

# What the results say of the build, and where the compilerlib that it links really comes from.
get_target_property(compilerlib_directory cc::compilerlib_static SOURCE_DIR)
file(WRITE "${CMAKE_BINARY_DIR}/toolchain.json" "{
  \"compilerlib\": \"${compilerlib_directory}\",
  \"llvm\": \"${LLVM_PACKAGE_VERSION}\",
  \"llvm_dir\": \"${LLVM_DIR}\",
  \"clang_dir\": \"${Clang_DIR}\",
  \"tools\": \"${LLVM_TOOLS_BINARY_DIR}\",
  \"built_with\": \"${CMAKE_CXX_COMPILER_ID} ${CMAKE_CXX_COMPILER_VERSION}\",
  \"cmake\": \"${CMAKE_VERSION}\"
}
")
