package com.fnmedia.dmoverlay;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.graphics.PixelFormat;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.Log;
import android.view.Gravity;
import android.view.WindowManager;

import org.json.JSONObject;

import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** 悬浮窗服务：每秒问一次服务端"现在放什么"，把弹幕画在视频上面。 */
public class OverlayService extends Service {
    private static final String TAG = "DmOverlay";
    private static final int NOTI_ID = 0x0D1;
    private static final String CHANNEL = "dm_overlay";

    private WindowManager wm;
    private OverlayView view;
    private Handler ui;
    private ExecutorService io;
    private volatile boolean running;
    private String base = "";
    private String overrideTitle = "";
    private int overrideEpisode;
    private double offset;
    private float size;
    private int alpha;
    private String lastKey = "";

    @Override
    public void onCreate() {
        super.onCreate();
        ui = new Handler(Looper.getMainLooper());
        io = Executors.newFixedThreadPool(2);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null) return START_NOT_STICKY;
        if ("stop".equals(intent.getAction())) {
            stopSelf();
            return START_NOT_STICKY;
        }
        base = intent.getStringExtra("base");
        overrideTitle = intent.getStringExtra("title");
        overrideEpisode = intent.getIntExtra("episode", 0);
        offset = intent.getDoubleExtra("offset", 0);
        size = intent.getFloatExtra("size", 44f);
        alpha = intent.getIntExtra("alpha", 235);
        if (base == null || base.trim().isEmpty()) base = "http://127.0.0.1:5666";
        base = base.trim().replaceAll("/+$", "");
        startForegroundSafe();
        if (!running) {
            running = true;
            attachOverlay();
            new Thread(new Runnable() {
                @Override
                public void run() {
                    pollLoop();
                }
            }, "dm-poll").start();
        } else {
            applyConfig();
        }
        return START_STICKY;
    }

    private void startForegroundSafe() {
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationChannel ch = new NotificationChannel(CHANNEL, "弹幕浮层", NotificationManager.IMPORTANCE_LOW);
            nm.createNotificationChannel(ch);
        }
        PendingIntent pi = PendingIntent.getActivity(this, 0,
                new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, CHANNEL) : new Notification.Builder(this);
        Notification n = b.setContentTitle("弹幕浮层运行中")
                .setContentText(base)
                .setSmallIcon(android.R.drawable.ic_menu_view)
                .setContentIntent(pi)
                .setOngoing(true)
                .build();
        startForeground(NOTI_ID, n);
    }

    private void attachOverlay() {
        wm = (WindowManager) getSystemService(Context.WINDOW_SERVICE);
        view = new OverlayView(this);
        applyConfig();
        int type = Build.VERSION.SDK_INT >= 26
                ? WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                : WindowManager.LayoutParams.TYPE_PHONE;
        WindowManager.LayoutParams lp = new WindowManager.LayoutParams(
                WindowManager.LayoutParams.MATCH_PARENT,
                WindowManager.LayoutParams.MATCH_PARENT,
                type,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                        | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                        | WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
                PixelFormat.TRANSLUCENT);
        lp.gravity = Gravity.TOP | Gravity.START;
        try {
            wm.addView(view, lp);
            Log.i(TAG, "overlay attached");
        } catch (Exception e) {
            Log.e(TAG, "addView failed", e);
            stopSelf();
        }
    }

    private void applyConfig() {
        if (view == null) return;
        ui.post(new Runnable() {
            @Override
            public void run() {
                view.setOffset(offset);
                view.setTextSize(size);
                view.setTextAlpha(alpha);
            }
        });
    }

    private void pollLoop() {
        while (running) {
            try {
                String body = Net.get(base + "/v/api/ext/danmaku/now", 3000);
                JSONObject root = new JSONObject(body);
                JSONObject d = root.optJSONObject("data");
                String title = overrideTitle;
                int season = 0, episode = overrideEpisode;
                double position = 0;
                boolean playing = false;
                if (title == null || title.isEmpty()) {
                    if (d == null || d.optString("title", "").isEmpty()) {
                        Thread.sleep(1000);
                        continue;
                    }
                    title = d.optString("title");
                    season = d.optInt("season", 0);
                    episode = d.optInt("episode", 0);
                    position = d.optDouble("position", 0);
                    playing = d.optBoolean("playing", false);
                }
                final String t = title;
                final int e = episode;
                String key = t + "|" + episode;
                if (!key.equals(lastKey)) {
                    lastKey = key;
                    Log.i(TAG, "playing " + t + " ep=" + episode);
                    final List<Danmaku> ignoredList = null;
                    io.execute(new Runnable() {
                        @Override
                        public void run() {
                            final List<Danmaku> list = Danmaku.fetch(base, t, 0, e);
                            Log.i(TAG, "fetched " + list.size() + " danmaku for " + t + "/" + e);
                            ui.post(new Runnable() {
                                @Override
                                public void run() {
                                    view.setItems(list);
                                }
                            });
                        }
                    });
                }
                final double p = position;
                final boolean pl = playing;
                ui.post(new Runnable() {
                    @Override
                    public void run() {
                        view.setPosition(p, pl);
                    }
                });
            } catch (Exception e) {
                Log.w(TAG, "poll failed: " + e);
            }
            try {
                Thread.sleep(1000);
            } catch (InterruptedException ignored) {
                return;
            }
        }
    }

    @Override
    public void onDestroy() {
        running = false;
        if (view != null && wm != null) {
            try {
                wm.removeView(view);
            } catch (Exception ignored) {
            }
            view = null;
        }
        if (io != null) io.shutdownNow();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
