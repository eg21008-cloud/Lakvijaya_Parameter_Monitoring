from datetime import datetime
import csv
from functools import wraps
import io
import json
import os
from threading import Condition
from urllib.parse import quote_plus, urlparse

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,gfjgfjgf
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

load_dotenv(override=True)

_live_condition = Condition()
_live_version = 1

MAINTENANCE_DEPTS = {
    "electrical": "Electrical Maintenance",
    "mechanical": "Mechanical Maintenance",
}
DEPT_TO_MAINTENANCE_TYPE = {
    "electrical": "Electrical",
    "mechanical": "Mechanical",
}


def _normalize_dept(raw: str | None) -> str | None:
    val = (raw or "").strip().lower()
    return val if val in MAINTENANCE_DEPTS else None


def _normalize_maintenance_type(raw: str | None, default: str = "General") -> str:
    val = (raw or "").strip().lower()
    if val in ("electrical", "electrical maintenance"):
        return "Electrical"
    if val in ("mechanical", "mechanical maintenance"):
        return "Mechanical"
    if val == "general":
        return "General"
    return default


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


def _build_database_uri() -> str:
    explicit_url = (os.getenv("DATABASE_URL") or "").strip()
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
        load_dotenv(override=True)
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "lakvijaya-6kv-dev-secret-change-in-prod")
    app.config["SQLALCHEMY_DATABASE_URI"] = _build_database_uri()
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    # Free-tier databases drop idle connections; check before reuse.
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True, "pool_recycle": 280}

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

    @app.before_request
    def ensure_database_initialized():
        if request.endpoint == "static":
            return None
        if not app._db_ready:
            store.init_and_seed()
            app._db_ready = True

    def _external_equipment_url(equipment) -> str:
        base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
        path = url_for("scan_equipment", tag_no=equipment.tag_no)
        if base_url:
            return f"{base_url}{path}"
        return url_for("scan_equipment", tag_no=equipment.tag_no, _external=True)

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
        return {
            "id": log.id,
            "equipment_id": log.equipment_id,
            "maintenance_type": getattr(log, "maintenance_type", "General") or "General",
            "work_type": log.work_type,
            "description": log.description,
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

    def _build_equipment_chart_payload(equipment, limit: int = 20) -> dict:
        parameters = list(equipment.group.parameters)
        logs_desc = store.list_logs(equipment_id=equipment.id, limit=limit)
        logs_asc = list(reversed(logs_desc))

        labels = []
        work_notes = []
        series = {p.id: [] for p in parameters}

        for log in logs_asc:
            labels.append(log.logged_at.strftime("%m-%d %H:%M"))
            work_notes.append(f"{log.work_type}: {log.description[:60]}")
            by_param = {r.parameter_id: r.value for r in log.readings}
            for p in parameters:
                series[p.id].append(by_param.get(p.id))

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

        return {
            "equipment_id": equipment.id,
            "tag_no": equipment.tag_no,
            "labels": labels,
            "work_notes": work_notes,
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
                flash(f"Signed in as {user.full_name} ({user.role}).", "success")
                if _is_safe_next_url(next_url):
                    return redirect(next_url)
                if user.role == "admin":
                    return redirect(url_for("admin_panel"))
                return redirect(url_for("home"))
            flash("Invalid username or password.", "danger")

        return render_template("login.html", next_url=next_url)

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if current_user.is_authenticated:
            return redirect(url_for("home"))

        if request.method == "POST":
            full_name = request.form.get("full_name", "").strip()
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")

            if not full_name or not username or not password:
                flash("All fields are required.", "danger")
                return render_template("register.html")
            if len(password) < 6:
                flash("Password must be at least 6 characters.", "danger")
                return render_template("register.html")
            if password != confirm:
                flash("Passwords do not match.", "danger")
                return render_template("register.html")
            if store.get_user_by_username(username):
                flash(f"Username '{username}' is already taken.", "danger")
                return render_template("register.html")

            user = store.create_user(username=username, full_name=full_name, password=password, role="technician")
            login_user(user, remember=True)
            flash(f"Account created! Signed in as {user.full_name} (technician).", "success")
            return redirect(url_for("home"))

        return render_template("register.html")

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
        return redirect(url_for("home"))

    @app.route("/")
    def home():
        selected_dept = _normalize_dept(request.args.get("dept"))
        selected_dept_label = MAINTENANCE_DEPTS.get(selected_dept)
        selected_maintenance_type = DEPT_TO_MAINTENANCE_TYPE.get(selected_dept)

        selected_unit = request.args.get("unit", type=int)
        if selected_unit not in (1, 2, 3):
            selected_unit = None

        selected_group_id = request.args.get("group_id", type=int)
        catalog = store._load_catalog()
        groups = catalog["groups_list"]
        selected_group = catalog["groups_by_id"].get(selected_group_id) if selected_group_id else None

        # Determine active flow step (1..4)
        if not selected_dept:
            flow_step = 1
        elif not selected_unit:
            flow_step = 2
        elif not selected_group:
            flow_step = 3
        else:
            flow_step = 4

        dept_cards = []
        unit_cards = []
        group_cards = []
        model_cards = []

        if flow_step == 1:
            for dept_key, dept_label in MAINTENANCE_DEPTS.items():
                mtype = DEPT_TO_MAINTENANCE_TYPE[dept_key]
                d_logs = store.list_logs(maintenance_type=mtype, limit=1, catalog=catalog)
                dept_cards.append(
                    {
                        "key": dept_key,
                        "label": dept_label,
                        "maintenance_type": mtype,
                        "latest_log": d_logs[0] if d_logs else None,
                    }
                )
        else:
            latest_by_eq = store.get_latest_logs_by_equipment(
                maintenance_type=selected_maintenance_type, catalog=catalog
            )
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
            maintenance_type=selected_maintenance_type,
            limit=10,
            catalog=catalog,
        )
        total_equipments, total_logs = store.counts()

        return render_template(
            "dashboard.html",
            flow_step=flow_step,
            selected_dept=selected_dept,
            selected_dept_label=selected_dept_label,
            selected_maintenance_type=selected_maintenance_type,
            selected_unit=selected_unit,
            selected_group=selected_group,
            dept_cards=dept_cards,
            unit_cards=unit_cards,
            group_cards=group_cards,
            model_cards=model_cards,
            groups=groups,
            recent_logs=recent_logs,
            total_equipments=total_equipments,
            total_logs=total_logs,
            backend_name=store.backend_name,
        )

    @app.route("/group/<int:group_id>")
    def group_detail(group_id: int):
        group = store.get_group(group_id)
        if not group:
            abort(404)
        selected_dept = _normalize_dept(request.args.get("dept"))
        selected_dept_label = MAINTENANCE_DEPTS.get(selected_dept)
        selected_maintenance_type = DEPT_TO_MAINTENANCE_TYPE.get(selected_dept)
        selected_unit = request.args.get("unit", type=int)
        if selected_unit not in (1, 2, 3):
            selected_unit = None
        equipments = group.equipments
        if selected_unit in (1, 2, 3):
            equipments = [e for e in equipments if e.unit_no == selected_unit]
        parameters = group.parameters

        latest_by_eq = store.get_latest_logs_by_equipment(maintenance_type=selected_maintenance_type)
        return render_template(
            "group_detail.html",
            group=group,
            equipments=equipments,
            parameters=parameters,
            latest_by_eq=latest_by_eq,
            selected_unit=selected_unit,
            selected_dept=selected_dept,
            selected_dept_label=selected_dept_label,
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
        selected_dept = _normalize_dept(request.args.get("dept"))
        selected_dept_label = MAINTENANCE_DEPTS.get(selected_dept)
        default_maintenance_type = DEPT_TO_MAINTENANCE_TYPE.get(selected_dept, "Electrical")
        parameters = equipment.group.parameters
        logs = store.list_logs(equipment_id=equipment.id, limit=30)
        qr_target_url = _external_equipment_url(equipment)
        return render_template(
            "equipment_detail.html",
            equipment=equipment,
            parameters=parameters,
            logs=logs,
            qr_target_url=qr_target_url,
            selected_dept=selected_dept,
            selected_dept_label=selected_dept_label,
            default_maintenance_type=default_maintenance_type,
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
        return jsonify(_build_equipment_chart_payload(equipment))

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

        work_type = (data.get("work_type") or "Daily Inspection").strip()
        maintenance_type = _normalize_maintenance_type(data.get("maintenance_type"), default="General")
        description = (data.get("description") or "").strip()
        remarks = (data.get("remarks") or "").strip()
        status = (data.get("status") or "Completed").strip()

        if not description:
            return jsonify({"error": "Maintenance work description is required."}), 400

        parameters = equipment.group.parameters
        raw_values = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}

        parsed_readings: list[tuple[int, float]] = []
        for param in parameters:
            raw_val = raw_values.get(str(param.id))
            if raw_val is None:
                raw_val = data.get(f"param_{param.id}")
            if raw_val is None or str(raw_val).strip() == "":
                return jsonify({"error": f"Please enter a numeric value for {param.param_name}."}), 400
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
        )
        notify_live_update()

        payload = _build_equipment_chart_payload(equipment)
        payload["message"] = f"Maintenance activity and {len(parameters)} parameters saved!"
        payload["created_log_id"] = log.id
        return jsonify(payload), 201

    @app.route("/log/<int:log_id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_log(log_id: int):
        log = store.get_log(log_id)
        if not log:
            abort(404)
        equipment = log.equipment
        parameters = equipment.group.parameters
        readings_map = {r.parameter_id: r for r in log.readings}

        if request.method == "POST":
            new_maintenance_type = _normalize_maintenance_type(
                request.form.get("maintenance_type"), default=log.maintenance_type
            )
            new_work_type = request.form.get("work_type", log.work_type).strip()
            new_description = request.form.get("description", "").strip()
            new_remarks = request.form.get("remarks", "").strip()
            new_status = request.form.get("status", log.status).strip()
            edit_note = request.form.get("edit_note", "").strip()

            if not new_description:
                flash("Maintenance work description cannot be empty.", "danger")
                return render_template(
                    "edit_log.html",
                    log=log,
                    equipment=equipment,
                    parameters=parameters,
                    readings_map=readings_map,
                )

            param_values: list[tuple[int, float]] = []
            for param in parameters:
                raw_val = request.form.get(f"param_{param.id}", "").strip()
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
        dept = _normalize_dept(request.args.get("dept"))
        maintenance_type = DEPT_TO_MAINTENANCE_TYPE.get(dept)

        recent_logs = store.list_logs(
            unit_no=unit_no, group_id=group_id, maintenance_type=maintenance_type, limit=15
        )
        chart_logs = list(reversed(recent_logs))

        labels = [
            f"{l.equipment.tag_no} ({l.logged_at.strftime('%m-%d %H:%M')})" for l in chart_logs
        ]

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
        order_labels = {order: f"Parameter {order}" for order in range(1, max_order + 1)}

        for l in chart_logs:
            by_order = {}
            for r in l.readings:
                if not r.parameter:
                    continue
                by_order[r.parameter.display_order] = r.value
                if group_id:
                    order_labels[r.parameter.display_order] = (
                        f"{r.parameter.param_name} ({r.parameter.unit})"
                        if r.parameter.unit
                        else r.parameter.param_name
                    )
            for order in range(1, max_order + 1):
                order_series[order].append(by_order.get(order))

        datasets = [
            {
                "label": order_labels[order],
                "data": order_series[order],
                "borderColor": palette[(order - 1) % len(palette)],
                "backgroundColor": palette[(order - 1) % len(palette)] + "22",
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
                "maintenance_type": getattr(l, "maintenance_type", "General") or "General",
                "work_type": l.work_type,
                "description": l.description,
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
                "total_logs": total_logs,
                "labels": labels,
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
                            dept=n.maintenance_type.lower()
                            if n.maintenance_type in ("Electrical", "Mechanical")
                            else None,
                        ),
                    }
                    for n in items
                ],
            }
        )

    @app.route("/settings/parameters", methods=["GET", "POST"])
    @login_required
    def parameters_settings():
        groups = store.list_groups(include_inactive_params=True)
        if request.method == "POST":
            if current_user.role not in ("engineer", "admin"):
                flash("Only Engineers or Admins can rename parameters or change limits.", "danger")
                return redirect(url_for("parameters_settings"))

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
    @login_required
    def add_equipment():
        if current_user.role not in ("engineer", "admin"):
            flash("Only Engineers or Admins can add equipments.", "danger")
            return redirect(request.referrer or url_for("home"))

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
        role = request.form.get("role", "technician").strip()
        if role not in ("admin", "engineer", "technician"):
            role = "technician"

        if not username or not full_name or len(password) < 6:
            flash("Provide username, full name, and a password (min 6 chars).", "danger")
            return redirect(url_for("admin_panel") + "#users")
        if store.get_user_by_username(username):
            flash(f"Username '{username}' already exists.", "danger")
            return redirect(url_for("admin_panel") + "#users")

        store.create_user(username=username, full_name=full_name, password=password, role=role)
        flash(f"Created user '{username}' with role '{role}'.", "success")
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
            role=role if role in ("admin", "engineer", "technician") else None,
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

    @app.route("/admin/parameters/<int:param_id>/delete", methods=["POST"])
    @admin_required
    def admin_delete_parameter(param_id: int):
        store.delete_parameter(param_id)
        notify_live_update()
        flash("Parameter deleted.", "info")
        return redirect(url_for("admin_panel") + "#parameters")

    @app.route("/export/csv")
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
                "Maintenance Type",
                "Work Type",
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
                    getattr(l, "maintenance_type", "General") or "General",
                    l.work_type,
                    l.description,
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
