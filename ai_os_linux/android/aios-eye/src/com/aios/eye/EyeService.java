package com.aios.eye;

import android.app.ActivityManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.pm.PackageManager;
import android.content.Intent;
import android.content.IntentFilter;
import android.graphics.ImageFormat;
import android.graphics.Matrix;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Rect;
import android.graphics.SurfaceTexture;
import android.graphics.YuvImage;
import android.hardware.Camera;
import android.hardware.ConsumerIrManager;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.os.BatteryManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.PowerManager;
import android.os.SystemClock;
import android.os.Vibrator;
import android.speech.tts.TextToSpeech;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.URL;
import java.net.URLDecoder;
import android.net.Uri;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

@SuppressWarnings("deprecation")
public class EyeService extends Service implements SensorEventListener, LocationListener {
    private static final String TAG = "AIOS_EYE";
    public static final int PORT = 8120;
    private static final String CHANNEL_ID = "aios_eye";

    public static volatile EyeService INSTANCE = null;

    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;
    private SensorManager sensorManager;
    private ConsumerIrManager irManager;
    private LocationManager locationManager;
    private TextToSpeech tts;
    private volatile boolean ttsReady = false;

    private HandlerThread camThread;
    private Handler camHandler;
    private Camera camera;
    private SurfaceTexture dummyTexture;
    private final Object camLock = new Object();

    private volatile int activeCamId = 0;
    private volatile boolean torchOn = false;
    private volatile int previewW = 640;
    private volatile int previewH = 480;
    private volatile byte[] latestJpeg = null;
    private volatile long latestFrameMs = 0;
    private volatile long frameCount = 0;
    private volatile String lastCamError = "";

    // Sensor telemetry
    private final float[] accel = new float[3];
    private final float[] gyro = new float[3];
    private final float[] mag = new float[3];
    private volatile float lightLux = -1f;
    private volatile float pressureHpa = -1f;
    private volatile float proximityCm = -1f;
    private volatile float stepCount = -1f;
    private volatile float uvIndex = -1f;
    private volatile float gripVal = -1f;
    private volatile float heartRate = -1f;
    private volatile float compassDeg = -1f;
    private volatile double gpsLat = Double.NaN;
    private volatile double gpsLon = Double.NaN;
    private volatile float gpsAcc = -1f;

    // Battery telemetry
    private volatile int battLevel = -1;
    private volatile int battVoltMv = -1;
    private volatile float battTempC = -1f;
    private volatile String battPlugged = "unknown";
    private volatile boolean battCharging = false;

    private volatile boolean running = false;
    private ServerSocket serverSocket;
    private ExecutorService httpPool;

    private final BroadcastReceiver batteryRx = new BroadcastReceiver() {
        @Override
        public void onReceive(Context ctx, Intent i) {
            if (i == null) return;
            int lvl = i.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
            int scl = i.getIntExtra(BatteryManager.EXTRA_SCALE, 100);
            if (lvl >= 0 && scl > 0) battLevel = (lvl * 100) / scl;
            battVoltMv = i.getIntExtra(BatteryManager.EXTRA_VOLTAGE, -1);
            int t10 = i.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, -100);
            if (t10 > -100) battTempC = t10 / 10.0f;
            int plug = i.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0);
            if (plug == BatteryManager.BATTERY_PLUGGED_AC) battPlugged = "ac";
            else if (plug == BatteryManager.BATTERY_PLUGGED_USB) battPlugged = "usb";
            else if (plug == BatteryManager.BATTERY_PLUGGED_WIRELESS) battPlugged = "wireless";
            else battPlugged = "battery";
            int st = i.getIntExtra(BatteryManager.EXTRA_STATUS, -1);
            battCharging = (st == BatteryManager.BATTERY_STATUS_CHARGING || st == BatteryManager.BATTERY_STATUS_FULL);
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        INSTANCE = this;
        running = true;

        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        if (pm != null) {
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "aios:eye_wakelock");
            wakeLock.acquire();
        }
        WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
        if (wm != null) {
            wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "aios:eye_wifilock");
            wifiLock.acquire();
        }

        Intent launch = new Intent(this, MainActivity.class);
        PendingIntent pi = PendingIntent.getActivity(this, 0, launch, 0);
        Notification.Builder nb = new Notification.Builder(this)
                .setContentTitle("AI_OS Eye & Sensor OS")
                .setContentText("Active on :" + PORT + " (Camera + Sensors + IR)")
                .setSmallIcon(android.R.drawable.ic_menu_camera)
                .setContentIntent(pi)
                .setOngoing(true);
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            if (nm != null) {
                nm.createNotificationChannel(new NotificationChannel(
                        CHANNEL_ID, "AI_OS Eye", NotificationManager.IMPORTANCE_LOW));
            }
            nb.setChannelId(CHANNEL_ID);
        }
        Notification notif = nb.build();
        try {
            startForeground(101, notif);
        } catch (Throwable t) {
            Log.w(TAG, "startForeground failed: " + t);
        }

        registerReceiver(batteryRx, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));

        sensorManager = (SensorManager) getSystemService(SENSOR_SERVICE);
        registerAllSensors();

        irManager = (ConsumerIrManager) getSystemService(CONSUMER_IR_SERVICE);

        locationManager = (LocationManager) getSystemService(LOCATION_SERVICE);
        initLocation();

        tts = new TextToSpeech(this, status -> {
            if (status == TextToSpeech.SUCCESS) {
                tts.setLanguage(Locale.US);
                ttsReady = true;
            }
        });

        camThread = new HandlerThread("aios-camera");
        camThread.start();
        camHandler = new Handler(camThread.getLooper());
        camHandler.post(() -> openCameraInternal(0));

        httpPool = Executors.newCachedThreadPool();
        httpPool.execute(this::runHttpServer);
        Log.i(TAG, "EyeService started on port " + PORT);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        running = false;
        INSTANCE = null;
        try { unregisterReceiver(batteryRx); } catch (Exception ignored) {}
        if (sensorManager != null) sensorManager.unregisterListener(this);
        if (locationManager != null) {
            try { locationManager.removeUpdates(this); } catch (Exception ignored) {}
        }
        if (camHandler != null) camHandler.post(this::closeCameraInternal);
        if (camThread != null) camThread.quitSafely();
        if (serverSocket != null) {
            try { serverSocket.close(); } catch (Exception ignored) {}
        }
        if (httpPool != null) httpPool.shutdownNow();
        if (tts != null) {
            try { tts.shutdown(); } catch (Exception ignored) {}
        }
        if (wifiLock != null && wifiLock.isHeld()) wifiLock.release();
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        super.onDestroy();
    }

    // ==================== SENSORS & LOCATION ====================

    private void registerAllSensors() {
        if (sensorManager == null) return;
        int[] types = new int[] {
            Sensor.TYPE_ACCELEROMETER,
            Sensor.TYPE_GYROSCOPE,
            Sensor.TYPE_MAGNETIC_FIELD,
            Sensor.TYPE_PRESSURE,
            Sensor.TYPE_LIGHT,
            Sensor.TYPE_PROXIMITY,
            Sensor.TYPE_STEP_COUNTER,
            65565, // Samsung MAX86902 UV
            65560  // Semtech SX9306 Grip
        };
        for (int t : types) {
            Sensor s = sensorManager.getDefaultSensor(t);
            if (s != null) {
                sensorManager.registerListener(this, s, SensorManager.SENSOR_DELAY_NORMAL);
            }
        }
    }

    private void initLocation() {
        if (locationManager == null) return;
        try {
            Location last = locationManager.getLastKnownLocation(LocationManager.PASSIVE_PROVIDER);
            if (last != null) {
                gpsLat = last.getLatitude();
                gpsLon = last.getLongitude();
                gpsAcc = last.getAccuracy();
            }
            if (locationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                locationManager.requestLocationUpdates(LocationManager.NETWORK_PROVIDER, 60000L, 10f, this);
            }
        } catch (SecurityException ignored) {
        } catch (Exception ignored) {}
    }

    @Override
    public void onSensorChanged(SensorEvent event) {
        if (event == null || event.sensor == null || event.values == null) return;
        int t = event.sensor.getType();
        if (t == Sensor.TYPE_ACCELEROMETER && event.values.length >= 3) {
            System.arraycopy(event.values, 0, accel, 0, 3);
            updateCompass();
        } else if (t == Sensor.TYPE_GYROSCOPE && event.values.length >= 3) {
            System.arraycopy(event.values, 0, gyro, 0, 3);
        } else if (t == Sensor.TYPE_MAGNETIC_FIELD && event.values.length >= 3) {
            System.arraycopy(event.values, 0, mag, 0, 3);
            updateCompass();
        } else if (t == Sensor.TYPE_LIGHT && event.values.length >= 1) {
            lightLux = event.values[0];
        } else if (t == Sensor.TYPE_PRESSURE && event.values.length >= 1) {
            pressureHpa = event.values[0];
        } else if (t == Sensor.TYPE_PROXIMITY && event.values.length >= 1) {
            proximityCm = event.values[0];
        } else if (t == Sensor.TYPE_STEP_COUNTER && event.values.length >= 1) {
            stepCount = event.values[0];
        } else if (t == 65565 && event.values.length >= 1) {
            uvIndex = event.values[0];
        } else if (t == 65560 && event.values.length >= 1) {
            gripVal = event.values[0];
        } else if (t == Sensor.TYPE_HEART_RATE && event.values.length >= 1) {
            heartRate = event.values[0];
        }
    }

    private void updateCompass() {
        float[] r = new float[9];
        float[] i = new float[9];
        if (SensorManager.getRotationMatrix(r, i, accel, mag)) {
            float[] orient = new float[3];
            SensorManager.getOrientation(r, orient);
            float deg = (float) Math.toDegrees(orient[0]);
            if (deg < 0) deg += 360f;
            compassDeg = deg;
        }
    }

    @Override public void onAccuracyChanged(Sensor sensor, int accuracy) {}
    @Override public void onLocationChanged(Location loc) {
        if (loc != null) {
            gpsLat = loc.getLatitude();
            gpsLon = loc.getLongitude();
            gpsAcc = loc.getAccuracy();
        }
    }
    @Override public void onStatusChanged(String provider, int status, Bundle extras) {}
    @Override public void onProviderEnabled(String provider) {}
    @Override public void onProviderDisabled(String provider) {}

    // ==================== CAMERA ENGINE ("THE EYE") ====================

    public void switchCamera(int camId) {
        int count = Camera.getNumberOfCameras();
        if (camId < 0 || camId >= count) return;
        if (camHandler != null) {
            camHandler.post(() -> openCameraInternal(camId));
        }
    }

    public void setTorch(boolean on) {
        if (camHandler != null) {
            camHandler.post(() -> {
                synchronized (camLock) {
                    torchOn = on;
                    if (camera == null || activeCamId != 0) return;
                    try {
                        Camera.Parameters p = camera.getParameters();
                        List<String> modes = p.getSupportedFlashModes();
                        if (modes != null) {
                            if (on && modes.contains(Camera.Parameters.FLASH_MODE_TORCH)) {
                                p.setFlashMode(Camera.Parameters.FLASH_MODE_TORCH);
                                camera.setParameters(p);
                            } else if (!on && modes.contains(Camera.Parameters.FLASH_MODE_OFF)) {
                                p.setFlashMode(Camera.Parameters.FLASH_MODE_OFF);
                                camera.setParameters(p);
                            }
                        }
                    } catch (Exception e) {
                        lastCamError = "torch: " + e.getMessage();
                    }
                }
            });
        }
    }

    private void closeCameraInternal() {
        synchronized (camLock) {
            if (camera != null) {
                try { camera.setPreviewCallback(null); } catch (Exception ignored) {}
                try { camera.stopPreview(); } catch (Exception ignored) {}
                try { camera.release(); } catch (Exception ignored) {}
                camera = null;
            }
            if (dummyTexture != null) {
                try { dummyTexture.release(); } catch (Exception ignored) {}
                dummyTexture = null;
            }
        }
    }

    private void openCameraInternal(int camId) {
        closeCameraInternal();
        if (checkSelfPermission(android.Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            Log.w(TAG, "CAMERA permission not granted - deferring open");
            return;
        }
        synchronized (camLock) {
            try {
                camera = Camera.open(camId);
                activeCamId = camId;
                Camera.Parameters p = camera.getParameters();
                p.setPreviewFormat(ImageFormat.NV21);

                // Pick a clean ~640x480 or ~800x600 size supported by the Note 4 HAL
                Camera.Size chosen = null;
                for (Camera.Size sz : p.getSupportedPreviewSizes()) {
                    if (sz.width == 640 && sz.height == 480) {
                        chosen = sz;
                        break;
                    }
                    if (sz.width <= 800 && sz.width >= 480 && (chosen == null || sz.width > chosen.width)) {
                        chosen = sz;
                    }
                }
                if (chosen != null) {
                    p.setPreviewSize(chosen.width, chosen.height);
                    previewW = chosen.width;
                    previewH = chosen.height;
                } else {
                    Camera.Size def = p.getPreviewSize();
                    previewW = def.width;
                    previewH = def.height;
                }

                List<String> focus = p.getSupportedFocusModes();
                if (focus != null && focus.contains(Camera.Parameters.FOCUS_MODE_CONTINUOUS_VIDEO)) {
                    p.setFocusMode(Camera.Parameters.FOCUS_MODE_CONTINUOUS_VIDEO);
                }
                if (camId == 0 && torchOn) {
                    List<String> fm = p.getSupportedFlashModes();
                    if (fm != null && fm.contains(Camera.Parameters.FLASH_MODE_TORCH)) {
                        p.setFlashMode(Camera.Parameters.FLASH_MODE_TORCH);
                    }
                }
                camera.setParameters(p);

                dummyTexture = new SurfaceTexture(10);
                camera.setPreviewTexture(dummyTexture);
                camera.setPreviewCallback(new Camera.PreviewCallback() {
                    private long lastEncodeMs = 0;

                    @Override
                    public void onPreviewFrame(byte[] data, Camera cam) {
                        long now = SystemClock.elapsedRealtime();
                        if (now - lastEncodeMs < 85) return; // ~11-12 FPS cap to stay cool & light
                        lastEncodeMs = now;
                        try {
                            YuvImage yuv = new YuvImage(data, ImageFormat.NV21, previewW, previewH, null);
                            ByteArrayOutputStream rawOut = new ByteArrayOutputStream(32768);
                            yuv.compressToJpeg(new Rect(0, 0, previewW, previewH), 78, rawOut);
                            byte[] rawJpg = rawOut.toByteArray();

                            // Rotate upright (rear=90, front=270)
                            Bitmap bmp = BitmapFactory.decodeByteArray(rawJpg, 0, rawJpg.length);
                            if (bmp != null) {
                                Matrix m = new Matrix();
                                m.postRotate(activeCamId == 0 ? 90f : 270f);
                                Bitmap rot = Bitmap.createBitmap(bmp, 0, 0, bmp.getWidth(), bmp.getHeight(), m, false);
                                bmp.recycle();
                                ByteArrayOutputStream out = new ByteArrayOutputStream(32768);
                                rot.compress(Bitmap.CompressFormat.JPEG, 80, out);
                                rot.recycle();
                                latestJpeg = out.toByteArray();
                                latestFrameMs = System.currentTimeMillis();
                                frameCount++;
                            }
                        } catch (Exception e) {
                            lastCamError = "encode: " + e.getMessage();
                        }
                    }
                });
                camera.startPreview();
                lastCamError = "";
                Log.i(TAG, "Opened camera " + camId + " at " + previewW + "x" + previewH);
            } catch (Exception e) {
                lastCamError = "open(" + camId + "): " + e.getMessage();
                Log.e(TAG, lastCamError, e);
            }
        }
    }

    public byte[] getLatestJpeg() {
        return latestJpeg;
    }

    public int getActiveCamId() {
        return activeCamId;
    }

    public boolean isTorchOn() {
        return torchOn;
    }

    public void speak(String text) {
        if (ttsReady && tts != null && text != null && !text.trim().isEmpty()) {
            tts.speak(text.trim(), TextToSpeech.QUEUE_FLUSH, null, "aios-" + System.currentTimeMillis());
        }
    }

    public boolean sendIr(int freqHz, int[] pattern) {
        if (irManager == null || !irManager.hasIrEmitter()) return false;
        try {
            irManager.transmit(freqHz, pattern);
            return true;
        } catch (Exception e) {
            return false;
        }
    }

    // ==================== TELEMETRY JSON ====================

    public String getWifiIp() {
        try {
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
            if (wm != null) {
                int ip = wm.getConnectionInfo().getIpAddress();
                if (ip != 0) {
                    return String.format(Locale.US, "%d.%d.%d.%d",
                            (ip & 0xff), (ip >> 8 & 0xff), (ip >> 16 & 0xff), (ip >> 24 & 0xff));
                }
            }
        } catch (Exception ignored) {}
        return "";
    }

    public JSONObject buildStatusJson() {
        JSONObject j = new JSONObject();
        try {
            j.put("ok", true);
            j.put("service", "aios-eye-android");
            j.put("model", Build.MODEL);
            j.put("device", Build.DEVICE);
            j.put("android", Build.VERSION.RELEASE);
            j.put("sdk", Build.VERSION.SDK_INT);
            j.put("uptime_s", SystemClock.elapsedRealtime() / 1000L);

            ActivityManager am = (ActivityManager) getSystemService(ACTIVITY_SERVICE);
            if (am != null) {
                ActivityManager.MemoryInfo mi = new ActivityManager.MemoryInfo();
                am.getMemoryInfo(mi);
                j.put("ram_avail_mb", mi.availMem / (1024 * 1024));
                j.put("ram_total_mb", mi.totalMem / (1024 * 1024));
            }

            JSONObject cam = new JSONObject();
            cam.put("active_id", activeCamId);
            cam.put("count", Camera.getNumberOfCameras());
            cam.put("facing", activeCamId == 0 ? "back" : "front");
            cam.put("width", previewH);  // rotated portrait
            cam.put("height", previewW);
            cam.put("torch", torchOn);
            cam.put("frames", frameCount);
            cam.put("last_frame_ms", latestFrameMs);
            cam.put("error", lastCamError);
            j.put("camera", cam);

            JSONObject s = new JSONObject();
            s.put("accel", new JSONArray(new double[] { r2(accel[0]), r2(accel[1]), r2(accel[2]) }));
            s.put("gyro", new JSONArray(new double[] { r2(gyro[0]), r2(gyro[1]), r2(gyro[2]) }));
            s.put("mag", new JSONArray(new double[] { r2(mag[0]), r2(mag[1]), r2(mag[2]) }));
            s.put("compass_deg", compassDeg >= 0 ? r1(compassDeg) : JSONObject.NULL);
            s.put("light_lux", lightLux >= 0 ? r1(lightLux) : JSONObject.NULL);
            s.put("pressure_hpa", pressureHpa > 0 ? r2(pressureHpa) : JSONObject.NULL);
            if (pressureHpa > 0) {
                s.put("altitude_m", r1(SensorManager.getAltitude(SensorManager.PRESSURE_STANDARD_ATMOSPHERE, pressureHpa)));
            }
            s.put("proximity_cm", proximityCm >= 0 ? r1(proximityCm) : JSONObject.NULL);
            s.put("steps", stepCount >= 0 ? (long) stepCount : JSONObject.NULL);
            s.put("uv_index", uvIndex >= 0 ? r2(uvIndex) : JSONObject.NULL);
            s.put("grip", gripVal >= 0 ? r1(gripVal) : JSONObject.NULL);
            s.put("heart_rate", heartRate > 0 ? r1(heartRate) : JSONObject.NULL);
            j.put("sensors", s);

            JSONObject b = new JSONObject();
            b.put("level_pct", battLevel);
            b.put("voltage_mv", battVoltMv);
            b.put("temp_c", r1(battTempC));
            b.put("plugged", battPlugged);
            b.put("charging", battCharging);
            j.put("battery", b);

            JSONObject net = new JSONObject();
            net.put("wifi_ip", getWifiIp());
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
            if (wm != null) {
                WifiInfo wi = wm.getConnectionInfo();
                if (wi != null) {
                    net.put("rssi_dbm", wi.getRssi());
                    net.put("link_mbps", wi.getLinkSpeed());
                }
            }
            j.put("network", net);

            if (!Double.isNaN(gpsLat) && !Double.isNaN(gpsLon)) {
                JSONObject loc = new JSONObject();
                loc.put("lat", gpsLat);
                loc.put("lon", gpsLon);
                loc.put("accuracy_m", r1(gpsAcc));
                j.put("location", loc);
            }

            j.put("has_ir", irManager != null && irManager.hasIrEmitter());
            j.put("tts_ready", ttsReady);
            JSONObject ota = new JSONObject();
            ota.put("http_port", PORT);
            ota.put("adb_tcp_port", 5555);
            ota.put("version", "1.0.0");
            j.put("ota", ota);
        } catch (Exception ignored) {}
        return j;
    }

    private static double r1(float v) { return Math.round(v * 10.0) / 10.0; }
    private static double r2(float v) { return Math.round(v * 100.0) / 100.0; }

    // ==================== EMBEDDED HTTP / MJPEG SERVER ====================

    private void runHttpServer() {
        try {
            serverSocket = new ServerSocket();
            serverSocket.setReuseAddress(true);
            serverSocket.bind(new InetSocketAddress("0.0.0.0", PORT));
            while (running) {
                Socket client = serverSocket.accept();
                httpPool.execute(() -> handleClient(client));
            }
        } catch (Exception e) {
            if (running) Log.e(TAG, "HTTP server error: " + e.getMessage());
        }
    }

    private Map<String, String> parseQuery(String q) {
        Map<String, String> m = new HashMap<>();
        if (q == null || q.isEmpty()) return m;
        for (String pair : q.split("&")) {
            int eq = pair.indexOf('=');
            try {
                if (eq > 0) {
                    m.put(URLDecoder.decode(pair.substring(0, eq), "UTF-8"),
                          URLDecoder.decode(pair.substring(eq + 1), "UTF-8"));
                } else {
                    m.put(URLDecoder.decode(pair, "UTF-8"), "");
                }
            } catch (Exception ignored) {}
        }
        return m;
    }

    private void handleClient(Socket sock) {
        try {
            sock.setSoTimeout(10000);
            BufferedReader in = new BufferedReader(new InputStreamReader(sock.getInputStream(), "UTF-8"));
            OutputStream out = sock.getOutputStream();

            String reqLine = in.readLine();
            if (reqLine == null || reqLine.isEmpty()) { sock.close(); return; }
            String[] parts = reqLine.split(" ");
            if (parts.length < 2) { sock.close(); return; }
            String method = parts[0];
            String fullPath = parts[1];
            int qIdx = fullPath.indexOf('?');
            String path = qIdx >= 0 ? fullPath.substring(0, qIdx) : fullPath;
            Map<String, String> qs = parseQuery(qIdx >= 0 ? fullPath.substring(qIdx + 1) : "");

            int contentLen = 0;
            String line;
            while ((line = in.readLine()) != null && !line.isEmpty()) {
                if (line.toLowerCase(Locale.US).startsWith("content-length:")) {
                    try { contentLen = Integer.parseInt(line.substring(15).trim()); } catch (Exception ignored) {}
                }
            }
            String body = "";
            if (contentLen > 0 && contentLen <= 65536) {
                char[] cb = new char[contentLen];
                int read = 0;
                while (read < contentLen) {
                    int n = in.read(cb, read, contentLen - read);
                    if (n < 0) break;
                    read += n;
                }
                body = new String(cb, 0, read);
            }

            if (path.equals("/health") || path.equals("/status") || path.equals("/")) {
                sendJson(out, 200, buildStatusJson().toString());
            } else if (path.equals("/snap.jpg") || path.equals("/eye/snap.jpg")) {
                if (qs.containsKey("cam")) {
                    int reqCam = Integer.parseInt(qs.get("cam"));
                    if (reqCam != activeCamId) {
                        switchCamera(reqCam);
                        Thread.sleep(500);
                    }
                }
                byte[] jpg = latestJpeg;
                if (jpg == null) {
                    sendJson(out, 503, "{\"ok\":false,\"error\":\"camera warming up\"}");
                } else {
                    String hdr = "HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nCache-Control: no-store\r\nContent-Length: " + jpg.length + "\r\nConnection: close\r\n\r\n";
                    out.write(hdr.getBytes("US-ASCII"));
                    out.write(jpg);
                    out.flush();
                }
            } else if (path.equals("/stream.mjpg") || path.equals("/eye/stream.mjpg")) {
                sock.setSoTimeout(0);
                String hdr = "HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                out.write(hdr.getBytes("US-ASCII"));
                out.flush();
                long lastSent = -1;
                while (running && !sock.isClosed()) {
                    byte[] jpg = latestJpeg;
                    long ts = latestFrameMs;
                    if (jpg != null && ts != lastSent) {
                        lastSent = ts;
                        String fh = "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + jpg.length + "\r\n\r\n";
                        out.write(fh.getBytes("US-ASCII"));
                        out.write(jpg);
                        out.write("\r\n".getBytes("US-ASCII"));
                        out.flush();
                    }
                    Thread.sleep(70);
                }
            } else if (path.equals("/cam") && ("POST".equals(method) || qs.containsKey("id"))) {
                int id = qs.containsKey("id") ? Integer.parseInt(qs.get("id")) : (activeCamId == 0 ? 1 : 0);
                switchCamera(id);
                sendJson(out, 200, "{\"ok\":true,\"camera\":" + id + "}");
            } else if (path.equals("/torch")) {
                boolean on = "1".equals(qs.get("on")) || "true".equalsIgnoreCase(qs.get("on"));
                if (!qs.containsKey("on")) on = !torchOn;
                setTorch(on);
                sendJson(out, 200, "{\"ok\":true,\"torch\":" + on + "}");
            } else if (path.equals("/speak")) {
                String txt = qs.containsKey("text") ? qs.get("text") : body;
                if (txt.trim().startsWith("{")) {
                    try { txt = new JSONObject(txt).optString("text", ""); } catch (Exception ignored) {}
                }
                speak(txt);
                sendJson(out, 200, "{\"ok\":true,\"spoken\":true}");
            } else if (path.equals("/vibrate")) {
                int ms = qs.containsKey("ms") ? Integer.parseInt(qs.get("ms")) : 180;
                Vibrator v = (Vibrator) getSystemService(VIBRATOR_SERVICE);
                if (v != null) v.vibrate(Math.min(2000, Math.max(20, ms)));
                sendJson(out, 200, "{\"ok\":true,\"ms\":" + ms + "}");
            } else if (path.equals("/ir")) {
                int freq = qs.containsKey("freq") ? Integer.parseInt(qs.get("freq")) : 38000;
                String patStr = qs.get("pattern");
                if (patStr == null && body.trim().startsWith("{")) {
                    JSONObject obj = new JSONObject(body);
                    freq = obj.optInt("freq", freq);
                    patStr = obj.optString("pattern", "");
                }
                if (patStr == null || patStr.trim().isEmpty()) {
                    sendJson(out, 400, "{\"ok\":false,\"error\":\"pattern required\"}");
                } else {
                    String[] sp = patStr.split(",");
                    int[] pat = new int[sp.length];
                    for (int i = 0; i < sp.length; i++) pat[i] = Integer.parseInt(sp[i].trim());
                    boolean ok = sendIr(freq, pat);
                    sendJson(out, ok ? 200 : 500, "{\"ok\":" + ok + ",\"freq\":" + freq + ",\"pulses\":" + pat.length + "}");
                }
            } else if (path.equals("/ota/info")) {
                sendJson(out, 200, "{\"ok\":true,\"package\":\"com.aios.eye\",\"version\":\"1.1.0\",\"adb_tcp\":5555,\"wifi_ip\":\"" + getWifiIp() + "\"}");
            } else if (path.equals("/ota/pull")) {
                String apkUrl = qs.containsKey("url") ? qs.get("url") : "http://192.168.8.222:8100/api/eye/ota.apk";
                if (body.trim().startsWith("{")) {
                    try {
                        String u = new JSONObject(body).optString("url", "");
                        if (!u.isEmpty()) apkUrl = u;
                    } catch (Exception ignored) {}
                }
                try {
                    File dst = new File(getExternalCacheDir() != null ? getExternalCacheDir() : getCacheDir(), "aios-eye-ota.apk");
                    HttpURLConnection conn = (HttpURLConnection) new URL(apkUrl).openConnection();
                    conn.setConnectTimeout(5000);
                    conn.setReadTimeout(15000);
                    InputStream is = conn.getInputStream();
                    FileOutputStream fos = new FileOutputStream(dst);
                    byte[] buf = new byte[8192];
                    int n;
                    long total = 0;
                    while ((n = is.read(buf)) > 0) {
                        fos.write(buf, 0, n);
                        total += n;
                    }
                    fos.close();
                    is.close();
                    dst.setReadable(true, false);
                    Intent inst = new Intent(Intent.ACTION_VIEW);
                    inst.setDataAndType(Uri.fromFile(dst), "application/vnd.android.package-archive");
                    inst.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    startActivity(inst);
                    sendJson(out, 200, "{\"ok\":true,\"staged_bytes\":" + total + ",\"path\":\"" + dst.getAbsolutePath() + "\"}");
                } catch (Exception e) {
                    sendJson(out, 500, "{\"ok\":false,\"error\":\"" + String.valueOf(e.getMessage()).replace("\"", "'") + "\"}");
                }
            } else {
                sendJson(out, 404, "{\"ok\":false,\"error\":\"not found\"}");
            }
        } catch (Exception ignored) {
        } finally {
            try { sock.close(); } catch (Exception ignored) {}
        }
    }

    private void sendJson(OutputStream out, int code, String json) throws IOException {
        byte[] b = json.getBytes("UTF-8");
        String hdr = "HTTP/1.1 " + code + " OK\r\nContent-Type: application/json; charset=utf-8\r\nCache-Control: no-store\r\nContent-Length: " + b.length + "\r\nConnection: close\r\n\r\n";
        out.write(hdr.getBytes("US-ASCII"));
        out.write(b);
        out.flush();
    }
}
