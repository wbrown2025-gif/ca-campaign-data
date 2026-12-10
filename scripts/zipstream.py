"""Inflate the first member of a zip read from stdin, writing it to stdout (handles zip64 and data descriptors)."""
import struct, sys, zlib
inp, out = sys.stdin.buffer, sys.stdout.buffer
h = inp.read(30)
assert h[:4] == b"PK\x03\x04", h[:4]
method = struct.unpack("<H", h[8:10])[0]
nl, el = struct.unpack("<HH", h[26:30])
inp.read(nl + el)
assert method == 8, method
d = zlib.decompressobj(-15)
while not d.eof:
    chunk = inp.read(1 << 20)
    if not chunk:
        break
    out.write(d.decompress(chunk))
out.write(d.flush())
out.flush()
if not d.eof:
    sys.exit('zipstream: input ended before the end of the compressed member')
