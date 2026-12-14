import tifffile, numpy as np, os, sys, time
from pathlib import Path
from decode_lossless_jpeg import decode_tile

def decode_dng(path, outpath=None):
    with tifffile.TiffFile(path) as tf:
        rawp = tf.pages[0].pages[0]
        height, width = rawp.shape
        tw, th = rawp.tilewidth, rawp.tilelength
        seg_rows, seg_cols = rawp.chunked
        offs, counts = rawp.dataoffsets, rawp.databytecounts
        print('DNG', os.path.basename(path), 'raw shape', rawp.shape,
              'tile', tw, th, 'grid', seg_rows, seg_cols, 'n', len(offs))
    raw = np.empty((height, width), np.uint16)
    t0 = time.time()
    for i, (off, cnt) in enumerate(zip(offs, counts)):
        with open(path, 'rb') as f:
            f.seek(off)
            b = f.read(cnt)
        planes, meta, sos, bits = decode_tile(b)
        a = np.empty((meta[1], meta[2] * 2), np.uint16)
        a[:, 0::2] = np.asarray(planes[0], np.uint16)
        a[:, 1::2] = np.asarray(planes[1], np.uint16)
        ty, tx = i // seg_cols, i % seg_cols
        y, x = ty * th, tx * tw
        raw[y:y + th, x:x + tw] = a[:th, :tw]
        if i % 16 == 0:
            print('tile', i, 'range', int(a.min()), int(a.max()),
                  'elapsed', round(time.time() - t0, 1))
    print('full raw range', int(raw.min()), int(raw.max()),
          'percentiles', np.percentile(raw, [0, 1, 5, 25, 50, 75, 95, 99, 100]),
          'mean', raw.mean())
    if outpath:
        np.save(outpath, raw)
    return raw

if __name__ == '__main__':
    for f in sys.argv[1:]:
        base = os.path.splitext(f)[0]
        decode_dng(f, base + '_raw_mosaic.npy')
