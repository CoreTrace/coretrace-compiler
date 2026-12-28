// SPDX-License-Identifier: Apache-2.0
//
// Tells what coretrace-stack-analyzer's loading cost, without a change to the analyzer: once every
// module is loaded, it gives the memory the compilations freed back to the system, with its one
// call to malloc_trim. Loaded with LD_PRELOAD, this library takes that call, reads the memory and
// the times of the process, passes the call on, and reads them again. It writes them, as JSON, to
// the file that LOAD_PROBE names. The clock is CLOCK_MONOTONIC, that of Python's time.monotonic.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <malloc.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>

static void write_state(FILE* out)
{
    struct timespec now;
    struct rusage usage;
    clock_gettime(CLOCK_MONOTONIC, &now);
    getrusage(RUSAGE_SELF, &usage);
    // Of every arena: what the program holds, and what the allocator keeps free.
    const struct mallinfo2 heap = mallinfo2();
    fprintf(out,
            "{\"clock\": %.6f, \"user\": %.6f, \"system\": %.6f, \"minor_faults\": %ld, "
            "\"heap_used_bytes\": %zu, \"heap_free_bytes\": %zu",
            now.tv_sec + now.tv_nsec / 1e9, usage.ru_utime.tv_sec + usage.ru_utime.tv_usec / 1e6,
            usage.ru_stime.tv_sec + usage.ru_stime.tv_usec / 1e6, usage.ru_minflt,
            heap.uordblks + heap.hblkhd, heap.fordblks);
    FILE* status = fopen("/proc/self/status", "r");
    char line[256];
    while (status && fgets(line, sizeof line, status))
    {
        char name[32];
        long kib;
        if (sscanf(line, "%31[A-Za-z]: %ld kB", name, &kib) == 2 &&
            (!strcmp(name, "VmRSS") || !strcmp(name, "RssAnon") || !strcmp(name, "VmHWM")))
            fprintf(out, ", \"%s_kib\": %ld", name, kib);
    }
    if (status)
        fclose(status);
    fputc('}', out);
}

int malloc_trim(size_t pad)
{
    int (*real)(size_t) = (int (*)(size_t))dlsym(RTLD_NEXT, "malloc_trim");
    const char* path = getenv("LOAD_PROBE");
    FILE* out = path ? fopen(path, "w") : NULL;
    if (!out)
        return real(pad);
    fputs("{\"loaded\": ", out);
    write_state(out);
    const int released = real(pad);
    fputs(", \"trimmed\": ", out);
    write_state(out);
    fputs("}\n", out);
    fclose(out);
    return released;
}
