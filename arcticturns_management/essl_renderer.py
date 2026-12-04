import hmac
import json
from datetime import datetime, timedelta, timezone
from email.utils import formatdate

import frappe
from frappe.website.page_renderers.base_renderer import BaseRenderer
from werkzeug.wrappers import Response


# ---------------------------------------------------------------------------
# SETTINGS
# ---------------------------------------------------------------------------

SETTINGS = {
    "essl_allowed_serials": ["RAG8262800862"],

    # Office public IP
    "essl_allowed_ips": ["27.5.94.88", "60.243.34.42"],

    # Live Frappe Cloud host
    "essl_allowed_hosts": ["arctic.m.frappe.cloud"],

    # API authentication is OFF
    "essl_api_key": "",
    "essl_api_secret": "",
    "essl_require_api_auth": False,

    # Preserve old working IN / OUT logic
    "essl_use_device_status": False,

    # Diagnostics
    "essl_debug": True,
    "essl_debug_error_log": True,
}

LOGGER_NAME = "essl_adms"

IN_STATUS = {"0", "4"}
OUT_STATUS = {"1", "5"}

# Preserve old local Date Header correction
DATE_HEADER_SHIFT_MINUTES = 30


# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

def _cfg(key, default=None):
    value = frappe.conf.get(key)

    if value is None:
        value = SETTINGS.get(key, default)

    return value


def _log():
    return frappe.logger(LOGGER_NAME)


def _conf_set(key, upper=False):
    value = _cfg(key) or []

    if isinstance(value, str):
        value = value.split(",")

    result = {
        str(v).strip()
        for v in value
        if str(v).strip()
    }

    if upper:
        return {v.upper() for v in result}

    return {v.lower() for v in result}


# ---------------------------------------------------------------------------
# DEVICE SECURITY
# ---------------------------------------------------------------------------

def _client_ip(request):
    forwarded = request.headers.get("X-Forwarded-For", "")

    if forwarded:
        return forwarded.split(",")[0].strip()

    return (
        request.headers.get("X-Real-IP")
        or request.remote_addr
        or ""
    )


def _api_auth_ok(request):
    key = str(_cfg("essl_api_key") or "")
    secret = str(_cfg("essl_api_secret") or "")

    header = request.headers.get("Authorization", "")

    if not key or not secret:
        return False

    if not header.lower().startswith("token "):
        return False

    sent = header[6:].strip()
    expected = f"{key}:{secret}"

    return hmac.compare_digest(sent, expected)


def check_access(request, serial_number):

    serials = _conf_set(
        "essl_allowed_serials",
        upper=True,
    )

    if not serial_number:
        return "Missing serial number"

    if serial_number.upper() not in serials:
        return f"Unknown serial number: {serial_number}"

    ips = _conf_set("essl_allowed_ips")

    if ips and _client_ip(request).lower() not in ips:
        return f"IP not allowed: {_client_ip(request)}"

    hosts = _conf_set("essl_allowed_hosts")

    request_host = (request.host or "").split(":")[0].lower()

    if hosts and request_host not in hosts:
        return f"Host not allowed: {request.host}"

    if _cfg("essl_require_api_auth") and not _api_auth_ok(request):
        return "Invalid API authentication"

    return None


# ---------------------------------------------------------------------------
# IN / OUT LOGIC
# ---------------------------------------------------------------------------

def get_log_type(employee, punch_time, status):

    if _cfg("essl_use_device_status"):

        if status in OUT_STATUS:
            return "OUT"

        if status in IN_STATUS:
            return "IN"

    day_start = punch_time.replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )

    last = frappe.get_all(
        "Employee Checkin",
        filters=[
            ["employee", "=", employee],
            ["time", ">=", day_start],
            ["time", "<", punch_time],
        ],
        fields=["log_type"],
        order_by="time desc",
        limit=1,
    )

    if last and last[0].log_type == "IN":
        return "OUT"

    return "IN"


# ---------------------------------------------------------------------------
# ATTLOG PARSING
# ---------------------------------------------------------------------------

def parse_attlog(body_data):

    rows = []

    for line in body_data.splitlines():

        line = line.strip()

        if not line:
            continue

        fields = line.split()

        if len(fields) < 3:
            _log().warning(
                f"Invalid ATTLOG row: {line[:200]}"
            )
            continue

        try:
            user_id = fields[0]

            punch_time = datetime.strptime(
                fields[1] + " " + fields[2],
                "%Y-%m-%d %H:%M:%S",
            )

            status = fields[3] if len(fields) > 3 else ""

            rows.append(
                (punch_time, user_id, status)
            )

        except (ValueError, IndexError):

            _log().warning(
                f"Invalid attendance row: {line[:200]}"
            )

    # Process oldest punch first
    rows.sort(key=lambda row: row[0])

    return rows


# ---------------------------------------------------------------------------
# SAVE ATTENDANCE
# ---------------------------------------------------------------------------

def save_attlog(rows, serial_number):

    saved_count = 0
    duplicate_count = 0
    unmapped_count = 0
    failed_count = 0

    employee_cache = {}

    for punch_time, user_id, status in rows:

        try:

            # Employee mapping
            if user_id not in employee_cache:

                employee_cache[user_id] = frappe.db.get_value(
                    "Employee",
                    {
                        "attendance_device_id": user_id,
                        "status": "Active",
                    },
                    "name",
                )

            employee = employee_cache[user_id]

            if not employee:

                unmapped_count += 1

                _log().warning(
                    f"No active employee mapping for "
                    f"device user ID: {user_id}"
                )

                continue

            # Duplicate check
            duplicate = frappe.db.exists(
                "Employee Checkin",
                {
                    "employee": employee,
                    "device_punch_time": punch_time,
                },
            )

            if duplicate:
                duplicate_count += 1
                continue

            # Determine IN / OUT
            log_type = get_log_type(
                employee,
                punch_time,
                status,
            )

            # Create Employee Checkin
            checkin = frappe.get_doc(
                {
                    "doctype": "Employee Checkin",
                    "employee": employee,
                    "time": punch_time,
                    "device_punch_time": punch_time,
                    "device_id": user_id,
                    "log_type": log_type,
                }
            )

            checkin.insert(ignore_permissions=True)

            # Commit successfully saved punch
            frappe.db.commit()
            saved_count += 1

            # Realtime notification should not affect saved count
            try:
                frappe.publish_realtime(
                    "list_update",
                    {
                        "doctype": "Employee Checkin",
                        "name": checkin.name,
                    },
                    doctype="Employee Checkin",
                )
            except Exception:
                _log().warning(
                    f"Realtime notification failed for {checkin.name}"
                )

        except Exception:

            frappe.db.rollback()
            failed_count += 1

            frappe.log_error(
                frappe.get_traceback(),
                "eSSL Employee Checkin Import Failed",
            )

    result = {
        "received": len(rows),
        "saved": saved_count,
        "duplicates": duplicate_count,
        "unmapped": unmapped_count,
        "failed": failed_count,
    }

    _log().info(
        f"eSSL ATTLOG result SN={serial_number}: {result}"
    )

    return result


# ---------------------------------------------------------------------------
# ESSL ADMS RENDERER
# ---------------------------------------------------------------------------

class ESSLADMSRenderer(BaseRenderer):

    def can_render(self):

        return (self.path or "").lower() in (
            "iclock/cdata.aspx",
            "iclock/getrequest.aspx",
        )

    def render(self):

        request = frappe.local.request

        path = request.path.rstrip("/").lower()

        serial_number = (
            request.args.get("SN") or ""
        ).strip()

        # 1. SECURITY CHECK

        reason = check_access(
            request,
            serial_number,
        )

        if reason:

            _log().warning(
                f"Rejected eSSL request: "
                f"SN={serial_number}, "
                f"IP={_client_ip(request)}, "
                f"Reason={reason}"
            )

            if _cfg("essl_debug_error_log"):

                frappe.log_error(
                    title="eSSL Diagnostic - Request Rejected",
                    message=(
                        f"Method: {request.method}\n"
                        f"Path: {path}\n"
                        f"Serial: {serial_number}\n"
                        f"Source IP: {_client_ip(request)}\n"
                        f"Reason: {reason}"
                    ),
                )

            return Response(
                "Forbidden",
                status=403,
                content_type="text/plain",
            )

        # 2. READ REQUEST BODY

        body_data = request.get_data(as_text=True)

        # 3. DEVICE REQUEST DIAGNOSTICS

        request_info = {
            "method": request.method,
            "path": path,
            "serial": serial_number,
            "source_ip": _client_ip(request),
            "query": request.args.to_dict(),
            "body_length": len(body_data),
            "table": (request.args.get("table") or "").upper(),
        }

        if _cfg("essl_debug"):
            _log().info(
                json.dumps(request_info, ensure_ascii=False)
            )

        # Log the device's GET OPTION handshake in Error Log.
        # This is intentionally limited to options=all to avoid noisy logs.
        if (
            _cfg("essl_debug_error_log")
            and request.method == "GET"
            and path.endswith("cdata.aspx")
            and request.args.get("options") == "all"
        ):
            frappe.log_error(
                title="eSSL Diagnostic - GET OPTION",
                message=(
                    f"Method: {request.method}\n"
                    f"Path: {path}\n"
                    f"Serial: {serial_number}\n"
                    f"Source IP: {_client_ip(request)}\n"
                    f"Host: {request.host}\n"
                    f"Query: {request.args.to_dict()}\n"
                    "Response: HTTP 200 / X-ESSL-Renderer active"
                ),
            )

        # Log every POST to cdata.aspx, even if the table is not ATTLOG.
        # This helps identify whether the device is posting another table.
        if (
            _cfg("essl_debug_error_log")
            and request.method == "POST"
            and path.endswith("cdata.aspx")
            and (request.args.get("table") or "").upper() != "ATTLOG"
        ):
            frappe.log_error(
                title="eSSL Diagnostic - Other POST",
                message=(
                    f"Method: {request.method}\n"
                    f"Path: {path}\n"
                    f"Serial: {serial_number}\n"
                    f"Source IP: {_client_ip(request)}\n"
                    f"Host: {request.host}\n"
                    f"Table: {request.args.get('table') or '(missing)'}\n"
                    f"Body length: {len(body_data)}"
                ),
            )

        # 4. ATTLOG UPLOAD

        if (
            request.method == "POST"
            and path.endswith("cdata.aspx")
            and (request.args.get("table") or "").upper() == "ATTLOG"
        ):

            rows = parse_attlog(body_data)

            result = save_attlog(
                rows,
                serial_number,
            )

            device_ids = sorted({
                row[1] for row in rows
            })

            _log().info(
                f"eSSL ATTLOG received: "
                f"SN={serial_number}, result={result}"
            )

            if _cfg("essl_debug_error_log"):

                frappe.log_error(
                    title="eSSL Diagnostic - ATTLOG POST",
                    message=(
                        f"Method: {request.method}\n"
                        f"Path: {path}\n"
                        f"Serial: {serial_number}\n"
                        f"Source IP: {_client_ip(request)}\n"
                        f"Body length: {len(body_data)}\n"
                        f"Parsed records: {result['received']}\n"
                        f"Device IDs: {device_ids}\n"
                        f"Saved records: {result['saved']}\n"
                        f"Duplicates: {result['duplicates']}\n"
                        f"Unmapped: {result['unmapped']}\n"
                        f"Failed: {result['failed']}"
                    ),
                )

        # 5. DEVICE OPTION HANDSHAKE

        if (
            request.method == "GET"
            and path.endswith("cdata.aspx")
            and request.args.get("options") == "all"
        ):

            response_body = (
                f"GET OPTION FROM: {serial_number}\n"
                "ErrorDelay=60\n"
                "Delay=30\n"
                "TransTimes=00:00;14:05\n"
                "TransInterval=1\n"
                "TransFlag=AttLog\tOpLog\tEnrollUser\tChgUser\tEnrollFACE\tChgFACE\n"
                "Realtime=1\n"
                "Encrypt=None\n"
                "TimeZone=5\n"
                "Timeout=60\n"
                "SyncTime=0\n"
                "ServerVer=1.0\n"
                "ATTLOGStamp=0\n"
                "OPERLOGStamp=0\n"
                "OK\n"
            )

        else:

            response_body = "OK"

        # 6. PRESERVE OLD +30 MINUTES DATE HEADER CORRECTION

        shifted = (
            datetime.now(timezone.utc)
            + timedelta(
                minutes=DATE_HEADER_SHIFT_MINUTES
            )
        )

        return Response(
            response_body,
            status=200,
            content_type="text/plain",
            headers={
                "X-ESSL-Renderer": "active",
                "Date": formatdate(
                    shifted.timestamp(),
                    usegmt=True,
                ),
            },
        )
