"""
Online-First Database System
Uses Firebase Firestore as the primary database when online.
Falls back to local SQLite only when offline.
Syncs local changes to Firestore and clears local DB when connection is restored.
"""

import sqlite3
from datetime import datetime
import sys
import threading
import time
import socket
from typing import Dict, List, Optional
from student_db import StudentDatabase, normalize_nfc_uid
from teacher_session import logged_in_teacher, migrate_device_teacher_card, period_record

# Fallback polling TTL when snapshot listeners are not active (offline, or
# transient startup window). With listeners running this path is not used.
_POLLING_OUTING_CACHE_TTL_S = 60


class TimeoutError(Exception):
    """Custom timeout exception"""
    pass


def run_with_timeout(func, timeout_seconds):
    """Run a function with a timeout using threads"""
    result = [None]
    exception = [None]
    
    def worker():
        try:
            result[0] = func()
        except Exception as e:
            exception[0] = e
    
    thread = threading.Thread(target=worker)
    thread.daemon = True
    thread.start()
    thread.join(timeout_seconds)
    
    if thread.is_alive():
        # Thread is still running - timeout occurred
        raise TimeoutError(f"Operation timed out after {timeout_seconds} seconds")
    
    if exception[0]:
        raise exception[0]
    
    return result[0]


class OnlineFirstDatabase:
    """
    Online-first database that prioritizes Firebase Firestore.
    Only uses local SQLite when offline, and syncs back when online.
    """
    
    def __init__(self, db_name="student_attendance.db", connectivity_check_interval=30, classroom_context=None):
        self.db_name = db_name
        self.connectivity_check_interval = connectivity_check_interval
        
        # Classroom context (used for multi-device isolation)
        self.classroom_context = classroom_context or {}
        self.classroom_id = self.classroom_context.get('classroom_id', '')
        self.classroom_label = self.classroom_context.get('classroom_label', '')
        self.teacher_name = self.classroom_context.get('teacher_name', '')

        # Initialize Firebase (primary)
        self.firebase_db = None
        self.local_db = None
        self.is_online = False
        self.mode = "unknown"  # "online", "offline", or "unknown"
        self.last_firebase_ping = None  # set on successful manual check/reconnect

        # Thread for checking connectivity
        self.check_thread = None
        self.check_active = True
        # Poll faster while offline so Wi-Fi / Firebase recover sooner after outages.
        self._offline_poll_interval = 10
        self._last_wifi_stimulate = 0.0
        self._wifi_stimulate_interval = 120
        # Serialize offline↔online transitions (GUI force-sync + monitor thread).
        self._transition_lock = threading.Lock()
        self._transitioning = False
        # After link-up, wait before talking to Firebase (DHCP/DNS/gRPC settle).
        self._online_settle_seconds = 3.0

        # Polling throttle: cache results and gate write operations so
        # high-frequency GUI timers (1 s) don't hammer Firestore.
        self._cache = {}       # key -> (timestamp, result)
        self._throttle = {}    # key -> last_run_timestamp

        # Snapshot-listener state (replaces polling when online)
        self._outing_snapshot_lock = threading.Lock()
        self._outing_snapshot: List[Dict] = []
        self._outing_listeners_active = False
        self._teacher_cards_cache: Dict[str, str] = {}
        # Logged-in teacher for the current school day. Avoids re-querying
        # teacher_session_events on every GUI clock tick.
        self._logged_in_teacher_cache = None  # (school_day, teacher_or_None)
        self._logged_in_teacher_cache_lock = threading.Lock()

        # Initialize system
        self.init_databases()
        self.start_connectivity_monitor()
    
    def init_databases(self):
        """Initialize Firebase and check initial connectivity"""
        print("[ONLINE-FIRST] Initializing database system...")
        
        # Check internet connectivity first (fast check)
        print("[ONLINE-FIRST] Checking internet connectivity...")
        has_internet = self.check_internet_connection(timeout=5)
        
        if not has_internet:
            # No internet - go straight to offline mode
            print("[ONLINE-FIRST] ⚠ No internet detected - Starting in offline mode")
            self.is_online = False
            self.mode = "offline"
            self.init_local_db()
            return
        
        # Has internet - try to initialize Firebase with timeout
        print("[ONLINE-FIRST] Internet detected - Initializing Firebase (10s timeout)...")
        firebase_initialized = False
        
        def init_firebase():
            from firebase_db import FirebaseDatabase
            return FirebaseDatabase(classroom_context=self.classroom_context)
        
        try:
            # Use timeout to prevent hanging
            self.firebase_db = run_with_timeout(init_firebase, 10)
            firebase_initialized = True
        except TimeoutError:
            print(f"[ONLINE-FIRST] ⚠ Firebase initialization timed out")
        except Exception as e:
            print(f"[ONLINE-FIRST] ⚠ Firebase initialization failed: {e}")
        
        if firebase_initialized:
            self.is_online = True
            self.mode = "online"
            print("[ONLINE-FIRST] ✓ Online mode - Using Firebase Firestore as primary database")
            
            self._start_outing_listeners()
            # Check if there's existing offline data that needs syncing
            self._check_and_sync_offline_data_on_startup()
            self.backfill_active_records()
            try:
                self.init_local_db()
            except Exception as e:
                print(f"[ONLINE-FIRST] Local student cache unavailable: {e}")
            try:
                self.refresh_teacher_cards()
            except Exception as e:
                print(f"[ONLINE-FIRST] Teacher card refresh failed: {e}")
        else:
            print("[ONLINE-FIRST] Falling back to offline mode...")
            self.is_online = False
            self.mode = "offline"
            self.init_local_db()
    
    def init_local_db(self):
        """Initialize local SQLite database (only when needed)"""
        if self.local_db is None:
            print("[ONLINE-FIRST] Initializing local SQLite database...")
            self.local_db = StudentDatabase(self.db_name, classroom_id=self.classroom_id)
            print("[ONLINE-FIRST] ✓ Local database initialized")
            
            # If we have Firebase connection, try to sync students to local for offline use
            # This is a best-effort sync - won't fail if Firebase is unavailable
            if self.firebase_db:
                try:
                    print("[ONLINE-FIRST] Attempting to sync students for offline use...")
                    self._sync_students_to_local()
                except Exception as e:
                    print(f"[ONLINE-FIRST] Could not sync students (will use existing local data): {e}")
                try:
                    self.refresh_teacher_cards()
                except Exception as e:
                    print(f"[ONLINE-FIRST] Teacher card refresh failed: {e}")
    
    def check_internet_connection(self, timeout=3):
        """Check if we have internet connectivity"""
        try:
            # Try to reach Google's DNS
            socket.create_connection(("8.8.8.8", 53), timeout=timeout)
            return True
        except OSError:
            pass
        
        # Try to reach Cloudflare's DNS as backup
        try:
            socket.create_connection(("1.1.1.1", 53), timeout=timeout)
            return True
        except OSError:
            return False
    
    def start_connectivity_monitor(self):
        """Start background thread to monitor connectivity"""
        self.check_thread = threading.Thread(target=self._connectivity_worker, daemon=True)
        self.check_thread.start()
        print(f"[ONLINE-FIRST] Connectivity monitor started (checking every {self.connectivity_check_interval}s)")

    def update_classroom_context(self, classroom_context):
        """Update classroom metadata used for tagging/filtering records."""
        old_classroom_id = self.classroom_id
        self.classroom_context = classroom_context or {}
        self.classroom_id = self.classroom_context.get('classroom_id', '')
        self.classroom_label = self.classroom_context.get('classroom_label', '')
        self.teacher_name = self.classroom_context.get('teacher_name', '')

        if self.firebase_db:
            try:
                self.firebase_db.update_classroom_context(self.classroom_context)
                self.firebase_db.backfill_active_records()
            except AttributeError:
                pass

        if self.local_db:
            self.local_db.set_classroom_id(self.classroom_id)

        if self.classroom_id != old_classroom_id:
            self._invalidate_logged_in_teacher_cache()
            # Restart listeners when classroom changes so the filter matches.
            if self._outing_listeners_active:
                print(f"[ONLINE-FIRST] Classroom changed ({old_classroom_id!r} -> {self.classroom_id!r}), restarting outing listeners")
                self._stop_outing_listeners()
                self._start_outing_listeners()

    def backfill_active_records(self):
        """Backfill Firestore documents missing classroom metadata."""
        if self.firebase_db:
            try:
                self.firebase_db.backfill_active_records()
            except Exception as exc:
                print(f"[ONLINE-FIRST] Backfill error: {exc}")
    
    def _maybe_stimulate_wifi(self):
        """When offline, periodically nudge NetworkManager to reconnect saved Wi-Fi."""
        if sys.platform != "linux":
            return
        now = time.monotonic()
        if now - self._last_wifi_stimulate < self._wifi_stimulate_interval:
            return
        self._last_wifi_stimulate = now
        try:
            from network_status import stimulate_wifi_light

            stimulate_wifi_light()
            print("[ONLINE-FIRST] Wi-Fi rescan / radio check (offline recovery nudge)")
        except Exception as e:
            print(f"[ONLINE-FIRST] Wi-Fi nudge failed: {e}")

    def _connectivity_worker(self):
        """Background worker that monitors connectivity and handles transitions"""
        print(f"[ONLINE-FIRST] Connectivity worker thread started")
        
        while self.check_active:
            # Shorter interval while offline so we notice recovery quickly after Wi-Fi returns.
            interval = (
                self._offline_poll_interval
                if not self.is_online
                else self.connectivity_check_interval
            )
            time.sleep(interval)
            
            if not self.check_active:
                break

            try:
                print(f"[ONLINE-FIRST] Checking connectivity (was_online={self.is_online}, mode={self.mode})...")
                was_online = self.is_online
                currently_online = self.check_internet_connection()
                print(f"[ONLINE-FIRST] Connectivity check result: currently_online={currently_online}")

                if not currently_online:
                    self._maybe_stimulate_wifi()

                if was_online != currently_online:
                    if currently_online:
                        # We just came online — settle before Firebase/gRPC.
                        print(
                            "[ONLINE-FIRST] ✓ Connection restored! "
                            f"Waiting {self._online_settle_seconds:.0f}s for network settle..."
                        )
                        time.sleep(self._online_settle_seconds)
                        if not self.check_active:
                            break
                        if not self.check_internet_connection():
                            print("[ONLINE-FIRST] Link dropped during settle; staying offline")
                            continue
                        self.is_online = True
                        self._transition_to_online()
                    else:
                        self.is_online = False
                        print("[ONLINE-FIRST] ⚠ Connection lost! Transitioning to offline mode...")
                        self._transition_to_offline()
                elif not was_online and self.mode == "offline" and currently_online:
                    print(
                        "[ONLINE-FIRST] ✓ Internet detected while offline! "
                        f"Waiting {self._online_settle_seconds:.0f}s then syncing..."
                    )
                    time.sleep(self._online_settle_seconds)
                    if not self.check_active:
                        break
                    if not self.check_internet_connection():
                        print("[ONLINE-FIRST] Link dropped during settle; staying offline")
                        continue
                    self.is_online = True
                    self._transition_to_online()
            except Exception as e:
                # Never let the monitor thread die — one bad Firebase/Wi-Fi
                # transition must not leave the kiosk stuck without recovery.
                print(f"[ONLINE-FIRST] Connectivity worker error: {e}")
                try:
                    self.is_online = False
                    self.mode = "offline"
                except Exception:
                    pass
        
        print("[ONLINE-FIRST] Connectivity worker thread stopped")
    
    def _transition_to_online(self):
        """Handle transition from offline to online mode"""
        if not self._transition_lock.acquire(blocking=False):
            print("[ONLINE-FIRST] Online transition already in progress; skipping")
            return
        self._transitioning = True
        try:
            # Initialize Firebase on THIS background thread (no abandoned timeout
            # worker — that left half-initialized gRPC clients that crash Pis).
            if self.firebase_db is None:
                print("[ONLINE-FIRST] Initializing Firebase connection...")
                try:
                    from firebase_db import FirebaseDatabase
                    self.firebase_db = FirebaseDatabase(
                        classroom_context=self.classroom_context
                    )
                    print("[ONLINE-FIRST] ✓ Firebase connected")
                except Exception as e:
                    print(f"[ONLINE-FIRST] ✗ Failed to initialize Firebase: {e}")
                    self.firebase_db = None
                    self.is_online = False
                    self.mode = "offline"
                    return

            self.mode = "online"
            try:
                self._start_outing_listeners()
            except Exception as e:
                print(f"[ONLINE-FIRST] Outing listeners failed (polling fallback): {e}")
                self._outing_listeners_active = False

            try:
                self.backfill_active_records()
            except Exception as e:
                print(f"[ONLINE-FIRST] Backfill skipped: {e}")

            # If we have local data, sync it to Firebase
            if self.local_db is not None:
                print("[ONLINE-FIRST] Checking for local changes to sync...")
                try:
                    cursor = self.local_db.conn.cursor()
                    cursor.execute("SELECT COUNT(*) FROM bathroom_breaks")
                    breaks_count = cursor.fetchone()[0]
                    cursor.execute("SELECT COUNT(*) FROM nurse_visits")
                    visits_count = cursor.fetchone()[0]
                    cursor.execute("SELECT COUNT(*) FROM water_visits")
                    water_count = cursor.fetchone()[0]
                    try:
                        cursor.execute("SELECT COUNT(*) FROM guidance_visits")
                        guidance_count = cursor.fetchone()[0]
                    except Exception:
                        guidance_count = 0

                    if breaks_count > 0 or visits_count > 0 or water_count > 0 or guidance_count > 0:
                        print(
                            f"[ONLINE-FIRST] Found offline data: {breaks_count} breaks, "
                            f"{visits_count} visits, {water_count} water visits, "
                            f"{guidance_count} guidance visits"
                        )
                        print("[ONLINE-FIRST] Syncing local changes to Firebase...")
                        self._sync_local_to_firebase()
                        self._clear_local_database()
                        print("[ONLINE-FIRST] ✓ Local data synced and cleared")
                    else:
                        print("[ONLINE-FIRST] No offline outing data to sync")
                        self._sync_teacher_state_to_firebase()
                except Exception as e:
                    print(f"[ONLINE-FIRST] ✗ Error syncing local data: {e}")
                    # Stay online for reads; local sync can retry later.
        finally:
            self._transitioning = False
            self._transition_lock.release()
    
    def _check_and_sync_offline_data_on_startup(self):
        """Check if there's offline data when starting in online mode and sync it"""
        # Check if local DB file exists
        import os
        if not os.path.exists(self.db_name):
            print("[ONLINE-FIRST] No local database file found - no offline data to sync")
            return
        
        # Open local DB temporarily to check for data
        try:
            import sqlite3
            conn = sqlite3.connect(self.db_name)
            cursor = conn.cursor()
            
            cursor.execute("SELECT COUNT(*) FROM bathroom_breaks WHERE 1")
            breaks_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM nurse_visits WHERE 1")
            visits_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM water_visits WHERE 1")
            water_count = cursor.fetchone()[0]
            try:
                cursor.execute("SELECT COUNT(*) FROM guidance_visits WHERE 1")
                guidance_count = cursor.fetchone()[0]
            except Exception:
                guidance_count = 0
            
            conn.close()
            
            if breaks_count > 0 or visits_count > 0 or water_count > 0 or guidance_count > 0:
                print(f"[ONLINE-FIRST] Found existing offline data on startup!")
                print(f"[ONLINE-FIRST] Data: {breaks_count} breaks, {visits_count} visits, {water_count} water visits, {guidance_count} guidance visits")
                print("[ONLINE-FIRST] Initializing local DB to sync data...")
                
                # Initialize local DB to access the data
                if self.local_db is None:
                    from student_db import StudentDatabase
                    self.local_db = StudentDatabase(self.db_name, classroom_id=self.classroom_id)
                
                # Sync to Firebase
                print("[ONLINE-FIRST] Syncing offline data to Firebase...")
                self._sync_local_to_firebase()
                self._clear_local_database()
                print("[ONLINE-FIRST] ✓ Startup sync completed")
            else:
                print("[ONLINE-FIRST] No offline data found on startup")
                
        except Exception as e:
            print(f"[ONLINE-FIRST] Could not check for offline data: {e}")
    
    def _transition_to_offline(self):
        """Handle transition from online to offline mode"""
        with self._transition_lock:
            print("[ONLINE-FIRST] Transitioning to offline mode...")
            try:
                self._stop_outing_listeners()
            except Exception as e:
                print(f"[ONLINE-FIRST] Error stopping listeners: {e}")
            self.mode = "offline"
            try:
                self.init_local_db()
            except Exception as e:
                print(f"[ONLINE-FIRST] Local DB init failed offline: {e}")
            print("[ONLINE-FIRST] ✓ Offline mode active - using local database")
    
    def _sync_local_to_firebase(self):
        """Sync all local SQLite data to Firebase Firestore"""
        if not self.local_db:
            return
        
        cursor = self.local_db.conn.cursor()
        
        # Sync bathroom breaks
        cursor.execute("""
            SELECT b.student_uid, s.name, b.break_start, b.break_end, b.duration_minutes, b.classroom_id
            FROM bathroom_breaks b
            JOIN students s ON b.student_uid = s.id OR b.student_uid = s.student_id
        """)
        breaks = cursor.fetchall()
        
        for student_uid, student_name, break_start, break_end, duration, record_classroom_id in breaks:
            classroom_id = record_classroom_id or self.classroom_id
            start_iso = self._to_iso(break_start) if break_start else ''
            end_iso = self._to_iso(break_end) if break_end else None
            
            break_data = {
                'student_uid': student_uid,
                'student_name': student_name,
                'break_start': start_iso,
                'break_end': end_iso,
                'duration_minutes': duration,
                'classroom_id': classroom_id,
                'classroom_label': self.classroom_label,
                'teacher_name': self.teacher_name
            }
            
            doc_id = f"{student_uid}_{start_iso}_{classroom_id or 'default'}"
            self.firebase_db.db.collection('bathroom_breaks').document(doc_id).set(break_data)
        
        print(f"[ONLINE-FIRST] Synced {len(breaks)} bathroom breaks")
        
        # Sync nurse visits
        cursor.execute("""
            SELECT n.student_uid, s.name, n.visit_start, n.visit_end, n.duration_minutes, n.classroom_id
            FROM nurse_visits n
            JOIN students s ON n.student_uid = s.id OR n.student_uid = s.student_id
        """)
        visits = cursor.fetchall()
        
        for student_uid, student_name, visit_start, visit_end, duration, record_classroom_id in visits:
            classroom_id = record_classroom_id or self.classroom_id
            start_iso = self._to_iso(visit_start) if visit_start else ''
            end_iso = self._to_iso(visit_end) if visit_end else None
            
            visit_data = {
                'student_uid': student_uid,
                'student_name': student_name,
                'visit_start': start_iso,
                'visit_end': end_iso,
                'duration_minutes': duration,
                'classroom_id': classroom_id,
                'classroom_label': self.classroom_label,
                'teacher_name': self.teacher_name
            }
            
            doc_id = f"{student_uid}_{start_iso}_{classroom_id or 'default'}"
            self.firebase_db.db.collection('nurse_visits').document(doc_id).set(visit_data)
        
        print(f"[ONLINE-FIRST] Synced {len(visits)} nurse visits")
        
        # Sync water visits
        cursor.execute("""
            SELECT w.student_uid, s.name, w.visit_start, w.visit_end, w.duration_minutes, w.classroom_id
            FROM water_visits w
            JOIN students s ON w.student_uid = s.id OR w.student_uid = s.student_id
        """)
        water_visits = cursor.fetchall()
        
        for student_uid, student_name, visit_start, visit_end, duration, record_classroom_id in water_visits:
            classroom_id = record_classroom_id or self.classroom_id
            start_iso = self._to_iso(visit_start) if visit_start else ''
            end_iso = self._to_iso(visit_end) if visit_end else None
            
            visit_data = {
                'student_uid': student_uid,
                'student_name': student_name,
                'visit_start': start_iso,
                'visit_end': end_iso,
                'duration_minutes': duration,
                'classroom_id': classroom_id,
                'classroom_label': self.classroom_label,
                'teacher_name': self.teacher_name
            }
            
            doc_id = f"{student_uid}_{start_iso}_{classroom_id or 'default'}"
            self.firebase_db.db.collection('water_visits').document(doc_id).set(visit_data)
        
        print(f"[ONLINE-FIRST] Synced {len(water_visits)} water visits")

        # Sync guidance visits
        try:
            cursor.execute("""
                SELECT g.student_uid, s.name, g.visit_start, g.visit_end, g.duration_minutes, g.classroom_id
                FROM guidance_visits g
                JOIN students s ON g.student_uid = s.id OR g.student_uid = s.student_id
            """)
            guidance_visits = cursor.fetchall()
        except Exception:
            guidance_visits = []

        for student_uid, student_name, visit_start, visit_end, duration, record_classroom_id in guidance_visits:
            classroom_id = record_classroom_id or self.classroom_id
            start_iso = self._to_iso(visit_start) if visit_start else ''
            end_iso = self._to_iso(visit_end) if visit_end else None

            visit_data = {
                'student_uid': student_uid,
                'student_name': student_name,
                'visit_start': start_iso,
                'visit_end': end_iso,
                'duration_minutes': duration,
                'classroom_id': classroom_id,
                'classroom_label': self.classroom_label,
                'teacher_name': self.teacher_name
            }

            doc_id = f"{student_uid}_{start_iso}_{classroom_id or 'default'}"
            self.firebase_db.db.collection('guidance_visits').document(doc_id).set(visit_data)

        print(f"[ONLINE-FIRST] Synced {len(guidance_visits)} guidance visits")
        self._sync_teacher_state_to_firebase()
    
    def _to_iso(self, timestamp):
        """Convert timestamp to ISO format"""
        if not timestamp:
            return ''
        
        try:
            if isinstance(timestamp, str):
                dt = datetime.fromisoformat(timestamp.replace(' ', 'T'))
            else:
                dt = timestamp
            return dt.isoformat()
        except:
            return str(timestamp)
    
    def _sync_students_to_local(self):
        """Sync students from Firebase to local database for offline use"""
        if not self.firebase_db or not self.local_db:
            return
        
        try:
            students_ref = self.firebase_db.db.collection('students').get()
            cursor = self.local_db.conn.cursor()
            synced_count = 0
            kept_ids = []
            
            from student_db import normalize_nfc_uid

            for doc in students_ref:
                data = doc.to_dict()
                nfc_raw = (data.get('nfc_uid') or '').strip()
                student_id = str(data.get('student_id', '')).strip()
                name = data.get('name', '').strip()
                created_at = data.get('created_at', '')
                
                # Convert Firestore timestamp to string if needed
                if hasattr(created_at, 'isoformat'):
                    created_at = created_at.isoformat()
                elif created_at and not isinstance(created_at, str):
                    created_at = str(created_at)
                
                if student_id and name:
                    # Use NFC UID as SQLite primary key when present so lookups match card scans
                    primary_key = normalize_nfc_uid(nfc_raw) if nfc_raw else doc.id
                    cursor.execute("""
                        INSERT OR REPLACE INTO students (id, student_id, name, created_at)
                        VALUES (?, ?, ?, ?)
                    """, (primary_key, student_id, name, created_at))
                    synced_count += 1
                    kept_ids.append(primary_key)

            # Firebase is the source of truth. A student deleted online must
            # not remain in the offline cache and keep matching their card.
            kept = set(kept_ids)
            cursor.execute("SELECT id FROM students")
            stale_ids = [row[0] for row in cursor.fetchall() if row[0] not in kept]
            for stale_id in stale_ids:
                cursor.execute("DELETE FROM students WHERE id = ?", (stale_id,))
            
            self.local_db.conn.commit()
            print(f"[ONLINE-FIRST] Synced {synced_count} students to local database")
        except Exception as e:
            print(f"[ONLINE-FIRST] Error syncing students to local: {e}")
    
    def _clear_local_database(self):
        """Clear activity data from local SQLite database (keep students)"""
        if not self.local_db:
            return
        
        cursor = self.local_db.conn.cursor()
        cursor.execute("DELETE FROM bathroom_breaks")
        cursor.execute("DELETE FROM nurse_visits")
        cursor.execute("DELETE FROM water_visits")
        try:
            cursor.execute("DELETE FROM guidance_visits")
        except Exception:
            pass
        # NOTE: We keep students in local DB - they'll be used again if we go offline
        self.local_db.conn.commit()
        print("[ONLINE-FIRST] Local activity data cleared (students retained)")
    
    # ------------------------------------------------------------------
    # Caching / throttling helpers
    # ------------------------------------------------------------------

    def _get_cached(self, key, ttl_seconds, fetcher):
        """Return a cached result if it is fresher than *ttl_seconds*, otherwise
        call *fetcher()*, store the result and return it."""
        entry = self._cache.get(key)
        now = time.monotonic()
        if entry is not None:
            ts, result = entry
            if now - ts < ttl_seconds:
                return result
        result = fetcher()
        self._cache[key] = (now, result)
        return result

    def _should_run(self, key, interval_seconds):
        """Return True (and update the timestamp) only if at least
        *interval_seconds* have elapsed since the last True return."""
        now = time.monotonic()
        last = self._throttle.get(key)
        if last is not None and now - last < interval_seconds:
            return False
        self._throttle[key] = now
        return True

    def _invalidate_outing_caches(self):
        """Drop cached outing data so the next polling read hits the database.
        With listeners active this is mostly a no-op (listeners push updates)."""
        self._cache.pop("active_outings", None)
        self._cache.pop("has_students_out", None)

    def _note_outing_started(self, outing_type, student_uid, student_name=None):
        """Optimistically update the in-memory outing list right after a local write.

        Firebase on_snapshot can take a few seconds; LEDs and button lockouts must
        not wait for that round-trip."""
        uid = student_uid or ""
        with self._outing_snapshot_lock:
            self._outing_snapshot = [
                o for o in self._outing_snapshot
                if not (o.get("type") == outing_type and (o.get("student_uid") or "") == uid)
            ]
            self._outing_snapshot.append({
                "type": outing_type,
                "student_name": student_name or "Student",
                "student_uid": uid,
                "start": datetime.now(),
            })
            self._outing_snapshot.sort(key=lambda o: o["start"])
            outings = list(self._outing_snapshot)
        now = time.monotonic()
        self._cache["active_outings"] = (now, outings)
        self._cache["has_students_out"] = (now, True)

    def _note_outing_ended(self, outing_type, student_uid=None):
        """Optimistically remove an outing from the in-memory list after it ends."""
        uid = student_uid or ""
        with self._outing_snapshot_lock:
            if uid:
                self._outing_snapshot = [
                    o for o in self._outing_snapshot
                    if not (o.get("type") == outing_type and (o.get("student_uid") or "") == uid)
                ]
            else:
                self._outing_snapshot = [
                    o for o in self._outing_snapshot if o.get("type") != outing_type
                ]
            outings = list(self._outing_snapshot)
        now = time.monotonic()
        self._cache["active_outings"] = (now, outings)
        self._cache["has_students_out"] = (now, len(outings) > 0)

    def _student_name_for_identifier(self, identifier):
        """Best-effort name lookup for optimistic outing rows."""
        if not identifier:
            return "Student"
        try:
            result = self.get_student_by_uid(identifier)
            if result:
                return result[1] or "Student"
        except Exception:
            pass
        try:
            result = self.get_student_by_student_id(identifier)
            if result:
                return result[1] or "Student"
        except Exception:
            pass
        return "Student"

    # ------------------------------------------------------------------
    # Snapshot listeners (real-time, replaces polling when online)
    # ------------------------------------------------------------------

    def _start_outing_listeners(self):
        """Attach on_snapshot listeners to Firebase for active outings."""
        if not self.firebase_db:
            return
        try:
            self.firebase_db.start_outing_listeners(
                self.classroom_id, self._on_outing_snapshot
            )
            self._outing_listeners_active = True
            print("[ONLINE-FIRST] Outing snapshot listeners started")
        except Exception as exc:
            print(f"[ONLINE-FIRST] Failed to start outing listeners: {exc}")
            self._outing_listeners_active = False

    def _stop_outing_listeners(self):
        """Detach on_snapshot listeners."""
        if self.firebase_db:
            try:
                self.firebase_db.stop_outing_listeners()
            except Exception as exc:
                print(f"[ONLINE-FIRST] Error stopping outing listeners: {exc}")
        self._outing_listeners_active = False

    def _on_outing_snapshot(self, outings: List[Dict]):
        """Callback from Firebase on_snapshot (runs on a gRPC background thread)."""
        with self._outing_snapshot_lock:
            self._outing_snapshot = list(outings)
        # Also push into the polling cache so has_students_out / auto_end_breaks
        # see the freshest data without an extra Firestore round-trip.
        self._cache["active_outings"] = (time.monotonic(), list(outings))
        self._cache["has_students_out"] = (time.monotonic(), len(outings) > 0)

    # ------------------------------------------------------------------
    # Proxy methods - delegate to appropriate database
    
    def add_student(self, nfc_uid, student_id, name):
        """Add student (always to Firebase, students are not stored locally in offline mode)"""
        if self.firebase_db:
            return self.firebase_db.add_student(nfc_uid, student_id, name)
        return False
    
    def get_student_by_uid(self, nfc_uid):
        """Get student by NFC UID.

        While online, a Firebase miss means the card is not a student. The
        local row is only a cache and is used when Firebase cannot be reached.
        """
        if self.mode == "online" and self.firebase_db:
            try:
                return self.firebase_db.get_student_by_uid(nfc_uid)
            except Exception as e:
                print(f"[ONLINE-FIRST] Firebase get_student_by_uid failed: {e}")
        if self.local_db:
            return self.local_db.get_student_by_uid(nfc_uid)
        return None
    
    def get_student_by_student_id(self, student_id):
        """Get student by student ID.

        While online, a Firebase miss is authoritative. The local row is used
        only when that lookup fails.
        """
        if self.mode == "online" and self.firebase_db:
            try:
                return self.firebase_db.get_student_by_student_id(student_id)
            except Exception as e:
                print(f"[ONLINE-FIRST] Firebase get_student_by_student_id failed: {e}")
        if self.local_db:
            return self.local_db.get_student_by_student_id(student_id)
        return None
    
    def is_on_break(self, identifier):
        """Check if student is on bathroom break"""
        if self.mode == "online" and self.firebase_db:
            return self.firebase_db.is_on_break(identifier)
        elif self.mode == "offline" and self.local_db:
            return self.local_db.is_on_break(identifier)
        return False
    
    def start_bathroom_break(self, identifier):
        """Start bathroom break"""
        if self.mode == "online" and self.firebase_db:
            result = self.firebase_db.start_bathroom_break(identifier)
        elif self.mode == "offline" and self.local_db:
            result = self.local_db.start_bathroom_break(identifier)
        else:
            return False, "Database not available"
        self._invalidate_outing_caches()
        if result and result[0]:
            msg = str(result[1]).lower()
            if "previous break ended" in msg:
                self._note_outing_ended("Bathroom", identifier)
            else:
                self._note_outing_started(
                    "Bathroom", identifier, self._student_name_for_identifier(identifier)
                )
        return result
    
    def end_bathroom_break(self, identifier):
        """End bathroom break"""
        if self.mode == "online" and self.firebase_db:
            result = self.firebase_db.end_bathroom_break(identifier)
        elif self.mode == "offline" and self.local_db:
            result = self.local_db.end_bathroom_break(identifier)
        else:
            return False, "Database not available"
        self._invalidate_outing_caches()
        if result and result[0]:
            self._note_outing_ended("Bathroom", identifier)
        return result
    
    def is_at_nurse(self, identifier):
        """Check if student is at nurse"""
        if self.mode == "online" and self.firebase_db:
            return self.firebase_db.is_at_nurse(identifier)
        elif self.mode == "offline" and self.local_db:
            return self.local_db.is_at_nurse(identifier)
        return False
    
    def start_nurse_visit(self, nfc_uid=None, student_id=None):
        """Start nurse visit"""
        identifier = nfc_uid or student_id
        if self.mode == "online" and self.firebase_db:
            result = self.firebase_db.start_nurse_visit(nfc_uid, student_id)
        elif self.mode == "offline" and self.local_db:
            result = self.local_db.start_nurse_visit(nfc_uid, student_id)
        else:
            return False, "Database not available"
        self._invalidate_outing_caches()
        if result and result[0]:
            msg = str(result[1]).lower()
            if "previous nurse visit ended" in msg:
                self._note_outing_ended("Nurse", identifier)
            else:
                self._note_outing_started(
                    "Nurse", identifier, self._student_name_for_identifier(identifier)
                )
        return result
    
    def end_nurse_visit(self, nfc_uid=None, student_id=None):
        """End nurse visit"""
        identifier = nfc_uid or student_id
        if self.mode == "online" and self.firebase_db:
            result = self.firebase_db.end_nurse_visit(nfc_uid, student_id)
        elif self.mode == "offline" and self.local_db:
            result = self.local_db.end_nurse_visit(nfc_uid, student_id)
        else:
            return False, "Database not available"
        self._invalidate_outing_caches()
        if result and result[0]:
            self._note_outing_ended("Nurse", identifier)
        return result
    
    def is_at_water(self, identifier):
        """Check if student is at water fountain"""
        if self.mode == "online" and self.firebase_db:
            return self.firebase_db.is_at_water(identifier)
        elif self.mode == "offline" and self.local_db:
            return self.local_db.is_at_water(identifier)
        return False
    
    def start_water_visit(self, nfc_uid=None, student_id=None):
        """Start water visit"""
        identifier = nfc_uid or student_id
        if self.mode == "online" and self.firebase_db:
            result = self.firebase_db.start_water_visit(nfc_uid, student_id)
        elif self.mode == "offline" and self.local_db:
            result = self.local_db.start_water_visit(nfc_uid, student_id)
        else:
            return False, "Database not available"
        self._invalidate_outing_caches()
        if result and result[0]:
            msg = str(result[1]).lower()
            if "previous water visit ended" in msg:
                self._note_outing_ended("Water", identifier)
            else:
                self._note_outing_started(
                    "Water", identifier, self._student_name_for_identifier(identifier)
                )
        return result
    
    def end_water_visit(self, nfc_uid=None, student_id=None):
        """End water visit"""
        identifier = nfc_uid or student_id
        if self.mode == "online" and self.firebase_db:
            result = self.firebase_db.end_water_visit(nfc_uid, student_id)
        elif self.mode == "offline" and self.local_db:
            result = self.local_db.end_water_visit(nfc_uid, student_id)
        else:
            return False, "Database not available"
        self._invalidate_outing_caches()
        if result and result[0]:
            self._note_outing_ended("Water", identifier)
        return result

    def is_at_guidance(self, identifier):
        """Check if student is at guidance"""
        if self.mode == "online" and self.firebase_db:
            return self.firebase_db.is_at_guidance(identifier)
        elif self.mode == "offline" and self.local_db:
            return self.local_db.is_at_guidance(identifier)
        return False

    def start_guidance_visit(self, nfc_uid=None, student_id=None):
        """Start guidance visit"""
        identifier = nfc_uid or student_id
        if self.mode == "online" and self.firebase_db:
            result = self.firebase_db.start_guidance_visit(nfc_uid, student_id)
        elif self.mode == "offline" and self.local_db:
            result = self.local_db.start_guidance_visit(nfc_uid, student_id)
        else:
            return False, "Database not available"
        self._invalidate_outing_caches()
        if result and result[0]:
            msg = str(result[1]).lower()
            if "previous guidance visit ended" in msg:
                self._note_outing_ended("Guidance", identifier)
            else:
                self._note_outing_started(
                    "Guidance", identifier, self._student_name_for_identifier(identifier)
                )
        return result

    def end_guidance_visit(self, nfc_uid=None, student_id=None):
        """End guidance visit"""
        identifier = nfc_uid or student_id
        if self.mode == "online" and self.firebase_db:
            result = self.firebase_db.end_guidance_visit(nfc_uid, student_id)
        elif self.mode == "offline" and self.local_db:
            result = self.local_db.end_guidance_visit(nfc_uid, student_id)
        else:
            return False, "Database not available"
        self._invalidate_outing_caches()
        if result and result[0]:
            self._note_outing_ended("Guidance", identifier)
        return result
    
    def has_students_out(self):
        """Check if any students are currently out. Uses snapshot listeners when
        online (zero Firestore reads), polling cache as fallback when offline."""
        if self._outing_listeners_active:
            with self._outing_snapshot_lock:
                return len(self._outing_snapshot) > 0
        return self._get_cached("has_students_out", _POLLING_OUTING_CACHE_TTL_S, self._fetch_has_students_out)

    def _fetch_has_students_out(self):
        """Uncached check for students currently out (offline fallback)."""
        if self.mode == "online" and self.firebase_db:
            return len(self.get_active_outings()) > 0
        elif self.mode == "offline" and self.local_db:
            try:
                cursor = self.local_db.conn.cursor()
                
                cursor.execute(
                    "SELECT id FROM bathroom_breaks WHERE break_end IS NULL AND classroom_id = ? LIMIT 1",
                    (self.classroom_id,)
                )
                if cursor.fetchone():
                    return True
                
                cursor.execute(
                    "SELECT id FROM nurse_visits WHERE visit_end IS NULL AND classroom_id = ? LIMIT 1",
                    (self.classroom_id,)
                )
                if cursor.fetchone():
                    return True
                
                cursor.execute(
                    "SELECT id FROM water_visits WHERE visit_end IS NULL AND classroom_id = ? LIMIT 1",
                    (self.classroom_id,)
                )
                if cursor.fetchone():
                    return True

                cursor.execute(
                    "SELECT id FROM guidance_visits WHERE visit_end IS NULL AND classroom_id = ? LIMIT 1",
                    (self.classroom_id,)
                )
                if cursor.fetchone():
                    return True
                
                return False
            except Exception as e:
                print(f"[ONLINE-FIRST] Error checking students out: {e}")
                return False
        return False
    
    def get_periods(self):
        """Get school periods"""
        if self.firebase_db:
            return self.firebase_db.get_periods()
        return []
    
    def auto_end_breaks_at_period_end(self):
        """End outings at period boundary.  Throttled to run at most once
        every 30 seconds so the 1-second GUI timer doesn't flood Firestore."""
        if not self._should_run("auto_end_breaks", 30):
            return
        # Quick check: skip the Firestore write call when nobody is out.
        if not self.get_active_outings():
            return
        if self.mode == "online" and self.firebase_db:
            return self.firebase_db.auto_end_breaks_at_period_end()
        if self.local_db:
            return self.local_db.auto_end_breaks_at_period_end()

    def get_students_on_break(self):
        """Active bathroom breaks for this classroom."""
        if self.mode == "online" and self.firebase_db:
            return self.firebase_db.get_students_on_break()
        if self.local_db:
            return self.local_db.get_students_on_break()
        return []
    
    def get_students_without_nfc_uid(self):
        """Get students without NFC UID"""
        if self.firebase_db:
            return self.firebase_db.get_students_without_nfc_uid()
        return []

    def get_active_outings(self):
        """Return active outings. When snapshot listeners are running (online) this
        returns the in-memory list pushed by Firestore — zero reads. Falls back to
        polling with a cache TTL when offline or listeners aren't active."""
        if self._outing_listeners_active:
            with self._outing_snapshot_lock:
                return list(self._outing_snapshot)
        return self._get_cached("active_outings", _POLLING_OUTING_CACHE_TTL_S, self._fetch_active_outings)

    def _fetch_active_outings(self):
        """Polling fallback (used only when listeners are not active)."""
        if self.mode == "online" and self.firebase_db:
            try:
                return self.firebase_db.get_active_outings()
            except Exception as exc:
                print(f"[ONLINE-FIRST] Error fetching online outings: {exc}")
        if self.local_db:
            try:
                return self.local_db.get_active_outings()
            except Exception as exc:
                print(f"[ONLINE-FIRST] Error fetching local outings: {exc}")
        return []
    
    def link_nfc_card_to_student(self, nfc_uid, student_id):
        """Link NFC card to student"""
        if self.firebase_db:
            return self.firebase_db.link_nfc_card_to_student(nfc_uid, student_id)
        return False, "Firebase not available"
    
    # ------------------------------------------------------------------
    # Teacher cards and classroom login/logout
    # ------------------------------------------------------------------

    def refresh_teacher_cards(self) -> Dict[str, str]:
        """Load shared teacher cards into the local cache."""
        cards: Dict[str, str] = {}
        if self.mode == "online" and self.firebase_db:
            try:
                cards = self.firebase_db.get_teacher_cards() or {}
            except Exception as exc:
                print(f"[ONLINE-FIRST] refresh_teacher_cards firebase: {exc}")
                cards = {}
            if self.local_db is not None:
                for uid, name in cards.items():
                    try:
                        self.local_db.upsert_teacher_card(uid, name)
                    except Exception as exc:
                        print(f"[ONLINE-FIRST] cache teacher card {uid}: {exc}")
        if not cards and self.local_db is not None:
            try:
                cards = self.local_db.get_teacher_cards() or {}
            except Exception as exc:
                print(f"[ONLINE-FIRST] refresh_teacher_cards local: {exc}")
                cards = {}
        self._teacher_cards_cache = {
            normalize_nfc_uid(uid): str(name).strip()
            for uid, name in cards.items()
            if normalize_nfc_uid(uid) and str(name).strip()
        }
        return dict(self._teacher_cards_cache)

    def get_teacher_cards(self) -> Dict[str, str]:
        if not self._teacher_cards_cache:
            return self.refresh_teacher_cards()
        return dict(self._teacher_cards_cache)

    def is_teacher_card(self, nfc_uid) -> bool:
        uid = normalize_nfc_uid(nfc_uid or "")
        if not uid:
            return False
        cards = self.get_teacher_cards()
        return uid in cards

    def get_teacher_card_name(self, nfc_uid) -> Optional[str]:
        uid = normalize_nfc_uid(nfc_uid or "")
        if not uid:
            return None
        cards = self.get_teacher_cards()
        return cards.get(uid)

    def enroll_teacher_card(self, nfc_uid, name) -> bool:
        uid = normalize_nfc_uid(nfc_uid or "")
        teacher_name = (name or "").strip()
        if not uid or not teacher_name:
            return False
        ok = False
        if self.mode == "online" and self.firebase_db:
            try:
                ok = bool(self.firebase_db.upsert_teacher_card(uid, teacher_name))
            except Exception as exc:
                print(f"[ONLINE-FIRST] enroll_teacher_card firebase: {exc}")
                ok = False
        if self.local_db is not None:
            local_ok = self.local_db.upsert_teacher_card(uid, teacher_name)
            ok = ok or local_ok
        self._teacher_cards_cache[uid] = teacher_name
        return ok

    def clear_teacher_card(self, nfc_uid) -> bool:
        uid = normalize_nfc_uid(nfc_uid or "")
        if not uid:
            return False
        ok = False
        if self.mode == "online" and self.firebase_db:
            try:
                ok = bool(self.firebase_db.delete_teacher_card(uid))
            except Exception as exc:
                print(f"[ONLINE-FIRST] clear_teacher_card firebase: {exc}")
                ok = False
        if self.local_db is not None:
            local_ok = self.local_db.delete_teacher_card(uid)
            ok = ok or local_ok
        self._teacher_cards_cache.pop(uid, None)
        return ok

    def migrate_device_teacher_card(self, teacher_card_uid, teacher_name) -> Dict[str, str]:
        """One-time copy of a device-local teacher card into the shared set."""
        cards = self.get_teacher_cards()
        updated = migrate_device_teacher_card(
            cards,
            teacher_card_uid=normalize_nfc_uid(teacher_card_uid or ""),
            teacher_name=(teacher_name or "").strip(),
        )
        uid = normalize_nfc_uid(teacher_card_uid or "")
        if uid and uid in updated and uid not in cards:
            self.enroll_teacher_card(uid, updated[uid])
        return self.get_teacher_cards()

    def _new_session_event_id(self, classroom_id, action, at):
        import uuid
        stamp = at.isoformat().replace(":", "").replace(".", "")
        return f"{classroom_id}_{action}_{stamp}_{uuid.uuid4().hex[:8]}"

    def record_teacher_session_event(self, action, teacher_uid="", teacher_name="", at=None):
        """Append a login or logout for this classroom. Later timestamp wins."""
        classroom_id = self.classroom_id or ""
        if not classroom_id:
            return False, "Classroom is not configured."
        action = str(action or "").strip().lower()
        if action not in ("login", "logout"):
            return False, "Unknown action."
        when = at or datetime.now()
        event = {
            "id": self._new_session_event_id(classroom_id, action, when),
            "classroom_id": classroom_id,
            "action": action,
            "teacher_uid": normalize_nfc_uid(teacher_uid or ""),
            "teacher_name": (teacher_name or "").strip(),
            "at": when,
        }
        synced = False
        if self.mode == "online" and self.firebase_db:
            try:
                synced = bool(self.firebase_db.add_teacher_session_event(event))
            except Exception as exc:
                print(f"[ONLINE-FIRST] record_teacher_session_event firebase: {exc}")
                synced = False
        if self.local_db is not None:
            self.local_db.add_teacher_session_event(event, synced=synced)
        elif not synced:
            return False, "Unable to record teacher session."
        self._invalidate_logged_in_teacher_cache()
        return True, event

    def list_teacher_session_events(self, on_date=None):
        classroom_id = self.classroom_id or ""
        if not classroom_id:
            return []
        events = []
        if self.mode == "online" and self.firebase_db:
            try:
                events = self.firebase_db.list_teacher_session_events(classroom_id, on_date=on_date) or []
            except Exception as exc:
                print(f"[ONLINE-FIRST] list_teacher_session_events firebase: {exc}")
                events = []
            if self.local_db is not None:
                for event in events:
                    try:
                        self.local_db.add_teacher_session_event(event, synced=True)
                    except Exception:
                        pass
        if not events and self.local_db is not None:
            events = self.local_db.list_teacher_session_events(classroom_id, on_date=on_date) or []
        elif self.local_db is not None:
            # Merge unsynced local events so offline writes still win by timestamp.
            local_events = self.local_db.list_teacher_session_events(classroom_id, on_date=on_date) or []
            by_id = {e["id"]: e for e in events}
            for event in local_events:
                by_id[event["id"]] = event
            events = list(by_id.values())
        return events

    def _invalidate_logged_in_teacher_cache(self):
        with self._logged_in_teacher_cache_lock:
            self._logged_in_teacher_cache = None

    def get_logged_in_teacher(self, as_of=None):
        when = as_of or datetime.now()
        school_day = when.date()
        with self._logged_in_teacher_cache_lock:
            cached = self._logged_in_teacher_cache
            if cached is not None and cached[0] == school_day and as_of is None:
                return cached[1]
        events = self.list_teacher_session_events(on_date=school_day)
        teacher = logged_in_teacher(events, as_of=when, school_day=school_day)
        # Only memoize "now" lookups. Historical as_of queries stay uncached.
        if as_of is None:
            with self._logged_in_teacher_cache_lock:
                self._logged_in_teacher_cache = (school_day, teacher)
        return teacher

    def teacher_login(self, teacher_uid, teacher_name, at=None):
        return self.record_teacher_session_event(
            "login",
            teacher_uid=teacher_uid,
            teacher_name=teacher_name,
            at=at,
        )

    def teacher_logout(self, teacher_uid="", teacher_name="", at=None):
        return self.record_teacher_session_event(
            "logout",
            teacher_uid=teacher_uid,
            teacher_name=teacher_name,
            at=at,
        )

    def save_period_record_for_window(self, period_name, period_start, period_end):
        classroom_id = self.classroom_id or ""
        if not classroom_id:
            return None
        events = self.list_teacher_session_events(on_date=period_start.date())
        row = period_record(
            events,
            classroom_id=classroom_id,
            period_name=period_name,
            period_start=period_start,
            period_end=period_end,
        )
        record_id = f"{classroom_id}_{row['date']}_{row['period']}"
        row["id"] = record_id
        synced = False
        if self.mode == "online" and self.firebase_db:
            try:
                synced = bool(self.firebase_db.upsert_period_record(row))
            except Exception as exc:
                print(f"[ONLINE-FIRST] save_period_record firebase: {exc}")
                synced = False
        if self.local_db is not None:
            self.local_db.upsert_period_record(row, synced=synced)
        return row

    def _sync_teacher_state_to_firebase(self):
        """Push unsynced teacher cards, session events, and period rows."""
        if not self.firebase_db or not self.local_db:
            return
        try:
            for uid, name in (self.local_db.get_teacher_cards() or {}).items():
                self.firebase_db.upsert_teacher_card(uid, name)
        except Exception as exc:
            print(f"[ONLINE-FIRST] sync teacher cards: {exc}")
        try:
            events = self.local_db.unsynced_teacher_session_events()
            synced_ids = []
            for event in events:
                if self.firebase_db.add_teacher_session_event(event):
                    synced_ids.append(event["id"])
            self.local_db.mark_teacher_session_events_synced(synced_ids)
            if synced_ids:
                print(f"[ONLINE-FIRST] Synced {len(synced_ids)} teacher session events")
        except Exception as exc:
            print(f"[ONLINE-FIRST] sync teacher session events: {exc}")
        try:
            records = self.local_db.unsynced_period_records()
            synced_ids = []
            for record in records:
                if self.firebase_db.upsert_period_record(record):
                    synced_ids.append(record["id"])
            self.local_db.mark_period_records_synced(synced_ids)
            if synced_ids:
                print(f"[ONLINE-FIRST] Synced {len(synced_ids)} period records")
        except Exception as exc:
            print(f"[ONLINE-FIRST] sync period records: {exc}")

    def force_sync(self):
        """Force sync (only relevant if offline with local data)"""
        if self.mode == "offline" and self.local_db and self.check_internet_connection():
            print("[ONLINE-FIRST] Manual sync requested...")
            self._transition_to_online()
        elif self.mode == "online":
            print("[ONLINE-FIRST] Already online, no sync needed")
            try:
                self._sync_teacher_state_to_firebase()
            except Exception as exc:
                print(f"[ONLINE-FIRST] Teacher sync on force_sync: {exc}")

    def _pending_local_data_count(self):
        """Rows in local SQLite waiting to sync when offline."""
        if self.mode != "offline" or not self.local_db:
            return 0
        try:
            cursor = self.local_db.conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM bathroom_breaks")
            breaks_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM nurse_visits")
            visits_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM water_visits")
            water_count = cursor.fetchone()[0]
            try:
                cursor.execute("SELECT COUNT(*) FROM guidance_visits")
                guidance_count = cursor.fetchone()[0]
            except Exception:
                guidance_count = 0
            try:
                cursor.execute("SELECT COUNT(*) FROM teacher_session_events WHERE synced = 0")
                session_count = cursor.fetchone()[0]
            except Exception:
                session_count = 0
            try:
                cursor.execute("SELECT COUNT(*) FROM period_records WHERE synced = 0")
                period_count = cursor.fetchone()[0]
            except Exception:
                period_count = 0
            return (
                breaks_count
                + visits_count
                + water_count
                + guidance_count
                + session_count
                + period_count
            )
        except Exception:
            return 0

    def check_firebase_connection(self):
        """
        Lightweight check: internet + Firestore read. Does not initialize Firebase.
        Returns (success: bool, message: str).
        """
        if not self.check_internet_connection(timeout=5):
            return False, "No internet connection"
        if self.firebase_db is None:
            return False, "Firebase client not initialized (offline). Use Reconnect to try again."
        ok, msg = self.firebase_db.ping_firestore()
        if ok:
            self.last_firebase_ping = datetime.now()
            return True, "Firebase / Firestore is reachable."
        return False, f"Firestore error: {msg}"

    def reconnect_firebase(self):
        """
        (Re)establish Firebase: ping existing client, or reinitialize after failed ping / missing client.
        Returns (success: bool, message: str).
        """
        if not self.check_internet_connection(timeout=8):
            return False, "No internet connection"
        if self.firebase_db is not None:
            ok, msg = self.firebase_db.ping_firestore()
            if ok:
                self.is_online = True
                self.mode = "online"
                self.last_firebase_ping = datetime.now()
                return True, "Firebase is reachable."
            print(f"[ONLINE-FIRST] Ping failed ({msg}), reinitializing Firebase client...")
            self.firebase_db = None
        self._transition_to_online()
        if self.firebase_db is not None and self.mode == "online":
            self.is_online = True
            self.last_firebase_ping = datetime.now()
            return True, "Reconnected to Firebase."
        return False, "Could not connect to Firebase. See console for details."
    
    def get_sync_status(self):
        """Status dict consumed by the settings overlay."""
        pending = self._pending_local_data_count()
        firebase_ok = self.mode == "online" and self.firebase_db is not None
        return {
            'mode': self.mode,
            'is_online': self.is_online,
            'firebase_connected': firebase_ok,
            'local_db_active': self.local_db is not None,
            'description': 'Online (Firestore)' if self.mode == 'online' else 'Offline (Local SQLite)',
            'last_sync': self.last_firebase_ping,
            'pending_changes': pending,
            'sync_interval_minutes': self.connectivity_check_interval / 60,
        }
    
    def cleanup(self):
        """Clean up resources"""
        self.check_active = False
        self._stop_outing_listeners()
        if self.check_thread and self.check_thread.is_alive():
            self.check_thread.join(timeout=5)
        if self.local_db:
            # Sync any remaining data before cleanup
            if self.is_online and self.firebase_db:
                try:
                    self._sync_local_to_firebase()
                except:
                    pass

