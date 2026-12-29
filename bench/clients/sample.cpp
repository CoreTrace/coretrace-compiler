// SPDX-License-Identifier: Apache-2.0
// What the plugins read.
static int three = 3;
extern "C" int printf(const char*, ...);
inline int twice(int x)
{
    return x * 2;
}
int sum(int n, const int* __restrict a, int* __restrict b)
{
    int total = 0;
    for (int i = 0; i < n; ++i)
    {
        b[i] = a[i] * three;
        total += twice(b[i]);
    }
    return total;
}
double mean(int rows, int columns, const double* values)
{
    double total = 0;
    for (int i = 0; i < rows; ++i)
        for (int j = 0; j < columns; ++j)
            total += values[i * columns + j] * 0.5;
    return rows * columns ? total / (rows * columns) : 0;
}
void tell(int n)
{
    printf("%d %d\n", n, twice(n));
}
