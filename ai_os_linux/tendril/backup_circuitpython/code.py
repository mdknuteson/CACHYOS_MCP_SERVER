import os
import wifi
import socketpool
import microcontroller
import time
import gc
import json
from adafruit_httpserver import Server, Request, Response, GET, POST

# Connect to WiFi using settings.toml
print("Connecting to WiFi...")
try:
    ssid = os.getenv("CIRCUITPY_WIFI_SSID")
    password = os.getenv("CIRCUITPY_WIFI_PASSWORD")
    if not ssid:
        raise ValueError("SSID not set in settings.toml")
    wifi.radio.connect(ssid, password)
    print("Connected to", ssid)
    print("IP Address:", wifi.radio.ipv4_address)
except Exception as e:
    print("Failed to connect to WiFi:", e)
    # Halt or reboot after delay
    time.sleep(10)
    microcontroller.reset()

# Create socket pool and server instance
pool = socketpool.SocketPool(wifi.radio)
server = Server(pool, debug=True)

# Flags
reboot_requested = False

# Helper to recursively find all files
def get_files_recursive(base_path="/"):
    items = []
    try:
        for entry in os.ilistdir(base_path):
            name = entry[0]
            type_val = entry[1]
            size = entry[3] if len(entry) > 3 else 0
            
            # Formulate the correct absolute path
            path = base_path + "/" + name if base_path != "/" else "/" + name
            is_dir = (type_val == 0x4000)
            
            # Avoid recursive listing of macOS metadata or temporary directories if they exist
            if name.startswith("._") or name == ".Trashes":
                continue
                
            items.append({
                "name": name,
                "path": path,
                "is_dir": is_dir,
                "size": size
            })
            if is_dir:
                items.extend(get_files_recursive(path))
    except Exception as e:
        print(f"Error reading directory {base_path}: {e}")
    return items

# --- REST API ROUTES ---

@server.route("/")
def serve_dashboard(request: Request):
    """Serves the main Web UI dashboard."""
    try:
        with open("index.html", "r") as f:
            html_content = f.read()
        return Response(request, html_content, content_type="text/html")
    except Exception as e:
        return Response(
            request, 
            f"Error loading index.html: {e}. Please upload index.html to the Pico root.", 
            status=(500, "Internal Server Error"),
            content_type="text/plain"
        )

@server.route("/api/status", GET)
def get_status(request: Request):
    """Exposes telemetry of the board."""
    gc.collect()
    
    # Disk space calculation
    fs_stat = os.statvfs("/")
    block_size = fs_stat[0]
    total_disk = fs_stat[2] * block_size
    free_disk = fs_stat[3] * block_size
    
    # Memory calculation
    free_ram = gc.mem_free()
    total_ram = free_ram + gc.mem_alloc()
    
    # Wi-Fi RSSI
    rssi = 0
    try:
        rssi = wifi.radio.ap_info.rssi
    except Exception:
        pass
        
    status_data = {
        "cpu_temp": microcontroller.cpu.temperature,
        "cpu_freq": microcontroller.cpu.frequency,
        "free_ram": free_ram,
        "total_ram": total_ram,
        "free_disk": free_disk,
        "total_disk": total_disk,
        "wifi_rssi": rssi,
        "ip_address": str(wifi.radio.ipv4_address),
        "uptime": int(time.monotonic())
    }
    return Response(request, json.dumps(status_data), content_type="application/json")

@server.route("/api/files", GET)
def list_files(request: Request):
    """Lists all files and folders recursively."""
    files_list = get_files_recursive()
    return Response(request, json.dumps(files_list), content_type="application/json")

@server.route("/api/upload", POST)
def upload_file(request: Request):
    """Writes raw request body to the file path specified in the query parameter."""
    path = request.query_params.get("path")
    if not path:
        return Response(request, "Missing 'path' query parameter.", status=(400, "Bad Request"), content_type="text/plain")
        
    # Standardize path (remove leading slash)
    path = path.lstrip("/")
    
    # Auto-create directories if needed
    parts = path.split("/")
    if len(parts) > 1:
        current_dir = ""
        for part in parts[:-1]:
            if not part:
                continue
            current_dir = current_dir + "/" + part if current_dir else part
            try:
                os.mkdir(current_dir)
            except OSError:
                pass # Folder exists
                
    try:
        with open(path, "wb") as f:
            f.write(request.body)
        print(f"Saved file: /{path} ({len(request.body)} bytes)")
        return Response(request, f"File /{path} uploaded successfully.", content_type="text/plain")
    except Exception as e:
        print(f"Failed to save file /{path}: {e}")
        return Response(request, f"Error saving file: {e}", status=(500, "Internal Server Error"), content_type="text/plain")

@server.route("/api/delete", [GET, POST])
def delete_file(request: Request):
    """Deletes a file or empty directory."""
    path = request.query_params.get("path")
    if not path:
        return Response(request, "Missing 'path' query parameter.", status=(400, "Bad Request"), content_type="text/plain")
        
    path = path.lstrip("/")
    
    try:
        os.remove(path)
        print(f"Deleted file: /{path}")
        return Response(request, f"File /{path} deleted successfully.", content_type="text/plain")
    except OSError:
        try:
            os.rmdir(path)
            print(f"Deleted directory: /{path}")
            return Response(request, f"Directory /{path} deleted successfully.", content_type="text/plain")
        except Exception as e:
            print(f"Failed to delete /{path}: {e}")
            return Response(request, f"Error deleting /{path}: {e}", status=(500, "Internal Server Error"), content_type="text/plain")

@server.route("/api/reboot", [GET, POST])
def request_reboot(request: Request):
    """Requests a microcontroller reset."""
    global reboot_requested
    reboot_requested = True
    print("Reboot requested via API.")
    return Response(request, "Rebooting Raspberry Pi Pico 2 W...", content_type="text/plain")

# Start the web server
port = int(os.getenv("PORT", 80))
try:
    server.start(str(wifi.radio.ipv4_address), port=port)
    print(f"Server active: http://{wifi.radio.ipv4_address}:{port}")
except Exception as e:
    print(f"Failed to start server: {e}")
    time.sleep(5)
    microcontroller.reset()

# Main polling loop
while True:
    try:
        server.poll()
    except Exception as e:
        print("Server poll error:", e)
        
    if reboot_requested:
        time.sleep(1.0)
        microcontroller.reset()
        
    time.sleep(0.01)
