#!/usr/bin/env python3
"""BusPulse - live test of the I2C sensors on the Raspberry Pi.

Reads whichever of these it finds on the software I2C bus (bus 3):
  BNO055 (0x28)  acceleration without gravity, rotation speed, tilt
  SGP30  (0x58)  eCO2 (ppm) and TVOC (ppb)

Install:  sudo apt install -y python3-smbus2
Run:      python3 read_sensors.py          (stop with Ctrl+C)
"""
import argparse
import math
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

    def measure(self):                  # must be called once per second
        self.command(0x2008)
        time.sleep(0.02)
        r = i2c_msg.read(self.ADDR, 6)
        self.bus.i2c_rdwr(r)
        d = bytes(r)
        if self.crc(d[0:2]) != d[2] or self.crc(d[3:5]) != d[5]:
            raise OSError("SGP30 checksum error")
        return (d[0] << 8) | d[1], (d[3] << 8) | d[4]


def connect(name, cls, bus):
    for attempt in range(5):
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
    p.add_argument("--seconds", type=float, default=0, help="stop after N seconds")
    a = p.parse_args()

    with SMBus(a.bus) as bus:
        imu = connect("BNO055 (gyroscope)", BNO055, bus)
        air = connect("SGP30 (air)", SGP30, bus)
        if not (imu or air):
            raise SystemExit("No sensor found. Check the wires and run: sudo i2cdetect -y 3")
        print("Stop with Ctrl+C\n")

        start, next_air, strongest, errors, restarts = time.monotonic(), 0.0, 0.0, 0, 0
        air_text = ""
        try:
            while not a.seconds or time.monotonic() - start < a.seconds:
                line = []
                try:
                    if imu:
                        acc, gyro, roll, pitch = imu.measure()
                        total = math.sqrt(sum(v * v for v in acc))
                        strongest = max(strongest, total)
                        line.append(f"accel {total:5.2f} m/s2 (x {acc[0]:6.2f} y {acc[1]:6.2f} z {acc[2]:6.2f})"
                                    f" | rotation {max(map(abs, gyro)):6.1f} deg/s"
                                    f" | tilt {roll:6.1f} / {pitch:6.1f} deg")
                    if air and time.monotonic() >= next_air:
                        next_air = time.monotonic() + 1.0
                        eco2, tvoc = air.measure()
                        air_text = f"eCO2 {eco2:5d} ppm | TVOC {tvoc:5d} ppb"
                    if air_text:
                        line.append(air_text)
                    print(" | ".join(line), flush=True)
                except Restarted:
                    restarts += 1
                    print("*** gyroscope LOST POWER and restarted: check the VCC and GND wires ***", flush=True)
                    if air:             # same power wires, so start it again too
                        try:
                            air.setup()
                        except OSError:
                            pass
                except OSError as error:
                    errors += 1
                    print(f"read error, trying again ({error})", flush=True)
                time.sleep(0.25)
        except KeyboardInterrupt:
            pass
        print()
        if imu:
            print(f"Strongest acceleration: {strongest:.2f} m/s2")
        print(f"Read errors: {errors} | Power losses: {restarts}")


if __name__ == "__main__":
    main()
