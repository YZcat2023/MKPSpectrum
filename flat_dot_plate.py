"""Flat print: dither once in plate coordinates, then apportion whole dots."""
import numpy as np
from PIL import Image
import ctypes as ct
from pathlib import Path
import math

_core = ct.CDLL(str(Path(__file__).with_name("flat_mbd_v1.dll")))
_ptr = ct.c_void_p
_int = ct.c_int
_core.plate.argtypes = [_ptr, _int, _int, _int, _ptr]
_core.split_rows.argtypes = [_ptr] + [_int]*5
_core.split_rows.restype = None
_core.encode.argtypes = [_ptr, _int, _ptr, _int]
_core.dx.argtypes = [_int, _int]
ROWS = 684


class DotPlate:
    def __init__(self, rgba, bed, head, step, density, shear, count):
        self.ppm = ROWS / head
        self.size = round(bed * self.ppm)
        self.tops = [round(i * step * self.ppm) for i in range(count)]
        px = int(math.copysign(math.floor(abs(shear*self.ppm)+0.5), shear))
        self.shift = np.array([_core.dx(px, row) for row in range(ROWS)])
        self.white = 7
        # Crop blank margins before upsampling. Keep a common even X origin.
        src = Image.fromarray(rgba, 'RGBA')
        paper = Image.new('RGB', src.size, 'white')
        paper.paste(src, mask=src.getchannel('A'))
        arr = np.asarray(paper)
        mask = (arr.min(axis=2) < 255)
        ys = np.flatnonzero(mask.any(axis=1))
        xs = np.flatnonzero(mask.any(axis=0))
        self.dots = np.empty((0, 0), dtype=np.uint8)
        self.left = self.top = 0
        if not len(xs):
            return
        scale = self.size / src.width
        left = max(0, int(xs[0] * scale) - 8) // 2 * 2
        right = min(self.size, int((xs[-1]+1) * scale) + 10) // 2 * 2
        self.left = left // 2
        self.top = max(0, int(ys[0] * scale) - 8)
        end = min(self.size, int((ys[-1]+1) * scale) + 10)
        box = (left/scale, self.top/scale, min(src.width,right/scale), min(src.height,end/scale))
        img = paper.resize((right-left, end-self.top), Image.Resampling.LANCZOS, box=box)
        rgb = np.ascontiguousarray(img, dtype=np.uint8)
        self.dots = np.empty((img.height, img.width//2), dtype=np.uint8)
        blend = max(0, min(99, math.floor(100-float(density)+0.5)))
        if not _core.plate(rgb.ctypes.data, img.width, img.height, blend, self.dots.ctypes.data):
            raise RuntimeError("Orca layer quantization failed")

    def band(self, index):
        start = self.tops[index]
        width = self.dots.shape[1]
        data = np.full((ROWS,width), self.white, np.uint8)
        lo = max(start,self.top)
        hi = min(start+ROWS,self.top+len(self.dots))
        if hi <= lo:
            return None
        data[lo-start:hi-start] = self.dots[lo-self.top:hi-self.top]
        for pair in (index-1,index):
            if pair < 0 or pair+1 >= len(self.tops):
                continue
            y = self.tops[pair+1]
            span = self.tops[pair]+ROWS-y
            if span <= 0:
                continue
            # Both neighbours regenerate the same decision for each global dot.
            view = data[y-start:y-start+span]
            _core.split_rows(view.ctypes.data, width, self.left, self.size-y-span,
                             span, int(index == pair))
        return data

    def blocks(self, index, lead, gap=4.0):
        data = self.band(index)
        if data is None:
            return
        # Shear is a translation in physical dot columns, after ownership.
        margin = int(np.max(np.abs(self.shift)))
        shifted = np.full((ROWS,data.shape[1]+2*margin), self.white, np.uint8)
        for y,dx in enumerate(self.shift):
            shifted[y,margin+dx:margin+dx+data.shape[1]] = data[y]
        origin = self.left-margin
        cols = np.flatnonzero((shifted != self.white).any(axis=0))
        if not len(cols):
            return
        if origin+cols[0] < 0 or origin+cols[-1] >= (self.size+1)//2:
            raise ValueError('Shear exceeds flat bed bounds')
        for run in np.split(cols,np.flatnonzero(np.diff(cols)-1 >= gap*self.ppm/2)+1):
            a,b = int(run[0]),int(run[-1])+1
            x = origin+a
            pad = min(x,round(lead*self.ppm/2))
            block = np.pad(shifted[:,a:b],((0,0),(pad,0)),constant_values=self.white)
            yield 2*x/self.ppm,2*(b-a)/self.ppm,block

    @staticmethod
    def encode(block):
        data = np.ascontiguousarray(block, dtype=np.uint8)
        if data.ndim != 2 or data.shape[0] != ROWS or not data.shape[1]:
            raise ValueError("Invalid head block")
        out = ct.create_string_buffer(16 + (data.shape[1]+67)*272)
        n = _core.encode(data.ctypes.data, data.shape[1], out, len(out))
        if not n:
            raise RuntimeError("Orca MBD packing failed")
        return out.raw[:n]
