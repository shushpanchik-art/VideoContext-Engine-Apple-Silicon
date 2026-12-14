# Иконка VideoContext Engine для macOS

Скрипт принимает `ICON.png NEW.app [SOURCE.app]`. Укажи исходный PNG и свободный путь для копии. По умолчанию исходный пакет берётся из `/Applications/VideoContext Engine.app`.

```bash
bash scripts/install_vce_macos_icon.command "$HOME/Pictures/VCE.png" "$HOME/Downloads/VideoContext Engine Icon.app"
```

Лучше использовать квадратный PNG размером 1024×1024 px. Скрипт собирает `VideoContextEngine.icns`, настраивает `CFBundleIconFile` в копии, подписывает её локальной ad-hoc подписью и проверяет `codesign --verify --deep --strict` перед публикацией по указанному пути. Исходный пакет остаётся на месте с исходной подписью. Копия предназначена для локальной проверки.
