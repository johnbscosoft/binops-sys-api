import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.api.responses import success_response
from app.database import get_db
from app.features.collection.models import CollectionArea, CollectionRoute
from app.features.users.authorization import SCOPED_PERMISSIONS, active_assignments, serialize_effective_access
from app.features.users.model import AuthorizationAuditLog, Permission, Role, User, UserRoleAssignment
from app.features.users.router import find_company_user_or_404, require_company_permission, require_user_view

router = APIRouter(prefix="/rbac", tags=["role based access control"])
DbSession = Annotated[Session, Depends(get_db)]
RoleViewer = Annotated[User, Depends(require_company_permission("role.view"))]
RoleManager = Annotated[User, Depends(require_company_permission("role.manage"))]
UserViewer = Annotated[User, Depends(require_user_view)]
UserManager = Annotated[User, Depends(require_company_permission("user.manage"))]


class RolePayload(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]
    description: str | None = Field(default=None, max_length=500)
    status: Literal["Active", "Inactive"] = "Active"
    permission_ids: list[UUID] = Field(default_factory=list)


class AssignmentPayload(BaseModel):
    role_id: UUID
    scope_type: Literal["COMPANY", "AREA", "ROUTE"] = "COMPANY"
    scope_id: UUID | None = None


def serialize_permission(permission: Permission) -> dict[str, object]:
    return {
        "id": permission.id,
        "code": permission.code,
        "module": permission.module,
        "name": permission.name,
        "description": permission.description,
    }


def serialize_role(role: Role) -> dict[str, object]:
    return {
        "id": role.id,
        "company_id": role.company_id,
        "name": role.name,
        "description": role.description,
        "status": role.status,
        "is_system": role.is_system,
        "permissions": [serialize_permission(permission) for permission in role.permissions],
        "permission_ids": [permission.id for permission in role.permissions],
        "permission_count": len(role.permissions),
        "user_count": len({assignment.user_id for assignment in role.assignments}),
        "created_at": role.created_at,
        "updated_at": role.updated_at,
    }


def company_role(db: Session, company_id: UUID, role_id: UUID, *, lock: bool = False) -> Role:
    query = db.query(Role).filter_by(company_id=company_id, id=role_id)
    role = (query.with_for_update() if lock else query).first()
    if role is None:
        raise HTTPException(404, "Role not found")
    return role


def check_role_permissions(
    db: Session, actor: User, permissions: list[Permission], *,
    area_id: UUID | None = None, route_id: UUID | None = None,
) -> None:
    if actor.is_superuser:
        return
    actor_permissions = set()
    for assignment in active_assignments(db, actor):
        if assignment.scope_type == "COMPANY":
            actor_permissions.update(permission.code for permission in assignment.role.permissions)
        elif (
            assignment.scope_type == "AREA" and area_id is not None and assignment.scope_id == area_id
            or assignment.scope_type == "ROUTE" and route_id is not None and assignment.scope_id == route_id
        ):
            actor_permissions.update(
                permission.code for permission in assignment.role.permissions if permission.code in SCOPED_PERMISSIONS
            )
    if any(permission.code not in actor_permissions for permission in permissions):
        raise HTTPException(403, "You can only manage roles containing permissions you hold at this scope.")


def assignment_scope(
    db: Session, company_id: UUID, scope_type: str, scope_id: UUID | None, *,
    removing: bool = False,
) -> tuple[UUID | None, UUID | None]:
    if scope_type == "COMPANY":
        if scope_id is not None:
            raise HTTPException(422, "Company scope does not take a scope ID.")
        return None, None
    if scope_type == "AREA":
        area = db.query(CollectionArea).filter_by(id=scope_id, company_id=company_id).first()
        if area is not None:
            return area.id, None
    elif scope_type == "ROUTE":
        route = db.query(CollectionRoute).filter_by(id=scope_id, company_id=company_id).first()
        if route is not None:
            return route.area_id, route.id
    if removing:
        # Company-wide managers can also clean up assignments to deleted areas or routes.
        return None, None
    raise HTTPException(422, "Select a collection area or route in your company.")


def log_change(
    db: Session, actor: User, action: str, target_type: str, target_id: UUID, **details: object,
) -> None:
    db.add(AuthorizationAuditLog(
        company_id=actor.company_id,
        actor_user_id=actor.id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        details=json.dumps(details, default=str),
    ))


def commit_change(db: Session, conflict_message: str) -> None:
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(409, conflict_message) from error


@router.get("/permissions")
def list_permissions(_: RoleViewer, db: DbSession) -> dict[str, object]:
    permissions = db.query(Permission).order_by(Permission.module, Permission.name).all()
    return {
        **success_response([serialize_permission(permission) for permission in permissions]),
        "supported_assignment_scopes": ["COMPANY", "AREA", "ROUTE"],
    }


@router.get("/roles")
def list_roles(actor: RoleViewer, db: DbSession) -> dict[str, object]:
    roles = (
        db.query(Role)
        .options(selectinload(Role.permissions), selectinload(Role.assignments))
        .filter_by(company_id=actor.company_id)
        .order_by(Role.name)
        .all()
    )
    return success_response([serialize_role(role) for role in roles])


@router.get("/roles/{role_id}")
def get_role(role_id: UUID, actor: RoleViewer, db: DbSession) -> dict[str, object]:
    return success_response(serialize_role(company_role(db, actor.company_id, role_id)))


def save_role(db: Session, actor: User, role: Role, payload: RolePayload, *, creating: bool) -> dict[str, object]:
    matches = db.query(Role.id).filter(
        Role.company_id == actor.company_id, func.lower(Role.name) == payload.name.lower(),
    )
    if not creating:
        matches = matches.filter(Role.id != role.id)
    if matches.first():
        raise HTTPException(409, "A role with this name already exists")

    requested_ids = set(payload.permission_ids)
    permissions = db.query(Permission).filter(Permission.id.in_(requested_ids)).all()
    if len(permissions) != len(requested_ids):
        raise HTTPException(422, "One or more permissions are invalid")
    check_role_permissions(db, actor, [*role.permissions, *permissions])

    role.name = payload.name
    role.description = payload.description
    role.status = payload.status
    role.permissions = permissions
    if creating:
        db.add(role)
    else:
        role.updated_at = func.now()

    action = "role.created" if creating else "role.updated"
    try:
        db.flush()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(409, "A role with this name already exists") from error
    log_change(db, actor, action, "role", role.id, **payload.model_dump())
    commit_change(db, "The role could not be saved")
    return success_response(serialize_role(role))


@router.post("/roles", status_code=201)
def create_role(payload: RolePayload, actor: RoleManager, db: DbSession) -> dict[str, object]:
    return save_role(db, actor, Role(company_id=actor.company_id), payload, creating=True)


@router.put("/roles/{role_id}")
def update_role(role_id: UUID, payload: RolePayload, actor: RoleManager, db: DbSession) -> dict[str, object]:
    role = company_role(db, actor.company_id, role_id, lock=True)
    return save_role(db, actor, role, payload, creating=False)


@router.delete("/roles/{role_id}")
def delete_role(role_id: UUID, actor: RoleManager, db: DbSession) -> dict[str, object]:
    role = company_role(db, actor.company_id, role_id, lock=True)
    check_role_permissions(db, actor, role.permissions)
    if role.is_system:
        raise HTTPException(409, "Built-in roles cannot be deleted.")
    if role.assignments:
        raise HTTPException(409, "Remove this role from users before deleting it.")
    log_change(db, actor, "role.deleted", "role", role.id, name=role.name)
    db.delete(role)
    commit_change(db, "The role could not be deleted")
    return success_response(message="Role deleted successfully")


@router.get("/users/{user_id}/assignments")
def list_assignments(user_id: UUID, actor: UserViewer, db: DbSession) -> dict[str, object]:
    target = find_company_user_or_404(db, user_id, actor.company_id)
    return success_response(serialize_effective_access(db, target))


@router.post("/users/{user_id}/assignments", status_code=201)
def assign_role(user_id: UUID, payload: AssignmentPayload, actor: UserManager, db: DbSession) -> dict[str, object]:
    target = find_company_user_or_404(db, user_id, actor.company_id)
    role = company_role(db, actor.company_id, payload.role_id, lock=True)
    if role.status != "Active":
        raise HTTPException(422, "Only active roles can be assigned")
    area_id, route_id = assignment_scope(db, actor.company_id, payload.scope_type, payload.scope_id)
    check_role_permissions(db, actor, role.permissions, area_id=area_id, route_id=route_id)

    filters = dict(
        user_id=target.id, role_id=role.id, company_id=actor.company_id,
        scope_type=payload.scope_type, scope_id=payload.scope_id,
    )
    duplicate = db.query(UserRoleAssignment.id).filter_by(**filters).first()
    if duplicate:
        raise HTTPException(409, "This role and scope are already assigned")

    db.add(UserRoleAssignment(**filters, assigned_by=actor.id))
    log_change(db, actor, "user_role.assigned", "user", target.id, **payload.model_dump())
    commit_change(db, "This role and scope are already assigned")
    return success_response(serialize_effective_access(db, target), message="Role assigned successfully")


@router.delete("/users/{user_id}/assignments/{assignment_id}")
def remove_assignment(user_id: UUID, assignment_id: UUID, actor: UserManager, db: DbSession) -> dict[str, object]:
    target = find_company_user_or_404(db, user_id, actor.company_id)
    assignment = db.query(UserRoleAssignment).filter_by(
        id=assignment_id, user_id=target.id, company_id=actor.company_id,
    ).first()
    if assignment is None:
        raise HTTPException(404, "Role assignment not found")
    role = company_role(db, actor.company_id, assignment.role_id, lock=True)
    area_id, route_id = assignment_scope(
        db, actor.company_id, assignment.scope_type, assignment.scope_id, removing=True,
    )
    check_role_permissions(db, actor, role.permissions, area_id=area_id, route_id=route_id)
    log_change(db, actor, "user_role.removed", "user", target.id, assignment_id=assignment.id, role_id=role.id)
    db.delete(assignment)
    commit_change(db, "The role assignment could not be removed")
    return success_response(serialize_effective_access(db, target), message="Role removed successfully")
