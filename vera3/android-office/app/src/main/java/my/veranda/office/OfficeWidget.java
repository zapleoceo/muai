package my.veranda.office;

import android.app.PendingIntent;
import android.appwidget.*;
import android.content.*;
import android.net.Uri;
import android.widget.RemoteViews;
import org.json.*;

public final class OfficeWidget extends AppWidgetProvider {
    static final String PREFS = "office_snapshot";
    private static final SnapshotGate GATE = new SnapshotGate();
    static void clear(Context context) {
        GATE.invalidate(() -> {
            context.getSharedPreferences(PREFS, 0).edit().clear().apply();
            render(context);
        });
    }
    static void refresh(Context context) {
        final long started = GATE.start();
        try {
            JSONObject data = OfficeApi.list();
            if (data.optInt("schema") != 1 || data.optJSONArray("tasks") == null)
                throw new JSONException("Unsupported Office response");
            GATE.publish(started, () -> {
                context.getSharedPreferences(PREFS, 0).edit().putString("data", data.toString())
                    .putLong("at", System.currentTimeMillis()).remove("error").apply();
                render(context);
            });
        } catch (Exception error) {
            GATE.publish(started, () -> {
                boolean unauthorized = error instanceof OfficeApi.Failure && ((OfficeApi.Failure) error).status == 401;
                if (unauthorized) { clear(context); return; }
                context.getSharedPreferences(PREFS, 0).edit()
                    .putString("error", "Нет обновления · данные могут устареть").apply();
                render(context);
            });
        }
    }
    static PendingIntent open(Context context, String room, String task) {
        Intent intent = new Intent(context, OfficeActivity.class);
        intent.setData(Uri.parse("vera-office://task/" + OfficeApi.segment(room) + "/" + OfficeApi.segment(task)));
        intent.putExtra("task", task);
        intent.putExtra("room", room);
        return PendingIntent.getActivity(context, 0, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }
    static void render(Context context) {
        GATE.read(() -> renderLocked(context));
    }
    private static void renderLocked(Context context) {
        AppWidgetManager manager = AppWidgetManager.getInstance(context);
        int[] ids = manager.getAppWidgetIds(new ComponentName(context, OfficeWidget.class));
        android.content.SharedPreferences prefs = context.getSharedPreferences(PREFS, 0);
        for (int widgetId : ids) {
        int height = manager.getAppWidgetOptions(widgetId).getInt(AppWidgetManager.OPTION_APPWIDGET_MIN_HEIGHT, 200);
        int visibleRows = Math.max(1, Math.min(5, (height - 104) / 48));
        RemoteViews views = new RemoteViews(context.getPackageName(), R.layout.widget);
        views.setOnClickPendingIntent(R.id.header, open(context, "", ""));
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
                    row.setOnClickPendingIntent(R.id.row, open(context, card.getString("room"), card.getString("id")));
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
