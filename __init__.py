import random
import uuid

from pynicotine.events import events
from pynicotine.slskmessages import SendUploadSpeed, GetUserStats
from pynicotine.pluginsystem import BasePlugin


class Plugin(BasePlugin):

    @staticmethod
    def get_ordinal(n: int) -> str:
        """Appends an ordinal suffix to a number."""
        if 11 <= (n % 100) <= 13:
            suffix = "th"
        else:
            suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"{n}{suffix}"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.settings = {
            "send_on_conn": False,             # Send speed on server connect
            "send_periodic": False,            # Enable periodic speed reporting (requires plugin reload)
            "interval": 30,                    # Periodic interval (minutes, 1-60)
            "periodic_variance_enabled": False,# Randomize periodic interval
            "periodic_variance_seconds": 10,   # Interval variance (seconds, ± value, 0-60)
            "speed": 7.5,                      # Base speed to report (MiB/s, 1-1000)
            "speed_variance_enabled": False,   # Randomize reported speed
            "speed_variance_percent": 5.0,     # Speed variance (±% of base speed, 0-100)
            "log_interval_reports": True,      # Log periodic speed reports
            "send_on_ulf": False,              # Send speed on upload finished
            "send_every_nth_upload": 4,        # Send every Xth upload (1-30)
            "log_upload_reports": True,        # Log upload finished reports
        }

        self.metasettings = {
            "send_on_conn": {
                "description": "Send On Server Connect",
                "type": "bool",
            },
            "speed": {
                "description": "Speed To Report (MiB/s)",
                "type": "float",
                "minimum": 1.0,
                "maximum": 1000.0,
                "stepsize": 0.1,
            },
            "speed_variance_enabled": {
                "description": "Enable Speed Variance",
                "type": "bool",
            },
            "speed_variance_percent": {
                "description": "Speed Variance (±% Of Report Speed)",
                "type": "float",
                "minimum": 0.0,
                "maximum": 100.0,
                "stepsize": 0.1,
            },
            "send_periodic": {
                "description": "Send Periodically (requires plugin reload)",
                "type": "bool",
            },
            "log_interval_reports": {
                "description": "Log periodic speed reports",
                "type": "bool",
            },
            "interval": {
                "description": "Periodic Interval (minutes)",
                "type": "int",
                "minimum": 1,
                "maximum": 60,
            },
            "periodic_variance_enabled": {
                "description": "Enable Interval Variance",
                "type": "bool",
            },
            "periodic_variance_seconds": {
                "description": "Interval Variance (seconds, ± value)",
                "type": "int",
                "minimum": 0,
                "maximum": 60,
            },
            "send_on_ulf": {
                "description": "Send On Upload Finished",
                "type": "bool",
            },
            "send_every_nth_upload": {
                "description": "Send Every Nth Upload",
                "type": "int",
                "minimum": 1,
                "maximum": 30,
            },
            "log_upload_reports": {
                "description": "Log Upload Finished Reports",
                "type": "bool",
            },
        }

        self.commands = {
            "speedsend": {
                "callback": self.cmd_send_upload_speed,
                "description": "Force send upload speed update now.",
            },
            "speedstat": {
                "callback": self.cmd_check_server_speed,
                "description": "Check your current server-reported stats.",
            },
        }

        # Runtime state attributes, managed on the main thread
        self._event_tokens = {} # Stores tokens for all scheduled events
        self._pending_stats_request = False # Flag for GetUserStats response
        self._upload_count = 0 # Counter for Nth upload reporting

    # ---------------------------
    # Lifecycle hooks
    # ---------------------------

    def loaded_notification(self):
        """Called when the plugin is loaded or reloaded."""
        if self.settings.get("send_periodic"):
            # Schedule initial periodic worker run
            token = events.schedule(delay=5, callback=self._periodic_worker)
            self._event_tokens["PERIODIC_TASK"] = token
            self.log("Periodic speed reporting enabled.")

    def disable(self):
        """Called when the plugin is disabled."""
        for token in list(self._event_tokens.values()):
            events.cancel_scheduled(token)
        self._event_tokens.clear()
        self._pending_stats_request = False
        self._upload_count = 0
        self.log("Plugin disabled: All scheduled tasks cancelled.")

    # ---------------------------
    # Variance calculation helpers
    # ---------------------------

    def _compute_periodic_delay_seconds(self) -> int:
        """Calculates the next periodic delay in seconds, including variance."""
        base_minutes = int(self.settings.get("interval", 30))
        base_seconds = base_minutes * 60

        if not self.settings.get("periodic_variance_enabled"):
            return max(1, base_seconds) # Ensure minimum 1 second delay

        variance_seconds = int(self.settings.get("periodic_variance_seconds", 0))
        # Clamp variance to its allowed range for safety, even if metasettings defines it
        variance_seconds = max(0, min(60, variance_seconds))

        jitter = random.randint(-variance_seconds, variance_seconds) if variance_seconds else 0
        return max(1, base_seconds + jitter)

    def _compute_speed_mib(self) -> float:
        """Calculates the speed to report in MiB/s, including variance."""
        base_speed = float(self.settings.get("speed", 7.5))

        # Clamp base speed to safe bounds, even if metasettings defines it
        base_speed = max(1.0, min(1000.0, base_speed))

        if not self.settings.get("speed_variance_enabled"):
            return base_speed

        variance_percent = float(self.settings.get("speed_variance_percent", 0.0))
        # Clamp variance percent to its allowed range for safety
        variance_percent = max(0.0, min(100.0, variance_percent))

        if variance_percent <= 0.0:
            return base_speed

        # Apply random percentage factor
        factor = 1.0 + random.uniform(-variance_percent, variance_percent) / 100.0
        speed = base_speed * factor

        # Re-clamp final speed to ensure it stays within global bounds
        return max(1.0, min(1000.0, speed))

    # ---------------------------
    # Core sending logic
    # ---------------------------

    def _send_upload_speed(self, state: str, log: bool) -> float:
        """
        Calculates and sends the current (potentially varied) upload speed to the server.
        Returns the speed sent in MiB/s.
        """
        # _compute_speed_mib is guaranteed to return a float in [1.0, 1000.0]
        speed_mib = self._compute_speed_mib()

        speed_bytes = int(speed_mib * (2 ** 20)) # Convert MiB/s to Bytes/s
        self.core.send_message_to_server(SendUploadSpeed(speed_bytes))

        if log:
            self.log(f"[{state}] Sent {speed_mib:.2f} MiB/s to server")

        return speed_mib

    # ---------------------------
    # Periodic worker
    # ---------------------------

    def _periodic_worker(self):
        """Callback for the periodic speed reporting task."""
        self._send_upload_speed(
            "PERIODIC",
            log=self.settings.get("log_interval_reports", True)
        )

        # Reschedule for the next run if periodic sending is still enabled
        if self.settings.get("send_periodic"):
            delay = self._compute_periodic_delay_seconds()
            token = events.schedule(delay=delay, callback=self._periodic_worker)
            self._event_tokens["PERIODIC_TASK"] = token
        else:
            # If periodic sending was disabled mid-cycle, clean up the token
            self._event_tokens.pop("PERIODIC_TASK", None)
            self.log("Periodic speed reporting stopped as setting was disabled.")


    # ---------------------------
    # Command handlers
    # ---------------------------

    def cmd_send_upload_speed(self, _args=None, **_kwargs):
        """Force sends an upload speed update now."""
        # Always log manual command sends
        self._send_upload_speed("COMMAND", log=True)

    def cmd_check_server_speed(self, _args=None, **_kwargs):
        """Requests and logs the server's reported user statistics."""
        my_username = self.config.sections["server"].get("login")
        if not my_username:
            self.log("Error: Unable to determine your username. Please ensure you are logged in.")
            return

        self._pending_stats_request = True
        self.core.send_message_to_server(GetUserStats(my_username))
        self.log("Requesting server-reported stats...")

    # ---------------------------
    # Notification / Event handlers
    # ---------------------------

    def user_stats_notification(self, user: str, stats: dict):
        """Handles the response to a GetUserStats message."""
        if not self._pending_stats_request:
            return # Ignore unsolicited stats or stats not requested by this plugin

        self._pending_stats_request = False

        if not stats or "avgspeed" not in stats:
            self.log("Server returned no usable stats (e.g., no 'avgspeed' or empty data).")
            return

        speed_mib = stats["avgspeed"] / (2 ** 20)
        files = stats.get("files", 0)
        dirs = stats.get("dirs", 0)

        self.log(f"Server-reported stats for {user}: {speed_mib:.2f} MiB/s ({files:,} files / {dirs:,} dirs)")

    def server_connect_notification(self):
        """Handles server connection events."""
        if not self.settings.get("send_on_conn"):
            return

        # Delay slightly to allow the session to fully establish and avoid race conditions
        task_id = uuid.uuid4()
        token = events.schedule(
            delay=10, # Delay for 10 seconds
            callback=self._run_scheduled_send,
            callback_args=("CONNECT", task_id, True), # State, unique ID, log flag
        )
        self._event_tokens[task_id] = token
        self.log("Scheduled speed report on connect.")

    def upload_finished_notification(self, user: str, virtual_path: str, real_path: str):
        """Handles notifications for completed uploads."""
        if not self.settings.get("send_on_ulf"):
            return

        self._upload_count += 1
        nth_upload = int(self.settings.get("send_every_nth_upload", 1))
        nth_upload = max(1, min(30, nth_upload)) # Clamp to valid range

        if self._upload_count < nth_upload:
            return # Not the Nth upload yet

        # Send speed report and capture the actual speed sent
        actual_speed_mib = self._send_upload_speed("UPLOAD", log=False)

        if self.settings.get("log_upload_reports"):
            ordinal = self.get_ordinal(nth_upload)
            base_speed_setting = float(self.settings.get("speed", 7.5))

            self.log(
                f"[UPLOAD] Sent {actual_speed_mib:.2f} MiB/s on {ordinal} upload "
                f"(base setting: {base_speed_setting:.2f} MiB/s)"
            )

        self._upload_count = 0 # Reset counter after sending

    def _run_scheduled_send(self, state: str, task_id: uuid.UUID, log: bool):
        """Generic callback for one-off scheduled speed sends."""
        # Remove the token as this is a one-shot task
        self._event_tokens.pop(task_id, None)
        self._send_upload_speed(state, log=log)