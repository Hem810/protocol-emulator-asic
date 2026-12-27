"""Generate the write-up's figures as SVG: `python3 docs/figures.py` writes them to docs/images/."""

import sys
from pathlib import Path

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "images"
OUT.mkdir(parents=True, exist_ok=True)

STYLE = """<style>
  svg { --surface:#fcfcfb; --ink:#0b0b0b; --ink2:#52514e; --ink3:#8a8984; --grid:#e4e3df;
        --line:#c9c8c2; --s1:#2a78d6; --s2:#eb6834; --s3:#1baf7a; --s4:#eda100; --box:#f3f2ef; }
  @media (prefers-color-scheme: dark) {
    svg { --surface:#1a1a19; --ink:#f0efec; --ink2:#c3c2b7; --ink3:#8f8e88; --grid:#33322f;
          --line:#4a4945; --s1:#3987e5; --s2:#d95926; --s3:#199e70; --s4:#c98500; --box:#252523; }
  }
  text { font-family: system-ui, -apple-system, "Segoe UI", Helvetica, Arial, sans-serif; fill: var(--ink); }
  .t2 { fill: var(--ink2); } .t3 { fill: var(--ink3); }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .title { font-size: 15px; font-weight: 600; }
  .lbl { font-size: 12px; } .sm { font-size: 11px; } .xs { font-size: 10px; }
  .grid { stroke: var(--grid); stroke-width: 1; }
  .axis { stroke: var(--line); stroke-width: 1; }
  .box { fill: var(--box); stroke: var(--line); stroke-width: 1; }
  .frame { fill: none; stroke: var(--line); stroke-width: 1; }
</style>"""


def svg(w, h, body, label):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" '
            f'role="img" aria-label="{label}">\n{STYLE}\n'
            f'<rect width="{w}" height="{h}" rx="8" fill="var(--surface)"/>\n{body}\n</svg>\n')


def column(x, base, top, width=22, r=4):
    """A column from the baseline up to `top`: rounded at the data end, square at the baseline."""
    h = base - top
    r = min(r, h)
    return (f'<path d="M{x},{base} V{top + r} Q{x},{top} {x + r},{top} H{x + width - r} '
            f'Q{x + width},{top} {x + width},{top + r} V{base} Z" fill="var(--s1)"/>')


# --- 1. Flow results: area and slack, two small charts with their own axes --------------------

RUNS = ["v1", "v2", "v3", "v3, held\nwrites", "v3 +\nUSB", "v4", "v4, hold\nmargin", "v4 +\nEth."]
AREA = [6.7, 11.1, 60.6, 59.4, 59.4, 63.8, 67.9, 70.9]
SLACK = [None, None, 2.1, 5.1, 4.7, 3.5, 2.7, 2.5]


def panel(x0, y0, w, h, title, values, ymax, step, unit, fmt):
    out = [f'<text x="{x0}" y="{y0}" class="lbl" font-weight="600">{title}</text>']
    top, base = y0 + 22, y0 + 22 + h
    left = x0 + 34
    for v in range(0, ymax + 1, step):
        y = base - v / ymax * h
        out.append(f'<line x1="{left}" x2="{x0 + w}" y1="{y:.1f}" y2="{y:.1f}" class="{"axis" if v == 0 else "grid"}"/>')
        out.append(f'<text x="{left - 6}" y="{y + 4:.1f}" class="xs t3" text-anchor="end">{v}{unit}</text>')
    slot = (x0 + w - left) / len(values)
    for i, (run, v) in enumerate(zip(RUNS, values)):
        cx = left + slot * (i + 0.5)
        if v is None:
            out.append(f'<text x="{cx:.1f}" y="{base - 19}" class="xs t3" text-anchor="middle">no</text>')
            out.append(f'<text x="{cx:.1f}" y="{base - 6}" class="xs t3" text-anchor="middle">data</text>')
        else:
            y = base - v / ymax * h
            out.append(column(cx - 11, base, y))
            out.append(f'<text x="{cx:.1f}" y="{y - 6:.1f}" class="sm" text-anchor="middle">{fmt(v)}</text>')
        for j, line in enumerate(run.split("\n")):
            out.append(f'<text x="{cx:.1f}" y="{base + 16 + 13 * j}" class="xs t2" text-anchor="middle">{line}</text>')
    return "\n".join(out)


body = [
    '<text x="24" y="32" class="title">Runs through the Tiny Tapeout flow (IHP CMOS5L, 8x4 tiles, 20 ns clock)</text>',
    panel(24, 64, 340, 170, "Area used", AREA, 80, 20, "%", lambda v: f"{v:.1f}%"),
    panel(396, 64, 340, 170, "Worst setup slack, slow corner", SLACK, 6, 1, " ns", lambda v: f"{v:.1f}"),
    '<text x="24" y="318" class="xs t3">The v1 and v2 runs recorded no slack figure. Every run passed precheck, with no setup or hold violations.</text>',
]
(OUT / "flow-results.svg").write_text(svg(760, 334, "\n".join(body),
    "Two column charts. Area used: v1 6.7%, v2 11.1%, v3 60.6%, v3 with held writes 59.4%, v3 with USB 59.4%, v4 63.8%, v4 with the hold margin 67.9%, v4 with Ethernet 70.9%. "
    "Worst setup slack: v3 2.1 ns, held writes 5.1 ns, v3 with USB 4.7 ns, v4 3.5 ns, v4 with the hold margin 2.7 ns, v4 with Ethernet 2.5 ns."))


# --- 2. USB receive: the watch window around each expected bit boundary ----------------------

X0, PX = 70, 5.2  # x of tick 0, pixels per tick
def tx(t):
    return X0 + t * PX

HI, LO = 92, 132  # D+ high and low
body = ['<text x="24" y="32" class="title">How usb_host.s receives a bit: one watch per expected boundary</text>',
        '<text x="24" y="52" class="sm t2">A bit is 32 ticks at 48 MHz. Each watch on D+ runs from 10 ticks before the boundary it expects to 10 after.</text>']
windows = [(32, 29, "change at d"), (61, None, "no change"), (93, 96, "change at d")]
for b, d, what in windows:
    x1, x2 = tx(b - 10), tx(b + 11)  # a watch of 21 ticks
    end = tx(d + 1) if d is not None else tx(b + 11)
    body.append(f'<rect x="{x1:.1f}" y="74" width="{x2 - x1:.1f}" height="74" fill="var(--s1)" fill-opacity="0.10"/>')
    body.append(f'<rect x="{x1:.1f}" y="74" width="{end - x1:.1f}" height="74" fill="var(--s1)" fill-opacity="0.16"/>')
    body.append(f'<line x1="{tx(b):.1f}" x2="{tx(b):.1f}" y1="70" y2="152" stroke="var(--ink3)" stroke-dasharray="3 3"/>')
    body.append(f'<text x="{tx(b):.1f}" y="166" class="xs t3" text-anchor="middle">b</text>')
# D+ waveform (NRZI: a change is a 0, no change a 1)
pts = [(-4, HI), (29, HI), (29, LO), (96, LO), (96, HI), (128, HI)]
d = "M" + " L".join(f"{tx(t):.1f},{y}" for t, y in pts)
body.append(f'<path d="{d}" fill="none" stroke="var(--ink)" stroke-width="2"/>')
body.append(f'<text x="{tx(-4) - 8:.1f}" y="{(HI + LO) / 2 + 4}" class="lbl" text-anchor="end">D+</text>')
for t in (29, 96):
    body.append(f'<circle cx="{tx(t):.1f}" cy="{(HI + LO) / 2}" r="4" fill="var(--s2)"/>')
# bit values and what decided them
notes = [
    (29, "0", ["the change, 3 ticks early,", "ends the watch: in timeout", "shifts in 0, and the next", "boundary is d + 32"]),
    (61, "1", ["nothing by b + 10: the", "watch gives up, and", "in timeout shifts in 1;", "timing carries on"]),
    (96, "0", ["a change 3 ticks late", "is still inside the", "window: 0, and timing", "restarts from it"]),
]
for t, bit, lines in notes:
    body.append(f'<text x="{tx(t):.1f}" y="190" class="lbl mono" text-anchor="middle" font-weight="600">{bit}</text>')
    for j, line in enumerate(lines):
        body.append(f'<text x="{tx(t):.1f}" y="{208 + 14 * j}" class="xs t2" text-anchor="middle">{line}</text>')
# legend
lx = 24
body.append(f'<rect x="{lx}" y="274" width="14" height="10" fill="var(--s1)" fill-opacity="0.26"/>')
body.append(f'<text x="{lx + 20}" y="283" class="xs t2">the watch, while it runs</text>')
body.append(f'<rect x="{lx + 160}" y="274" width="14" height="10" fill="var(--s1)" fill-opacity="0.10"/>')
body.append(f'<text x="{lx + 180}" y="283" class="xs t2">the rest of its window</text>')
body.append(f'<circle cx="{lx + 327}" cy="279" r="4" fill="var(--s2)"/>')
body.append(f'<text x="{lx + 337}" y="283" class="xs t2">a change it saw</text>')
body.append(f'<line x1="{lx + 448}" x2="{lx + 448}" y1="272" y2="286" stroke="var(--ink3)" stroke-dasharray="3 3"/>')
body.append(f'<text x="{lx + 456}" y="283" class="xs t2">b: where it expects a boundary</text>')
(OUT / "usb-receive.svg").write_text(svg(760, 302, "\n".join(body),
    "Timing diagram of D+ over three bits. A watch window spans 10 ticks either side of each expected boundary. "
    "A change 3 ticks early gives a 0 and restarts the timing; no change gives a 1; a change 3 ticks late gives a 0."))


# --- 3. The chip ---------------------------------------------------------------------------------

body = ['<text x="24" y="32" class="title">The chip: an SPI host interface and four engines sharing memory and pins</text>']
# host
body.append('<rect x="250" y="50" width="260" height="44" rx="6" class="box"/>')
body.append('<text x="380" y="69" class="lbl" text-anchor="middle" font-weight="600">pemu_host</text>')
body.append('<text x="380" y="85" class="xs t2" text-anchor="middle">SPI mode 0, or 4 bits wide → register accesses</text>')
body.append('<text x="530" y="69" class="xs t2">SPI from the host computer</text>')
body.append('<text x="530" y="83" class="xs t3 mono">ui[5..7], uo[7]</text>')
body.append('<text x="530" y="97" class="xs t3 mono">wide: ui[0..2], uo[3..6]</text>')
body.append('<line x1="380" x2="380" y1="94" y2="118" class="axis" stroke-width="1.5"/>')
# cluster frame
body.append('<rect x="24" y="118" width="712" height="330" rx="8" class="frame"/>')
body.append('<text x="40" y="138" class="sm t2" font-weight="600">pemu_cluster</text>')
body.append('<text x="380" y="138" class="xs t2" text-anchor="middle">chip registers: CTRL (run bits), BLOCKS (who owns each block), PROG_ADDR / PROG_DATA</text>')
# program memory blocks, owned as in an example layout
owners = [0, 0, 0, 0, 1, 1, 2, 3]
colors = ["var(--s1)", "var(--s2)", "var(--s3)", "var(--s4)"]
body.append('<text x="40" y="166" class="lbl" font-weight="600">Program memory</text>')
body.append('<text x="40" y="182" class="xs t2">8 blocks of 32 instructions, one read port each;</text>')
body.append('<text x="40" y="195" class="xs t2">each read only by the engine it belongs to</text>')
bx, bw = 300, 48
for i, o in enumerate(owners):
    x = bx + i * (bw + 4)
    body.append(f'<rect x="{x}" y="158" width="{bw}" height="34" rx="4" fill="{colors[o]}" fill-opacity="0.22" stroke="{colors[o]}"/>')
    body.append(f'<text x="{x + bw / 2}" y="173" class="xs" text-anchor="middle">block {i}</text>')
    body.append(f'<text x="{x + bw / 2}" y="186" class="xs t2" text-anchor="middle">engine {o}</text>')
body.append(f'<text x="{bx}" y="208" class="xs t3">an example layout: USB takes four blocks, CAN two engines with one block each… any split works</text>'
            .replace("USB takes four blocks, CAN two engines with one block each… any split works",
                     "a 4-block program, a 2-block one, two of 1 block"))
# engines
ex, ew = 40, 163
for e in range(4):
    x = ex + e * (ew + 10)
    body.append(f'<rect x="{x}" y="222" width="{ew}" height="132" rx="6" class="box"/>')
    body.append(f'<rect x="{x}" y="222" width="5" height="132" rx="2" fill="{colors[e]}"/>')
    body.append(f'<text x="{x + 14}" y="242" class="lbl" font-weight="600">engine {e}</text>')
    lines = ["X, Y: 8-bit scratch", "ISR, OSR: 8-bit shift", "CRC: 16 or 32 bits", "TX, RX FIFOs: 4 bytes",
             "4 flags", "clock divider, settings"]
    for j, line in enumerate(lines):
        body.append(f'<text x="{x + 14}" y="{262 + 15 * j}" class="xs t2">{line}</text>')
# pins
body.append('<rect x="40" y="366" width="163" height="62" rx="6" class="box"/>')
body.append('<text x="54" y="386" class="lbl" font-weight="600">Line decoder</text>')
body.append('<text x="54" y="403" class="xs t2">Manchester, on ui[3];</text>')
body.append('<text x="54" y="417" class="xs t2">read as ui[0..2] when on</text>')
body.append('<rect x="213" y="366" width="509" height="62" rx="6" class="box"/>')
body.append('<text x="227" y="386" class="lbl" font-weight="600">Pins</text>')
body.append('<text x="227" y="403" class="xs t2">outputs OR-ed, open-drain pulls AND-ed; every engine reads the pins as</text>')
body.append('<text x="227" y="417" class="xs t2">the chip drives them, so one sees another\'s output on the next clock</text>')
for x, a, b in [(150, "ui[0..7]", "in"), (380, "uo[0..6]", "out"), (610, "uio[0..7]", "in, out, open drain")]:
    body.append(f'<line x1="{x}" x2="{x}" y1="448" y2="470" class="axis" stroke-width="1.5"/>')
    body.append(f'<text x="{x}" y="486" class="sm mono" text-anchor="middle">{a}</text>')
    body.append(f'<text x="{x}" y="500" class="xs t2" text-anchor="middle">{b}</text>')
(OUT / "chip.svg").write_text(svg(760, 514, "\n".join(body),
    "Block diagram. pemu_host turns SPI into register accesses for pemu_cluster, which holds the chip registers, "
    "program memory of 8 blocks of 32 instructions, four engines, a Manchester line decoder, and the shared pins ui, uo and uio."))
# --- 4. The USB device: two engines and the pins between them ------------------------------------

body = ['<text x="24" y="32" class="title">The USB device: a receiver, and an engine that answers, joined by three pins</text>']
# the bus
body.append('<rect x="24" y="82" width="96" height="120" rx="6" class="box"/>')
body.append('<text x="72" y="104" class="lbl" text-anchor="middle" font-weight="600">USB bus</text>')
body.append('<text x="72" y="122" class="xs t2 mono" text-anchor="middle">D+ uio[0]</text>')
body.append('<text x="72" y="136" class="xs t2 mono" text-anchor="middle">D- uio[1]</text>')
body.append('<text x="72" y="160" class="xs t3" text-anchor="middle">the USB host</text>')
body.append('<text x="72" y="173" class="xs t3" text-anchor="middle">sends tokens</text>')
body.append('<text x="72" y="186" class="xs t3" text-anchor="middle">and data</text>')
# receiver
rx, ry, rw, rh = 170, 82, 200, 120
body.append(f'<rect x="{rx}" y="{ry}" width="{rw}" height="{rh}" rx="6" class="box"/>')
body.append(f'<rect x="{rx}" y="{ry}" width="5" height="{rh}" rx="2" fill="var(--s1)"/>')
body.append(f'<text x="{rx + 14}" y="{ry + 20}" class="lbl" font-weight="600">engine 0: usb_dev_rx.s</text>')
body.append(f'<text x="{rx + 14}" y="{ry + 34}" class="xs t3">64 instructions, 2 blocks</text>')
for j, line in enumerate(["a watch per bit: NRZI decoding", "drops the stuffed bits", "finds the EOP", "checks the CRC16"]):
    body.append(f'<text x="{rx + 14}" y="{ry + 56 + 15 * j}" class="xs t2">{line}</text>')
# answerer
dx, dy, dw, dh = 530, 82, 206, 120
body.append(f'<rect x="{dx}" y="{dy}" width="{dw}" height="{dh}" rx="6" class="box"/>')
body.append(f'<rect x="{dx}" y="{dy}" width="5" height="{dh}" rx="2" fill="var(--s2)"/>')
body.append(f'<text x="{dx + 14}" y="{dy + 20}" class="lbl" font-weight="600">engine 1: usb_dev.s</text>')
body.append(f'<text x="{dx + 14}" y="{dy + 34}" class="xs t3">185 instructions, 6 blocks</text>')
for j, line in enumerate(["follows the bits: PID, address,", "endpoint, CRC5 (its CRC unit)", "answers 3 bit times after the EOP:",
                          "ACK, NAK, or the armed packet"]):
    body.append(f'<text x="{dx + 14}" y="{dy + 56 + 15 * j}" class="xs t2">{line}</text>')
# bus to receiver, answerer to bus
body.append(f'<line x1="120" x2="{rx}" y1="116" y2="116" class="axis" stroke-width="1.5"/>')
body.append(f'<path d="M{rx - 7},112 L{rx},116 L{rx - 7},120" fill="none" stroke="var(--line)" stroke-width="1.5"/>')
body.append(f'<path d="M{dx + dw / 2},{dy} V64 H72 V82" fill="none" stroke="var(--s2)" stroke-width="1.5"/>')
body.append(f'<path d="M68,75 L72,82 L76,75" fill="none" stroke="var(--s2)" stroke-width="1.5"/>')
body.append(f'<text x="300" y="58" class="xs t2">engine 1 drives D+ and D- only while it answers</text>')
# the pins between them
pins = [("PKT", "uio[2]", "high from the SYNC's end to the EOP's; engine 1 raises it while it sends"),
        ("STB", "uio[3]", "changes once a bit is there"),
        ("DBIT", "uio[4]", "the bit; as PKT falls, whether the CRC16 was good")]
for j, (name, pin, what) in enumerate(pins):
    y = ry + 30 + 30 * j
    body.append(f'<line x1="{rx + rw}" x2="{dx}" y1="{y}" y2="{y}" class="axis" stroke-width="1.5"/>')
    body.append(f'<path d="M{dx - 7},{y - 4} L{dx},{y} L{dx - 7},{y + 4}" fill="none" stroke="var(--line)" stroke-width="1.5"/>')
    body.append(f'<text x="{rx + rw + 10}" y="{y - 5}" class="xs mono" font-weight="600">{name}</text>')
    body.append(f'<text x="{dx - 10}" y="{y - 5}" class="xs t3 mono" text-anchor="end">{pin}</text>')
body.append(f'<text x="{(rx + rw + dx) / 2}" y="{ry + rh + 2}" class="xs t3" text-anchor="middle">a bit, a strobe, a packet</text>')
body.append(f'<path d="M{dx + dw - 30},{dy + dh} v14 h-40 v-14" fill="none" stroke="var(--s2)" stroke-width="1.5"/>')
body.append(f'<text x="{dx + dw}" y="{dy + dh + 28}" class="xs t2" text-anchor="end"><tspan class="mono" font-weight="600">EXPECT</tspan> uio[5], its side pin:</text>')
body.append(f'<text x="{dx + dw}" y="{dy + dh + 41}" class="xs t2" text-anchor="end">a SETUP or OUT came for it</text>')
# the host
hy = 282
body.append(f'<rect x="170" y="{hy}" width="566" height="40" rx="6" class="box"/>')
body.append(f'<text x="186" y="{hy + 25}" class="lbl" font-weight="600">the chip\'s host, sw/pemu/usb_dev.py</text>')
body.append(f'<line x1="{rx + 60}" x2="{rx + 60}" y1="{ry + rh}" y2="{hy}" class="axis" stroke-width="1.5"/>')
body.append(f'<text x="{rx + 68}" y="{ry + rh + 32}" class="xs t2">↓ RX FIFO: each packet\'s</text>')
body.append(f'<text x="{rx + 68}" y="{ry + rh + 45}" class="xs t2">bytes, PID first</text>')
body.append(f'<line x1="{dx + 30}" x2="{dx + 30}" y1="{dy + dh}" y2="{hy}" class="axis" stroke-width="1.5"/>')
body.append(f'<text x="{dx + 22}" y="{dy + dh + 32}" class="xs t2" text-anchor="end">one event per packet ↓</text>')
body.append(f'<text x="{dx + 22}" y="{dy + dh + 45}" class="xs t2" text-anchor="end">armed packets ↑</text>')
# a timeline of one IN
ty = 362
body.append(f'<text x="24" y="{ty}" class="lbl" font-weight="600">One IN answered with data</text>')
T0, PB = 120, 8.4  # x of bit 0, pixels per bit
def bx_(b):
    return T0 + b * PB
segs = [(0, 24, "IN token: SYNC, PID, address, CRC5", "var(--s1)", 0.18),
        (24, 27, "EOP", "var(--ink3)", 0.25),
        (30, 73, "DATA1: SYNC, PID, report, CRC16 … (the armed bits)", "var(--s2)", 0.22)]
for a, b, label, colour, op in segs:
    body.append(f'<rect x="{bx_(a):.1f}" y="{ty + 14}" width="{bx_(b) - bx_(a):.1f}" height="22" rx="3" fill="{colour}" fill-opacity="{op}"/>')
    if b - a > 5:
        body.append(f'<text x="{(bx_(a) + bx_(b)) / 2:.1f}" y="{ty + 29}" class="xs" text-anchor="middle">{label}</text>')
body.append(f'<text x="{T0 - 8}" y="{ty + 29}" class="xs t2" text-anchor="end">bus</text>')
# PKT
def wave(y, pts):
    return '<path d="M' + " L".join(f"{bx_(t):.1f},{y + (0 if v else 14)}" for t, v in pts) + '" fill="none" stroke="var(--ink)" stroke-width="1.5"/>'
body.append(f'<text x="{T0 - 8}" y="{ty + 62}" class="xs t2 mono" text-anchor="end">PKT</text>')
body.append(wave(ty + 50, [(-1, 0), (8, 0), (8, 1), (27, 1), (27, 0), (29.5, 0), (29.5, 1), (73, 1)]))
body.append(f'<text x="{bx_(17):.1f}" y="{ty + 80}" class="xs t3" text-anchor="middle">raised by engine 0</text>')
body.append(f'<text x="{bx_(51):.1f}" y="{ty + 80}" class="xs t3" text-anchor="middle">raised by engine 1: engine 0 leaves the bus alone</text>')
# the gap
body.append(f'<path d="M{bx_(27):.1f},{ty + 8} V{ty + 2} H{bx_(30):.1f} V{ty + 8}" fill="none" stroke="var(--s3)" stroke-width="1.5"/>')
body.append(f'<text x="{bx_(30) + 8:.1f}" y="{ty + 4}" class="xs" fill="var(--s3)">3 bit times after the EOP (2 to 6.5 allowed)</text>')
body.append(f'<text x="24" y="{ty + 104}" class="xs t3">A bit is 32 ticks at 48 MHz. Engine 1 decides at the token\'s last bit; the host armed the packet before the IN came.</text>')
(OUT / "usb-device.svg").write_text(svg(760, ty + 118, "\n".join(body),
    "Block diagram and timeline. Engine 0 runs usb_dev_rx.s: it decodes the USB bus and checks the CRC16, giving the host "
    "each packet's bytes. It passes each bit to engine 1, running usb_dev.s, on three pins: PKT, STB and DBIT. Engine 1 checks the "
    "PID, address, endpoint and CRC5, keeps a bit of state on its side pin EXPECT, and answers on D+ and D- three bit times "
    "after the EOP with an ACK, a NAK or a packet the host armed. The timeline shows an IN token, its EOP, a 3 bit time gap and the "
    "DATA1 answer; PKT is raised by engine 0 during the token and by engine 1 while it answers."))
print("written to", OUT)
