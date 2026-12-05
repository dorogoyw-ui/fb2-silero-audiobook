# Переходим в папку, где лежит сам скрипт (на случай запуска из другого места)
Set-Location $PSScriptRoot

# Активируем виртуальное окружение
& ".\.venv312\Scripts\Activate.ps1"

# Запускаем основной скрипт
python audiobook_gui.py