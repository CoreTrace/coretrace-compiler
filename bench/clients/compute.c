/* SPDX-License-Identifier: Apache-2.0
 *
 * OpenCL by Mesa: its rusticl has Clang's library read the kernel, and LLVM compile it for the
 * processor. Prints the device and the results. No sin in the kernel: Mesa 25.2.8 crashes on it,
 * with Ubuntu's own LLVM as well. */
#define CL_TARGET_OPENCL_VERSION 120
#include <CL/cl.h>
#include <stdio.h>

static const char* source =
    "typedef struct { float4 v; int n; } Cell;\n"
    "float series(float x, int n) { float s = 0; for (int i = 1; i <= n; i++) s += sqrt(x * i) / i;"
    " return s; }\n"
    "kernel void work(global const float* in, global float* out, local float* some) {\n"
    "  size_t i = get_global_id(0), l = get_local_id(0);\n"
    "  Cell cell = { (float4)(in[i], 1, 2, 3), (int)(i % 7) + 1 };\n"
    "  some[l] = series(in[i], cell.n); barrier(CLK_LOCAL_MEM_FENCE);\n"
    "  out[i] = some[(l + 1) % get_local_size(0)] + dot(cell.v, cell.v.wzyx);\n"
    "}\n";

#define CHECK(what)                                                                                \
    if (error != CL_SUCCESS)                                                                       \
    {                                                                                              \
        printf("%s: error %d\n", what, error);                                                     \
        return 1;                                                                                  \
    }

int main(void)
{
    enum
    {
        COUNT = 64
    };
    cl_int error;
    cl_platform_id platform;
    cl_device_id device;
    char name[256] = "", log[4096] = "";
    float in[COUNT], out[COUNT];
    size_t global = COUNT, local = 8;
    for (int i = 0; i < COUNT; i++)
        in[i] = (float)i / 16;
    error = clGetPlatformIDs(1, &platform, NULL);
    CHECK("platform");
    error = clGetDeviceIDs(platform, CL_DEVICE_TYPE_ALL, 1, &device, NULL);
    CHECK("device");
    clGetDeviceInfo(device, CL_DEVICE_NAME, sizeof name, name, NULL);
    printf("%s\n", name);
    cl_context context = clCreateContext(NULL, 1, &device, NULL, NULL, &error);
    CHECK("context");
    cl_command_queue queue = clCreateCommandQueue(context, device, 0, &error);
    CHECK("queue");
    cl_program program = clCreateProgramWithSource(context, 1, &source, NULL, &error);
    CHECK("program");
    error = clBuildProgram(program, 1, &device, "-cl-std=CL1.2", NULL, NULL);
    clGetProgramBuildInfo(program, device, CL_PROGRAM_BUILD_LOG, sizeof log - 1, log, NULL);
    printf("%s", log);
    CHECK("build");
    cl_kernel kernel = clCreateKernel(program, "work", &error);
    CHECK("kernel");
    cl_mem from = clCreateBuffer(context, CL_MEM_COPY_HOST_PTR, sizeof in, in, &error);
    CHECK("from");
    cl_mem to = clCreateBuffer(context, CL_MEM_READ_WRITE, sizeof out, NULL, &error);
    CHECK("to");
    clSetKernelArg(kernel, 0, sizeof from, &from);
    clSetKernelArg(kernel, 1, sizeof to, &to);
    clSetKernelArg(kernel, 2, local * sizeof(float), NULL);
    error = clEnqueueNDRangeKernel(queue, kernel, 1, NULL, &global, &local, 0, NULL, NULL);
    CHECK("run");
    error = clEnqueueReadBuffer(queue, to, CL_TRUE, 0, sizeof out, out, 0, NULL, NULL);
    CHECK("read");
    for (int i = 0; i < COUNT; i++)
        printf("%a%c", out[i], i % 8 == 7 ? '\n' : ' ');
    return 0;
}
