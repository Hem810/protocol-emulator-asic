"""Host side of a low-speed USB device on two engines: usb_dev_rx.s and usb_dev.s.

usb_dev_rx.s, the receiver, passes on every packet the USB host sends: the
PID, then the bytes after it. usb_dev.s gives one event byte per packet, and
answers the USB host on its own when it has to answer within 6.5 bit times:
it ACKs a SETUP's or an OUT's data if its CRC16 is good, and answers an IN to
the device with the packet armed here, or a NAK. This module does the rest:
which packet to arm next, the requests on endpoint 0, the reports on the
interrupt endpoint 1, data toggles, and noticing when the USB host did not take
a packet, so that it goes again.

`UsbFunction.take(rx, events, flags)` takes the bytes read from the two
engines' RX FIFOs and the receiver's flags, and returns what to do:

    ("arm", bytes)      write these bytes to usb_dev.s's TX FIFO, as room
                        appears; usb_dev.s sends them as they come, so keep up
    ("restart", byte)   halt both engines, empty their FIFOs (anything in them is
                        dropped), start them together, and write the byte to
                        usb_dev.s: the device address, shifted left once

Start with `UsbFunction.start()`. Read the receiver's FIFO before usb_dev.s's,
so that a packet's bytes are there by the time its event is.
"""

from . import usb

EVENT_NOT_OURS, EVENT_SETUP_OUT, EVENT_NAKED, EVENT_SERVED = range(4)
FLAG_RESET, FLAG_STUFFING = 0b0010, 0b0100  # the receiver's flags
DESC_HID_REPORT = 0x22
SET_IDLE = 0x0A
PIDS = {pid: name for name, pid in [("OUT", usb.OUT), ("IN", usb.IN), ("SOF", usb.SOF), ("SETUP", usb.SETUP),
                                     ("DATA0", usb.DATA0), ("DATA1", usb.DATA1), ("ACK", usb.ACK),
                                     ("NAK", usb.NAK), ("STALL", usb.STALL)]}


def wire_bits(packet: bytes) -> list[int]:
    """The SYNC and the packet's bits, LSB first, with a 0 stuffed after every six 1s."""
    bits, ones = [], 0
    for bit in [0] * 7 + [1] + [(byte >> i) & 1 for byte in packet for i in range(8)]:
        bits.append(bit)
        ones = ones + 1 if bit else 0
        if ones == 6:
            bits.append(0)
            ones = 0
    return bits


def arm(endpoint: int, packet: bytes) -> bytes:
    """What usb_dev.s takes to send `packet` on the next IN to `endpoint`: a
    header, the bits seven to a byte with a 1 above the last, and a 0 byte."""
    if endpoint not in (0, 1):
        raise ValueError("the device has endpoints 0 and 1")
    bits = wire_bits(packet)
    groups = bytes(sum(bit << i for i, bit in enumerate(chunk)) | (1 << len(chunk))
                   for chunk in (bits[n:n + 7] for n in range(0, len(bits), 7)))
    return bytes([endpoint]) + groups + b"\x00"


def handshake(pid: int) -> bytes:
    return bytes([usb.pid_byte(pid)])


class UsbFunction:
    """A low-speed device: control endpoint 0 and an interrupt IN endpoint 1.

    `descriptors` maps (type, index) to bytes: the device descriptor (1, 0),
    the configuration descriptor with everything after it (2, 0), and for a
    HID device its report descriptor (0x22, 0). Endpoint 0 answers
    GET_DESCRIPTOR, SET_ADDRESS, SET_CONFIGURATION and SET_IDLE, and stalls
    anything else. Reports queued in `reports` go out on endpoint 1 once the
    device is configured.

    One packet is armed at a time. A report armed on endpoint 1 waits for the
    USB host's next poll there, and endpoint 0 gets NAKs until then.
    """

    def __init__(self, descriptors: dict, reports=()):
        self.descriptors = dict(descriptors)
        self.reports = list(reports)
        self.address = 0
        self.configuration = 0
        self.log: list[str] = []
        self._rx = bytearray()
        self._events = bytearray()
        self._fresh = True  # nothing on the bus since the last restart for a reset
        self._idle()

    def _idle(self) -> None:
        self._ctl = None  # the control transfer under way
        self._armed = None  # (endpoint, packet) armed on the chip
        self._served = None  # what the chip just sent, until the next packet says whether it arrived
        self._token = None  # "SETUP" or "OUT" for this device, until the packet after it
        self._toggle1 = usb.DATA0

    def start(self) -> list:
        return [("restart", 0)]

    def _restart(self, actions: list, address: int) -> None:
        self.address = address
        self._rx.clear()
        self._events.clear()
        self._armed = self._served = self._token = None
        actions.append(("restart", address << 1))

    # --- packets -------------------------------------------------------------

    def take(self, rx: bytes, events: bytes, flags: int = 0) -> list:
        self._rx += rx
        self._events += events
        actions: list = []
        while self._events:
            event = self._events[0]
            size = 3 if event < 32 else 1 + (127 - event) // 8
            if len(self._rx) < size:
                break
            packet = bytes(self._rx[:size])
            del self._rx[:size]
            del self._events[0]
            self._packet(event, packet, actions)
        if flags & FLAG_STUFFING:
            self.log.append("bit-stuffing error")
        if flags & FLAG_RESET and not self._fresh:
            # (A reset still going on after the restart for it raises the flag again.)
            self.log.append("reset")
            self.configuration = 0
            self._idle()
            self._restart(actions, 0)
            self._fresh = True
        if not any(kind == "restart" for kind, _ in actions):
            self._arm_next(actions)
        return actions

    def _packet(self, event: int, packet: bytes, actions: list) -> None:
        self._fresh = False
        pid = packet[0] & 0xF
        name = PIDS.get(pid) if packet[0] == usb.pid_byte(pid) else None
        if self._served is not None and name != "ACK":
            self.log.append("not taken")  # the USB host will ask again: send it again
            self._served = None
        token, self._token = self._token, None
        if event < 32:
            if event == EVENT_SETUP_OUT:
                self._token = name
            elif event == EVENT_SERVED:
                self._served, self._armed = self._armed, None
            elif event == EVENT_NAKED:
                self.log.append(f"NAK on endpoint {packet[1] >> 7}")
            return
        if name == "ACK" and self._served is not None:
            self._delivered(actions)
        elif name in ("DATA0", "DATA1") and token is not None and len(packet) >= 3:
            payload = packet[1:-2]
            if usb.crc16(payload).to_bytes(2, "little") == packet[-2:]:  # so the chip ACKed it
                if token == "SETUP":
                    self._setup(payload, actions)
                else:
                    self._out(name, payload)

    def _delivered(self, actions: list) -> None:
        endpoint, packet = self._served
        self._served = None
        if endpoint == 1:
            self.log.append(f"report {self.reports.pop(0).hex()}")
            self._toggle1 ^= usb.DATA0 ^ usb.DATA1
            return
        ctl = self._ctl
        if ctl is None or ctl["stage"] == "stall":
            return
        if ctl["stage"] == "status in":
            self.log.append(f"done: {ctl['request']}")
            self._ctl = None
            if ctl.get("address") is not None:
                self._restart(actions, ctl["address"])
            if ctl.get("configuration") is not None:
                self.configuration = ctl["configuration"]
            return
        chunk = len(packet) - 3  # the PID and the CRC
        ctl["sent"] += chunk
        ctl["toggle"] ^= usb.DATA0 ^ usb.DATA1
        if chunk < usb.MAX_PACKET or ctl["sent"] >= len(ctl["data"]):
            ctl["stage"] = "status out"

    # --- endpoint 0 ----------------------------------------------------------

    def _setup(self, request: bytes, actions: list) -> None:
        if self._armed is not None and self._armed[0] == 0:
            # A packet from a transfer the USB host gave up on: the only way to take it back.
            self.log.append("dropped a stale packet")
            self._restart(actions, self.address)
        kind, code = request[0], request[1]
        value = int.from_bytes(request[2:4], "little")
        length = int.from_bytes(request[6:8], "little")
        ctl = {"stage": "status in", "request": f"{kind:02x} {code:02x}"}
        if code == usb.GET_DESCRIPTOR and kind in (0x80, 0x81) and (value >> 8, value & 0xFF) in self.descriptors:
            data = self.descriptors[(value >> 8, value & 0xFF)][:length]
            ctl.update(stage="in", data=data, sent=0, toggle=usb.DATA1, request="GET_DESCRIPTOR")
        elif (kind, code) == (0x00, usb.SET_ADDRESS):
            ctl.update(address=value & 0x7F, request="SET_ADDRESS")
        elif (kind, code) == (0x00, usb.SET_CONFIGURATION):
            ctl.update(configuration=value & 0xFF, request="SET_CONFIGURATION")
        elif (kind, code) == (0x21, SET_IDLE):
            ctl.update(request="SET_IDLE")
        else:
            ctl.update(stage="stall")
            self.log.append(f"stall {request.hex()}")
        self._ctl = ctl

    def _out(self, pid: str, payload: bytes) -> None:
        ctl = self._ctl
        if ctl is not None and ctl["stage"] == "status out" and pid == "DATA1" and not payload:
            self.log.append(f"done: {ctl['request']}")
            self._ctl = None

    # --- arming --------------------------------------------------------------

    def _arm_next(self, actions: list) -> None:
        if self._armed is not None or self._served is not None:
            return
        ctl = self._ctl
        packet = None
        if ctl is not None and ctl["stage"] == "in":
            chunk = ctl["data"][ctl["sent"]:ctl["sent"] + usb.MAX_PACKET]
            packet = (0, usb.data_packet(ctl["toggle"], chunk))
        elif ctl is not None and ctl["stage"] == "status in":
            packet = (0, usb.data_packet(usb.DATA1, b""))
        elif ctl is not None and ctl["stage"] == "stall":
            packet = (0, handshake(usb.STALL))
        elif self.configuration and self.reports:
            packet = (1, usb.data_packet(self._toggle1, self.reports[0]))
        if packet is not None:
            self._armed = packet
            actions.append(("arm", arm(*packet)))
