import sqlite3
from datetime import datetime
from typing import List, Optional, Tuple

DB_NAME = "fadvent.db"

def get_connection():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS fads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT,
            start_date DATE NOT NULL,
            end_date DATE,
            category TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

def add_fad(name: str, description: str, start_date: str, end_date: Optional[str], category: str) -> int:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO fads (name, description, start_date, end_date, category)
        VALUES (?, ?, ?, ?, ?)
    ''', (name, description, start_date, end_date, category))
    new_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return new_id

def get_all_fads() -> List[sqlite3.Row]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM fads")
    rows = cursor.fetchall()
    conn.close()
    return rows

def get_fad_by_id(fad_id: int) -> Optional[sqlite3.Row]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM fads WHERE id = ?", (fad_id,))
    row = cursor.fetchone()
    conn.close()
    return row

def update_fad(fad_id: int, **kwargs) -> bool:
    conn = get_connection()
    cursor = conn.cursor()
    # Constructing dynamic update query
    query = "UPDATE fads SET "
    updates = []
    values = []
    for key, value in kwargs.items():
        if value is not None:
            updates.append(f"{key} = ?")
            values.append(value)
    
    if not updates:
        conn.close()
        return False
    
    updates.append(f"{key} = ?") # This was wrong logic for loop, fixing below
    # Correct dynamic construction:
    query = "UPDATE fads SET " + ", ".join([f"{k} = ?" for k in kwargs.keys()]) + " WHERE id = ?"
    values = list(kwargs.values())
    values.append(fad_id)
    
    cursor.execute(query, values)
    conn.commit()
    conn.close()
    return True

def delete_fad(fad_id: int) -> bool:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM fads WHERE id = ?", (fad_id,))
    conn.commit()
    conn.close()
    return True

def search_fads(name_query: str = None, category: str = None, after_date: str = None) -> List[sqlite3.Row]:
    conn = get_connection()
    cursor = conn.cursor()
    query = "SELECT * FROM fads WHERE 1=1"
    params = []
    
    if name_query:
        query += " AND name LIKE ?"
        params.append(f"%{name_query}%")
    if category:
        query += " AND category = ?"
        params.append(category)
    if after_date:
        query += " AND start_date >= ?"
        params.append(after_date)
        
    cursor.execute(query, params)
    rows = cursor.fetchall()
    conn.close()
    return rows
