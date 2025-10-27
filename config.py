import os
from dotenv import load_dotenv

load_dotenv()

# Токен Telegram-бота
TG_TOKEN = os.getenv("TG_TOKEN")

# Опционально: ключ OpenAI для генерации рецептов
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")