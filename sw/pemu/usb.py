"""Host side of sw/programs/usb_host.s: a low-speed USB host.

The firmware does the bit level: the SYNC, NRZI, bit stuffing, the EOP, clock
recovery while receiving, and the handshake that has to follow a data packet
within 7.5 bit times. This module does the rest: PIDs, CRCs, transactions and
control transfers.

`UsbHost` knows the transfers; each of its methods is a generator that
yields command bytes and takes back `(reply, flags)`: the bytes the firmware
received (SYNC first) and the flags it raised once it had carried them out.
`drive` runs one against a blocking `exchange(commands)`, `drive_async`
against a coroutine, and `blocking(exchange)` makes a host whose methods just
return:

    usb = blocking(exchange)
    usb.bus_reset()
    device = usb.get_descriptor(0, DESC_DEVICE, 18)
    usb.set_address(0, 1)
    report = usb.interrupt_in(1, 1)    # None while the device NAKs

Commands (one byte, then any operands):
    0x00            keep-alive: an EOP on its own
    0x01 n bytes    send a packet: SYNC, the n bytes, EOP
    0x02            receive the reply. Flag 0: a packet arrived; flag 1: none
                    came within 16 bit times; flag 2: bit-stuffing error;
                    flag 3: the bus stayed in SE0 after it (the device has gone)
    0x04 pid        send this handshake if the reply was a data packet, else
                    drop it
    0x08            drive SE0 (a bus reset) until the next command
"""

CMD_KEEP_ALIVE, CMD_PACKET, CMD_RECEIVE, CMD_HANDSHAKE, CMD_RESET = 0x00, 0x01, 0x02, 0x04, 0x08
FLAG_PACKET, FLAG_TIMEOUT, FLAG_STUFFING, FLAG_GONE = 0b0001, 0b0010, 0b0100, 0b1000
SYNC = 0x80
MAX_PACKET = 8  # bytes of data in a low-speed packet

# PIDs (the low nibble; the high nibble is its complement)
OUT, IN, SOF, SETUP = 0x1, 0x9, 0x5, 0xD
DATA0, DATA1 = 0x3, 0xB
ACK, NAK, STALL = 0x2, 0xA, 0xE
PID_NAMES = {OUT: "OUT", IN: "IN", SOF: "SOF", SETUP: "SETUP", DATA0: "DATA0", DATA1: "DATA1",
             ACK: "ACK", NAK: "NAK", STALL: "STALL"}

# Standard requests
GET_DESCRIPTOR, SET_ADDRESS, SET_CONFIGURATION = 6, 5, 9
DESC_DEVICE, DESC_CONFIGURATION = 1, 2


class UsbError(Exception):
    pass


def pid_byte(pid: int) -> int:
    return pid | ((~pid & 0xF) << 4)


def crc5(value: int, bits: int = 11) -> int:
    """USB token CRC over `bits` bits of value, sent LSB first; the 5-bit field as it goes on the wire."""
    crc = 0x1F
    for i in range(bits):
        if (crc ^ (value >> i)) & 1:
            crc = (crc >> 1) ^ 0x14
        else:
            crc >>= 1
    return crc ^ 0x1F


def crc16(data: bytes) -> int:
    """USB data CRC; send the result low byte first."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def token(pid: int, addr: int, endp: int) -> bytes:
    if not (0 <= addr < 128 and 0 <= endp < 16):
        raise ValueError(f"address {addr} or endpoint {endp} out of range")
    field = addr | (endp << 7)
    field |= crc5(field) << 11
    return bytes([pid_byte(pid)]) + field.to_bytes(2, "little")


def data_packet(pid: int, payload: bytes) -> bytes:
    if len(payload) > MAX_PACKET:
        raise ValueError(f"{len(payload)} bytes is more than a low-speed packet holds")
    return bytes([pid_byte(pid)]) + payload + crc16(payload).to_bytes(2, "little")


def packet(data: bytes) -> bytes:
    """The command that sends a packet: the firmware adds the SYNC and the EOP."""
    if not 1 <= len(data) <= 255:
        raise ValueError("a packet is 1-255 bytes")
    return bytes([CMD_PACKET, len(data)]) + data


def receive() -> bytes:
    return bytes([CMD_RECEIVE])


def handshake(pid: int) -> bytes:
    return bytes([CMD_HANDSHAKE, pid_byte(pid)])


def keep_alive() -> bytes:
    return bytes([CMD_KEEP_ALIVE])


def reset() -> bytes:
    return bytes([CMD_RESET])


def expects_reply(commands: bytes) -> bool:
    """Whether a run of commands has a RECEIVE in it, so that the firmware will raise a flag."""
    i = 0
    while i < len(commands):
        if commands[i] == CMD_RECEIVE:
            return True
        i += 2 + commands[i + 1] if commands[i] == CMD_PACKET else 2 if commands[i] == CMD_HANDSHAKE else 1
    return False


def parse(reply: bytes) -> tuple[int, bytes]:
    """The PID and the payload of a received packet, checked."""
    if len(reply) < 2 or reply[0] != SYNC:
        raise UsbError(f"no SYNC at the start of {reply.hex()}")
    pid = reply[1] & 0xF
    if reply[1] != pid_byte(pid) or pid not in PID_NAMES:
        raise UsbError(f"bad PID {reply[1]:#04x}")
    body = reply[2:]
    if pid in (ACK, NAK, STALL):
        if body:
            raise UsbError(f"a {PID_NAMES[pid]} with {len(body)} bytes after it")
        return pid, b""
    if pid not in (DATA0, DATA1):
        raise UsbError(f"a device sent {PID_NAMES[pid]}")
    if len(body) < 2 or crc16(body[:-2]).to_bytes(2, "little") != body[-2:]:
        raise UsbError(f"bad CRC on {reply.hex()}")
    return pid, body[:-2]


def setup_request(request_type: int, request: int, value: int, index: int, length: int) -> bytes:
    return bytes([request_type, request]) + b"".join(v.to_bytes(2, "little") for v in (value, index, length))


def drive(steps, exchange):
    """Run a transfer from UsbHost against a blocking exchange(commands) -> (reply, flags)."""
    try:
        commands = next(steps)
        while True:
            commands = steps.send(exchange(commands))
    except StopIteration as done:
        return done.value


async def drive_async(steps, exchange):
    """Run a transfer from UsbHost against an exchange coroutine."""
    try:
        commands = next(steps)
        while True:
            commands = steps.send(await exchange(commands))
    except StopIteration as done:
        return done.value


class UsbHost:
    """Transactions and control transfers on top of the firmware's commands; each is a generator (see above)."""

    def __init__(self, retries: int = 20):
        self.retries = retries
        self.toggles: dict[tuple[int, int], int] = {}  # next DATA PID expected from an interrupt endpoint

    def _reply(self, commands: bytes):
        reply, flags = yield commands
        if flags & FLAG_GONE:
            raise UsbError("the bus stayed in SE0 after a reply: the device has gone")
        if flags & FLAG_STUFFING:
            raise UsbError(f"bit-stuffing error in a reply ({reply.hex()})")
        if flags & FLAG_TIMEOUT:
            return None
        if not flags & FLAG_PACKET:
            raise UsbError(f"the firmware raised no flag (flags {flags:#x})")
        return parse(reply)

    def bus_reset(self, keep_alives: int = 4):
        """SE0 while the host waits, then a few keep-alives for the device to recover."""
        yield reset()
        yield keep_alive() * keep_alives
        self.toggles.clear()

    def setup(self, addr: int, data: bytes):
        for _ in range(self.retries):
            reply = yield from self._reply(packet(token(SETUP, addr, 0)) + packet(data_packet(DATA0, data)) + receive())
            if reply is not None and reply[0] == ACK:
                return
        raise UsbError(f"SETUP to device {addr}: no ACK")

    def transfer_in(self, addr: int, endp: int):
        """One IN transaction: the reply (DATA0/1 and its payload), or None on a NAK or timeout."""
        reply = yield from self._reply(packet(token(IN, addr, endp)) + receive() + handshake(ACK))
        if reply is None or reply[0] == NAK:
            return None
        if reply[0] == STALL:
            raise UsbError(f"IN from device {addr} endpoint {endp}: STALL")
        return reply

    def transfer_out(self, addr: int, endp: int, pid: int, data: bytes):
        """One OUT transaction: the handshake PID, or None on a timeout."""
        reply = yield from self._reply(packet(token(OUT, addr, endp)) + packet(data_packet(pid, data)) + receive())
        return None if reply is None else reply[0]

    def _in_stage(self, addr: int, length: int):
        received = b""
        toggle = DATA1
        tries = 0
        while True:
            reply = yield from self.transfer_in(addr, 0)
            if reply is None or reply[0] != toggle:
                # A NAK, or our ACK was lost and the device sent the last packet
                # again. Either way nothing new came, so count it.
                tries += 1
                if tries > self.retries:
                    what = "NAKing" if reply is None else "sending the same packet in"
                    raise UsbError(f"device {addr} kept {what} a control read")
                continue
            tries = 0
            pid, payload = reply
            received += payload
            toggle ^= DATA0 ^ DATA1
            if len(payload) < MAX_PACKET or len(received) >= length:
                return received

    def _status(self, addr: int, out: bool):
        for _ in range(self.retries):
            if out:
                done = (yield from self.transfer_out(addr, 0, DATA1, b"")) == ACK
            else:
                done = (yield from self.transfer_in(addr, 0)) == (DATA1, b"")
            if done:
                return
        raise UsbError(f"device {addr}: no status stage")

    def control_in(self, addr: int, request_type: int, request: int, value: int, index: int, length: int):
        yield from self.setup(addr, setup_request(request_type, request, value, index, length))
        data = yield from self._in_stage(addr, length)
        yield from self._status(addr, out=True)
        return data

    def control_out(self, addr: int, request_type: int, request: int, value: int, index: int):
        yield from self.setup(addr, setup_request(request_type, request, value, index, 0))
        yield from self._status(addr, out=False)

    def get_descriptor(self, addr: int, kind: int, length: int, index: int = 0):
        return (yield from self.control_in(addr, 0x80, GET_DESCRIPTOR, (kind << 8) | index, 0, length))

    def set_address(self, addr: int, new: int):
        yield from self.control_out(addr, 0x00, SET_ADDRESS, new, 0)

    def set_configuration(self, addr: int, config: int):
        yield from self.control_out(addr, 0x00, SET_CONFIGURATION, config, 0)

    def interrupt_in(self, addr: int, endp: int):
        """A report from an interrupt endpoint, or None if the device has nothing new (NAK)."""
        toggle = self.toggles.get((addr, endp), DATA0)
        reply = yield from self.transfer_in(addr, endp)
        if reply is None:
            return None
        pid, payload = reply
        if pid != toggle:
            return None  # a repeat of a report we already have
        self.toggles[(addr, endp)] = toggle ^ DATA0 ^ DATA1
        return payload


class _Blocking:
    def __init__(self, host: UsbHost, exchange):
        self.host, self.exchange = host, exchange

    def __getattr__(self, name):
        method = getattr(self.host, name)
        return lambda *args, **kwargs: drive(method(*args, **kwargs), self.exchange)


def blocking(exchange, host: UsbHost | None = None):
    """A UsbHost whose methods run at once against a blocking exchange."""
    return _Blocking(host or UsbHost(), exchange)
