"""Flat print: dither once in plate coordinates, then apportion whole dots."""
import numpy as np
from PIL import Image
from mbrush_tools import mbd_native as native
from mbrush_tools.mbd_native import mbd_pack

ROWS = 684


class DotPlate:
    def __init__(self, rgba, bed, head, step, density, shear, count):
        self.ppm = ROWS / head
        self.size = round(bed * self.ppm)
        self.tops = [round(i * step * self.ppm) for i in range(count)]
        self.shift = np.rint(np.linspace(shear * self.ppm / 2, 0, ROWS)).astype(int)
        self.white = int(np.flatnonzero((native.PALETTE == 255).all(axis=1))[0])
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
        self.dots, _ = native.classes(np.asarray(img), max(0,min(255,max(100-int(density),1))))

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
            rng = np.random.default_rng(y)
            entering = rng.random((span,width)) < ((np.arange(span)[:,None]+.5)/span)
            data[y-start:y-start+span][entering == (index == pair)] = self.white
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
        return mbd_pack.pack(native.PALETTE[block[::-1]].transpose(1,0,2),
                             dpi_step=2,invert=0,pad=134,branch_w=False)
