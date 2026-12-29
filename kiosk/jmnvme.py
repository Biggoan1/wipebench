#!/usr/bin/env python3
"""jmnvme.py - NVMe admin commands through a JMicron USB bridge (JMS58x "sntjmicron" protocol), Linux SG_IO.

Linux twin of jmnvme.ps1. Protocol from smartmontools 7.5 scsinvme.cpp (sntjmicron_device::nvme_pass_through).
Run as root. Stdlib only.

  jmnvme.py /dev/sda info
  jmnvme.py /dev/sda sample
  jmnvme.py /dev/sda sanlog
  jmnvme.py /dev/sda sanitize --sanact 2 --expect-serial SN     (2 = block erase, 4 = crypto erase)
  jmnvme.py /dev/sda format   --ses 1    --expect-serial SN     (1 = user data erase, 2 = crypto erase)
  jmnvme.py /dev/sda junk                --expect-serial SN     (random data at the sample offsets)
"""
import argparse, ctypes, mmap, os, struct, sys, time
try:
    import fcntl
except ImportError:
    fcntl = None  # Windows host (JMicron SG_IO dock wipe runs on Linux Kiosk)

SG_IO = 0x2285
SG_DXFER_NONE, SG_DXFER_TO_DEV, SG_DXFER_FROM_DEV = -1, -2, -3
BLKGETSIZE64 = 0x80081272
BLKFLSBUF = 0x1261
SIG = 0x454D564E  # 'NVME' little endian
JMICRON_VID = "152d"
MB = 1 << 20


class SgIoHdr(ctypes.Structure):
    _fields_ = [
        ("interface_id", ctypes.c_int), ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte), ("mx_sb_len", ctypes.c_ubyte), ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint), ("dxferp", ctypes.c_void_p), ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p), ("timeout", ctypes.c_uint), ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int), ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte), ("masked_status", ctypes.c_ubyte), ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte), ("host_status", ctypes.c_ushort), ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int), ("duration", ctypes.c_uint), ("info", ctypes.c_uint),
    ]


def scsi(fd, cdb, direction, data, timeout_s, what):
    cdb_buf = ctypes.create_string_buffer(bytes(cdb), len(cdb))
    sense = ctypes.create_string_buffer(32)
    h = SgIoHdr()
    h.interface_id = ord("S")
    h.dxfer_direction = direction
    h.cmd_len = len(cdb)
    h.mx_sb_len = 32
    h.cmdp = ctypes.addressof(cdb_buf)
    h.sbp = ctypes.addressof(sense)
    h.timeout = timeout_s * 1000
    buf = None
    if data is not None and direction != SG_DXFER_NONE:
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        h.dxferp = ctypes.addressof(buf)
        h.dxfer_len = len(data)
    fcntl.ioctl(fd, SG_IO, h)
    if h.status or h.host_status or h.driver_status:
        raise IOError("%s: scsi status 0x%02x host 0x%x driver 0x%x sense %s" % (
            what, h.status, h.host_status, h.driver_status, sense.raw[:h.sb_len_wr].hex()))
    return buf.raw if buf is not None else b""


def cdb12(proto, length=0):
    c = bytearray(12)
    c[0] = 0xA1
    c[1] = 0x80 | proto
    c[3], c[4], c[5] = (length >> 16) & 0xFF, (length >> 8) & 0xFF, length & 0xFF
    return c


def admin(fd, opcode, nsid=0, cdw10=0, cdw11=0, data_in=0, data_out=None, timeout_s=30):
    """Returns (nvme_status, result_dw0, data). nvme_status 0 = success."""
    cmd = bytearray(512)
    struct.pack_into("<I", cmd, 0, SIG)
    struct.pack_into("<I", cmd, 8, opcode)
    struct.pack_into("<I", cmd, 12, nsid)
    struct.pack_into("<II", cmd, 48, cdw10, cdw11)
    scsi(fd, cdb12(0x0, 512), SG_DXFER_TO_DEV, cmd, 30, "nvm-cmd")
    data = b""
    phase2_err = None
    try:
        if data_in:
            data = scsi(fd, cdb12(0x2, data_in), SG_DXFER_FROM_DEV, bytes(data_in), timeout_s, "data-in")
        elif data_out:
            scsi(fd, cdb12(0x3, len(data_out)), SG_DXFER_TO_DEV, data_out, timeout_s, "data-out")
        else:
            try:
                scsi(fd, cdb12(0x1), SG_DXFER_NONE, None, timeout_s, "non-data")
            except IOError as e:
                # Seen 2026-12-14 on the Bi-MS02 (drive in the second M.2 slot): the bridge answers
                # ILLEGAL REQUEST / invalid field in CDB (sense 5/24) to EVERY non-data command, yet
                # runs the same command when it is given a dummy data-in phase. Re-arm and retry so.
                if " sense 700005" not in str(e):
                    raise
                scsi(fd, cdb12(0x0, 512), SG_DXFER_TO_DEV, cmd, 30, "nvm-cmd(retry)")
                scsi(fd, cdb12(0x2, 512), SG_DXFER_FROM_DEV, bytes(512), timeout_s, "non-data-as-data-in")
    except IOError as e:
        # The bridge answers CHECK CONDITION when the drive fails the NVMe command; the real
        # NVMe status is still available from the response phase, so go and fetch it.
        phase2_err = e
    rep = scsi(fd, cdb12(0xF, 512), SG_DXFER_FROM_DEV, bytes(512), 30, "response")
    if struct.unpack_from("<I", rep, 0)[0] != SIG:
        raise IOError("out of spec JMicron reply: " + rep[:32].hex())
    status = struct.unpack_from("<I", rep, 20)[0] >> 17
    if phase2_err and status == 0:
        raise phase2_err
    return status, struct.unpack_from("<I", rep, 8)[0], data


def identify(fd):
    st, _, d = admin(fd, 0x06, cdw10=1, data_in=4096)
    if st:
        raise IOError("identify controller failed, NVMe status 0x%x" % st)
    return {
        "serial": d[4:24].decode("ascii", "replace").strip(),
        "model": d[24:64].decode("ascii", "replace").strip(),
        "firmware": d[64:72].decode("ascii", "replace").strip(),
        "oacs": struct.unpack_from("<H", d, 256)[0],
        "sanicap": struct.unpack_from("<I", d, 328)[0],
        "fna": d[524],
    }


SAN_STATES = ["never sanitized", "completed OK", "IN PROGRESS", "FAILED", "completed OK (no dealloc)"]


def sanlog(fd):
    st, _, d = admin(fd, 0x02, nsid=0xFFFFFFFF, cdw10=0x81 | (127 << 16), data_in=512)
    if st:
        return {"error": "0x%x" % st}
    sprog, sstat, scdw10 = struct.unpack_from("<HHI", d, 0)
    s = sstat & 7
    return {"sprog_pct": round(sprog / 655.35, 1), "sstat": "0x%04x" % sstat,
            "state": SAN_STATES[s] if s < len(SAN_STATES) else "?", "scdw10": "0x%x" % scdw10}


def usb_ids(dev):
    """Walk sysfs up from the block device to the USB device; return (vid, pid) or (None, None)."""
    p = os.path.realpath("/sys/block/%s/device" % os.path.basename(os.path.realpath(dev)))
    while p and p != "/":
        v = os.path.join(p, "idVendor")
        if os.path.exists(v):
            return open(v).read().strip(), open(os.path.join(p, "idProduct")).read().strip()
        p = os.path.dirname(p)
    return None, None


def disk_size(fd):
    return struct.unpack("Q", fcntl.ioctl(fd, BLKGETSIZE64, b"\0" * 8))[0]


def offsets(size, n):
    return [0] + [((size - 2 * MB) * i // n // MB) * MB for i in range(1, n + 1)]


def sample(dev, n):
    fd = os.open(dev, os.O_RDONLY | os.O_DIRECT)
    try:
        try:
            fcntl.ioctl(fd, BLKFLSBUF)
        except OSError:
            pass
        buf = mmap.mmap(-1, MB)
        zero = bytes(MB)
        nz = err = cnt = 0
        for off in offsets(disk_size(fd), n):
            try:
                os.preadv(fd, [buf], off)
                cnt += 1
                if buf[:] != zero:
                    nz += 1
            except OSError:
                err += 1
        return {"samples_1mb": cnt, "nonzero": nz, "read_errors": err}
    finally:
        os.close(fd)


def junk(dev, n):
    fd = os.open(dev, os.O_WRONLY | os.O_DIRECT)
    try:
        buf = mmap.mmap(-1, MB)
        buf[:] = os.urandom(MB)
        offs = offsets(disk_size(fd), n)
        for off in offs:
            os.pwritev(fd, [buf], off)
        os.fsync(fd)
        return len(offs)
    finally:
        os.close(fd)


def show(d):
    for k, v in d.items():
        print("%-14s: %s" % (k, v))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dev")
    ap.add_argument("action", choices=["info", "sample", "sanlog", "sanitize", "format", "junk"])
    ap.add_argument("--sanact", type=int, default=2)
    ap.add_argument("--ses", type=int, default=1)
    ap.add_argument("--expect-serial", default="")
    ap.add_argument("--samples", type=int, default=64)
    a = ap.parse_args()

    vid, pid = usb_ids(a.dev)
    if a.action == "sample":
        show(sample(a.dev, a.samples))
        return
    fd = os.open(a.dev, os.O_RDWR)
    try:
        ident = identify(fd)
        destructive = a.action in ("sanitize", "format", "junk")
        if destructive:
            if vid != JMICRON_VID:
                sys.exit("refusing: %s is not behind a JMicron USB bridge (usb id %s:%s)" % (a.dev, vid, pid))
            if not a.expect_serial:
                sys.exit("refusing: --expect-serial is required for destructive actions")
            if ident["serial"] != a.expect_serial:
                sys.exit("refusing: serial mismatch, drive says %r" % ident["serial"])
        if a.action == "info":
            print("usb bridge    : %s:%s" % (vid, pid))
            show({"model": ident["model"], "serial": ident["serial"], "firmware": ident["firmware"],
                  "oacs": "0x%04x" % ident["oacs"], "format_nvm": bool(ident["oacs"] & 2),
                  "sanicap": "0x%08x" % ident["sanicap"],
                  "san_crypto": bool(ident["sanicap"] & 1), "san_block": bool(ident["sanicap"] & 2),
                  "san_overwrite": bool(ident["sanicap"] & 4),
                  "fna": "0x%02x" % ident["fna"], "format_crypto": bool(ident["fna"] & 4)})
            show(sanlog(fd))
        elif a.action == "sanlog":
            show(sanlog(fd))
        elif a.action == "sanitize":
            t0 = time.time()
            st, _, _ = admin(fd, 0x84, cdw10=a.sanact, timeout_s=60)
            print("SANITIZE sanact=%d -> NVMe status 0x%x after %.1f s" % (a.sanact, st, time.time() - t0))
            if st == 0:
                for _ in range(1800):
                    time.sleep(2)
                    l = sanlog(fd)
                    print("  t+%ds  %s  %s%%  sstat=%s" % (time.time() - t0, l.get("state"), l.get("sprog_pct"), l.get("sstat")))
                    if l.get("state") != "IN PROGRESS":
                        break
            sys.exit(0 if st == 0 else 2)
        elif a.action == "format":
            t0 = time.time()
            st, _, _ = admin(fd, 0x80, nsid=0xFFFFFFFF, cdw10=a.ses << 9, timeout_s=900)
            print("FORMAT NVM ses=%d -> NVMe status 0x%x after %.1f s" % (a.ses, st, time.time() - t0))
            sys.exit(0 if st == 0 else 2)
        elif a.action == "junk":
            os.close(fd)
            fd = -1
            print("wrote %d x 1 MB of random data" % junk(a.dev, a.samples))
    finally:
        if fd >= 0:
            os.close(fd)


if __name__ == "__main__":
    main()
