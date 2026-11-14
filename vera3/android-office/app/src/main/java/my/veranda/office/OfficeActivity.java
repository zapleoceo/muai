package my.veranda.office;

import android.app.*;
import android.content.*;
import android.os.Bundle;
import android.view.WindowManager;
import android.widget.*;
import org.json.*;
import java.util.concurrent.*;

public final class OfficeActivity extends Activity {
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private LinearLayout content;
    private TextView status;
    private boolean busy;
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(24, 48, 24, 24);
        status = new TextView(this);
        root.addView(status);
        Button refresh = new Button(this); refresh.setText("Обновить");
        refresh.setOnClickListener(v -> load("", "")); root.addView(refresh);
        Button login = new Button(this); login.setText("Войти через Telegram");
        login.setOnClickListener(v -> startActivity(new Intent(this, LoginActivity.class))); root.addView(login);
        Button logout = new Button(this); logout.setText("Выйти и скрыть задачи на телефоне");
        logout.setOnClickListener(v -> {
            android.webkit.CookieManager.getInstance().removeAllCookies(ok -> {
                OfficeWidget.clear(this);
                OfficeWidget.render(this); content.removeAllViews(); status.setText("Вы вышли");
            });
        }); root.addView(logout);
        ScrollView scroll = new ScrollView(this);
        content = new LinearLayout(this); content.setOrientation(LinearLayout.VERTICAL);
        scroll.addView(content); root.addView(scroll); setContentView(root);
    }
    @Override public void onResume() {
        super.onResume();
        String selected = getIntent().getStringExtra("task");
        String selectedRoom = getIntent().getStringExtra("room");
        if (selectedRoom == null) selectedRoom = "";
        getIntent().removeExtra("room");
        getIntent().removeExtra("task");
        load(selected == null ? "" : selected, selectedRoom);
    }
    private void load(String selected, String selectedRoom) {
        if (busy) return;
        busy = true; status.setText("Обновляю…");
        worker.execute(() -> {
            OfficeWidget.refresh(getApplicationContext());
            runOnUiThread(() -> {
                if (isDestroyed()) return;
                busy = false; render(selected, selectedRoom);
            });
        });
    }
    private void render(String selected, String selectedRoom) {
        content.removeAllViews();
        android.content.SharedPreferences prefs = getSharedPreferences(OfficeWidget.PREFS, 0);
        status.setText(prefs.getString("error", "Актуальный список офиса"));
        boolean stale = !prefs.getString("error", "").isEmpty();
        try {
            JSONArray tasks = new JSONObject(prefs.getString("data", "{}")).optJSONArray("tasks");
            if (tasks == null) return;
            for (int i = 0; i < tasks.length(); i++) {
                JSONObject task = tasks.getJSONObject(i);
                Button row = new Button(this);
                row.setAllCaps(false);
                row.setText(task.getString("title") + "\n" + task.getString("status"));
                row.setOnClickListener(v -> detail(task, stale));
                content.addView(row);
                if (selected.equals(task.getString("id")) && selectedRoom.equals(task.getString("room"))) detail(task, stale);
            }
        } catch (JSONException error) { status.setText("Неверный формат ответа; обновите приложение"); }
    }
    private void detail(JSONObject task, boolean stale) {
        JSONObject question = task.optJSONObject("question");
        String message = task.optString("status") + "\n" + task.optString("next_action");
        if (question != null) message += "\n\n" + question.optString("text");
        AlertDialog.Builder dialog = new AlertDialog.Builder(this).setTitle(task.optString("title"))
            .setMessage(message).setNegativeButton("Закрыть", null);
        if (question != null && !stale) dialog.setPositiveButton("Ответить", (d, w) -> compose(task, question));
        AlertDialog shown = dialog.create();
        shown.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        shown.show();
    }
    private void compose(JSONObject task, JSONObject question) {
        EditText input = new EditText(this); input.setMinLines(3);
        AlertDialog dialog = new AlertDialog.Builder(this).setTitle("Ответ на вопрос")
            .setMessage(question.optString("text")).setView(input)
            .setNegativeButton("Отмена", null).setPositiveButton("Отправить", null).create();
        dialog.setOnShowListener(d -> dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            String text = input.getText().toString().trim();
            if (text.isEmpty()) { input.setError("Введите ответ"); return; }
            if (text.length() > 4000) { input.setError("Не более 4000 символов"); return; }
            if (busy) return;
            busy = true; dialog.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(false);
            worker.execute(() -> {
                String result;
                try {
                    OfficeApi.answer(task.optString("room"), task.optString("id"), question.optLong("id"), text);
                    result = "Ответ отправлен";
                } catch (OfficeApi.Failure error) {
                    if (error.status == 401) OfficeWidget.clear(getApplicationContext());
                    result = error.status == 409 ? "Вопрос изменился или уже закрыт. Обновите список."
                        : error.status == 401 ? "Сессия истекла. Войдите заново."
                        : "Ответ не подтверждён сервером. Проверьте офис перед повтором.";
                } catch (Exception error) {
                    result = "Связь прервалась. Ответ мог быть принят. Проверьте офис перед повтором.";
                }
                final String notice = result;
                OfficeWidget.refresh(getApplicationContext());
                runOnUiThread(() -> {
                    if (isDestroyed()) return;
                    busy = false; dialog.dismiss(); render("", "");
                    AlertDialog receipt = new AlertDialog.Builder(this).setMessage(notice).setPositiveButton("OK", null).create();
                    receipt.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
                    receipt.show();
                });
            });
        }));
        dialog.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        dialog.show();
    }
    @Override public void onDestroy() { worker.shutdown(); super.onDestroy(); }
}
