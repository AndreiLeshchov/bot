import sqlite3

DB_FILE = "users.db"

with sqlite3.connect(DB_FILE) as conn:
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET free_requests_left = 5, is_subscribed = 0, subscription_expiry = NULL")
    conn.commit()
    print("✅ Все пользователи обнулены")