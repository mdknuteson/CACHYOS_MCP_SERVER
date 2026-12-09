package com.aios.eye;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;

public class MainActivity extends Activity {
    private static final String COCKPIT_VISION_URL = "http://192.168.8.222:8100/api/eye/see";
    private static final int REQ_PERMS = 42;
    private static final String[] RUNTIME_PERMS = {
            android.Manifest.permission.CAMERA,
            android.Manifest.permission.RECORD_AUDIO,
            android.Manifest.permission.ACCESS_FINE_LOCATION,
            android.Manifest.permission.ACCESS_COARSE_LOCATION,
            android.Manifest.permission.BODY_SENSORS
    };

    private TextView statusView;
    private TextView visionView;
    private TextView headerView;
    private ImageView previewView;
    private final Handler uiHandler = new Handler(Looper.getMainLooper());
    private boolean oledDim = false;
    private volatile boolean visionBusy = false;

    private final Runnable ticker = new Runnable() {
        @Override
        public void run() {
            EyeService svc = EyeService.INSTANCE;
            if (svc != null) {
                JSONObject st = svc.buildStatusJson();
                JSONObject s = st.optJSONObject("sensors");
                JSONObject b = st.optJSONObject("battery");
                JSONObject c = st.optJSONObject("camera");
                JSONObject n = st.optJSONObject("network");

                String ip = n != null ? n.optString("wifi_ip", "") : "";
                headerView.setText("AI_OS EYE OS v1.1 · " + (ip.isEmpty() ? "USB" : ip) + ":" + EyeService.PORT);

                StringBuilder sb = new StringBuilder();
                if (c != null) {
                    sb.append("EYE     : CAM ").append(c.optInt("active_id"))
                      .append(" (").append(c.optString("facing")).append(")  FRAMES ")
                      .append(c.optLong("frames")).append("  TORCH ").append(c.optBoolean("torch") ? "ON" : "OFF").append("\n");
                }
                if (s != null) {
                    sb.append("LIGHT   : ").append(s.optString("light_lux", "--")).append(" lux   PROX ")
                      .append(s.optString("proximity_cm", "--")).append(" cm   UV ").append(s.optString("uv_index", "--")).append("\n");
                    sb.append("BARO    : ").append(s.optString("pressure_hpa", "--")).append(" hPa   COMPASS ")
                      .append(s.optString("compass_deg", "--")).append(" deg\n");
                    sb.append("ACCEL   : ").append(s.optString("accel", "--")).append("\n");
                    sb.append("GRIP    : ").append(s.optString("grip", "--")).append("   STEPS ")
                      .append(s.optString("steps", "--")).append("   IR ").append(st.optBoolean("has_ir") ? "READY" : "NO").append("\n");
                }
                if (b != null) {
                    double tempF = b.optDouble("temp_c") * 9.0 / 5.0 + 32.0;
                    sb.append("POWER   : ").append(b.optInt("level_pct")).append("%  ")
                      .append(b.optInt("voltage_mv")).append(" mV  ")
                      .append(String.format(java.util.Locale.US, "%.1f", tempF)).append(" F  (").append(b.optString("plugged")).append(")");
                }
                statusView.setText(sb.toString());

                if (!oledDim) {
                    byte[] jpg = svc.getLatestJpeg();
                    if (jpg != null && jpg.length > 0) {
                        Bitmap bmp = BitmapFactory.decodeByteArray(jpg, 0, jpg.length);
                        if (bmp != null) previewView.setImageBitmap(bmp);
                    }
                }
            }
            uiHandler.postDelayed(this, 600);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addFlags(
                WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON
                | WindowManager.LayoutParams.FLAG_DISMISS_KEYGUARD
                | WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED);
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_FULLSCREEN
                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);

        requestRuntimePerms();
        Intent svc = new Intent(this, EyeService.class);
        if (Build.VERSION.SDK_INT >= 26) {
            startForegroundService(svc);
        } else {
            startService(svc);
        }

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.parseColor("#080C14"));
        root.setPadding(28, 36, 28, 28);

        headerView = new TextView(this);
        headerView.setText("AI_OS EYE OS v1.1 · STARTING...");
        headerView.setTextColor(Color.parseColor("#38BDF8"));
        headerView.setTextSize(18f);
        headerView.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        headerView.setPadding(0, 0, 0, 14);
        root.addView(headerView);

        previewView = new ImageView(this);
        previewView.setBackgroundColor(Color.parseColor("#0D121C"));
        previewView.setScaleType(ImageView.ScaleType.FIT_CENTER);
        LinearLayout.LayoutParams pvLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 0, 1.0f);
        root.addView(previewView, pvLp);

        visionView = new TextView(this);
        visionView.setText("AI VISION READY · Tap SEE to inspect and speak what is in view.");
        visionView.setTextColor(Color.parseColor("#34D399"));
        visionView.setBackgroundColor(Color.parseColor("#0D121C"));
        visionView.setTextSize(14f);
        visionView.setPadding(22, 16, 22, 16);
        LinearLayout.LayoutParams vvLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        vvLp.topMargin = 14;
        root.addView(visionView, vvLp);

        statusView = new TextView(this);
        statusView.setTextColor(Color.parseColor("#EAF0FB"));
        statusView.setBackgroundColor(Color.parseColor("#141E30"));
        statusView.setTextSize(12.5f);
        statusView.setTypeface(Typeface.MONOSPACE);
        statusView.setPadding(22, 18, 22, 18);
        LinearLayout.LayoutParams stLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        stLp.topMargin = 12;
        root.addView(statusView, stLp);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams rLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        rLp.topMargin = 14;

        row.addView(makeBtn("SEE", "#34D399", "#124236", v -> triggerVision()));
        row.addView(makeBtn("REAR", "#38BDF8", "#1D2C47", v -> { if (EyeService.INSTANCE != null) EyeService.INSTANCE.switchCamera(0); }));
        row.addView(makeBtn("FRONT", "#38BDF8", "#1D2C47", v -> { if (EyeService.INSTANCE != null) EyeService.INSTANCE.switchCamera(1); }));
        row.addView(makeBtn("TORCH", "#38BDF8", "#1D2C47", v -> { if (EyeService.INSTANCE != null) EyeService.INSTANCE.setTorch(!EyeService.INSTANCE.isTorchOn()); }));
        row.addView(makeBtn("OLED", "#38BDF8", "#1D2C47", v -> toggleDim()));
        root.addView(row, rLp);

        setContentView(root);
    }

    private void triggerVision() {
        if (visionBusy) return;
        visionBusy = true;
        visionView.setTextColor(Color.parseColor("#38BDF8"));
        visionView.setText("AI VISION · Analyzing live frame...");
        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                conn = (HttpURLConnection) new URL(COCKPIT_VISION_URL).openConnection();
                conn.setRequestMethod("POST");
                conn.setConnectTimeout(5000);
                conn.setReadTimeout(25000);
                conn.setDoOutput(true);
                conn.setRequestProperty("Content-Type", "application/json");
                byte[] body = "{\"speak\":true}".getBytes("UTF-8");
                OutputStream os = conn.getOutputStream();
                os.write(body);
                os.close();
                int code = conn.getResponseCode();
                BufferedReader br = new BufferedReader(new InputStreamReader(
                        code >= 200 && code < 400 ? conn.getInputStream() : conn.getErrorStream(), "UTF-8"));
                StringBuilder resp = new StringBuilder();
                String line;
                while ((line = br.readLine()) != null) resp.append(line);
                br.close();
                JSONObject obj = new JSONObject(resp.toString());
                final boolean ok = obj.optBoolean("ok", false);
                final String msg = ok
                        ? obj.optString("vision", "(no description)") + "  [" + obj.optString("model", "vision") + " · " + obj.optInt("latency_ms", 0) + "ms]"
                        : "Vision error: " + obj.optString("error", "HTTP " + code);
                uiHandler.post(() -> {
                    visionView.setTextColor(Color.parseColor(ok ? "#34D399" : "#F87171"));
                    visionView.setText(msg);
                });
            } catch (Exception e) {
                final String err = "Vision unreachable: " + e.getMessage();
                uiHandler.post(() -> {
                    visionView.setTextColor(Color.parseColor("#F87171"));
                    visionView.setText(err);
                });
            } finally {
                if (conn != null) conn.disconnect();
                visionBusy = false;
            }
        }).start();
    }

    private Button makeBtn(String label, String fgHex, String bgHex, View.OnClickListener l) {
        Button b = new Button(this);
        b.setText(label);
        b.setTextColor(Color.parseColor(fgHex));
        b.setBackgroundColor(Color.parseColor(bgHex));
        b.setTextSize(12f);
        b.setOnClickListener(l);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1.0f);
        lp.leftMargin = 6;
        lp.rightMargin = 6;
        b.setLayoutParams(lp);
        return b;
    }

    private void toggleDim() {
        oledDim = !oledDim;
        WindowManager.LayoutParams lp = getWindow().getAttributes();
        lp.screenBrightness = oledDim ? 0.01f : 0.65f;
        getWindow().setAttributes(lp);
        previewView.setVisibility(oledDim ? View.INVISIBLE : View.VISIBLE);
    }

    @Override
    protected void onResume() {
        super.onResume();
        uiHandler.post(ticker);
    }

    @Override
    protected void onPause() {
        uiHandler.removeCallbacks(ticker);
        super.onPause();
    }

    private void requestRuntimePerms() {
        if (Build.VERSION.SDK_INT < 23) return;
        java.util.List<String> need = new java.util.ArrayList<>();
        for (String perm : RUNTIME_PERMS) {
            if (checkSelfPermission(perm) != PackageManager.PERMISSION_GRANTED) need.add(perm);
        }
        if (!need.isEmpty()) {
            requestPermissions(need.toArray(new String[0]), REQ_PERMS);
        }
    }

    @Override
    public void onRequestPermissionsResult(int req, String[] perms, int[] results) {
        super.onRequestPermissionsResult(req, perms, results);
        if (req != REQ_PERMS) return;
        boolean camOk = checkSelfPermission(android.Manifest.permission.CAMERA)
                == PackageManager.PERMISSION_GRANTED;
        EyeService svc = EyeService.INSTANCE;
        if (camOk && svc != null) {
            svc.switchCamera(svc.getActiveCamId());
        }
    }
}
