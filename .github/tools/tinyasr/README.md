# TinyASR WAV для Windows x64

Это отдельная утилита для локальной проверки. Она не запускает Listener, не обращается к микрофону или сети и не устанавливает службы. Язык фиксирован на русском. Поддерживается стандартный RIFF/WAVE с 16-байтным блоком fmt, PCM16, 16 кГц, моно, размером до 64 МиБ.

Вручную запустите **TinyASR portable Windows x64** в GitHub Actions. Скачайте артефакт и распакуйте внешнюю оболочку Actions. Перед распаковкой внутреннего ZIP сравните хеш из файла .zip.sha256 с результатом команды PowerShell.

```powershell
Get-FileHash .\tinyasr-windows-x64.zip -Algorithm SHA256
```

В каталоге распакованного ZIP выполните проверку на искусственном сигнале.

```powershell
.\tinyasr-wav.exe .\synthetic.wav
```

Вывод содержит по одному массиву JSON UTF-8 на распознанный фрагмент. На тоне с тишиной вывод может быть пустым. Успех означает код 0 и строку `abi=10 lang=ru samples=32000` в stderr. Это проверка загрузки обеих моделей и обработки звука, не оценка точности или скорости на устройстве.

Манифест указывает размер и SHA256 каждого файла кроме самого манифеста. Контрольная сумма ZIP охватывает и манифест. Для повторной сборки EXE из папки source используйте Rust 1.95.0 с Windows MSVC, `$env:RUSTFLAGS = '-C target-feature=+crt-static'` и `cargo build --frozen --release --target x86_64-pc-windows-msvc`. Оба файла моделей положите рядом с EXE.

CLI и [TinyASR](https://github.com/dkaraush/tinyasr/tree/39021c5372df3d311c9968583c60331e03ab097b) с моделями распространяются под GPL-3.0-or-later. В комплект входят исходники и LICENSE. Для [Silero VAD](https://github.com/snakers4/silero-vad/tree/446da2ad95fc90d67a3b12e12ea3f5410b9b3ec4) приложен LICENSE-SILERO. Происхождение моделей описано в source/upstream/README.md.
