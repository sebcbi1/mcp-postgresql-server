#!/usr/bin/env python3

"""
PostgreSQL Database Connection Library 🔗

Shared database connection and query execution utilities for MCP PostgreSQL tools.
Provides connection pooling, query execution, and configuration management.

@author sebcbi1
"""

import os
import time
import re
from urllib.parse import urlparse
from typing import Any, Dict, List, Optional, Union

try:
    import psycopg2
    from psycopg2 import pool
    from psycopg2.extras import RealDictCursor
except ImportError:
    print("❌ psycopg2 is required. Install it with: pip install psycopg2-binary")
    raise ImportError("psycopg2-binary is required")

try:
    from dotenv import load_dotenv
except ImportError:
    print("❌ python-dotenv is required. Install it with: pip install python-dotenv")
    raise ImportError("python-dotenv is required")

try:
    from project_utils import get_project_path_as_path
except ImportError:
    print("❌ Failed to import project utilities. Make sure project_utils.py is in the same directory.")
    raise ImportError("project_utils is required")

# Import logging configuration
try:
    from logging_config import get_logger
    logger = get_logger("db-connection")
except ImportError:
    # Fallback to basic logging if logging_config is not available
    import logging
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger("db-connection")

def load_project_dotenv(override: bool = False):
    """
    Load .env file from the project directory.
    
    Args:
        override: If True, override existing environment variables.
                 If False, only set variables that don't already exist.
    """
    # Use project_utils to get the correct project path
    project_path = get_project_path_as_path()
    env_file = project_path / '.env'
    
    if env_file.exists():
        load_dotenv(str(env_file), override=override)
    else:
        # Fallback to current directory
        load_dotenv(override=override)

# Load initial environment on module import
load_project_dotenv()


class ReadOnlyViolation(Exception):
    """Raised when a query is refused in read-only mode"""


_DOLLAR_TAG = re.compile(r'\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*)?\$')


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in '_$'


def _continues_word(sql: str, i: int) -> bool:
    """True if sql[i] is glued to an identifier before it. Refuses when that word is a number or
    parameter ($1), because PostgreSQL versions split such tokens differently."""
    j = i
    while j > 0 and _is_ident_char(sql[j - 1]):
        j -= 1
    if j == i:
        return False
    if not (sql[j].isalpha() or sql[j] == '_'):
        raise ReadOnlyViolation("Ambiguous token after a number or parameter is not allowed in read-only mode.")
    return True


def blank_literals_and_comments(sql: str) -> str:
    """
    Replace string literals, quoted identifiers, dollar-quoted bodies and comments with a space,
    following PostgreSQL's lexer, so keyword and ';' checks only see SQL code.
    Raises ReadOnlyViolation on anything left unterminated.
    """
    out = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith('--', i):
            end = sql.find('\n', i)
            i = n if end == -1 else end
        elif sql.startswith('/*', i):
            depth, i = 1, i + 2  # PostgreSQL block comments nest
            while depth:
                if i >= n:
                    raise ReadOnlyViolation("Unterminated block comment.")
                if sql.startswith('/*', i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith('*/', i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        elif c in ("'", '"'):
            # Backslash escapes only in E'...' strings, where the E starts a token
            backslash = c == "'" and i > 0 and sql[i - 1] in 'eE' and not _continues_word(sql, i - 1)
            i += 1
            while True:
                if i >= n:
                    raise ReadOnlyViolation("Unterminated quoted string or identifier.")
                if backslash and sql[i] == '\\':
                    i += 2
                elif sql[i] == c:
                    if sql.startswith(c, i + 1):  # doubled quote is an escaped quote
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
        elif c == '$' and not _continues_word(sql, i) and (tag := _DOLLAR_TAG.match(sql, i)):
            end = sql.find(tag.group(0), tag.end())
            if end == -1:
                raise ReadOnlyViolation("Unterminated dollar-quoted string.")
            i = end + len(tag.group(0))
        else:
            out.append(c)
            i += 1
            continue
        out.append(' ')
    return ''.join(out)


class DatabaseConfig:
    """Database configuration management"""
    
    def __init__(self):
        self._config = None
    
    def load_config(self, database_url: Optional[str] = None) -> Dict[str, Any]:
        """
        Loads database configuration from a given URI or environment variable.
        Args:
            database_url: Optional PostgreSQL URI.
        Returns: Database configuration dictionary
        """
        if self._config:
            return self._config

        if database_url is None:
            database_url = os.getenv('MCP_POSTGRESQL_DATABASE')
        
        if not database_url:
            raise ValueError(
                'No database URI provided and MCP_POSTGRESQL_DATABASE environment variable is not set.'
            )
        
        # Parse PostgreSQL URI
        try:
            parsed = urlparse(database_url)
            
            if parsed.scheme not in ['postgres', 'postgresql']:
                raise ValueError('Invalid PostgreSQL URI. Must start with postgres:// or postgresql://')
            
            self._config = {
                'host': parsed.hostname,
                'port': parsed.port or 5432,
                'database': parsed.path[1:] if parsed.path else None,  # Remove leading slash
                'user': parsed.username,
                'password': parsed.password,
                'minconn': 1,
                'maxconn': 20,
            }
            
            # Validate required fields
            if not all([self._config['host'], self._config['database'], self._config['user']]):
                raise ValueError('Invalid PostgreSQL URI. Missing required components.')
            
            return self._config
            
        except Exception as error:
            raise ValueError(f'Failed to parse database URI: {error}')


class DatabasePool:
    """Database connection pool manager"""
    
    def __init__(self, database_url: Optional[str] = None, read_only: bool = False):
        self._pool = None
        self._config = DatabaseConfig()
        self.database_url = database_url
        self.read_only = read_only
    
    def initialize(self):
        """Initialize database connection pool"""
        if self._pool:
            logger.debug("Database pool already initialized, skipping")
            return
            
        try:
            db_config = self._config.load_config(self.database_url)
            logger.info(f"Initializing database connection pool to {db_config['host']}:{db_config['port']}/{db_config['database']}")

            # Second layer behind the query check: the server refuses writes in read-only transactions
            extra = {'options': '-c default_transaction_read_only=on'} if self.read_only else {}
            self._pool = psycopg2.pool.ThreadedConnectionPool(
                **extra,
                minconn=db_config['minconn'],
                maxconn=db_config['maxconn'],
                host=db_config['host'],
                port=db_config['port'],
                database=db_config['database'],
                user=db_config['user'],
                password=db_config['password'],
                cursor_factory=RealDictCursor
            )
            
            logger.info(f"Database pool initialized successfully with {db_config['minconn']}-{db_config['maxconn']} connections")
            
        except Exception as error:
            logger.error(f"Failed to initialize database pool: {error}", exc_info=True)
            raise Exception(f'Failed to initialize database pool: {error}')
    
    def get_connection(self):
        """Get connection from pool"""
        if not self._pool:
            self.initialize()
        return self._pool.getconn()
    
    def return_connection(self, connection):
        """Return connection to pool"""
        if self._pool and connection:
            self._pool.putconn(connection)
    
    def close_all(self):
        """Close all connections in pool"""
        if self._pool:
            try:
                self._pool.closeall()
                self._pool = None
            except Exception as error:
                print(f'⚠️  Warning: Error closing database pool: {error}')


class DatabaseExecutor:
    """Database query execution utilities"""
    
    def __init__(self, pool: DatabasePool, read_only: bool = True):
        self.pool = pool
        self.read_only = read_only
        # Define read-only SQL patterns
        self.write_operations = [
            'INSERT', 'UPDATE', 'DELETE', 'UPSERT', 'MERGE',
            'CREATE', 'ALTER', 'DROP', 'TRUNCATE', 'REPLACE'
        ]
    
    def validate_read_only_query(self, sql: str) -> bool:
        """
        Validate that SQL query is read-only (SELECT operations only)
        Args:
            sql: SQL query string
        Returns: True if query is read-only, raises Exception if not
        """
        # Normalize SQL - blank out literals and comments, then extra whitespace
        normalized_sql = blank_literals_and_comments(sql)
        normalized_sql = re.sub(r'\s+', ' ', normalized_sql).strip().upper()  # Normalize whitespace

        # One statement only: a second one could COMMIT and run anything
        if ';' in normalized_sql.rstrip('; '):
            raise ReadOnlyViolation("Multiple statements are not allowed in read-only mode.")

        # Check for write operations
        for operation in self.write_operations:
            pattern = rf'\b{operation}\b'
            if re.search(pattern, normalized_sql):
                raise ReadOnlyViolation(f"Write operation '{operation}' is not allowed. Only read-only operations (SELECT, WITH, SHOW, EXPLAIN, DESCRIBE) are permitted.")
        
        # Check for specific forbidden patterns
        forbidden_patterns = [
            r'\bEXEC\b',  # Execute stored procedures
            r'\bCALL\b',  # Call procedures
            r'\bDO\b',    # Execute anonymous code blocks
            r'\bCOPY\b.*\bFROM\b',  # COPY FROM (data insertion)
            r'\bLOCK\b',  # Table locking
            r'\bUNLOCK\b', # Table unlocking
        ]
        
        for pattern in forbidden_patterns:
            if re.search(pattern, normalized_sql):
                raise ReadOnlyViolation(f"Operation matching pattern '{pattern}' is not allowed. Only read-only operations are permitted.")
        
        # Allow specific read operations
        allowed_start_patterns = [
            r'^\s*SELECT\b',
            r'^\s*WITH\b',      # Common Table Expressions (CTEs)
            r'^\s*SHOW\b',      # Show commands
            r'^\s*EXPLAIN\b',   # Query plans
            r'^\s*DESCRIBE\b',  # Describe tables
            r'^\s*DESC\b',      # Short form of DESCRIBE
            r'^\s*\(',          # Subqueries in parentheses
        ]
        
        is_allowed = any(re.match(pattern, normalized_sql) for pattern in allowed_start_patterns)
        
        if not is_allowed:
            raise ReadOnlyViolation(f"Query type not allowed. Only SELECT, WITH, SHOW, EXPLAIN, and DESCRIBE operations are permitted. Query starts with: {normalized_sql[:50]}...")
        
        return True
    
    def execute_query(self, sql: str, params: Optional[List] = None) -> List[Dict[str, Any]]:
        """
        Execute a SQL query using the database pool
        Args:
            sql: SQL query string
            params: Query parameters (optional)
        Returns: Query results as list of dictionaries
        """
        if params is None:
            params = []
        
        # Log query execution attempt (truncate for readability)
        query_preview = sql[:100].replace('\n', ' ').strip()
        if len(sql) > 100:
            query_preview += "..."
        logger.debug(f"Executing query: {query_preview}")
        if params:
            logger.debug(f"Query parameters: {params}")
        
        connection = None
        cursor = None

        try:
            # Get connection from pool
            connection = self.pool.get_connection()
            cursor = connection.cursor()

            # With this off, '\' escapes quotes in plain strings and the scanner would misread them
            if self.read_only and connection.get_parameter_status('standard_conforming_strings') != 'on':
                raise ReadOnlyViolation("Read-only mode requires standard_conforming_strings=on on the server.")

            # psycopg2 fills params in client-side, ignoring quotes in the SQL, so validate
            # and run the exact text the server will receive
            query = cursor.mogrify(sql, params)

            # Validate query is read-only before execution (if read_only mode is enabled)
            if self.read_only:
                self.validate_read_only_query(query.decode(psycopg2.extensions.encodings[connection.encoding]))
                logger.debug("Query validated as read-only")

            # Execute query
            start_time = time.time()
            cursor.execute(query)
            execution_time = time.time() - start_time
            
            # Fetch results if it's a SELECT query
            if cursor.description:
                # Convert RealDictRow to regular dict for consistent formatting
                rows = [dict(row) for row in cursor.fetchall()]
                logger.info(f"Query executed successfully in {execution_time:.3f}s, returned {len(rows)} rows")
                return rows
            else:
                # This should not happen with read-only queries, but handle gracefully
                logger.info(f"Query executed successfully in {execution_time:.3f}s, no results returned")
                return [{'message': 'Query executed successfully, no results returned'}]
                
        except Exception as error:
            if connection:
                connection.rollback()
            if isinstance(error, ReadOnlyViolation):
                logger.warning(f"Query validation failed: {error}")
                raise
            logger.error(f"Database query failed: {str(error)}", exc_info=True)
            raise Exception(f"Database query failed: {str(error)}")
        finally:
            if cursor:
                cursor.close()
            if connection:
                self.pool.return_connection(connection)
    
    def format_results_as_table(self, rows: List[Dict[str, Any]]) -> str:
        """
        Format database query results as a readable table
        Args:
            rows: Database query results
        Returns: Formatted table string
        """
        if not rows or len(rows) == 0:
            return '📝 No results found.'
        
        # Get column names
        columns = list(rows[0].keys())
        
        # Calculate maximum width for each column
        max_widths = {}
        for col in columns:
            max_widths[col] = max(
                len(col),
                max(len(str(row.get(col, ''))) for row in rows)
            )
        
        # Create header
        header = ' | '.join(col.ljust(max_widths[col]) for col in columns)
        separator = '-+-'.join('-' * max_widths[col] for col in columns)
        
        # Create rows
        formatted_rows = []
        for row in rows:
            formatted_row = ' | '.join(
                str(row.get(col, '')).ljust(max_widths[col]) for col in columns
            )
            formatted_rows.append(formatted_row)
        
        # Combine everything
        result = [
            f'📊 Results ({len(rows)} row{"" if len(rows) == 1 else "s"}):',
            '',
            header,
            separator
        ] + formatted_rows
        
        return '\n'.join(result)


class DatabaseManager:
    """High-level database management interface"""
    
    def __init__(self, database_url: Optional[str] = None, read_only: bool = None):
        if read_only is None:
            # Check environment variable, default to True (read-only mode)
            read_only_env = os.getenv('MCP_POSTGRESQL_READ_ONLY', 'true')
            read_only = read_only_env.lower() != 'false'
        
        self.pool = DatabasePool(database_url, read_only=read_only)
        self.executor = DatabaseExecutor(self.pool, read_only=read_only)
        self._initialized = False
        self.read_only = read_only
    
    def initialize(self):
        """Initialize the database manager"""
        if not self._initialized:
            read_only_mode = "enabled" if self.read_only else "disabled"
            logger.info(f"Initializing DatabaseManager with read-only mode {read_only_mode}")
            self.pool.initialize()
            self._initialized = True
            logger.info("DatabaseManager initialized successfully")
    
    def test_connection(self) -> bool:
        """Tests the database connection without executing a query."""
        connection = None
        try:
            connection = self.pool.get_connection()
            return True
        except Exception as e:
            print(f"Connection test failed: {e}")
            return False
        finally:
            if connection:
                self.pool.return_connection(connection)
    
    def execute_query(self, sql: str, params: Optional[List] = None) -> List[Dict[str, Any]]:
        """Execute a query and return results"""
        if not self._initialized:
            self.initialize()
        return self.executor.execute_query(sql, params)
    
    def format_results_as_table(self, rows: List[Dict[str, Any]]) -> str:
        """Format query results as a table"""
        return self.executor.format_results_as_table(rows)
    
    def is_read_only(self) -> bool:
        """Check if database manager is in read-only mode"""
        return self.read_only
    
    def close(self):
        """Close all database connections"""
        self.pool.close_all()
        self._initialized = False


# Global instance for backward compatibility
_global_manager = None

def get_database_manager(read_only: bool = None) -> DatabaseManager:
    """Get or create the global database manager instance"""
    global _global_manager
    if _global_manager is None:
        _global_manager = DatabaseManager(read_only=read_only)
    return _global_manager

def initialize_database():
    """Initialize the global database manager (backward compatibility)"""
    manager = get_database_manager()
    manager.initialize()

def execute_db_query(sql: str, params: Optional[List] = None) -> List[Dict[str, Any]]:
    """Execute a database query (backward compatibility)"""
    manager = get_database_manager()
    return manager.execute_query(sql, params)

def close_database_connection():
    """Close database connections (backward compatibility)"""
    global _global_manager
    if _global_manager:
        _global_manager.close()
        _global_manager = None
