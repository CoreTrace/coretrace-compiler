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

find_package(Threads REQUIRED)
add_subdirectory("${CORETRACE_COMPILER_DIR}" coretrace-compiler EXCLUDE_FROM_ALL)

add_executable(compile_all compile_all.cpp)
target_link_libraries(compile_all PRIVATE cc::compilerlib_static Threads::Threads)
