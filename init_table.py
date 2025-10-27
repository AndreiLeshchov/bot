import sqlite3

# Подключаемся к базе (создаст файл eaten.db, если его нет)
conn = sqlite3.connect("eaten.db")
cursor = conn.cursor()

# Создаём таблицу, если её ещё нет
cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    free_requests_left INTEGER DEFAULT 5,
    is_subscribed INTEGER DEFAULT 0,
    subscription_end DATETIME
)
""")

# Сохраняем изменения и закрываем соединение
conn.commit()
conn.close()
