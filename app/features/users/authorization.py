from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session, joinedload

from app.features.users.model import Permission, Role, User, UserRoleAssignment


# Only these permissions are checked against an area or route by the resource handlers.
SCOPED_PERMISSIONS = frozenset({
    "customer.view", "customer.create", "customer.edit", "customer.delete",
    "schedule.view", "schedule.create", "schedule.edit", "schedule.delete",
    "daily_job.view", "daily_job.generate",
    "pickup.view", "pickup.complete", "pickup.mark_missed", "payment.record",
})


DEFAULT_ROLE_PERMISSIONS: dict[str, set[str] | None] = {
    "Administrator": None,
    "Operations Manager": {
        "customer.view", "customer.create", "customer.edit", "customer.delete",
        "property.view", "property.create", "property.edit", "property.delete",
        "subscription.view", "schedule.view", "schedule.create", "schedule.edit",
        "schedule.delete", "daily_job.view", "daily_job.generate", "daily_job.assign",
        "daily_job.edit", "pickup.view", "pickup.complete", "pickup.mark_missed",
        "dashboard.operations", "report.operations", "report.export",
        "collection.view", "collection.manage", "vehicle.view", "staff.view",
    },
    "Dispatcher": {
        "customer.view", "property.view", "subscription.view", "schedule.view",
        "schedule.create", "schedule.edit", "schedule.delete", "daily_job.view",
        "daily_job.generate", "daily_job.assign", "daily_job.edit", "pickup.view",
        "dashboard.operations", "collection.view", "vehicle.view", "staff.view",
    },
    "Collector": {
        "daily_job.view", "pickup.view", "pickup.complete",
        "pickup.mark_missed", "payment.record",
    },
    "Finance Officer": {
        "customer.view", "invoice.view", "invoice.create", "invoice.edit",
        "invoice.send", "payment.view", "payment.record", "report.finance",
        "report.export",
    },
    "Viewer": {
        "customer.view", "property.view", "subscription.view", "schedule.view",
        "daily_job.view", "pickup.view", "invoice.view", "payment.view",
        "settings.view", "collection.view", "vehicle.view", "staff.view",
        "dashboard.operations", "report.operations", "report.finance",
    },
}

DEFAULT_ROLE_DESCRIPTIONS = {
    "Administrator": "Full access to all company functions",
    "Operations Manager": "Manages customers, properties, schedules and daily operations",
    "Dispatcher": "Plans schedules and dispatches daily work",
    "Collector": "Works assigned pickups and records collections",
    "Finance Officer": "Manages invoices, payments and financial reports",
    "Viewer": "Read-only access to operational modules",
}


@dataclass(frozen=True)
class AccessScope:
    assignment_id: UUID
    role_id: UUID
    role_name: str
    scope_type: str
    scope_id: UUID | None


def ensure_company_default_roles(db: Session, company_id: UUID) -> dict[str, Role]:
    """Create the standard roles for a new tenant without changing existing roles."""
    permissions = permission_catalogue(db)
    by_code = {permission.code: permission for permission in permissions}
    roles: dict[str, Role] = {}
    for role_name, permission_codes in DEFAULT_ROLE_PERMISSIONS.items():
        role = (
            db.query(Role)
            .filter(Role.company_id == company_id, Role.name.ilike(role_name))
            .first()
        )
        if role is None:
            selected = permissions if permission_codes is None else [
                by_code[code] for code in permission_codes if code in by_code
            ]
            role = Role(
                company_id=company_id,
                name=role_name,
                description=DEFAULT_ROLE_DESCRIPTIONS[role_name],
                is_system=True,
                status="Active",
                permissions=selected,
            )
            db.add(role)
            db.flush()
        roles[role_name] = role
    return roles


def active_assignments(db: Session, user: User) -> list[UserRoleAssignment]:
    return (
        db.query(UserRoleAssignment)
        .join(Role, Role.id == UserRoleAssignment.role_id)
        .options(joinedload(UserRoleAssignment.role).joinedload(Role.permissions))
        .filter(
            UserRoleAssignment.user_id == user.id,
            UserRoleAssignment.company_id == user.company_id,
            Role.company_id == user.company_id,
            Role.status == "Active",
        )
        .all()
    )


def permission_catalogue(db: Session) -> list[Permission]:
    return db.query(Permission).order_by(Permission.module, Permission.name).all()


def effective_permission_codes(db: Session, user: User) -> set[str]:
    if user.is_superuser:
        return {permission.code for permission in permission_catalogue(db)}
    return {
        permission.code
        for assignment in active_assignments(db, user)
        for permission in assignment.role.permissions
        if assignment.scope_type == "COMPANY" or permission.code in SCOPED_PERMISSIONS
    }


def user_has_permission(db: Session, user: User, permission_code: str) -> bool:
    return user.is_superuser or permission_code in effective_permission_codes(db, user)


def can_manage_user_credentials(db: Session, actor: User, target: User) -> bool:
    if actor.is_superuser or actor.id == target.id:
        return True
    if target.is_superuser:
        return False
    grantable_permissions = {
        permission.code
        for assignment in active_assignments(db, actor)
        if assignment.scope_type == "COMPANY"
        for permission in assignment.role.permissions
    }
    return effective_permission_codes(db, target) <= grantable_permissions


def permission_scopes(
    db: Session,
    user: User,
    permission_code: str,
) -> list[AccessScope]:
    if user.is_superuser:
        return [
            AccessScope(
                assignment_id=user.id,
                role_id=user.id,
                role_name="Superuser",
                scope_type="COMPANY",
                scope_id=None,
            )
        ]
    scopes: list[AccessScope] = []
    for assignment in active_assignments(db, user):
        if assignment.scope_type != "COMPANY" and permission_code not in SCOPED_PERMISSIONS:
            continue
        if any(permission.code == permission_code for permission in assignment.role.permissions):
            scopes.append(
                AccessScope(
                    assignment_id=assignment.id,
                    role_id=assignment.role_id,
                    role_name=assignment.role.name,
                    scope_type=assignment.scope_type,
                    scope_id=assignment.scope_id,
                )
            )
    return scopes


def user_has_scope(
    db: Session,
    user: User,
    permission_code: str,
    *,
    area_id: UUID | None = None,
    route_id: UUID | None = None,
) -> bool:
    scopes = permission_scopes(db, user, permission_code)
    if any(scope.scope_type == "COMPANY" for scope in scopes):
        return True
    if route_id and any(
        scope.scope_type == "ROUTE" and scope.scope_id == route_id for scope in scopes
    ):
        return True
    return bool(
        area_id
        and any(
            scope.scope_type == "AREA" and scope.scope_id == area_id for scope in scopes
        )
    )


def serialize_effective_access(db: Session, user: User) -> dict[str, object]:
    assignments = active_assignments(db, user)
    permissions = sorted(effective_permission_codes(db, user))
    roles = sorted({assignment.role.name for assignment in assignments})
    if user.is_superuser and "Administrator" not in roles:
        roles.append("Administrator")
    return {
        "roles": roles,
        "permissions": permissions,
        "scopes": [
            {
                "assignment_id": assignment.id,
                "role_id": assignment.role_id,
                "role_name": assignment.role.name,
                "type": assignment.scope_type,
                "id": assignment.scope_id,
            }
            for assignment in assignments
        ],
    }
