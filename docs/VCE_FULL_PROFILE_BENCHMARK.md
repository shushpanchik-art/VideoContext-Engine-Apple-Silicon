# Полный локальный benchmark VideoContext Engine для Apple Silicon

## Запуск одной командой

Запусти команду из проверенной копии репозитория. Launcher использует Python и runner из локальной установки и передаёт аргументы этому runner.

```bash
bash scripts/run_vce_full_profile_benchmark.command --video "$HOME/Downloads/video.mp4" --dry-run --baseline-only
```

Убери `--dry-run` после проверки плана, чтобы провести замер. По умолчанию путь к видео берётся из `VCE_VIDEO_PATH` либо `~/Downloads/video.mp4`. Поддерживаются `--api-url`, `--no-combined`, `VCE_PROJECT_DIR` и `VCE_BENCH_PYTHON`. Dry run обращается к активному локальному API и проверяет настройки без отправки видео.

Для сбора журнала передай `--server-log` с путём к файлу, открытому на запись текущим процессом VCE. Раннер сверяет PID по локальному API и сохраняет этот PID в манифесте. При смене слушателя или файла чтение журнала прекращается. Без параметра доступны замеры по ответу API, прогрессу и процессам.

## Порядок прогонов

1. **Baseline (`baseline_mps_sequential`):** Qwen3-VL-8B 4-bit, Whisper large, полный режим, `scene_threshold=0.15`, `min_scene_duration=1.5`, `max_scene_duration=20`, один кадр/сцену, Apple Vision OCR, аудио-признаки, word timestamps и Qwen3.5 post-processing. Дополнительный OCR удалён; исторические результаты FFmpeg/Tesseract сохраняют исходное значение и не считаются текущей конфигурацией.
2. **Адаптивные keyframes:** включается чекбокс и задаётся верхний предел 2 кадра, иначе feature при baseline `keyframes_per_scene=1` не имел бы пространства для изменения.
3. **OCR cache:** включается кэш Apple Vision OCR.
4. **MLX Whisper:** запрашивается профиль `mlx_parallel`. Раннер сохраняет устройство и backend из фактического ответа.
5. **Fast scene detection:** включается выборка для scene detection с частотой один кадр/сек.
6. **All experimental:** все четыре экспериментальные функции включаются вместе для проверки их совокупного эффекта.

Каждый прогон выполняется последовательно на одном и том же файле и с теми же базовыми параметрами. `enable_stage_timing` включён во всех случаях только как инструмент измерения. TXT/JSON autosave отключены в отправляемой форме, чтобы тест не перезаписывал отчёты рядом с оригинальным видео; полный API JSON-ответ сохраняется в отдельной приватной папке benchmark.

## Что измеряется

Скрипт читает `/openapi.json` и `GET /api/v1/ui-settings`, отправляет локальный видеофайл через multipart API, опрашивает progress endpoint и собирает:

- общее wall time и VCE `process_time`;
- scene detection, загрузку/инференс Whisper и VLM, Apple Vision OCR, Qwen3.5 post-processing (исторические отчёты могут содержать FFmpeg/Tesseract OCR);
- перекрытие Whisper и VLM из телеметрии движка, keyframe prefetch worker/wait;
- PID дерева процесса VCE, `%CPU`, RSS и memory pressure;
- доступные GPU power/residency samples через `powermetrics`.

GPU samples от `powermetrics` относятся ко всей системе, не к PID VCE. Поддержка `powermetrics` зависит от прав macOS; при отсутствии разрешений скрипт фиксирует, что sampler недоступен. Никакие GPU данные не будут выдаваться как per-kernel attribution.

## Устройства и статус прогона

`baseline_mps_sequential` выполняет PyTorch Whisper перед VLM с выбором устройства MPS или CPU. `mlx_parallel` запрашивает другую схему исполнения. Устройство Whisper, фактический inference backend и доступные поля VLM и Text LLM берутся из ответа. Apple Vision не раскрывает аппаратный путь CPU/GPU/ANE через этот API.

Нужны согласованные непустые сцены и подтверждение запрошенных этапов. Частичные результаты остаются в отчёте со статусом ошибки. При неизвестном исходе сетевого запроса остальные профили пропускаются.

VLM resolution выбирается по объёму unified memory: 1280 px при 32 GiB и выше, 768 px на системах с меньшим объёмом. Это сочетает опубликованный профиль 1280 px для чтения экранного текста с текущим консервативным safe default 768 px для меньшей unified memory. Для пользовательских слайдов OCR Apple Vision продолжает получать исходный кадр независимо от уменьшения изображения для VLM.

## Локальные результаты и приватность

Результаты сохраняются в `~/Downloads/VCE_Full_Profile_Benchmark/<run_id>/`:

- `summary.md`, `summary.json`, `run_summary.csv`;
- `stage_comparison.csv` — времена и классификация CPU/GPU для каждого этапа;
- `device_monitoring.csv` — CPU/RSS и доступная системная GPU телеметрия;
- `errors.csv` и per-run `errors.log`;
- per-run `response.json`, `stage_timings.json/csv`, `progress_trace.jsonl`, `process_samples.jsonl`, `powermetrics_gpu_power.jsonl`, `server_log_delta.log`.

Полные ответы могут содержать исходный транскрипт, OCR и содержимое видео. Скрипт не меняет `videocontext_settings.json`, не перезаписывает пользовательские TXT/JSON и не загружает видео, ответы, логи или результаты в GitHub. Не добавляйте папку результатов в Git.

Без размеченного эталонного транскрипта нельзя вычислить WER/CER. Количество распознанных слов и сцен показываются только как coverage proxies, а не оценка точности.

## Изолирующие диагностические режимы

- `VCE_BENCH_ONLY_BASELINE=1` эквивалентен `--baseline-only`.
- `VCE_BENCH_SKIP_AUDIO=1` отключает аудиовход, аудиопризнаки и word timestamps для запроса.
- `VCE_BENCH_ONLY_BASELINE=1 VCE_BENCH_WHISPER_ONLY=1` оставляет Whisper, аудиопризнаки и word timestamps. VLM, OCR, сводка и Text LLM отключаются.

Диагностические переключатели применяются к форме запроса. Исторический сжатый runner и его launcher доступны в истории Git соответствующей ревизии.
