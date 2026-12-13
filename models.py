from datetime import datetime, timezone
import json
from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(150), nullable=False)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.Text, nullable=False)
    role = db.Column(db.String(30), nullable=False, default="cm_technician")  # admin | engineer | electrical_technician | cm_technician
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)


class EquipmentGroup(db.Model):
    __tablename__ = "equipment_groups"

    id = db.Column(db.Integer, primary_key=True)
    group_name = db.Column(db.String(100), nullable=False)

    equipments = db.relationship(
        "Equipment",
        back_populates="group",
        cascade="all, delete-orphan",
        order_by="Equipment.unit_no, Equipment.id",
    )
    parameters = db.relationship(
        "Parameter",
        back_populates="group",
        cascade="all, delete-orphan",
        order_by="Parameter.id",
    )


class Equipment(db.Model):
    __tablename__ = "equipments"

    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey("equipment_groups.id"), nullable=False)
    unit_no = db.Column(db.Integer, nullable=False)  # 1, 2, or 3
    tag_no = db.Column(db.String(60), unique=True, nullable=False)
    name = db.Column(db.String(150), nullable=False)
    voltage_kv = db.Column(db.String(20), nullable=False, default="6kV")
    location = db.Column(db.String(120), nullable=True)

    group = db.relationship("EquipmentGroup", back_populates="equipments")
    maintenance_logs = db.relationship(
        "MaintenanceLog",
        back_populates="equipment",
        cascade="all, delete-orphan",
        order_by="MaintenanceLog.logged_at.desc()",
    )


class Parameter(db.Model):
    __tablename__ = "parameters"

    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey("equipment_groups.id"), nullable=False)
    param_name = db.Column("parameter_name", db.String(100), nullable=False)
    unit = db.Column(db.String(30), nullable=False, default="")
    min_limit = db.Column(db.Float, nullable=True)
    max_limit = db.Column(db.Float, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    group = db.relationship("EquipmentGroup", back_populates="parameters")
    readings = db.relationship("ParameterReading", back_populates="parameter", cascade="all, delete-orphan")

    @property
    def display_order(self) -> int:
        if not self.group or not self.group.parameters:
            return 1
        ordered_ids = [p.id for p in sorted(self.group.parameters, key=lambda x: x.id)]
        if self.id in ordered_ids:
            return ordered_ids.index(self.id) + 1
        return 1


class MaintenanceLog(db.Model):
    __tablename__ = "maintenance_logs"

    id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey("equipments.id"), nullable=False)
    work_type = db.Column(db.String(60), nullable=False, default="Daily Inspection")
    maintenance_type = db.Column(db.String(30), nullable=False, default="Condition Monitoring")
    description = db.Column(db.Text, nullable=False, default="")
    remarks = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(30), nullable=False, default="Completed")
    created_by = db.Column(db.String(120), nullable=False)
    logged_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_by = db.Column(db.String(120), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)

    equipment = db.relationship("Equipment", back_populates="maintenance_logs")
    readings = db.relationship(
        "ParameterReading",
        back_populates="log",
        cascade="all, delete-orphan",
        order_by="ParameterReading.parameter_id",
    )
    edits = db.relationship(
        "EditHistory",
        back_populates="log",
        cascade="all, delete-orphan",
        order_by="EditHistory.edited_at.desc()",
    )


class ParameterReading(db.Model):
    __tablename__ = "maintenance_parameter_readings"

    id = db.Column(db.Integer, primary_key=True)
    log_id = db.Column(db.Integer, db.ForeignKey("maintenance_logs.id"), nullable=False)
    equipment_id = db.Column(db.Integer, db.ForeignKey("equipments.id"), nullable=False)
    parameter_id = db.Column(db.Integer, db.ForeignKey("parameters.id"), nullable=False)
    value = db.Column(db.Float, nullable=False)
    recorded_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    log = db.relationship("MaintenanceLog", back_populates="readings")
    parameter = db.relationship("Parameter", back_populates="readings")


class EditHistory(db.Model):
    __tablename__ = "edit_history"

    id = db.Column(db.Integer, primary_key=True)
    log_id = db.Column(db.Integer, db.ForeignKey("maintenance_logs.id"), nullable=False)
    edited_by = db.Column(db.String(120), nullable=False)
    edited_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    edit_note = db.Column(db.String(255), nullable=True)
    changes_json = db.Column(db.Text, nullable=False)

    log = db.relationship("MaintenanceLog", back_populates="edits")

    @property
    def changes(self):
        try:
            return json.loads(self.changes_json)
        except Exception:
            return {}


class Notification(db.Model):
    __tablename__ = "notifications"

    id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey("equipments.id", ondelete="CASCADE"), nullable=False)
    log_id = db.Column(db.Integer, nullable=False, default=0)
    tag_no = db.Column(db.String(60), nullable=False, default="")
    equipment_name = db.Column(db.String(150), nullable=False, default="")
    unit_no = db.Column(db.Integer, nullable=False, default=1)
    maintenance_type = db.Column(db.String(30), nullable=False, default="Condition Monitoring")
    title = db.Column(db.String(180), nullable=False)
    message = db.Column(db.Text, nullable=False)
    severity = db.Column(db.String(20), nullable=False, default="info")
    created_by = db.Column(db.String(120), nullable=False, default="")
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


DEFAULT_GROUPS = [
    "ID Fan",
    "PA Fan",
    "FD Fan",
    "Condensate Pump",
    "OCCW Pump",
    "CCCW Pump",
]

GROUP_RENAMES = {
    "Condenser": "Condensate Pump",
    "Condensate Pumps": "Condensate Pump",
    "Open Cycle": "OCCW Pump",
    "Closed Cycle": "CCCW Pump",
}

MODEL_VARIANTS = ("A", "B")

KNOWN_TAG_PREFIXES = {
    "ID FAN": "ID-FAN",
    "PA FAN": "PA-FAN",
    "FD FAN": "FD-FAN",
    "CONDENSATE PUMP": "COND-PUMP",
    "OCCW PUMP": "OCCW-PUMP",
    "CCCW PUMP": "CCCW-PUMP",
}


def _make_tag_prefix(group_name: str) -> str:
    upper_name = " ".join(group_name.strip().upper().split())
    if upper_name in KNOWN_TAG_PREFIXES:
        return KNOWN_TAG_PREFIXES[upper_name]
    cleaned = "".join(ch for ch in upper_name if ch.isalnum() or ch == " ").split()
    if not cleaned:
        return "EQ"
    if len(cleaned) == 1:
        return cleaned[0][:6]
    return "".join(word[0] for word in cleaned)[:4] + "-" + cleaned[-1][:4]


def _make_unique_tag(base_tag: str, exists_fn) -> str:
    tag_no = base_tag
    suffix = 1
    while exists_fn(tag_no):
        suffix += 1
        tag_no = f"{base_tag}-{suffix}"
    return tag_no


def seed_initial_data() -> None:
    """Create default users, 6 equipment groups, 3 units x (A & B) per group, and 6 parameters per group if missing."""
    # 1. Default users for testing
    if User.query.count() == 0:
        eng = User(username="engineer", full_name="Plant Engineer", role="engineer", is_active=True)
        eng.set_password("engineer123")
        elec_tech = User(
            username="elec_tech",
            full_name="Electrical Maintenance Technician",
            role="electrical_technician",
            is_active=True,
        )
        elec_tech.set_password("tech123")
        cm_tech = User(
            username="cm_tech",
            full_name="Condition Monitoring Technician",
            role="cm_technician",
            is_active=True,
        )
        cm_tech.set_password("tech123")
        db.session.add_all([eng, elec_tech, cm_tech])
        db.session.commit()

    # 2. Equipment groups (preserve existing rows if already created, rename legacy names)
    groups = EquipmentGroup.query.order_by(EquipmentGroup.id).all()
    if not groups:
        for name in DEFAULT_GROUPS:
            db.session.add(EquipmentGroup(group_name=name))
        db.session.commit()
        groups = EquipmentGroup.query.order_by(EquipmentGroup.id).all()
    else:
        renamed = False
        for group in groups:
            new_name = GROUP_RENAMES.get(group.group_name)
            if new_name:
                old_name = group.group_name
                group.group_name = new_name
                for eq in group.equipments:
                    if old_name in eq.name:
                        eq.name = eq.name.replace(old_name, new_name)
                renamed = True
        if renamed:
            db.session.commit()

    # 3. Ensure each group has 3 Units (Unit 1, Unit 2, Unit 3) with A & B models, and 6 Parameters
    changed = False
    for group in groups:
        prefix = _make_tag_prefix(group.group_name)
        for unit_no in (1, 2, 3):
            unit_eqs = sorted([eq for eq in group.equipments if eq.unit_no == unit_no], key=lambda e: e.id)
            if len(unit_eqs) == 0:
                for model_code in MODEL_VARIANTS:
                    tag_no = _make_unique_tag(
                        f"U{unit_no}-{prefix}-{model_code}-6KV",
                        lambda t: Equipment.query.filter_by(tag_no=t).first() is not None,
                    )
                    eq = Equipment(
                        group_id=group.id,
                        unit_no=unit_no,
                        tag_no=tag_no,
                        name=f"Unit {unit_no} - {group.group_name} {model_code}",
                        voltage_kv="6kV",
                        location=f"Unit {unit_no} 6kV Switchgear / Field",
                    )
                    db.session.add(eq)
                    changed = True
            elif len(unit_eqs) == 1:
                existing_eq = unit_eqs[0]
                is_b = existing_eq.name.strip().endswith(" B") or "-B-" in existing_eq.tag_no
                if is_b:
                    missing_code = "A"
                else:
                    if not existing_eq.name.strip().endswith(" A"):
                        existing_eq.name = f"Unit {unit_no} - {group.group_name} A"
                        changed = True
                    missing_code = "B"
                tag_no = _make_unique_tag(
                    f"U{unit_no}-{prefix}-{missing_code}-6KV",
                    lambda t: Equipment.query.filter_by(tag_no=t).first() is not None,
                )
                eq = Equipment(
                    group_id=group.id,
                    unit_no=unit_no,
                    tag_no=tag_no,
                    name=f"Unit {unit_no} - {group.group_name} {missing_code}",
                    voltage_kv="6kV",
                    location=f"Unit {unit_no} 6kV Switchgear / Field",
                )
                db.session.add(eq)
                changed = True

        existing_param_count = len(group.parameters)
        for order in range(existing_param_count + 1, 7):
            param = Parameter(
                group_id=group.id,
                param_name=f"Parameter {order}",
                unit="",
                min_limit=None,
                max_limit=None,
                is_active=True,
            )
            db.session.add(param)
            changed = True

    if changed:
        db.session.commit()
