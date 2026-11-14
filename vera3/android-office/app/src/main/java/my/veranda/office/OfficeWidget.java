package my.veranda.office;

import android.app.PendingIntent;
import android.appwidget.*;
import android.content.*;
import android.net.Uri;
import android.widget.RemoteViews;
import org.json.*;

public final class OfficeWidget extends AppWidgetProvider {
    static final String PREFS = "office_snapshot";
    private static final Object CACHE_LOCK = new Object();
    private static long generation;
    static void clear(Context context) {
        synchronized (CACHE_LOCK) {
            generation++;
            context.getSharedPreferences(PREFS, 0).edit().clear().apply();
        }
        render(context);
    }
    static void refresh(Context context) {
        final long started;
        synchronized (CACHE_LOCK) { started = generation; }
        try {
            JSONObject data = OfficeApi.list();
            if (data.optInt("schema") != 1 || data.optJSONArray("tasks") == null)
                throw new JSONException("Unsupported Office response");
            synchronized (CACHE_LOCK) {
                if (generation != started) return;
            context.getSharedPreferences(PREFS, 0).edit().putString("data", data.toString())
                .putLong("at", System.currentTimeMillis()).remove("error").apply();
            }
        } catch (Exception error) {
            synchronized (CACHE_LOCK) {
                if (generation != started) return;
            boolean unauthorized = error instanceof OfficeApi.Failure && ((OfficeApi.Failure) error).status == 401;
            android.content.SharedPreferences.Editor edit = context.getSharedPreferences(PREFS, 0).edit();
            if (unauthorized) edit.remove("data").remove("at");
            edit.putString("error", unauthorized ? "Войдите в Vera Office" : "Нет обновления · данные могут устареть").apply();
            }
        }
        render(context);
    }
    static PendingIntent open(Context context, String task) {
        Intent intent = new Intent(context, OfficeActivity.class);
        intent.setData(Uri.parse("vera-office://task/" + OfficeApi.segment(task)));
        intent.putExtra("task", task);
        return PendingIntent.getActivity(context, 0, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }
    static void render(Context context) {
        AppWidgetManager manager = AppWidgetManager.getInstance(context);
        int[] ids = manager.getAppWidgetIds(new ComponentName(context, OfficeWidget.class));
        android.content.SharedPreferences prefs = context.getSharedPreferences(PREFS, 0);
        for (int widgetId : ids) {
        int height = manager.getAppWidgetOptions(widgetId).getInt(AppWidgetManager.OPTION_APPWIDGET_MIN_HEIGHT, 200);
        int visibleRows = Math.max(1, Math.min(5, (height - 104) / 48));
        RemoteViews views = new RemoteViews(context.getPackageName(), R.layout.widget);
        views.setOnClickPendingIntent(R.id.header, open(context, ""));
        views.removeAllViews(R.id.rows);
        String state = prefs.getString("error", "");
        long at = prefs.getLong("at", 0);
        if (at > 0) state += " · " + android.text.format.DateFormat.format("dd.MM HH:mm", at);
        try {
            JSONArray cards = new JSONObject(prefs.getString("data", "{}")).optJSONArray("tasks");
            if (cards == null) state = "Откройте приложение и войдите";
            else {
                int size = Math.min(cards.length(), visibleRows);
                for (int i = 0; i < size; i++) {
                    JSONObject card = cards.getJSONObject(i);
                    RemoteViews row = new RemoteViews(context.getPackageName(), R.layout.row);
                    String marker = card.isNull("question") ? "" : "Ответ нужен · ";
                    row.setTextViewText(R.id.row, marker + card.getString("title") + "\n" + card.getString("status"));
                    row.setOnClickPendingIntent(R.id.row, open(context, card.getString("id")));
                    views.addView(R.id.rows, row);
                }
                if (cards.length() == 0) state = "Открытых задач нет" + state;
                if (cards.length() > size) state = "Ещё " + (cards.length() - size) + " в приложении" + state;
            }
        } catch (JSONException error) { state = "Откройте приложение для обновления"; }
        views.setTextViewText(R.id.state, state);
        manager.updateAppWidget(widgetId, views);
        }
    }
    @Override public void onAppWidgetOptionsChanged(Context context, AppWidgetManager manager,
            int widgetId, android.os.Bundle options) { render(context); }
    @Override public void onUpdate(Context context, AppWidgetManager manager, int[] ids) {
        render(context);
        RefreshJob.schedule(context);
    }
}
