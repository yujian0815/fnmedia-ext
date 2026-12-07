package com.fnmedia.dmoverlay;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.util.Log;
import android.view.View;

import java.util.ArrayList;
import java.util.List;

/** 自绘弹幕层：滚动/顶部/底部，车道避让，文本描边。 */
public class OverlayView extends View {
    private static final String TAG = "DmOverlay";
    private static final float TRAVEL_SEC = 9f;

    private final Paint stroke = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint fill = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final List<Danmaku> items = new ArrayList<>();
    private final List<Active> active = new ArrayList<>();
    private double pos;
    private boolean playing = true;
    private long lastFrameMs;
    private float textSize = 44f;
    private int textAlpha = 235;
    private double offsetSec;

    private static final class Active {
        final Danmaku d;
        final float width;
        final float laneY;
        final long bornMs;
        final boolean fixed;
        final int mode;

        Active(Danmaku d, float width, float laneY, long bornMs, boolean fixed, int mode) {
            this.d = d;
            this.width = width;
            this.laneY = laneY;
            this.bornMs = bornMs;
            this.fixed = fixed;
            this.mode = mode;
        }
    }

    public OverlayView(Context c) {
        super(c);
        stroke.setStyle(Paint.Style.STROKE);
        stroke.setStrokeWidth(4f);
        stroke.setColor(0xC0000000);
        fill.setStyle(Paint.Style.FILL);
        setTextSize(textSize);
        setBackgroundColor(Color.TRANSPARENT);
    }

    public void setItems(List<Danmaku> list) {
        synchronized (items) {
            items.clear();
            if (list != null) items.addAll(list);
            java.util.Collections.sort(items, new java.util.Comparator<Danmaku>() {
                @Override
                public int compare(Danmaku a, Danmaku b) {
                    return Double.compare(a.time, b.time);
                }
            });
        }
        synchronized (active) {
            active.clear();
        }
        postInvalidateOnAnimation();
    }

    public int itemCount() {
        synchronized (items) {
            return items.size();
        }
    }

    /** posSec 目前播放位置；playing=false 时冻结画面。 */
    public void setPosition(double posSec, boolean isPlaying) {
        this.pos = posSec;
        this.playing = isPlaying;
        postInvalidateOnAnimation();
    }

    public void setOffset(double sec) {
        this.offsetSec = sec;
    }

    public void setTextSize(float px) {
        this.textSize = px;
        fill.setTextSize(px);
        stroke.setTextSize(px);
        fill.setFakeBoldText(true);
        stroke.setFakeBoldText(true);
        postInvalidateOnAnimation();
    }

    public void setTextAlpha(int a) {
        this.textAlpha = Math.max(40, Math.min(255, a));
        postInvalidateOnAnimation();
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        long now = System.currentTimeMillis();
        if (lastFrameMs == 0) lastFrameMs = now;
        float dt = Math.min(0.2f, (now - lastFrameMs) / 1000f);
        lastFrameMs = now;
        if (playing) pos += dt;

        double p = pos + offsetSec;
        float w = getWidth();
        float h = getHeight();
        if (w <= 0 || h <= 0) {
            postInvalidateOnAnimation();
            return;
        }
        int laneH = (int) (textSize * 1.32f);
        int maxLanes = Math.max(1, (int) (h * 0.72f / laneH));

        List<Danmaku> due = new ArrayList<>();
        synchronized (items) {
            for (Danmaku d : items) {
                if (d.time > p + 0.8) break;
                if (d.time <= p && d.time > p - 0.45) due.add(d);
            }
        }
        for (Danmaku d : due) spawn(d, w, h, laneH, maxLanes, now);

        synchronized (active) {
            for (int i = active.size() - 1; i >= 0; i--) {
                Active a = active.get(i);
                float x;
                float y = a.laneY;
                if (a.fixed) {
                    x = (w - a.width) / 2f;
                    if ((now - a.bornMs) / 1000f > 4.2f) {
                        active.remove(i);
                        continue;
                    }
                } else {
                    float travel = w + a.width;
                    float speed = travel / TRAVEL_SEC;
                    x = w - (now - a.bornMs) / 1000f * speed;
                    if (x + a.width < 0) {
                        active.remove(i);
                        continue;
                    }
                }
                fill.setColor(a.d.color);
                fill.setAlpha(textAlpha);
                canvas.drawText(a.d.text, x, y, stroke);
                canvas.drawText(a.d.text, x, y, fill);
            }
        }
        postInvalidateOnAnimation();
    }

    private void spawn(Danmaku d, float w, float h, int laneH, int maxLanes, long now) {
        fill.setTextSize(textSize);
        float tw = fill.measureText(d.text) + 8f;
        boolean fixed = d.mode == 4 || d.mode == 5;
        float y;
        synchronized (active) {
            if (fixed) {
                y = d.mode == 5 ? (0.06f * h + textSize) : (0.92f * h);
                active.add(new Active(d, tw, y, now, true, d.mode));
                return;
            }
            // 选车道：同一车道上一行必须已经"走进去"，避免右侧重叠
            boolean[] used = new boolean[maxLanes];
            for (Active a : active) {
                if (a.fixed) continue;
                int lane = Math.round((a.laneY - textSize) / laneH);
                if (lane < 0 || lane >= maxLanes) continue;
                float travel = w + a.width;
                float speed = travel / TRAVEL_SEC;
                float rightEdge = w + a.width - (now - a.bornMs) / 1000f * speed;
                if (rightEdge + textSize * 0.6f > w) used[lane] = true;
            }
            int lane = -1;
            for (int i = 0; i < maxLanes; i++) {
                if (!used[i]) {
                    lane = i;
                    break;
                }
            }
            if (lane < 0) lane = (int) (Math.random() * maxLanes);
            y = (lane + 1) * laneH;
            active.add(new Active(d, tw, y, now, false, d.mode));
        }
    }
}
