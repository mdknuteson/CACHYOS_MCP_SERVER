import os
import board
import digitalio
import storage

# 1. Check for physical recovery jumper on GP2 (default)
pin_name = os.getenv("RECOVERY_PIN", "GP2")
print(f"Boot: Checking recovery pin {pin_name}...")

usb_mode = False

try:
    pin = digitalio.DigitalInOut(getattr(board, pin_name))
    pin.direction = digitalio.Direction.INPUT
    pin.pull = digitalio.Pull.UP
    
    # If pin is connected to GND, it reads False, indicating recovery mode
    if not pin.value:
        print("Boot: Recovery pin connected to GND. Forcing USB write mode.")
        usb_mode = True
except Exception as e:
    print(f"Boot: Failed to check recovery pin: {e}")

# 2. Check for software recovery file "/.usb_write"
if not usb_mode:
    try:
        os.stat("/.usb_write")
        print("Boot: Found /.usb_write file. Forcing USB write mode.")
        usb_mode = True
    except OSError:
        pass

# 3. Mount filesystem accordingly
# readonly=True  -> Writeable by host PC (USB), Read-only to Pico Python code (Default/Recovery)
# readonly=False -> Read-only to host PC (USB), Writeable by Pico Python code (OTA mode)
if usb_mode:
    print("Boot: System mounted in WIRED / USB mode. Pico code cannot modify files.")
    storage.remount("/", True)
else:
    print("Boot: System mounted in WIRELESS / OTA mode. Pico code can write files, USB is read-only.")
    storage.remount("/", False)
