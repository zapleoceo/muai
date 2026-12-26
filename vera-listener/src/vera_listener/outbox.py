"""Очередь сессий на диске. Переживает падение процесса и отсутствие сети.

Реплики дописываются в open/<id>.jsonl по мере распознавания, а не копятся в
памяти: часовой созвон иначе жил бы одним куском в RAM и терялся целиком при
падении. На закрытии сессии файл атомарно переезжает в ready/, откуда его
забирает отправщик.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger("listener.outbox")


class Outbox:
    def __init__(self, queue_dir: Path):
        self.open_dir = queue_dir / "open"
        self.ready_dir = queue_dir / "ready"
        self.failed_dir = queue_dir / "failed"
        for path in (self.open_dir, self.ready_dir, self.failed_dir):
            path.mkdir(parents=True, exist_ok=True)
        #: Файлы, которые завела ЭТА очередь и ещё не закрыла. Подбор их не
        #: трогает — см. `recover`. Владение считает сама очередь, а не
        #: вызывающий: у него сессия обнуляется в момент закрытия, а файл живёт
        #: ещё минуты, пока поток распознавания добирается до задачи.
        self._mine: set[Path] = set()

    def start(self, session_id: str, started_at: str, *, app: str | None,
              window_title: str | None, device_hint: str | None,
              meeting_id: str | None = None, part: int = 1) -> Path:
        path = self.open_dir / f"{session_id}.jsonl"
        self._write_line(path, {
            "kind": "header", "started_at": started_at, "app": app,
            "window_title": window_title, "device_hint": device_hint,
            # Части одной длинной встречи несут общий meeting_id: предохранитель
            # по длительности режет разговор, а связь между половинами должна
            # остаться — иначе в мозге это два независимых события. Первая часть
            # называет встречу собой.
            "meeting_id": meeting_id or session_id, "part": part,
        }, mode="w")
        self._mine.add(path)
        return path

    def append(self, path: Path, at: float, stream: str, text: str) -> None:
        text = text.strip()
        if not text:
            return
        self._write_line(path, {"kind": "u", "at": round(at, 2),
                                "stream": stream, "text": text})

    def finish(self, path: Path, ended_at: str,
               utterances: list[dict[str, Any]] | None = None) -> Path:
        """Закрыть сессию и перевести в ready/. Список реплик — если чистили эхо."""
        if utterances is not None:
            self._rewrite(path, utterances)
        self._write_line(path, {"kind": "footer", "ended_at": ended_at})
        target = self.ready_dir / path.name
        os.replace(path, target)
        self._mine.discard(path)
        return target

    def _rewrite(self, path: Path, utterances: list[dict[str, Any]]) -> None:
        header = _read_header(path)
        if header is None:
            return
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(header, ensure_ascii=False) + "\n")
            for utt in utterances:
                fh.write(json.dumps({"kind": "u", **utt}, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def ready(self) -> list[Path]:
        return sorted(self.ready_dir.glob("*.jsonl"))

    def drop(self, path: Path) -> None:
        path.unlink(missing_ok=True)

    def park(self, path: Path, reason: str, *, code: int | None = None) -> Path:
        """Ядовитое сообщение — в failed/, чтобы не держало очередь вечно.

        Рядом ложится `<имя>.reason` с кодом ответа (без тела: оно может
        цитировать реплики). По нему `requeue_failed` отличает поправимый отказ
        от негодного тела; до VOI-10 код нигде не хранился. Повреждённый файл
        ложится сюда же с `code: null` и причиной в `kind`.

        Файл с тем же именем в failed/ не перезаписывается: новый получает
        имя `<имя>-2.jsonl` и т. д. → куда лёг файл.
        """
        kind = reason.split(":", 1)[0]
        log.warning("сессия %s отложена в failed: %s", path.name, kind)
        target = _free_name(self.failed_dir, path.name)
        os.replace(path, target)
        self._mine.discard(path)
        _write_reason(target, {"code": code, "kind": kind,
                               "parked_at": datetime.now().astimezone().isoformat()})
        return target

    def requeue_failed(self, codes: frozenset[int]) -> tuple[int, int]:
        """Вернуть в очередь отложенные с кодом из `codes`. → (вернули, без причины).

        Ничего не удаляет. Файл без сохранённой причины (лёг в failed/ до
        VOI-10) или с негодной причиной (`{"code": []}`) остаётся на месте:
        угадывать код нельзя, негодное тело ушло бы снова. Повторный вызов
        ничего не повторяет: вернувшийся файл с этими кодами в failed/ больше
        не попадает. Ошибка одного файла (занят, нет прав) пропускает только
        его: он вернётся при следующем запуске.
        """
        back = unknown = 0
        for path in sorted(self.failed_dir.glob("*.jsonl")):
            try:
                reason = _read_reason(path)
                code = None if reason is None else reason.get("code")
                if reason is None or (code is not None and not _is_code(code)):
                    unknown += 1
                    continue
                if code not in codes:
                    continue
                target = self.ready_dir / path.name
                if target.exists():
                    log.warning("сессия %s уже есть в очереди — копия в failed "
                                "остаётся на месте", path.name)
                    continue
                os.replace(path, target)
                back += 1
                _reason_path(path).unlink(missing_ok=True)
            except OSError as e:
                log.warning("сессия %s из failed не вернулась (%s) — попробую "
                            "при следующем запуске", path.name, type(e).__name__)
        if back:
            log.info("из failed вернулись в очередь (отказ доступа): %d", back)
        if unknown:
            log.warning("в failed без сохранённой причины: %d сессий — оставлены "
                        "на месте", unknown)
        return back, unknown

    def recover(self, max_age_s: float = 60.0) -> list[Path]:
        """Недописанные сессии — в очередь, а не в мусор.

        Порог был час, и это оставляло мусор навсегда: файлы моложе часа
        пропускались, второго прохода не было, и они копились — 2026-08-27 в
        open/ лежало пять брошенных сессий возрастом от восьми минут.

        Минута осталась как защита от гонки с только что умершим процессом,
        который мог не докончить строку. Но 17.09 она подвела ровно тем же
        способом: слушатель перезапустили ПОСРЕДИ разговора, файл писался до
        последней секунды, при старте оказался моложе минуты — и был пропущен.
        Второго захода не было, и 1281 реплика часового созвона осталась лежать
        в open/ до следующего перезапуска. Поэтому `recover` зовётся теперь и
        из цикла отправки, а не только при старте.

        Свои незакрытые файлы (`_mine`) не трогаются ни при каком возрасте.
        Сначала защита опиралась на «текущую сессию» вызывающего — и этого
        оказалось мало: в `Listener._finish` сессия обнуляется СРАЗУ, а задача
        на закрытие уходит в очередь потока распознавания и висит там минутами,
        пока разбираются накопленные куски. В это окно защиты не было.

        Вживую 17.09: на 118-минутном созвоне подбор забрал живой файл за
        43 секунды до закрытия. Запись ушла на сервер сырой — без пометок эха и
        без имён говорящих (0 из 3787), а `_finish` уже не нашёл файла. Поэтому
        владение считает сама очередь: от `start` до `finish`, независимо от
        того, что думает о своей сессии вызывающий.

        Повреждённый файл (не UTF-8, не объект, заголовок без `started_at`)
        уезжает в failed/ с причиной, а не удаляется и не роняет подбор. Любая
        другая ошибка файла оставляет его на месте до следующего захода.
        """
        moved: list[Path] = []
        now = time.time()
        for path in sorted(self.open_dir.glob("*.jsonl")):
            if path in self._mine:
                continue
            try:
                target = self._recover_one(path, now, max_age_s)
            except Exception as e:                          # noqa: BLE001
                log.warning("open/%s не подобран (%s) — оставлен на месте",
                            path.name, type(e).__name__)
                continue
            if target is not None:
                moved.append(target)
        if moved:
            log.info("подобрано после падения: %d сессий", len(moved))
        return moved

    def _recover_one(self, path: Path, now: float, max_age_s: float) -> Path | None:
        if now - path.stat().st_mtime < max_age_s:
            return None
        try:
            payload = load_payload(path)
        except BrokenQueueFile as e:
            self.park(path, f"файл повреждён ({e})")
            return None
        if payload is None or not payload.get("utterances"):
            path.unlink(missing_ok=True)
            return None
        target = _free_name(self.ready_dir, path.name)
        os.replace(path, target)
        return target

    @staticmethod
    def _write_line(path: Path, obj: dict[str, Any], mode: str = "a") -> None:
        with path.open(mode, encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())


class BrokenQueueFile(ValueError):
    """Файл очереди повреждён: слать нечего, удалять нельзя — только в failed/."""


def _reason_path(path: Path) -> Path:
    return path.with_name(path.name + ".reason")


def _free_name(folder: Path, name: str) -> Path:
    """`folder/name`, а если занято — `<имя>-2<расширение>`, `-3`, …"""
    target = folder / name
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 1
    while target.exists() or _reason_path(target).exists():
        n += 1
        target = folder / f"{stem}-{n}{suffix}"
    return target


def _is_code(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _write_reason(path: Path, reason: dict[str, Any]) -> None:
    target = _reason_path(path)
    tmp = target.with_name(target.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(reason, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except OSError as e:
        # Без причины файл просто останется в failed/ — как до VOI-10.
        log.warning("причина отказа для %s не записалась: %s", path.name, e)


def _read_reason(path: Path) -> dict[str, Any] | None:
    try:
        reason = json.loads(_reason_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return reason if isinstance(reason, dict) else None


def _records(path: Path) -> tuple[list[dict[str, Any]], bool]:
    """Строки-объекты файла очереди. → (записи, было ли в файле хоть что-то).

    Оборванная строка (падение посреди записи) и строка не-объект (`[]`, `5`)
    пропускаются: остальное цело. Не UTF-8 — `BrokenQueueFile`; ошибка чтения
    (`OSError`) уходит вызывающему как есть.
    """
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        raise BrokenQueueFile("не UTF-8") from e
    records: list[dict[str, Any]] = []
    content = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        content = True
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    return records, content


def _read_header(path: Path) -> dict[str, Any] | None:
    try:
        records, _content = _records(path)
    except (OSError, BrokenQueueFile):
        return None
    return next((rec for rec in records if rec.get("kind") == "header"), None)


def load_payload(path: Path) -> dict[str, Any] | None:
    """Файл очереди → тело запроса для /v1/voice/session.

    None — слать нечего (пустой файл, сессия без реплик). Повреждённый файл
    (не UTF-8, ни одного заголовка при непустом содержимом, заголовок без
    `started_at`, негодные `part` или `at`) — `BrokenQueueFile`: такой файл
    откладывают в failed/, а не удаляют. `OSError` уходит вызывающему.
    """
    header: dict[str, Any] | None = None
    footer: dict[str, Any] | None = None
    utterances: list[dict[str, Any]] = []
    records, content = _records(path)
    for rec in records:
        kind = rec.get("kind")
        if kind == "header":
            header = rec
        elif kind == "footer":
            footer = rec
        elif kind == "u":
            at = rec.get("at", 0.0)
            if not isinstance(at, (int, float)) or isinstance(at, bool):
                raise BrokenQueueFile("негодное время реплики")
            utterance = {"at": at,
                         "stream": str(rec.get("stream") or "mic"),
                         "text": str(rec.get("text") or "")}
            # Имя говорящего и метка эха ставятся уже после чтения, при
            # закрытии сессии. Но файл могли записать и раньше — при
            # разборе очереди после падения; тогда они уже в строке.
            for extra in ("speaker", "echo"):
                if rec.get(extra):
                    utterance[extra] = rec[extra]
            utterances.append(utterance)

    if header is None:
        if content:
            raise BrokenQueueFile("нет заголовка")
        return None
    started_at = header.get("started_at")
    if not isinstance(started_at, str) or not started_at:
        raise BrokenQueueFile("в заголовке нет started_at")
    try:
        part = int(header.get("part") or 1)
    except (TypeError, ValueError) as e:
        raise BrokenQueueFile("негодный part") from e
    if part < 1:
        raise BrokenQueueFile("негодный part")
    if not utterances:
        return None
    ended_at = (footer or {}).get("ended_at")
    if not isinstance(ended_at, str) or not ended_at:
        ended_at = _end_from_utterances(started_at, utterances)
    return {
        "started_at": started_at,
        "ended_at": ended_at,
        "app": header.get("app"),
        "window_title": header.get("window_title"),
        "device_hint": header.get("device_hint"),
        # Файлы, записанные до появления meeting_id, ещё лежат в очереди —
        # для них часть одна, а встреча совпадает с сессией.
        "meeting_id": header.get("meeting_id") or path.stem,
        "part": part,
        "utterances": utterances,
    }


def read_payload(path: Path) -> dict[str, Any] | None:
    """Как `load_payload`, но без исключений: повреждённый или нечитаемый
    файл → None. Для тех, кому важно только «есть что слать»."""
    try:
        return load_payload(path)
    except BrokenQueueFile as e:
        log.error("файл очереди %s повреждён: %s", path.name, e)
    except OSError as e:
        log.error("не прочитал %s: %s", path, e)
    return None


def _end_from_utterances(started_at: str, utterances: list[dict[str, Any]]) -> str:
    """Футера нет (падение посреди звонка) — конец берём по последней реплике."""
    last = max((float(u.get("at", 0.0)) for u in utterances), default=0.0)
    try:
        return (datetime.fromisoformat(started_at) + timedelta(seconds=last)).isoformat()
    except ValueError:
        return started_at
