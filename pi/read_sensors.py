#!/usr/bin/env python3
"""BusPulse - live test of the real sensors on the Raspberry Pi, all together.

Reads whichever of these it finds and prints one line per second:
  BNO055   (I2C bus 3, 0x28)  acceleration without gravity, rotation speed, tilt
  SGP30    (I2C bus 3, 0x58)  eCO2 (ppm) and TVOC (ppb)
  SIM7070G (USB cable, or pins 6/8/10)  GPS position and speed

Install:  sudo apt install -y python3-smbus2 python3-serial
Run:      python3 read_sensors.py          (stop with Ctrl+C)
"""
import argparse
import glob
import math
import re
import struct
import time

from smbus2 import SMBus, i2c_msg


class Restarted(Exception):
    """The sensor lost power for a moment and had to be set up again."""


class BNO055:
    ADDR = 0x28
    IMU_MODE = 0x08                     # accelerometer + gyroscope, no compass
    SETTLE = 2.0                        # seconds until it has found where "down" is

    def __init__(self, bus):
        self.bus = bus
        self.setup()

    def setup(self):
        chip = self.read(0x00, 1)[0]
        if chip != 0xA0:
            raise OSError(f"0x28 answers, but it is not a BNO055 (id 0x{chip:02x})")
        self.write(0x3D, 0x00)          # CONFIG mode, needed before changing settings
        time.sleep(0.03)
        self.write(0x07, 0x00)          # register page 0
        self.write(0x3E, 0x00)          # normal power
        self.write(0x3B, 0x00)          # units: m/s2, deg/s, degrees, Celsius
        self.write(0x3D, self.IMU_MODE)
        time.sleep(self.SETTLE)         # the first readings after a start are false peaks

    def write(self, reg, value):
        self.bus.i2c_rdwr(i2c_msg.write(self.ADDR, [reg, value]))

    def read(self, reg, n):
        r = i2c_msg.read(self.ADDR, n)
        self.bus.i2c_rdwr(i2c_msg.write(self.ADDR, [reg]), r)
        return bytes(r)

    def measure(self):
        # After a power cut the chip wakes up in CONFIG mode and answers only zeros.
        if self.read(0x3D, 1)[0] & 0x0F != self.IMU_MODE:
            self.setup()
            raise Restarted
        gyro = [v / 16 for v in struct.unpack("<3h", self.read(0x14, 6))]
        _, roll, pitch = [v / 16 for v in struct.unpack("<3h", self.read(0x1A, 6))]
        acc = [v / 100 for v in struct.unpack("<3h", self.read(0x28, 6))]
        return acc, gyro, roll, pitch


class SGP30:
    ADDR = 0x58

    def __init__(self, bus):
        self.bus = bus
        self.setup()

    def setup(self):
        # The chip checks its own heater and sensing element. This must run before the start command.
        self.healthy = self.words(0x2032, 1, wait=0.25) == (0xD400,)
        self.command(0x2003)            # start the air quality measurement
        time.sleep(0.02)

    def command(self, code):
        self.bus.i2c_rdwr(i2c_msg.write(self.ADDR, [code >> 8, code & 0xFF]))

    @staticmethod
    def crc(data):
        c = 0xFF
        for byte in data:
            c ^= byte
            for _ in range(8):
                c = ((c << 1) ^ 0x31) & 0xFF if c & 0x80 else (c << 1) & 0xFF
        return c

    def measure(self):                  # (eCO2, TVOC), must be called once per second
        return self.words(0x2008)

    def raw(self):                      # (H2, ethanol) signals: they DROP when there is more gas
        return self.words(0x2050)

    def words(self, code, n=2, wait=0.03):
        self.command(code)
        time.sleep(wait)
        r = i2c_msg.read(self.ADDR, 3 * n)
        self.bus.i2c_rdwr(r)
        d = bytes(r)
        for i in range(0, 3 * n, 3):
            if self.crc(d[i:i + 2]) != d[i + 2]:
                raise OSError("SGP30 checksum error")
        return struct.unpack(">" + "Hx" * n, d)


class GPS:
    """The GNSS receiver of the Waveshare SIM7070G HAT, over USB or the serial pins."""

    def __init__(self, port):
        try:
            import serial
        except ImportError:
            raise OSError("missing library: sudo apt install -y python3-serial")
        # Over USB the modem shows several ports and the third one (ttyUSB2) takes commands.
        usb = sorted(glob.glob("/dev/ttyUSB*"), key=lambda name: (not name.endswith("2"), name))
        for name in [port] if port else usb + ["/dev/serial0"]:
            try:
                self.port = serial.Serial(name, 115200, timeout=0.1, write_timeout=1)
            except OSError:
                continue
            # It may miss the first commands, so ask more than once.
            if any("OK" in self.ask("AT") for _ in range(5)):
                print(f"SIM7070G answers on {name}")
                self.switch_on()
                return
            self.port.close()
        raise OSError("no answer: is the HAT powered? hold PWRKEY for 1-2 s, wait 10 s and run again")

    def ask(self, command, wait=0.6):
        try:
            self.port.reset_input_buffer()
            self.port.write(command.encode() + b"\r")
        except Exception as error:      # pyserial and termios raise different types
            raise OSError(f"serial port: {error}")
        reply, end = "", time.monotonic() + wait
        while time.monotonic() < end and not re.search(r"\b(OK|ERROR)\b", reply):
            reply += self.port.read(256).decode("ascii", "ignore")
        return reply

    def switch_on(self):
        self.ask("AT+CGNSPWR=1", wait=2)

    def measure(self):
        """Return (lat, lon, km/h), or None while it is still searching."""
        found = re.search(r"\+CGNSINF: *([^\r\n]*)", self.ask("AT+CGNSINF"))
        if not found:
            raise OSError("the GPS does not answer")
        f = found.group(1).split(",")
        if f[0] != "1":                 # the receiver is off, for example after a power cut
            self.switch_on()
            return None
        if len(f) < 7 or f[1] != "1":
            return None
        return float(f[3]), float(f[4]), float(f[6] or 0)


def connect(name, cls, bus, tries=5):
    for attempt in range(tries):
        try:
            sensor = cls(bus)
            print(f"{name}: found")
            return sensor
        except OSError as error:
            last = error
            time.sleep(0.3)
    print(f"{name}: not found ({last})")
    return None


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--bus", type=int, default=3, help="I2C bus number (default 3)")
    p.add_argument("--gps-port", help="serial port of the HAT (default: find it)")
    p.add_argument("--raw", action="store_true", help="also show the raw signals of the SGP30")
    p.add_argument("--seconds", type=float, default=0, help="stop after N seconds")
    a = p.parse_args()

    with SMBus(a.bus) as bus:
        imu = connect("BNO055 (gyroscope)", BNO055, bus)
        air = connect("SGP30 (air)", SGP30, bus)
        if air:
            print("SGP30 self-test: " + ("OK" if air.healthy else "FAILED, its values are not real"))
        gps = connect("SIM7070G (GPS)", GPS, a.gps_port, tries=1)
        if not (imu or air or gps):
            raise SystemExit("No sensor found. Check the wires and run: sudo i2cdetect -y 3")
        print("Stop with Ctrl+C\n")

        strongest, errors, restarts, fixes = 0.0, 0, 0, 0
        last_raw, same = None, 0
        start = time.monotonic()
        second = start + 1.0
        accel = rotation = 0.0
        tilt = None

        def failed(what, error):
            nonlocal errors
            errors += 1
            print(f"{what}: read error, trying again ({error})", flush=True)

        try:
            while not a.seconds or time.monotonic() - start < a.seconds:
                # The gyroscope is read about 10 times a second and the strongest value is shown.
                if imu:
                    try:
                        acc, gyro, roll, pitch = imu.measure()
                        accel = max(accel, math.sqrt(sum(v * v for v in acc)))
                        rotation = max(rotation, max(map(abs, gyro)))
                        tilt = (roll, pitch)
                    except Restarted:
                        restarts += 1
                        print("*** gyroscope LOST POWER and restarted: check the VCC and GND wires ***", flush=True)
                        if air:         # same power wires, so start it again too
                            try:
                                air.setup()
                            except OSError:
                                pass
                    except OSError as error:
                        failed("gyroscope", error)

                if time.monotonic() >= second:
                    second = time.monotonic() + 1.0
                    line = []
                    if imu and tilt:
                        strongest = max(strongest, accel)
                        line.append(f"accel {accel:5.2f} m/s2 | rotation {rotation:5.1f} deg/s"
                                    f" | tilt {tilt[0]:6.1f} / {tilt[1]:6.1f}")
                    accel, rotation, tilt = 0.0, 0.0, None
                    if air:
                        try:
                            eco2, tvoc = air.measure()
                            line.append(f"eCO2 {eco2:4d} ppm | TVOC {tvoc:4d} ppb")
                            raw = air.raw()
                            if a.raw:
                                line.append("raw H2 {} ethanol {}".format(*raw))
                            # A working sensor always moves a little, so identical signals mean it is stuck.
                            same = same + 1 if raw == last_raw else 0
                            last_raw = raw
                            if same == 15:
                                print("*** air sensor STUCK: its signals do not move, the values are not real ***",
                                      flush=True)
                        except OSError as error:
                            failed("air", error)
                    if gps:
                        try:
                            place = gps.measure()
                            fixes += place is not None
                            line.append("GPS {:.5f}, {:.5f} {:.0f} km/h".format(*place) if place
                                        else "GPS searching (needs open sky)")
                        except OSError as error:
                            failed("GPS", error)
                    if line:
                        print(" | ".join(line), flush=True)
                time.sleep(0.1)
        except KeyboardInterrupt:
            pass
        print()
        if imu:
            print(f"Strongest acceleration: {strongest:.2f} m/s2")
        if gps:
            print(f"GPS: position found in {fixes} readings" if fixes else "GPS: no position yet")
        print(f"Read errors: {errors} | Power losses: {restarts}")


if __name__ == "__main__":
    main()
