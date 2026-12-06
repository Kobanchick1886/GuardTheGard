#!/bin/bash
# Переход в директорию скрипта
cd "$(dirname "$0")"

echo "=================================================="
echo "   Запуск Arduino Controller для macOS..."
echo "=================================================="

# Проверка Python 3
if ! command -v python3 &> /dev/null; then
    echo "[ОШИБКА] Python 3 не найден!"
    echo "Установите Python 3 с официального сайта: https://www.python.org/downloads/"
    echo "или через Homebrew: brew install python"
    read -p "Нажмите Enter для выхода..."
    exit 1
fi

# Проверка и установка зависимостей (pyserial, pynput)
echo "Проверка библиотек (pyserial, pynput)..."
python3 -c "import serial" 2>/dev/null
if [ $? -ne 0 ]; then
    echo "Установка pyserial..."
    pip3 install pyserial --user || pip3 install pyserial --break-system-packages
fi

python3 -c "import pynput" 2>/dev/null
if [ $? -ne 0 ]; then
    echo "Установка pynput (эмуляция клавиш)..."
    pip3 install pynput --user || pip3 install pynput --break-system-packages 2>/dev/null
fi

# Запуск программы
echo "Запуск моста управления..."
python3 ArduinoController.py
