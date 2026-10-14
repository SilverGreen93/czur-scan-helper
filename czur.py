import time, usb1

VID, PID = 0x04fc, 0x1101
XU1  = 0x0100          # entity 1, interface 0
EP   = 0x82
PKT  = 3072
NPKT = 128
NTRANSFER = 8

# exact bytes from czur2.pcapng
PROBE  = bytes([0x00,0x00,0x01,0x06,0x15,0x16,0x05,0x00,
                0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,
                0x01,0x00,0x00,0x00,0x80,0x00,0x00,0x00,0x00,0x00])
COMMIT = bytes([0x00,0x00,0x01,0x06,0x15,0x16,0x05,0x00,
                0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,
                0x01,0x00,0x00,0x00,0x80,0x00,0x00,0x0c,0x00,0x00])
STILL  = bytes([0x01,0x01,0x00,
                0x00,0x00,0x80,0x00,
                0x00,0x0c,0x00,0x00])          # <-- fixed

ctx = usb1.USBContext()
h = ctx.openByVendorIDAndProductID(VID, PID)
h.setAutoDetachKernelDriver(True)
h.claimInterface(0)
h.claimInterface(1)

def xu_w(cs, data):
    h.controlWrite(0x21, 0x01, cs << 8, XU1, data, timeout=2000)
def xu_r(cs, n):
    return h.controlRead(0xa1, 0x81, cs << 8, XU1, n, timeout=2000)

print("model:", xu_r(0x1f, 5).decode(errors="replace"))

h.controlWrite(0x21, 0x01, 0x0100, 0x0001, PROBE,  timeout=2000)
h.controlWrite(0x21, 0x01, 0x0300, 0x0001, STILL,  timeout=2000)
h.controlWrite(0x21, 0x01, 0x0200, 0x0001, COMMIT, timeout=2000)
h.setInterfaceAltSetting(1, 1)

stats  = {"pkts": 0, "bytes": 0, "sti": 0}
frames = []
cur    = bytearray()
sti_cur = False

def on_transfer(t):
    global cur, sti_cur
    for status, buf in t.iterISO():
        if status != usb1.TRANSFER_COMPLETED or len(buf) < 2:
            continue
        hlen, flags = buf[0], buf[1]
        if hlen < 2 or hlen > len(buf):
            continue
        stats["pkts"] += 1
        stats["bytes"] += len(buf) - hlen
        if flags & 0x20:
            stats["sti"] += 1
            sti_cur = True
        cur += buf[hlen:]
        if flags & 0x02:                       # EOF
            if len(cur) > 5000:
                frames.append((sti_cur, bytes(cur)))
            cur = bytearray()
            sti_cur = False
    t.submit()

pool = []
for _ in range(NTRANSFER):
    t = h.getTransfer(iso_packets=NPKT)
    t.setIsochronous(EP, PKT * NPKT, callback=on_transfer)
    t.submit()
    pool.append(t)

def pump(seconds):
    end = time.time() + seconds
    while time.time() < end:
        ctx.handleEventsTimeout(0.05)

pump(1.5)
print("stream check: %d packets, %d bytes, %d frames"
      % (stats["pkts"], stats["bytes"], len(frames)))
if stats["bytes"] == 0:
    print("!! no video arriving — fix streaming before blaming the trigger")

xu_w(0x1e, bytes([0x7a, 0x10, 0xa8, 0xa7]))
xu_w(0x14, bytes([0x7a, 0x10, 0x9e, 0x01, 0xa7]))
xu_w(0x0f, bytes([0x7a, 0x30, 0xb9, 0xd0, 0x07, 0xa7]))
pump(0.5)

print("triggering...")
xu_w(0x0a, bytes([0x7a, 0x10, 0xa9, 0x00, 0xa7]))
pump(4.0)

print("after trigger: %d STI packets, %d frames total" % (stats["sti"], len(frames)))
for i, (is_sti, data) in enumerate(frames):
    if is_sti:
        fn = "still_%02d.jpg" % i
        open(fn, "wb").write(data)
        print("  wrote %s (%d bytes)" % (fn, len(data)))

for t in pool:
    try: t.cancel()
    except usb1.USBError: pass
pump(0.3)
h.setInterfaceAltSetting(1, 0)
h.releaseInterface(1); h.releaseInterface(0)
h.close(); ctx.close()
