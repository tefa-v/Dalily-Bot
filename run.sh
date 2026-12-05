#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

echo "Hello in my bot"
echo "================================================"
echo "دليلي - بوت كلية التربية النوعية، جامعة بنها"
echo "================================================"

if [ ! -d venv ]; then
    echo "بننشئ البيئة الافتراضية لأول مرة..."
    python3 -m venv venv
fi

source venv/bin/activate

echo "بثبّت المتطلبات..."
pip install -q -r requirements.txt

if [ ! -f .env ]; then
    echo
    echo "⚠️  ملف .env مش موجود! انسخ .env.example إلى .env واملأ التوكن والمفتاح:"
    echo "    cp .env.example .env"
    exit 1
fi

echo
echo "🚀 بشغّل البوت..."
exec python bot.py
