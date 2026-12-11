"""One SQL backend for checkpoints, receipts, leases and memory delivery jobs."""

import asyncio
import sqlite3
import threading
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, closing, contextmanager
from pathlib import Path


class RuntimeDatabase:
    def __init__(self, location: str):
        self.postgres = location.startswith(("postgresql://", "postgres://"))
        self.location = location if self.postgres else str(Path(location).resolve())
        if not self.postgres:
            Path(self.location).parent.mkdir(parents=True, exist_ok=True)
        self._stack = ExitStack()
        self._pool = None
        self._lock = threading.Lock()
        self._async_stack = AsyncExitStack()
        self._async_pool = None
        self._async_saver = None
        self._async_pool_lock = asyncio.Lock()
        self._async_saver_lock = asyncio.Lock()
        self._sqlite_connections = asyncio.Semaphore(8)

    @staticmethod
    def _postgres_options():
        from psycopg.rows import dict_row

        return {
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "connect_timeout": 5,
        }

    def pool(self):
        with self._lock:
            if self._pool is None:
                from psycopg_pool import ConnectionPool

                self._pool = self._stack.enter_context(
                    ConnectionPool(
                        self.location,
                        min_size=1,
                        max_size=8,
                        timeout=10,
                        kwargs=self._postgres_options(),
                    )
                )
        return self._pool

    @contextmanager
    def connect(self):
        if self.postgres:
            with self.pool().connection() as connection, connection.transaction():
                wrapper = _PostgresConnection(connection)
                try:
                    yield wrapper
                finally:
                    wrapper.close()
        else:
            with (
                closing(sqlite3.connect(self.location, timeout=10)) as connection,
                connection,
            ):
                yield connection

    def checkpointer(self):
        if self.postgres:
            from langgraph.checkpoint.postgres import PostgresSaver

            saver = PostgresSaver(self.pool())
            with self.pool().connection() as connection:
                connection.execute("SELECT pg_advisory_lock(6014777)")
                try:
                    saver.setup()
                finally:
                    connection.execute("SELECT pg_advisory_unlock(6014777)")
            return saver
        from langgraph.checkpoint.sqlite import SqliteSaver

        connection = self._stack.enter_context(
            closing(
                sqlite3.connect(
                    self.location,
                    check_same_thread=False,
                    timeout=10,
                )
            )
        )
        connection.execute("PRAGMA journal_mode=WAL")
        return SqliteSaver(connection)

    def close(self):
        self._stack.close()

    async def _apool(self):
        async with self._async_pool_lock:
            if self._async_pool is None:
                from psycopg_pool import AsyncConnectionPool

                self._async_pool = await self._async_stack.enter_async_context(
                    AsyncConnectionPool(
                        self.location,
                        min_size=1,
                        max_size=8,
                        timeout=10,
                        kwargs=self._postgres_options(),
                        open=False,
                    )
                )
            return self._async_pool

    @asynccontextmanager
    async def aconnect(self):
        if self.postgres:
            pool = await self._apool()
            async with pool.connection() as connection, connection.transaction():
                async with AsyncExitStack() as cursors:
                    yield _AsyncPostgresConnection(connection, cursors)
        else:
            import aiosqlite

            async with self._sqlite_connections, aiosqlite.connect(self.location, timeout=10) as connection:
                try:
                    yield connection
                    await connection.commit()
                except BaseException:
                    await connection.rollback()
                    raise

    async def acheckpointer(self):
        async with self._async_saver_lock:
            if self._async_saver is None:
                if self.postgres:
                    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
                    from psycopg import AsyncConnection

                    # Closing this dedicated connection also releases the advisory
                    # lock if setup fails or is cancelled during startup.
                    async with await AsyncConnection.connect(self.location, **self._postgres_options()) as connection:
                        await connection.execute("SELECT pg_advisory_lock(6014777)")
                        await AsyncPostgresSaver(connection).setup()
                    self._async_saver = AsyncPostgresSaver(await self._apool())
                else:
                    import aiosqlite
                    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

                    connection = await self._async_stack.enter_async_context(
                        aiosqlite.connect(self.location, timeout=10)
                    )
                    saver = AsyncSqliteSaver(connection)
                    # Set WAL and create checkpoint tables before HTTP requests can race the first initialization.
                    await saver.setup()
                    self._async_saver = saver
            return self._async_saver

    async def aclose(self):
        await self._async_stack.aclose()
        self._async_pool = None
        self._async_saver = None


class _PostgresConnection:
    """The application uses fixed qmark SQL; checkpoints use psycopg directly."""

    def __init__(self, connection):
        self.connection = connection
        self.cursors = []

    def execute(self, sql, parameters=()):
        from psycopg.rows import tuple_row

        cursor = self.connection.cursor(row_factory=tuple_row)
        self.cursors.append(cursor)
        return cursor.execute(sql.replace("?", "%s"), parameters)

    def executescript(self, sql):
        self.execute("SELECT pg_advisory_xact_lock(6014777)")
        for statement in _postgres_statements(sql):
            self.execute(statement)

    def close(self):
        for cursor in self.cursors:
            cursor.close()


class _AsyncPostgresConnection:
    def __init__(self, connection, cursors):
        self.connection = connection
        self.cursors = cursors

    async def execute(self, sql, parameters=()):
        from psycopg.rows import tuple_row

        cursor = await self.cursors.enter_async_context(self.connection.cursor(row_factory=tuple_row))
        return await cursor.execute(sql.replace("?", "%s"), parameters)

    async def executescript(self, sql):
        await self.execute("SELECT pg_advisory_xact_lock(6014777)")
        for statement in _postgres_statements(sql):
            await self.execute(statement)


def _postgres_statements(sql):
    sql = sql.replace(
        "INTEGER PRIMARY KEY AUTOINCREMENT",
        "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
    ).replace(" REAL", " DOUBLE PRECISION")
    return (statement for statement in sql.split(";") if statement.strip())
