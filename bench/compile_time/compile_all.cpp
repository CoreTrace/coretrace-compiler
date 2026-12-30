// SPDX-License-Identifier: Apache-2.0
//
// Compiles a list of sources with compilerlib, and times it. scripts/bench/compile_time.py builds
// this program against two revisions; it uses compilerlib's public interface only.
//
//   compile_all COMMANDS THREADS DIRECTORY
//
// Each line of COMMANDS holds the arguments of one compilation, separated by tabs; the threads
// take them in order. DIRECTORY receives the diagnostics of each one, in <line>.txt from 0, and
// result.txt: the elapsed seconds, the CPU seconds and the peak memory in KiB of the whole, then
// a line per compilation, 1 if it succeeded or 0, and its seconds.

#include "compilerlib/compiler.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <sys/resource.h>
#include <thread>
#include <vector>

namespace
{
    using Clock = std::chrono::steady_clock;

    struct Compilation
    {
        std::vector<std::string> arguments;
        compilerlib::CompileResult result;
        double seconds = 0;
    };

    double secondsSince(Clock::time_point start)
    {
        return std::chrono::duration<double>(Clock::now() - start).count();
    }

    [[noreturn]] void fail(const std::string& message)
    {
        std::cerr << "compile_all: " << message << "\n";
        std::exit(2);
    }

    std::vector<Compilation> readCommands(const std::string& path)
    {
        std::ifstream file(path);
        std::vector<Compilation> compilations;
        for (std::string line; std::getline(file, line);)
        {
            Compilation compilation;
            std::istringstream fields(line);
            for (std::string argument; std::getline(fields, argument, '\t');)
                compilation.arguments.push_back(argument);
            compilations.push_back(std::move(compilation));
        }
        if (compilations.empty())
            fail("no command in " + path);
        return compilations;
    }

    // Of this process and of the programs a revision may run for its jobs.
    double cpuSeconds()
    {
        double seconds = 0;
        for (const int who : {RUSAGE_SELF, RUSAGE_CHILDREN})
        {
            rusage usage{};
            getrusage(who, &usage);
            for (const timeval& time : {usage.ru_utime, usage.ru_stime})
                seconds += static_cast<double>(time.tv_sec) + time.tv_usec / 1e6;
        }
        return seconds;
    }

    // Of the largest process: this one, or a program that a revision ran for a job. Two of these
    // at once count as one.
    long peakKib()
    {
        long peak = 0;
        for (const int who : {RUSAGE_SELF, RUSAGE_CHILDREN})
        {
            rusage usage{};
            getrusage(who, &usage);
            peak = std::max(peak, usage.ru_maxrss);
        }
#if defined(__APPLE__)
        return peak / 1024; // In bytes there, in KiB on Linux.
#else
        return peak;
#endif
    }

    void compileAll(std::vector<Compilation>& compilations, unsigned threads)
    {
        std::atomic<size_t> next{0};
        auto work = [&]
        {
            for (size_t index = next++; index < compilations.size(); index = next++)
            {
                Compilation& compilation = compilations[index];
                const Clock::time_point start = Clock::now();
                compilation.result = compilerlib::compile(compilation.arguments);
                compilation.seconds = secondsSince(start);
            }
        };
        std::vector<std::thread> others;
        for (unsigned thread = 1; thread < threads; ++thread)
            others.emplace_back(work);
        work();
        for (std::thread& other : others)
            other.join();
    }

    void write(const std::string& path, const std::string& text)
    {
        std::ofstream file(path, std::ios::binary);
        file << text;
        if (!file.flush())
            fail("cannot write " + path);
    }
} // namespace

int main(int argc, char** argv)
{
    if (argc != 4)
        fail("usage: compile_all COMMANDS THREADS DIRECTORY");
    std::vector<Compilation> compilations = readCommands(argv[1]);
    const long threads = std::strtol(argv[2], nullptr, 10);
    if (threads < 1)
        fail(std::string("not a number of threads: ") + argv[2]);
    const std::string directory = argv[3];

    const double cpuBefore = cpuSeconds();
    const Clock::time_point start = Clock::now();
    compileAll(compilations, static_cast<unsigned>(threads));
    const double seconds = secondsSince(start);
    const double cpu = cpuSeconds() - cpuBefore;

    std::ostringstream result;
    result << std::fixed << seconds << " " << cpu << " " << peakKib() << "\n";
    for (size_t index = 0; index < compilations.size(); ++index)
    {
        const Compilation& compilation = compilations[index];
        write(directory + "/" + std::to_string(index) + ".txt", compilation.result.diagnostics);
        result << compilation.result.success << " " << compilation.seconds << "\n";
    }
    write(directory + "/result.txt", result.str());
    return 0;
}
