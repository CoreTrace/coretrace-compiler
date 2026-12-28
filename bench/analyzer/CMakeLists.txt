# SPDX-License-Identifier: Apache-2.0
#
# coretrace-stack-analyzer as it is, built with the version of coretrace-compiler of our choice,
# for scripts/bench/end_to_end.py. The analyzer pins a version of its own; FetchContent keeps the
# first declaration of a name, which is the one below. The analyzer then records that revision,
# as it does its own: its program holds it, and so does each entry of its compile IR cache.
cmake_minimum_required(VERSION 3.21)
project(analyzer_bench LANGUAGES C CXX)

set(ANALYZER_DIR "" CACHE PATH "The coretrace-stack-analyzer sources to measure")
set(CORETRACE_COMPILER_REPOSITORY https://github.com/CoreTrace/coretrace-compiler.git CACHE STRING
    "Where coretrace-compiler is cloned from")
set(CORETRACE_COMPILER_SHA "" CACHE STRING "The commit of coretrace-compiler it is built with")
if(NOT ANALYZER_DIR OR NOT CORETRACE_COMPILER_SHA)
  message(FATAL_ERROR "ANALYZER_DIR and CORETRACE_COMPILER_SHA are required")
endif()

include(FetchContent)
FetchContent_Declare(cc
  GIT_REPOSITORY "${CORETRACE_COMPILER_REPOSITORY}"
  GIT_TAG "${CORETRACE_COMPILER_SHA}")

add_subdirectory("${ANALYZER_DIR}" analyzer)

# Loaded next to the analyzer, not linked with it.
add_library(load_probe MODULE load_probe.c)
target_link_libraries(load_probe PRIVATE ${CMAKE_DL_LIBS})
