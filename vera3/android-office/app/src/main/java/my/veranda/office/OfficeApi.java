package my.veranda.office;

import android.webkit.CookieManager;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;

final class OfficeApi {
    static final String ORIGIN = "https://dima.veranda.my";
    static final class Failure extends IOException {
        final int status;
        Failure(int status) { super("HTTP " + status); this.status = status; }
    }
    static String segment(String value) {
        try { return URLEncoder.encode(value, "UTF-8").replace("+", "%20"); }
        catch (UnsupportedEncodingException impossible) { throw new AssertionError(impossible); }
    }
    static JSONObject list() throws Exception {
        return new JSONObject(request("/office/hourly/mobile", null));
    }
    static void answer(String room, String task, long qid, String text) throws Exception {
        request("/tasks/" + segment(room) + "/" + segment(task) + "/answer",
                "require_open=true&qid=" + qid + "&text=" + segment(text));
    }
    private static String request(String path, String form) throws Exception {
        HttpURLConnection connection = (HttpURLConnection) new URL(ORIGIN + path).openConnection();
        connection.setInstanceFollowRedirects(false);
        connection.setConnectTimeout(4000);
        connection.setReadTimeout(4000);
        String cookie = CookieManager.getInstance().getCookie(ORIGIN);
        if (cookie != null) connection.setRequestProperty("Cookie", cookie);
        connection.setRequestProperty("User-Agent", "VeraOffice-Android/0.1");
        java.util.Timer deadline = new java.util.Timer(true);
        deadline.schedule(new java.util.TimerTask() {
            @Override public void run() { connection.disconnect(); }
        }, 9000);
        try {
            if (form != null) {
                connection.setRequestMethod("POST");
                connection.setRequestProperty("Origin", ORIGIN);
                connection.setRequestProperty("Content-Type", "application/x-www-form-urlencoded");
                connection.setDoOutput(true);
                try (OutputStream out = connection.getOutputStream()) {
                    out.write(form.getBytes(StandardCharsets.UTF_8));
                }
            }
            int status = connection.getResponseCode();
            if (status != 200) throw new Failure(status);
            try (InputStream in = connection.getInputStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
                byte[] buffer = new byte[4096];
                int count;
                while ((count = in.read(buffer)) != -1) {
                    if (out.size() + count > 1024 * 1024) throw new IOException("Response too large");
                    out.write(buffer, 0, count);
                }
                return out.toString(StandardCharsets.UTF_8.name());
            }
        } finally { deadline.cancel(); connection.disconnect(); }
    }
}
