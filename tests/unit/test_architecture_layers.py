import ast
from pathlib import Path

from app.core.exceptions import (
    AppException,
    EmailAlreadyExistsException,
    ForbiddenException,
    InvalidCredentialsException,
    UnauthorizedException,
)

APP_ROOT = Path(__file__).resolve().parents[2] / "app"


def _iter_python_files(subdir: str) -> list[Path]:
    return sorted((APP_ROOT / subdir).rglob("*.py"))


def _collect_imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.add(node.module)
                for alias in node.names:
                    modules.add(f"{node.module}.{alias.name}")
    return modules


def _has_prefix(modules: set[str], forbidden: tuple[str, ...]) -> list[str]:
    hits: list[str] = []
    for mod in sorted(modules):
        for prefix in forbidden:
            if mod == prefix or mod.startswith(f"{prefix}."):
                hits.append(mod)
                break
    return hits


def test_core_layer_has_no_fastapi_or_upper_layer_imports():
    forbidden = (
        "fastapi",
        "starlette",
        "app.api",
        "app.services",
        "app.repositories",
        "app.schemas",
        "app.tasks",
        "app.db",
        "app.ml",
    )
    for py_file in _iter_python_files("core"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.name} leaks forbidden imports: {hits}"


def test_services_layer_has_no_fastapi_or_api_imports():
    forbidden = ("fastapi", "starlette", "app.api", "app.tasks")
    for py_file in _iter_python_files("services"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.name} leaks forbidden imports: {hits}"


def test_repositories_layer_has_no_upper_layer_imports():
    forbidden = ("fastapi", "starlette", "app.api", "app.services", "app.tasks")
    for py_file in _iter_python_files("repositories"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.name} leaks forbidden imports: {hits}"


def test_schemas_layer_has_no_db_or_transport_imports():
    forbidden = (
        "fastapi",
        "starlette",
        "sqlalchemy",
        "app.api",
        "app.services",
        "app.repositories",
        "app.db",
        "app.tasks",
    )
    for py_file in _iter_python_files("schemas"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.name} leaks forbidden imports: {hits}"


def test_api_routers_do_not_execute_direct_sql_queries():
    forbidden = (
        "sqlalchemy.select",
        "sqlalchemy.insert",
        "sqlalchemy.update",
        "sqlalchemy.delete",
        "sqlalchemy.text",
    )
    for py_file in _iter_python_files("api"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.name} executes direct SQL: {hits}"


def test_tasks_layer_has_no_direct_sqlalchemy_queries():
    forbidden = (
        "sqlalchemy.select",
        "sqlalchemy.insert",
        "sqlalchemy.update",
        "sqlalchemy.delete",
        "sqlalchemy.desc",
        "sqlalchemy.func",
        "sqlalchemy.orm.selectinload",
    )
    for py_file in _iter_python_files("tasks"):
        hits = _has_prefix(_collect_imported_modules(py_file), forbidden)
        assert not hits, f"{py_file.name} runs direct SQL instead of repository: {hits}"


def test_no_module_level_logging_basic_config_in_app():
    """Ensure logging.basicConfig() is never called at import time (only inside __main__ or lifespan)."""
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for stmt in tree.body:
            if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
                continue
            func = stmt.value.func
            is_attr = isinstance(func, ast.Attribute) and func.attr == "basicConfig"
            is_name = isinstance(func, ast.Name) and func.id == "basicConfig"
            if is_attr or is_name:
                raise AssertionError(
                    f"Top-level logging.basicConfig() found in {py_file.relative_to(APP_ROOT)}"
                )


def test_auth_and_forbidden_exceptions_live_in_core_exceptions():
    assert issubclass(EmailAlreadyExistsException, AppException)
    assert issubclass(InvalidCredentialsException, AppException)
    assert issubclass(UnauthorizedException, AppException)
    assert issubclass(ForbiddenException, AppException)

    exc = ForbiddenException("Доступ запрещён")
    assert exc.status_code == 403
    assert exc.code == "FORBIDDEN"
    assert exc.message == "Доступ запрещён"


def test_schemas_have_no_mutable_list_or_dict_defaults():
    """Ensure Pydantic models use Field(default_factory=...) instead of mutable defaults."""
    mutable_nodes = (ast.List, ast.Dict, ast.Set)
    for py_file in _iter_python_files("schemas"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if not isinstance(stmt, ast.AnnAssign) or stmt.value is None:
                    continue
                if isinstance(stmt.value, mutable_nodes):
                    raise AssertionError(
                        f"Mutable default in {py_file.name}:{stmt.lineno} ({node.name})"
                    )
                if isinstance(stmt.value, ast.Call):
                    func = stmt.value.func
                    is_field = (isinstance(func, ast.Name) and func.id == "Field") or (
                        isinstance(func, ast.Attribute) and func.attr == "Field"
                    )
                    if is_field:
                        if stmt.value.args and isinstance(stmt.value.args[0], mutable_nodes):
                            raise AssertionError(
                                f"Mutable Field(...) default in {py_file.name}:{stmt.lineno} ({node.name})"
                            )
                        for kw in stmt.value.keywords:
                            if kw.arg == "default" and isinstance(kw.value, mutable_nodes):
                                raise AssertionError(
                                    f"Mutable Field(default=...) in {py_file.name}:{stmt.lineno} ({node.name})"
                                )

