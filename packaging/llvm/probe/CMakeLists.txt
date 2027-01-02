# SPDX-License-Identifier: Apache-2.0
#
# A program that finds LLVM and Clang as those of CoreTrace do, for check.sh.
cmake_minimum_required(VERSION 3.16)
project(probe LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
find_package(LLVM REQUIRED CONFIG)
find_package(Clang REQUIRED CONFIG)
message(STATUS "LLVM of ${LLVM_DIR}, Clang of ${Clang_DIR}")

add_executable(probe probe.cpp)
target_include_directories(probe SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${CLANG_INCLUDE_DIRS})
target_link_libraries(probe PRIVATE clang-cpp LLVM)
# The headers of the clang that is beside these libraries, as compilerlib finds them.
target_compile_definitions(probe PRIVATE
  PROBE_RESOURCE_DIR="${LLVM_LIBRARY_DIR}/clang/${LLVM_VERSION_MAJOR}")
