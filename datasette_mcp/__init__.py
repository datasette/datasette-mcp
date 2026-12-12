from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Optional, Union
from weakref import WeakKeyDictionary

from datasette import hookimpl
from datasette.database import QueryInterrupted, Results
from datasette.resources import DatabaseResource, QueryResource
from datasette.stored_queries import StoredQuery
from datasette.plugins import pm
from datasette.utils import (
    InvalidSql,
    derive_named_parameters,
    sqlite3,
    tilde_decode,
    tilde_encode,
    validate_sql_select,
)
from datasette.utils.asgi import Forbidden, Request
from datasette.views.database import MagicParameters
from datasette.write_sql import QueryWriteRejected
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import TypedDict

from . import hookspecs

if TYPE_CHECKING:
    from datasette.app import Datasette
    from datasette.database import Database

pm.add_hookspecs(hookspecs)


class DatabaseList(TypedDict):
    databases: list[str]


class DatabaseSchema(BaseModel):
    database: str
    sql_schema: str = Field(alias="schema")

    model_config = ConfigDict(populate_by_name=True)


class BlobValue(TypedDict):
    base64: str


CellValue = Union[str, int, float, bool, None, BlobValue]
RowValue = dict[str, CellValue]


class QueryResults(TypedDict):
    database: str
    columns: list[str]
    rows: list[RowValue]
    truncated: bool


class StoredQueryInfo(TypedDict):
    database: str
    name: str
    title: Optional[str]
    description: Optional[str]
    sql: Optional[str]
    parameters: list[str]
    write: bool
    private: bool


class StoredQueryList(TypedDict):
    queries: list[StoredQueryInfo]
    next_cursor: Optional[str]


class StoredQueryWriteResult(TypedDict):
    database: str
    query: str
    message: str
    rows_affected: Optional[int]


ParameterValue = Union[str, int, float, None]


@dataclass
class _MCPState:
    server: MCPServer
    app: Any


READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    open_world_hint=False,
)

WRITE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)

PLUGIN_NAME = "datasette-mcp"

# The largest page Datasette.list_queries() will return
MAX_QUERIES_PAGE_SIZE = 1000

_states: WeakKeyDictionary[Datasette, _MCPState] = WeakKeyDictionary()


def create_mcp_server(datasette: Datasette) -> MCPServer:
    """Create the extensible MCP server for a Datasette instance."""
    instructions = (
        "Call list_databases, then get_database_schema for the selected "
        "database, then execute_sql to answer questions."
    )
    if _stored_queries_enabled(datasette):
        instructions += (
            " Call list_stored_queries to find stored queries, then run "
            "them with execute_stored_query or, for queries marked as write, "
            "execute_writable_stored_query."
        )
    server = MCPServer("datasette", instructions=instructions)
    pm.hook.register_mcp_tools(datasette=datasette, mcp=server)
    return server


def _stored_queries_enabled(datasette: Datasette) -> bool:
    config = datasette.plugin_config(PLUGIN_NAME) or {}
    # canned_queries is the name this setting had before datasette-mcp 0.5
    return bool(config.get("stored_queries") or config.get("canned_queries"))


@hookimpl
def register_mcp_tools(datasette: Datasette, mcp: MCPServer) -> None:
    """Register datasette-mcp's default tools."""

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def list_databases(ctx: Context) -> DatabaseList:
        """List the databases available in this Datasette instance."""
        actor = _actor_from_context(ctx)
        return {"databases": await _visible_database_names(datasette, actor)}

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_database_schema(database: str, ctx: Context) -> DatabaseSchema:
        """Return the complete SQL schema for a database."""
        db, _ = await _get_visible_database(datasette, ctx, database)
        results = await db.execute(
            """
            select type, name, sql
            from sqlite_schema
            where sql is not null
            order by
                case type
                    when 'table' then 0
                    when 'index' then 1
                    when 'view' then 2
                    when 'trigger' then 3
                    else 4
                end,
                name
            """
        )
        statements = []
        for row in results.rows:
            statement = row["sql"].rstrip()
            if not statement.endswith(";"):
                statement += ";"
            statements.append(statement)
        return DatabaseSchema(
            database=database,
            schema="\n".join(statements),
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def execute_sql(database: str, sql: str, ctx: Context) -> QueryResults:
        """Execute one read-only SQL statement and return column-keyed rows."""
        db, actor = await _get_visible_database(datasette, ctx, database)
        if not await _database_permission_allowed(
            datasette,
            actor,
            "execute-sql",
            database,
        ):
            raise ToolError(
                f"You do not have permission to execute SQL against database "
                f"{database!r}."
            )
        results = await _execute_read_only_sql(db, sql)
        return _query_results(database, results)

    if _stored_queries_enabled(datasette):
        _register_stored_query_tools(datasette, mcp)


def _register_stored_query_tools(datasette: Datasette, mcp: MCPServer) -> None:
    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def list_stored_queries(
        ctx: Context,
        database: Optional[str] = None,
        search: Optional[str] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_QUERIES_PAGE_SIZE)] = 50,
        cursor: Optional[str] = None,
    ) -> StoredQueryList:
        """List the stored queries available to you, one page at a time.

        Pass a database name to list only that database's queries, and search
        to find queries whose name, title, description or SQL contains that
        text. If next_cursor is not null there are more queries: call this
        tool again with the same database and search and that value as cursor.

        Each query lists the parameters it accepts. Queries with write=true
        change data and must be run with execute_writable_stored_query; all
        others are run with execute_stored_query. Queries with private=true
        are only visible to you.
        """
        actor = _actor_from_context(ctx)
        await datasette.invoke_startup()
        visible_databases = await _visible_database_names(datasette, actor)
        if database is not None:
            if database not in visible_databases:
                raise ToolError(
                    f"Database {database!r} does not exist or is not available."
                )
            page = await datasette.list_queries(
                database, actor=actor, limit=limit, cursor=cursor, q=search or None
            )
            stored_queries, next_cursor = page.queries, page.next
        else:
            stored_queries, next_cursor = await _queries_across_databases(
                datasette, actor, visible_databases, search, limit, cursor
            )
        queries: list[StoredQueryInfo] = []
        for query in stored_queries:
            db = datasette.databases[query.database]
            queries.append(
                {
                    "database": query.database,
                    "name": query.name,
                    "title": query.title,
                    "description": query.description,
                    "sql": None if query.hide_sql else query.sql,
                    "parameters": await _stored_query_parameters(db, query),
                    "write": query.is_write,
                    "private": query.is_private,
                }
            )
        return {"queries": queries, "next_cursor": next_cursor}

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def execute_stored_query(
        database: str,
        query: str,
        ctx: Context,
        parameters: Optional[dict[str, ParameterValue]] = None,
    ) -> QueryResults:
        """Run a read-only stored query and return column-keyed rows.

        Use list_stored_queries to find query names and the parameters each
        one accepts. Missing parameters are treated as empty strings.
        """
        db, stored_query = await _get_stored_query_for_execution(
            datasette, ctx, database, query, write=False
        )
        params = await _stored_query_params(
            datasette, ctx, db, stored_query, parameters
        )
        with _sql_errors_as_tool_errors():
            results = await db.execute(
                stored_query.sql,
                params,
                truncate=True,
                log_sql_errors=False,
            )
        return _query_results(database, results)

    @mcp.tool(annotations=WRITE_ANNOTATIONS)
    async def execute_writable_stored_query(
        database: str,
        query: str,
        ctx: Context,
        parameters: Optional[dict[str, ParameterValue]] = None,
    ) -> StoredQueryWriteResult:
        """Run a writable stored query, which can change data in the database.

        Only queries listed by list_stored_queries with write=true can be run
        with this tool. Missing parameters are treated as empty strings.
        """
        db, stored_query = await _get_stored_query_for_execution(
            datasette, ctx, database, query, write=True
        )
        if not db.is_mutable:
            raise ToolError(f"Database {database!r} is immutable.")
        params = await _stored_query_params(
            datasette, ctx, db, stored_query, parameters
        )
        try:
            cursor = await db.execute_write(
                stored_query.sql, params, request=_datasette_request(ctx)
            )
        except (QueryInterrupted, sqlite3.DatabaseError, sqlite3.Warning) as ex:
            raise ToolError(stored_query.on_error_message or str(ex)) from None
        rows_affected = None if cursor.rowcount == -1 else cursor.rowcount
        message = None
        if stored_query.on_success_message_sql:
            try:
                first = (
                    await db.execute(stored_query.on_success_message_sql, params)
                ).first()
                if first:
                    message = first[0]
            except (QueryInterrupted, sqlite3.DatabaseError, sqlite3.Warning) as ex:
                message = f"Error running on_success_message_sql: {ex}"
        if not message:
            if stored_query.on_success_message:
                message = stored_query.on_success_message
            elif rows_affected is None:
                message = "Query executed"
            else:
                message = "Query executed, {} row{} affected".format(
                    rows_affected, "" if rows_affected == 1 else "s"
                )
        return {
            "database": database,
            "query": query,
            "message": str(message),
            "rows_affected": rows_affected,
        }


def _get_state(datasette: Datasette) -> _MCPState:
    state = _states.get(datasette)
    if state is None:
        server = create_mcp_server(datasette)
        app = server.streamable_http_app(
            streamable_http_path="/",
            json_response=True,
            host="0.0.0.0",
        )
        state = _MCPState(server=server, app=app)
        _states[datasette] = state
    return state


@hookimpl
def register_routes(datasette: Datasette) -> list[tuple[str, Any]]:
    """Register the Streamable HTTP endpoint at /-/mcp."""
    state = _get_state(datasette)

    async def mcp_route(scope: dict[str, Any], receive: Any, send: Any) -> None:
        mcp_scope = dict(scope, path="/", raw_path=b"/")
        await state.app(mcp_scope, receive, send)

    return [(r"/-/mcp$", mcp_route)]


@hookimpl
def asgi_wrapper(datasette: Datasette) -> Any:
    """Run the MCP session manager for the Datasette ASGI lifespan."""
    state = _get_state(datasette)

    def wrap(app: Any) -> Any:
        async def run(scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope["type"] == "lifespan":
                async with state.server.session_manager.run():
                    await app(scope, receive, send)
            else:
                await app(scope, receive, send)

        return run

    return wrap


@hookimpl
def skip_csrf(datasette: Datasette, scope: dict[str, Any]) -> bool:
    """Exempt MCP's unsafe HTTP methods from Datasette's form CSRF check."""
    return scope.get("method") in {"POST", "DELETE"} and scope.get(
        "path"
    ) == datasette.urls.path(
        "/-/mcp",
    )


def _actor_from_context(ctx: Context) -> dict[str, Any] | None:
    request = ctx.request_context.request
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return None
    actor = scope.get("actor")
    return actor if isinstance(actor, dict) else None


async def _database_permission_allowed(
    datasette: Datasette,
    actor: dict[str, Any] | None,
    action: str,
    database: str,
) -> bool:
    await datasette.invoke_startup()
    return await datasette.allowed(
        action=action,
        resource=DatabaseResource(database),
        actor=actor,
    )


async def _get_visible_database(
    datasette: Datasette,
    ctx: Context,
    database: str,
) -> tuple[Database, dict[str, Any] | None]:
    actor = _actor_from_context(ctx)
    if database == "_internal" or database not in datasette.databases:
        raise ToolError(f"Database {database!r} does not exist or is not available.")
    if not await _database_permission_allowed(
        datasette,
        actor,
        "view-database",
        database,
    ):
        raise ToolError(f"Database {database!r} does not exist or is not available.")
    return datasette.databases[database], actor


async def _visible_database_names(
    datasette: Datasette,
    actor: dict[str, Any] | None,
) -> list[str]:
    databases = []
    for name in sorted(datasette.databases):
        if name == "_internal":
            continue
        if await _database_permission_allowed(
            datasette,
            actor,
            "view-database",
            name,
        ):
            databases.append(name)
    return databases


async def _execute_read_only_sql(
    database: Database,
    sql: str,
) -> Results:
    with _sql_errors_as_tool_errors():
        validate_sql_select(sql)
        return await database.execute(
            sql,
            truncate=True,
            log_sql_errors=False,
        )


@contextmanager
def _sql_errors_as_tool_errors() -> Iterator[None]:
    try:
        yield
    except InvalidSql as ex:
        raise ToolError(str(ex)) from None
    except QueryInterrupted:
        raise ToolError("SQL query exceeded the configured time limit.") from None
    except (sqlite3.DatabaseError, sqlite3.Warning) as ex:
        raise ToolError(f"SQL error: {ex}") from None


def _query_results(database: str, results: Results) -> QueryResults:
    columns = list(results.columns.names)
    rows = [
        {column: _serialize_cell(value) for column, value in zip(columns, row)}
        for row in results.rows
    ]
    return {
        "database": database,
        "columns": columns,
        "rows": rows,
        "truncated": results.truncated,
    }


async def _queries_across_databases(
    datasette: Datasette,
    actor: dict[str, Any] | None,
    visible_databases: list[str],
    search: str | None,
    limit: int,
    cursor: str | None,
) -> tuple[list[StoredQuery], str | None]:
    """Page through visible databases in name order, then by query within each."""
    # view-query does not imply view-database. A global Datasette cursor can
    # contain a hidden database, query name and title, even if we drop the row.
    encoded_database, _, query_cursor = (cursor or "").partition(",")
    start_database = tilde_decode(encoded_database)
    queries: list[StoredQuery] = []
    for name in visible_databases:
        if name < start_database:
            continue
        remaining = limit - len(queries)
        page = await datasette.list_queries(
            name,
            actor=actor,
            limit=remaining or 1,
            cursor=(query_cursor or None) if name == start_database else None,
            q=search or None,
        )
        if not page.queries:
            continue
        if not remaining:
            # The previous database filled the page exactly. Resume at the
            # start of the next visible database with a matching query.
            return queries, f"{tilde_encode(name)},"
        queries.extend(page.queries)
        if page.next:
            return queries, f"{tilde_encode(name)},{page.next}"
    return queries, None


async def _stored_query_visible(
    datasette: Datasette,
    actor: dict[str, Any] | None,
    database: str,
    name: str,
) -> bool:
    return await datasette.allowed(
        action="view-query",
        resource=QueryResource(database=database, query=name),
        actor=actor,
    )


async def _get_stored_query_for_execution(
    datasette: Datasette,
    ctx: Context,
    database: str,
    name: str,
    write: bool,
) -> tuple[Database, StoredQuery]:
    """Find a stored query and check this actor may execute it."""
    db, actor = await _get_visible_database(datasette, ctx, database)
    await datasette.invoke_startup()
    query = await datasette.get_query(database, name)
    if query is None or not await _stored_query_visible(
        datasette, actor, database, name
    ):
        raise ToolError(
            f"Stored query {name!r} does not exist or is not available in "
            f"database {database!r}."
        )
    if write and not query.is_write:
        raise ToolError(
            f"Stored query {name!r} is read-only; use execute_stored_query."
        )
    if query.is_write and not write:
        raise ToolError(
            f"Stored query {name!r} writes data; use execute_writable_stored_query."
        )
    if not query.is_trusted:
        await _ensure_untrusted_query_allowed(datasette, actor, database, query)
    return db, query


async def _ensure_untrusted_query_allowed(
    datasette: Datasette,
    actor: dict[str, Any] | None,
    database: str,
    query: StoredQuery,
) -> None:
    """Apply Datasette's SQL permissions to untrusted stored queries."""

    action = "execute-write-sql" if query.is_write else "execute-sql"
    if not await _database_permission_allowed(datasette, actor, action, database):
        raise ToolError(
            f"You do not have permission to run stored query {query.name!r}."
        )
    if query.is_write:
        try:
            await datasette.ensure_query_write_permissions(
                database, query.sql, actor=actor
            )
        except (Forbidden, QueryWriteRejected) as ex:
            raise ToolError(str(ex)) from None


async def _stored_query_parameters(db: Database, query: StoredQuery) -> list[str]:
    """The parameters a caller can supply, excluding magic parameters."""
    parameters = query.parameters or await derive_named_parameters(db, query.sql)
    return [p for p in parameters if not p.startswith("_")]


async def _stored_query_params(
    datasette: Datasette,
    ctx: Context,
    db: Database,
    query: StoredQuery,
    supplied: dict[str, ParameterValue] | None,
) -> dict[str, Any]:
    try:
        supplied = supplied or {}
        allowed = await _stored_query_parameters(db, query)
        unknown = sorted(set(supplied) - set(allowed))
        if unknown:
            raise ToolError(
                "Unknown parameters for stored query {!r}: {}. Accepted parameters: "
                "{}.".format(
                    query.name,
                    ", ".join(unknown),
                    ", ".join(allowed) or "none",
                )
            )
        params = {name: supplied.get(name, "") for name in allowed}
        magic_params = MagicParameters(
            query.sql, params, _datasette_request(ctx), datasette
        )
        await magic_params.execute_params()
        return magic_params
    except ToolError:
        raise
    except Exception as ex:
        error_description = type(ex).__name__
        if isinstance(ex, KeyError) and ex.args:
            error_description += f" for key {ex.args[0]!r}"
        raise ToolError(
            f"Unexpected {error_description} while preparing parameters for "
            f"stored query {query.name!r} in database {query.database!r}. "
            "The query was not executed."
        ) from None


def _datasette_request(ctx: Context) -> Request:
    """A Datasette Request for the MCP HTTP request, used by magic parameters."""
    request = ctx.request_context.request
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/-/mcp",
            "query_string": b"",
            "headers": [],
        }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _serialize_cell(value: object) -> CellValue:
    if isinstance(value, bytes):
        return {"base64": base64.b64encode(value).decode("ascii")}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
