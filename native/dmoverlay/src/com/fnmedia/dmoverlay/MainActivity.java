package com.fnmedia.dmoverlay;

import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.TextView;
import android.widget.Toast;

/** 配置页：服务端地址、字幕偏移、字号、透明度、启动/停止浮层。 */
public class MainActivity extends Activity {
    private SharedPreferences sp;
    private EditText etBase, etTitle, etEp;
    private TextView tvStatus, tvOffset, tvSize, tvAlpha;
    private SeekBar sbOffset, sbSize, sbAlpha;
    private int offset, size, alpha;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        sp = getSharedPreferences("dm", MODE_PRIVATE);
        offset = sp.getInt("offset", 0);
        size = sp.getInt("size", 44);
        alpha = sp.getInt("alpha", 235);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (16 * getResources().getDisplayMetrics().density);
        root.setPadding(pad, pad, pad, pad);

        root.addView(label("服务端地址（形如 http://192.168.31.168:5666）"));
        etBase = new EditText(this);
        etBase.setText(sp.getString("base", "http://192.168.31.168:5666"));
        etBase.setSingleLine(true);
        root.addView(etBase);

        root.addView(label("片名覆盖（留空 = 自动取服务端当前播放）"));
        etTitle = new EditText(this);
        etTitle.setHint("例如：庆余年");
        etTitle.setSingleLine(true);
        root.addView(etTitle);

        root.addView(label("集号覆盖（0 = 自动）"));
        etEp = new EditText(this);
        etEp.setInputType(android.text.InputType.TYPE_CLASS_NUMBER);
        etEp.setSingleLine(true);
        root.addView(etEp);

        tvOffset = label("");
        root.addView(tvOffset);
        sbOffset = new SeekBar(this);
        sbOffset.setMax(30);
        sbOffset.setProgress(offset + 15);
        sbOffset.setOnSeekBarChangeListener(new SimpleSeek() {
            @Override
            public void onProgressChanged(SeekBar s, int p, boolean u) {
                offset = p - 15;
                tvOffset.setText("弹幕时间偏移：" + offset + " 秒（正数=弹幕晚出现）");
            }
        });
        root.addView(sbOffset);
        tvOffset.setText("弹幕时间偏移：" + offset + " 秒（正数=弹幕晚出现）");

        tvSize = label("");
        root.addView(tvSize);
        sbSize = new SeekBar(this);
        sbSize.setMax(48);
        sbSize.setProgress(Math.max(0, Math.min(48, size - 24)));
        sbSize.setOnSeekBarChangeListener(new SimpleSeek() {
            @Override
            public void onProgressChanged(SeekBar s, int p, boolean u) {
                size = 24 + p;
                tvSize.setText("字号：" + size);
            }
        });
        root.addView(sbSize);
        tvSize.setText("字号：" + size);

        tvAlpha = label("");
        root.addView(tvAlpha);
        sbAlpha = new SeekBar(this);
        sbAlpha.setMax(215);
        sbAlpha.setProgress(Math.max(0, Math.min(215, alpha - 40)));
        sbAlpha.setOnSeekBarChangeListener(new SimpleSeek() {
            @Override
            public void onProgressChanged(SeekBar s, int p, boolean u) {
                alpha = 40 + p;
                tvAlpha.setText("不透明度：" + (alpha * 100 / 255) + "%");
            }
        });
        root.addView(sbAlpha);
        tvAlpha.setText("不透明度：" + (alpha * 100 / 255) + "%");

        Button grant = new Button(this);
        grant.setText("① 授予悬浮窗权限");
        grant.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                Intent i = new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:" + getPackageName()));
                try {
                    startActivity(i);
                } catch (Exception e) {
                    startActivity(new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION));
                }
            }
        });
        root.addView(grant);

        Button start = new Button(this);
        start.setText("② 启动弹幕浮层");
        start.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startOverlay();
            }
        });
        root.addView(start);

        Button stop = new Button(this);
        stop.setText("停止浮层");
        stop.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                Intent i = new Intent(MainActivity.this, OverlayService.class).setAction("stop");
                startService(i);
                tvStatus.setText("已请求停止");
            }
        });
        root.addView(stop);

        tvStatus = label("等待操作");
        tvStatus.setTextColor(Color.DKGRAY);
        root.addView(tvStatus);

        ScrollView sv = new ScrollView(this);
        sv.addView(root);
        setContentView(sv);
    }

    private void startOverlay() {
        if (!canOverlay()) {
            tvStatus.setText("还没有悬浮窗权限，请先点 ① 授权");
            Toast.makeText(this, "请先授予悬浮窗权限", Toast.LENGTH_LONG).show();
            return;
        }
        sp.edit().putString("base", etBase.getText().toString().trim())
                .putInt("offset", offset).putInt("size", size).putInt("alpha", alpha).apply();
        int ep = 0;
        try {
            ep = Integer.parseInt(etEp.getText().toString().trim());
        } catch (Exception ignored) {
        }
        Intent i = new Intent(this, OverlayService.class)
                .putExtra("base", etBase.getText().toString().trim())
                .putExtra("title", etTitle.getText().toString().trim())
                .putExtra("episode", ep)
                .putExtra("offset", (double) offset)
                .putExtra("size", (float) size)
                .putExtra("alpha", alpha);
        if (Build.VERSION.SDK_INT >= 26) startForegroundService(i);
        else startService(i);
        tvStatus.setText("已启动：播放视频时弹幕会浮在画面上");
        Toast.makeText(this, "浮层已启动", Toast.LENGTH_SHORT).show();
    }

    private boolean canOverlay() {
        if (Build.VERSION.SDK_INT < 23) return true;
        return Settings.canDrawOverlays(this);
    }

    private TextView label(String s) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setPadding(0, (int) (10 * getResources().getDisplayMetrics().density), 0, 4);
        return t;
    }

    private abstract static class SimpleSeek implements SeekBar.OnSeekBarChangeListener {
        @Override
        public void onStartTrackingTouch(SeekBar s) {
        }

        @Override
        public void onStopTrackingTouch(SeekBar s) {
        }
    }
}
