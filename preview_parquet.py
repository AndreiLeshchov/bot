import sqlite3

conn = sqlite3.connect("products.db")
cursor = conn.cursor()

ingredient = "chicken"

cursor.execute("SELECT name, kcal, protein, fat, carbs FROM products WHERE name LIKE ?", (f"%{ingredient}%",))
results = cursor.fetchall()

for row in results[:100]:  # первые 10 результатов
    print(row)

conn.close()
