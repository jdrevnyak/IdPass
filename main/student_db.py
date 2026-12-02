import sqlite3
from datetime import datetime, time
import os
import csv
import json


def normalize_nfc_uid(uid):
    """
    Canonical form for NFC UIDs: uppercase hex, no separators.
    Matches Firestore document IDs and field values regardless of reader formatting.
    """
    if uid is None:
        return ""
    s = str(uid).strip().upper().replace(":", "").replace("-", "").replace(" ", "")
    if s.lower().startswith("0x"):
        s = s[2:].upper()
    return s


def normalize_student_id_key(student_id):
    """Strip whitespace; preserve leading zeros (school IDs often need them)."""
    if student_id is None:
        return ""
    return str(student_id).strip()


def student_id_lookup_variants(student_id):
    """SQLite TEXT comparisons: try stripped string and digits-only normalization."""
    s = normalize_student_id_key(student_id)
    if not s:
        return []
    variants = [s]
    if s.isdigit() and len(s) > 1 and s.startswith("0"):
        variants.append(str(int(s)))
    return list(dict.fromkeys(variants))


def student_id_firestore_values(student_id):
    """Match Firestore student_id whether the field was stored as string or int."""
    s = normalize_student_id_key(student_id)
    if not s:
        return []
    vals = [s]
    if s.isdigit():
        try:
            vals.append(int(s))
        except ValueError:
            pass
    return list(dict.fromkeys(vals))


# Canonical bell schedule for offline SQLite (check-in scheduled checkout, auto-end breaks).
# Online: FirebaseDatabase loads settings/periods from Firestore; if that doc is missing or
# errors, it falls back to this same list via firebase_db importing PERIODS from here.
# Keep Firestore settings/periods in sync with this list so online/offline auto-end match.
PERIODS = [
    (1, time(7, 25), time(8, 8)),
    (2, time(8, 12), time(8, 55)),
    ('HR', time(8, 55), time(9, 1)),
    (3, time(9, 5), time(9, 48)),
    (4, time(9, 52), time(10, 35)),
    (5, time(10, 39), time(11, 22)),
    (6, time(11, 26), time(12, 9)),
    (7, time(12, 13), time(12, 56)),
    (8, time(13, 0), time(13, 43)),
    (9, time(13, 47), time(14, 30)),
]

def get_period_for_time(dt):
    t = dt.time()
    for period, start, end in PERIODS:
        if start <= t <= end:
            return period, end
    return None, None

class StudentDatabase:
    def __init__(self, db_name="student_attendance.db", classroom_id=""):
        self.db_name = db_name
        self.classroom_id = classroom_id or ""
        self.conn = None
        self.init_database()
    
    def init_database(self):
        """Initialize the database with required tables"""
        # Connectivity / sync may touch this DB from a background thread while
        # the GUI reads it — allow cross-thread use (still serialize via Python GIL
        # and short transactions; callers should avoid long overlapping writes).
        self.conn = sqlite3.connect(self.db_name, check_same_thread=False)
        cursor = self.conn.cursor()
        
        # Create students table (id = NFC UID, student_id = school number)
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS students (
            id TEXT PRIMARY KEY,              -- NFC card UID
            student_id TEXT UNIQUE NOT NULL,  -- School 6-digit ID
            name TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        ''')
        
        # Create attendance table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_uid TEXT,
            classroom_id TEXT DEFAULT '',
            date DATE,
            check_in TIMESTAMP,
            check_out TIMESTAMP,
            scheduled_check_out TIMESTAMP,
            FOREIGN KEY (student_uid) REFERENCES students (id)
        )
        ''')
        
        # Create bathroom_breaks table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS bathroom_breaks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_uid TEXT,
            classroom_id TEXT DEFAULT '',
            break_start TIMESTAMP,
            break_end TIMESTAMP,
            duration_minutes INTEGER,
            FOREIGN KEY (student_uid) REFERENCES students (id)
        )
        ''')
        
        # Create nurse_visits table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS nurse_visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_uid TEXT,
            classroom_id TEXT DEFAULT '',
            visit_start TIMESTAMP,
            visit_end TIMESTAMP,
            duration_minutes INTEGER,
            FOREIGN KEY (student_uid) REFERENCES students (id)
        )
        ''')
        
        # Create water_visits table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS water_visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_uid TEXT,
            classroom_id TEXT DEFAULT '',
            visit_start TIMESTAMP,
            visit_end TIMESTAMP,
            duration_minutes INTEGER,
            FOREIGN KEY (student_uid) REFERENCES students (id)
        )
        ''')

        # Create guidance_visits table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS guidance_visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_uid TEXT,
            classroom_id TEXT DEFAULT '',
            visit_start TIMESTAMP,
            visit_end TIMESTAMP,
            duration_minutes INTEGER,
            FOREIGN KEY (student_uid) REFERENCES students (id)
        )
        ''')

        cursor.execute('''
        CREATE TABLE IF NOT EXISTS teacher_cards (
            nfc_uid TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        ''')

        cursor.execute('''
        CREATE TABLE IF NOT EXISTS teacher_session_events (
            id TEXT PRIMARY KEY,
            classroom_id TEXT NOT NULL,
            action TEXT NOT NULL,
            teacher_uid TEXT DEFAULT '',
            teacher_name TEXT DEFAULT '',
            at TIMESTAMP NOT NULL,
            synced INTEGER DEFAULT 0
        )
        ''')

        cursor.execute('''
        CREATE TABLE IF NOT EXISTS period_records (
            id TEXT PRIMARY KEY,
            classroom_id TEXT NOT NULL,
            date TEXT NOT NULL,
            period TEXT NOT NULL,
            period_start TIMESTAMP,
            period_end TIMESTAMP,
            teacher_uid TEXT DEFAULT '',
            teacher_name TEXT DEFAULT '',
            unclaimed INTEGER DEFAULT 1,
            synced INTEGER DEFAULT 0
        )
        ''')
        
        self.conn.commit()
        self._ensure_classroom_columns()

    def _ensure_classroom_columns(self):
        """Ensure legacy databases contain the classroom_id columns."""
        cursor = self.conn.cursor()
        tables = ["attendance", "bathroom_breaks", "nurse_visits", "water_visits", "guidance_visits"]
        for table in tables:
            cursor.execute(f"PRAGMA table_info({table})")
            columns = [row[1] for row in cursor.fetchall()]
            if "classroom_id" not in columns:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN classroom_id TEXT DEFAULT ''")
        self.conn.commit()

    def set_classroom_id(self, classroom_id: str):
        """Update the active classroom id for future writes."""
        self.classroom_id = classroom_id or ""
    
    def __del__(self):
        """Clean up database connection when object is destroyed"""
        if self.conn:
            self.conn.close()
    
    def add_student(self, nfc_uid, student_id, name):
        """Add a new student to the database"""
        try:
            cursor = self.conn.cursor()
            cursor.execute(
                "INSERT INTO students (id, student_id, name) VALUES (?, ?, ?)",
                (nfc_uid, student_id, name)
            )
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False
    
    def get_student_by_uid(self, nfc_uid):
        """Get student information by NFC UID"""
        if not nfc_uid:
            return None
        raw = str(nfc_uid).strip()
        norm = normalize_nfc_uid(nfc_uid)
        keys = list(dict.fromkeys([k for k in (raw, norm) if k]))
        cursor = self.conn.cursor()
        for key in keys:
            cursor.execute(
                "SELECT student_id, name FROM students WHERE id = ?",
                (key,),
            )
            result = cursor.fetchone()
            if result:
                return result
        return None
    
    def get_student_by_student_id(self, student_id):
        """Get student information by school student_id"""
        cursor = self.conn.cursor()
        for sid in student_id_lookup_variants(student_id):
            cursor.execute(
                "SELECT id, name FROM students WHERE student_id = ?",
                (sid,),
            )
            result = cursor.fetchone()
            if result:
                return result
        return None
    
    def get_identifier(self, nfc_uid=None, student_id=None):
        """Return the identifier to use for breaks/visits: NFC UID if present, else student_id."""
        if nfc_uid:
            return nfc_uid
        elif student_id:
            return student_id
        else:
            return None

    def is_on_break(self, identifier):
        """Check if student is currently on a break by identifier (NFC UID or student_id)"""
        cursor = self.conn.cursor()
        cursor.execute("""
            SELECT id, break_start 
            FROM bathroom_breaks 
            WHERE student_uid = ? 
            AND break_end IS NULL
            AND classroom_id = ?
        """, (identifier, self.classroom_id))
        result = cursor.fetchone()
        return result is not None
    
    def start_bathroom_break(self, identifier):
        """Start a bathroom break for a student by identifier (NFC UID or student_id)"""
        try:
            cursor = self.conn.cursor()
            # Check if any student is currently on a break
            cursor.execute("""
                SELECT s.name 
                FROM bathroom_breaks b
                JOIN students s ON b.student_uid = s.id OR b.student_uid = s.student_id
                WHERE b.break_end IS NULL
                AND b.classroom_id = ?
            """, (self.classroom_id,))
            active_break = cursor.fetchone()
            if active_break:
                return False, f"Another student ({active_break[0]}) is already on a break"
            # Check if this student has an active break
            cursor.execute("""
                SELECT id FROM bathroom_breaks 
                WHERE student_uid = ? 
                AND break_end IS NULL
                AND classroom_id = ?
            """, (identifier, self.classroom_id))
            if cursor.fetchone():
                return False, "Student is already on a break"
            # Start new break
            current_time = datetime.now()
            cursor.execute("""
                INSERT INTO bathroom_breaks (student_uid, classroom_id, break_start)
                VALUES (?, ?, ?)
            """, (identifier, self.classroom_id, current_time))
            self.conn.commit()
            return True, "Break started"
        except Exception as e:
            self.conn.rollback()
            return False, str(e)
    
    def end_bathroom_break(self, identifier):
        """End a bathroom break for a student by identifier (NFC UID or student_id)"""
        print(f"[DB-DEBUG] end_bathroom_break called for identifier: {identifier}")
        try:
            cursor = self.conn.cursor()
            # Get the active break
            print(f"[DB-DEBUG] Querying for active break for {identifier}")
            cursor.execute("""
                SELECT id, break_start 
                FROM bathroom_breaks
                WHERE student_uid = ? 
            AND break_end IS NULL
            AND classroom_id = ?
        """, (identifier, self.classroom_id))
            result = cursor.fetchone()
            print(f"[DB-DEBUG] Query result: {result}")
            
            if not result:
                print(f"[DB-DEBUG] No active break found for {identifier}")
                return False, "Student is not on a break"
                
            break_id, break_start = result
            break_end = datetime.now()
            print(f"[DB-DEBUG] Break ID: {break_id}, Start: {break_start}, End: {break_end}")
            
            # Calculate duration
            try:
                # Try parsing as string first (for old data)
                if isinstance(break_start, str):
                    print(f"[DB-DEBUG] break_start is string, parsing...")
                    try:
                        # Try ISO format first (with T separator)
                        start_dt = datetime.fromisoformat(break_start)
                        print(f"[DB-DEBUG] Parsed using fromisoformat")
                    except ValueError:
                        try:
                            # Try with microseconds
                            start_dt = datetime.strptime(break_start, "%Y-%m-%d %H:%M:%S.%f")
                            print(f"[DB-DEBUG] Parsed using strptime with microseconds")
                        except ValueError:
                            # Try without microseconds
                            start_dt = datetime.strptime(break_start, "%Y-%m-%d %H:%M:%S")
                            print(f"[DB-DEBUG] Parsed using strptime without microseconds")
                else:
                    # Already a datetime object
                    print(f"[DB-DEBUG] break_start is datetime object")
                    start_dt = break_start
            except Exception as e:
                print(f"[DB-DEBUG] Error parsing break_start: {e}")
                start_dt = break_end  # Fallback to avoid errors
            
            duration = int((break_end - start_dt).total_seconds() / 60)
            print(f"[DB-DEBUG] Calculated duration: {duration} minutes")
            print(f"[DB-DEBUG] Updating bathroom_breaks set break_end={break_end}, duration={duration} where id={break_id}")
            
            cursor.execute("""
                UPDATE bathroom_breaks
                SET break_end = ?, duration_minutes = ?
                WHERE id = ?
            """, (break_end, duration, break_id))
            
            rows_affected = cursor.rowcount
            print(f"[DB-DEBUG] UPDATE affected {rows_affected} rows")
            
            self.conn.commit()
            print(f"[DB-DEBUG] Commit successful")
            
            # Verify the update
            cursor.execute("""
                SELECT break_end, duration_minutes 
                FROM bathroom_breaks 
                WHERE id = ?
            """, (break_id,))
            verify_result = cursor.fetchone()
            print(f"[DB-DEBUG] Verification query result: {verify_result}")
            
            return True, "Break ended"
        except Exception as e:
            print(f"[DB-DEBUG] Exception in end_bathroom_break: {e}")
            self.conn.rollback()
            return False, str(e)
    
    def get_today_breaks(self):
        """Get all bathroom breaks for today"""
        cursor = self.conn.cursor()
        today = datetime.now().date()
        
        # Debug: Print the current date we're searching for
        print(f"Searching for breaks on date: {today}")
        
        cursor.execute("""
            SELECT s.student_id, b.break_start, b.break_end, b.duration_minutes
            FROM bathroom_breaks b
            JOIN students s ON b.student_uid = s.id OR b.student_uid = s.student_id
            WHERE date(b.break_start) = ?
            AND b.classroom_id = ?
            ORDER BY b.break_start DESC
        """, (today.strftime("%Y-%m-%d"), self.classroom_id))
        
        results = cursor.fetchall()
        print(f"Found {len(results)} breaks for today")  # Debug log
        
        # Debug: Print raw results
        for result in results:
            print(f"Raw break data: {result}")
        
        # Convert string timestamps to datetime objects
        formatted_results = []
        for student_id, start, end, duration in results:
            try:
                # Try parsing with microseconds first
                start_dt = datetime.strptime(start, "%Y-%m-%d %H:%M:%S.%f") if start else None
                end_dt = datetime.strptime(end, "%Y-%m-%d %H:%M:%S.%f") if end else None
            except ValueError:
                try:
                    # If that fails, try without microseconds
                    start_dt = datetime.strptime(start, "%Y-%m-%d %H:%M:%S") if start else None
                    end_dt = datetime.strptime(end, "%Y-%m-%d %H:%M:%S") if end else None
                except ValueError as e:
                    print(f"Error processing timestamps for student {student_id}: {str(e)}")
                    continue
            
            formatted_results.append((student_id, start_dt, end_dt, duration))
            print(f"Processed break for {student_id}: start={start_dt}, end={end_dt}, duration={duration}")  # Debug log
        
        return formatted_results

    def get_active_outings(self):
        """Return list of active outings (bathroom, nurse, water, guidance) with start times."""
        cursor = self.conn.cursor()
        outings = []

        def parse_dt(value):
            if value is None:
                return None
            if isinstance(value, datetime):
                return value
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                try:
                    return datetime.strptime(value, fmt)
                except (ValueError, TypeError):
                    continue
            try:
                return datetime.fromisoformat(value)
            except Exception:
                return None

        cursor.execute("""
            SELECT s.name, b.break_start, b.student_uid
            FROM bathroom_breaks b
            JOIN students s ON b.student_uid = s.id OR b.student_uid = s.student_id
            WHERE b.break_end IS NULL AND (b.classroom_id = ? OR b.classroom_id IS NULL OR b.classroom_id = '')
            ORDER BY b.break_start ASC
        """, (self.classroom_id,))
        for name, start, uid in cursor.fetchall():
            start_dt = parse_dt(start)
            if start_dt:
                outings.append({'type': 'Bathroom', 'student_name': name, 'student_uid': uid or '', 'start': start_dt})

        cursor.execute("""
            SELECT s.name, n.visit_start, n.student_uid
            FROM nurse_visits n
            JOIN students s ON n.student_uid = s.id OR n.student_uid = s.student_id
            WHERE n.visit_end IS NULL AND (n.classroom_id = ? OR n.classroom_id IS NULL OR n.classroom_id = '')
            ORDER BY n.visit_start ASC
        """, (self.classroom_id,))
        for name, start, uid in cursor.fetchall():
            start_dt = parse_dt(start)
            if start_dt:
                outings.append({'type': 'Nurse', 'student_name': name, 'student_uid': uid or '', 'start': start_dt})

        cursor.execute("""
            SELECT s.name, w.visit_start, w.student_uid
            FROM water_visits w
            JOIN students s ON w.student_uid = s.id OR w.student_uid = s.student_id
            WHERE w.visit_end IS NULL AND (w.classroom_id = ? OR w.classroom_id IS NULL OR w.classroom_id = '')
            ORDER BY w.visit_start ASC
        """, (self.classroom_id,))
        for name, start, uid in cursor.fetchall():
            start_dt = parse_dt(start)
            if start_dt:
                outings.append({'type': 'Water', 'student_name': name, 'student_uid': uid or '', 'start': start_dt})

        cursor.execute("""
            SELECT s.name, g.visit_start, g.student_uid
            FROM guidance_visits g
            JOIN students s ON g.student_uid = s.id OR g.student_uid = s.student_id
            WHERE g.visit_end IS NULL AND (g.classroom_id = ? OR g.classroom_id IS NULL OR g.classroom_id = '')
            ORDER BY g.visit_start ASC
        """, (self.classroom_id,))
        for name, start, uid in cursor.fetchall():
            start_dt = parse_dt(start)
            if start_dt:
                outings.append({'type': 'Guidance', 'student_name': name, 'student_uid': uid or '', 'start': start_dt})

        outings.sort(key=lambda o: o['start'])
        return outings
    
    def import_from_csv(self, csv_file):
        """Import students from a CSV file
        Expected CSV format:
        id,student_id,name
        """
        results = {"success": 0, "failed": 0, "errors": []}
        try:
            with open(csv_file, 'r') as file:
                reader = csv.DictReader(file)
                if not all(col in reader.fieldnames for col in ['id', 'student_id', 'name']):
                    raise ValueError("CSV must contain 'id', 'student_id', and 'name' columns")
                cursor = self.conn.cursor()
                for row in reader:
                    try:
                        nfc_uid = row.get('id')
                        student_id = row.get('student_id')
                        name = row.get('name')
                        if not nfc_uid or not student_id or not name:
                            results["failed"] += 1
                            results["errors"].append(f"Missing data in row: {row}")
                            continue
                        cursor.execute(
                            "INSERT INTO students (id, student_id, name) VALUES (?, ?, ?)",
                            (nfc_uid, student_id, name)
                        )
                        results["success"] += 1
                    except sqlite3.IntegrityError:
                        results["failed"] += 1
                        results["errors"].append(f"Duplicate NFC UID or student ID: {nfc_uid}, {student_id}")
                    except Exception as e:
                        results["failed"] += 1
                        results["errors"].append(f"Error processing row {row}: {str(e)}")
                self.conn.commit()
        except Exception as e:
            results["errors"].append(f"File error: {str(e)}")
            return results
        return results
    
    def import_from_json(self, json_file):
        """Import students from a JSON file
        Expected JSON format:
        [
            {"id": "nfc_uid", "student_id": "123456", "name": "John Doe"},
            ...
        ]
        """
        results = {"success": 0, "failed": 0, "errors": []}
        try:
            with open(json_file, 'r') as file:
                students = json.load(file)
                if not isinstance(students, list):
                    raise ValueError("JSON must contain an array of student objects")
                cursor = self.conn.cursor()
                for student in students:
                    try:
                        nfc_uid = student.get('id')
                        student_id = student.get('student_id')
                        name = student.get('name')
                        if not nfc_uid or not student_id or not name:
                            results["failed"] += 1
                            results["errors"].append(f"Missing data in object: {student}")
                            continue
                        cursor.execute(
                            "INSERT INTO students (id, student_id, name) VALUES (?, ?, ?)",
                            (nfc_uid, student_id, name)
                        )
                        results["success"] += 1
                    except sqlite3.IntegrityError:
                        results["failed"] += 1
                        results["errors"].append(f"Duplicate NFC UID or student ID: {nfc_uid}, {student_id}")
                    except Exception as e:
                        results["failed"] += 1
                        results["errors"].append(f"Error processing student {student}: {str(e)}")
                self.conn.commit()
        except Exception as e:
            results["errors"].append(f"File error: {str(e)}")
            return results
        return results
    
    def is_at_nurse(self, identifier):
        """Check if student is currently at the nurse by identifier (NFC UID or student_id)"""
        cursor = self.conn.cursor()
        cursor.execute("""
            SELECT id, visit_start 
            FROM nurse_visits 
            WHERE student_uid = ? 
            AND visit_end IS NULL
            AND classroom_id = ?
        """, (identifier, self.classroom_id))
        result = cursor.fetchone()
        return result is not None
    
    def start_nurse_visit(self, nfc_uid=None, student_id=None):
        """Start a nurse visit for a student by identifier (NFC UID or student_id)"""
        identifier = self.get_identifier(nfc_uid, student_id)
        try:
            cursor = self.conn.cursor()
            # Check if this student has an active nurse visit
            cursor.execute("""
                SELECT id FROM nurse_visits 
                WHERE student_uid = ? 
                AND visit_end IS NULL
                AND classroom_id = ?
            """, (identifier, self.classroom_id))
            if cursor.fetchone():
                return False, "Student is already at the nurse"
            # Start new nurse visit
            current_time = datetime.now()
            cursor.execute("""
                INSERT INTO nurse_visits (student_uid, classroom_id, visit_start)
                VALUES (?, ?, ?)
            """, (identifier, self.classroom_id, current_time))
            self.conn.commit()
            return True, "Nurse visit started"
        except Exception as e:
            self.conn.rollback()
            return False, str(e)
    
    def end_nurse_visit(self, nfc_uid=None, student_id=None):
        """End a nurse visit for a student by identifier (NFC UID or student_id)"""
        identifier = self.get_identifier(nfc_uid, student_id)
        try:
            cursor = self.conn.cursor()
            # Get the active nurse visit
            cursor.execute("""
                SELECT id, visit_start 
                FROM nurse_visits
                WHERE student_uid = ? 
                AND visit_end IS NULL
                AND classroom_id = ?
            """, (identifier, self.classroom_id))
            result = cursor.fetchone()
            if not result:
                return False, "Student is not at the nurse"
            visit_id, visit_start = result
            visit_end = datetime.now()
            # Calculate duration
            try:
                # Try parsing as string first (for old data)
                if isinstance(visit_start, str):
                    try:
                        # Try ISO format first (with T separator)
                        start_dt = datetime.fromisoformat(visit_start)
                    except ValueError:
                        try:
                            # Try with microseconds
                            start_dt = datetime.strptime(visit_start, "%Y-%m-%d %H:%M:%S.%f")
                        except ValueError:
                            # Try without microseconds
                            start_dt = datetime.strptime(visit_start, "%Y-%m-%d %H:%M:%S")
                else:
                    # Already a datetime object
                    start_dt = visit_start
            except Exception as e:
                print(f"Error parsing visit_start: {e}")
                start_dt = visit_end  # Fallback to avoid errors
            
            duration = int((visit_end - start_dt).total_seconds() / 60)
            cursor.execute("""
                UPDATE nurse_visits
                SET visit_end = ?, duration_minutes = ?
                WHERE id = ?
            """, (visit_end, duration, visit_id))
            self.conn.commit()
            return True, "Nurse visit ended"
        except Exception as e:
            self.conn.rollback()
            return False, str(e)
    
    def get_today_nurse_visits(self):
        """Get all nurse visits for today (returns student_id, start, end, duration)"""
        cursor = self.conn.cursor()
        today = datetime.now().date()
        cursor.execute("""
            SELECT s.student_id, n.visit_start, n.visit_end, n.duration_minutes
            FROM nurse_visits n
            JOIN students s ON n.student_uid = s.id OR n.student_uid = s.student_id
            WHERE date(n.visit_start) = ?
            AND n.classroom_id = ?
            ORDER BY n.visit_start DESC
        """, (today.strftime("%Y-%m-%d"), self.classroom_id))
        results = cursor.fetchall()
        formatted_results = []
        for student_id, start, end, duration in results:
            try:
                start_dt = datetime.strptime(start, "%Y-%m-%d %H:%M:%S.%f") if start else None
                end_dt = datetime.strptime(end, "%Y-%m-%d %H:%M:%S.%f") if end else None
            except ValueError:
                try:
                    start_dt = datetime.strptime(start, "%Y-%m-%d %H:%M:%S") if start else None
                    end_dt = datetime.strptime(end, "%Y-%m-%d %H:%M:%S") if end else None
                except ValueError as e:
                    continue
            formatted_results.append((student_id, start_dt, end_dt, duration))
        return formatted_results
    
    def is_at_water(self, identifier):
        """Check if student is currently at the water fountain by identifier (NFC UID or student_id)"""
        cursor = self.conn.cursor()
        cursor.execute("""
            SELECT id, visit_start 
            FROM water_visits 
            WHERE student_uid = ? 
            AND visit_end IS NULL
            AND classroom_id = ?
        """, (identifier, self.classroom_id))
        result = cursor.fetchone()
        return result is not None
    
    def start_water_visit(self, nfc_uid=None, student_id=None):
        """Start a water fountain visit for a student by identifier (NFC UID or student_id)"""
        identifier = self.get_identifier(nfc_uid, student_id)
        try:
            cursor = self.conn.cursor()
            # Check if this student has an active water visit
            cursor.execute("""
                SELECT id FROM water_visits 
                WHERE student_uid = ? 
                AND visit_end IS NULL
                AND classroom_id = ?
            """, (identifier, self.classroom_id))
            if cursor.fetchone():
                return False, "Student is already at the water fountain"
            # Start new water visit
            current_time = datetime.now()
            cursor.execute("""
                INSERT INTO water_visits (student_uid, classroom_id, visit_start)
                VALUES (?, ?, ?)
            """, (identifier, self.classroom_id, current_time))
            self.conn.commit()
            return True, "Water visit started"
        except Exception as e:
            self.conn.rollback()
            return False, str(e)
    
    def end_water_visit(self, nfc_uid=None, student_id=None):
        """End a water fountain visit for a student by identifier (NFC UID or student_id)"""
        identifier = self.get_identifier(nfc_uid, student_id)
        try:
            cursor = self.conn.cursor()
            # Get the active water visit
            cursor.execute("""
                SELECT id, visit_start 
                FROM water_visits
                WHERE student_uid = ? 
                AND visit_end IS NULL
                AND classroom_id = ?
            """, (identifier, self.classroom_id))
            result = cursor.fetchone()
            if not result:
                return False, "Student is not at the water fountain"
            visit_id, visit_start = result
            visit_end = datetime.now()
            # Calculate duration
            try:
                # Try parsing as string first (for old data)
                if isinstance(visit_start, str):
                    try:
                        # Try ISO format first (with T separator)
                        start_dt = datetime.fromisoformat(visit_start)
                    except ValueError:
                        try:
                            # Try with microseconds
                            start_dt = datetime.strptime(visit_start, "%Y-%m-%d %H:%M:%S.%f")
                        except ValueError:
                            # Try without microseconds
                            start_dt = datetime.strptime(visit_start, "%Y-%m-%d %H:%M:%S")
                else:
                    # Already a datetime object
                    start_dt = visit_start
            except Exception as e:
                print(f"Error parsing visit_start: {e}")
                start_dt = visit_end  # Fallback to avoid errors
            
            duration = int((visit_end - start_dt).total_seconds() / 60)
            cursor.execute("""
                UPDATE water_visits
                SET visit_end = ?, duration_minutes = ?
                WHERE id = ?
            """, (visit_end, duration, visit_id))
            self.conn.commit()
            return True, "Water visit ended"
        except Exception as e:
            self.conn.rollback()
            return False, str(e)

    def is_at_guidance(self, identifier):
        """Check if student is currently at guidance by identifier (NFC UID or student_id)"""
        cursor = self.conn.cursor()
        cursor.execute("""
            SELECT id, visit_start 
            FROM guidance_visits 
            WHERE student_uid = ? 
            AND visit_end IS NULL
            AND classroom_id = ?
        """, (identifier, self.classroom_id))
        result = cursor.fetchone()
        return result is not None
    
    def start_guidance_visit(self, nfc_uid=None, student_id=None):
        """Start a guidance visit for a student by identifier (NFC UID or student_id)"""
        identifier = self.get_identifier(nfc_uid, student_id)
        try:
            cursor = self.conn.cursor()
            cursor.execute("""
                SELECT id FROM guidance_visits 
                WHERE student_uid = ? 
                AND visit_end IS NULL
                AND classroom_id = ?
            """, (identifier, self.classroom_id))
            if cursor.fetchone():
                return False, "Student is already at guidance"
            current_time = datetime.now()
            cursor.execute("""
                INSERT INTO guidance_visits (student_uid, classroom_id, visit_start)
                VALUES (?, ?, ?)
            """, (identifier, self.classroom_id, current_time))
            self.conn.commit()
            return True, "Guidance visit started"
        except Exception as e:
            self.conn.rollback()
            return False, str(e)
    
    def end_guidance_visit(self, nfc_uid=None, student_id=None):
        """End a guidance visit for a student by identifier (NFC UID or student_id)"""
        identifier = self.get_identifier(nfc_uid, student_id)
        try:
            cursor = self.conn.cursor()
            cursor.execute("""
                SELECT id, visit_start 
                FROM guidance_visits
                WHERE student_uid = ? 
                AND visit_end IS NULL
                AND classroom_id = ?
            """, (identifier, self.classroom_id))
            result = cursor.fetchone()
            if not result:
                return False, "Student is not at guidance"
            visit_id, visit_start = result
            visit_end = datetime.now()
            try:
                if isinstance(visit_start, str):
                    try:
                        start_dt = datetime.fromisoformat(visit_start)
                    except ValueError:
                        try:
                            start_dt = datetime.strptime(visit_start, "%Y-%m-%d %H:%M:%S.%f")
                        except ValueError:
                            start_dt = datetime.strptime(visit_start, "%Y-%m-%d %H:%M:%S")
                else:
                    start_dt = visit_start
            except Exception as e:
                print(f"Error parsing visit_start: {e}")
                start_dt = visit_end
            
            duration = int((visit_end - start_dt).total_seconds() / 60)
            cursor.execute("""
                UPDATE guidance_visits
                SET visit_end = ?, duration_minutes = ?
                WHERE id = ?
            """, (visit_end, duration, visit_id))
            self.conn.commit()
            return True, "Guidance visit ended"
        except Exception as e:
            self.conn.rollback()
            return False, str(e)

    def _parse_sqlite_datetime(self, val):
        if val is None:
            return None
        if isinstance(val, datetime):
            return val
        if isinstance(val, str):
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                try:
                    return datetime.strptime(val, fmt)
                except ValueError:
                    continue
            try:
                return datetime.fromisoformat(val.replace(" ", "T"))
            except Exception:
                return None
        return None

    def _period_end_datetime_for_timestamp(self, dt: datetime):
        """End of the school period window that contains dt (uses built-in PERIODS)."""
        t = dt.time()
        for _name, start, end in PERIODS:
            if start <= t <= end:
                return datetime.combine(dt.date(), end)
        return None

    def get_students_on_break(self):
        """Students on an active bathroom break: (nfc_uid_or_id, student_id, name)."""
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT s.id, s.student_id, s.name
            FROM bathroom_breaks b
            JOIN students s ON b.student_uid = s.id OR b.student_uid = s.student_id
            WHERE b.break_end IS NULL AND b.classroom_id = ?
            """,
            (self.classroom_id,),
        )
        return [(row[0], row[1], row[2]) for row in cursor.fetchall()]

    def auto_end_breaks_at_period_end(self):
        """End active bathroom/nurse/water/guidance outings at the end of the period that contained their start time."""
        now = datetime.now()
        cursor = self.conn.cursor()
        try:
            cursor.execute(
                """
                SELECT id, break_start FROM bathroom_breaks
                WHERE break_end IS NULL AND classroom_id = ?
                """,
                (self.classroom_id,),
            )
            for break_id, break_start in cursor.fetchall():
                start_dt = self._parse_sqlite_datetime(break_start)
                if not start_dt:
                    continue
                pe = self._period_end_datetime_for_timestamp(start_dt)
                if not pe or now < pe:
                    continue
                duration = int((pe - start_dt).total_seconds() / 60)
                cursor.execute(
                    """
                    UPDATE bathroom_breaks
                    SET break_end = ?, duration_minutes = ?
                    WHERE id = ?
                    """,
                    (pe, duration, break_id),
                )

            cursor.execute(
                """
                SELECT id, visit_start FROM nurse_visits
                WHERE visit_end IS NULL AND classroom_id = ?
                """,
                (self.classroom_id,),
            )
            for visit_id, visit_start in cursor.fetchall():
                start_dt = self._parse_sqlite_datetime(visit_start)
                if not start_dt:
                    continue
                pe = self._period_end_datetime_for_timestamp(start_dt)
                if not pe or now < pe:
                    continue
                duration = int((pe - start_dt).total_seconds() / 60)
                cursor.execute(
                    """
                    UPDATE nurse_visits
                    SET visit_end = ?, duration_minutes = ?
                    WHERE id = ?
                    """,
                    (pe, duration, visit_id),
                )

            cursor.execute(
                """
                SELECT id, visit_start FROM water_visits
                WHERE visit_end IS NULL AND classroom_id = ?
                """,
                (self.classroom_id,),
            )
            for visit_id, visit_start in cursor.fetchall():
                start_dt = self._parse_sqlite_datetime(visit_start)
                if not start_dt:
                    continue
                pe = self._period_end_datetime_for_timestamp(start_dt)
                if not pe or now < pe:
                    continue
                duration = int((pe - start_dt).total_seconds() / 60)
                cursor.execute(
                    """
                    UPDATE water_visits
                    SET visit_end = ?, duration_minutes = ?
                    WHERE id = ?
                    """,
                    (pe, duration, visit_id),
                )

            cursor.execute(
                """
                SELECT id, visit_start FROM guidance_visits
                WHERE visit_end IS NULL AND classroom_id = ?
                """,
                (self.classroom_id,),
            )
            for visit_id, visit_start in cursor.fetchall():
                start_dt = self._parse_sqlite_datetime(visit_start)
                if not start_dt:
                    continue
                pe = self._period_end_datetime_for_timestamp(start_dt)
                if not pe or now < pe:
                    continue
                duration = int((pe - start_dt).total_seconds() / 60)
                cursor.execute(
                    """
                    UPDATE guidance_visits
                    SET visit_end = ?, duration_minutes = ?
                    WHERE id = ?
                    """,
                    (pe, duration, visit_id),
                )

            self.conn.commit()
        except Exception as e:
            self.conn.rollback()
            print(f"[DB] auto_end_breaks_at_period_end: {e}")

    # ------------------------------------------------------------------
    # Teacher cards and classroom login/logout
    # ------------------------------------------------------------------

    def upsert_teacher_card(self, nfc_uid, name):
        """Save or rename a shared teacher card locally."""
        uid = normalize_nfc_uid(nfc_uid or "")
        teacher_name = (name or "").strip()
        if not uid or not teacher_name:
            return False
        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT INTO teacher_cards (nfc_uid, name, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(nfc_uid) DO UPDATE SET
                name = excluded.name,
                updated_at = excluded.updated_at
            """,
            (uid, teacher_name, datetime.now().isoformat()),
        )
        self.conn.commit()
        return True

    def delete_teacher_card(self, nfc_uid):
        uid = normalize_nfc_uid(nfc_uid or "")
        if not uid:
            return False
        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM teacher_cards WHERE nfc_uid = ?", (uid,))
        self.conn.commit()
        return cursor.rowcount > 0

    def get_teacher_cards(self):
        """Return {nfc_uid: name} for every enrolled teacher card."""
        cursor = self.conn.cursor()
        cursor.execute("SELECT nfc_uid, name FROM teacher_cards")
        return {normalize_nfc_uid(uid): name for uid, name in cursor.fetchall()}

    def get_teacher_card_name(self, nfc_uid):
        uid = normalize_nfc_uid(nfc_uid or "")
        if not uid:
            return None
        cursor = self.conn.cursor()
        cursor.execute("SELECT name FROM teacher_cards WHERE nfc_uid = ?", (uid,))
        row = cursor.fetchone()
        return row[0] if row else None

    def add_teacher_session_event(self, event, synced=False):
        """Persist one login/logout event. event needs id, classroom_id, action, at."""
        event_id = str(event.get("id") or "").strip()
        classroom_id = str(event.get("classroom_id") or "").strip()
        action = str(event.get("action") or "").strip().lower()
        at = event.get("at")
        if not event_id or not classroom_id or action not in ("login", "logout") or not at:
            return False
        if hasattr(at, "isoformat"):
            at_value = at.isoformat()
        else:
            at_value = str(at)
        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT OR REPLACE INTO teacher_session_events
            (id, classroom_id, action, teacher_uid, teacher_name, at, synced)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                classroom_id,
                action,
                normalize_nfc_uid(event.get("teacher_uid") or ""),
                str(event.get("teacher_name") or "").strip(),
                at_value,
                1 if synced else 0,
            ),
        )
        self.conn.commit()
        return True

    def list_teacher_session_events(self, classroom_id, on_date=None):
        """Events for a classroom, optionally limited to one calendar date."""
        classroom_id = str(classroom_id or "").strip()
        cursor = self.conn.cursor()
        if on_date is None:
            cursor.execute(
                """
                SELECT id, classroom_id, action, teacher_uid, teacher_name, at
                FROM teacher_session_events
                WHERE classroom_id = ?
                ORDER BY at ASC
                """,
                (classroom_id,),
            )
        else:
            day = on_date.isoformat() if hasattr(on_date, "isoformat") else str(on_date)
            cursor.execute(
                """
                SELECT id, classroom_id, action, teacher_uid, teacher_name, at
                FROM teacher_session_events
                WHERE classroom_id = ? AND substr(at, 1, 10) = ?
                ORDER BY at ASC
                """,
                (classroom_id, day),
            )
        rows = cursor.fetchall()
        return [
            {
                "id": row[0],
                "classroom_id": row[1],
                "action": row[2],
                "teacher_uid": row[3] or "",
                "teacher_name": row[4] or "",
                "at": row[5],
            }
            for row in rows
        ]

    def unsynced_teacher_session_events(self):
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT id, classroom_id, action, teacher_uid, teacher_name, at
            FROM teacher_session_events
            WHERE synced = 0
            ORDER BY at ASC
            """
        )
        return [
            {
                "id": row[0],
                "classroom_id": row[1],
                "action": row[2],
                "teacher_uid": row[3] or "",
                "teacher_name": row[4] or "",
                "at": row[5],
            }
            for row in cursor.fetchall()
        ]

    def mark_teacher_session_events_synced(self, event_ids):
        if not event_ids:
            return
        cursor = self.conn.cursor()
        cursor.executemany(
            "UPDATE teacher_session_events SET synced = 1 WHERE id = ?",
            [(event_id,) for event_id in event_ids],
        )
        self.conn.commit()

    def upsert_period_record(self, record, synced=False):
        record_id = str(record.get("id") or "").strip()
        if not record_id:
            classroom_id = str(record.get("classroom_id") or "").strip()
            day = str(record.get("date") or "").strip()
            period = str(record.get("period") or "").strip()
            record_id = f"{classroom_id}_{day}_{period}"
        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT OR REPLACE INTO period_records
            (id, classroom_id, date, period, period_start, period_end,
             teacher_uid, teacher_name, unclaimed, synced)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                str(record.get("classroom_id") or "").strip(),
                str(record.get("date") or "").strip(),
                str(record.get("period") or "").strip(),
                record.get("period_start") or "",
                record.get("period_end") or "",
                str(record.get("teacher_uid") or "").strip(),
                str(record.get("teacher_name") or "").strip(),
                1 if record.get("unclaimed") else 0,
                1 if synced else 0,
            ),
        )
        self.conn.commit()
        return record_id

    def unsynced_period_records(self):
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT id, classroom_id, date, period, period_start, period_end,
                   teacher_uid, teacher_name, unclaimed
            FROM period_records
            WHERE synced = 0
            """
        )
        return [
            {
                "id": row[0],
                "classroom_id": row[1],
                "date": row[2],
                "period": row[3],
                "period_start": row[4],
                "period_end": row[5],
                "teacher_uid": row[6] or "",
                "teacher_name": row[7] or "",
                "unclaimed": bool(row[8]),
            }
            for row in cursor.fetchall()
        ]

    def mark_period_records_synced(self, record_ids):
        if not record_ids:
            return
        cursor = self.conn.cursor()
        cursor.executemany(
            "UPDATE period_records SET synced = 1 WHERE id = ?",
            [(record_id,) for record_id in record_ids],
        )
        self.conn.commit()
