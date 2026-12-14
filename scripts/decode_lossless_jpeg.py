import sys

def parse_jpeg(data):
    p = 2
    sof = None
    huffs = {}
    sos = None
    while p < len(data):
        if data[p] != 0xFF:
            raise ValueError(f'expected marker at {p}: {data[p]:02x}')
        while data[p] == 0xFF:
            p += 1
        marker = data[p]
        p += 1
        if marker in (0xD9, 0xDA):
            if marker == 0xD9:
                break
            L = int.from_bytes(data[p:p + 2], 'big')
            seg = data[p + 2:p + L]
            p += L
            n = seg[0]
            comps = []
            q = 1
            for _ in range(n):
                cid = seg[q]
                td = seg[q + 1] >> 4
                ta = seg[q + 1] & 15
                q += 2
                comps.append((cid, td, ta))
            ss, se, ahal = seg[q:q + 3]
            sos = (comps, ss, se, ahal)
            entropy = data[p:]
            eoi = entropy.rfind(b'\xff\xd9')
            if eoi >= 0:
                entropy = entropy[:eoi]
            clean = bytearray()
            i = 0
            while i < len(entropy):
                b = entropy[i]
                clean.append(b)
                i += 1
                if b == 0xFF and i < len(entropy):
                    if entropy[i] == 0x00:
                        i += 1
                    elif 0xD0 <= entropy[i] <= 0xD7:
                        raise ValueError('restart marker')
                    else:
                        raise ValueError(f'unexpected marker in entropy {entropy[i]:02x}')
            return sof, huffs, sos, bytes(clean)
        elif marker in (0xC3, 0xC4, 0xC0, 0xC1, 0xC2):
            L = int.from_bytes(data[p:p + 2], 'big')
            seg = data[p + 2:p + L]
            p += L
            if marker == 0xC3:
                prec = seg[0]
                h = int.from_bytes(seg[1:3], 'big')
                w = int.from_bytes(seg[3:5], 'big')
                n = seg[5]
                comps = []
                q = 6
                for _ in range(n):
                    cid = seg[q]
                    hv = seg[q + 1]
                    tq = seg[q + 2]
                    q += 3
                    comps.append((cid, hv >> 4, hv & 15, tq))
                sof = (prec, h, w, n, comps)
            elif marker == 0xC4:
                q = 0
                while q < len(seg):
                    tc_th = seg[q]
                    q += 1
                    counts = list(seg[q:q + 16])
                    q += 16
                    ns = sum(counts)
                    syms = list(seg[q:q + ns])
                    q += ns
                    tc, th = tc_th >> 4, tc_th & 15
                    code = 0
                    idx = 0
                    table = {}
                    for length, count in enumerate(counts, start=1):
                        for _ in range(count):
                            table[(length, code)] = syms[idx]
                            idx += 1
                            code += 1
                        code <<= 1
                    huffs[(tc, th)] = table
        else:
            if marker == 0xD8:
                continue
            if marker == 0x01 or 0xD0 <= marker <= 0xD7:
                continue
            L = int.from_bytes(data[p:p + 2], 'big')
            p += L
    raise ValueError('no SOS')

class BitReader:
    def __init__(self, b):
        self.b = b
        self.pos = 0
    def get(self, n):
        v = 0
        for _ in range(n):
            bi = self.pos >> 3
            if bi >= len(self.b):
                raise EOFError(f'bitstream eof pos={self.pos} len={len(self.b)}')
            bit = (self.b[bi] >> (7 - (self.pos & 7))) & 1
            self.pos += 1
            v = (v << 1) | bit
        return v

def decode_tile(data, interleave=False):
    sof, huffs, sos, entropy = parse_jpeg(data)
    prec, h, w, ncomp, comps = sof
    scancomps, ss, se, ahal = sos
    pt = ahal & 15
    br = BitReader(entropy)
    arr = [[[0] * w for _ in range(h)] for __ in range(ncomp)]
    code_maps = []
    for cid, td, ta in scancomps:
        code_maps.append((next(i for i, c in enumerate(comps) if c[0] == cid),
                          huffs[(0, td)]))
    for y in range(h):
        for x in range(w):
            for ci, ht in code_maps:
                code = 0
                sym = None
                for ln in range(1, 17):
                    code = (code << 1) | br.get(1)
                    sym = ht.get((ln, code))
                    if sym is not None:
                        break
                if sym is None:
                    raise ValueError(f'bad huffman yx={y},{x} comp={ci} pos={br.pos}')
                s = sym
                bits = br.get(s) if s else 0
                if s and bits < (1 << (s - 1)):
                    diff = bits - ((1 << s) - 1)
                else:
                    diff = bits
                plane = arr[ci]
                if y == 0 and x == 0:
                    pred = 1 << (prec - pt - 1)
                elif y == 0:
                    pred = plane[y][x - 1]
                elif x == 0:
                    pred = plane[y - 1][x]
                else:
                    ra = plane[y][x - 1]
                    rb = plane[y - 1][x]
                    rc = plane[y - 1][x - 1]
                    if ss == 1: pred = ra
                    elif ss == 2: pred = rb
                    elif ss == 3: pred = rc
                    elif ss == 4: pred = ra + rb - rc
                    elif ss == 5: pred = ra + ((rb - rc) >> 1)
                    elif ss == 6: pred = rb + ((ra - rc) >> 1)
                    elif ss == 7: pred = (ra + rb) >> 1
                    else: raise ValueError(f'bad predictor {ss}')
                val = (pred + diff) & ((1 << prec) - 1)
                if pt:
                    val <<= pt
                plane[y][x] = val
    return arr, (prec, h, w, ncomp, comps), (ss, se, ahal), br.pos

if __name__ == '__main__':
    data = open(sys.argv[1], 'rb').read()
    arr, meta, sos, pos = decode_tile(data)
    print('meta', meta, 'sos', sos, 'bits', pos, 'len bytes', len(data))
    import numpy as np
    for i, a in enumerate(arr):
        x = np.array(a, dtype=np.uint16)
        print(i, x.shape, x.min(), x.max(),
              np.percentile(x, [0, 1, 25, 50, 75, 99, 100]), x.mean())
    out = np.empty((meta[1], meta[2] * 2), np.uint16)
    out[:, 0::2] = np.array(arr[0], np.uint16)
    out[:, 1::2] = np.array(arr[1], np.uint16)
    print('interleaved', out.shape, out.min(), out.max(),
          np.percentile(out, [0, 1, 25, 50, 75, 99, 100]), out.mean())
