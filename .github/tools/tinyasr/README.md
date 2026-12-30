# TinyASR для Windows x64

Ручное задание **TinyASR portable Windows x64** готовит библиотеку для Python ctypes. Оно не запускает Listener и не обращается к микрофону. Из артефакта Actions извлеките ZIP и файл .zip.sha256. Перед распаковкой сравните хеш из этого файла с выводом PowerShell.

```powershell
Get-FileHash .\tinyasr-windows-x64.zip -Algorithm SHA256
```

Внутри ZIP находится папка tinyasr-prepared. В ней лежат tinyasr.dll, build.json, manifest.json и папка packs с исходными архивами en-ru-uk.tzf.gz, silero_vad.onnx.gz и tinylid.bin.gz. Код проверяет SHA256 каждой загрузки из [закреплённой версии моделей](https://huggingface.co/TelegramMessenger/TinyASR/tree/7a22af6ecb5b28aab96afb92be6b528b079a4d7d/models) до распаковки. Манифест перечисляет размеры и SHA256 всех файлов кроме самого манифеста.

Сборка использует чистый [TinyASR](https://github.com/dkaraush/tinyasr/tree/39021c5372df3d311c9968583c60331e03ab097b), Rust 1.95.0 для x86_64-pc-windows-msvc и временный каталог Cargo. Исходный Cargo.toml задаёт rlib и staticlib без внешних зависимостей. Команда добавляет cdylib без изменения исходников. Для воспроизведения из папки source используйте тот же Rust и команды PowerShell.

```powershell
$env:CARGO_NET_OFFLINE = "true"
$env:CARGO_TARGET_DIR = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
cargo rustc --lib --offline --release --features c-api -- --crate-type=cdylib
```

Перед упаковкой задание проверяет ABI 10, экспорт функций, загрузку моделей и обработку искусственного PCM16 WAV моно 16 кГц. Это не измерение качества речи или производительности Acer.

Исходники TinyASR и LICENSE приложены по GPL-3.0-or-later. Сведения об обучении приведены в source/README.md. Для [Silero VAD](https://github.com/snakers4/silero-vad/tree/446da2ad95fc90d67a3b12e12ea3f5410b9b3ec4) приложен LICENSE-SILERO.
