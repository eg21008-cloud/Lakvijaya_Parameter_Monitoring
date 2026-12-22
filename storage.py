from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Any
from urllib.parse import urlparse

from flask_login import UserMixin
from sqlalchemy import inspect, text
from werkzeug.security import check_password_hash

from models import (
    MODEL_VARIANTS,
    EditHistory,
    Equipment,
    EquipmentGroup,
    MaintenanceLog,
    Notification,
    Parameter,
    ParameterReading,
    User,
    _make_tag_prefix,
    _make_unique_tag,
    db,
    seed_initial_data,
    utcnow,
)


class AppUser(UserMixin):
    """Flask-Login user object backed by SQL."""

    def __init__(
        self,
        id: int,
        username: str,
        full_name: str,
        password_hash: str,
        role: str = "cm_technician",
        active: bool = True,
    ):
        self.id = int(id)
        self.username = username
        self.full_name = full_name
        self.password_hash = password_hash
        self.role = role
        self._active = bool(active)

    @property
    def is_active(self) -> bool:
        return self._active

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)


@dataclass
class ParameterDTO:
    id: int
    group_id: int
    param_name: str
    unit: str = ""
    min_limit: float | None = None
    max_limit: float | None = None
    is_active: bool = True
    display_order: int = 1


@dataclass
class GroupDTO:
    id: int
    group_name: str
    equipments: list["EquipmentDTO"] = field(default_factory=list)
    parameters: list[ParameterDTO] = field(default_factory=list)


@dataclass
class EquipmentDTO:
    id: int
    group_id: int
    unit_no: int
    tag_no: str
    name: str
    voltage_kv: str = "6kV"
    location: str = ""
    group: GroupDTO | None = None


@dataclass
class ReadingDTO:
    id: int
    log_id: int
    equipment_id: int
    parameter_id: int
    value: float
    recorded_at: datetime
    parameter: ParameterDTO | None = None


@dataclass
class EditDTO:
    id: int
    log_id: int
    edited_by: str
    edited_at: datetime
    edit_note: str
    changes_json: str

    @property
    def changes(self) -> dict[str, Any]:
        try:
            return json.loads(self.changes_json)
        except Exception:
            return {}


@dataclass
class LogDTO:
    id: int
    equipment_id: int
    work_type: str
    description: str
    remarks: str
    status: str
    created_by: str
    logged_at: datetime
    maintenance_type: str = "Condition Monitoring"
    updated_by: str | None = None
    updated_at: datetime | None = None
    equipment: EquipmentDTO | None = None
    readings: list[ReadingDTO] = field(default_factory=list)
    edits: list[EditDTO] = field(default_factory=list)


@dataclass
class NotificationDTO:
    id: int
    equipment_id: int
    log_id: int
    tag_no: str
    equipment_name: str
    unit_no: int
    maintenance_type: str
    title: str
    message: str
    severity: str
    created_by: str
    created_at: datetime


def _ensure_default_admin_sql() -> None:
    changed = False
    if not User.query.filter_by(username="admin").first():
        admin = User(username="admin", full_name="System Administrator", role="admin", is_active=True)
        admin.set_password("admin123")
        db.session.add(admin)
        changed = True
    if User.query.filter(User.role.in_(["electrical_technician", "cm_technician"])).count() == 0:
        if not User.query.filter_by(username="elec_tech").first():
            elec_tech = User(
                username="elec_tech",
                full_name="Electrical Maintenance Technician",
                role="electrical_technician",
                is_active=True,
            )
            elec_tech.set_password("tech123")
            db.session.add(elec_tech)
            changed = True
        if not User.query.filter_by(username="cm_tech").first():
            cm_tech = User(
                username="cm_tech",
                full_name="Condition Monitoring Technician",
                role="cm_technician",
                is_active=True,
            )
            cm_tech.set_password("tech123")
            db.session.add(cm_tech)
            changed = True
    if changed:
        db.session.commit()


class SQLStore:
    backend_name = "PostgreSQL / SQLAlchemy"

    def __init__(self, uri: str):
        self.uri = uri

    def init_and_seed(self) -> None:
        db.create_all()
        insp = inspect(db.engine)
        cols = {col["name"] for col in insp.get_columns("maintenance_logs")}
        if "maintenance_type" not in cols:
            db.session.execute(
                text(
                    "ALTER TABLE maintenance_logs ADD COLUMN maintenance_type VARCHAR(30) NOT NULL DEFAULT 'General'"
                )
            )
            db.session.commit()
        seed_initial_data()
        _ensure_default_admin_sql()
        if Notification.query.count() == 0:
            recent_logs = MaintenanceLog.query.order_by(MaintenanceLog.logged_at.desc()).limit(10).all()
            for log in recent_logs:
                if not log.equipment:
                    continue
                vals = [(r.parameter_id, float(r.value)) for r in log.readings]
                self._record_log_notification(
                    eq=log.equipment,
                    log_id=log.id,
                    maintenance_type=getattr(log, "maintenance_type", "General") or "General",
                    work_type=log.work_type,
                    status=log.status,
                    param_values=vals,
                    actor=log.created_by,
                    now=log.logged_at,
                    is_edit=False,
                )
            if recent_logs:
                db.session.commit()

    def status_info(self) -> dict[str, Any]:
        parsed = urlparse(self.uri)
        host_info = parsed.hostname or "sqlite/local"
        return {
            "backend": self.backend_name,
            "connected": True,
            "error": "",
            "target": f"{host_info}/{parsed.path.lstrip('/')}" if parsed.hostname else "local-sql",
            "counts": {
                "users": User.query.count(),
                "groups": EquipmentGroup.query.count(),
                "equipments": Equipment.query.count(),
                "parameters": Parameter.query.count(),
                "logs": MaintenanceLog.query.count(),
            },
        }

    def _to_user(self, row: User | None) -> AppUser | None:
        if not row:
            return None
        return AppUser(row.id, row.username, row.full_name, row.password_hash, row.role, row.is_active)

    def get_user_by_id(self, user_id: int) -> AppUser | None:
        return self._to_user(db.session.get(User, int(user_id)))

    def get_user_by_username(self, username: str) -> AppUser | None:
        return self._to_user(User.query.filter_by(username=username).first())

    def list_users(self) -> list[AppUser]:
        return [self._to_user(u) for u in User.query.order_by(User.id).all()]

    def create_user(self, username: str, full_name: str, password: str, role: str = "cm_technician") -> AppUser:
        u = User(username=username, full_name=full_name, role=role, is_active=True)
        u.set_password(password)
        db.session.add(u)
        db.session.commit()
        return self._to_user(u)

    def update_user(
        self,
        user_id: int,
        role: str | None = None,
        is_active: bool | None = None,
        new_password: str | None = None,
        full_name: str | None = None,
    ) -> None:
        u = db.session.get(User, int(user_id))
        if not u:
            return
        if role is not None:
            u.role = role
        if is_active is not None:
            u.is_active = is_active
        if full_name is not None and full_name.strip():
            u.full_name = full_name.strip()
        if new_password:
            u.set_password(new_password)
        db.session.commit()

    def delete_user(self, user_id: int) -> None:
        u = db.session.get(User, int(user_id))
        if u:
            db.session.delete(u)
            db.session.commit()

    def _to_param(self, p: Parameter, order: int) -> ParameterDTO:
        return ParameterDTO(
            id=p.id,
            group_id=p.group_id,
            param_name=p.param_name,
            unit=p.unit or "",
            min_limit=p.min_limit,
            max_limit=p.max_limit,
            is_active=p.is_active,
            display_order=order,
        )

    def _to_group(self, g: EquipmentGroup, include_inactive_params: bool = False) -> GroupDTO:
        raw_params = sorted(g.parameters, key=lambda x: x.id)
        if not include_inactive_params:
            raw_params = [p for p in raw_params if p.is_active]
        params = [self._to_param(p, idx + 1) for idx, p in enumerate(raw_params)]
        dto = GroupDTO(id=g.id, group_name=g.group_name, parameters=params)
        dto.equipments = [
            EquipmentDTO(
                id=e.id,
                group_id=e.group_id,
                unit_no=e.unit_no,
                tag_no=e.tag_no,
                name=e.name,
                voltage_kv=e.voltage_kv,
                location=e.location or "",
                group=dto,
            )
            for e in sorted(g.equipments, key=lambda x: (x.unit_no, x.id))
        ]
        return dto

    def _load_catalog(self, include_inactive_params: bool = False) -> dict[str, Any]:
        groups_list = [
            self._to_group(g, include_inactive_params=include_inactive_params)
            for g in EquipmentGroup.query.order_by(EquipmentGroup.id).all()
        ]
        groups_by_id = {g.id: g for g in groups_list}
        eq_by_id: dict[int, EquipmentDTO] = {}
        for g in groups_list:
            for e in g.equipments:
                eq_by_id[e.id] = e
        return {
            "groups_list": groups_list,
            "groups_by_id": groups_by_id,
            "eq_by_id": eq_by_id,
        }

    def _to_equipment(self, e: Equipment | None) -> EquipmentDTO | None:
        if not e:
            return None
        grp = self._to_group(e.group)
        return EquipmentDTO(
            id=e.id,
            group_id=e.group_id,
            unit_no=e.unit_no,
            tag_no=e.tag_no,
            name=e.name,
            voltage_kv=e.voltage_kv,
            location=e.location or "",
            group=grp,
        )

    def _to_log(self, l: MaintenanceLog | None) -> LogDTO | None:
        if not l:
            return None
        eq = self._to_equipment(l.equipment)
        pmap = {p.id: p for p in eq.group.parameters}
        all_raw = sorted(l.equipment.group.parameters, key=lambda x: x.id)
        for idx, p in enumerate(all_raw):
            if p.id not in pmap:
                pmap[p.id] = self._to_param(p, idx + 1)

        readings = [
            ReadingDTO(
                id=r.id,
                log_id=r.log_id,
                equipment_id=r.equipment_id,
                parameter_id=r.parameter_id,
                value=float(r.value),
                recorded_at=r.recorded_at,
                parameter=pmap.get(r.parameter_id),
            )
            for r in sorted(l.readings, key=lambda x: x.parameter_id)
        ]
        edits = [
            EditDTO(
                id=ed.id,
                log_id=ed.log_id,
                edited_by=ed.edited_by,
                edited_at=ed.edited_at,
                edit_note=ed.edit_note or "",
                changes_json=ed.changes_json,
            )
            for ed in sorted(l.edits, key=lambda x: x.edited_at, reverse=True)
        ]
        return LogDTO(
            id=l.id,
            equipment_id=l.equipment_id,
            work_type=l.work_type,
            maintenance_type=getattr(l, "maintenance_type", "General") or "General",
            description=l.description,
            remarks=l.remarks or "",
            status=l.status,
            created_by=l.created_by,
            logged_at=l.logged_at,
            updated_by=l.updated_by,
            updated_at=l.updated_at,
            equipment=eq,
            readings=readings,
            edits=edits,
        )

    def list_groups(self, include_inactive_params: bool = False) -> list[GroupDTO]:
        return [
            self._to_group(g, include_inactive_params=include_inactive_params)
            for g in EquipmentGroup.query.order_by(EquipmentGroup.id).all()
        ]

    def get_group(self, group_id: int, include_inactive_params: bool = False) -> GroupDTO | None:
        g = db.session.get(EquipmentGroup, int(group_id))
        return self._to_group(g, include_inactive_params=include_inactive_params) if g else None

    def create_group(self, group_name: str, create_units: bool = True, create_default_params: bool = True) -> GroupDTO:
        g = EquipmentGroup(group_name=group_name.strip())
        db.session.add(g)
        db.session.flush()
        if create_units:
            prefix = _make_tag_prefix(group_name)
            for unit_no in (1, 2, 3):
                for model_code in MODEL_VARIANTS:
                    tag_no = _make_unique_tag(
                        f"U{unit_no}-{prefix}-{model_code}-6KV",
                        lambda t: Equipment.query.filter_by(tag_no=t).first() is not None,
                    )
                    db.session.add(
                        Equipment(
                            group_id=g.id,
                            unit_no=unit_no,
                            tag_no=tag_no,
                            name=f"Unit {unit_no} - {group_name.strip()} {model_code}",
                            voltage_kv="6kV",
                            location=f"Unit {unit_no} 6kV Switchgear / Field",
                        )
                    )
        if create_default_params:
            for order in range(1, 7):
                db.session.add(
                    Parameter(group_id=g.id, param_name=f"Parameter {order}", unit="", is_active=True)
                )
        db.session.commit()
        return self._to_group(g)

    def list_equipments(self, unit_no: int | None = None, group_id: int | None = None) -> list[EquipmentDTO]:
        q = Equipment.query
        if unit_no in (1, 2, 3):
            q = q.filter_by(unit_no=unit_no)
        if group_id:
            q = q.filter_by(group_id=group_id)
        return [self._to_equipment(e) for e in q.order_by(Equipment.unit_no, Equipment.group_id, Equipment.id).all()]

    def get_equipment(self, equipment_id: int) -> EquipmentDTO | None:
        return self._to_equipment(db.session.get(Equipment, int(equipment_id)))

    def get_equipment_by_tag(self, tag_no: str) -> EquipmentDTO | None:
        return self._to_equipment(Equipment.query.filter_by(tag_no=tag_no).first())

    def create_equipment(
        self, group_id: int, unit_no: int, tag_no: str, name: str, voltage_kv: str = "6kV", location: str = ""
    ) -> EquipmentDTO:
        eq = Equipment(
            group_id=int(group_id),
            unit_no=int(unit_no),
            tag_no=tag_no.strip().upper(),
            name=name.strip(),
            voltage_kv=voltage_kv.strip() or "6kV",
            location=location.strip() or f"Unit {unit_no} 6kV Switchgear",
        )
        db.session.add(eq)
        db.session.commit()
        return self._to_equipment(eq)

    def delete_equipment(self, equipment_id: int) -> None:
        eq = db.session.get(Equipment, int(equipment_id))
        if eq:
            Notification.query.filter_by(equipment_id=eq.id).delete()
            db.session.delete(eq)
            db.session.commit()

    def create_parameter(
        self, group_id: int, param_name: str, unit: str = "", min_limit: float | None = None, max_limit: float | None = None
    ) -> ParameterDTO:
        p = Parameter(
            group_id=int(group_id),
            param_name=param_name.strip(),
            unit=unit.strip(),
            min_limit=min_limit,
            max_limit=max_limit,
            is_active=True,
        )
        db.session.add(p)
        db.session.commit()
        return self._to_param(p, len(p.group.parameters))

    def update_parameters_bulk(self, updates: list[dict[str, Any]]) -> None:
        for item in updates:
            p = db.session.get(Parameter, int(item["id"]))
            if not p:
                continue
            if item.get("param_name"):
                p.param_name = item["param_name"].strip()
            p.unit = (item.get("unit") or "").strip()
            p.min_limit = item.get("min_limit")
            p.max_limit = item.get("max_limit")
            if "is_active" in item:
                p.is_active = bool(item["is_active"])
        db.session.commit()

    def delete_parameter(self, param_id: int) -> None:
        p = db.session.get(Parameter, int(param_id))
        if p:
            db.session.delete(p)
            db.session.commit()

    def _record_log_notification(
        self,
        eq: Equipment,
        log_id: int,
        maintenance_type: str,
        work_type: str,
        status: str,
        param_values: list[tuple[int, float | None]],
        actor: str,
        now: datetime,
        is_edit: bool = False,
    ) -> None:
        pmap = {p.id: p for p in (eq.group.parameters if eq.group else [])}
        alerts: list[str] = []
        for pid, val in param_values:
            if val is None:
                continue
            p = pmap.get(int(pid))
            if not p:
                continue
            if p.min_limit is not None and float(val) < p.min_limit:
                alerts.append(f"{p.param_name} low ({val}{p.unit} < {p.min_limit}{p.unit})")
            elif p.max_limit is not None and float(val) > p.max_limit:
                alerts.append(f"{p.param_name} high ({val}{p.unit} > {p.max_limit}{p.unit})")

        action_word = "Updated" if is_edit else "Logged"
        if alerts:
            severity = "danger"
            title = f"Limit Alert: {eq.name}"
            message = f"{', '.join(alerts)} ({maintenance_type} • {work_type} by {actor})"
        elif status == "Needs Follow-up":
            severity = "warning"
            title = f"Follow-up Needed: {eq.name}"
            message = f"{maintenance_type} • {work_type} marked Needs Follow-up by {actor}"
        else:
            severity = "info"
            title = f"{action_word}: {eq.name}"
            message = f"{maintenance_type} • {work_type} ({status}) by {actor}"

        db.session.add(
            Notification(
                equipment_id=eq.id,
                log_id=int(log_id),
                tag_no=eq.tag_no,
                equipment_name=eq.name,
                unit_no=eq.unit_no,
                maintenance_type=maintenance_type,
                title=title,
                message=message,
                severity=severity,
                created_by=actor,
                created_at=now,
            )
        )

    def list_notifications(self, limit: int = 20) -> list[NotificationDTO]:
        rows = Notification.query.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit).all()
        return [
            NotificationDTO(
                id=n.id,
                equipment_id=n.equipment_id,
                log_id=n.log_id,
                tag_no=n.tag_no,
                equipment_name=n.equipment_name,
                unit_no=n.unit_no,
                maintenance_type=n.maintenance_type,
                title=n.title,
                message=n.message,
                severity=n.severity,
                created_by=n.created_by,
                created_at=n.created_at,
            )
            for n in rows
        ]

    def list_logs(
        self,
        unit_no: int | None = None,
        group_id: int | None = None,
        equipment_id: int | None = None,
        maintenance_type: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = 30,
        asc: bool = False,
        catalog: dict[str, Any] | None = None,
    ) -> list[LogDTO]:
        q = MaintenanceLog.query.join(Equipment)
        if unit_no in (1, 2, 3):
            q = q.filter(Equipment.unit_no == unit_no)
        if group_id:
            q = q.filter(Equipment.group_id == group_id)
        if equipment_id:
            q = q.filter(MaintenanceLog.equipment_id == equipment_id)
        if maintenance_type:
            q = q.filter(MaintenanceLog.maintenance_type == maintenance_type)
        if since:
            q = q.filter(MaintenanceLog.logged_at >= since)
        if until:
            q = q.filter(MaintenanceLog.logged_at <= until)
        if asc:
            q = q.order_by(MaintenanceLog.logged_at.asc(), MaintenanceLog.id.asc())
        else:
            q = q.order_by(MaintenanceLog.logged_at.desc(), MaintenanceLog.id.desc())
        if limit is not None:
            q = q.limit(limit)
        rows = q.all()
        return [self._to_log(r) for r in rows]

    def get_latest_logs_by_equipment(
        self, maintenance_type: str | None = None, catalog: dict[str, Any] | None = None
    ) -> dict[int, LogDTO]:
        q = MaintenanceLog.query
        if maintenance_type:
            q = q.filter(MaintenanceLog.maintenance_type == maintenance_type)
        rows = q.order_by(MaintenanceLog.logged_at.desc(), MaintenanceLog.id.desc()).all()
        latest: dict[int, LogDTO] = {}
        for row in rows:
            if row.equipment_id not in latest:
                latest[row.equipment_id] = self._to_log(row)
        return latest

    def get_latest_log_for_group(
        self, group_id: int, unit_no: int | None = None, maintenance_type: str | None = None
    ) -> LogDTO | None:
        q = MaintenanceLog.query.join(Equipment).filter(Equipment.group_id == group_id)
        if unit_no in (1, 2, 3):
            q = q.filter(Equipment.unit_no == unit_no)
        if maintenance_type:
            q = q.filter(MaintenanceLog.maintenance_type == maintenance_type)
        r = q.order_by(MaintenanceLog.logged_at.desc()).first()
        return self._to_log(r)

    def get_latest_log_for_equipment(
        self, equipment_id: int, maintenance_type: str | None = None
    ) -> LogDTO | None:
        q = MaintenanceLog.query.filter_by(equipment_id=equipment_id)
        if maintenance_type:
            q = q.filter(MaintenanceLog.maintenance_type == maintenance_type)
        r = q.order_by(MaintenanceLog.logged_at.desc()).first()
        return self._to_log(r)

    def get_log(self, log_id: int) -> LogDTO | None:
        return self._to_log(db.session.get(MaintenanceLog, int(log_id)))

    def create_log(
        self,
        equipment_id: int,
        work_type: str,
        description: str,
        remarks: str,
        status: str,
        created_by: str,
        param_values: list[tuple[int, float]],
        maintenance_type: str = "Condition Monitoring",
        logged_at: datetime | None = None,
    ) -> LogDTO:
        now = logged_at or utcnow()
        mtype = maintenance_type or "Condition Monitoring"
        log = MaintenanceLog(
            equipment_id=int(equipment_id),
            work_type=work_type,
            maintenance_type=mtype,
            description=description,
            remarks=remarks,
            status=status,
            created_by=created_by,
            logged_at=now,
        )
        db.session.add(log)
        db.session.flush()
        for pid, val in param_values:
            db.session.add(
                ParameterReading(
                    log_id=log.id,
                    equipment_id=int(equipment_id),
                    parameter_id=int(pid),
                    value=float(val),
                    recorded_at=now,
                )
            )
        eq = db.session.get(Equipment, int(equipment_id))
        if eq:
            self._record_log_notification(
                eq=eq,
                log_id=log.id,
                maintenance_type=mtype,
                work_type=work_type,
                status=status,
                param_values=param_values,
                actor=created_by,
                now=now,
                is_edit=False,
            )
        db.session.commit()
        return self._to_log(log)

    def update_log(
        self,
        log_id: int,
        work_type: str,
        description: str,
        remarks: str,
        status: str,
        param_values: list[tuple[int, float | None]],
        edited_by: str,
        edit_note: str,
        maintenance_type: str | None = None,
        logged_at: datetime | None = None,
    ) -> bool:
        log = db.session.get(MaintenanceLog, int(log_id))
        if not log:
            return False
        changes: dict[str, dict[str, Any]] = {}
        new_mtype = maintenance_type or log.maintenance_type
        if logged_at is not None:
            new_dt = logged_at.replace(second=0, microsecond=0)
            old_dt = log.logged_at.replace(second=0, microsecond=0)
            if new_dt != old_dt:
                changes["logged_at"] = {
                    "old": log.logged_at.strftime("%Y-%m-%d %H:%M"),
                    "new": logged_at.strftime("%Y-%m-%d %H:%M"),
                }
                log.logged_at = logged_at
                for r in log.readings:
                    r.recorded_at = logged_at
        if maintenance_type and maintenance_type != log.maintenance_type:
            changes["employee_section"] = {"old": log.maintenance_type, "new": maintenance_type}
            log.maintenance_type = maintenance_type
        if work_type != log.work_type:
            changes["work_type"] = {"old": log.work_type, "new": work_type}
            log.work_type = work_type
        if description != (log.description or ""):
            changes["description"] = {"old": log.description or "", "new": description}
            log.description = description
        if remarks != (log.remarks or ""):
            changes["remarks"] = {"old": log.remarks or "", "new": remarks}
            log.remarks = remarks
        if status != log.status:
            changes["status"] = {"old": log.status, "new": status}
            log.status = status

        readings_map = {r.parameter_id: r for r in log.readings}
        params_map = {p.id: p for p in log.equipment.group.parameters}
        for pid, new_val in param_values:
            p = params_map.get(pid)
            pname = p.param_name if p else f"Param {pid}"
            existing = readings_map.get(pid)
            if new_val is None:
                if existing:
                    changes[pname] = {"old": float(existing.value), "new": None}
                    db.session.delete(existing)
                continue
            if existing:
                if float(existing.value) != float(new_val):
                    changes[pname] = {"old": float(existing.value), "new": float(new_val)}
                    existing.value = float(new_val)
            else:
                changes[pname] = {"old": None, "new": float(new_val)}
                db.session.add(
                    ParameterReading(
                        log_id=log.id,
                        equipment_id=log.equipment_id,
                        parameter_id=pid,
                        value=float(new_val),
                        recorded_at=log.logged_at,
                    )
                )

        if not changes:
            return False

        now = utcnow()
        log.updated_by = edited_by
        log.updated_at = now
        db.session.add(
            EditHistory(
                log_id=log.id,
                edited_by=edited_by,
                edited_at=now,
                edit_note=edit_note or "Updated maintenance log / parameter values",
                changes_json=json.dumps(changes),
            )
        )
        if log.equipment:
            self._record_log_notification(
                eq=log.equipment,
                log_id=log.id,
                maintenance_type=new_mtype,
                work_type=work_type,
                status=status,
                param_values=param_values,
                actor=edited_by,
                now=now,
                is_edit=True,
            )
        db.session.commit()
        return True

    def counts(self) -> tuple[int, int]:
        return Equipment.query.count(), MaintenanceLog.query.count()

    def get_storage_usage(self, limit_bytes: int = 1024 * 1024 * 1024) -> dict[str, Any]:
        dialect = db.engine.dialect.name
        try:
            if dialect == "postgresql":
                used_bytes = int(
                    db.session.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0
                )
            else:
                used_bytes = int(
                    db.session.execute(
                        text("SELECT page_count * page_size FROM pragma_page_count(), pragma_page_size()")
                    ).scalar()
                    or 0
                )
        except Exception:
            used_bytes = 0

        used_mb = round(used_bytes / (1024 * 1024), 2)
        limit_mb = round(limit_bytes / (1024 * 1024), 2)
        percent = round(min((used_bytes / limit_bytes) * 100.0, 100.0), 2) if limit_bytes > 0 else 0.0

        return {
            "dialect": dialect,
            "used_bytes": used_bytes,
            "limit_bytes": limit_bytes,
            "used_mb": used_mb,
            "limit_mb": limit_mb,
            "percent": percent,
            "logs_count": MaintenanceLog.query.count(),
            "readings_count": ParameterReading.query.count(),
            "edits_count": EditHistory.query.count(),
            "notifications_count": Notification.query.count(),
        }

    def clear_user_inputs(self) -> dict[str, int]:
        cleared = {
            "logs": MaintenanceLog.query.count(),
            "readings": ParameterReading.query.count(),
            "edits": EditHistory.query.count(),
            "notifications": Notification.query.count(),
        }
        dialect = db.engine.dialect.name
        if dialect == "postgresql":
            db.session.execute(
                text(
                    "TRUNCATE TABLE edit_history, maintenance_parameter_readings, maintenance_logs, notifications RESTART IDENTITY CASCADE"
                )
            )
            db.session.commit()
        else:
            EditHistory.query.delete()
            ParameterReading.query.delete()
            MaintenanceLog.query.delete()
            Notification.query.delete()
            db.session.commit()
            try:
                with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                    conn.execute(text("VACUUM"))
            except Exception:
                pass
        return cleared
