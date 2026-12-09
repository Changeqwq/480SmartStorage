"""Small SQLite/MariaDB connection layer for the SmartStorage prototype."""
import sqlite3


class Record(dict):
    """Mapping-style row that also supports SQLite-style numeric indexing."""

    def __init__(self, values):
        super().__init__(values)
        self._columns = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            key = self._columns[key]
        return super().__getitem__(key)


class MariaCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    def _record(self, row):
        return Record(row) if row is not None and isinstance(row, dict) else row

    def fetchone(self):
        return self._record(self._cursor.fetchone())

    def fetchall(self):
        return [self._record(row) for row in self._cursor.fetchall()]


class MariaConnection:
    dialect = 'mariadb'

    def __init__(self, connection, driver):
        self._connection = connection
        self._driver = driver

    def _raise_database_error(self, error):
        if isinstance(error, self._driver.IntegrityError):
            raise sqlite3.IntegrityError(str(error)) from error
        if isinstance(error, self._driver.OperationalError):
            raise sqlite3.OperationalError(str(error)) from error
        raise sqlite3.DatabaseError(str(error)) from error

    def execute(self, statement, parameters=()):
        if statement.strip().upper() == 'BEGIN IMMEDIATE':
            statement = 'START TRANSACTION'
        try:
            cursor = self._connection.cursor(dictionary=True)
            cursor.execute(statement, parameters or ())
            return MariaCursor(cursor)
        except self._driver.Error as error:
            self._raise_database_error(error)

    def executemany(self, statement, parameters):
        try:
            cursor = self._connection.cursor(dictionary=True)
            cursor.executemany(statement, parameters)
            return MariaCursor(cursor)
        except self._driver.Error as error:
            self._raise_database_error(error)

    def executescript(self, script):
        result = None
        for statement in script.split(';'):
            if statement.strip():
                result = self.execute(statement)
        return result

    def commit(self):
        try:
            self._connection.commit()
        except self._driver.Error as error:
            self._raise_database_error(error)

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def connect(database_url):
    """Connect to a local SQLite file or a MariaDB URL."""
    if not database_url or not database_url.startswith(('mariadb://', 'mysql://')):
        connection = sqlite3.connect(database_url, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        return connection

    try:
        import mariadb
    except ImportError as error:
        raise RuntimeError('Install the MariaDB connector with: pip install -r requirements.txt') from error

    uri = database_url.replace('mysql://', 'mariadb://', 1)
    try:
        return MariaConnection(mariadb.connect(uri), mariadb)
    except mariadb.Error as error:
        raise sqlite3.OperationalError(f'Unable to connect to configured MariaDB: {error}') from error


def initialize_auth_schema(connection):
    """Create authentication tables using MariaDB's InnoDB types and keys."""
    connection.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            principal VARCHAR(320) NOT NULL UNIQUE,
            name VARCHAR(80) NOT NULL,
            email VARCHAR(255) NOT NULL,
            password_hash VARCHAR(255),
            role VARCHAR(16) NOT NULL DEFAULT 'student',
            active TINYINT(1) NOT NULL DEFAULT 1
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        CREATE TABLE IF NOT EXISTS sessions (
            token CHAR(64) PRIMARY KEY,
            user_id BIGINT NULL,
            csrf VARCHAR(64) NOT NULL,
            request_id VARCHAR(255),
            relay VARCHAR(128),
            expires BIGINT NOT NULL,
            INDEX idx_sessions_expiry (expires),
            CONSTRAINT fk_sessions_user FOREIGN KEY (user_id) REFERENCES users(id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        CREATE TABLE IF NOT EXISTS consumed_assertions (
            assertion_id VARCHAR(512) PRIMARY KEY,
            expires BIGINT NOT NULL,
            INDEX idx_assertion_expiry (expires)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
        CREATE TABLE IF NOT EXISTS login_attempts (
            `key` CHAR(64) PRIMARY KEY,
            attempts INTEGER NOT NULL,
            expires BIGINT NOT NULL,
            INDEX idx_login_attempts_expiry (expires)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    ''')
    connection.commit()
