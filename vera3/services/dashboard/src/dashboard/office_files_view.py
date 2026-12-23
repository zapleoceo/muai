"""Owner-only private document submission form."""
import os

from vera_shared.office.acl import DASHBOARD_UPLOAD_RECEIVER

from dashboard.render import esc


def office_upload_enabled() -> bool:
    # Leave off until every byte-serving process has the dashboard recipient ACL.
    return os.getenv("OFFICE_DASHBOARD_FILE_UPLOADS", "0") == "1"


def office_upload_body() -> str:
    return f"""<h1>Передать файл в Офис</h1>
    <p>Получатель: {esc(DASHBOARD_UPLOAD_RECEIVER)}. До 4 МиБ. Доступ только на время работы
    исполнителя и не дольше 24 часов. Это не ссылка для общего доступа.</p>
    <form id="office-file-form">
      <label for="office-file">Файл</label>
      <input id="office-file" type="file" required>
      <button id="office-file-send" type="submit">Передать</button>
    </form>
    <p id="office-file-result" role="status" style="overflow-wrap:anywhere"></p>
    <noscript>Для загрузки включите JavaScript.</noscript>""" + """
    <script>
    (() => {
      const form = document.querySelector('#office-file-form');
      const input = document.querySelector('#office-file');
      const send = document.querySelector('#office-file-send');
      const result = document.querySelector('#office-file-result');
      let file, key;
      input.addEventListener('change', () => {
        file = input.files[0];
        key = file ? crypto.randomUUID() : null;
        result.textContent = '';
      });
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (!file || !key || send.disabled) return;
        if (file.size > 4 * 1024 * 1024) {
          result.textContent = 'Файл больше 4 МиБ.';
          return;
        }
        input.disabled = send.disabled = true;
        result.textContent = 'Передаю файл…';
        try {
          const response = await fetch('/office/files', {
            method: 'POST',
            headers: {
              'X-Office-Upload-Id': key,
              'Content-Type': file.type || 'application/octet-stream'
            },
            body: file
          });
          const data = await response.json();
          if (!response.ok || !data.ready) {
            result.textContent = data.error || 'Файл не принят.';
            return;
          }
          result.textContent = 'Файл доступен исполнителю. Задача: ' + data.task_id +
            '. SHA-256: ' + data.sha256 + '. Чтение ещё не подтверждено.';
          form.reset();
          file = key = null;
        } catch {
          result.textContent = 'Ответ не получен. Можно повторить эту же отправку.';
        } finally {
          input.disabled = send.disabled = false;
        }
      });
    })();
    </script>"""


def fixed_probe_enabled() -> bool:
    return os.getenv("OFFICE_DASHBOARD_FIXED_FILE_PROBE", "0") == "1"


def fixed_probe_body() -> str:
    return """<h1>Проверка передачи файла</h1>
    <p>Будет передан только встроенный тестовый текст. Загрузка своих файлов выключена.</p>
    <button id="probe">Передать тестовый текст</button><p id="probe-status" role="status"></p>
    <script>
    (() => {
      const button = document.getElementById('probe');
      const status = document.getElementById('probe-status');
      button.onclick = async () => {
        button.disabled = true;
        try {
          const r = await fetch('/office/files', {
            method: 'POST', headers: {'X-Office-Fixed-Probe': '1'}
          });
          const v = await r.json();
          status.textContent = r.ok && v.ready
            ? 'Ожидает чтения: ' + v.task_id + '. SHA-256: ' + v.sha256
            : (v.error || 'Не удалось передать образец.');
        } catch {
          status.textContent = 'Ответ не получен. Повтор безопасен.';
        } finally { button.disabled = false; }
      };
    })();
    </script>"""
