import pandas as pd
import sqlite3

# Путь к твоему CSV-файлу
CSV_FILE = "/Users/andrejlesov/Downloads/en.openfoodfacts.org.products.csv"
# Имя SQLite базы
DB_FILE = "products.db"

# Соединение с SQLite
conn = sqlite3.connect(DB_FILE)
cursor = conn.cursor()

# Создаём таблицу с нужными колонками
cursor.execute('''
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    kcal REAL,
    protein REAL,
    fat REAL,
    carbs REAL
)
''')
conn.commit()

# Чтение CSV батчами
chunksize = 10000
chunks = pd.read_csv(
    CSV_FILE,
    sep='\t',
    low_memory=False,
    chunksize=chunksize,
    on_bad_lines='skip'
)

total_inserted = 0

for i, chunk in enumerate(chunks, 1):
    # Фильтруем только строки с названиями продукта и КБЖУ
    df_ru = chunk[['product_name', 'energy-kcal_100g', 'proteins_100g', 'fat_100g', 'carbohydrates_100g']]

    # Убираем строки с пустыми значениями нутриентов
    df_ru = df_ru.dropna(subset=['energy-kcal_100g', 'proteins_100g', 'fat_100g', 'carbohydrates_100g'])

    # Переименовываем колонки под таблицу SQLite
    df_ru = df_ru.rename(columns={
        'product_name': 'name',
        'energy-kcal_100g': 'kcal',
        'proteins_100g': 'protein',
        'fat_100g': 'fat',
        'carbohydrates_100g': 'carbs'
    })

    # Вставляем в БД
    df_ru.to_sql('products', conn, if_exists='append', index=False)
    total_inserted += len(df_ru)

    print(f"Батч {i}: добавлено {len(df_ru)}, всего {total_inserted}")

conn.commit()
conn.close()
print("✅ Инициализация БД завершена")
