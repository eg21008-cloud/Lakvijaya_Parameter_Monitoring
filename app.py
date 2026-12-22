from datetime import datetime, timedelta, timezone
import csv
from functools import wraps
import io
import json
import os
from threading import Condition, Lock
import time
from urllib.parse import quote_plus, urlparse

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter




from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    stream_with_context,
    url_for,
)
from flask_login import (
    LoginManager,
    current_user,
    login_required,
    login_user,
    logout_user,
)
import qrcode

from models import db
from storage import SQLStore

load_dotenv()

_live_condition = Condition()
_live_version = 1

ROLE_LABELS = {
    "admin": "Admin",
    "engineer": "Engineer",
    "electrical_technician": "Electrical Maintenance Technician",
    "cm_technician": "Condition Monitoring Technician",
    "technician": "Technician",
}
ALL_ROLES = ("admin", "engineer", "electrical_technician", "cm_technician")
TECHNICIAN_ROLES = ("electrical_technician", "cm_technician", "technician")
PRIVILEGED_ROLES = ("admin", "engineer")

EMPLOYEE_SECTIONS = ("Condition Monitoring", "Electrical Maintenance")
CM_ACTIVITIES = (
    "Daily Inspection",
    "Weekly Inspection",
    "Monthly Inspection",
    "Annual Inspection",
    "Special Inspection",
)
ELECTRICAL_ACTIVITIES = (
    "Daily Maintenance",
    "Weekly Maintenance",
    "Monthly Maintenance",
    "Yearly Maintenance",
    "Special Maintenance",
)
TIME_RANGES = {
    "1d": ("1 Day", timedelta(days=1)),
    "1w": ("1 Week", timedelta(days=7)),
    "1m": ("1 Month", timedelta(days=30)),
    "3m": ("3 Months", timedelta(days=90)),
    "6m": ("6 Months", timedelta(days=180)),
    "1y": ("1 Year", timedelta(days=365)),
}


def _normalize_section(raw: str | None, default: str = "Condition Monitoring") -> str:
    val = (raw or "").strip().lower()
    if val in ("electrical", "electrical maintenance", "electrical_maintenance"):
        return "Electrical Maintenance"
    if val in (
        "condition monitoring",
        "condition_monitoring",
        "cm",
        "mechanical",
        "mechanical maintenance",
        "general",
    ):
        return "Condition Monitoring"
    return default


def _is_electrical_section(raw: str | None) -> bool:
    return (raw or "").strip().lower() in ("electrical", "electrical maintenance", "electrical_maintenance")


def _user_locked_section(user) -> str | None:
    if not user or not getattr(user, "is_authenticated", False):
        return None
    if user.role == "electrical_technician":
        return "Electrical Maintenance"
    if user.role in ("cm_technician", "technician"):
        return "Condition Monitoring"
    return None


def _time_range_cutoff(range_key: str | None) -> tuple[str, datetime]:
    key = (range_key or "1m").strip().lower()
    if key not in TIME_RANGES:
        key = "1m"
    _, delta = TIME_RANGES[key]
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - delta
    return key, cutoff


def notify_live_update() -> None:
    global _live_version
    with _live_condition:
        _live_version += 1
        _live_condition.notify_all()


def _is_safe_next_url(target: str) -> bool:
    if not target:
        return False
    parsed = urlparse(target)
    return not parsed.scheme and not parsed.netloc and target.startswith("/")


def _format_dt(dt: datetime | None) -> str:
    if not dt:
        return ""
    return dt.strftime("%Y-%m-%d %H:%M")


def _parse_optional_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        if current_user.role != "admin":
            flash("Administrator access required for this action.", "danger")
            return redirect(url_for("home"))
        return fn(*args, **kwargs)

    return wrapper


def roles_required(*roles):
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            if current_user.role not in roles:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "You do not have permission for this action."}), 403
                flash("You do not have permission to access that feature.", "danger")
                return redirect(url_for("home"))
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def _parse_optional_datetime(raw: str | None) -> tuple[datetime | None, bool]:
    if raw is None:
        return None, True
    s = str(raw).strip()
    if s == "":
        return None, True
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt), True
        except ValueError:
            continue
    return None, False


def _build_database_uri() -> str:
    explicit_url = (os.getenv("DATABASE_URL") or os.getenv("NEON_DATABASE_URL") or "").strip()
    if explicit_url:
        # Hosted providers (Neon, Render, Supabase) hand out postgres:// URLs;
        # SQLAlchemy needs the psycopg (v3) driver spelled out.
        for prefix in ("postgres://", "postgresql://"):
            if explicit_url.startswith(prefix):
                explicit_url = "postgresql+psycopg://" + explicit_url[len(prefix):]
                break
        return explicit_url
    db_user = os.getenv("DB_USER", "postgres")
    db_password = quote_plus(os.getenv("DB_PASSWORD", ""))
    db_host = os.getenv("DB_HOST", "localhost")
    db_port = os.getenv("DB_PORT", "5432")
    db_name = os.getenv("DB_NAME", "postgres")
    return f"postgresql+psycopg://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}"


def create_app(test_config: dict | None = None) -> Flask:
    if not test_config:
        load_dotenv()
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "lakvijaya-6kv-dev-secret-change-in-prod")
    db_uri = (test_config or {}).get("SQLALCHEMY_DATABASE_URI") or _build_database_uri()
    app.config["SQLALCHEMY_DATABASE_URI"] = db_uri
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    # Free-tier databases (e.g. Neon) drop idle connections or cold-start slowly.
    engine_opts: dict = {"pool_pre_ping": True, "pool_recycle": 280}
    if db_uri.startswith("postgresql"):
        engine_opts["connect_args"] = {"connect_timeout": 10}
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_opts

    if test_config:
        app.config.update(test_config)

    db.init_app(app)
    store = SQLStore(app.config["SQLALCHEMY_DATABASE_URI"])
    app.extensions["store"] = store

    login_manager = LoginManager()
    login_manager.login_view = "login"
    login_manager.login_message = "Please sign in to log or edit maintenance updates."
    login_manager.login_message_category = "warning"
    login_manager.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        if not app._db_ready:
            return None
        return store.get_user_by_id(int(user_id))

    app._db_ready = False
    db_init_lock = Lock()

    def _ensure_db_ready() -> None:
        if app._db_ready:
            return
        with db_init_lock:
            if app._db_ready:
                return
            last_err = None
            for attempt in range(3):
                try:
                    store.init_and_seed()
                    app._db_ready = True
                    return
                except Exception as exc:
                    last_err = exc
                    db.session.rollback()
                    if attempt < 2:
                        time.sleep(1.0)
            raise last_err

    @app.route("/healthz")
    def healthz():
        return jsonify({"status": "ok"}), 200

    @app.before_request
    def ensure_database_initialized():
        if request.endpoint in ("static", "healthz"):
            return None
        if not app._db_ready:
            _ensure_db_ready()
        if request.endpoint != "login" and not current_user.is_authenticated:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required. Please sign in first."}), 401
            return redirect(url_for("login", next=request.full_path.rstrip("?")))

    @app.context_processor
    def inject_role_context():
        is_auth = bool(getattr(current_user, "is_authenticated", False))
        role = current_user.role if is_auth else None
        return {
            "ROLE_LABELS": ROLE_LABELS,
            "EMPLOYEE_SECTIONS": EMPLOYEE_SECTIONS,
            "CM_ACTIVITIES": CM_ACTIVITIES,
            "ELECTRICAL_ACTIVITIES": ELECTRICAL_ACTIVITIES,
            "TIME_RANGES": TIME_RANGES,
            "is_technician": is_auth and role in TECHNICIAN_ROLES,
            "is_privileged": is_auth and role in PRIVILEGED_ROLES,
            "locked_section": _user_locked_section(current_user) if is_auth else None,
        }

    def _external_equipment_url(equipment) -> str:
        base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
        path = url_for("scan_equipment", tag_no=equipment.tag_no)
        if base_url:
            return f"{base_url}{path}"
        return url_for("scan_equipment", tag_no=equipment.tag_no, _external=True)

    def _build_point_meta(log) -> dict:
        section_label = _normalize_section(getattr(log, "maintenance_type", None))
        is_elec = _is_electrical_section(getattr(log, "maintenance_type", None))
        return {
            "id": log.id,
            "equipment_id": log.equipment_id,
            "equipment_name": log.equipment.name if log.equipment else "",
            "tag_no": log.equipment.tag_no if log.equipment else "",
            "unit_no": log.equipment.unit_no if log.equipment else None,
            "logged_at": _format_dt(log.logged_at),
            "section": section_label,
            "is_electrical": is_elec,
            "work_type": log.work_type,
            "status": log.status,
            "created_by": log.created_by,
            "description": log.description or "",
            "remarks": log.remarks or "",
        }

    def _build_parameter_datasets(parameters, logs_asc) -> list[dict]:
        palette = [
            "#0f4c81",
            "#00897b",
            "#e65100",
            "#6a1b9a",
            "#c62828",
            "#2e7d32",
            "#0277bd",
            "#ad1457",
            "#558b2f",
            "#4e342e",
        ]
        series = {p.id: [] for p in parameters}
        for log in logs_asc:
            by_param = {r.parameter_id: r.value for r in log.readings}
            for p in parameters:
                series[p.id].append(by_param.get(p.id))

        datasets = []
        for idx, p in enumerate(parameters):
            color = palette[idx % len(palette)]
            label = f"{p.param_name} ({p.unit})" if p.unit else p.param_name
            datasets.append(
                {
                    "parameter_id": p.id,
                    "param_name": p.param_name,
                    "unit": p.unit,
                    "label": label,
                    "data": series[p.id],
                    "borderColor": color,
                    "backgroundColor": color + "22",
                    "min_limit": p.min_limit,
                    "max_limit": p.max_limit,
                    "tension": 0.25,
                    "spanGaps": True,
                }
            )
        return datasets

    def _serialize_log(log, parameters) -> dict:
        readings_by_param = {r.parameter_id: r.value for r in log.readings}
        ordered_readings = []
        for param in parameters:
            val = readings_by_param.get(param.id)
            out_of_range = False
            if val is not None:
                if param.min_limit is not None and val < param.min_limit:
                    out_of_range = True
                if param.max_limit is not None and val > param.max_limit:
                    out_of_range = True
            ordered_readings.append(
                {
                    "parameter_id": param.id,
                    "param_name": param.param_name,
                    "unit": param.unit,
                    "value": val,
                    "out_of_range": out_of_range,
                }
            )
        raw_mtype = getattr(log, "maintenance_type", "Condition Monitoring")
        return {
            "id": log.id,
            "equipment_id": log.equipment_id,
            "maintenance_type": _normalize_section(raw_mtype),
            "is_electrical": _is_electrical_section(raw_mtype),
            "work_type": log.work_type,
            "description": log.description or "",
            "remarks": log.remarks or "",
            "status": log.status,
            "created_by": log.created_by,
            "logged_at": _format_dt(log.logged_at),
            "updated_by": log.updated_by,
            "updated_at": _format_dt(log.updated_at),
            "edit_count": len(log.edits),
            "readings": ordered_readings,
            "edit_url": url_for("edit_log", log_id=log.id),
        }

    def _build_equipment_chart_payload(equipment, time_range: str | None = "1m") -> dict:
        parameters = list(equipment.group.parameters)
        range_key, cutoff = _time_range_cutoff(time_range)
        logs_asc = store.list_logs(
            equipment_id=equipment.id, since=cutoff, limit=1000, asc=True
        )
        logs_desc = store.list_logs(equipment_id=equipment.id, limit=50)

        labels = [_format_dt(log.logged_at) for log in logs_asc]
        point_meta = [_build_point_meta(log) for log in logs_asc]
        electrical_indices = [idx for idx, meta in enumerate(point_meta) if meta["is_electrical"]]
        work_notes = [
            f"[{m['section']}] {m['work_type']}" + (f": {m['description'][:60]}" if m["description"] else "")
            for m in point_meta
        ]
        datasets = _build_parameter_datasets(parameters, logs_asc)

        return {
            "equipment_id": equipment.id,
            "tag_no": equipment.tag_no,
            "range": range_key,
            "labels": labels,
            "work_notes": work_notes,
            "point_meta": point_meta,
            "electrical_indices": electrical_indices,
            "datasets": datasets,
            "logs": [_serialize_log(l, parameters) for l in logs_desc],
        }

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("home"))

        next_url = request.args.get("next") or request.form.get("next") or ""
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            user = store.get_user_by_username(username)
            if user and user.check_password(password):
                if not user.is_active:
                    flash("Your account is deactivated. Contact an administrator.", "danger")
                    return render_template("login.html", next_url=next_url)
                login_user(user, remember=True)
                role_label = ROLE_LABELS.get(user.role, user.role)
                flash(f"Signed in as {user.full_name} ({role_label}).", "success")
                if _is_safe_next_url(next_url):
                    return redirect(next_url)
                if user.role == "admin":
                    return redirect(url_for("admin_panel"))
                return redirect(url_for("home"))
            flash("Invalid username or password.", "danger")

        return render_template("login.html", next_url=next_url)

    @app.route("/register", methods=["GET", "POST"])
    @admin_required
    def register():
        return redirect(url_for("admin_panel") + "#users")

    @app.route("/profile", methods=["GET", "POST"])
    @login_required
    def profile():
        if request.method == "POST":
            full_name = request.form.get("full_name", "").strip()
            new_password = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")

            if new_password:
                if len(new_password) < 6:
                    flash("New password must be at least 6 characters.", "danger")
                    return render_template("profile.html")
                if new_password != confirm:
                    flash("Passwords do not match.", "danger")
                    return render_template("profile.html")

            store.update_user(
                current_user.id,
                full_name=full_name or current_user.full_name,
                new_password=new_password or None,
            )
            flash("Profile updated successfully.", "success")
            return redirect(url_for("profile"))

        return render_template("profile.html")

    @app.route("/logout")
    @login_required
    def logout():
        logout_user()
        flash("You have been signed out.", "info")
        return redirect(url_for("login"))

    @app.route("/")
    def home():
        step_param = (request.args.get("step") or "").strip().lower()
        selected_unit = request.args.get("unit", type=int)
        if selected_unit not in (1, 2, 3):
            selected_unit = None

        selected_group_id = request.args.get("group_id", type=int)
        catalog = store._load_catalog()
        groups = catalog["groups_list"]
        selected_group = catalog["groups_by_id"].get(selected_group_id) if selected_group_id else None

        # Flow:
        # 1: Dashboard (left: Condition Monitoring card, right: Live Parameter Trend)
        # 2: Select Unit (1, 2, 3)
        # 3: Select Equipment Type (ID Fan, FD Fan, PA Fan, etc.)
        # 4: Select Model A / B
        if selected_group and selected_unit:
            flow_step = 4
        elif selected_unit:
            flow_step = 3
        elif step_param == "units" or selected_group:
            flow_step = 2
        else:
            flow_step = 1

        cm_latest_log = None
        unit_cards = []
        group_cards = []
        model_cards = []

        if flow_step == 1:
            latest_list = store.list_logs(limit=1, catalog=catalog)
            cm_latest_log = latest_list[0] if latest_list else None
        else:
            latest_by_eq = store.get_latest_logs_by_equipment(catalog=catalog)
            if flow_step == 2:
                for u in (1, 2, 3):
                    u_eqs = [e for e in catalog["eq_by_id"].values() if e.unit_no == u]
                    u_logs = [latest_by_eq[e.id] for e in u_eqs if e.id in latest_by_eq]
                    u_latest = max(u_logs, key=lambda l: l.logged_at) if u_logs else None
                    unit_cards.append(
                        {
                            "unit_no": u,
                            "equipment_count": len(u_eqs),
                            "latest_log": u_latest,
                        }
                    )
            elif flow_step == 3:
                for g in groups:
                    eqs = [e for e in g.equipments if e.unit_no == selected_unit]
                    g_logs = [latest_by_eq[e.id] for e in eqs if e.id in latest_by_eq]
                    latest_log = max(g_logs, key=lambda l: l.logged_at) if g_logs else None
                    group_cards.append({"group": g, "equipments": eqs, "latest_log": latest_log})
            else:
                unit_eqs = [e for e in selected_group.equipments if e.unit_no == selected_unit]
                for eq in unit_eqs:
                    latest_log = latest_by_eq.get(eq.id)
                    model_label = (
                        "A" if eq.name.strip().endswith(" A") else ("B" if eq.name.strip().endswith(" B") else eq.tag_no)
                    )
                    model_cards.append({"equipment": eq, "model_label": model_label, "latest_log": latest_log})

        recent_logs = store.list_logs(
            unit_no=selected_unit,
            group_id=selected_group.id if selected_group else None,
            limit=10,
            catalog=catalog,
        )
        total_equipments, total_logs = store.counts()
        storage_usage = (
            store.get_storage_usage()
            if (flow_step == 1 and current_user.role in PRIVILEGED_ROLES)
            else None
        )
        now_utc = datetime.now(timezone.utc).date()
        default_start_date = (now_utc - timedelta(days=30)).strftime("%Y-%m-%d")
        default_end_date = now_utc.strftime("%Y-%m-%d")

        return render_template(
            "dashboard.html",
            flow_step=flow_step,
            selected_unit=selected_unit,
            selected_group=selected_group,
            cm_latest_log=cm_latest_log,
            unit_cards=unit_cards,
            group_cards=group_cards,
            model_cards=model_cards,
            groups=groups,
            all_equipments=list(catalog["eq_by_id"].values()),
            recent_logs=recent_logs,
            total_equipments=total_equipments,
            total_logs=total_logs,
            storage_usage=storage_usage,
            backend_name=store.backend_name,
            default_start_date=default_start_date,
            default_end_date=default_end_date,
        )

    @app.route("/group/<int:group_id>")
    def group_detail(group_id: int):
        group = store.get_group(group_id)
        if not group:
            abort(404)
        selected_unit = request.args.get("unit", type=int)
        if selected_unit not in (1, 2, 3):
            selected_unit = None
        equipments = group.equipments
        if selected_unit in (1, 2, 3):
            equipments = [e for e in equipments if e.unit_no == selected_unit]
        parameters = group.parameters

        latest_by_eq = store.get_latest_logs_by_equipment()
        return render_template(
            "group_detail.html",
            group=group,
            equipments=equipments,
            parameters=parameters,
            latest_by_eq=latest_by_eq,
            selected_unit=selected_unit,
        )

    @app.route("/scan/<tag_no>")
    def scan_equipment(tag_no: str):
        equipment = store.get_equipment_by_tag(tag_no)
        if not equipment:
            abort(404)
        return redirect(url_for("equipment_detail", equipment_id=equipment.id))

    @app.route("/equipment/<int:equipment_id>")
    def equipment_detail(equipment_id: int):
        equipment = store.get_equipment(equipment_id)
        if not equipment:
            abort(404)
        locked_sec = _user_locked_section(current_user)
        default_section = locked_sec or _normalize_section(
            request.args.get("section"), default="Condition Monitoring"
        )
        parameters = equipment.group.parameters
        logs = store.list_logs(equipment_id=equipment.id, limit=50)
        qr_target_url = _external_equipment_url(equipment)
        return render_template(
            "equipment_detail.html",
            equipment=equipment,
            parameters=parameters,
            logs=logs,
            qr_target_url=qr_target_url,
            default_section=default_section,
            locked_section=locked_sec,
        )

    @app.route("/equipment/<int:equipment_id>/qr.png")
    def equipment_qr_png(equipment_id: int):
        equipment = store.get_equipment(equipment_id)
        if not equipment:
            abort(404)
        target_url = _external_equipment_url(equipment)
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(target_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#12345a", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return Response(buf.getvalue(), mimetype="image/png")

    @app.route("/qr-labels")
    @roles_required("engineer", "admin")
    def qr_labels():
        selected_unit = request.args.get("unit", type=int)
        selected_group = request.args.get("group_id", type=int)
        equipments = store.list_equipments(unit_no=selected_unit, group_id=selected_group)
        groups = store.list_groups()
        items = [{"equipment": eq, "scan_url": _external_equipment_url(eq)} for eq in equipments]
        host_is_local = request.host.startswith("127.0.0.1") or request.host.startswith("localhost")
        return render_template(
            "qr_labels.html",
            items=items,
            groups=groups,
            selected_unit=selected_unit,
            selected_group=selected_group,
            host_is_local=host_is_local,
        )

    @app.route("/api/equipment/<int:equipment_id>/chart-data")
    def api_equipment_chart_data(equipment_id: int):
        equipment = store.get_equipment(equipment_id)
        if not equipment:
            return jsonify({"error": "Equipment not found"}), 404
        time_range = request.args.get("range", "1m")
        return jsonify(_build_equipment_chart_payload(equipment, time_range=time_range))

    @app.route("/api/equipment/<int:equipment_id>/logs", methods=["POST"])
    def api_create_log(equipment_id: int):
        if not current_user.is_authenticated:
            return jsonify({"error": "Authentication required. Please sign in first."}), 401

        equipment = store.get_equipment(equipment_id)
        if not equipment:
            return jsonify({"error": "Equipment not found"}), 404

        data = request.get_json(silent=True)
        if data is None:
            data = request.form.to_dict()

        locked_sec = _user_locked_section(current_user)
        if locked_sec:
            maintenance_type = locked_sec
        else:
            maintenance_type = _normalize_section(
                data.get("maintenance_type") or data.get("employee_section"),
                default="Condition Monitoring",
            )

        default_work = "Daily Maintenance" if maintenance_type == "Electrical Maintenance" else "Daily Inspection"
        work_type = (data.get("work_type") or default_work).strip()
        description = (data.get("description") or "").strip()
        remarks = (data.get("remarks") or "").strip()
        status = (data.get("status") or "Completed").strip()
        time_range = data.get("range") or request.args.get("range", "1m")

        custom_logged_at = None
        if current_user.role in PRIVILEGED_ROLES:
            custom_logged_at, dt_ok = _parse_optional_datetime(data.get("logged_at"))
            if not dt_ok:
                return jsonify({"error": "Invalid Date & Time format. Please select a valid date and time."}), 400

        parameters = equipment.group.parameters
        raw_values = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}

        parsed_readings: list[tuple[int, float]] = []
        for param in parameters:
            raw_val = raw_values.get(str(param.id))
            if raw_val is None:
                raw_val = data.get(f"param_{param.id}")
            if raw_val is None or str(raw_val).strip() == "":
                continue
            try:
                num_val = float(raw_val)
            except (TypeError, ValueError):
                return jsonify({"error": f"Invalid number for {param.param_name}."}), 400
            parsed_readings.append((param.id, num_val))

        log = store.create_log(
            equipment_id=equipment.id,
            work_type=work_type,
            maintenance_type=maintenance_type,
            description=description,
            remarks=remarks,
            status=status,
            created_by=current_user.full_name,
            param_values=parsed_readings,
            logged_at=custom_logged_at,
        )
        notify_live_update()

        payload = _build_equipment_chart_payload(equipment, time_range=time_range)
        payload["message"] = (
            f"Saved ({maintenance_type} • {work_type}) with {len(parsed_readings)} parameter reading(s)!"
        )
        payload["created_log_id"] = log.id
        return jsonify(payload), 201

    @app.route("/log/<int:log_id>/edit", methods=["GET", "POST"])
    @roles_required("engineer", "admin")
    def edit_log(log_id: int):
        log = store.get_log(log_id)
        if not log:
            abort(404)
        equipment = log.equipment
        parameters = equipment.group.parameters
        readings_map = {r.parameter_id: r for r in log.readings}

        if request.method == "POST":
            new_maintenance_type = _normalize_section(
                request.form.get("maintenance_type"), default=_normalize_section(log.maintenance_type)
            )
            new_work_type = request.form.get("work_type", log.work_type).strip()
            new_description = request.form.get("description", "").strip()
            new_remarks = request.form.get("remarks", "").strip()
            new_status = request.form.get("status", log.status).strip()
            edit_note = request.form.get("edit_note", "").strip()
            new_logged_at, dt_ok = _parse_optional_datetime(request.form.get("logged_at"))
            if not dt_ok:
                flash("Invalid Date & Time format.", "danger")
                return render_template(
                    "edit_log.html",
                    log=log,
                    equipment=equipment,
                    parameters=parameters,
                    readings_map=readings_map,
                )

            param_values: list[tuple[int, float | None]] = []
            for param in parameters:
                raw_val = request.form.get(f"param_{param.id}", "").strip()
                if raw_val == "":
                    param_values.append((param.id, None))
                    continue
                try:
                    new_val = float(raw_val)
                except ValueError:
                    flash(f"Invalid number for {param.param_name}.", "danger")
                    return render_template(
                        "edit_log.html",
                        log=log,
                        equipment=equipment,
                        parameters=parameters,
                        readings_map=readings_map,
                    )
                param_values.append((param.id, new_val))

            changed = store.update_log(
                log_id=log.id,
                work_type=new_work_type,
                maintenance_type=new_maintenance_type,
                description=new_description,
                remarks=new_remarks,
                status=new_status,
                param_values=param_values,
                edited_by=current_user.full_name,
                edit_note=edit_note,
                logged_at=new_logged_at,
            )
            if changed:
                notify_live_update()
                flash("Maintenance log updated and edit history recorded.", "success")
            else:
                flash("No changes detected.", "info")

            return redirect(url_for("equipment_detail", equipment_id=equipment.id))

        return render_template(
            "edit_log.html",
            log=log,
            equipment=equipment,
            parameters=parameters,
            readings_map=readings_map,
        )

    @app.route("/api/dashboard/live")
    def api_dashboard_live():
        unit_no = request.args.get("unit", type=int)
        group_id = request.args.get("group_id", type=int)
        equipment_id = request.args.get("equipment_id", type=int)
        range_key, cutoff = _time_range_cutoff(request.args.get("range", "1m"))

        catalog = store._load_catalog()
        if equipment_id and equipment_id in catalog["eq_by_id"]:
            eq = catalog["eq_by_id"][equipment_id]
            unit_no = eq.unit_no
            group_id = eq.group_id

        chart_logs = store.list_logs(
            unit_no=unit_no,
            group_id=group_id,
            equipment_id=equipment_id,
            since=cutoff,
            limit=1000,
            asc=True,
            catalog=catalog,
        )
        recent_logs = store.list_logs(
            unit_no=unit_no,
            group_id=group_id,
            equipment_id=equipment_id,
            limit=15,
            catalog=catalog,
        )

        labels = [_format_dt(l.logged_at) for l in chart_logs]
        point_meta = [_build_point_meta(l) for l in chart_logs]
        electrical_indices = [idx for idx, m in enumerate(point_meta) if m["is_electrical"]]
        work_notes = [
            f"{m['equipment_name']} • [{m['section']}] {m['work_type']}"
            + (f": {m['description'][:60]}" if m["description"] else "")
            for m in point_meta
        ]

        if group_id and group_id in catalog["groups_by_id"]:
            group_params = list(catalog["groups_by_id"][group_id].parameters)
            datasets = _build_parameter_datasets(group_params, chart_logs)
        else:
            max_order = 6
            for l in chart_logs:
                for r in l.readings:
                    if r.parameter and r.parameter.display_order > max_order:
                        max_order = r.parameter.display_order
            palette = [
                "#0f4c81",
                "#00897b",
                "#e65100",
                "#6a1b9a",
                "#c62828",
                "#2e7d32",
                "#0277bd",
                "#ad1457",
                "#558b2f",
                "#4e342e",
            ]
            order_series = {order: [] for order in range(1, max_order + 1)}
            for l in chart_logs:
                by_order = {}
                for r in l.readings:
                    if r.parameter:
                        by_order[r.parameter.display_order] = r.value
                for order in range(1, max_order + 1):
                    order_series[order].append(by_order.get(order))

            datasets = [
                {
                    "parameter_id": order,
                    "param_name": f"Parameter {order}",
                    "unit": "",
                    "label": f"Parameter {order}",
                    "data": order_series[order],
                    "borderColor": palette[(order - 1) % len(palette)],
                    "backgroundColor": palette[(order - 1) % len(palette)] + "22",
                    "min_limit": None,
                    "max_limit": None,
                    "tension": 0.25,
                    "spanGaps": True,
                }
                for order in range(1, max_order + 1)
            ]

        feed = [
            {
                "id": l.id,
                "equipment_id": l.equipment_id,
                "tag_no": l.equipment.tag_no,
                "equipment_name": l.equipment.name,
                "group_name": l.equipment.group.group_name,
                "unit_no": l.equipment.unit_no,
                "maintenance_type": _normalize_section(getattr(l, "maintenance_type", None)),
                "is_electrical": _is_electrical_section(getattr(l, "maintenance_type", None)),
                "work_type": l.work_type,
                "description": l.description or "",
                "status": l.status,
                "created_by": l.created_by,
                "logged_at": _format_dt(l.logged_at),
                "updated_by": l.updated_by,
                "updated_at": _format_dt(l.updated_at),
                "readings": [
                    {
                        "order": r.parameter.display_order if r.parameter else 0,
                        "name": r.parameter.param_name if r.parameter else f"Param {r.parameter_id}",
                        "unit": r.parameter.unit if r.parameter else "",
                        "value": r.value,
                    }
                    for r in sorted(l.readings, key=lambda x: x.parameter.display_order if x.parameter else x.parameter_id)
                ],
                "equipment_url": url_for("equipment_detail", equipment_id=l.equipment_id),
                "edit_url": url_for("edit_log", log_id=l.id),
            }
            for l in recent_logs
        ]

        _, total_logs = store.counts()
        return jsonify(
            {
                "version": _live_version,
                "range": range_key,
                "total_logs": total_logs,
                "labels": labels,
                "work_notes": work_notes,
                "point_meta": point_meta,
                "electrical_indices": electrical_indices,
                "datasets": datasets,
                "feed": feed,
            }
        )

    @app.route("/api/live-version")
    def api_live_version():
        return jsonify({"version": _live_version})

    @app.route("/api/stream")
    def api_stream():
        def event_stream():
            last_seen = _live_version
            yield ": connected\n\n"
            while True:
                with _live_condition:
                    notified = _live_condition.wait(timeout=20)
                    current = _live_version
                if notified or current != last_seen:
                    last_seen = current
                    yield f"data: {json.dumps({'version': last_seen})}\n\n"
                else:
                    yield ": heartbeat\n\n"

        return Response(stream_with_context(event_stream()), mimetype="text/event-stream")

    @app.route("/api/notifications")
    def api_notifications():
        limit = request.args.get("limit", default=20, type=int)
        items = store.list_notifications(limit=min(max(limit or 20, 1), 50))
        return jsonify(
            {
                "version": _live_version,
                "notifications": [
                    {
                        "id": n.id,
                        "equipment_id": n.equipment_id,
                        "log_id": n.log_id,
                        "tag_no": n.tag_no,
                        "equipment_name": n.equipment_name,
                        "unit_no": n.unit_no,
                        "maintenance_type": n.maintenance_type,
                        "title": n.title,
                        "message": n.message,
                        "severity": n.severity,
                        "created_by": n.created_by,
                        "created_at": _format_dt(n.created_at),
                        "equipment_url": url_for(
                            "equipment_detail",
                            equipment_id=n.equipment_id,
                        ),
                    }
                    for n in items
                ],
            }
        )

    @app.route("/settings/parameters", methods=["GET", "POST"])
    @roles_required("engineer", "admin")
    def parameters_settings():
        groups = store.list_groups(include_inactive_params=True)
        if request.method == "POST":

            updates = []
            for g in groups:
                for param in g.parameters:
                    name_key = f"name_{param.id}"
                    if name_key in request.form:
                        updates.append(
                            {
                                "id": param.id,
                                "param_name": request.form.get(name_key, "").strip(),
                                "unit": request.form.get(f"unit_{param.id}", "").strip(),
                                "min_limit": _parse_optional_float(request.form.get(f"min_{param.id}")),
                                "max_limit": _parse_optional_float(request.form.get(f"max_{param.id}")),
                            }
                        )
            store.update_parameters_bulk(updates)
            notify_live_update()
            flash("Parameter names, units, and limits updated successfully.", "success")
            return redirect(url_for("parameters_settings"))

        return render_template("parameters_admin.html", groups=groups)

    @app.route("/equipments/add", methods=["POST"])
    @roles_required("engineer", "admin")
    def add_equipment():

        group_id = request.form.get("group_id", type=int)
        unit_no = request.form.get("unit_no", type=int)
        tag_no = request.form.get("tag_no", "").strip().upper()
        name = request.form.get("name", "").strip()
        location = request.form.get("location", "").strip()
        voltage_kv = request.form.get("voltage_kv", "6kV").strip() or "6kV"

        if not group_id or unit_no not in (1, 2, 3) or not tag_no or not name:
            flash("Please provide Group, Unit (1-3), unique Tag No, and Equipment Name.", "danger")
            return redirect(request.referrer or url_for("home"))

        if store.get_equipment_by_tag(tag_no):
            flash(f"Equipment Tag '{tag_no}' already exists.", "danger")
            return redirect(request.referrer or url_for("home"))

        eq = store.create_equipment(
            group_id=group_id,
            unit_no=unit_no,
            tag_no=tag_no,
            name=name,
            voltage_kv=voltage_kv,
            location=location,
        )
        flash(f"Added {voltage_kv} equipment {eq.tag_no}.", "success")
        return redirect(url_for("equipment_detail", equipment_id=eq.id))

    # ==================== ADMIN PANEL ROUTES ====================

    @app.route("/admin")
    @admin_required
    def admin_panel():
        db_status = store.status_info()
        users = store.list_users()
        groups = store.list_groups(include_inactive_params=True)
        equipments = store.list_equipments()
        return render_template(
            "admin_panel.html",
            db_status=db_status,
            users=users,
            groups=groups,
            equipments=equipments,
        )

    @app.route("/admin/users/create", methods=["POST"])
    @admin_required
    def admin_create_user():
        username = request.form.get("username", "").strip()
        full_name = request.form.get("full_name", "").strip()
        password = request.form.get("password", "")
        role = request.form.get("role", "cm_technician").strip()
        if role not in ALL_ROLES:
            role = "cm_technician"

        if not username or not full_name or len(password) < 6:
            flash("Provide username, full name, and a password (min 6 chars).", "danger")
            return redirect(url_for("admin_panel") + "#users")
        if store.get_user_by_username(username):
            flash(f"Username '{username}' already exists.", "danger")
            return redirect(url_for("admin_panel") + "#users")

        store.create_user(username=username, full_name=full_name, password=password, role=role)
        flash(f"Created user '{username}' with role '{ROLE_LABELS.get(role, role)}'.", "success")
        return redirect(url_for("admin_panel") + "#users")

    @app.route("/admin/users/<int:user_id>/update", methods=["POST"])
    @admin_required
    def admin_update_user(user_id: int):
        role = request.form.get("role", "").strip()
        is_active = request.form.get("is_active") == "1"
        new_password = request.form.get("new_password", "").strip()

        if user_id == current_user.id and not is_active:
            flash("You cannot deactivate your own admin account.", "danger")
            return redirect(url_for("admin_panel") + "#users")

        store.update_user(
            user_id=user_id,
            role=role if role in ALL_ROLES else None,
            is_active=is_active,
            new_password=new_password or None,
        )
        flash("User account updated.", "success")
        return redirect(url_for("admin_panel") + "#users")

    @app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
    @admin_required
    def admin_delete_user(user_id: int):
        if user_id == current_user.id:
            flash("You cannot delete your own account.", "danger")
            return redirect(url_for("admin_panel") + "#users")
        store.delete_user(user_id)
        flash("User account deleted.", "info")
        return redirect(url_for("admin_panel") + "#users")

    @app.route("/admin/groups/create", methods=["POST"])
    @admin_required
    def admin_create_group():
        group_name = request.form.get("group_name", "").strip()
        create_units = request.form.get("create_units") == "1"
        create_params = request.form.get("create_params") == "1"
        if not group_name:
            flash("Component / Equipment Group name is required.", "danger")
            return redirect(url_for("admin_panel") + "#components")
        store.create_group(group_name=group_name, create_units=create_units, create_default_params=create_params)
        flash(f"Added new component group '{group_name}'.", "success")
        return redirect(url_for("admin_panel") + "#components")

    @app.route("/admin/equipments/create", methods=["POST"])
    @admin_required
    def admin_create_equipment():
        group_id = request.form.get("group_id", type=int)
        unit_choice = request.form.get("unit_no", "1").strip()
        tag_no = request.form.get("tag_no", "").strip().upper()
        name = request.form.get("name", "").strip()
        voltage_kv = request.form.get("voltage_kv", "6kV").strip() or "6kV"
        location = request.form.get("location", "").strip()

        if not group_id or not tag_no or not name:
            flash("Group, Tag No, and Equipment Name are required.", "danger")
            return redirect(url_for("admin_panel") + "#components")

        units = [1, 2, 3] if unit_choice == "all" else [int(unit_choice)]
        created_count = 0
        for u in units:
            u_tag = f"U{u}-{tag_no}" if unit_choice == "all" else tag_no
            u_name = f"Unit {u} - {name}" if unit_choice == "all" else name
            if store.get_equipment_by_tag(u_tag):
                flash(f"Skipped '{u_tag}' (tag already exists).", "warning")
                continue
            store.create_equipment(
                group_id=group_id,
                unit_no=u,
                tag_no=u_tag,
                name=u_name,
                voltage_kv=voltage_kv,
                location=location or f"Unit {u} {voltage_kv} Switchgear",
            )
            created_count += 1

        if created_count:
            flash(f"Created {created_count} component(s) successfully.", "success")
        return redirect(url_for("admin_panel") + "#components")

    @app.route("/admin/equipments/<int:equipment_id>/delete", methods=["POST"])
    @admin_required
    def admin_delete_equipment(equipment_id: int):
        store.delete_equipment(equipment_id)
        flash("Equipment component removed.", "info")
        return redirect(url_for("admin_panel") + "#components")

    @app.route("/admin/parameters/create", methods=["POST"])
    @admin_required
    def admin_create_parameter():
        group_id = request.form.get("group_id", type=int)
        param_name = request.form.get("param_name", "").strip()
        unit = request.form.get("unit", "").strip()
        min_limit = _parse_optional_float(request.form.get("min_limit"))
        max_limit = _parse_optional_float(request.form.get("max_limit"))

        if not group_id or not param_name:
            flash("Equipment Group and Parameter Name are required.", "danger")
            return redirect(url_for("admin_panel") + "#parameters")

        store.create_parameter(
            group_id=group_id,
            param_name=param_name,
            unit=unit,
            min_limit=min_limit,
            max_limit=max_limit,
        )
        notify_live_update()
        flash(f"Added parameter '{param_name}'.", "success")
        return redirect(url_for("admin_panel") + "#parameters")

    @app.route("/admin/parameters/update", methods=["POST"])
    @admin_required
    def admin_update_parameters():
        groups = store.list_groups(include_inactive_params=True)
        updates = []
        for g in groups:
            for param in g.parameters:
                name_key = f"name_{param.id}"
                if name_key in request.form:
                    updates.append(
                        {
                            "id": param.id,
                            "param_name": request.form.get(name_key, "").strip(),
                            "unit": request.form.get(f"unit_{param.id}", "").strip(),
                            "min_limit": _parse_optional_float(request.form.get(f"min_{param.id}")),
                            "max_limit": _parse_optional_float(request.form.get(f"max_{param.id}")),
                            "is_active": request.form.get(f"active_{param.id}") == "1",
                        }
                    )
        store.update_parameters_bulk(updates)
        notify_live_update()
        flash("Parameters updated.", "success")
        return redirect(url_for("admin_panel") + "#parameters")

    @app.route("/api/storage-usage")
    @roles_required("engineer", "admin")
    def api_storage_usage():
        return jsonify(store.get_storage_usage())

    @app.route("/admin/clear-inputs", methods=["POST"])
    @admin_required
    def admin_clear_inputs():
        admin_username = (request.form.get("admin_username") or "").strip()
        admin_password = request.form.get("admin_password") or ""

        if not admin_username or not admin_password:
            flash("Enter your admin username and password to confirm clearing database inputs.", "danger")
            return redirect(url_for("home"))

        if admin_username != current_user.username or not current_user.check_password(admin_password):
            flash("Invalid admin username or password. Database input data was NOT cleared.", "danger")
            return redirect(url_for("home"))

        cleared = store.clear_user_inputs()
        notify_live_update()
        flash(
            f"Cleared logged input data ({cleared['logs']} logs, {cleared['readings']} readings, "
            f"{cleared['edits']} edits, {cleared['notifications']} notifications). "
            "Users, equipments, and parameter definitions were preserved.",
            "success",
        )
        return redirect(url_for("home"))

    @app.route("/admin/parameters/<int:param_id>/delete", methods=["POST"])
    @admin_required
    def admin_delete_parameter(param_id: int):
        store.delete_parameter(param_id)
        notify_live_update()
        flash("Parameter deleted.", "info")
        return redirect(url_for("admin_panel") + "#parameters")

    @app.route("/export")
    @roles_required("engineer", "admin")
    def export_page():
        groups = store.list_groups()
        now_utc = datetime.now(timezone.utc).date()
        default_start = (now_utc - timedelta(days=30)).strftime("%Y-%m-%d")
        default_end = now_utc.strftime("%Y-%m-%d")
        return render_template(
            "export.html",
            groups=groups,
            default_start_date=default_start,
            default_end_date=default_end,
        )

    def _parse_export_date_range():
        start_raw = (request.args.get("start_date") or "").strip()
        end_raw = (request.args.get("end_date") or "").strip()
        since = None
        until = None
        if start_raw:
            try:
                since = datetime.strptime(start_raw, "%Y-%m-%d")
            except ValueError:
                flash("Invalid Start Date format.", "danger")
                return None, None, False
        if end_raw:
            try:
                until = datetime.strptime(end_raw, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            except ValueError:
                flash("Invalid End Date format.", "danger")
                return None, None, False
        if since and until and since > until:
            flash("Start Date cannot be after End Date.", "danger")
            return None, None, False
        return since, until, True

    def _style_worksheet(ws, headers: list[str], rows: list[list]):
        ws.append(headers)
        header_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF")
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.freeze_panes = "A2"

        for r in rows:
            ws.append(r)

        for col_idx, header in enumerate(headers, start=1):
            max_len = len(str(header))
            for row_idx in range(2, len(rows) + 2):
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, len(str(val)))
            ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 3, 12), 42)

    @app.route("/export/excel")
    @roles_required("engineer", "admin")
    def export_excel():
        since, until, ok = _parse_export_date_range()
        if not ok:
            return redirect(request.referrer or url_for("export_page"))

        unit_no = request.args.get("unit", type=int)
        if unit_no not in (1, 2, 3):
            unit_no = None
        group_id = request.args.get("group_id", type=int)

        catalog = store._load_catalog(include_inactive_params=True)
        logs = store.list_logs(
            unit_no=unit_no,
            group_id=group_id,
            since=since,
            until=until,
            limit=None,
            asc=True,
            catalog=catalog,
        )

        wb = Workbook()
        ws_all = wb.active
        ws_all.title = "All Parameter Data"

        selected_group = catalog["groups_by_id"].get(group_id) if group_id else None
        if selected_group:
            param_cols = [
                f"{p.param_name} ({p.unit})" if p.unit else p.param_name for p in selected_group.parameters
            ]
        else:
            max_order = 6
            for l in logs:
                for r in l.readings:
                    if r.parameter and r.parameter.display_order > max_order:
                        max_order = r.parameter.display_order
            param_cols = [f"Parameter {i}" for i in range(1, max_order + 1)]

        all_headers = [
            "Log ID",
            "Date & Time",
            "Unit",
            "Equipment Group",
            "Equipment Name",
            "Tag No",
            "Voltage",
            "Employee Section",
            "Activity",
            "Status",
            "Description",
            "Remarks",
            *param_cols,
            "Logged By",
            "Updated By",
            "Updated At",
        ]

        all_rows = []
        for l in logs:
            if selected_group:
                by_pid = {r.parameter_id: r.value for r in l.readings}
                p_vals = [by_pid.get(p.id, "") for p in selected_group.parameters]
            else:
                by_order = {
                    r.parameter.display_order: r.value for r in l.readings if r.parameter is not None
                }
                p_vals = [by_order.get(i, "") for i in range(1, len(param_cols) + 1)]

            all_rows.append(
                [
                    l.id,
                    _format_dt(l.logged_at),
                    f"Unit {l.equipment.unit_no}",
                    l.equipment.group.group_name,
                    l.equipment.name,
                    l.equipment.tag_no,
                    l.equipment.voltage_kv,
                    _normalize_section(getattr(l, "maintenance_type", None)),
                    l.work_type,
                    l.status,
                    l.description or "",
                    l.remarks or "",
                    *p_vals,
                    l.created_by,
                    l.updated_by or "",
                    _format_dt(l.updated_at),
                ]
            )
        _style_worksheet(ws_all, all_headers, all_rows)

        if not selected_group:
            logs_by_group: dict[int, list] = {}
            for l in logs:
                logs_by_group.setdefault(l.equipment.group_id, []).append(l)
            for grp in catalog["groups_list"]:
                grp_logs = logs_by_group.get(grp.id, [])
                if not grp_logs:
                    continue
                sheet_name = "".join(c for c in grp.group_name if c not in r'[]:*?/\\')[:31] or f"Group {grp.id}"
                ws_grp = wb.create_sheet(title=sheet_name)
                grp_param_headers = [
                    f"{p.param_name} ({p.unit})" if p.unit else p.param_name for p in grp.parameters
                ]
                grp_headers = [
                    "Log ID",
                    "Date & Time",
                    "Unit",
                    "Equipment Name",
                    "Tag No",
                    "Employee Section",
                    "Activity",
                    "Status",
                    "Description",
                    "Remarks",
                    *grp_param_headers,
                    "Logged By",
                ]
                grp_rows = []
                for l in grp_logs:
                    by_pid = {r.parameter_id: r.value for r in l.readings}
                    grp_rows.append(
                        [
                            l.id,
                            _format_dt(l.logged_at),
                            f"Unit {l.equipment.unit_no}",
                            l.equipment.name,
                            l.equipment.tag_no,
                            _normalize_section(getattr(l, "maintenance_type", None)),
                            l.work_type,
                            l.status,
                            l.description or "",
                            l.remarks or "",
                            *[by_pid.get(p.id, "") for p in grp.parameters],
                            l.created_by,
                        ]
                    )
                _style_worksheet(ws_grp, grp_headers, grp_rows)

        out = io.BytesIO()
        wb.save(out)
        out.seek(0)

        start_lbl = since.strftime("%Y-%m-%d") if since else "all"
        end_lbl = until.strftime("%Y-%m-%d") if until else "latest"
        filename = f"lakvijaya_6kv_parameters_{start_lbl}_to_{end_lbl}.xlsx"
        return Response(
            out.getvalue(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    @app.route("/export/csv")
    @roles_required("engineer", "admin")
    def export_csv():
        logs = store.list_logs(limit=500)
        max_order = 6
        for l in logs:
            for r in l.readings:
                if r.parameter and r.parameter.display_order > max_order:
                    max_order = r.parameter.display_order

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Log ID",
                "Logged At",
                "Unit",
                "Group",
                "Tag No",
                "Voltage",
                "Employee Section",
                "Activity",
                "Description",
                "Status",
                *[f"Param {i}" for i in range(1, max_order + 1)],
                "Created By",
                "Updated By",
                "Updated At",
            ]
        )
        for l in logs:
            by_order = {
                r.parameter.display_order: r.value for r in l.readings if r.parameter is not None
            }
            writer.writerow(
                [
                    l.id,
                    _format_dt(l.logged_at),
                    f"Unit {l.equipment.unit_no}",
                    l.equipment.group.group_name,
                    l.equipment.tag_no,
                    l.equipment.voltage_kv,
                    _normalize_section(getattr(l, "maintenance_type", None)),
                    l.work_type,
                    l.description or "",
                    l.status,
                    *[by_order.get(i, "") for i in range(1, max_order + 1)],
                    l.created_by,
                    l.updated_by or "",
                    _format_dt(l.updated_at),
                ]
            )
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=lakvijaya_6kv_maintenance_logs.csv"},
        )

    @app.route("/test-db")
    def test_database():
        info = store.status_info()
        groups = store.list_groups()
        return (
            f"<h2>Database connection successful! ({info['backend']})</h2>"
            + f"<p>Target: {info['target']}</p>"
            + "".join(
                f"<p>{g.group_name} ({len(g.equipments)} equipments, {len(g.parameters)} parameters)</p>"
                for g in groups
            )
        )

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "1").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=port, debug=debug, threaded=True)
