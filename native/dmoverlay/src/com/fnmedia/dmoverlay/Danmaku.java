package com.fnmedia.dmoverlay;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** 一条弹幕。mode: 1 滚动, 4 底部, 5 顶部。 */
public final class Danmaku {
    public final double time;
    public final String text;
    public final int color;
    public final int mode;

    public Danmaku(double time, String text, int color, int mode) {
        this.time = time;
        this.text = text;
        this.color = color;
        this.mode = mode;
    }

    private static final Pattern D = Pattern.compile("<d p=\"([^\"]*)\"[^>]*>(.*?)</d>", Pattern.DOTALL);

    /** 解析 bilibili 兼容 XML：<d p="时间,模式,颜色,用户,...">文本</d> */
    public static List<Danmaku> parseXml(String xml) {
        List<Danmaku> out = new ArrayList<>();
        Matcher m = D.matcher(xml == null ? "" : xml);
        while (m.find()) {
            try {
                String[] p = m.group(1).split(",");
                double t = Double.parseDouble(p[0]);
                int mode = p.length > 1 ? Integer.parseInt(p[1].trim()) : 1;
                int color = p.length > 2 ? Integer.parseInt(p[2].trim()) : 0xFFFFFF;
                String text = unescape(m.group(2));
                if (text.isEmpty()) continue;
                out.add(new Danmaku(t, text, 0xFF000000 | (color & 0xFFFFFF), mode));
            } catch (Exception ignored) {
            }
        }
        return out;
    }

    private static String unescape(String s) {
        return s.replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", "\"").replace("&apos;", "'")
                .replace("&amp;", "&");
    }

    /** 通过 fnOS 反代取一次弹幕：先找剧集 id，再取评论。返回空列表表示没有。 */
    public static List<Danmaku> fetch(String base, String title, int season, int episode) {
        String epText = episode > 0 ? ("第" + episode + "集") : "";
        try {
            String q = "?name=" + java.net.URLEncoder.encode(title, "UTF-8")
                    + "&episode=" + java.net.URLEncoder.encode(epText, "UTF-8");
            JSONArray arr = new JSONArray(Net.get(base + "/v/danmaku/api/v2/fongmi/danmaku" + q, 15000));
            if (arr.length() == 0) return new ArrayList<>();
            String url = null;
            for (int i = 0; i < arr.length(); i++) {
                JSONObject o = arr.getJSONObject(i);
                String name = o.optString("name", "");
                if (url == null) url = o.optString("url", "");
                if (!epText.isEmpty() && name.contains(epText)) {
                    url = o.optString("url", "");
                    break;
                }
            }
            if (url == null || url.isEmpty()) return new ArrayList<>();
            String xml = Net.get(url, 20000);
            return parseXml(xml);
        } catch (Exception e) {
            return new ArrayList<>();
        }
    }
}
