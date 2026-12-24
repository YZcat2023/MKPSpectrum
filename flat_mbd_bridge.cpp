// Build with the same libslic3r source tree as the installed Orca.
#include "MkpMbd.cpp"
#include "MkpDotGrid.hpp"
using namespace Slic3r::mkp;
extern "C" __declspec(dllexport) int plate(const uint8_t *rgb,int w,int h,int blend,uint8_t *out) noexcept {
    if(!rgb || !out || w<=0 || w%2 || h<=0) return 0;
    try {
        auto dots=quantize_layer(w,h,blend,0,[&](int y,uint8_t *dst){
            std::memcpy(dst,rgb+size_t(y)*w*3,size_t(w)*3);
        },{});
        std::memcpy(out,dots.data(),dots.size());
        return 1;
    } catch(...) {return 0;}
}
extern "C" __declspec(dllexport) int swath_rows() noexcept { return MBD_STRIP_ROWS; }
extern "C" __declspec(dllexport) double swath_width_mm() noexcept { return swath_mm; }
extern "C" __declspec(dllexport) int feed_rows() noexcept { return stride_rows; }
extern "C" __declspec(dllexport) double feed_offset(int index, int last) noexcept {
    return feed_offset_mm(index, last);
}
extern "C" __declspec(dllexport) void split_rows(uint8_t *dots, int width, int left, int top,
                                                int above, int below) noexcept {
    for (int offset = 0; offset < overlap_rows; ++offset) {
        for (int row : {offset, stride_rows + offset}) {
            if (row < overlap_rows ? !above : !below) continue;
            auto *line = dots + size_t(row) * width;
            for (int x = 0; x < width; ++x)
                if (!owns_dot(left + x, top + row, row, above != 0, below != 0))
                    line[x] = MBD_WHITE_CLASS;
        }
    }
}
extern "C" __declspec(dllexport) int dx(int shear,int row) {
    return dot_shift(shear,row,MBD_STRIP_ROWS,0)/2;
}
extern "C" __declspec(dllexport) int encode(const uint8_t *src,int n,uint8_t *dst,int capacity) noexcept {
    if(!src || !dst || n<1 || capacity<1) return 0;
    try {
        std::vector<uint8_t> v(src,src+size_t(n)*MBD_STRIP_ROWS);
        auto data=pack_classes(v,n,MBD_STRIP_ROWS,2,134,0,{});
        if(data.size()>size_t(capacity)) return 0;
        std::memcpy(dst,data.data(),data.size());
        return int(data.size());
    } catch(...) {return 0;}
}
