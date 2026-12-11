"""
Firebase Firestore Database Module

This module handles all data storage operations using Firebase Firestore.
All data (students, breaks, nurse visits) is stored in Firestore.
"""

import firebase_admin
from firebase_admin import credentials, firestore
from datetime import datetime, time, timedelta
import os
import threading
from typing import Callable, Optional, Tuple, List, Dict

from student_db import (
    normalize_nfc_uid,
    student_id_firestore_values,
    normalize_student_id_key,
    PERIODS,
)


_FF = firestore.FieldFilter


class FirebaseDatabase:
    """Database class that uses Firebase Firestore for all data storage operations."""
    
    def __init__(self, credentials_file="firebase-service-account.json", classroom_context=None):
        self.credentials_file = credentials_file
        self.db = None
        self.periods = PERIODS  # Default periods, will be updated from Firestore
        self.classroom_context = classroom_context or {}
        self.classroom_id = self.classroom_context.get('classroom_id', '')
        self.classroom_label = self.classroom_context.get('classroom_label', '')
        self.teacher_name = self.classroom_context.get('teacher_name', '')
        self._outing_watchers: List = []
        self._outing_listener_lock = threading.Lock()
        self._outing_snapshots: Dict[str, List[Dict]] = {}
        self._outing_listener_callback: Optional[Callable] = None
        self.init_connection()
        self.load_periods()  # Load periods from Firestore on init

    def update_classroom_context(self, classroom_context):
        """Update classroom metadata for tagging/filtering."""
        self.classroom_context = classroom_context or {}
        self.classroom_id = self.classroom_context.get('classroom_id', '')
        self.classroom_label = self.classroom_context.get('classroom_label', '')
        self.teacher_name = self.classroom_context.get('teacher_name', '')

    def _classroom_metadata(self) -> Dict[str, str]:
        """Return the classroom metadata payload for Firestore documents."""
        return {
            'classroom_id': self.classroom_id or '',
            'classroom_label': self.classroom_label or '',
            'teacher_name': self.teacher_name or ''
        }

    def _classroom_id_value(self) -> str:
        """Return the normalized classroom_id for filtering."""
        return self.classroom_id or ''

    def backfill_active_records(self):
        """Add classroom metadata to active outing documents that are missing it."""
        if not self.classroom_id:
            print("[FIREBASE] Classroom ID not configured - skipping backfill")
            return

        try:
            metadata = self._classroom_metadata()
            updated = {
                'bathroom_breaks': 0,
                'nurse_visits': 0,
                'water_visits': 0,
                'guidance_visits': 0
            }

            def _backfill_active(collection_name, end_field):
                collection_ref = self.db.collection(collection_name)
                active_docs = collection_ref.where(filter=_FF(end_field, '==', None)).get()
                for doc in active_docs:
                    data = doc.to_dict()
                    if data.get('classroom_id'):
                        continue
                    doc.reference.update(metadata)
                    updated[collection_name] += 1

            _backfill_active('bathroom_breaks', 'break_end')
            _backfill_active('nurse_visits', 'visit_end')
            _backfill_active('water_visits', 'visit_end')
            _backfill_active('guidance_visits', 'visit_end')

            print(f"[FIREBASE] Backfill complete: {updated}")
        except Exception as exc:
            print(f"[FIREBASE] Backfill error: {exc}")
    
    def init_connection(self):
        """Initialize connection to Firebase Firestore"""
        try:
            # Check if Firebase app is already initialized
            if not firebase_admin._apps:
                # Initialize Firebase Admin SDK
                if os.path.exists(self.credentials_file):
                    cred = credentials.Certificate(self.credentials_file)
                    firebase_admin.initialize_app(cred)
                    print(f"[FIREBASE] Initialized with credentials from {self.credentials_file}")
                else:
                    print(f"[FIREBASE] Warning: Credentials file not found at {self.credentials_file}")
                    print("[FIREBASE] Attempting to initialize with default credentials...")
                    firebase_admin.initialize_app()
            
            # Get Firestore client
            self.db = firestore.client()
            print("[FIREBASE] Connected to Firestore database")
            
        except Exception as e:
            print(f"[FIREBASE] Error connecting to Firestore: {e}")
            raise
    
    def load_periods(self):
        """Load school periods from Firestore"""
        try:
            doc = self.db.collection('settings').document('periods').get()
            if doc.exists:
                data = doc.to_dict()
                periods_data = data.get('periods', [])
                
                # Convert periods data to the format used by the app
                # Each period has: name, start_hour, start_minute, end_hour, end_minute
                self.periods = []
                for period in periods_data:
                    name = period.get('name', '')
                    start_time = time(period['start_hour'], period['start_minute'])
                    end_time = time(period['end_hour'], period['end_minute'])
                    self.periods.append((name, start_time, end_time))
                
                print(f"[FIREBASE] Loaded {len(self.periods)} periods from Firestore")
            else:
                # No periods in Firestore, use defaults
                print("[FIREBASE] No periods found in Firestore, using default periods")
                self.periods = PERIODS
                
        except Exception as e:
            print(f"[FIREBASE] Error loading periods: {e}")
            print("[FIREBASE] Using default periods")
            self.periods = PERIODS

    def ping_firestore(self) -> Tuple[bool, str]:
        """Lightweight read to verify Firestore is reachable."""
        try:
            self.db.collection('settings').document('periods').get()
            return True, "Firestore responded"
        except Exception as e:
            return False, str(e)
    
    def get_periods(self) -> List[Tuple]:
        """Get the current periods configuration"""
        return self.periods
    
    def get_period_for_time(self, dt):
        """Get the current period and end time for a given datetime"""
        t = dt.time()
        for period, start, end in self.periods:
            if start <= t <= end:
                return period, end
        return None, None

    def _period_end_datetime_for_timestamp(self, dt: datetime) -> Optional[datetime]:
        """
        End-of-period datetime (today's date) for the school period whose window contains dt.
        Used to auto-close outings that started during that period when now passes period end.
        """
        t = dt.time()
        for _name, start, end in self.periods:
            if start <= t <= end:
                return datetime.combine(dt.date(), end)
        return None

    def add_student(self, nfc_uid: str, student_id: str, name: str) -> bool:
        """Add a new student to the Firestore database"""
        try:
            students_ref = self.db.collection('students')
            
            # Check if student already exists by NFC UID
            if nfc_uid:
                doc = students_ref.document(nfc_uid).get()
                if doc.exists:
                    return False
            
            # Check if student_id already exists
            query = students_ref.where(filter=_FF('student_id', '==', student_id)).limit(1).get()
            if len(list(query)) > 0:
                return False
            
            # Use NFC UID as document ID if available, otherwise use student_id
            doc_id = nfc_uid if nfc_uid else student_id
            
            # Add new student
            student_data = {
                'nfc_uid': nfc_uid or '',
                'student_id': student_id,
                'name': name,
                'created_at': firestore.SERVER_TIMESTAMP
            }
            
            students_ref.document(doc_id).set(student_data)
            print(f"[FIREBASE] Added student: {name} (ID: {student_id})")
            return True
            
        except Exception as e:
            print(f"[FIREBASE] Error adding student: {e}")
            return False
    
    def _student_row_from_doc(self, doc) -> Optional[Tuple[str, str]]:
        """Return (student_id_str, name) from a Firestore student document."""
        data = doc.to_dict() or {}
        name = data.get('name')
        if name is None:
            return None
        sid = data.get('student_id')
        sid_str = "" if sid is None else str(sid).strip()
        return (sid_str, str(name))

    def get_student_by_uid(self, nfc_uid: str) -> Optional[Tuple[str, str]]:
        """
        Get student information by NFC UID.

        Looks up by document ID (legacy) and by the nfc_uid field (imports / auto IDs).
        """
        raw = (nfc_uid or "").strip()
        if not raw:
            return None
        norm = normalize_nfc_uid(nfc_uid)
        variants = list(dict.fromkeys([v for v in (raw, norm) if v]))
        try:
            students_ref = self.db.collection('students')
            for uid in variants:
                doc = students_ref.document(uid).get()
                if doc.exists:
                    row = self._student_row_from_doc(doc)
                    if row:
                        return row
            for uid in variants:
                query = students_ref.where(filter=_FF("nfc_uid", "==", uid)).limit(1).get()
                for doc in query:
                    row = self._student_row_from_doc(doc)
                    if row:
                        return row
            return None
        except Exception as e:
            print(f"[FIREBASE] Error getting student by UID: {e}")
            raise

    def get_student_by_student_id(self, student_id: str) -> Optional[Tuple[str, str]]:
        """Get student information by school student_id (string or int in Firestore)."""
        try:
            students_ref = self.db.collection("students")
            sid_key = normalize_student_id_key(student_id)
            for val in student_id_firestore_values(student_id):
                query = students_ref.where(filter=_FF("student_id", "==", val)).limit(1).get()
                for doc in query:
                    row = self._student_row_from_doc(doc)
                    if row:
                        nfc = doc.to_dict().get("nfc_uid", "") or ""
                        return (str(nfc).strip(), row[1])
            # Document ID is often the school ID when nfc_uid was empty at creation
            if sid_key:
                doc = students_ref.document(sid_key).get()
                if doc.exists:
                    row = self._student_row_from_doc(doc)
                    if row:
                        nfc = doc.to_dict().get("nfc_uid", "") or ""
                        return (str(nfc).strip(), row[1])
            return None
        except Exception as e:
            print(f"[FIREBASE] Error getting student by ID: {e}")
            raise
    
    def get_identifier(self, nfc_uid: Optional[str] = None, student_id: Optional[str] = None) -> Optional[str]:
        """Return the identifier to use: NFC UID if present, else student_id."""
        if nfc_uid is not None:
            nu = normalize_nfc_uid(nfc_uid)
            nfc_uid = nu if nu else None
        if student_id is not None:
            student_id = normalize_student_id_key(student_id) or None
        if nfc_uid:
            return nfc_uid
        if student_id:
            return student_id
        return None
    
    def get_student_name(self, identifier: str) -> str:
        """Get student name by identifier (NFC UID or Student ID)"""
        if not identifier:
            return "Unknown Student"
        try:
            info = self.get_student_by_uid(identifier)
            if info:
                return info[1]
            info = self.get_student_by_student_id(identifier)
            if info:
                return info[1]
            return "Unknown Student"
        except Exception as e:
            print(f"[FIREBASE] Error getting student name: {e}")
            return "Unknown Student"
    
    def is_on_break(self, identifier: str) -> bool:
        """Check if student is currently on a bathroom break"""
        try:
            breaks_ref = self.db.collection('bathroom_breaks')
            query = (
                breaks_ref
                .where(filter=_FF('student_uid', '==', identifier))
                .where(filter=_FF('break_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .limit(1)
                .get()
            )
            
            return len(list(query)) > 0
            
        except Exception as e:
            print(f"[FIREBASE] Error checking break status: {e}")
            return False
    
    def start_bathroom_break(self, identifier: str) -> Tuple[bool, str]:
        """Start a bathroom break for a student"""
        try:
            # Check if this student has an active break - if so, end it
            if self.is_on_break(identifier):
                print(f"[FIREBASE] Student {identifier} is already on a break, ending current break...")
                success, message = self.end_bathroom_break(identifier)
                if success:
                    print(f"[FIREBASE] Ended previous break: {message}")
                    return True, "Previous break ended, ready for new activities"
                else:
                    return False, f"Failed to end previous break: {message}"
            
            # Check if any OTHER student is currently on a break
            breaks_ref = self.db.collection('bathroom_breaks')
            query = (
                breaks_ref
                .where(filter=_FF('break_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )
            
            for doc in query:
                data = doc.to_dict()
                if data['student_uid'] != identifier:
                    active_student = data['student_uid']
                    student_name = self.get_student_name(active_student)
                    return False, f"Another student ({student_name}) is already on a break"
            
            # Get student name and start new break
            student_name = self.get_student_name(identifier)
            current_time = datetime.now().isoformat()
            
            break_data = {
                'student_uid': identifier,
                'student_name': student_name,
                'break_start': current_time,
                'break_end': None,
                'duration_minutes': None
            }
            break_data.update(self._classroom_metadata())
            
            breaks_ref.add(break_data)
            
            return True, "Break started"
            
        except Exception as e:
            print(f"[FIREBASE] Error starting bathroom break: {e}")
            return False, str(e)
    
    def end_bathroom_break(self, identifier: str) -> Tuple[bool, str]:
        """End a bathroom break for a student"""
        try:
            breaks_ref = self.db.collection('bathroom_breaks')
            query = (
                breaks_ref
                .where(filter=_FF('student_uid', '==', identifier))
                .where(filter=_FF('break_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )
            
            for doc in query:
                data = doc.to_dict()
                
                # Calculate duration
                start_time = datetime.fromisoformat(data['break_start'])
                end_time = datetime.now()
                duration = int((end_time - start_time).total_seconds() / 60)
                
                # Update the document
                doc.reference.update({
                    'break_end': end_time.isoformat(),
                    'duration_minutes': duration
                })
                
                return True, "Break ended"
            
            return False, "Student is not on a break"
            
        except Exception as e:
            print(f"[FIREBASE] Error ending bathroom break: {e}")
            return False, str(e)
    
    def is_at_nurse(self, identifier: str) -> bool:
        """Check if student is currently at the nurse"""
        try:
            nurse_ref = self.db.collection('nurse_visits')
            query = (
                nurse_ref
                .where(filter=_FF('student_uid', '==', identifier))
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .limit(1)
                .get()
            )
            
            return len(list(query)) > 0
            
        except Exception as e:
            print(f"[FIREBASE] Error checking nurse status: {e}")
            return False
    
    def has_students_out(self) -> bool:
        """Check if any students are currently out (bathroom, nurse, water, or guidance)"""
        try:
            # Check for active bathroom breaks
            breaks_ref = self.db.collection('bathroom_breaks')
            breaks_query = (
                breaks_ref
                .where(filter=_FF('break_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .limit(1)
                .get()
            )
            
            if len(list(breaks_query)) > 0:
                return True
            
            # Check for active nurse visits
            nurse_ref = self.db.collection('nurse_visits')
            nurse_query = (
                nurse_ref
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .limit(1)
                .get()
            )
            
            if len(list(nurse_query)) > 0:
                return True
            
            # Check for active water visits
            water_ref = self.db.collection('water_visits')
            water_query = (
                water_ref
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .limit(1)
                .get()
            )
            
            if len(list(water_query)) > 0:
                return True

            # Check for active guidance visits
            guidance_ref = self.db.collection('guidance_visits')
            guidance_query = (
                guidance_ref
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .limit(1)
                .get()
            )

            if len(list(guidance_query)) > 0:
                return True
            
            return False
            
        except Exception as e:
            print(f"[FIREBASE] Error checking if students are out: {e}")
            return False
    
    def get_students_without_nfc_uid(self) -> List[Dict]:
        """Get list of students who don't have an NFC UID assigned"""
        try:
            students_ref = self.db.collection('students')
            query = students_ref.where(filter=_FF('nfc_uid', '==', '')).get()
            
            unassigned_students = []
            for i, doc in enumerate(query):
                data = doc.to_dict()
                unassigned_students.append({
                    'student_id': data['student_id'],
                    'name': data['name'],
                    'row_number': i + 1
                })
            
            return unassigned_students
            
        except Exception as e:
            print(f"[FIREBASE] Error getting students without NFC UID: {e}")
            return []

    def get_active_outings(self) -> List[Dict]:
        """Return active outings with start times for this classroom."""
        outings = []

        def _collect(collection_name, end_field, outing_type, time_field):
            collection_ref = self.db.collection(collection_name)
            query = (
                collection_ref
                .where(filter=_FF(end_field, '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )
            for doc in query:
                data = doc.to_dict()
                start_str = data.get(time_field)
                if not start_str:
                    continue
                try:
                    start_dt = datetime.fromisoformat(start_str)
                except Exception:
                    continue
                outings.append({
                    'type': outing_type,
                    'student_name': data.get('student_name', 'Unknown'),
                    'student_uid': data.get('student_uid', ''),
                    'start': start_dt,
                })

        _collect('bathroom_breaks', 'break_end', 'Bathroom', 'break_start')
        _collect('nurse_visits', 'visit_end', 'Nurse', 'visit_start')
        _collect('water_visits', 'visit_end', 'Water', 'visit_start')
        _collect('guidance_visits', 'visit_end', 'Guidance', 'visit_start')

        outings.sort(key=lambda o: o['start'])
        return outings

    # ------------------------------------------------------------------
    # Real-time outing listeners (on_snapshot)
    # ------------------------------------------------------------------

    def start_outing_listeners(self, classroom_id: str, callback: Callable[[List[Dict]], None]):
        """Start 4 on_snapshot listeners for active outings in this classroom.

        *callback* receives a merged, sorted list of active outings every time any
        of the four collections changes.  The callback is invoked from a
        background gRPC thread; callers must handle thread safety.
        """
        self.stop_outing_listeners()

        self._outing_listener_callback = callback
        self._outing_snapshots = {
            "bathroom_breaks": [],
            "nurse_visits": [],
            "water_visits": [],
            "guidance_visits": [],
        }

        specs = [
            ("bathroom_breaks", "break_end",  "Bathroom", "break_start"),
            ("nurse_visits",    "visit_end",  "Nurse",    "visit_start"),
            ("water_visits",    "visit_end",  "Water",    "visit_start"),
            ("guidance_visits", "visit_end",  "Guidance", "visit_start"),
        ]

        for collection_name, end_field, outing_type, time_field in specs:
            query = (
                self.db.collection(collection_name)
                .where(filter=_FF(end_field, "==", None))
                .where(filter=_FF("classroom_id", "==", classroom_id or ""))
            )

            def _make_handler(col_name, o_type, t_field):
                def _on_snapshot(query_snapshot, changes, read_time):
                    entries = []
                    for doc in query_snapshot:
                        data = doc.to_dict()
                        start_str = data.get(t_field)
                        if not start_str:
                            continue
                        try:
                            start_dt = datetime.fromisoformat(start_str)
                        except Exception:
                            continue
                        entries.append({
                            "type": o_type,
                            "student_name": data.get("student_name", "Unknown"),
                            "student_uid": data.get("student_uid", ""),
                            "start": start_dt,
                        })
                    with self._outing_listener_lock:
                        self._outing_snapshots[col_name] = entries
                        merged = self._merge_outing_snapshots()
                    if self._outing_listener_callback is not None:
                        try:
                            self._outing_listener_callback(merged)
                        except Exception as exc:
                            print(f"[FIREBASE] Outing listener callback error: {exc}")
                return _on_snapshot
            handler = _make_handler(collection_name, outing_type, time_field)
            watcher = query.on_snapshot(handler)
            self._outing_watchers.append(watcher)

        print(f"[FIREBASE] Started 4 outing listeners for classroom '{classroom_id}'")

    def stop_outing_listeners(self):
        """Unsubscribe all active outing snapshot listeners."""
        for watcher in self._outing_watchers:
            try:
                watcher.unsubscribe()
            except Exception as exc:
                print(f"[FIREBASE] Error unsubscribing outing listener: {exc}")
        if self._outing_watchers:
            print(f"[FIREBASE] Stopped {len(self._outing_watchers)} outing listener(s)")
        self._outing_watchers.clear()
        self._outing_listener_callback = None

    def _merge_outing_snapshots(self) -> List[Dict]:
        """Merge per-collection snapshots into one sorted list.

        Caller must hold ``_outing_listener_lock``."""
        merged: List[Dict] = []
        for entries in self._outing_snapshots.values():
            merged.extend(entries)
        merged.sort(key=lambda o: o["start"])
        return merged

    def link_nfc_card_to_student(self, nfc_uid: str, student_id: str) -> Tuple[bool, str]:
        """Link an NFC card UID to a student"""
        try:
            students_ref = self.db.collection('students')
            query_docs = []
            for val in student_id_firestore_values(student_id):
                query_docs = list(students_ref.where(filter=_FF("student_id", "==", val)).limit(1).get())
                if query_docs:
                    break

            uid_doc = normalize_nfc_uid(nfc_uid)
            sid_store = normalize_student_id_key(student_id)

            for doc in query_docs:
                data = doc.to_dict()
                student_name = data['name']
                
                # Delete old document
                doc.reference.delete()
                
                # Create new document with NFC UID as ID
                new_data = {
                    'nfc_uid': uid_doc,
                    'student_id': sid_store,
                    'name': student_name,
                    'created_at': data.get('created_at', firestore.SERVER_TIMESTAMP)
                }
                students_ref.document(uid_doc).set(new_data)
                
                print(f"[FIREBASE] Linked NFC UID {uid_doc} to student {student_name} (ID: {sid_store})")
                return True, f"Card linked to {student_name}"
            
            return False, "Student not found"
            
        except Exception as e:
            print(f"[FIREBASE] Error linking NFC card: {e}")
            return False, str(e)
    
    def start_nurse_visit(self, nfc_uid: Optional[str] = None, student_id: Optional[str] = None) -> Tuple[bool, str]:
        """Start a nurse visit for a student"""
        try:
            identifier = self.get_identifier(nfc_uid, student_id)
            # Check if this student has an active nurse visit - if so, end it
            if self.is_at_nurse(identifier):
                print(f"[FIREBASE] Student {identifier} is already at nurse, ending current visit...")
                success, message = self.end_nurse_visit(nfc_uid=nfc_uid, student_id=student_id)
                if success:
                    print(f"[FIREBASE] Ended previous nurse visit: {message}")
                    return True, "Previous nurse visit ended, ready for new activities"
                else:
                    return False, f"Failed to end previous nurse visit: {message}"
            
            # Get student name and start new nurse visit
            student_name = self.get_student_name(identifier)
            current_time = datetime.now().isoformat()
            
            visit_data = {
                'student_uid': identifier,
                'student_name': student_name,
                'visit_start': current_time,
                'visit_end': None,
                'duration_minutes': None
            }
            visit_data.update(self._classroom_metadata())
            
            self.db.collection('nurse_visits').add(visit_data)
            
            return True, "Nurse visit started"
            
        except Exception as e:
            print(f"[FIREBASE] Error starting nurse visit: {e}")
            return False, str(e)
    
    def end_nurse_visit(self, nfc_uid: Optional[str] = None, student_id: Optional[str] = None) -> Tuple[bool, str]:
        """End a nurse visit for a student"""
        try:
            identifier = self.get_identifier(nfc_uid, student_id)
            nurse_ref = self.db.collection('nurse_visits')
            query = (
                nurse_ref
                .where(filter=_FF('student_uid', '==', identifier))
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )
            
            for doc in query:
                data = doc.to_dict()
                
                # Calculate duration
                start_time = datetime.fromisoformat(data['visit_start'])
                end_time = datetime.now()
                duration = int((end_time - start_time).total_seconds() / 60)
                
                # Update the document
                doc.reference.update({
                    'visit_end': end_time.isoformat(),
                    'duration_minutes': duration
                })
                
                return True, "Nurse visit ended"
            
            return False, "Student is not at the nurse"
            
        except Exception as e:
            print(f"[FIREBASE] Error ending nurse visit: {e}")
            return False, str(e)
    
    def is_at_water(self, identifier: str) -> bool:
        """Check if student is currently at the water fountain"""
        try:
            water_ref = self.db.collection('water_visits')
            query = (
                water_ref
                .where(filter=_FF('student_uid', '==', identifier))
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .limit(1)
                .get()
            )
            
            return len(list(query)) > 0
            
        except Exception as e:
            print(f"[FIREBASE] Error checking water status: {e}")
            return False
    
    def start_water_visit(self, nfc_uid: Optional[str] = None, student_id: Optional[str] = None) -> Tuple[bool, str]:
        """Start a water fountain visit for a student"""
        try:
            identifier = self.get_identifier(nfc_uid, student_id)
            # Check if this student has an active water visit - if so, end it
            if self.is_at_water(identifier):
                print(f"[FIREBASE] Student {identifier} is already at water fountain, ending current visit...")
                success, message = self.end_water_visit(nfc_uid=nfc_uid, student_id=student_id)
                if success:
                    print(f"[FIREBASE] Ended previous water visit: {message}")
                    return True, "Previous water visit ended, ready for new activities"
                else:
                    return False, f"Failed to end previous water visit: {message}"
            
            # Get student name and start new water visit
            student_name = self.get_student_name(identifier)
            current_time = datetime.now().isoformat()
            
            visit_data = {
                'student_uid': identifier,
                'student_name': student_name,
                'visit_start': current_time,
                'visit_end': None,
                'duration_minutes': None
            }
            visit_data.update(self._classroom_metadata())
            
            self.db.collection('water_visits').add(visit_data)
            
            return True, "Water visit started"
            
        except Exception as e:
            print(f"[FIREBASE] Error starting water visit: {e}")
            return False, str(e)
    
    def end_water_visit(self, nfc_uid: Optional[str] = None, student_id: Optional[str] = None) -> Tuple[bool, str]:
        """End a water fountain visit for a student"""
        try:
            identifier = self.get_identifier(nfc_uid, student_id)
            water_ref = self.db.collection('water_visits')
            query = (
                water_ref
                .where(filter=_FF('student_uid', '==', identifier))
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )
            
            for doc in query:
                data = doc.to_dict()
                
                # Calculate duration
                start_time = datetime.fromisoformat(data['visit_start'])
                end_time = datetime.now()
                duration = int((end_time - start_time).total_seconds() / 60)
                
                # Update the document
                doc.reference.update({
                    'visit_end': end_time.isoformat(),
                    'duration_minutes': duration
                })
                
                return True, "Water visit ended"
            
            return False, "Student is not at the water fountain"
            
        except Exception as e:
            print(f"[FIREBASE] Error ending water visit: {e}")
            return False, str(e)

    def is_at_guidance(self, identifier: str) -> bool:
        """Check if student is currently at guidance"""
        try:
            guidance_ref = self.db.collection('guidance_visits')
            query = (
                guidance_ref
                .where(filter=_FF('student_uid', '==', identifier))
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .limit(1)
                .get()
            )
            return len(list(query)) > 0
        except Exception as e:
            print(f"[FIREBASE] Error checking guidance status: {e}")
            return False

    def start_guidance_visit(self, nfc_uid: Optional[str] = None, student_id: Optional[str] = None) -> Tuple[bool, str]:
        """Start a guidance visit for a student"""
        try:
            identifier = self.get_identifier(nfc_uid, student_id)
            if self.is_at_guidance(identifier):
                print(f"[FIREBASE] Student {identifier} is already at guidance, ending current visit...")
                success, message = self.end_guidance_visit(nfc_uid=nfc_uid, student_id=student_id)
                if success:
                    print(f"[FIREBASE] Ended previous guidance visit: {message}")
                    return True, "Previous guidance visit ended, ready for new activities"
                else:
                    return False, f"Failed to end previous guidance visit: {message}"

            student_name = self.get_student_name(identifier)
            current_time = datetime.now().isoformat()
            visit_data = {
                'student_uid': identifier,
                'student_name': student_name,
                'visit_start': current_time,
                'visit_end': None,
                'duration_minutes': None
            }
            visit_data.update(self._classroom_metadata())
            self.db.collection('guidance_visits').add(visit_data)
            return True, "Guidance visit started"
        except Exception as e:
            print(f"[FIREBASE] Error starting guidance visit: {e}")
            return False, str(e)

    def end_guidance_visit(self, nfc_uid: Optional[str] = None, student_id: Optional[str] = None) -> Tuple[bool, str]:
        """End a guidance visit for a student"""
        try:
            identifier = self.get_identifier(nfc_uid, student_id)
            guidance_ref = self.db.collection('guidance_visits')
            query = (
                guidance_ref
                .where(filter=_FF('student_uid', '==', identifier))
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )
            for doc in query:
                data = doc.to_dict()
                start_time = datetime.fromisoformat(data['visit_start'])
                end_time = datetime.now()
                duration = int((end_time - start_time).total_seconds() / 60)
                doc.reference.update({
                    'visit_end': end_time.isoformat(),
                    'duration_minutes': duration
                })
                return True, "Guidance visit ended"
            return False, "Student is not at guidance"
        except Exception as e:
            print(f"[FIREBASE] Error ending guidance visit: {e}")
            return False, str(e)
    
    def get_today_breaks(self) -> List[Tuple]:
        """Get all bathroom breaks for today"""
        try:
            today = datetime.now().date().isoformat()
            
            breaks_ref = self.db.collection('bathroom_breaks')
            all_breaks = breaks_ref.where(filter=_FF('classroom_id', '==', self._classroom_id_value())).get()
            
            results = []
            for doc in all_breaks:
                data = doc.to_dict()
                if data.get('break_start'):
                    start_dt = datetime.fromisoformat(data['break_start'])
                    if start_dt.date().isoformat() == today:
                        student_name = data.get('student_name', 'Unknown')
                        end_dt = datetime.fromisoformat(data['break_end']) if data.get('break_end') else None
                        duration = data.get('duration_minutes')
                        results.append((student_name, start_dt, end_dt, duration))
            
            return results
            
        except Exception as e:
            print(f"[FIREBASE] Error getting today's breaks: {e}")
            return []

    def get_students_on_break(self) -> List[Tuple]:
        """Active bathroom breaks for this classroom: (student_uid, student_uid, name) for GUI compatibility."""
        try:
            breaks_ref = self.db.collection("bathroom_breaks")
            breaks_query = (
                breaks_ref
                .where(filter=_FF("break_end", "==", None))
                .where(filter=_FF("classroom_id", "==", self._classroom_id_value()))
                .get()
            )
            results = []
            for doc in breaks_query:
                data = doc.to_dict()
                uid = data.get("student_uid", "") or ""
                name = data.get("student_name", "Unknown")
                results.append((uid, uid, name))
            return results
        except Exception as e:
            print(f"[FIREBASE] Error get_students_on_break: {e}")
            return []
    
    def get_today_nurse_visits(self) -> List[Tuple]:
        """Get all nurse visits for today"""
        try:
            today = datetime.now().date().isoformat()
            
            nurse_ref = self.db.collection('nurse_visits')
            all_visits = nurse_ref.where(filter=_FF('classroom_id', '==', self._classroom_id_value())).get()
            
            results = []
            for doc in all_visits:
                data = doc.to_dict()
                if data.get('visit_start'):
                    start_dt = datetime.fromisoformat(data['visit_start'])
                    if start_dt.date().isoformat() == today:
                        student_name = data.get('student_name', 'Unknown')
                        end_dt = datetime.fromisoformat(data['visit_end']) if data.get('visit_end') else None
                        duration = data.get('duration_minutes')
                        results.append((student_name, start_dt, end_dt, duration))
            
            return results
            
        except Exception as e:
            print(f"[FIREBASE] Error getting today's nurse visits: {e}")
            return []
    
    def auto_end_breaks_at_period_end(self):
        """End active outings whose period has ended."""
        self._auto_end_breaks_and_visits_at_period_end()

    def _auto_end_breaks_and_visits_at_period_end(self):
        """
        End active bathroom breaks, nurse visits, water visits, and guidance visits when now is past the
        scheduled end of the period that contained each outing's start time.
        """
        try:
            now = datetime.now()

            # Auto-end bathroom breaks
            breaks_ref = self.db.collection('bathroom_breaks')
            breaks_query = (
                breaks_ref
                .where(filter=_FF('break_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )

            for doc in breaks_query:
                try:
                    data = doc.to_dict()
                    break_start_str = data.get('break_start')

                    if not break_start_str:
                        continue
                    break_start_dt = datetime.fromisoformat(break_start_str)
                    period_end_dt = self._period_end_datetime_for_timestamp(break_start_dt)
                    if not period_end_dt:
                        continue
                    if now < period_end_dt:
                        continue

                    duration = int((period_end_dt - break_start_dt).total_seconds() / 60)
                    doc.reference.update({
                        'break_end': period_end_dt.isoformat(),
                        'duration_minutes': duration
                    })

                    print(
                        f"[FIREBASE AUTO-END] Ended bathroom break for {data['student_uid']} "
                        f"at period end {period_end_dt} (duration: {duration}min)"
                    )

                except Exception as e:
                    print(f"[FIREBASE AUTO-END] Error ending bathroom break: {e}")

            # Auto-end nurse visits
            nurse_ref = self.db.collection('nurse_visits')
            nurse_query = (
                nurse_ref
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )

            for doc in nurse_query:
                try:
                    data = doc.to_dict()
                    visit_start_str = data.get('visit_start')

                    if not visit_start_str:
                        continue
                    visit_start_dt = datetime.fromisoformat(visit_start_str)
                    period_end_dt = self._period_end_datetime_for_timestamp(visit_start_dt)
                    if not period_end_dt:
                        continue
                    if now < period_end_dt:
                        continue

                    duration = int((period_end_dt - visit_start_dt).total_seconds() / 60)
                    doc.reference.update({
                        'visit_end': period_end_dt.isoformat(),
                        'duration_minutes': duration
                    })

                    print(
                        f"[FIREBASE AUTO-END] Ended nurse visit for {data['student_uid']} "
                        f"at period end {period_end_dt} (duration: {duration}min)"
                    )

                except Exception as e:
                    print(f"[FIREBASE AUTO-END] Error ending nurse visit: {e}")

            # Auto-end water visits
            water_ref = self.db.collection('water_visits')
            water_query = (
                water_ref
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )

            for doc in water_query:
                try:
                    data = doc.to_dict()
                    visit_start_str = data.get('visit_start')

                    if not visit_start_str:
                        continue
                    visit_start_dt = datetime.fromisoformat(visit_start_str)
                    period_end_dt = self._period_end_datetime_for_timestamp(visit_start_dt)
                    if not period_end_dt:
                        continue
                    if now < period_end_dt:
                        continue

                    duration = int((period_end_dt - visit_start_dt).total_seconds() / 60)
                    doc.reference.update({
                        'visit_end': period_end_dt.isoformat(),
                        'duration_minutes': duration
                    })

                    print(
                        f"[FIREBASE AUTO-END] Ended water visit for {data['student_uid']} "
                        f"at period end {period_end_dt} (duration: {duration}min)"
                    )

                except Exception as e:
                    print(f"[FIREBASE AUTO-END] Error ending water visit: {e}")

            # Auto-end guidance visits
            guidance_ref = self.db.collection('guidance_visits')
            guidance_query = (
                guidance_ref
                .where(filter=_FF('visit_end', '==', None))
                .where(filter=_FF('classroom_id', '==', self._classroom_id_value()))
                .get()
            )

            for doc in guidance_query:
                try:
                    data = doc.to_dict()
                    visit_start_str = data.get('visit_start')

                    if not visit_start_str:
                        continue
                    visit_start_dt = datetime.fromisoformat(visit_start_str)
                    period_end_dt = self._period_end_datetime_for_timestamp(visit_start_dt)
                    if not period_end_dt:
                        continue
                    if now < period_end_dt:
                        continue

                    duration = int((period_end_dt - visit_start_dt).total_seconds() / 60)
                    doc.reference.update({
                        'visit_end': period_end_dt.isoformat(),
                        'duration_minutes': duration
                    })

                    print(
                        f"[FIREBASE AUTO-END] Ended guidance visit for {data['student_uid']} "
                        f"at period end {period_end_dt} (duration: {duration}min)"
                    )

                except Exception as e:
                    print(f"[FIREBASE AUTO-END] Error ending guidance visit: {e}")

        except Exception as e:
            print(f"[FIREBASE AUTO-END] Error in auto-end breaks and visits: {e}")
    
    def import_from_csv(self, csv_file: str) -> Dict:
        """Import students from CSV file"""
        import csv
        results = {"success": 0, "failed": 0, "errors": []}
        
        try:
            with open(csv_file, 'r', encoding='utf-8') as file:
                # Try to detect if file has headers
                sample = file.read(1024)
                file.seek(0)
                
                has_header = csv.Sniffer().has_header(sample)
                reader = csv.reader(file)
                
                if has_header:
                    next(reader)  # Skip header row
                
                for row_num, row in enumerate(reader, start=2 if has_header else 1):
                    try:
                        if len(row) < 3:
                            results["failed"] += 1
                            results["errors"].append(f"Row {row_num}: Not enough columns")
                            continue
                        
                        nfc_uid = row[0].strip() if row[0] else ''
                        student_id = row[1].strip()
                        name = row[2].strip()
                        created_at = row[3].strip() if len(row) > 3 and row[3] else datetime.now().isoformat()
                        
                        if not student_id or not name:
                            results["failed"] += 1
                            results["errors"].append(f"Row {row_num}: Missing student_id or name")
                            continue
                        
                        # Use NFC UID as document ID if available, otherwise use student_id
                        doc_id = nfc_uid if nfc_uid else student_id
                        
                        student_data = {
                            'nfc_uid': nfc_uid,
                            'student_id': student_id,
                            'name': name,
                            'created_at': created_at
                        }
                        
                        self.db.collection('students').document(doc_id).set(student_data)
                        results["success"] += 1
                        
                    except Exception as e:
                        results["failed"] += 1
                        results["errors"].append(f"Row {row_num}: {str(e)}")
            
            print(f"[FIREBASE] CSV Import: {results['success']} successful, {results['failed']} failed")
            return results
            
        except Exception as e:
            results["errors"].append(f"File error: {str(e)}")
            return results
    
    def import_from_json(self, json_file: str) -> Dict:
        """Import students from JSON file"""
        import json
        results = {"success": 0, "failed": 0, "errors": []}
        
        try:
            with open(json_file, 'r', encoding='utf-8') as file:
                students = json.load(file)
                
                if not isinstance(students, list):
                    results["errors"].append("JSON must contain an array of student objects")
                    return results
                
                for idx, student in enumerate(students):
                    try:
                        nfc_uid = student.get('nfc_uid', '') or student.get('NFC_UID', '')
                        student_id = student.get('student_id') or student.get('Student_ID')
                        name = student.get('name') or student.get('Name')
                        created_at = student.get('created_at') or student.get('Created_At') or datetime.now().isoformat()
                        
                        if not student_id or not name:
                            results["failed"] += 1
                            results["errors"].append(f"Student {idx + 1}: Missing student_id or name")
                            continue
                        
                        # Use NFC UID as document ID if available, otherwise use student_id
                        doc_id = nfc_uid if nfc_uid else str(student_id)
                        
                        student_data = {
                            'nfc_uid': nfc_uid,
                            'student_id': str(student_id),
                            'name': name,
                            'created_at': created_at
                        }
                        
                        self.db.collection('students').document(doc_id).set(student_data)
                        results["success"] += 1
                        
                    except Exception as e:
                        results["failed"] += 1
                        results["errors"].append(f"Student {idx + 1}: {str(e)}")
            
            print(f"[FIREBASE] JSON Import: {results['success']} successful, {results['failed']} failed")
            return results
            
        except Exception as e:
            results["errors"].append(f"File error: {str(e)}")
            return results

    # ------------------------------------------------------------------
    # Teacher cards and classroom login/logout
    # ------------------------------------------------------------------

    def upsert_teacher_card(self, nfc_uid: str, name: str) -> bool:
        uid = normalize_nfc_uid(nfc_uid or "")
        teacher_name = (name or "").strip()
        if not uid or not teacher_name:
            return False
        try:
            self.db.collection("teacher_cards").document(uid).set(
                {
                    "nfc_uid": uid,
                    "name": teacher_name,
                    "updated_at": datetime.now().isoformat(),
                }
            )
            return True
        except Exception as exc:
            print(f"[FIREBASE] upsert_teacher_card: {exc}")
            return False

    def delete_teacher_card(self, nfc_uid: str) -> bool:
        uid = normalize_nfc_uid(nfc_uid or "")
        if not uid:
            return False
        try:
            self.db.collection("teacher_cards").document(uid).delete()
            return True
        except Exception as exc:
            print(f"[FIREBASE] delete_teacher_card: {exc}")
            return False

    def get_teacher_cards(self) -> Dict[str, str]:
        try:
            docs = self.db.collection("teacher_cards").get()
            cards = {}
            for doc in docs:
                data = doc.to_dict() or {}
                uid = normalize_nfc_uid(data.get("nfc_uid") or doc.id)
                name = str(data.get("name") or "").strip()
                if uid and name:
                    cards[uid] = name
            return cards
        except Exception as exc:
            print(f"[FIREBASE] get_teacher_cards: {exc}")
            return {}

    def get_teacher_card_name(self, nfc_uid: str) -> Optional[str]:
        uid = normalize_nfc_uid(nfc_uid or "")
        if not uid:
            return None
        try:
            doc = self.db.collection("teacher_cards").document(uid).get()
            if not doc.exists:
                return None
            data = doc.to_dict() or {}
            name = str(data.get("name") or "").strip()
            return name or None
        except Exception as exc:
            print(f"[FIREBASE] get_teacher_card_name: {exc}")
            return None

    def add_teacher_session_event(self, event: Dict) -> bool:
        event_id = str(event.get("id") or "").strip()
        if not event_id:
            return False
        payload = {
            "id": event_id,
            "classroom_id": str(event.get("classroom_id") or "").strip(),
            "action": str(event.get("action") or "").strip().lower(),
            "teacher_uid": normalize_nfc_uid(event.get("teacher_uid") or ""),
            "teacher_name": str(event.get("teacher_name") or "").strip(),
            "at": event["at"].isoformat() if hasattr(event.get("at"), "isoformat") else str(event.get("at") or ""),
        }
        try:
            self.db.collection("teacher_session_events").document(event_id).set(payload)
            return True
        except Exception as exc:
            print(f"[FIREBASE] add_teacher_session_event: {exc}")
            return False

    def list_teacher_session_events(self, classroom_id: str, on_date=None) -> List[Dict]:
        classroom_id = str(classroom_id or "").strip()
        if not classroom_id:
            return []
        try:
            query = self.db.collection("teacher_session_events").where(
                filter=_FF("classroom_id", "==", classroom_id)
            )
            # Bound to one school day in Firestore so we never bill the full
            # classroom history. ISO `at` strings sort lexicographically.
            day = None
            if on_date is not None:
                if hasattr(on_date, "isoformat"):
                    day = on_date.isoformat()
                    next_day = (on_date + timedelta(days=1)).isoformat()
                else:
                    day = str(on_date)
                    try:
                        parsed = datetime.strptime(day, "%Y-%m-%d").date()
                        next_day = (parsed + timedelta(days=1)).isoformat()
                    except ValueError:
                        next_day = None
                if day and next_day:
                    query = (
                        query.where(filter=_FF("at", ">=", day)).where(
                            filter=_FF("at", "<", next_day)
                        )
                    )
            docs = query.get()
            events = []
            for doc in docs:
                data = doc.to_dict() or {}
                at = str(data.get("at") or "")
                if day and not at.startswith(day):
                    continue
                events.append(
                    {
                        "id": data.get("id") or doc.id,
                        "classroom_id": data.get("classroom_id") or classroom_id,
                        "action": data.get("action") or "",
                        "teacher_uid": normalize_nfc_uid(data.get("teacher_uid") or ""),
                        "teacher_name": str(data.get("teacher_name") or "").strip(),
                        "at": at,
                    }
                )
            events.sort(key=lambda e: (e.get("at") or "", e.get("id") or ""))
            return events
        except Exception as exc:
            print(f"[FIREBASE] list_teacher_session_events: {exc}")
            return []

    def upsert_period_record(self, record: Dict) -> bool:
        classroom_id = str(record.get("classroom_id") or "").strip()
        day = str(record.get("date") or "").strip()
        period = str(record.get("period") or "").strip()
        record_id = str(record.get("id") or "").strip() or f"{classroom_id}_{day}_{period}"
        payload = {
            "id": record_id,
            "classroom_id": classroom_id,
            "date": day,
            "period": period,
            "period_start": record.get("period_start") or "",
            "period_end": record.get("period_end") or "",
            "teacher_uid": str(record.get("teacher_uid") or "").strip(),
            "teacher_name": str(record.get("teacher_name") or "").strip(),
            "unclaimed": bool(record.get("unclaimed")),
        }
        try:
            self.db.collection("period_records").document(record_id).set(payload)
            return True
        except Exception as exc:
            print(f"[FIREBASE] upsert_period_record: {exc}")
            return False


if __name__ == "__main__":
    # Test the Firebase database
    print("Testing Firebase Database...")
    
    try:
        db = FirebaseDatabase()
        print("✅ Successfully connected to Firebase!")
        
        # Test adding a student
        success = db.add_student("TEST123", "999999", "Test Student")
        if success:
            print("✅ Successfully added test student")
        else:
            print("ℹ️ Test student already exists or couldn't be added")
        
        # Test getting student
        student = db.get_student_by_uid("TEST123")
        if student:
            print(f"✅ Retrieved student: {student}")
        
        print("🎉 Firebase integration working!")
        
    except Exception as e:
        print(f"❌ Error testing Firebase: {e}")

