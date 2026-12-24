#include <cuda_runtime.h>
#include <cuda_fp16.h>
using U = unsigned;

template<int imm>
__device__ __forceinline__ U lut(U a, U b, U c) {
    U y;
    asm volatile("lop3.b32 %0, %1, %2, %3, %4;"
                 : "=r"(y) : "r"(a), "r"(b), "r"(c), "n"(imm));
    return y;
}

struct Bits { U hi, mid, lo; };

__device__ __forceinline__ Bits five(U a, U b, U c, U d) {
    U h = lut<0x17>(b,c,d);
    U t = lut<0x66>(b,c,d);
    U lo = lut<0x96>(a,b,t);
    return {lut<0x10>(a,h,lo), lut<0x63>(a,h,lo), lo};
}

__device__ __forceinline__ Bits adder(U a, U b, U c, U d) {
    U ab = a ^ b, cd = c ^ d, p = a & b, q = c & d;
    U carry = ab & cd;
    return {(p & q) | ((p ^ q) & carry), p ^ q ^ carry, ab ^ cd};
}

template<bool fast>
__global__ void count_planes(const U* x, U* y, int n) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    U a=x[i], b=x[i+n], c=x[i+2*n], d=x[i+3*n];
    Bits v = fast ? five(a,b,c,d) : adder(a,b,c,d);
    y[i]=v.hi;
    y[i+n]=v.mid;
    y[i+2*n]=v.lo;
}

template<class T>
__global__ void unpacked(const T* x, T* y, int n) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    y[i] = (x[i]+x[i+n]) + (x[i+2*n]+x[i+3*n]);
}

// One warp packs a feature across 32 consecutive examples.
__global__ void pack(const float* x, U* y) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    U word = __ballot_sync(0xffffffff, x[i] > 0.5f);
    if (!(threadIdx.x & 31)) y[i/32] = word;
}

__global__ void expand(const U* x, float* y) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    y[i] = (x[i/32] >> (i%32)) & 1;
}

template<int depth>
__global__ void hidden(const U* x, U* y, const int4* routes) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    int4 r = routes[i/32];
    int w = i%32;
    U a=x[32*r.x+w], b=x[32*r.y+w], c=x[32*r.z+w];
    if constexpr (depth == 1) {
        y[i] = lut<0xe8>(a,b,c);
    } else {
        U d=x[32*r.w+w];
        if constexpr (depth == 2) {
            y[i] = lut<0xb4>(lut<0x6a>(a,b,c),c,d);
        } else {
            // Two cofactors and a selector. Mode 4 repeats mode 2's function.
            U low = lut<depth == 3 ? 0xe8 : 0x88>(c,b,a);
            U high = lut<depth == 3 ? 0x7e : 0x78>(c,b,a);
            y[i] = lut<0xca>(d,high,low);
        }
    }
}

// A warp handles 32 images for one class. Each lane reads four votes.
// Transpose the three count planes in registers and sum 26 partial counts.
__global__ void scores(const U* x, int* y) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    int word = (i/32)%32, label = i/1024, lane = i%32;
    int j = ((label*26 + lane)%256)*128 + word;
    Bits v = five(x[j], x[j+32], x[j+64], x[j+96]);
    int sum = 0;
    #pragma unroll 1
    for (int k=0; k<26; ++k) {
        U a = __shfl_sync(0xffffffff,v.hi,k);
        U b = __shfl_sync(0xffffffff,v.mid,k);
        U c = __shfl_sync(0xffffffff,v.lo,k);
        sum += ((a>>lane)&1)*4 + ((b>>lane)&1)*2 + ((c>>lane)&1);
    }
    y[i] = sum;
}

// All benchmark lengths are exact multiples of the block size.
// Launches use PyTorch's current stream, including during graph capture.
extern "C" int launch(int mode, void* x, void* y, int4* routes, int n, cudaStream_t s) {
    int grid = n/256;
    switch (mode) {
    case 0: count_planes<true><<<grid,256,0,s>>>((U*)x,(U*)y,n); break;
    case 1: count_planes<false><<<grid,256,0,s>>>((U*)x,(U*)y,n); break;
    case 2: unpacked<unsigned char><<<grid,256,0,s>>>((unsigned char*)x,(unsigned char*)y,n); break;
    case 3: unpacked<half><<<grid,256,0,s>>>((half*)x,(half*)y,n); break;
    case 4: pack<<<grid,256,0,s>>>((float*)x,(U*)y); break;
    case 5: expand<<<grid,256,0,s>>>((U*)x,(float*)y); break;
    case 6: hidden<1><<<grid,256,0,s>>>((U*)x,(U*)y,routes); break;
    case 7: hidden<2><<<grid,256,0,s>>>((U*)x,(U*)y,routes); break;
    case 8: hidden<3><<<grid,256,0,s>>>((U*)x,(U*)y,routes); break;
    case 9: hidden<4><<<grid,256,0,s>>>((U*)x,(U*)y,routes); break;
    case 10: scores<<<grid,256,0,s>>>((U*)x,(int*)y); break;
    default: return 1;
    }
    return cudaGetLastError();
}

// Exhaustive test only. Each warp chooses literal instructions for one table.
__device__ __noinline__ U select_lut(U a, U b, U c, U imm) {
    switch (imm) {
#define CASE(i) case i: return lut<i>(a,b,c);
#define ROW(i) CASE(i) CASE(i+1) CASE(i+2) CASE(i+3) CASE(i+4) CASE(i+5) CASE(i+6) CASE(i+7)
#define GROUP(i) ROW(i) ROW(i+8) ROW(i+16) ROW(i+24)
        GROUP(0) GROUP(32) GROUP(64) GROUP(96)
        GROUP(128) GROUP(160) GROUP(192) GROUP(224)
    }
    return 0;
}

__global__ void tables(const uint4* x, const uint2* code, U* y, bool two) {
    int i = blockIdx.x*32 + threadIdx.x;
    uint2 ops = code[blockIdx.x];
    uint4 r = x[i];
    U t = select_lut(r.x,r.y,r.z,ops.x);
    if (two) y[i] = select_lut(t,r.z,r.w,ops.y);
    else y[i] = lut<0xca>(r.w,select_lut(r.x,r.y,r.z,ops.y),t);
}

extern "C" int exhaustive(uint4* x, uint2* ops, U* y, int two, int n, cudaStream_t s) {
    tables<<<n,32,0,s>>>(x,ops,y,two);
    return cudaGetLastError();
}
