#!/bin/bash
# Переход в директорию скрипта
cd "$(dirname "$0")"

echo "=================================================="
echo "   Сборка ArduinoController.app для macOS"
echo "=================================================="

# Проверка Python 3
if ! command -v python3 &> /dev/null; then
    echo "[ОШИБКА] Python 3 не найден! Установите Python 3."
    read -p "Нажмите Enter для выхода..."
    exit 1
fi

echo "Установка необходимых инструментов (PyInstaller, pyserial, pynput)..."
pip3 install pyinstaller pyserial pynput --user || pip3 install pyinstaller pyserial pynput --break-system-packages

echo "Запуск компиляции в родное macOS приложение (.app)..."
python3 -m PyInstaller --clean --noconfirm --onedir --windowed --name "ArduinoController" ArduinoController.py

if [ -d "dist/ArduinoController.app" ]; then
    echo ""
    echo "Перемещение ArduinoController.app в текущую папку..."
    rm -rf "ArduinoController.app"
    cp -R "dist/ArduinoController.app" .
    echo "=================================================="
    echo "   [УСПЕХ] Приложение собрано!"
    echo "   Файл: $(pwd)/ArduinoController.app"
    echo "   Теперь его можно запускать как любую программу на Mac!"
    echo "=================================================="
else
    echo "[ОШИБКА] Не удалось собрать приложение. Проверьте вывод терминала выше."
fi

read -p "Нажмите Enter для завершения..."
