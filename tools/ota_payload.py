#!/usr/bin/env python3
"""Read Google's A/B OTA packages (payload.bin, update_engine format v2) without AOSP tools.

    ota_payload.py list OTA.zip
    ota_payload.py extract OTA.zip OUTDIR [PARTITION ...]

list prints the package metadata (pre/post build) and every partition with its size and sha256.
extract writes NAME.img for a FULL package (every operation REPLACE/REPLACE_BZ/REPLACE_XZ/ZERO/DISCARD) and checks
each image against the sha256 the payload manifest records (the package signature itself is not verified). A delta package needs the source images
and AOSP ota_extractor (docs/OTA-TO-IMAGE.md); it is refused here.

Why: Google offers a gbrunch device its OTA (logcat tag system_update, e.g. a full package to 17068098 on
2026-12-06) before the matching recovery image is published. The OTA's partitions are Google's bytes; like a
recovery image they stay local and are never published.
"""
import bz2, hashlib, lzma, struct, sys, zipfile, pathlib

OPS = {0: 'REPLACE', 1: 'REPLACE_BZ', 2: 'MOVE', 3: 'BSDIFF', 4: 'SOURCE_COPY', 5: 'SOURCE_BSDIFF', 6: 'ZERO',
       7: 'DISCARD', 8: 'REPLACE_XZ', 9: 'PUFFDIFF', 10: 'BROTLI_BSDIFF', 11: 'ZUCCHINI', 12: 'LZ4DIFF_BSDIFF',
       13: 'LZ4DIFF_PUFFDIFF', 14: 'REPLACE_ZSTD'}


def varint(b, i):
    v = s = 0
    while True:
        c = b[i]; i += 1
        v |= (c & 0x7f) << s; s += 7
        if c < 0x80:
            return v, i


def fields(b):
    """Yield (field number, wire type, value) of one protobuf message (bytes for length-delimited)."""
    i = 0
    while i < len(b):
        k, i = varint(b, i)
        f, t = k >> 3, k & 7
        if t == 0:
            v, i = varint(b, i)
        elif t == 1:
            v = b[i:i + 8]; i += 8
        elif t == 2:
            n, i = varint(b, i); v = b[i:i + n]; i += n
        elif t == 5:
            v = b[i:i + 4]; i += 4
        else:
            raise ValueError('protobuf wire type %d' % t)
        yield f, t, v


def info(b):
    d = {}
    for f, t, v in fields(b):
        if f == 1: d['size'] = v
        elif f == 2: d['hash'] = v.hex()
    return d


def extents(b):
    d = {}
    for f, t, v in fields(b):
        if f == 1: d['start'] = v
        elif f == 2: d['blocks'] = v
    return (d.get('start', 0), d.get('blocks', 0))


def operation(b):
    op = {'type': 0, 'dst': [], 'src': []}
    for f, t, v in fields(b):
        if f == 1: op['type'] = v
        elif f == 2: op['offset'] = v
        elif f == 3: op['length'] = v
        elif f == 4: op['src'].append(extents(v))
        elif f == 6: op['dst'].append(extents(v))
        elif f == 8: op['sha256'] = v.hex()
    return op


def manifest(z):
    """Return (metadata dict, block_size, data_offset, partitions) of an OTA zip."""
    meta = dict(l.split('=', 1) for l in z.read('META-INF/com/android/metadata').decode().splitlines() if '=' in l)
    info_ = z.getinfo('payload.bin')
    if info_.compress_type != zipfile.ZIP_STORED:
        raise ValueError('payload.bin is compressed in the zip')
    with z.open('payload.bin') as p:
        head = p.read(24)
        magic, version, msize, ssize = struct.unpack('>4sQQI', head)
        if magic != b'CrAU' or version != 2:
            raise ValueError('not an update_engine v2 payload')
        m = p.read(msize)
    block = 4096
    parts = []
    for f, t, v in fields(m):
        if f == 3: block = v
        elif f == 13:
            part = {'ops': []}
            for g, u, w in fields(v):
                if g == 1: part['name'] = w.decode()
                elif g == 6: part['old'] = info(w)
                elif g == 7: part['new'] = info(w)
                elif g == 8: part['ops'].append(operation(w))
            parts.append(part)
    return meta, block, 24 + msize + ssize, parts


def payload_offset(path):
    """Byte offset of payload.bin's data inside the zip (it is stored)."""
    with open(path, 'rb') as f:
        z = zipfile.ZipFile(f)
        zi = z.getinfo('payload.bin')
        f.seek(zi.header_offset)
        h = f.read(30)
        n, e = struct.unpack_from('<HH', h, 26)
        return zi.header_offset + 30 + n + e


def cmd_list(path):
    with zipfile.ZipFile(path) as z:
        meta, block, data, parts = manifest(z)
    for k in ('ota-type', 'pre-device', 'pre-build', 'pre-build-incremental', 'post-build', 'post-build-incremental',
              'post-security-patch-level'):
        if k in meta:
            print('%s=%s' % (k, meta[k]))
    full = all(not p.get('old') for p in parts)
    print('payload: %s, block %d, %d partitions' % ('full' if full else 'delta', block, len(parts)))
    for p in parts:
        kinds = sorted({OPS.get(o['type'], str(o['type'])) for o in p['ops']})
        print('%-16s %12d bytes  sha256 %s  ops %s' % (p['name'], p['new']['size'], p['new']['hash'], ','.join(kinds)))
    return 0


def cmd_extract(path, out, names):
    out = pathlib.Path(out)
    out.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as z:
        meta, block, data, parts = manifest(z)
    base = payload_offset(path) + data
    want = [p for p in parts if not names or p['name'] in names]
    missing = set(names) - {p['name'] for p in parts}
    if missing:
        raise SystemExit('not in the payload: %s' % ', '.join(sorted(missing)))
    with open(path, 'rb') as src:
        for p in want:
            bad = [o for o in p['ops'] if o['type'] not in (0, 1, 6, 7, 8)]
            if bad or p.get('old'):
                raise SystemExit('%s: delta operations (%s); use AOSP ota_extractor with the source images'
                                 % (p['name'], OPS.get(bad[0]['type'], '?') if bad else 'old partition'))
            img = out / (p['name'] + '.img')
            tmp = img.with_suffix('.part')
            with open(tmp, 'wb') as f:
                f.truncate(p['new']['size'])
                for o in p['ops']:
                    if o['type'] in (6, 7):
                        continue  # ZERO/DISCARD: already zero (sparse)
                    src.seek(base + o['offset'])
                    blob = src.read(o['length'])
                    if 'sha256' in o and hashlib.sha256(blob).hexdigest() != o['sha256']:
                        raise SystemExit('%s: operation data hash mismatch' % p['name'])
                    if o['type'] == 1:
                        blob = bz2.decompress(blob)
                    elif o['type'] == 8:
                        blob = lzma.decompress(blob)
                    pos = 0
                    for start, n in o['dst']:
                        f.seek(start * block)
                        f.write(blob[pos:pos + n * block])
                        pos += n * block
            h = hashlib.sha256()
            with open(tmp, 'rb') as f:
                for b in iter(lambda: f.read(8 << 20), b''):
                    h.update(b)
            if h.hexdigest() != p['new']['hash']:
                raise SystemExit('%s: image sha256 %s differs from the manifest %s' % (p['name'], h.hexdigest(), p['new']['hash']))
            tmp.rename(img)
            print('%-16s %12d bytes  ok' % (p['name'], p['new']['size']), flush=True)
    return 0


def main(argv):
    if len(argv) >= 2 and argv[0] == 'list':
        return cmd_list(argv[1])
    if len(argv) >= 3 and argv[0] == 'extract':
        return cmd_extract(argv[1], argv[2], argv[3:])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
