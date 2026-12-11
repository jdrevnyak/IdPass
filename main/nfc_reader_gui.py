"""
Main NFC Reader GUI Application

This module contains the main application window and orchestrates the different
components imported from other modules.
"""

import math
import sys
import os
import serial
import serial.tools.list_ports
import threading
from datetime import datetime, timedelta
from pathlib import Path
from PyQt5.QtWidgets import QApplication, QMainWindow, QMessageBox
from PyQt5.QtCore import QTimer, Qt, pyqtSignal

# GPIO imports for Raspberry Pi LED control
try:
    import RPi.GPIO as GPIO
    GPIO_AVAILABLE = True
    print("[INFO] GPIO library available - LED control enabled")
except ImportError:
    GPIO_AVAILABLE = False
    print("[WARNING] GPIO library not available - LED control disabled")

# Import our custom modules
from online_first_db import OnlineFirstDatabase
from widgets import HomeScreen
from dialogs import AddStudentDialog, ImportDialog
from overlays import (KeypadOverlay, SettingsOverlay, BathroomOverlay,
                     NurseOverlay, WaterOverlay, GuidanceOverlay, PassOutOverlay,
                     TeacherMenuOverlay, AddStudentOverlay,
                     StudentSelectionOverlay, BreakTypePickerOverlay, PasswordOverlay)
from updater import UpdateManager
from device_config import load_device_config, update_device_config
from network_status import get_wifi_info
from printer import ThermalPrinter
from student_db import normalize_nfc_uid, normalize_student_id_key, PERIODS
from bathroom_line import BathroomLine
from bathroom_line_ui import BathroomLinePlaceOverlay, BathroomLineManagerOverlay
from teacher_session import (
    finished_period,
    should_reset_for_new_day,
    student_outing_allowed,
    teacher_menu_allowed,
)


class NFCReaderGUI(QMainWindow):
    """Main application window for the NFC Reader hall-pass system."""

    # Printing runs on a worker thread; this carries failures back to the GUI thread.
    printer_failed = pyqtSignal(str)
    # Token, success, reason. The token ignores a stale pass-out print.
    pass_print_finished = pyqtSignal(int, bool, str)

    # GPIO pin definitions for LEDs
    RED_LED_PIN = 18      # GPIO 18 - Students are out
    GREEN_LED_PIN = 16    # GPIO 16 - No students out
    BASE_PROMPT = "Select your hall pass destination"
    TEACHER_SIGNIN_PROMPT = "Teacher log in"
    _INFO_MESSAGE_MS = 3500
    _ERROR_MESSAGE_MS = 7000
    _VISIT_ACTION_COOLDOWN_S = 4
    _TEACHER_TAP_WINDOW_S = 1.0
    # Derived from the canonical PERIODS list in student_db.py (single source of truth).
    # Overridden at runtime by periods loaded from Firebase when available.
    DEFAULT_SCHEDULE = [
        (f"Period {name}" if isinstance(name, int) else str(name),
         (start.hour, start.minute),
         (end.hour, end.minute))
        for name, start, end in PERIODS
    ]
    
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Student Hall Pass System")
        # Kiosk panel is 800x480; pin the window to that canvas, then go fullscreen.
        self.setMinimumSize(800, 480)
        self.resize(800, 480)
        self.showFullScreen()

        # Load the classroom/device configuration
        initial_config = load_device_config()
        self._set_classroom_attributes(initial_config, refresh_prompt=False)
        
        # Initialize GPIO for LED control
        self.setup_gpio()
        
        # Initialize Online-First database (Firebase primary, SQLite backup when offline)
        self.db = OnlineFirstDatabase(
            connectivity_check_interval=30,
            classroom_context=self.device_config
        )
        
        # Load school schedule from Firebase (or use default)
        self.SCHEDULE = self.load_schedule_from_firebase()
        
        # Serial connection variables
        self.serial_port = None
        self.serial_connection = None
        self.connection_error_count = 0
        
        # Home screen: dark top bar over a white card of destination tiles
        self.home = HomeScreen()
        self.setCentralWidget(self.home)

        self.header = self.home.top_bar
        self.prompt = self.home.prompt
        self.destination_tiles = self.home.tiles
        self.break_start_button = self.destination_tiles["Bathroom"]
        self.nurse_button = self.destination_tiles["Nurse"]
        self.water_button = self.destination_tiles["Water"]
        self.guidance_button = self.destination_tiles["Guidance"]

        self._base_prompt_text = self.BASE_PROMPT
        self._prompt_override_active = False
        self._current_period = ""
        self.refresh_classroom_prompt()
        
        # Timer for updating header date and time
        self.time_timer = QTimer()
        self.time_timer.timeout.connect(self.update_header_datetime)
        self.time_timer.timeout.connect(self.update_period_label)
        self.time_timer.start(1000)
        self.update_header_datetime()
        self.update_period_label()
        
        # Timer for updating GPIO LED status
        self.led_timer = QTimer()
        self.led_timer.timeout.connect(self.update_gpio_led_status)
        self.led_timer.start(10000)  # Update every 10 seconds
        self.update_gpio_led_status()  # Initial update

        # Timer for the top-bar Wi-Fi glyph (shells out to nmcli, so keep it slow)
        self.wifi_timer = QTimer()
        self.wifi_timer.timeout.connect(self.update_wifi_indicator)
        self.wifi_timer.start(30000)
        self.update_wifi_indicator()
        
        # Serial reading timer
        self.timer = QTimer()
        self.timer.timeout.connect(self.read_serial)
        
        # Message timer for clearing prompt messages
        self.message_timer = QTimer()
        self.message_timer.setSingleShot(True)
        self.message_timer.timeout.connect(self.clear_prompt_message)

        # Prompt status timer (active student status)
        self.prompt_status_timer = QTimer()
        self.prompt_status_timer.timeout.connect(self.update_prompt_status)
        self.prompt_status_timer.start(1000)
        
        # Current student ID
        self.current_student_id = None
        self._recent_visit_actions = {}
        self.printer_failed.connect(self.show_error_message)
        self.pass_print_finished.connect(self._on_pass_print_finished)
        self._pass_print_token = 0
        self._pass_print_callback = None
        self._last_teacher_toggle = None
        self._last_teacher_card_seen = ""

        # Auto-end breaks during passing periods
        self._last_period = None
        self._breaks_ended_this_passing = False
        self._session_day = datetime.now().date()
        self._menu_teacher_uid = ""
        self._menu_teacher_name = ""
        self._logged_in_teacher = None
        self._migrate_device_teacher_card()
        self._refresh_logged_in_teacher()
        
        # Initialize overlays
        self.keypad_overlay = KeypadOverlay(self)
        # The analog clock is gone, so the status pill is the manual-entry target.
        self.prompt.installEventFilter(self)
        self.home.leave_line_btn.clicked.connect(self._leave_front_of_bathroom_line)
        self.settings_overlay = SettingsOverlay(self)
        self.password_overlay = PasswordOverlay(self)
        self.password_overlay.authenticated.connect(self._show_settings_overlay)
        self.home.settings_button.clicked.connect(self._show_pin_overlay)
        self.bathroom_mode = False
        self.break_start_button.clicked.connect(self.show_bathroom_overlay)
        self.bathroom_overlay = BathroomOverlay(self)
        
        # Connect nurse button to nurse overlay
        self.nurse_button.clicked.connect(self.show_nurse_overlay)
        self.nurse_overlay = NurseOverlay(self)
        
        # Connect water button to water overlay
        self.water_button.clicked.connect(self.show_water_overlay)
        self.water_overlay = WaterOverlay(self)

        # Connect guidance button to guidance overlay
        self.guidance_button.clicked.connect(self.show_guidance_overlay)
        self.guidance_overlay = GuidanceOverlay(self)

        self.pass_out_overlay = PassOutOverlay(self)
        self.teacher_menu = TeacherMenuOverlay(self)

        # Add student overlay
        self.add_student_overlay = AddStudentOverlay(self)

        # Student selection overlay for linking NFC cards
        self.student_selection_overlay = StudentSelectionOverlay(self)

        # Connect the card linking success signal
        self.student_selection_overlay.card_linked.connect(self.handle_card_linked)

        # Break-type picker overlay (shown on NFC tap / manual entry)
        self.break_picker_overlay = BreakTypePickerOverlay(self)
        self.break_picker_overlay.break_selected.connect(self._on_break_type_selected)
        self.line_place_overlay = BathroomLinePlaceOverlay(self)
        self.line_manager_overlay = BathroomLineManagerOverlay(self)

        # Overlays exist before the reader can deliver a card.
        self.auto_connect_esp32()
        
        # Initialize update manager (without automatic checking)
        self.update_manager = UpdateManager(
            parent_window=self,
            current_version=self._read_version(),
            repo_owner="jdrevnyak",
            repo_name="IdPass"
        )
        # Automatic update checking is disabled in UpdateManager - users check manually via settings

        # Initialize Thermal Printer (VID/PID from saved settings)
        self.printer = ThermalPrinter(**self._printer_kwargs_from_config(initial_config))



    @staticmethod
    def _read_version():
        version_file = Path(__file__).parent / "version.txt"
        try:
            return version_file.read_text().strip()
        except Exception:
            return "0.0.0"

    @staticmethod
    def _parse_optional_int(value):
        if value is None or str(value).strip() == "":
            return None
        try:
            return int(str(value), 0)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _printer_kwargs_from_config(cls, config):
        config = config or {}
        vid = cls._parse_optional_int(config.get("printer_vendor_id"))
        pid = cls._parse_optional_int(config.get("printer_product_id"))
        kwargs = {}
        if vid is not None:
            kwargs["vendor_id"] = vid
        if pid is not None:
            kwargs["product_id"] = pid
        bus = cls._parse_optional_int(config.get("printer_bus"))
        addr = cls._parse_optional_int(config.get("printer_address"))
        if bus is not None:
            kwargs["bus"] = bus
        if addr is not None:
            kwargs["address"] = addr
        backend = (config.get("printer_backend") or "").strip()
        if backend:
            kwargs["backend_kind"] = backend
        devfile = (config.get("printer_devfile") or "").strip()
        if devfile:
            kwargs["devfile"] = devfile
        baud = cls._parse_optional_int(config.get("printer_baudrate"))
        if baud is not None:
            kwargs["baudrate"] = baud
        return kwargs

    def _set_classroom_attributes(self, config, refresh_prompt=True):
        """Apply classroom configuration to in-memory attributes."""
        self.device_config = config or {}
        self.classroom_id = (self.device_config.get('classroom_id') or '').strip()
        self.classroom_label = (self.device_config.get('classroom_label') or '').strip()
        # Legacy device fields are only used to migrate into the shared teacher set.
        self.teacher_name = (self.device_config.get('teacher_name') or '').strip()
        self.teacher_card_uid = normalize_nfc_uid(self.device_config.get('teacher_card_uid') or '')
        if not hasattr(self, "bathroom_line"):
            self.bathroom_line = BathroomLine.load(self.classroom_id)

        if refresh_prompt and hasattr(self, 'prompt'):
            self.refresh_classroom_prompt()

        if refresh_prompt and hasattr(self, 'settings_overlay'):
            self.settings_overlay.populate_classroom_fields()

    def refresh_classroom_prompt(self):
        """Update the prompt with classroom information."""
        if self.classroom_label:
            classroom_display = self.classroom_label
        elif self.classroom_id:
            classroom_display = f"Classroom {self.classroom_id}"
        else:
            classroom_display = "Classroom not configured"

        # The classroom now lives beside the cap glyph in the top bar, leaving
        # the status pill free for the single call-to-action from the design.
        self.home.classroom_label.setText(classroom_display)
        self._base_prompt_text = self.BASE_PROMPT
        self.prompt.setText(self._base_prompt_text)

    def save_classroom_settings(self, classroom_id, classroom_label, teacher_name=None):
        """Persist classroom settings and refresh UI."""
        updates = {
            "classroom_id": classroom_id.strip(),
            "classroom_label": classroom_label.strip(),
        }
        if teacher_name is not None:
            updates["teacher_name"] = teacher_name.strip()
        updated_config = update_device_config(**updates)
        self._set_classroom_attributes(updated_config)
        if hasattr(self, "bathroom_line"):
            self.bathroom_line.adopt(self.classroom_id)
        if hasattr(self, 'db'):
            try:
                self.db.update_classroom_context(updated_config)
            except AttributeError:
                pass
            try:
                self._refresh_logged_in_teacher()
            except Exception:
                pass
        return updated_config

    def _migrate_device_teacher_card(self):
        """Copy this reader's old one-card enrollment into the shared set."""
        uid = normalize_nfc_uid(getattr(self, "teacher_card_uid", "") or "")
        name = (getattr(self, "teacher_name", "") or "").strip()
        if not uid or not hasattr(self, "db"):
            return
        try:
            self.db.migrate_device_teacher_card(uid, name or uid)
        except Exception as exc:
            print(f"[TEACHER] Device card migration failed: {exc}")

    def _refresh_logged_in_teacher(self):
        if not hasattr(self, "db"):
            self._logged_in_teacher = None
            self._sync_home_for_teacher_session()
            return None
        try:
            self._logged_in_teacher = self.db.get_logged_in_teacher()
        except Exception as exc:
            print(f"[TEACHER] get_logged_in_teacher: {exc}")
            self._logged_in_teacher = None
        self._sync_home_for_teacher_session()
        return self._logged_in_teacher

    def logged_in_teacher_name(self):
        teacher = getattr(self, "_logged_in_teacher", None) or {}
        return (teacher.get("teacher_name") or "").strip()

    def teacher_is_signed_in(self):
        return bool(self.logged_in_teacher_name() or (
            (getattr(self, "_logged_in_teacher", None) or {}).get("teacher_uid") or ""
        ).strip())

    def menu_teacher_name(self):
        name = (getattr(self, "_menu_teacher_name", "") or "").strip()
        if name:
            return name
        return self.logged_in_teacher_name()

    def _sync_home_for_teacher_session(self):
        """Hide destination tiles until a teacher is signed in."""
        if not hasattr(self, "home"):
            return
        signed_in = self.teacher_is_signed_in()
        self.home.set_student_destinations_available(
            signed_in,
            message=self.TEACHER_SIGNIN_PROMPT,
        )
        if not signed_in:
            self._base_prompt_text = self.TEACHER_SIGNIN_PROMPT
            if not getattr(self, "_prompt_override_active", False):
                self.prompt.setText(self._base_prompt_text)
        else:
            self._base_prompt_text = self.BASE_PROMPT
            if not getattr(self, "_prompt_override_active", False):
                # Let update_prompt_status fill the live status on the next tick.
                self.prompt.setText(self.BASE_PROMPT)
    
    def load_schedule_from_firebase(self):
        """Load school schedule from Firebase, or use default if unavailable"""
        try:
            periods = self.db.get_periods()
            if periods:
                # Convert Firebase periods format to GUI format
                # Firebase: (name, time(h,m), time(h,m))
                # GUI: (name, (h, m), (h, m))
                schedule = []
                for period_name, start_time, end_time in periods:
                    schedule.append((
                        period_name,
                        (start_time.hour, start_time.minute),
                        (end_time.hour, end_time.minute)
                    ))
                print(f"[GUI] Loaded {len(schedule)} periods from Firebase")
                return schedule
            else:
                print("[GUI] No periods found in Firebase, using default schedule")
                return self.DEFAULT_SCHEDULE
        except Exception as e:
            print(f"[GUI] Error loading schedule from Firebase: {e}")
            print("[GUI] Using default schedule")
            return self.DEFAULT_SCHEDULE
    
    def closeEvent(self, event):
        """Handle application close event"""
        self.cleanup_gpio()
        # Clean up database resources and force final sync
        if hasattr(self, 'db') and self.db:
            print("[INFO] Performing final sync before closing...")
            self.db.force_sync()
            self.db.cleanup()
        super().closeEvent(event)
    
    def auto_connect_esp32(self):
        """Automatically try to connect to ESP32 on board UART ports only.

        Never open /dev/ttyUSB* or /dev/ttyACM* here — those are the receipt
        printer. Grabbing them makes the next hall-pass print crash the app.
        """
        print("[INFO] Starting ESP32 auto-connect...")
        try:
            import os
            # Header UART only. /dev/ttyAMA10 is the Pi 5 debug header and
            # stays present even when the reader is on GPIO 14/15. Opening it
            # counts as "connected" and then no card is ever read.
            uart_ports = ['/dev/ttyAMA0', '/dev/serial0', '/dev/ttyS0']
            print(f"[INFO] Will try ESP32 ports: {uart_ports}")

            for port in uart_ports:
                try:
                    if not os.path.exists(port):
                        print(f"[INFO] Port {port} does not exist, skipping")
                        continue

                    print(f"[INFO] Attempting to connect to {port}...")
                    self.serial_connection = serial.Serial(port, 115200, timeout=0.1)
                    print(f"[SUCCESS] Auto-connected to ESP32 on {port}")
                    self.timer.start(100)  # Start reading every 100ms
                    return
                except Exception as e:
                    print(f"[ERROR] Failed to connect to {port}: {e}")
                    continue

            print("[WARNING] No ESP32 found on board UART ports "
                  "(not probing ttyUSB/ttyACM — reserved for printer)")
        except Exception as e:
            print(f"[ERROR] Auto-connect error: {e}")

    def keyPressEvent(self, event):
        """Handle key press events for full screen toggle"""
        if event.key() == Qt.Key_F11:
            if self.isFullScreen():
                self.showNormal()
            else:
                self.showFullScreen()
        elif event.key() == Qt.Key_Escape:
            # Allow escape to exit full screen but not close the app
            if self.isFullScreen():
                self.showNormal()
        else:
            super().keyPressEvent(event)

    def parse_uid(self, data):
        """Extract UID from the serial data"""
        print(f"[DEBUG] Parsing UID from data: '{data}'")
        if "UID Value:" in data:
            uid_part = data.split("UID Value:")[1].strip()
            uid = uid_part.replace("0x", "").replace(" ", "")
            print(f"[DEBUG] Extracted UID: '{uid}'")
            norm = normalize_nfc_uid(uid)
            return norm if norm else None
        print(f"[DEBUG] No UID found in data")
        return None
    
    def show_add_student_dialog(self):
        """Show the add student overlay"""
        self.add_student_overlay.show_overlay()

    def show_import_dialog(self):
        """Show dialog to import students from file"""
        dialog = ImportDialog(self)
        if dialog.exec_():
            file_path = dialog.file_path.text()
            if not file_path:
                return
                
            try:
                if file_path.endswith('.csv'):
                    results = self.db.import_from_csv(file_path)
                elif file_path.endswith('.json'):
                    results = self.db.import_from_json(file_path)
                else:
                    QMessageBox.warning(self, "Error", "Unsupported file format")
                    return
                
                # Show results
                message = f"Import completed:\n"
                message += f"Successfully imported: {results['success']}\n"
                message += f"Failed to import: {results['failed']}\n"
                
                if results['errors']:
                    message += "\nErrors:\n"
                    for error in results['errors'][:5]:  # Show first 5 errors
                        message += f"- {error}\n"
                    if len(results['errors']) > 5:
                        message += f"... and {len(results['errors']) - 5} more errors"
                
                QMessageBox.information(self, "Import Results", message)
                
            except Exception as e:
                QMessageBox.critical(self, "Import Error", str(e))

    def update_header_datetime(self):
        """Update the top bar with current date, time, period, and logged-in teacher."""
        now = datetime.now()
        date_str = now.strftime('%d %b %Y').upper()
        time_str = now.strftime('%I:%M %p')
        text = f"{date_str} {time_str}"
        if self._current_period:
            text += f" | {self._current_period}"
        teacher_name = self.logged_in_teacher_name()
        if teacher_name:
            text += f" | {teacher_name}"
        self.home.set_datetime_text(text)
    
    def setup_gpio(self):
        """Initialize GPIO pins for LED control"""
        if not GPIO_AVAILABLE:
            return
            
        try:
            # Set GPIO mode
            GPIO.setmode(GPIO.BCM)
            GPIO.setwarnings(False)
            
            # Setup LED pins as outputs
            GPIO.setup(self.RED_LED_PIN, GPIO.OUT)
            GPIO.setup(self.GREEN_LED_PIN, GPIO.OUT)
            
            # Turn off all LEDs initially
            GPIO.output(self.RED_LED_PIN, GPIO.LOW)
            GPIO.output(self.GREEN_LED_PIN, GPIO.LOW)
            
            print(f"[INFO] GPIO initialized - LEDs on pins {self.RED_LED_PIN} (Red), {self.GREEN_LED_PIN} (Green)")
            
        except Exception as e:
            print(f"[ERROR] Failed to initialize GPIO: {e}")
    
    def update_gpio_led_status(self):
        """Update GPIO LED status based on whether students are out, restricted windows, or passing time"""
        if not GPIO_AVAILABLE:
            return
         
        try:
            now = datetime.now()
            restricted_period = self._is_bathroom_restricted(now)
            is_passing = (self._determine_current_period(now) == "Passing")
            is_after = (self._determine_current_period(now) == "After School")

            # Also reflect if any students are currently out
            has_students_out = False
            try:
                has_students_out = self.db.has_students_out()
            except Exception as e:
                print(f"[WARN] Could not query has_students_out: {e}")
 
            # Turn off both LEDs first
            GPIO.output(self.RED_LED_PIN, GPIO.LOW)
            GPIO.output(self.GREEN_LED_PIN, GPIO.LOW)
 
            if restricted_period or is_passing or has_students_out:
                GPIO.output(self.RED_LED_PIN, GPIO.HIGH)
                if restricted_period:
                    reason = "restricted window"
                elif is_passing:
                    reason = "passing time"
                else:
                    reason = "students out"
                print(f"[LED] RED - Bathroom not allowed ({reason})")
            else:
                GPIO.output(self.GREEN_LED_PIN, GPIO.HIGH)
                print("[LED] GREEN - Bathroom allowed")
                 
        except Exception as e:
            print(f"[ERROR] Failed to update GPIO LED status: {e}")

    def _get_current_period_range(self, now: datetime):
        """Return (start_dt, end_dt) for the current period, else (None, None)."""
        for name, (sh, sm), (eh, em) in self.SCHEDULE:
            start_dt = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
            end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
            if start_dt <= now < end_dt:
                return start_dt, end_dt
        return None, None

    def _is_bathroom_restricted(self, now: datetime) -> bool:
        """True if within first or last 10 minutes of current period."""
        start_dt, end_dt = self._get_current_period_range(now)
        if not start_dt or not end_dt:
            return False
        first_window = start_dt + timedelta(minutes=10)
        last_window = end_dt - timedelta(minutes=10)
        return now < first_window or now >= last_window

    def update_period_label(self):
        """Update the label under the clock with the current period/passing."""
        now = datetime.now()
        try:
            self.db.auto_end_breaks_at_period_end()
        except Exception as e:
            print(f"[GUI] auto_end_breaks_at_period_end: {e}")

        current_period = self._determine_current_period(now)
        previous_period = getattr(self, "_last_period", None)

        # A new calendar day ignores yesterday's login events.
        today = now.date()
        previous_day = getattr(self, "_session_day", None)
        if should_reset_for_new_day(previous_day, today):
            self._refresh_logged_in_teacher()
        self._session_day = today

        finished = finished_period(previous_period, current_period, now, self.SCHEDULE)
        if finished:
            period_name, start_dt, end_dt = finished
            try:
                self.db.save_period_record_for_window(period_name, start_dt, end_dt)
            except Exception as exc:
                print(f"[TEACHER] period record failed: {exc}")

        # Auto-end all bathroom breaks during passing periods
        if current_period == "Passing":
            # Only end breaks once per passing period
            if not self._breaks_ended_this_passing:
                self._auto_end_all_breaks_during_passing()
                self._breaks_ended_this_passing = True
        else:
            # Reset the flag when we leave passing period
            self._breaks_ended_this_passing = False

        self._last_period = current_period

        # The period is rendered alongside the clock text in the top bar.
        # Do not refresh the logged-in teacher here — that used to re-download
        # every teacher_session_event once a second. Login, logout, startup,
        # classroom change, and midnight already refresh.
        self._current_period = current_period
        self.update_header_datetime()

    def _auto_end_all_breaks_during_passing(self):
        """Automatically end all active bathroom breaks during passing periods"""
        try:
            print("[AUTO] Passing period detected - checking for active bathroom breaks to end...")

            # Get all students currently on break
            active_breaks = self.db.get_students_on_break()

            if active_breaks:
                print(f"[AUTO] Found {len(active_breaks)} students on active breaks - ending them...")

                for student_info in active_breaks:
                    nfc_uid, student_id, student_name = student_info

                    # End the bathroom break
                    success, message = self.db.end_bathroom_break(nfc_uid or student_id)

                    if success:
                        print(f"[AUTO] Ended break for {student_name} (ID: {student_id})")
                    else:
                        print(f"[AUTO] Failed to end break for {student_name}: {message}")

                # Update GPIO LED status after ending breaks
                self.update_gpio_led_status()
                print(f"[AUTO] Ended {len(active_breaks)} bathroom breaks during passing period")

            else:
                print("[AUTO] No active breaks to end during passing period")

        except Exception as e:
            print(f"[AUTO] Error auto-ending breaks during passing: {e}")
        finally:
            try:
                self.bathroom_line.clear()
                self.bathroom_line.save()
                self._refresh_outing_ui()
            except Exception as e:
                print(f"[AUTO] Error clearing the bathroom line: {e}")

    def _determine_current_period(self, now: datetime) -> str:
        """Return the current period label or Passing/Before/After School."""
        # Build today's datetimes for schedule windows
        periods = []
        for name, (sh, sm), (eh, em) in self.SCHEDULE:
            start_dt = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
            end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
            periods.append((name, start_dt, end_dt))

        # Determine where now falls
        for idx, (name, start_dt, end_dt) in enumerate(periods):
            if start_dt <= now < end_dt:
                return name
            # Passing window: between this end and next start
            if idx < len(periods) - 1:
                next_start = periods[idx + 1][1]
                if end_dt <= now < next_start:
                    return "Passing"

        # Outside school day
        if now < periods[0][1]:
            return "Before School"
        if now >= periods[-1][2]:
            return "After School"
        return ""
    
    def cleanup_gpio(self):
        """Clean up GPIO resources"""
        if GPIO_AVAILABLE:
            try:
                GPIO.cleanup()
                print("[INFO] GPIO cleaned up")
            except Exception as e:
                print(f"[ERROR] GPIO cleanup failed: {e}")

    def show_keypad_overlay(self):
        """Show the keypad overlay for manual ID entry"""
        self.keypad_overlay.show_overlay()

    def _student_has_active_outing(self, nfc_uid, student_id):
        identifier = normalize_nfc_uid(nfc_uid or "") or normalize_student_id_key(student_id or "")
        if not identifier:
            return False
        try:
            return bool(
                self.db.is_on_break(identifier)
                or self.db.is_at_nurse(identifier)
                or self.db.is_at_water(identifier)
                or self.db.is_at_guidance(identifier)
            )
        except Exception:
            return False

    def _present_student(self, name, nfc_uid, student_id):
        """A known student tapped or entered an ID."""
        if self.keypad_overlay.isVisible():
            self.keypad_overlay.hide()
        entry = self._line_entry(student_id, nfc_uid, name)
        ending = self._student_has_active_outing(nfc_uid, student_id)
        if not ending and not self.teacher_is_signed_in():
            self.show_error_message(self.TEACHER_SIGNIN_PROMPT)
            return
        their_turn = self.bathroom_line.is_front(entry) and not self._bathroom_is_busy()
        if their_turn:
            if self._refuse_new_student_outing():
                return
            if self._is_bathroom_restricted(datetime.now()):
                self.show_error_message(
                    "You can't use the bathroom during the first or last 10 minutes of class."
                )
                return
            if nfc_uid:
                self.process_bathroom_entry(nfc_uid=nfc_uid)
            else:
                self.process_bathroom_entry(student_id=student_id)
            return
        if self.bathroom_line.contains(entry):
            self._show_line_place(entry)
            return
        if not ending and self._refuse_new_student_outing():
            return
        self.break_picker_overlay.show_for_student(
            name, nfc_uid=nfc_uid or "", student_id=student_id or ""
        )

    def _refresh_line_views(self):
        menu = getattr(self, "teacher_menu", None)
        if menu is not None and menu.isVisible():
            menu._refresh_status()
        manager = getattr(self, "line_manager_overlay", None)
        if manager is not None and manager.isVisible():
            manager._rebuild()

    def handle_manual_id_entry(self, student_id):
        """Handle manual ID entry from keypad -- show break-type picker."""
        student_id = normalize_student_id_key(student_id)
        if not student_id:
            self.show_prompt_message("Enter a student ID.")
            return
        result = self.db.get_student_by_student_id(student_id)
        if result:
            nfc_uid, student_name = result
            print(f"[DEBUG] Manual entry resolved student_id {student_id} to nfc_uid {nfc_uid}")
            self._present_student(student_name, nfc_uid or "", student_id)
        else:
            self.show_prompt_message(f"No student found with ID: {student_id}")

    def eventFilter(self, obj, event):
        """Open the manual-entry keypad when the status prompt is tapped."""
        # Use release (not press): showing an overlay mid-press crashes on some
        # Pi touch stacks when the grab is still held.
        if obj == self.prompt and event.type() == event.MouseButtonRelease:
            self.keypad_overlay.show_overlay()
        return super().eventFilter(obj, event)

    def _show_pin_overlay(self):
        """Ask for the settings PIN after the gear icon is tapped."""
        QTimer.singleShot(0, self.password_overlay.show_overlay)

    def _show_settings_overlay(self):
        """Show the settings overlay"""
        QTimer.singleShot(0, self.settings_overlay.show_overlay)

    def show_bathroom_overlay(self):
        """Show the bathroom break overlay"""
        if self._refuse_new_student_outing():
            return
        QTimer.singleShot(0, self.bathroom_overlay.show_overlay)

    def show_nurse_overlay(self):
        """Show the nurse visit overlay"""
        if self._refuse_new_student_outing():
            return
        QTimer.singleShot(0, self.nurse_overlay.show_overlay)
    
    def show_water_overlay(self):
        """Show the water fountain overlay"""
        if self._refuse_new_student_outing():
            return
        QTimer.singleShot(0, self.water_overlay.show_overlay)

    def show_guidance_overlay(self):
        """Show the guidance office overlay"""
        if self._refuse_new_student_outing():
            return
        QTimer.singleShot(0, self.guidance_overlay.show_overlay)

    def show_pass_out_overlay(self):
        """Show the pass-out keypad. The teacher card already opened the menu."""
        QTimer.singleShot(0, self.pass_out_overlay.show_overlay)

    def lookup_pass_out_student(self, student_id=None, nfc_uid=None):
        """Return (name, student_id) for a Pass Out slip, or None after showing an error."""
        if nfc_uid:
            result = self.db.get_student_by_uid(nfc_uid)
            if not result:
                self._report_pass_out_error("No student found with that card.")
                return None
            student_id_db, student_name_db = result
            return student_name_db, student_id_db
        student_id = normalize_student_id_key(student_id) if student_id else None
        if not student_id:
            self._report_pass_out_error("No student information provided.")
            return None
        result = self.db.get_student_by_student_id(student_id)
        if not result:
            self._report_pass_out_error("No student found with that ID.")
            return None
        _, student_name_db = result
        return student_name_db, student_id

    def _report_pass_out_error(self, message):
        """Show a pass-out lookup error on the teacher menu when it is open."""
        menu = getattr(self, "teacher_menu", None)
        if menu is not None and menu.isVisible():
            menu.show_notice(message)
            return
        self.show_error_message(message)

    def print_pass_out(self, student_name, student_id, destination_room, from_teacher_menu=False):
        """Print a Pass Out slip; nothing is recorded as an outing."""
        now = datetime.now()
        details = [
            ("Date", now.strftime("%Y-%m-%d")),
            ("Time", now.strftime("%I:%M %p")),
            ("From", self.classroom_id or "Not set"),
            ("Teacher", self.menu_teacher_name() or "Not set"),
            ("Going to", destination_room),
        ]
        if from_teacher_menu:
            printer = getattr(self, "printer", None)
            if printer is None:
                self.teacher_menu.show_notice("Printer is not available.")
                return
            self.teacher_menu.begin_printing(student_name)
            self._print_pass_async(
                student_name,
                student_id,
                "PASS OUT",
                details=details,
                on_done=self._on_teacher_pass_printed,
            )
            return
        self.show_prompt_message(f"Printing pass for {student_name}")
        self._print_pass_async(student_name, student_id, "PASS OUT", details=details)

    def _on_teacher_pass_printed(self, ok, reason):
        self.teacher_menu.finish_printing(ok, reason)

    def is_teacher_card(self, uid):
        """Shared teacher cards, checked before any student lookup."""
        try:
            return bool(self.db.is_teacher_card(uid))
        except Exception as exc:
            print(f"[TEACHER] is_teacher_card failed: {exc}")
            enrolled = normalize_nfc_uid(getattr(self, "teacher_card_uid", ""))
            return bool(enrolled) and normalize_nfc_uid(uid) == enrolled

    def card_belongs_to_student(self, uid):
        """True, False, or None when the lookup itself fails."""
        try:
            return bool(self.db.get_student_by_uid(uid))
        except Exception as exc:
            print(f"[TEACHER] Student lookup failed: {exc}")
            return None

    def enroll_teacher_card(self, uid, name):
        """Enroll a shared teacher card with a name. Does not require a classroom id."""
        teacher_name = (name or "").strip()
        uid = normalize_nfc_uid(uid)
        if not uid or not teacher_name:
            return False
        ok = self.db.enroll_teacher_card(uid, teacher_name)
        # Keep a local copy so a freshly enrolled reader still works offline.
        update_device_config(teacher_card_uid=uid, teacher_name=teacher_name)
        self.teacher_card_uid = uid
        self.teacher_name = teacher_name
        return ok

    def clear_teacher_card(self, uid=None):
        """Remove a shared teacher card. Defaults to the card shown in settings."""
        target = normalize_nfc_uid(uid or getattr(self, "teacher_card_uid", "") or "")
        if not target:
            return False
        ok = self.db.clear_teacher_card(target)
        if target == normalize_nfc_uid(getattr(self, "teacher_card_uid", "") or ""):
            updated = update_device_config(teacher_card_uid="", teacher_name="")
            self._set_classroom_attributes(updated, refresh_prompt=False)
        return ok

    def list_teacher_cards(self):
        try:
            return self.db.get_teacher_cards()
        except Exception as exc:
            print(f"[TEACHER] list_teacher_cards: {exc}")
            return {}

    def _accept_teacher_toggle(self, uid=""):
        """True for a new badge tap. A card left on the reader is one tap.

        The reader reports the same card every few hundred milliseconds while
        it stays in the field. Each report refreshes the window, so the login
        tap cannot be followed by the teacher menu.
        """
        now = datetime.now()
        card_uid = normalize_nfc_uid(uid or "")
        previous = self._last_teacher_toggle
        previous_uid = getattr(self, "_last_teacher_card_seen", "")
        self._last_teacher_toggle = now
        self._last_teacher_card_seen = card_uid
        if (
            previous is not None
            and (not card_uid or previous_uid == card_uid)
            and (now - previous).total_seconds() < self._TEACHER_TAP_WINDOW_S
        ):
            return False
        return True

    def _remember_teacher_card(self, uid):
        card_uid = normalize_nfc_uid(uid or "")
        name = ""
        if card_uid:
            try:
                name = self.db.get_teacher_card_name(card_uid) or ""
            except Exception:
                name = ""
        self._menu_teacher_uid = card_uid
        self._menu_teacher_name = name
        return card_uid, name

    def _teacher_card_allowed_now(self, denied_message):
        if teacher_menu_allowed(datetime.now(), self.SCHEDULE):
            return True
        self.show_error_message(denied_message)
        return False

    def _login_from_teacher_card(self, uid):
        """Log in the teacher on this badge. Does not open the teacher menu."""
        if not self._accept_teacher_toggle(uid):
            return
        if not self._teacher_card_allowed_now(
            "Teacher log in is only available during the school day."
        ):
            return
        _card_uid, name = self._remember_teacher_card(uid)
        ok, message = self.teacher_log_in()
        if ok:
            self.show_prompt_message(f"{name or 'Teacher'} logged in")
            return
        self.show_error_message(message or "Could not log in.")

    def _on_teacher_card(self, uid):
        """A badge tap logs the teacher in. The menu opens only after someone is signed in."""
        if not self.teacher_is_signed_in():
            self._login_from_teacher_card(uid)
            return
        self._open_teacher_menu(uid)

    def _open_teacher_menu(self, uid=None):
        if not self._accept_teacher_toggle(uid):
            return
        if not self._teacher_card_allowed_now(
            "Teacher menu is only available during the school day."
        ):
            return
        self._remember_teacher_card(uid)
        self.teacher_menu.show_overlay()

    def teacher_log_in(self):
        """Make the teacher on the last badge tap the logged-in teacher."""
        uid = normalize_nfc_uid(getattr(self, "_menu_teacher_uid", "") or "")
        name = (getattr(self, "_menu_teacher_name", "") or "").strip()
        if not uid and not name:
            return False, "No teacher card on this menu."
        ok, result = self.db.teacher_login(uid, name or uid)
        if not ok:
            return False, result
        self._refresh_logged_in_teacher()
        self.update_header_datetime()
        return True, "Logged in."

    def teacher_log_out(self):
        """Clear the logged-in teacher and end every active outing in this classroom."""
        current = getattr(self, "_logged_in_teacher", None) or {}
        ok, result = self.db.teacher_logout(
            teacher_uid=current.get("teacher_uid") or "",
            teacher_name=current.get("teacher_name") or "",
        )
        if not ok:
            return False, result
        ended_count, errors = self._end_all_active_outings()
        if errors:
            print(f"[TEACHER] Logout ended {ended_count} outing(s) with errors: {errors}")
        self._refresh_logged_in_teacher()
        self.update_header_datetime()
        if ended_count:
            return True, f"Logged out. Ended {ended_count} outing(s)."
        return True, "Logged out."

    def _refuse_new_student_outing(self):
        """True when a new outing or line join is refused."""
        if not self.teacher_is_signed_in():
            self.show_error_message(self.TEACHER_SIGNIN_PROMPT)
            return True
        now = datetime.now()
        if student_outing_allowed(now, self.SCHEDULE):
            return False
        label = self._determine_current_period(now)
        if label == "Passing":
            self.show_error_message("Hall passes start when the next period begins.")
        elif label == "Before School":
            self.show_error_message("Hall passes are not available before school.")
        else:
            self.show_error_message("Hall passes are not available after school.")
        return True

    def _end_all_active_outings(self):
        """End every open outing for this classroom. Returns (ended_count, errors)."""
        try:
            outings = self.db.get_active_outings() or []
        except Exception as exc:
            print(f"[OUTINGS] get_active_outings failed: {exc}")
            return 0, [str(exc)]

        ended_count = 0
        errors = []
        for outing in outings:
            uid = outing.get("student_uid", "")
            name = outing.get("student_name") or "Student"
            otype = outing.get("type")
            try:
                if otype == "Bathroom":
                    success, message = self.db.end_bathroom_break(uid)
                elif otype == "Nurse":
                    success, message = self.db.end_nurse_visit(nfc_uid=uid)
                elif otype == "Water":
                    success, message = self.db.end_water_visit(nfc_uid=uid)
                elif otype == "Guidance":
                    success, message = self.db.end_guidance_visit(nfc_uid=uid)
                else:
                    success, message = False, f"Unknown type: {otype}"
                if success:
                    ended_count += 1
                else:
                    errors.append(f"{name} ({otype}): {message}")
            except Exception as exc:
                error_msg = f"{name} ({otype}): {exc}"
                print(f"Error ending break for {error_msg}")
                errors.append(error_msg)

        if hasattr(self, "settings_overlay"):
            try:
                self.settings_overlay.update_active_breaks_status()
            except Exception:
                pass
        self._refresh_outing_ui()
        return ended_count, errors

    def end_active_outings(self, dialog_parent):
        """End every active outing for this classroom.

        Returns True when at least one outing ended. The result dialog is
        shown before returning, so the teacher menu can close after it.
        """
        try:
            outings = self.db.get_active_outings() or []
            if not outings:
                QMessageBox.information(
                    dialog_parent,
                    "No Active Breaks",
                    "There are currently no active bathroom breaks, nurse visits, "
                    "water visits, or guidance visits.",
                )
                return False

            type_labels = {
                "Bathroom": "bathroom break",
                "Nurse": "nurse visit",
                "Water": "water visit",
                "Guidance": "guidance visit",
            }
            break_text = "\n".join(
                f"• {o['student_name']} ({type_labels.get(o['type'], o['type'])})"
                for o in outings
            )
            reply = QMessageBox.question(
                dialog_parent,
                "End Active Breaks",
                f"Are you sure you want to end all active breaks and visits?\n\n{break_text}",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return False

            ended_count, errors = self._end_all_active_outings()

            if errors:
                error_text = "\n".join(errors[:5])
                if len(errors) > 5:
                    error_text += f"\n... and {len(errors) - 5} more errors"
                QMessageBox.warning(
                    dialog_parent,
                    "Breaks Ended with Errors",
                    f"Successfully ended {ended_count} active break(s).\n\nErrors:\n{error_text}",
                )
            else:
                QMessageBox.information(
                    dialog_parent,
                    "Breaks Ended",
                    f"Successfully ended {ended_count} active break(s).",
                )
            return ended_count > 0
        except Exception as exc:
            QMessageBox.critical(dialog_parent, "Error", f"Error ending active breaks: {exc}")
            return False

    def _line_entry(self, student_id, nfc_uid, name):
        return {
            "student_id": normalize_student_id_key(student_id or ""),
            "nfc_uid": normalize_nfc_uid(nfc_uid or ""),
            "name": name or "Student",
        }

    def _bathroom_is_busy(self):
        try:
            return any(o.get("type") == "Bathroom" for o in (self.db.get_active_outings() or []))
        except Exception:
            return False

    def _can_start_bathroom(self, entry, bathroom_busy):
        return (not bathroom_busy) and (
            self.bathroom_line.count() == 0 or self.bathroom_line.is_front(entry)
        )

    def _on_non_bathroom_outing(self, entry):
        try:
            outings = self.db.get_active_outings() or []
        except Exception:
            return False
        card = entry.get("nfc_uid") or ""
        student_id = entry.get("student_id") or ""
        for outing in outings:
            if outing.get("type") == "Bathroom":
                continue
            uid = outing.get("student_uid") or ""
            if card and uid == card:
                return True
            if student_id and uid == student_id:
                return True
        return False

    def _show_line_place(self, entry):
        if self.bathroom_overlay.isVisible():
            self.bathroom_overlay.hide()
        place = self.bathroom_line.place(entry)
        if place:
            self.line_place_overlay.show_place(entry, place)
        self._refresh_outing_ui()

    def _start_bathroom_from_line(self, identifier, entry, student_name_db, student_id_db, nfc_uid, student_id):
        success, message = self.db.start_bathroom_break(identifier)
        if not success:
            self.show_error_message(message)
            return
        ended_existing_break = "previous break ended" in str(message).lower()
        if ended_existing_break:
            self.show_prompt_message("Bathroom break ended!")
        else:
            self.bathroom_line.remove_matching(entry)
            self.bathroom_line.save()
            self.show_prompt_message("Bathroom break started!")
        self._refresh_outing_ui()
        QTimer.singleShot(3000, self.bathroom_overlay.hide)
        if not ended_existing_break:
            print_name = student_name_db
            print_id = student_id_db if nfc_uid else student_id
            print_location = self.classroom_label if self.classroom_label else (
                f"Classroom {self.classroom_id}" if self.classroom_id else None
            )
            self._print_pass_async(print_name, print_id, "BATHROOM PASS", print_location)

    def _drop_from_bathroom_line(self, student_id, nfc_uid):
        entry = self._line_entry(student_id, nfc_uid, "")
        if self.bathroom_line.remove_matching(entry):
            self.bathroom_line.save()
            self._refresh_outing_ui()

    def bathroom_picker_label(self, nfc_uid, student_id):
        """Join line when this student cannot start the bathroom yet."""
        entry = self._line_entry(student_id, nfc_uid, "")
        if self._can_start_bathroom(entry, self._bathroom_is_busy()):
            return None
        return "Join line"

    def leave_bathroom_line(self, entry):
        if self.bathroom_line.remove_matching(entry):
            self.bathroom_line.save()
        self._refresh_outing_ui()

    def _leave_front_of_bathroom_line(self):
        if self.bathroom_line.count() == 0:
            return
        self.bathroom_line.remove_index(0)
        self.bathroom_line.save()
        self._refresh_outing_ui()

    def remove_bathroom_line_index(self, index):
        self.bathroom_line.remove_index(index)
        self.bathroom_line.save()
        self._refresh_outing_ui()

    def clear_bathroom_line(self):
        self.bathroom_line.clear()
        self.bathroom_line.save()
        self._refresh_outing_ui()

    def show_bathroom_line_manager(self):
        self.line_manager_overlay.show_overlay()

    def process_bathroom_entry(self, student_id=None, nfc_uid=None):
        """Process bathroom break entry/exit"""
        # Unified logic: use nfc_uid if available, else use student_id
        student_name_db = "Student"
        identifier = None
        student_id_db = None
        nfc_uid_db = None
        
        if nfc_uid:
            result = self.db.get_student_by_uid(nfc_uid)
            if not result:
                self.show_error_message("No student found with that card.")
                return
            student_id_db, student_name_db = result
            identifier = nfc_uid
        elif student_id:
            student_id = normalize_student_id_key(student_id)
            if not student_id:
                self.show_error_message("No student information provided.")
                return
            result = self.db.get_student_by_student_id(student_id)
            if not result:
                self.show_error_message("No student found with that ID.")
                return
            nfc_uid_db, student_name_db = result
            identifier = nfc_uid_db if nfc_uid_db else student_id
        else:
            self.show_error_message("No student information provided.")
            return

        print(f"[DEBUG] Bathroom entry using identifier: {identifier}")
        is_on_break = self.db.is_on_break(identifier)
        entry = self._line_entry(
            student_id_db or student_id or "",
            nfc_uid or nfc_uid_db or "",
            student_name_db,
        )

        if is_on_break:
            if self._is_repeated_visit_action("Bathroom", identifier):
                return
            success, message = self.db.end_bathroom_break(identifier)
            if success:
                self.show_prompt_message("Bathroom break ended!")
                self._refresh_outing_ui()
                QTimer.singleShot(3000, self.bathroom_overlay.hide)
            else:
                self.show_error_message(message)
            return

        if self._refuse_new_student_outing():
            return

        if self._on_non_bathroom_outing(entry):
            self.show_error_message("End your other visit before using the bathroom.")
            return

        bathroom_busy = self._bathroom_is_busy()
        if self._can_start_bathroom(entry, bathroom_busy):
            if self._is_bathroom_restricted(datetime.now()):
                self.show_error_message(
                    "You can't use the bathroom during the first or last 10 minutes of class."
                )
                return
            if self._is_repeated_visit_action("Bathroom", identifier):
                return
            self._start_bathroom_from_line(identifier, entry, student_name_db, student_id_db, nfc_uid, student_id)
            return

        if self._is_bathroom_restricted(datetime.now()):
            if self.bathroom_line.contains(entry):
                self._show_line_place(entry)
            else:
                self.show_error_message(
                    "You can't use the bathroom during the first or last 10 minutes of class."
                )
            return

        if self.bathroom_line.contains(entry):
            self._show_line_place(entry)
            return
        self.bathroom_line.join(entry)
        self.bathroom_line.save()
        self._show_line_place(entry)
        self._refresh_outing_ui()

    def _print_pass_async(self, student_name, student_id, pass_type, location=None, details=None, on_done=None):
        """Print a hall pass on a background thread so USB I/O cannot freeze the UI."""
        printer = getattr(self, "printer", None)
        if printer is None:
            if on_done is not None:
                on_done(False, "Printer is not available.")
            return

        token = None
        if on_done is not None:
            self._pass_print_token += 1
            token = self._pass_print_token
            self._pass_print_callback = on_done

        def work():
            try:
                printed = printer.print_pass(
                    student_name,
                    student_id,
                    pass_type=pass_type,
                    location=location,
                    details=details,
                )
                if printed:
                    ok, reason = True, ""
                else:
                    ok = False
                    reason = getattr(printer, "last_error", "") or "printer not responding"
                    print(f"[PRINTER] Pass was not printed: {reason}")
            except Exception as e:
                ok, reason = False, str(e)
                print(f"[PRINTER] Background print failed: {e}")
            if token is not None:
                self.pass_print_finished.emit(token, ok, reason)
            elif not ok:
                self.printer_failed.emit(f"Pass did not print: {reason}")

        threading.Thread(target=work, daemon=True).start()

    def _on_pass_print_finished(self, token, ok, reason):
        if token != self._pass_print_token:
            return
        callback = self._pass_print_callback
        self._pass_print_callback = None
        if callback:
            callback(ok, reason)

    def _is_repeated_visit_action(self, visit_type, identifier):
        """Ignore duplicate card reads/button submissions that would toggle a visit twice."""
        now = datetime.now()
        key = (str(visit_type), str(identifier))
        previous = self._recent_visit_actions.get(key)
        self._recent_visit_actions[key] = now

        cutoff = now - timedelta(seconds=self._VISIT_ACTION_COOLDOWN_S * 2)
        self._recent_visit_actions = {
            action: timestamp
            for action, timestamp in self._recent_visit_actions.items()
            if timestamp >= cutoff
        }

        if previous is None:
            return False
        if (now - previous).total_seconds() >= self._VISIT_ACTION_COOLDOWN_S:
            return False

        print(
            f"[VISIT] Ignoring repeated {visit_type} action for {identifier} "
            f"within {self._VISIT_ACTION_COOLDOWN_S}s"
        )
        return True

    def process_nurse_entry(self, student_id=None, nfc_uid=None):
        """Process nurse visit entry/exit"""
        # Unified logic: use nfc_uid if available, else use student_id
        student_name_db = "Student"
        
        if nfc_uid:
            result = self.db.get_student_by_uid(nfc_uid)
            if not result:
                self.show_error_message("No student found with that card.")
                return
            student_id_db, student_name_db = result
            identifier = normalize_nfc_uid(nfc_uid)
            visit_kwargs = {"nfc_uid": identifier}
        elif student_id:
            student_id = normalize_student_id_key(student_id)
            if not student_id:
                self.show_error_message("No student information provided.")
                return
            result = self.db.get_student_by_student_id(student_id)
            if not result:
                self.show_error_message("No student found with that ID.")
                return
            nfc_uid_db, student_name_db = result
            if nfc_uid_db:
                identifier = normalize_nfc_uid(nfc_uid_db)
                visit_kwargs = {"nfc_uid": identifier}
            else:
                identifier = student_id
                visit_kwargs = {"student_id": identifier}
        else:
            self.show_error_message("No student information provided.")
            return

        if self._is_repeated_visit_action("Nurse", identifier):
            return

        print(f"[DEBUG] Nurse entry using identifier: {identifier}")
        is_on_nurse_visit = self.db.is_at_nurse(identifier)
        if is_on_nurse_visit:
            # Start and end must key off the same identifier the check used.
            success, message = self.db.end_nurse_visit(**visit_kwargs)
            if success:
                self.show_prompt_message("Nurse visit ended!")
                self._refresh_outing_ui()
                QTimer.singleShot(3000, self.nurse_overlay.hide)
            else:
                self.show_error_message(message)
        else:
            if self._refuse_new_student_outing():
                return
            success, message = self.db.start_nurse_visit(**visit_kwargs)
            if success:
                ended_existing_visit = "previous nurse visit ended" in str(message).lower()
                if ended_existing_visit:
                    self.show_prompt_message("Nurse visit ended!")
                else:
                    self.show_prompt_message("Nurse visit started!")
                self._refresh_outing_ui()
                QTimer.singleShot(3000, self.nurse_overlay.hide)

                if not ended_existing_visit:
                    print_name = student_name_db
                    print_id = student_id_db if nfc_uid else student_id
                    self._drop_from_bathroom_line(print_id, nfc_uid or "")
                    print_location = self.classroom_label if self.classroom_label else (f"Classroom {self.classroom_id}" if self.classroom_id else None)
                    self._print_pass_async(print_name, print_id, "NURSE PASS", print_location)

            else:
                self.show_error_message(message)

    def process_water_entry(self, student_id=None, nfc_uid=None):
        """Process water fountain visit entry/exit"""
        # Unified logic: use nfc_uid if available, else use student_id
        student_name_db = "Student"
        
        if nfc_uid:
            result = self.db.get_student_by_uid(nfc_uid)
            if not result:
                self.show_error_message("No student found with that card.")
                return
            student_id_db, student_name_db = result
            identifier = normalize_nfc_uid(nfc_uid)
            visit_kwargs = {"nfc_uid": identifier}
        elif student_id:
            student_id = normalize_student_id_key(student_id)
            if not student_id:
                self.show_error_message("No student information provided.")
                return
            result = self.db.get_student_by_student_id(student_id)
            if not result:
                self.show_error_message("No student found with that ID.")
                return
            nfc_uid_db, student_name_db = result
            if nfc_uid_db:
                identifier = normalize_nfc_uid(nfc_uid_db)
                visit_kwargs = {"nfc_uid": identifier}
            else:
                identifier = student_id
                visit_kwargs = {"student_id": identifier}
        else:
            self.show_error_message("No student information provided.")
            return

        if self._is_repeated_visit_action("Water", identifier):
            return

        print(f"[DEBUG] Water entry using identifier: {identifier}")
        is_at_water = self.db.is_at_water(identifier)
        if is_at_water:
            # Start and end must key off the same identifier the check used.
            success, message = self.db.end_water_visit(**visit_kwargs)
            if success:
                self.show_prompt_message("Water visit ended!")
                self._refresh_outing_ui()
                QTimer.singleShot(3000, self.water_overlay.hide)
            else:
                self.show_error_message(message)
        else:
            if self._refuse_new_student_outing():
                return
            success, message = self.db.start_water_visit(**visit_kwargs)
            if success:
                ended_existing_visit = "previous water visit ended" in str(message).lower()
                if ended_existing_visit:
                    self.show_prompt_message("Water visit ended!")
                else:
                    self.show_prompt_message("Water visit started!")
                self._refresh_outing_ui()
                QTimer.singleShot(3000, self.water_overlay.hide)

                if not ended_existing_visit:
                    print_name = student_name_db
                    print_id = student_id_db if nfc_uid else student_id
                    self._drop_from_bathroom_line(print_id, nfc_uid or "")
                    print_location = self.classroom_label if self.classroom_label else (f"Classroom {self.classroom_id}" if self.classroom_id else None)
                    self._print_pass_async(print_name, print_id, "WATER PASS", print_location)
            else:
                self.show_error_message(message)

    def process_guidance_entry(self, student_id=None, nfc_uid=None):
        """Process guidance office visit entry/exit"""
        # Unified logic: use nfc_uid if available, else use student_id
        student_name_db = "Student"

        if nfc_uid:
            result = self.db.get_student_by_uid(nfc_uid)
            if not result:
                self.show_error_message("No student found with that card.")
                return
            student_id_db, student_name_db = result
            identifier = normalize_nfc_uid(nfc_uid)
            visit_kwargs = {"nfc_uid": identifier}
        elif student_id:
            student_id = normalize_student_id_key(student_id)
            if not student_id:
                self.show_error_message("No student information provided.")
                return
            result = self.db.get_student_by_student_id(student_id)
            if not result:
                self.show_error_message("No student found with that ID.")
                return
            nfc_uid_db, student_name_db = result
            if nfc_uid_db:
                identifier = normalize_nfc_uid(nfc_uid_db)
                visit_kwargs = {"nfc_uid": identifier}
            else:
                identifier = student_id
                visit_kwargs = {"student_id": identifier}
        else:
            self.show_error_message("No student information provided.")
            return

        if self._is_repeated_visit_action("Guidance", identifier):
            return

        print(f"[DEBUG] Guidance entry using identifier: {identifier}")
        is_at_guidance = self.db.is_at_guidance(identifier)
        if is_at_guidance:
            # Start and end must key off the same identifier the check used.
            success, message = self.db.end_guidance_visit(**visit_kwargs)
            if success:
                self.show_prompt_message("Guidance visit ended!")
                self._refresh_outing_ui()
                QTimer.singleShot(3000, self.guidance_overlay.hide)
            else:
                self.show_error_message(message)
        else:
            if self._refuse_new_student_outing():
                return
            success, message = self.db.start_guidance_visit(**visit_kwargs)
            if success:
                ended_existing_visit = "previous guidance visit ended" in str(message).lower()
                if ended_existing_visit:
                    self.show_prompt_message("Guidance visit ended!")
                else:
                    self.show_prompt_message("Guidance visit started!")
                self._refresh_outing_ui()
                QTimer.singleShot(3000, self.guidance_overlay.hide)

                if not ended_existing_visit:
                    print_name = student_name_db
                    print_id = student_id_db if nfc_uid else student_id
                    self._drop_from_bathroom_line(print_id, nfc_uid or "")
                    print_location = self.classroom_label if self.classroom_label else (f"Classroom {self.classroom_id}" if self.classroom_id else None)
                    self._print_pass_async(print_name, print_id, "GUIDANCE PASS", print_location)
            else:
                self.show_error_message(message)

    def _close_serial(self):
        """Safely close the current serial connection."""
        if self.serial_connection:
            try:
                self.serial_connection.close()
            except Exception:
                pass
            self.serial_connection = None

    def _attempt_reconnect(self):
        """Try to re-establish the serial connection after an error."""
        self._close_serial()
        self.connection_error_count += 1
        backoff = min(self.connection_error_count * 5, 30)
        print(f"[SERIAL] Will attempt reconnect in ~{backoff}s "
              f"(error #{self.connection_error_count})")
        QTimer.singleShot(backoff * 1000, self._reconnect)

    def _reconnect(self):
        """Callback fired after backoff; delegates to auto_connect_esp32."""
        print("[SERIAL] Attempting auto-reconnect...")
        self.auto_connect_esp32()
        if self.serial_connection:
            self.connection_error_count = 0
            print("[SERIAL] Reconnected successfully")
        else:
            print("[SERIAL] Reconnect failed, will retry on next serial read")

    def read_serial(self):
        """Read data from serial connection and process NFC cards"""
        if not self.serial_connection:
            return
        try:
            if self.serial_connection.is_open and self.serial_connection.in_waiting:
                raw = self.serial_connection.readline()
                data = raw.decode("utf-8", errors="replace").strip()
                print(f"[DEBUG] Received serial data: '{data}'")
                if data:
                    self.connection_error_count = 0
                    uid = self.parse_uid(data)
                    print(f"[DEBUG] Parsed UID: {uid}")
                    if uid:
                        self._handle_card(uid)
        except Exception as e:
            print(f"[SERIAL] Error reading serial: {e}")
            self._attempt_reconnect()

    def _modal_dialog_open(self):
        return QApplication.activeModalWidget() is not None

    def _open_visit_overlay(self):
        for overlay in (
            self.bathroom_overlay,
            self.nurse_overlay,
            self.water_overlay,
            self.guidance_overlay,
        ):
            if overlay.isVisible():
                return overlay
        return None

    def _handle_card(self, uid):
        """Route one card tap. The teacher card is recognized before a student."""
        if self._modal_dialog_open() or self.password_overlay.isVisible():
            return

        teacher = self.is_teacher_card(uid)

        if self.add_student_overlay.isVisible():
            if teacher:
                self.add_student_overlay.show_message("This card is the teacher card.")
                return
            self.add_student_overlay.auto_fill_nfc_uid(uid)
            return

        if self.student_selection_overlay.isVisible():
            if teacher:
                self.student_selection_overlay.show_message("This card is the teacher card.")
            return

        if self.settings_overlay.isVisible():
            if self.settings_overlay.is_enroll_armed():
                self.settings_overlay.accept_teacher_card_tap(uid)
            return

        if self.line_manager_overlay.isVisible():
            if teacher and self._accept_teacher_toggle(uid):
                self.line_manager_overlay.hide()
            return

        if self.line_place_overlay.isVisible():
            self.line_place_overlay.hide()
            if teacher:
                self._on_teacher_card(uid)
                return

        visit = self._open_visit_overlay()
        if visit is not None:
            if teacher:
                visit.hide()
                self._on_teacher_card(uid)
                return
            visit.process_card(uid)
            return

        if self.pass_out_overlay.isVisible():
            # The teacher card that opened this screen is often still in range.
            # Cancel closes it. A student card is the scan this screen is waiting for.
            if teacher:
                return
            if self.pass_out_overlay.is_awaiting_student():
                self.pass_out_overlay.process_card(uid)
            return

        if self.teacher_menu.isVisible():
            # A card left on the reader scans again. Cancel is the close control.
            return

        if self.break_picker_overlay.isVisible():
            if teacher:
                self.break_picker_overlay.hide()
                self._on_teacher_card(uid)
                return
            self.break_picker_overlay.hide()

        if teacher:
            self._on_teacher_card(uid)
            return

        print(f"[DEBUG] Processing NFC tap with UID: {uid}")
        self.current_student_id = uid
        result = self.db.get_student_by_uid(uid)
        if result:
            student_id, student_name = result
            print(f"[DEBUG] Found student: {student_name} (ID: {student_id})")
            self._present_student(student_name, uid, student_id)
            return
        print(f"[DEBUG] Unknown student with UID: {uid}")
        self.show_prompt_message(f"Unknown Card (UID: {uid})\nChecking for students to link...")
        unassigned_students = self.db.get_students_without_nfc_uid()
        if unassigned_students:
            print(f"[DEBUG] Found {len(unassigned_students)} students without NFC UIDs, showing selection overlay")
            self.student_selection_overlay.show_overlay(uid)
        else:
            print(f"[DEBUG] No students without NFC UIDs found")
            self.show_prompt_message(f"Unknown Student (UID: {uid})\nNo unassigned students available")

    def show_prompt_message(self, message, duration=None):
        """Show a temporary prompt; a new message safely replaces its timer."""
        if duration is None:
            duration = self._INFO_MESSAGE_MS
        self._prompt_override_active = True
        self.prompt.setText(message)
        self.message_timer.start(duration)

    def show_error_message(self, message, duration=None):
        """Show a student-facing error long enough to read on the touchscreen."""
        if duration is None:
            duration = self._ERROR_MESSAGE_MS
        self.show_prompt_message(message, duration)
    
    def clear_prompt_message(self):
        """Clear the prompt message and restore default text"""
        self._prompt_override_active = False
        self.prompt.setText(self._base_prompt_text if hasattr(self, '_base_prompt_text') else self.BASE_PROMPT)

    def update_wifi_indicator(self):
        """Colour the top-bar Wi-Fi glyph to reflect the current link state."""
        try:
            self.home.set_wifi_connected(bool(get_wifi_info().get("connected")))
        except Exception as e:
            print(f"[WIFI] Could not read status: {e}")

    def update_prompt_status(self):
        """Show who is out, who is waiting, and whose bathroom turn it is."""
        try:
            now = datetime.now()
            bathroom_free = not self._bathroom_is_busy()
            _expired, changed = self.bathroom_line.tick(
                now, bathroom_free, self._is_bathroom_restricted(now)
            )
            if changed:
                self.bathroom_line.save()
                self._refresh_line_views()
            remaining = self.bathroom_line.remaining_seconds(now, bathroom_free)
            if hasattr(self, "home"):
                self.home.leave_line_btn.setVisible(
                    remaining is not None and self.teacher_is_signed_in()
                )

            try:
                outings = self.db.get_active_outings()
            except Exception as exc:
                print(f"[PROMPT] Unable to fetch active outings: {exc}")
                outings = []

            self._update_visit_button_labels(outings)
            if self._prompt_override_active:
                return
            if not self.teacher_is_signed_in():
                self.prompt.setText(self.TEACHER_SIGNIN_PROMPT)
                return

            waiting = self.bathroom_line.count()
            if remaining is not None:
                seconds_left = max(0, math.ceil(remaining))
                minutes, seconds = divmod(seconds_left, 60)
                name = self.bathroom_line.front_name() or "Student"
                text = f"{name}  {minutes}:{seconds:02d}"
                if waiting:
                    text += f"  ·  {waiting} waiting"
                self.prompt.setText(text)
                return

            if outings:
                active = outings[0]
                start = active.get("start")
                if not isinstance(start, datetime):
                    raise TypeError(f"outing start is {type(start)!r}, expected datetime")
                elapsed = datetime.now() - start
                minutes = int(elapsed.total_seconds() // 60)
                seconds = int(elapsed.total_seconds() % 60)
                label = active.get('type', 'Out')
                student_name = active.get('student_name', 'Student')
                text = f"{label}: {student_name}   Elapsed {minutes:02d}:{seconds:02d}"
                if waiting:
                    text += f"  ·  {waiting} waiting"
                self.prompt.setText(text)
            elif waiting:
                self.prompt.setText(f"{waiting} waiting")
            else:
                self.prompt.setText(self._base_prompt_text if hasattr(self, '_base_prompt_text') else self.BASE_PROMPT)
        except Exception as exc:
            print(f"[PROMPT] update_prompt_status failed: {exc}")

    def _refresh_outing_ui(self):
        """Immediately apply LED + tile lockout after a visit starts or ends."""
        self.update_gpio_led_status()
        self.update_prompt_status()

    def _update_visit_button_labels(self, outings):
        """Flip destination tiles to their 'End …' state while a visit is active."""
        outings = outings or []
        active_types = {o.get("type") for o in outings}
        for destination, tile in self.destination_tiles.items():
            tile.set_active(destination in active_types)
            if destination in ("Bathroom", "Water"):
                tile.setEnabled(True)
        bathroom = self.destination_tiles.get("Bathroom")
        if bathroom is not None:
            bathroom_out = "Bathroom" in active_types
            if bathroom_out or self.bathroom_line.count():
                bathroom.set_fixed_label("Join line")
                bathroom.set_active(bathroom_out)
            else:
                bathroom.set_fixed_label(None)

        count = len(outings)
        if count:
            noun = "Student" if count == 1 else "Students"
            self.home.system_pill.set_state("busy", f"{count} {noun} Out")
        else:
            self.home.system_pill.set_state("ok", "System Ready")
    
    def _on_break_type_selected(self, break_type, nfc_uid, student_id):
        """Route the break-type picker selection to the appropriate process method."""
        kwargs = {}
        if nfc_uid:
            kwargs["nfc_uid"] = nfc_uid
        if student_id:
            kwargs["student_id"] = student_id

        if break_type == "Bathroom":
            self.process_bathroom_entry(**kwargs)
        elif break_type == "Nurse":
            self.process_nurse_entry(**kwargs)
        elif break_type == "Water":
            self.process_water_entry(**kwargs)
        elif break_type == "Guidance":
            self.process_guidance_entry(**kwargs)

    def handle_card_linked(self, nfc_uid, student_name):
        """Handle successful card linking."""
        print(f"[DEBUG] Card {nfc_uid} linked to {student_name}")
        self.show_prompt_message(f"Card linked to {student_name}\nTap again to start a pass.")


def _apply_app_dialog_palette(app):
    """Ensure message boxes and dialogs stay readable (dark text on light ground).

    Semi-transparent overlay parents can confuse palette inheritance on some platforms,
    producing black-on-black QMessageBox text."""
    app.setStyleSheet(
        """
        QMessageBox {
            background-color: #ffffff;
            color: #23405a;
        }
        QMessageBox QLabel {
            color: #23405a;
            background-color: #ffffff;
        }
        QMessageBox QPushButton {
            background-color: #2bb3a3;
            color: #ffffff;
            border: none;
            border-radius: 8px;
            padding: 8px 18px;
            min-width: 80px;
            font-weight: bold;
        }
        QMessageBox QPushButton:hover {
            background-color: #249e90;
        }
        QMessageBox QPushButton:pressed {
            background-color: #1e857a;
        }
        QMessageBox QDialogButtonBox {
            background-color: #f5f7fa;
        }
        QDialog {
            background-color: #ffffff;
            color: #23405a;
        }
        QDialog QLabel {
            color: #23405a;
            background-color: transparent;
        }
        QProgressDialog {
            background-color: #ffffff;
            color: #23405a;
        }
        QProgressDialog QLabel {
            color: #23405a;
        }
        """
    )


def main():
    """Main entry point for the application"""
    from reader_uart import ensure_reader_uart
    ensure_reader_uart()

    app = QApplication(sys.argv)
    _apply_app_dialog_palette(app)
    window = NFCReaderGUI()
    window.show()

    try:
        sys.exit(app.exec_())
    except KeyboardInterrupt:
        print("\n[INFO] Application interrupted by user")
        window.cleanup_gpio()
        sys.exit(0)


if __name__ == '__main__':
    main()
